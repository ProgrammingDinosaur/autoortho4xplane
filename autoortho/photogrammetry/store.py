"""Bounded session workspace. Never reuse paths for modified X-Plane objects.

A worker restart adopts explicitly reported live objects. Unclaimed files
from a previous session are collected only after a complete plugin snapshot.
No source packet or reusable provider download database is written to disk.
"""
from collections import Counter, OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import uuid

from .bc1 import LIT_DIRECTIVE, LIT_FILE, LIT_SIZES, night_sizes
from .cache_paths import checked_file, lock_file, read_file, write_marker
from .install import NAME, OWNER, SetupError, plain
from .options import MiB
from .protocol import Row, WholeRow, atomic


VERSION = 1
MARKER = ".autoortho-photo"
FILES = ("mesh.obj", "texture.dds", "manifest.json")
LIT_FILES = (*FILES, LIT_FILE)
DISK_FLOOR = 2 << 30
# Trim in small batches before writers hit the ceiling. A replacement
# can use the last five percent until the plugin releases its predecessor.
HIGH_WATER = .90
WRITE_LIMIT = .95
CONTROL = 2 * MiB
ASSET_ID = re.compile(r"pg-([0-9a-f]{32})")
TEMP_ID = re.compile(r"\.work-([0-9a-f]{32})")
AUX_ID = re.compile(r"[0-9a-f]{64}\.idx")
BLOCK = 4096


class Full(Exception):
    """Output cannot currently accept another immutable revision."""


class WorkspaceBusy(Full):
    """Another thread is moving this asset. Retain its persistent candidate."""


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
        write_marker(marker, OWNER.encode("ascii"))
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
    refined: bool = False
    deep: bool = False
    partial: bool = False
    version: int = 0
    progress: tuple = ()
    source_epoch: int = 0
    lift: bytes = b""
    fine: int = 0
    lit_hash: str = ""

    @property
    def files(self):
        return LIT_FILES if self.lit_hash else FILES

    @property
    def displayed_level(self):
        return self.fine or (20 if self.deep else 19 if self.refined else self.row.level)


def _fine(inputs):
    first, second = inputs.get("level21_children", 0), inputs.get("level22_children", 0)
    parent = inputs.get("level20_children")
    if (type(parent) is int and 1 <= parent <= 8 and type(first) is int and 1 <= first <= 8
            and type(second) is int and 0 <= second <= 4):
        return 22 if second else 21
    return 0


def _alignment(inputs):
    from .elevation import MAX_CODE, SIDE
    epoch = inputs.get("epoch")
    data = inputs.get("ground_dm")
    if type(epoch) is not int or not isinstance(data, str) or len(data) != SIDE*SIDE*2:
        return {}
    try:
        values = bytes.fromhex(data)
    except ValueError:
        return {}
    if len(values) != SIDE*SIDE or max(values) > MAX_CODE:
        return {}
    return dict(source_epoch=epoch, lift=values)


def _progress(inputs):
    """Small, optional resume hint for a partial model. Never trust a path."""
    if not isinstance(inputs, dict) or not inputs.get("preview"):
        return ()
    epoch = inputs.get("epoch")
    preview, applied = inputs["preview"], inputs.get("applied")
    if (type(epoch) is not int or epoch <= 0
            or not all(isinstance(codes, (tuple, list)) and len(codes) <= limit and
                       all(type(i) is int and 0 <= i < 16 for i in codes)
                       and len(set(codes)) == len(codes) for codes, limit in ((preview, 12), (applied, 2)))
            or bool(applied) != bool(inputs.get("level19_children"))):
        return ()
    progress = epoch, tuple(preview), tuple(applied)
    if inputs.get("level20_children") or "preview_deep" in inputs:
        count, deep = inputs.get("level20_children"), inputs.get("preview_deep")
        if (type(count) is not int or not 1 <= count <= 8 or not isinstance(deep, (tuple, list))
                or len(deep) != 2 or not all(type(i) is int for i in deep)
                or deep[0] not in applied or not 0 <= deep[1] < 4):
            return ()
        return (*progress, tuple(deep))
    return progress


def _protection(inputs):
    if not isinstance(inputs, dict):
        raise ValueError("Invalid mesh inputs")
    return inputs.get("airport"), inputs.get("water")


def _check_folder(folder, incomplete=False):
    plain(folder)
    names = {p.name for p in folder.iterdir()}
    if names - set(LIT_FILES):
        raise SetupError("Unrecognized mesh files. The workspace was left untouched.")
    if not incomplete and not set(FILES) <= names:
        raise ValueError("Incomplete mesh")
    for name in names:
        plain(folder / name, directory=False)
    return BLOCK + sum(_size((folder / n).stat().st_size) for n in names)


def _remove(folder):
    _check_folder(folder, incomplete=True)
    for name in LIT_FILES:
        (folder / name).unlink(missing_ok=True)
    folder.rmdir()


def drawn(head):
    """Bytes of a model's shape on the graphics card, from the start of its OBJ8 file.

    A point has eight numbers and an index is one. The text takes about twice
    as much. Counted like that, a third of the memory stayed unused.
    """
    counts = re.search(rb"\nPOINT_COUNTS (\d+) 0 0 (\d+)\n", head)
    if not counts:
        raise ValueError("Not a mesh file")
    return 32*int(counts[1])+4*int(counts[2])


def _kind(inputs, day):
    """Class of the catalog row and the sizes that a night texture may have."""
    return (WholeRow, night_sizes(day)) if "joined" in inputs else (Row, LIT_SIZES.get(day, ()))


def _manifest(folder, key):
    manifest = folder / "manifest.json"
    if manifest.stat().st_size > 16384:
        raise ValueError("Invalid mesh manifest")
    info = json.loads(manifest.read_bytes())
    if (not isinstance(info, dict) or info.get("version") != VERSION or
            _digest(_serialize(info))[:32] != key.hex()):
        raise ValueError("Mismatched mesh manifest")
    return info


def _read(folder, key):
    size = _check_folder(folder)
    info = _manifest(folder, key)
    with (folder / FILES[0]).open("rb") as file:
        size_on_card = drawn(file.read(256))
    day = (folder / FILES[1]).stat().st_size
    kind, nights = _kind(info["inputs"], day)
    row = kind(asset=key, **info["row"])
    lit = info.get("lit", "")
    has_lit = (folder / LIT_FILE).is_file()
    lit_size = (folder / LIT_FILE).stat().st_size if has_lit else 0
    if has_lit != ("lit" in info) or (has_lit and (
            not isinstance(lit, str) or not re.fullmatch("[0-9a-f]{64}", lit)
            or lit_size not in nights)):
        raise ValueError("Invalid night texture")
    if ((folder / FILES[0]).stat().st_size != row.geometry or
            day + lit_size != row.texture):
        raise ValueError("Truncated asset")
    return _record(row, info, size, size_on_card)


def _record(row, info, size, size_on_card):
    # The manifest has the bytes of the file. The catalog counts those on the card.
    row = replace(row, geometry=size_on_card)
    row.pack()
    return Record(row, info["context"], size, info["obj"], info["dds"], lit_hash=info.get("lit", ""),
                  protection=_protection(info["inputs"]), refined=bool(info["inputs"].get("level19_children")),
                  deep=bool(info["inputs"].get("level20_children")),
                  partial=bool(info["inputs"].get("preview")), version=info["inputs"].get("version", 0),
                  progress=_progress(info["inputs"]), fine=_fine(info["inputs"]),
                  **_alignment(info["inputs"]))


def workspace_lock(path, *, create=True):
    """An exclusive, nonblocking lease, closed by the owner."""
    return lock_file(path, create=create)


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
        self.removing = set()  # Folders a thread is deleting right now.
        self._trash = OrderedDict()  # Incomplete deletions, still charged but never published.
        self.queued = set()
        self.readers = Counter()
        self._publishing = set()
        self.cache_reserved = 0  # Planned writes to a persistent store on this volume.
        self.cancel_save = threading.Event()
        self.kept = frozenset()  # Models that joined ones stand for.
        self.exchanges = frozenset()  # (key, level) of space-saving replacements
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
                    try:
                        _remove(path)
                    except OSError:
                        self._trash[path] = _check_folder(path, incomplete=True)
                        self.used += self._trash[path]
                    continue
                match = ASSET_ID.fullmatch(path.name)
                if not match:
                    raise SetupError("Unexpected file in mesh workspace")
                key = bytes.fromhex(match[1])
                try:
                    record = _read(path, key)
                except (ValueError, TypeError, KeyError, RecursionError, OSError):
                    size = _check_folder(path, incomplete=True)
                    try:
                        _manifest(path, key)
                    except (ValueError, RecursionError, OSError):
                        # A pg-* name alone does not authorize cleanup.
                        self.used += size
                        continue
                    record = Record(None, "", size, "", "", valid=False)
                    self.retired.add(key)  # Still pinned until the simulator lets go.
                self.records[key] = record
                self.used += record.size
                self.unclaimed.add(key)
        except Exception:
            self.close()
            raise

    def _claim(self):
        self._lease = workspace_lock(self.root / ".worker.lock")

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
            return self.queued | self.owned | self.offered.keys() | self.readers.keys() | self.kept

    def borrow(self, asset, *, retired=False):
        """A save or verification holds its own reference, independent of the inbox."""
        with self._lock:
            rec = self.records.get(asset)
            if (not self.reconciled or not rec or not rec.valid or asset in self.removing
                    or asset in self.unclaimed or asset in self.retired and not retired):
                return None
            self.readers[asset] += 1
            return rec

    def give_back(self, asset):
        with self._lock:
            if self.readers[asset] <= 0:
                raise AssertionError("Unbalanced workspace reader")
            self.readers[asset] -= 1
            if not self.readers[asset]:
                del self.readers[asset]

    def verify(self, asset):
        rec = self.records.get(asset)
        if not rec or not rec.valid:
            return False
        path = self.folder(asset)
        try:
            return (_read(path, asset).row == rec.row and
                    _hash_file(path / FILES[0]) == rec.obj_hash and
                    _hash_file(path / FILES[1]) == rec.dds_hash and
                    (not rec.lit_hash or _hash_file(path / LIT_FILE) == rec.lit_hash))
        except (OSError, ValueError, SetupError, KeyError, TypeError, RecursionError):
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

    def _discard(self, path, size):
        try:
            _remove(path)
        except (OSError, SetupError):
            # Some members may already be gone. Never rename it back to pg-*.
            with self._lock:
                self._trash[path] = size
            return False
        with self._lock:
            self.used -= size
            self.trimmed += 1
        return True

    def trim(self, required=0, all_unused=False, maximum=24):
        with self._lock:
            if not self.reconciled:
                return
            if self.used+self.reserved+required >= self.limit*HIGH_WATER:
                self.draining = True
            if not all_unused and not self.draining and not self.retired and not self._trash:
                return
            pending = [self._trash.popitem(last=False) for _ in range(min(maximum, len(self._trash)))]
            keys = list(self.records)
        count = 0
        for path, size in pending:
            if self._discard(path, size):
                count += 1
        for key in keys:
            if count >= maximum:
                break
            with self._lock:
                if not self.reconciled:
                    break
                if (key in self.queued or key in self.owned or key in self.offered or key in self.kept
                        or key in self.readers or key in self.removing or key in self._publishing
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
                except (OSError, SetupError):
                    continue  # Never fail the model that is being saved.
                self.removing.add(key)
                self.records[key].valid = False
                size = self.records[key].size
            # No file deletion inside the snapshot/ownership lock. Until the
            # trash really disappears its full size remains charged.
            if self._discard(trash, size):
                count += 1
            with self._lock:
                self.removing.discard(key)
                self.retired.discard(key)
                self.records.pop(key)
        with self._lock:
            if (self.used+self.reserved+required <= self.limit*.8 or not self.records
                    or count < maximum and self.used+self.reserved+required < self.limit*HIGH_WATER):
                self.draining = False

    def reserve(self, amount, *, allow_trim=True, exchange=None):
        if amount <= 0:
            raise ValueError("Invalid workspace reservation")
        # Old models from the last flight can wait for the maintenance pass.
        # A new model only deletes some of them when it needs their space.
        if allow_trim and (self.draining or self.used+self.reserved+amount >= self.limit*HIGH_WATER):
            self.trim(amount)
        free = shutil.disk_usage(self.root).free
        with self._lock:
            if not allow_trim and (self.draining or self.used+self.reserved+amount >= self.limit*HIGH_WATER):
                raise Full("No spare space for optional detail")
            # The builder preflights up to 52 MiB before it has a file
            # to identify. Actual writes and restores always pass a bool.
            if exchange is None:
                exchange = bool(self.exchanges)
            ceiling = self.limit if exchange else self.limit*WRITE_LIMIT
            if not self.reconciled or self.used+self.reserved+amount > ceiling:
                raise Full("Storage ceiling or active simulator references")
            if free < self.free_space+self.reserved+self.cache_reserved+amount:
                if self.cache_reserved:
                    self.cancel_save.set()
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
        self.reserve(32 * MiB, exchange=False)
        try:
            yield self.index
        finally:
            with self._lock:
                self.used += disk()-before
                self.release_space(32 * MiB)

    def write(self, cell, key, level, result, context, details, check=lambda: None):
        """Single staging reservation, immutable publication and a pin for the inbox."""
        protection = _protection(details)
        lit = getattr(result, "lit", b"")
        if bool(lit) != (LIT_DIRECTIVE in result.obj[:128]):
            raise ValueError("Night material and texture disagree")
        kind, nights = _kind(details, len(result.dds))
        if lit and len(lit) not in nights:
            raise ValueError("Unexpected night texture size")
        fields = dict(key=key, lat=cell.lat, lon=cell.lon, altitude=result.altitude, level=level,
                      texture=len(result.dds)+len(lit), geometry=len(result.obj), triangles=result.triangles)
        if getattr(result, "high", 0.) > getattr(result, "low", 0.):
            fields["low"], fields["high"] = result.low, result.high
        if getattr(result, "town_faces", 0):
            fields["town_faces"] = result.town_faces
        if getattr(result, "occupied", 15) != 15:
            fields["quarters"] = result.occupied
        info = {"version": VERSION, "row": fields, "context": context, "inputs": details,
                "obj": _digest(result.obj), "dds": _digest(result.dds)}
        if lit:
            info["lit"] = _digest(lit)
        manifest = _serialize(info)
        if len(manifest) > 16384:
            raise ValueError("Manifest too large")
        asset = bytes.fromhex(_digest(manifest)[:32])
        row = kind(asset=asset, **fields)
        replace(row, geometry=drawn(result.obj[:256])).pack()
        files = ((FILES[0], result.obj), (FILES[1], result.dds), (FILES[2], manifest))
        if lit:
            files += ((LIT_FILE, lit),)
        lengths = {name: len(data) for name, data in files}

        def pieces(data):
            for start in range(0, len(data), 1 << 20):
                yield memoryview(data)[start:start+(1 << 20)]

        with self._publication(asset):
            if asset in self.records:
                return self._reuse(row, manifest, check)
            size = BLOCK + sum(_size(n) for n in lengths.values())
            try:
                self.reserve(size, exchange=kind is Row and (key, level) in self.exchanges)
            except Full:
                if not lit or kind is WholeRow:
                    raise
                # A temporary day-only fallback has its own identity.
                check()
                plain_day = replace(result, obj=result.obj.replace(LIT_DIRECTIVE, b"", 1), lit=b"")
                return self.write(cell, key, level, plain_day, context, details, check)
            return self._stage(row, info, size, lengths, ((name, pieces(data)) for name, data in files), check)

    @staticmethod
    def _check_destination(dest):
        if os.path.lexists(dest):
            raise FileExistsError(f"Unrecognized model at {dest.name}. Back up that folder before moving it aside.")

    @contextmanager
    def _publication(self, asset):
        with self._lock:
            if asset in self._publishing or asset in self.removing:
                raise WorkspaceBusy("Another publication is in progress")
            self._publishing.add(asset)
        try:
            if asset not in self.records:
                self._check_destination(self.folder(asset))
            yield
        finally:
            with self._lock:
                self._publishing.discard(asset)

    def _reuse(self, row, manifest, check, meta=None):
        asset = row.asset
        rec = self.borrow(asset, retired=True)
        if not rec:
            raise Full("Workspace object unavailable")
        try:
            folder = self.folder(asset)
            try:
                plain(folder)
                with read_file(folder / FILES[2]) as stream:
                    if replace(rec.row, geometry=row.geometry) != row or stream.read(len(manifest)+1) != manifest:
                        raise Full("Conflicting workspace identity")
            except (OSError, SetupError) as exc:
                raise Full("Conflicting workspace identity") from exc
            if meta:
                from .cache_format import verify_existing
                try:
                    verify_existing(folder, meta, check)
                except (OSError, ValueError, SetupError) as exc:
                    if isinstance(exc, InterruptedError):
                        raise
                    # A conflicting output folder says nothing about the
                    # persistent model. Never replace files pinned by XPLM.
                    with self._lock:
                        rec.valid = False
                        self.retired.add(asset)
                    raise Full("Conflicting workspace model") from exc
            elif not self.verify(asset):
                with self._lock:
                    rec.valid = False
                    self.retired.add(asset)
                raise Full("Damaged mesh still referenced")
            check()
            with self._lock:
                if not self.reconciled or not rec.valid:
                    raise Full("Workspace ownership changed")
                self.retired.discard(asset)
                return self.protect(asset)
        finally:
            self.give_back(asset)

    def restore(self, meta, contents, check=lambda: None):
        """Consume validated, bounded iterators directly into the simulator folder."""
        row = meta.row
        with self._publication(row.asset):
            check()
            if row.asset in self.records:
                return self._reuse(row, meta.manifest, check, meta), True
            lengths = dict(zip((FILES[0], FILES[1], LIT_FILE), meta.sizes))
            lengths[FILES[2]] = len(meta.manifest)
            size = BLOCK + sum(_size(n) for n in lengths.values())
            self.reserve(size, exchange=(row.key, row.level) in self.exchanges)
            return self._stage(row, meta.info, size, lengths, contents, check), False

    def _stage(self, row, info, size, lengths, contents, check):
        asset = row.asset
        dest = self.folder(asset)
        staging = self.tiles / (".work-" + uuid.uuid4().hex)
        staged = False
        try:
            staging.mkdir()
            staged = True
            stamps, head = {}, b""
            for name, blocks in contents:
                if name not in lengths or name not in LIT_FILES or name in stamps:
                    raise ValueError("Unexpected model member")
                path = staging / name
                with path.open("xb") as f:
                    for chunk in blocks:
                        check()
                        if name == FILES[0] and len(head) < 256:
                            head += bytes(chunk[:256])
                        if f.write(chunk) != len(chunk):
                            raise OSError("Incomplete mesh write")
                    f.flush()
                    if not isinstance(row, WholeRow):  # Its parts are safe, and it is checked before it is used again.
                        os.fsync(f.fileno())
                    checked_file(path, f)
                    stamp = os.fstat(f.fileno())
                    stamps[name] = stamp.st_ino, stamp.st_mtime_ns
            check()
            if stamps.keys() != lengths.keys() or _check_folder(staging) != size:
                raise ValueError("Incomplete staged model")
            for name, stamp in stamps.items():
                st = (staging / name).stat()
                if (st.st_ino, st.st_mtime_ns) != stamp or st.st_size != lengths[name]:
                    raise OSError("Staged mesh changed before publication")
            if shutil.disk_usage(self.root).free < self.free_space:
                raise Full("Simulator drive filled during conversion")
            rec = _record(row, info, size, drawn(head[:256]))
            check()
            with self._lock:
                if not self.reconciled or self.used + self.reserved > self.limit:
                    raise Full("Workspace constraints changed")
                self._check_destination(dest)
                staging.rename(dest)
                staged = False
                self.records[asset] = rec
                self.used += size
                self.queued.add(asset)
            return rec.row
        finally:
            try:
                if staged:
                    _remove(staging)
            except (OSError, SetupError):
                # Keep the original failure and account for the leftover.
                with self._lock:
                    self._trash[staging] = size
                    self.used += size
            finally:
                self.release_space(size)
