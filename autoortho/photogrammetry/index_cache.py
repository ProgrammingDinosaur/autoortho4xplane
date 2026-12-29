"""Local, disposable caches for the building service. Never touch installed scenery."""
from dataclasses import dataclass
import hashlib
import re
import shutil
import time
import zlib

from . import building_dsf as dsf, placement_index as pi
from .install import SetupError, plain
from .protocol import atomic

BAD_DATA = (OSError, ValueError, SetupError, OverflowError)
MEMBER = re.compile(r"[0-9a-f]{64}\.bin")
FLOOR = 2 << 30


def folder(path):
    if not plain(path, optional=True):
        path.mkdir(exist_ok=True)
        plain(path)


def read(path, limit):
    plain(path, directory=False)
    if not 0 < path.stat().st_size <= limit:
        raise ValueError("Invalid index file size")
    with path.open("rb") as stream:
        data = stream.read(limit+1)
    if not 0 < len(data) <= limit:
        raise ValueError("Index file changed")
    return data


def write(path, data):
    plain(path.parent)
    plain(path, directory=False, optional=True)
    atomic(path, data, durable=True)


class Blocks:
    """Only regular, hash-named files under the dedicated cache count toward eviction."""

    def __init__(self, path, budget):
        self.path = path
        self.budget = budget

    def get(self, key, limit):
        if not MEMBER.fullmatch(key+".bin"):
            raise ValueError("Invalid cache key")
        if plain(self.path, optional=True):
            path = self.path/(key+".bin")
            if plain(path, directory=False, optional=True):
                return read(path, limit)

    def put(self, key, data, check):
        if not MEMBER.fullmatch(key+".bin") or len(data) > self.budget:
            raise ValueError("Invalid cache entry")
        folder(self.path)
        if shutil.disk_usage(self.path).free < FLOOR + len(data):
            raise OSError("Low space for optional index")
        target = self.path/(key+".bin")
        files = []
        total = len(data)
        for i, path in enumerate(self.path.iterdir()):
            if not i % 128:
                check()
            if path == target or not MEMBER.fullmatch(path.name):
                continue
            plain(path, directory=False)
            st = path.stat()
            files.append((st.st_mtime_ns, path, st.st_size))
            total += st.st_size
        for _, path, size in sorted(files):
            if total <= self.budget:
                break
            check()
            plain(path, directory=False)
            path.unlink()
            total -= size
        check()
        write(target, data)


def _key(layer, bounds):
    # Earlier private windows classified building.fac only as a veto.
    return hashlib.sha256(b"facades-2" + layer.key() + (
        pi.WINDOW.pack(*bounds, 0, 0) if bounds is not None else b"terrain")).hexdigest()


def _seal(data):
    compressed = zlib.compress(data, level=1)
    return hashlib.sha256(compressed).digest() + compressed


def _unseal(data, limit):
    if data is None or hashlib.sha256(data[32:]).digest() != data[:32]:
        raise ValueError("Missing or damaged private index")
    return pi.inflate(data[32:], limit)


@dataclass
class Pending:
    layer: pi.Layer
    bounds: tuple
    rows: list
    terrain: tuple | None
    native: bool

    def cost(self):
        # Bound references held after an inventory leaves scope, including all veto corners.
        return (len(self.rows)*256 + sum(len(r.points) for r in self.rows)*160
                + (self.terrain[0].nbytes if self.terrain is not None else 0))

    def save(self, cache, check):
        check()
        if self.native:
            dem = (pi.encode_ground(self.layer, self.terrain) if self.terrain is not None
                   else self.layer.key() + b"no posts")
            cache.put(_key(self.layer, None), _seal(dem), check)
        check()
        raw = pi.encode(self.layer, self.bounds, self.rows, check)
        cache.put(_key(self.layer, self.bounds), _seal(raw), check)


class InventoryCache:
    """Match each active lower layer separately. Any miss retains the normal DSF path."""

    def __init__(self, root, *, remote=None, enqueue=None):
        self.private = Blocks(root/"private", 256 << 20)
        self.remote = remote
        self.enqueue = enqueue
        self.reset()

    def reset(self):
        self.started = time.monotonic()
        self.elapsed_ms = self.decoded = self.reused = self.shared = self.templates = 0

    def finish(self):
        self.elapsed_ms = round(1000*(time.monotonic()-self.started), 1)

    def _posts(self, layer, grids):
        if layer.role != "native" or grids is None or layer.tile in grids:
            return
        raw = _unseal(self.private.get(_key(layer, None), pi.MAX_DEM+65536), pi.MAX_DEM)
        if raw != layer.key() + b"no posts":
            grids[layer.tile] = pi.decode_ground(layer, raw)

    def placements(self, item, bounds, check, grids):
        tile, path, role, stamp = item
        layer = pi.identify(tile, path, role, stamp, check)
        check()
        try:
            blob = self.private.get(_key(layer, bounds), pi.MAX_TABLE+65536)
            if blob is not None:
                data = _unseal(blob, pi.MAX_TABLE)
                rows = pi.decode(layer, bounds, data, check)
                self._posts(layer, grids)
                pi.confirm(path, stamp)
                self.reused += 1
                return rows
        except BAD_DATA:
            pass
        if self.remote is not None:
            try:
                found = self.remote(layer, bounds)
                if found:
                    block, rules = found
                    rows = pi.decode(layer, bounds, block, check, rules)
                    self._posts(layer, grids)
                    pi.confirm(path, stamp)
                    self.shared += 1
                    self.templates += int(rules is not None)
                    return rows
            except BAD_DATA:
                pass
        self.decoded += 1
        native = role == "native" and grids is not None and tile not in grids
        rows = dsf.placements(path, tile, role, bounds, check, ground=grids)
        pi.confirm(path, stamp)
        if self.enqueue is not None:
            try:
                self.enqueue(Pending(layer, bounds, rows, grids.get(tile) if native else None, native))
            except BAD_DATA:
                pass
        return rows
