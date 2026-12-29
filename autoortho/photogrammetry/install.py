"""Explicit, reversible plugin installation. No X-Plane API calls."""
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import uuid

from .cache_paths import SetupError, local_drive, plain
from .protocol import VERSION, atomic


NAME = "AutoOrthoPhoto"
FOLDER, EXECUTABLE = {
    "win32": ("win_x64", "X-Plane.exe"),
    "linux": ("lin_x64", "X-Plane-x86_64"),
    "darwin": ("mac_x64", "X-Plane.app/Contents/MacOS/X-Plane"),
}[sys.platform]
LIB = Path(FOLDER) / (NAME + ".xpl")
OWNER = "org.autoortho4xplane.photogrammetry"
MARKER = "autoortho-photo.json"


def xplane_root(value):
    if not value or not Path(value).is_absolute():
        raise SetupError("Choose the X-Plane 12 folder in Settings first.")
    root = Path(value).resolve(strict=True)
    if str(root).startswith("\\\\") or not local_drive(root):
        raise SetupError("Photogrammetry needs a local X-Plane folder.")
    plain(root / "Resources")
    plain(root / "Resources" / "plugins")
    if not (root / EXECUTABLE).is_file() and not (
            sys.platform == "linux" and (root/"X-Plane").is_file()):
        raise SetupError(f"Choose the X-Plane 12 folder containing {EXECUTABLE.split('/')[0]}.")
    return root


def source_path():
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "photogrammetry" / LIB.name
    override = os.environ.get("AO_PHOTO_PLUGIN")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "build" / "photogrammetry" / LIB.name


def _matches_platform(data, platform):
    """Check the plugin without loading simulator code into the installer."""
    if platform == "win32":
        offset = struct.unpack_from("<I", data, 60)[0]
        return data.startswith(b"MZ") and data[offset:offset+6] == b"PE\0\0\x64\x86"
    if platform == "linux":
        # Little-endian ELF64 shared object for x86-64.
        return data.startswith(b"\x7fELF\x02\x01") and struct.unpack_from("<HH", data, 16) == (3, 62)
    # X-Plane uses mac_x64 for both Intel and Apple Silicon. Verify both
    # Mach-O slices inside the universal binary, including their bounds.
    if platform != "darwin" or struct.unpack_from(">II", data) != (0xcafebabe, 2):
        return False
    cpus = set()
    for start in (8, 28):
        cpu, _, offset, size, _ = struct.unpack_from(">5I", data, start)
        if offset < 48 or size < 32 or offset+size > len(data):
            return False
        magic, arch, _, kind = struct.unpack_from("<4I", data, offset)
        if magic != 0xfeedfacf or arch != cpu or kind not in (6, 8):
            return False
        cpus.add(cpu)
    return cpus == {0x01000007, 0x0100000c}


def _binary(path):
    plain(path, directory=False)
    if not 1024 <= path.stat().st_size < 8 << 20:
        raise SetupError("Invalid photogrammetry plugin size.")
    data = path.read_bytes()
    if (not _matches_platform(data, sys.platform)
            or OWNER.encode() not in data or b"XPluginStart" not in data):
        raise SetupError("Expected the 64-bit AutoOrtho Photogrammetry plugin.")
    return data, hashlib.sha256(data).hexdigest()


def _owned(folder):
    plain(folder)
    plain(folder / LIB.parent)
    plain(folder / MARKER, directory=False)
    if ({item.name for item in folder.iterdir()} != {MARKER, LIB.parent.name}
            or {item.name for item in (folder / LIB.parent).iterdir()} != {LIB.name}
            or (folder / MARKER).stat().st_size > 4096):
        raise SetupError("Unrecognized files in the plugin folder. Left untouched.")
    try:
        info = json.loads((folder / MARKER).read_text("utf-8"))
    except ValueError as exc:
        raise SetupError("Cannot verify plugin ownership.") from exc
    if (not isinstance(info, dict) or info.get("owner") != OWNER or
            _binary(folder / LIB)[1] != info.get("sha256")):
        raise SetupError("The installed plugin was modified. Left untouched.")
    return info


def status(value):
    root = xplane_root(value)
    folder = root / "Resources" / "plugins" / NAME
    if not plain(folder, optional=True):
        return "missing"
    installed = _owned(folder)
    if installed.get("protocol") != VERSION or installed["sha256"] != _binary(source_path())[1]:
        return "update"
    return "ready"


def _running():
    import psutil
    names = {"x-plane.exe", "x-plane", "x-plane-x86_64", "x-plane-arm64", "x-plane.app"}
    return any((proc.info.get("name") or "").casefold() in names
               for proc in psutil.process_iter(["name"], ad_value=""))


def _remove_known(folder):
    if not plain(folder, optional=True):
        return
    if plain(folder / LIB.parent, optional=True):
        if plain(folder / LIB, directory=False, optional=True):
            (folder / LIB).unlink()
        (folder / LIB.parent).rmdir()
    if plain(folder / MARKER, directory=False, optional=True):
        (folder / MARKER).unlink()
    folder.rmdir()


def change(value, remove=False):
    """Stage, verify and rename on one volume. The old plugin is never overwritten."""
    root = xplane_root(value)
    if _running():
        raise SetupError("Close X-Plane before changing the plugin.")
    resources = root / "Resources"
    folder = resources / "plugins" / NAME
    previous = resources / (".aop-backup-" + uuid.uuid4().hex)
    staged = resources / (".aop-stage-" + uuid.uuid4().hex)
    exists = plain(folder, optional=True)
    if exists:
        _owned(folder)
    if remove:
        from .exclusion_layer import arm
        arm(root, False)
        if not exists:
            return
    try:
        if not remove:
            data, digest = _binary(source_path())
            info = {"owner": OWNER, "protocol": VERSION, "sha256": digest}
            staged.mkdir()
            (staged / LIB.parent).mkdir()
            atomic(staged / LIB, data, durable=True)
            if os.name == "posix":
                (staged / LIB).chmod(0o755)
            atomic(staged / MARKER, json.dumps(info).encode(), durable=True)
            _owned(staged)
        if exists:
            folder.rename(previous)
        try:
            if not remove:
                staged.rename(folder)
                _owned(folder)
        except Exception:
            if exists:
                if folder.exists() and not staged.exists():
                    folder.rename(staged)
                previous.rename(folder)
            raise
        if exists:
            try:
                _remove_known(previous)
            except OSError:
                # A sharing violation on the old plugin must not strand the install.
                if (previous / LIB).is_file():
                    if not remove:
                        folder.rename(staged)
                    previous.rename(folder)
                raise
    finally:
        if staged.exists():
            _remove_known(staged)
