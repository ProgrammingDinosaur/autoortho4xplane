"""What WinFsp asks the file system for on one open, counted on a real mount
(OrthoStreamXP gap plan, round 2, item 2).

A passthrough of a temporary root is mounted on a temporary folder with
mfusepy, as AutoOrtho mounts. WinFsp asks getattr twice per open, for the
opened path only. Were a readlink in WinFsp's own slot, it would also ask
getattr for every folder of the path, on every open: one Python callback
each. mfusepy's readlink field is WinFsp's getdir slot, so the readlink
AutoOrtho had offered never reached WinFsp; on Windows it offers none now,
and getattr follows links instead, so links inside the root resolve.
Nor does it offer opendir or releasedir there (they did nothing): WinFsp
lists, stats and walks folders the same without them.

Mounts, so opt-in: AO_TEST_WINFSP_MOUNT=1, on Windows with WinFsp.
"""
import collections
import contextlib
import ctypes
import errno
import os
import stat
import sys
import threading
import time
import warnings

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("AO_TEST_WINFSP_MOUNT") != "1",
    reason="mounts with WinFsp: set AO_TEST_WINFSP_MOUNT=1 on Windows",
)

FILES = {
    "dds": "textures/24000_16000_BI16.dds",
    "ter": "terrain/24000_16000_BI16.ter",
    "dsf": "Earth nav data/+40-080/+41-080.dsf",
}


@pytest.fixture(scope="module")
def mfusepy():
    try:
        import mfusepy
    except (ImportError, OSError, EnvironmentError) as exc:
        pytest.skip(f"mfusepy does not load: {exc}")
    if "winfsp" not in os.path.basename(str(mfusepy._libfuse_path)).lower():
        pytest.skip(f"not WinFsp: {mfusepy._libfuse_path}")
    return mfusepy


@pytest.fixture(scope="module")
def fuse_module(mfusepy):
    from autoortho import autoortho_fuse
    return autoortho_fuse


def _operations(mfusepy, fuse_module):
    class Passthrough(mfusepy.Operations):
        use_ns = True

        def __init__(self, root):
            self.root = root
            self.calls = collections.Counter()
            self.lock = threading.Lock()

        def note(self, op, path):
            with self.lock:
                self.calls[(op, path)] += 1

        def take(self):
            with self.lock:
                calls, self.calls = self.calls, collections.Counter()
            return calls

        def full(self, path):
            return os.path.join(self.root, *[p for p in path.split("/") if p])

        def getattr(self, path, fh=None):
            self.note("getattr", path)
            if path == "/.poison":
                ctx = mfusepy._libfuse.fuse_get_context()
                mfusepy._libfuse.fuse_exit(ctypes.c_void_p(ctx.contents.fuse))
                raise mfusepy.FuseOSError(errno.ENOENT)
            follow = fuse_module.AutoOrtho._follow_links
            try:
                st = (os.stat if follow else os.lstat)(self.full(path))
            except OSError:
                raise mfusepy.FuseOSError(errno.ENOENT)
            return {"st_mode": st.st_mode, "st_nlink": 1, "st_size": st.st_size,
                    "st_atime": st.st_atime_ns, "st_mtime": st.st_mtime_ns,
                    "st_ctime": st.st_ctime_ns, "st_uid": -1, "st_gid": -1}

        def readdir(self, path, fh):
            return [".", ".."] + os.listdir(self.full(path))

        def open(self, path, flags):
            return os.open(self.full(path), flags | os.O_BINARY)

        def read(self, path, length, offset, fh):
            os.lseek(fh, offset, 0)
            return os.read(fh, length)

        def release(self, path, fh):
            os.close(fh)
            return 0

        def statfs(self, path):
            return {"f_bsize": 4096, "f_frsize": 4096, "f_blocks": 1 << 20, "f_bfree": 1 << 19,
                    "f_bavail": 1 << 19, "f_files": 1000, "f_ffree": 1000, "f_favail": 1000,
                    "f_namemax": 255}

    class AsAutoOrtho(Passthrough):
        """readlink, opendir and releasedir registered (or not) exactly as
        AutoOrtho's are."""
        readlink = fuse_module.AutoOrtho.readlink
        opendir = fuse_module.AutoOrtho.opendir
        releasedir = fuse_module.AutoOrtho.releasedir

        def _full_path(self, partial):
            return self.full(partial)

    class ReadlinkInMfusepySlot(Passthrough):
        """As AutoOrtho registered readlink before: in mfusepy's field."""

        def readlink(self, path):
            self.note("readlink", path)
            raise mfusepy.FuseOSError(errno.EINVAL)

    readlink_type = ctypes.CFUNCTYPE(
        ctypes.c_int, ctypes.c_char_p, ctypes.POINTER(ctypes.c_byte), ctypes.c_size_t)

    class ReadlinkInWinFspSlot(Passthrough):
        """A readlink where WinFsp's header has it: mfusepy's getdir field."""

        def __init__(self, root):
            super().__init__(root)

            def readlink(path, buf, size):
                self.note("readlink", path.decode())
                return -errno.EINVAL  # "/" is no link

            self._readlink = readlink_type(readlink)
            self.getdir = ctypes.cast(self._readlink, ctypes.c_void_p).value

    return AsAutoOrtho, ReadlinkInMfusepySlot, ReadlinkInWinFspSlot


def _root(path):
    for rel in FILES.values():
        target = path.joinpath(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * 64)
    return str(path)


@contextlib.contextmanager
def _mounted(mfusepy, ops, mountpoint):
    errors = []

    def serve():
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                mfusepy.FUSE(ops, mountpoint, foreground=True, nothreads=False,
                             allow_other=True, VolumeName="aotest", FileSystemName="aotest")
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    probe = os.path.join(mountpoint, "textures")
    deadline = time.monotonic() + 20
    while not os.path.isdir(probe) and time.monotonic() < deadline and thread.is_alive():
        time.sleep(0.05)
    try:
        assert os.path.isdir(probe), f"the mount did not come up: {errors}"
        yield ops.take()  # what the mount asked while starting
    finally:
        with contextlib.suppress(OSError):
            os.stat(os.path.join(mountpoint, ".poison"))
        thread.join(timeout=20)
        assert not thread.is_alive(), "the mount did not stop"
        assert not os.path.lexists(mountpoint)


def _open_each(mountpoint, ops):
    asked = {}
    for kind, rel in FILES.items():
        with open(os.path.join(mountpoint, *rel.split("/")), "rb") as f:
            f.read(1)
        time.sleep(0.05)  # the release
        asked[kind] = {path: n for (op, path), n in ops.take().items() if op == "getattr"}
    return asked


def _only_the_files(asked):
    return {kind: {"/" + FILES[kind]: 2} for kind in asked}


def test_autoortho_mount_asks_no_folder_on_an_open(mfusepy, fuse_module, tmp_path):
    as_autoortho, _, _ = _operations(mfusepy, fuse_module)
    ops = as_autoortho(_root(tmp_path / "root"))
    mountpoint = str(tmp_path / "mnt")
    with _mounted(mfusepy, ops, mountpoint) as started:
        assert ("readlink", "/") not in started  # WinFsp saw no readlink
        asked = _open_each(mountpoint, ops)
    assert asked == _only_the_files(asked)


def test_readlink_in_mfusepys_field_never_reached_winfsp(mfusepy, fuse_module, tmp_path):
    _, in_mfusepy_slot, _ = _operations(mfusepy, fuse_module)
    ops = in_mfusepy_slot(_root(tmp_path / "root"))
    mountpoint = str(tmp_path / "mnt")
    with _mounted(mfusepy, ops, mountpoint) as started:
        assert ("readlink", "/") not in started
        asked = _open_each(mountpoint, ops)
    assert asked == _only_the_files(asked)


def test_readlink_in_winfsps_slot_looks_up_every_folder(mfusepy, fuse_module, tmp_path):
    _, _, in_winfsp_slot = _operations(mfusepy, fuse_module)
    ops = in_winfsp_slot(_root(tmp_path / "root"))
    mountpoint = str(tmp_path / "mnt")
    with _mounted(mfusepy, ops, mountpoint) as started:
        assert started[("readlink", "/")] == 1  # WinFsp's probe: links on
        asked = _open_each(mountpoint, ops)
    assert asked["dds"] == {"/textures": 1, "/" + FILES["dds"]: 2}
    assert asked["ter"] == {"/terrain": 1, "/" + FILES["ter"]: 2}
    assert asked["dsf"] == {"/Earth nav data": 1, "/Earth nav data/+40-080": 1,
                            "/" + FILES["dsf"]: 2}


def test_links_inside_the_root_resolve(mfusepy, fuse_module, tmp_path):
    if not fuse_module.AutoOrtho._follow_links:
        pytest.skip("AO_FUSE_READLINK=1: links are reported as links")
    as_autoortho, _, _ = _operations(mfusepy, fuse_module)
    root = tmp_path / "root"
    _root(root)
    (root / "linked").mkdir()
    (root / "linked" / "f.txt").write_bytes(b"12345")
    try:
        os.symlink(root / "linked", root / "link_dir", target_is_directory=True)
        os.symlink(root / "linked" / "f.txt", root / "link_file.txt")
    except OSError as exc:
        pytest.skip(f"no symbolic links here: {exc}")
    ops = as_autoortho(str(root))
    mountpoint = str(tmp_path / "mnt")
    with _mounted(mfusepy, ops, mountpoint):
        assert stat.S_ISDIR(os.stat(os.path.join(mountpoint, "link_dir")).st_mode)
        assert os.listdir(os.path.join(mountpoint, "link_dir")) == ["f.txt"]
        with open(os.path.join(mountpoint, "link_file.txt"), "rb") as f:
            assert f.read() == b"12345"
        assert os.stat(os.path.join(mountpoint, "link_file.txt")).st_size == 5


def test_folders_list_stat_and_walk_without_folder_callbacks(mfusepy, fuse_module, tmp_path):
    as_autoortho, _, _ = _operations(mfusepy, fuse_module)
    ops = as_autoortho(_root(tmp_path / "root"))
    mountpoint = str(tmp_path / "mnt")
    with _mounted(mfusepy, ops, mountpoint):
        assert sorted(os.listdir(mountpoint)) == ["Earth nav data", "terrain", "textures"]
        assert os.listdir(os.path.join(mountpoint, "textures")) == ["24000_16000_BI16.dds"]
        assert [e.name for e in os.scandir(os.path.join(mountpoint, "terrain"))] == [
            "24000_16000_BI16.ter"]
        assert stat.S_ISDIR(os.stat(os.path.join(mountpoint, "Earth nav data", "+40-080")).st_mode)
        walked = sorted(os.path.relpath(d, mountpoint) for d, _, _ in os.walk(mountpoint))
        assert walked == [".", "Earth nav data", os.path.join("Earth nav data", "+40-080"),
                          "terrain", "textures"]
        with open(os.path.join(mountpoint, *FILES["dds"].split("/")), "rb") as f:
            assert f.read() == b"x" * 64
