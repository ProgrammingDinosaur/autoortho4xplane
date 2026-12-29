"""Local storage shared by the worker and stopped cache maintenance.

Keep this module independent of Qt, PIL, numpy, the simulator and configuration.
File names in the persistent store are derived only from binary identifiers.
"""
from contextlib import contextmanager
from functools import cached_property
import os
from pathlib import Path
import re
import stat
import sys
import uuid


class SetupError(RuntimeError):
    pass


class _Missing(SetupError):
    """A required path disappeared during validation."""


def plain(path, directory=True, optional=False):
    """Reject junctions, symbolic links, special files and linked writable files."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return False
        raise _Missing(f"Missing {path.name}") from None
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or (not stat.S_ISDIR(info.st_mode) if directory else
                (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
        raise SetupError(f"Expected a regular local {'folder' if directory else 'file'} at {path}")
    return True


def write_marker(path, data):
    """A failed first write may roll back only the marker we just created."""
    created = None
    try:
        with path.open("xb") as out:
            created = os.fstat(out.fileno())
            if out.write(data) != len(data):
                raise OSError("Incomplete folder marker")
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        if (created is not None and plain(path, directory=False, optional=True)
                and os.path.samestat(created, path.lstat())):
            path.unlink()
        raise


def checked_file(path, stream):
    plain(path, directory=False)
    if not os.path.samestat(os.fstat(stream.fileno()), path.lstat()):
        raise SetupError("A file changed while opening it.")


@contextmanager
def read_file(path):
    plain(path, directory=False)
    with path.open("rb") as stream:
        checked_file(path, stream)
        yield stream
        checked_file(path, stream)


def lock_file(path, *, create=True, resource="simulator workspace"):
    """Hold until close. The lock stays at the same path through checkpoints."""
    plain(path, directory=False, optional=create)
    lease = path.open("a+b" if create else "rb")
    try:
        checked_file(path, lease)
        lease.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            checked_file(path, lease)  # The directory entry can change while acquiring flock.
    except BaseException as exc:
        lease.close()
        if isinstance(exc, OSError):
            raise SetupError(f"Another worker owns this {resource}.") from exc
        raise
    return lease


def local_drive(path):
    """Reject network volumes before relying on local locks or SQLite WAL."""
    if os.name == "nt":
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(path.anchor) in (2, 3, 6)
    import psutil
    # Include virtual mounts. The cache itself may not exist yet.
    mounts = (m for m in psutil.disk_partitions(all=True) if path.is_relative_to(m.mountpoint))
    volume = max(mounts, key=lambda m: len(m.mountpoint), default=None)
    if not volume:
        return False
    remote = {"nfs", "nfs4", "cifs", "smb3", "smbfs", "afpfs", "webdav", "davfs",
              "9p", "ceph", "fuse.sshfs", "fuse.rclone", "fuse.glusterfs"}
    return (volume.fstype.lower() not in remote and not volume.device.startswith("//")
            and ":/" not in volume.device)


def local_directory(path, exclude=()):
    """No resolution through an untrusted junction, including the cache parent."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or str(path).startswith(("\\\\", "//")):
        raise SetupError("Choose an absolute local cache folder.")
    if not local_drive(path):
        raise SetupError("Saved 3D requires a local drive.")
    for other in exclude:
        if other:
            other = Path(other).absolute()
            # Guard case aliases on the usual case-insensitive macOS volume.
            candidate = path
            if sys.platform == "darwin":
                candidate, other = Path(str(path).casefold()), Path(str(other).casefold())
            if candidate == other or candidate in other.parents or other in candidate.parents:
                raise SetupError("The saved 3D folder overlaps a simulator or mounted folder.")
    for part in reversed(path.parents):
        plain(part)
    return path


def directory(path, create):
    if not plain(path, optional=create):
        path.mkdir()
        plain(path)
    return path


def shards(folder):
    """Only the two levels of hex directories used by saved models."""
    for path in folder.iterdir():
        if not re.fullmatch("[0-9a-f]{2}", path.name):
            raise SetupError("Unexpected file in saved 3D model folders.")
        plain(path)
        yield path


def allocation_unit(path):
    """Round reservations to at least one cluster on the cache volume."""
    if os.name == "nt":
        import ctypes
        sectors, size, free, total = (ctypes.c_ulong() for _ in range(4))
        if ctypes.windll.kernel32.GetDiskFreeSpaceW(
                path.anchor, ctypes.byref(sectors), ctypes.byref(size), ctypes.byref(free), ctypes.byref(total)):
            return max(4096, sectors.value * size.value)
    else:
        try:
            volume = os.statvfs(path)
            return max(4096, volume.f_frsize, volume.f_bsize)
        except OSError:
            pass
    return 4096  # Publication still checks the actual allocation.


def allocation(path, info=None):
    """Physical bytes including cluster rounding for privately owned files."""
    info = info or path.stat()
    if hasattr(info, "st_blocks"):
        return info.st_blocks * 512
    if os.name == "nt":
        import ctypes
        import msvcrt

        # FileStandardInfo starts with AllocationSize (a LARGE_INTEGER).
        with read_file(path) as f:
            data = ctypes.create_string_buffer(32)
            handle = ctypes.c_void_p(msvcrt.get_osfhandle(f.fileno()))
            if ctypes.windll.kernel32.GetFileInformationByHandleEx(handle, 1, data, len(data)):
                return int.from_bytes(data.raw[:8], "little")
    unit = allocation_unit(path)
    return (info.st_size + unit - 1) // unit * unit


ROOT = "photogrammetry"
MARKER = ".autoortho-photo-cache"
OWNER = b"AutoOrtho4XPlane saved 3D v1\n"
DATABASE = "catalog.sqlite3"
DB_FILES = (DATABASE, DATABASE+"-wal", DATABASE+"-shm", DATABASE+"-journal")


class Layout:
    """Recognize only our versioned root, also when used from a read-only GUI."""

    def __init__(self, parent, *, create=False, exclude=()):
        self.root = local_directory(Path(parent)/ROOT, exclude)
        self.marker = self.root/MARKER
        self.lock = self.root/"writer.lock"
        self.version = self.root/"v1"
        self.db = self.version/DATABASE
        self.objects = self.version/"objects"
        self.trash = self.version/"trash"
        self.staging = self.version/"staging"
        if not plain(self.root, optional=True):
            if not create:
                raise FileNotFoundError(self.root)
            self.root.mkdir()
        if not plain(self.marker, directory=False, optional=True):
            if not create or any(self.root.iterdir()):
                raise SetupError("Unrecognized 3D cache folder. Its contents were left alone.")
            write_marker(self.marker, OWNER + uuid.uuid4().bytes)
        self.identity = self._identity()
        self.stamp = self.root.lstat()
        for path in (self.version, self.objects, self.staging, self.trash):
            directory(path, create)
        self.version_stamp = self.version.lstat()
        self.check_database()

    def _identity(self):
        with read_file(self.marker) as f:
            data = f.read(128)
        if len(data) != len(OWNER)+16 or not data.startswith(OWNER):
            raise SetupError("Incompatible saved 3D folder.")
        return data[len(OWNER):]

    def check_root(self):
        # The root identity below also pins its device. Do not enumerate
        # system mounts for every saved model.
        for part in reversed(self.root.parents):
            plain(part)
        plain(self.root)
        if not os.path.samestat(self.stamp, self.root.lstat()) or self.identity != self._identity():
            raise SetupError("The saved 3D folder changed. Refresh and try again.")
        plain(self.version)
        if not os.path.samestat(self.version_stamp, self.version.lstat()):
            raise SetupError("The saved 3D version folder changed.")

    def check_database(self):
        for name in DB_FILES:
            plain(self.version/name, directory=False, optional=True)
        plain(self.lock, directory=False, optional=True)

    def writer(self, create=False):
        self.check_root()
        return lock_file(self.lock, create=create, resource="saved 3D cache")

    @cached_property
    def cluster(self):
        return allocation_unit(self.root)

    def overhead(self):
        total = 0
        for path in (self.marker, self.lock, *(self.version/name for name in DB_FILES)):
            try:
                if plain(path, directory=False, optional=True):
                    total += allocation(path)
            except (FileNotFoundError, _Missing):
                # A checkpoint can remove a sidecar even during read_file's
                # handle checks on Windows. Other validation errors still fail.
                if path.name not in DB_FILES[1:]:
                    raise
        return total

    def path(self, ident, *, create=False):
        if not isinstance(ident, bytes) or len(ident) != 32:
            raise SetupError("Invalid saved model identity.")
        name = ident.hex()
        plain(self.root)
        plain(self.version)
        plain(self.objects)
        shard = directory(self.objects/name[:2], create)
        return directory(shard/name[2:4], create)/(name+".aopg")
