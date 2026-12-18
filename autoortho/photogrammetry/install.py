"""Explicit, reversible Windows plugin installation. No X-Plane API calls."""
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import sys
import uuid

from .protocol import VERSION, atomic


NAME = "AutoOrthoPhoto"
LIB = Path("win_x64") / (NAME + ".xpl")
OWNER = "org.autoortho4xplane.photogrammetry"
MARKER = "autoortho-photo.json"


class SetupError(RuntimeError):
    pass


def plain(path, directory=True, optional=False):
    """Reject junctions, symbolic links, special files and linked writable files."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return False
        raise SetupError(f"Missing {path.name}") from None
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or (not stat.S_ISDIR(info.st_mode) if directory else
                (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
        raise SetupError(f"Expected a regular local {'folder' if directory else 'file'} at {path}")
    return True


def xplane_root(value):
    if not value or not Path(value).is_absolute():
        raise SetupError("Choose the X-Plane 12 folder in Settings first.")
    root = Path(value).resolve(strict=True)
    if os.name == "nt" and str(root).startswith("\\\\"):
        raise SetupError("Photogrammetry needs a local X-Plane folder.")
    plain(root / "Resources")
    plain(root / "Resources" / "plugins")
    if not (root / "X-Plane.exe").is_file():
        raise SetupError("Choose the X-Plane 12 folder containing X-Plane.exe.")
    return root


def source_path():
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "photogrammetry" / LIB.name
    override = os.environ.get("AO_PHOTO_PLUGIN")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "build" / "photogrammetry" / LIB.name


def _binary(path):
    plain(path, directory=False)
    if not 1024 <= path.stat().st_size < 8 << 20:
        raise SetupError("Invalid photogrammetry plugin size.")
    data = path.read_bytes()
    offset = struct.unpack_from("<I", data, 60)[0]
    if (not data.startswith(b"MZ") or data[offset:offset+6] != b"PE\0\0\x64\x86"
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
    return any((proc.info.get("name") or "").lower() == "x-plane.exe"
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
    """Stage, verify and rename on one volume. The old DLL is never overwritten."""
    if sys.platform != "win32":
        raise SetupError("This build supports photogrammetry on Windows only.")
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
    if remove and not exists:
        return
    try:
        if not remove:
            data, digest = _binary(source_path())
            info = {"owner": OWNER, "protocol": VERSION, "sha256": digest}
            staged.mkdir()
            (staged / LIB.parent).mkdir()
            atomic(staged / LIB, data, durable=True)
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
                # A sharing violation on the old DLL must not strand the install.
                if (previous / LIB).is_file():
                    if not remove:
                        folder.rename(staged)
                    previous.rename(folder)
                raise
    finally:
        if staged.exists():
            _remove_known(staged)
