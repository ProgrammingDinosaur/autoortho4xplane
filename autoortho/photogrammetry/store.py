"""Bounded session workspace. Never reuse paths for modified X-Plane objects.

A worker restart adopts explicitly reported live objects. Unclaimed files
from a previous session are collected only after a complete plugin snapshot.
No source packet or reusable provider download database is written to disk.
"""
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import uuid

from .install import NAME, OWNER, SetupError, plain
from .options import MiB
from .protocol import Row, atomic


VERSION = 1
MARKER = ".autoortho-photo"
FILES = ("mesh.obj", "texture.dds", "manifest.json")
DISK_FLOOR = 2 << 30
CONTROL = 2 * MiB
ASSET_ID = re.compile(r"pg-([0-9a-f]{32})")
TEMP_ID = re.compile(r"\.work-([0-9a-f]{32})")
AUX_ID = re.compile(r"[0-9a-f]{64}\.idx")
BLOCK = 4096


class Full(Exception):
    """Output cannot currently accept another immutable revision."""


def _size(n):
    return ((n+BLOCK-1) // BLOCK)*BLOCK


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _hash_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _serialize(meta):
    return json.dumps(meta, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(",", ":")).encode("ascii")


def _folder(parent, name):
    path = parent / name
    if not plain(path, optional=True):
        path.mkdir()
    return path


def root_for(xplane):
    root = _folder(_folder(xplane, "Output"), NAME)
    marker = root / MARKER
    if not plain(marker, directory=False, optional=True):
        if any(root.iterdir()):
            raise SetupError("Unrecognized files in Output/AutoOrthoPhoto.")
        with marker.open("xb") as out:
            out.write(OWNER.encode("ascii"))
    if marker.stat().st_size > 128 or marker.read_bytes() != OWNER.encode("ascii"):
        raise SetupError("Unrecognized output folder.")
    return root


@dataclass(slots=True)
class Record:
    row: Row | None
    context: str
    size: int
    obj_hash: str
    dds_hash: str
    valid: bool = True
    protection: tuple = ()


def _protection(inputs):
    if not isinstance(inputs, dict):
        raise ValueError("Invalid mesh inputs")
    return inputs.get("airport"), inputs.get("water")


def _check_folder(folder, incomplete=False):
    plain(folder)
    names = {p.name for p in folder.iterdir()}
    if names - set(FILES) or (not incomplete and names != set(FILES)):
        raise SetupError("Unrecognized mesh files. The workspace was left untouched.")
    for name in names:
        plain(folder / name, directory=False)
    return BLOCK + sum(_size((folder / n).stat().st_size) for n in names)


def _remove(folder):
    _check_folder(folder, incomplete=True)
    for name in FILES:
        (folder / name).unlink(missing_ok=True)
    folder.rmdir()


def _read(folder, key):
    size = _check_folder(folder)
    manifest = folder / "manifest.json"
    if manifest.stat().st_size > 16384:
        raise ValueError("Invalid mesh manifest")
    info = json.loads(manifest.read_bytes())
    if (not isinstance(info, dict) or info.get("version") != VERSION or
            _digest(_serialize(info))[:32] != key.hex()):
        raise ValueError("Mismatched mesh manifest")
    row = Row(asset=key, **info["row"])
    row.pack()
    if ((folder / FILES[0]).stat().st_size != row.geometry or
            (folder / FILES[1]).stat().st_size != row.texture):
        raise ValueError("Truncated asset")
    return Record(row, info["context"], size, info["obj"], info["dds"],
                  protection=_protection(info["inputs"]))


class Store:
    """Single writer, shared by the control and conversion threads.

    Queued, offered and owned are distinct sets. A heartbeat, a failed load
    or an empty catalog alone never authorizes deletion.
    """
    def __init__(self, xplane, limit, free_space=DISK_FLOOR):
        self.root = root_for(xplane)
        self.limit = limit
        self.free_space = free_space
        self._lock = threading.RLock()
        self._lease = None
        self.records = OrderedDict()
        self.retired = set()
        self.unclaimed = set()
        self.queued = set()
        self.owned = set()
        self.offered = {}
        self.reconciled = False
        self.used = CONTROL
        self.reserved = self.trimmed = self.last_offer = 0
        self.draining = False
        try:
            self._claim()
            self.tiles = _folder(self.root, "tiles")
            self.index = _folder(self.root, "airports")
            for path in self.index.iterdir():
                plain(path, directory=False)
                if not AUX_ID.fullmatch(path.name):
                    if re.fullmatch(r"apt-[\w-]{8}", path.name):
                        path.unlink()
                        continue
                    raise SetupError("Unexpected airport index file")
                self.used += _size(path.stat().st_size)
            for path in self.tiles.iterdir():
                if TEMP_ID.fullmatch(path.name):
                    _remove(path)
                    continue
                match = ASSET_ID.fullmatch(path.name)
                if not match:
                    raise SetupError("Unexpected file in mesh workspace")
                key = bytes.fromhex(match[1])
                try:
                    record = _read(path, key)
                except (ValueError, TypeError, KeyError):
                    size = _check_folder(path, incomplete=True)
                    record = Record(None, "", size, "", "", valid=False)
                self.records[key] = record
                self.used += record.size
                self.unclaimed.add(key)
        except Exception:
            self.close()
            raise

    def _claim(self):
        path = self.root / ".worker.lock"
        plain(path, directory=False, optional=True)
        lease = path.open("a+b")
        try:
            lease.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lease.close()
            raise SetupError("Another worker owns this simulator workspace.") from exc
        self._lease = lease

    def close(self):
        if self._lease:
            self._lease.close()
            self._lease = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def folder(self, asset):
        return self.tiles / ("pg-" + asset.hex())

    def begin_epoch(self):
        with self._lock:
            self.reconciled = False

    def offer(self, seq, rows):
        with self._lock:
            if seq <= self.last_offer:
                raise ValueError("Reused catalog sequence")
            for row in rows:
                if row.asset not in self.records or not self.records[row.asset].valid:
                    raise ValueError("Unknown asset")
                self.offered[row.asset] = seq
                self.records.move_to_end(row.asset)
            self.last_offer = seq

    def reconcile(self, state):
        """Call only with the exact revision and epoch from the fresh view."""
        with self._lock:
            if state.applied > self.last_offer:
                raise ValueError("Unannounced catalog")
            self.owned = state.pinned
            # A plugin may still request anything in its current catalog.
            # Release only older offers excluded by this complete snapshot.
            self.offered = {k: seq for k, seq in self.offered.items() if seq >= state.applied}
            if self.unclaimed:
                self.retired.update(self.unclaimed - self.owned)
                self.unclaimed.clear()
            self.reconciled = True

    def pins(self):
        with self._lock:
            return self.queued | self.owned | self.offered.keys()

    def verify(self, asset):
        rec = self.records.get(asset)
        if not rec or not rec.valid:
            return False
        path = self.folder(asset)
        try:
            return (_read(path, asset).row == rec.row and
                    _hash_file(path / FILES[0]) == rec.obj_hash and
                    _hash_file(path / FILES[1]) == rec.dds_hash)
        except (OSError, ValueError, SetupError, KeyError, TypeError):
            return False

    def release(self, asset):
        with self._lock:
            self.queued.discard(asset)

    def protect(self, asset):
        with self._lock:
            rec = self.records.get(asset)
            if not rec or not rec.valid or asset in self.retired:
                return None
            self.queued.add(asset)
            self.records.move_to_end(asset)
            return rec.row

    def trim(self, required=0, all_unused=False, maximum=24):
        with self._lock:
            if not self.reconciled:
                return
            if self.used+self.reserved+required >= self.limit*.95:
                self.draining = True
            if not all_unused and not self.draining and not self.retired:
                return
            keys = list(self.records)
        count = 0
        for key in keys:
            if count >= maximum:
                break
            with self._lock:
                if not self.reconciled:
                    break
                if (key in self.queued or key in self.owned or key in self.offered
                        or key not in self.records):
                    continue
                if (not all_unused and key not in self.retired and
                        self.used+self.reserved+required <= (self.limit*.8 if self.draining else self.limit)):
                    continue
                path = self.folder(key)
                trash = self.tiles / (".work-" + uuid.uuid4().hex)
                try:
                    _check_folder(path, incomplete=True)
                    path.rename(trash)
                except OSError:
                    continue
                self.records[key].valid = False
            # No file deletion inside the snapshot/ownership lock. Until the
            # trash really disappears its full size remains charged.
            try:
                _remove(trash)
            except OSError:
                with self._lock:
                    trash.rename(path)
                    self.retired.add(key)
                continue
            with self._lock:
                self.retired.discard(key)
                self.used -= self.records.pop(key).size
                self.trimmed += 1
                count += 1
        with self._lock:
            if self.used+self.reserved+required <= self.limit*.8 or not self.records:
                self.draining = False

    def reserve(self, amount):
        if amount <= 0:
            raise ValueError("Invalid workspace reservation")
        self.trim(amount)
        free = shutil.disk_usage(self.root).free
        with self._lock:
            ceiling = self.limit*.9 if self.draining else self.limit
            if not self.reconciled or self.used+self.reserved+amount > ceiling:
                raise Full("Storage ceiling or active simulator references")
            if free < self.free_space+self.reserved+amount:
                raise Full("Low free space on the simulator drive")
            self.reserved += amount

    def release_space(self, amount):
        with self._lock:
            self.reserved -= amount
            if self.reserved < 0:
                raise AssertionError("Unbalanced reservation")

    @contextmanager
    def building_index(self):
        """Account for staged airport offsets in the same output budget."""
        def disk():
            return sum(_size(p.stat().st_size) for p in self.index.iterdir())
        before = disk()
        self.reserve(32 * MiB)
        try:
            yield self.index
        finally:
            with self._lock:
                self.used += disk()-before
                self.release_space(32 * MiB)

    def write(self, cell, key, level, result, context, details, check=lambda: None):
        """Single staging reservation, immutable publication and a pin for the inbox."""
        protection = _protection(details)
        fields = dict(key=key, lat=cell.lat, lon=cell.lon, altitude=result.altitude, level=level,
                      texture=len(result.dds), geometry=len(result.obj), triangles=result.triangles)
        info = {"version": VERSION, "row": fields, "context": context, "inputs": details,
                "obj": _digest(result.obj), "dds": _digest(result.dds)}
        manifest = _serialize(info)
        if len(manifest) > 16384:
            raise ValueError("Manifest too large")
        asset = bytes.fromhex(_digest(manifest)[:32])
        row = Row(asset=asset, **fields)
        row.pack()
        dest = self.folder(asset)
        if asset in self.records:
            valid = self.verify(asset)
            with self._lock:
                if not valid:
                    self.records[asset].valid = False
                    self.retired.add(asset)
                    raise Full("Damaged mesh still referenced")
                self.retired.discard(asset)
                return self.protect(asset)
        files = (result.obj, result.dds, manifest)
        size = BLOCK + sum(_size(len(data)) for data in files)
        staging = self.tiles / (".work-" + uuid.uuid4().hex)
        self.reserve(size)
        try:
            staging.mkdir()
            stamps = []
            for name, data in zip(FILES, files):
                with (staging / name).open("xb") as f:
                    for start in range(0, len(data), 1 << 20):
                        check()
                        chunk = memoryview(data)[start:start+(1 << 20)]
                        if f.write(chunk) != len(chunk):
                            raise OSError("Incomplete mesh write")
                    f.flush()
                    os.fsync(f.fileno())
                stamp = (staging / name).stat()
                stamps.append((stamp.st_ino, stamp.st_mtime_ns, len(data)))
            check()
            _check_folder(staging)
            for name, stamp in zip(FILES, stamps):
                st = (staging / name).stat()
                if (st.st_ino, st.st_mtime_ns, st.st_size) != stamp:
                    raise OSError("Staged mesh changed before publication")
            if shutil.disk_usage(self.root).free < self.free_space:
                raise Full("Simulator drive filled during conversion")
            with self._lock:
                if self.used + self.reserved > self.limit:
                    raise Full("Storage ceiling changed")
                staging.rename(dest)
                self.records[asset] = Record(row, context, size, info["obj"], info["dds"],
                                             protection=protection)
                self.used += size
                self.queued.add(asset)
            return row
        finally:
            try:
                if staging.exists():
                    _remove(staging)
            finally:
                self.release_space(size)
