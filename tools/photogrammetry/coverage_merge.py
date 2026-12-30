"""Optional leaf-only union cache. The source nodes remain authoritative."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import hashlib
import struct

import numpy as np
import shapely as sh


def update(check, x, y, data):
    check.update(struct.pack("<III", x, y, len(data)))
    check.update(data)


def _morton(x, y, z):
    # Interleave the high bits so neighboring blocks reach the same merge batch.
    result = 0
    for shift in range(z-1, max(-1, z-16), -1):
        result = (result << 2) | ((x >> shift) & 1)*2 | ((y >> shift) & 1)
    return result << (2*max(0, 15-z))


def _combine(z, unit, rows, target):
    rows.sort()
    check = hashlib.sha256()
    for x, y, data in rows:
        update(check, x, y, data)
    coords = np.array([(x, y) for x, y, _ in rows], dtype=np.int64)
    shapes = sh.from_wkb([data for _,_,data in rows])
    x, y = coords.T
    scale = 1 << z
    boxes = sh.box(x/scale, y/scale, (x+1)/scale, (y+1)/scale)
    if (np.any(sh.is_empty(shapes)) or not np.all(sh.is_valid(shapes))
            or not np.all(sh.covers(boxes, shapes))):
        raise ValueError("Invalid leaf in merge batch")
    full = sh.covers(shapes, boxes)
    if z < target and not np.all(full):
        raise ValueError("Incomplete interior leaf")
    # Only equal-size exact grid boxes have guaranteed matching edges.
    # Partial meshes can have different vertices along a shared border.
    if full.all() and hasattr(sh, "coverage_union_all"):
        area = sh.coverage_union_all(boxes)
    else:
        area = sh.union_all(shapes)
    if area.is_empty or not area.is_valid:
        raise ValueError("Invalid leaf union")
    data = sh.to_wkb(area)
    check.update(data)
    center = len(rows)//2
    return (z, unit, _morton(int(x[center]), int(y[center]), z), len(rows), check.digest(), data)


class Premerge:
    """Queue committed leaves for exact spatial unions off the SQLite thread."""

    def __init__(self, db, target):
        self.db = db
        self.target = target
        self.pool = ThreadPoolExecutor(2, thread_name_prefix="world-union")
        self.pending = deque()
        self.groups = {}
        self.count = 0
        self.merged = self.submitted = self.written = 0

    def prepare(self, nodes, done):
        # One bundle id per spatial neighborhood, unique within this level.
        # IDs cannot be reused across a restart because done only increases.
        tagged = []
        for z, x, y, branch, data in nodes:
            unit = None
            if branch is None:
                key = z, x >> 8, y >> 8
                if key not in self.groups:
                    self.groups[key] = (done*64+len(tagged), [])
                unit, rows = self.groups[key]
                rows.append((x, y, data))
                self.count += 1
                self.submitted += 1
            tagged.append((z, x, y, branch, data, unit))
        return tagged

    def committed(self, *, drain=False):
        # Bound resident geometry regardless of how scattered the requests are.
        if drain or self.count >= 2048:
            for (z, _, _), (unit, rows) in self.groups.items():
                if len(rows) >= 8:
                    self.pending.append(self.pool.submit(_combine, z, unit, rows, self.target))
            self.groups.clear()
            self.count = 0
        ready = []
        while self.pending and (drain or len(self.pending) > 48 or self.pending[0].done()):
            ready.append(self.pending.popleft().result())
        if ready:
            with self.db:
                self.db.executemany("INSERT INTO unions VALUES (?,?,?,?,?,?)", ready)
            self.written += len(ready)
            self.merged += sum(item[3] for item in ready)

    def close(self):
        try:
            self.committed(drain=True)
        finally:
            self.pool.shutdown(wait=True)


class Cached:
    """Verify each source group during the normal ordered export traversal."""

    def __init__(self, db, last):
        self.db, self.last = db, last
        self.checks = {(z, unit): [hashlib.sha256(), 0] for z, unit in db.execute(
            "SELECT z,unit FROM unions WHERE z<=?", (last,))}

    def contains(self, z, unit, x, y, data):
        state = self.checks.get((z, unit))
        if state is None:
            return False
        update(state[0], x, y, data)
        state[1] += 1
        return True

    def areas(self):
        cursor = self.db.execute("""SELECT z,unit,n,digest,area FROM unions
            WHERE z<=? ORDER BY region,z,unit""", (self.last,))
        for z, unit, n, digest, data in cursor:
            check, count = self.checks.pop((z, unit))
            check.update(data)
            if count != n or check.digest() != digest:
                raise ValueError("Cached geometry differs from verified leaves")
            shape = sh.from_wkb(data)
            if shape.is_empty or not shape.is_valid:
                raise ValueError("Invalid cached area")
            yield shape
