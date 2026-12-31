"""Read-only protection of active X-Plane airport geometry.

Build one compact offset index per apt.dat revision off the simulator thread.
Only parse polygons near the visible cells. Never alter scenery_packs.ini.
"""
from collections import defaultdict
from functools import lru_cache
import hashlib
import math
import os
from pathlib import Path
import re
import struct
import tempfile

import numpy as np
import shapely
from shapely.geometry import LineString, Point, Polygon

from .geo import axes, distance, wrap
from .rocktree import Unavailable

HEADER = re.compile(rb"(?:^|\n)(?:1|16|17)[ \t]+[^\n]+")
ANCHOR = re.compile(rb"\n(?:100|101|102|11[1-6]|14|19|18|1300)[ \t]+[^\n]+")
MAX_APT = 32 << 20
# A declared boundary already excludes the airport. Extra clearance for
# sampling and registration should not remove an entire city block next to it.
# Keep larger clearances for uncertain polygons, paving, runways and pads.
BOUNDARY_MARGIN = 8.
FALLBACK_MARGIN = 35.


def covered_blocks(cell, protected):
    """L18 footprints safely inside a protected airport, in octree order.

    Keep a full tenth of the *parent cell* on every side for registration
    error and overlap. A boundary intersection, a hole or uncertain coverage
    retains the original work. Never use this hint as the airport cut.
    """
    if protected is None or abs(cell.lat) > 85:
        return ()
    w, h = cell.size
    k = np.arange(16)
    x = ((k//4 & 1)*2 + (k & 1) - 1.5)*w/4
    z = -((k//8)*2 + (k//2 & 1) - 1.5)*h/4
    a, b = (.125+.1)*w, (.125+.1)*h
    boxes = shapely.box(x-a, z-b, x+a, z+b)
    return tuple(np.flatnonzero(shapely.covers(protected, boxes)).tolist())


def active_paths(xplane, mounts=()):
    xp = Path(xplane)
    packs = xp / "Custom Scenery" / "scenery_packs.ini"
    default = xp / "Global Scenery" / "Global Airports"
    paths = []
    if not packs.is_file():
        raise Unavailable("Missing scenery_packs.ini")
    default_seen = False
    excluded = {os.path.normcase(os.path.abspath(p)) for p in mounts}
    for line in packs.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if not line.startswith("SCENERY_PACK "):
            continue
        name = line[13:].strip()
        if name == "*GLOBAL_AIRPORTS*":
            pack = default
            default_seen = True
        else:
            pack = xp / name
        normalized = os.path.normcase(os.path.abspath(pack))
        if (not name or any(normalized == m or normalized.startswith(m + os.sep) for m in excluded)
                or pack.name.lower().startswith(("z_ao_", "y_ao_"))):
            continue
        path = pack / "Earth nav data" / "apt.dat"
        if path.is_file() and path not in paths:
            paths.append(path)
    if not default_seen:
        path = default / "Earth nav data" / "apt.dat"
        if path.is_file() and path not in paths:
            paths.append(path)
    if not paths:
        raise Unavailable("No airport database")
    return paths


def _coordinates(fields, pos):
    lat, lon = float(fields[pos]), float(fields[pos+1])
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise ValueError("Bad airport coordinate")
    return lat, lon


def _index_record(block, start):
    header = block.split(b"\n", 1)[0].split()
    if len(header) < 5 or len(header[4]) > 64:
        return
    for match in ANCHOR.finditer(block):
        row = match.group().split()
        try:
            pos = {b"100": 9, b"101": 4, b"102": 2}.get(row[0], 1)
            lat, lon = _coordinates(row, pos)
        except (ValueError, IndexError):
            continue
        if len(block) > MAX_APT:
            raise ValueError("Airport record too large")
        return start, len(block), lat, lon, header[4]


def offsets(path, cooperate):
    """Bound the read window even for a single very large airport pack."""
    carry = b""
    with path.open("rb") as f:
        base = 0
        while True:
            cooperate()
            chunk = f.read(4 << 20)
            data = carry + chunk
            entries = [m.start() + int(data[m.start():m.start()+1] == b"\n")
                       for m in HEADER.finditer(data)]
            if not chunk:
                entries.append(len(data))
            for start, end in zip(entries, entries[1:]):
                item = _index_record(data[start:end], base + start)
                if item is not None:
                    yield item
            if not chunk:
                break
            used = entries[-1] if entries else 0
            carry = data[used:]
            base += used
            if len(carry) > MAX_APT:
                raise ValueError("Invalid airport record")


ROW = struct.Struct("<QIdd64s")
INDEX = struct.Struct("<4s32s")


def _read_index(path, folder, cooperate, budget, build=True):
    stat = path.stat()
    digest = hashlib.sha256(os.fsencode(str(path)) + struct.pack("<QQ", stat.st_size, stat.st_mtime_ns)).hexdigest()
    dest = folder / (digest + ".idx")
    data = None
    if dest.is_file() and INDEX.size <= dest.stat().st_size <= 32 << 20:
        raw = dest.read_bytes()
        magic, checksum = INDEX.unpack_from(raw)
        body = memoryview(raw)[INDEX.size:]
        if (magic == b"APT1" and len(body) % ROW.size == 0
                and hashlib.sha256(body).digest() == checksum):
            data = body
    if data is None:
        if not build:
            raise Unavailable("Airport index not built yet")
        budget[0] -= 4096 + INDEX.size
        if budget[0] < 0:
            raise ValueError("Airport index exceeds its disk reservation")
        folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=folder, prefix="apt-")
        try:
            with os.fdopen(fd, "wb") as f:
                hasher = hashlib.sha256()
                f.write(bytes(INDEX.size))
                for row in offsets(path, cooperate):
                    budget[0] -= ROW.size
                    if budget[0] < 0:
                        raise ValueError("Airport index exceeds its disk reservation")
                    packed = ROW.pack(*row)
                    hasher.update(packed)
                    f.write(packed)
                f.seek(0)
                f.write(INDEX.pack(b"APT1", hasher.digest()))
            after = path.stat()
            if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                raise Unavailable("Airport data changed during indexing")
            os.replace(name, dest)
        finally:
            Path(name).unlink(missing_ok=True)
        data = memoryview(dest.read_bytes())[INDEX.size:]
        if len(data) % ROW.size or hashlib.sha256(data).digest() != hasher.digest():
            raise ValueError("Cannot verify airport index")
    for start, length, lat, lon, code in ROW.iter_unpack(data):
        if (start + length > stat.st_size or not 0 < length <= MAX_APT
                or not -90 <= lat <= 90 or not -180 <= lon <= 180):
            raise ValueError("Bad airport offset")
        yield start, length, lat, lon, code.rstrip(b"\0")


class Airports:
    def __init__(self, paths, index_dir, cooperate=lambda: None, *, build=True):
        self.grid = defaultdict(list)
        self.stamps = {}
        # Each scenery revision has an independent bounded cache. An instance
        # method decorated at class level would retain old databases as keys.
        self._shapes = lru_cache(maxsize=128)(self._load_shapes)
        self._mask = lru_cache(maxsize=1024)(self._find_mask)
        seen = set()
        budget = [30 << 20]
        for path in paths:
            st = path.stat()
            self.stamps[path] = st.st_size, st.st_mtime_ns
            for start, size, lat, lon, code in _read_index(path, index_dir, cooperate, budget, build):
                if code in seen:
                    continue
                seen.add(code)
                self.grid[math.floor(lat), math.floor(wrap(lon))].append((lat, lon, path, start, size))
        if not seen:
            raise Unavailable("No usable airport records")
        self.count = len(seen)

    def current(self, paths):
        """The same packs with the same files. A reload would read them again."""
        if list(paths) != list(self.stamps):
            return False
        for path, stamp in self.stamps.items():
            st = path.stat()
            if (st.st_size, st.st_mtime_ns) != stamp:
                return False
        return True

    def start(self, at, place):
        """The named runway end or parking spot of an airport near this position."""
        code, runway, ramp = (place.get(k, "").encode() for k in ("airport", "runway", "ramp"))
        if not code or not (runway or ramp):
            return None
        y, x = math.floor(at[0]), math.floor(at[1])
        for a, b, path, start, size in [item for dy in (-1, 0, 1) for dx in (-1, 0, 1)
                                        for item in self.grid.get((y+dy, int(wrap(x+dx))), ())]:
            if distance(*at, a, b) > 15000:
                continue
            with path.open("rb") as f:
                f.seek(start)
                lines = f.read(size).splitlines()
            if not lines or lines[0].split()[4:5] != [code]:
                continue
            for line in lines:
                row = line.split()
                try:
                    if runway and row[:1] == [b"100"]:
                        for end in (8, 17):
                            if row[end] == runway:
                                return _coordinates(row, end+1)
                    elif ramp and row[:1] == [b"1300"] and line.split(None, 6)[6].strip() == ramp:
                        return _coordinates(row, 1)
                except (ValueError, IndexError):
                    continue
        return None

    @staticmethod
    def _load_shapes(path, start, size, lat, lon, margin):
        with path.open("rb") as f:
            f.seek(start)
            data = f.read(size)
        if len(data) != size:
            raise ValueError("Incomplete airport record")
        return parse(data, lat, lon, margin=margin)

    def _check(self, path):
        st = path.stat()
        if (st.st_size, st.st_mtime_ns) != self.stamps[path]:
            raise Unavailable("Airport data changed. Restart streaming")

    def mask(self, cell, *, margin=BOUNDARY_MARGIN):
        """Each area is asked for again by every quarter and every level of it."""
        geom, paths = self._mask(cell, margin)
        for path in paths:
            self._check(path)
        return geom

    def _find_mask(self, cell, margin):
        lat, lon = cell.lat, cell.lon
        cos_lat = math.cos(math.radians(lat))
        x_scale, y_scale = axes(lat)
        result, paths = [], set()
        radius = min(180, math.ceil(.3 / max(.001, cos_lat)))
        for y in range(math.floor(lat)-1, math.floor(lat)+2):
            for x in range(math.floor(lon)-radius, math.floor(lon)+radius+1):
                for a, b, path, start, length in self.grid.get((y, int(wrap(x))), ()):
                    if distance(lat, lon, a, b) > 25000:
                        continue
                    if path not in paths:
                        self._check(path)
                        paths.add(path)
                    try:
                        shapes = self._shapes(path, start, length, a, b, margin)
                    except (IndexError, ValueError, shapely.errors.GEOSException) as exc:
                        raise Unavailable("Cannot protect nearby airport") from exc
                    east, south = wrap(b - lon) * x_scale, (lat - a) * y_scale
                    for geom in shapes:
                        x0, y0, x1, y1 = geom.bounds
                        if (x0+east > 1300*cell.span or x1+east < -1300*cell.span
                                or y0+south > 650*cell.span or y1+south < -650*cell.span):
                            continue
                        result.append(shapely.affinity.translate(geom, xoff=east, yoff=south))
        if not result:
            return None, tuple(paths)
        geom = shapely.union_all(result)
        shapely.prepare(geom)
        return geom, tuple(paths)


def _curve(points, *, legacy=False):
    result = []
    for i, (p, handle) in enumerate(points):
        q, next_handle = points[(i+1) % len(points)]
        if handle is None and next_handle is None:
            result.append(p)
        else:
            a = p if handle is None else handle
            b = q if next_handle is None else 2 * q - next_handle
            steps = 16
            if not legacy:
                # Linear interpolation error on a cubic is bounded by
                # max |B''| / (8 * steps**2). Keep it below half a metre,
                # even for the long handles occasionally found in apt.dat.
                curvature = max(math.hypot(*(p-2*a+b)), math.hypot(*(q-2*b+a)))
                steps = max(steps, math.ceil(math.sqrt(1.5*curvature)))
                if steps > 128:
                    raise ValueError("Unbounded airport curve")
            for step in range(steps):
                t = step/steps
                s = 1 - t
                result.append(s*s*s*p + 3*s*s*t*a + 3*s*t*t*b + t*t*t*q)
    return result


def parse(data, lat, lon, *, margin=BOUNDARY_MARGIN):
    """Protect boundaries, strips and heliports. Use paving as a fallback."""
    width, height = axes(lat)

    def xy(row, index):
        a, b = _coordinates(row, index)
        return np.array([wrap(b - lon) * width, (lat - a) * height])

    def metres(raw, minimum=0.):
        value = float(raw)
        if not minimum <= value <= 10000.:
            raise ValueError("Invalid airport dimension")
        return value

    pads, airports, strips = [], [], []
    has_boundary = re.search(rb"\n130[ \t\r\n]", data) is not None
    target = None
    nodes, rings = [], []

    def finish():
        if nodes:
            raise ValueError("Open airport polygon")
        if rings:
            pad = FALLBACK_MARGIN
            if target is pads:
                # Without a declared boundary, conservatively enclose each
                # pavement and its control points. Airport packs can contain
                # thousands of taxiway arcs and intersecting holes.
                shape = shapely.multipoints(np.vstack(rings)).convex_hull
            else:
                shape = Polygon(rings[0], rings[1:])
                if shape.is_valid:
                    pad = max(BOUNDARY_MARGIN, margin)
                else:
                    shape = shapely.make_valid(shape)
            target.append(shape.buffer(pad))
            rings.clear()

    for raw in data.splitlines():
        row = raw.split()
        if not row:
            continue
        tag = row[0]
        if tag not in (b"111", b"112", b"113", b"114", b"115", b"116"):
            finish()
            target = None
        if tag == b"130":
            target = airports
        elif tag == b"110" and not has_boundary:
            target = pads
        elif target is not None:
            p = xy(row, 1)
            handle = xy(row, 3) if tag in (b"112", b"114", b"116") else None
            nodes.append((p, handle))
            if tag in (b"113", b"114"):
                if len(nodes) < 3 and not any(b is not None for _, b in nodes):
                    raise ValueError("Degenerate airport polygon")
                if target is pads:
                    rings.append([v for a, b in nodes for v in
                                  ((a,) if b is None else (a, b, 2*a-b))])
                else:
                    rings.append(_curve(nodes, legacy=margin == FALLBACK_MARGIN))
                nodes.clear()
        elif tag in (b"100", b"101"):
            i, j = (9, 18) if tag == b"100" else (4, 7)
            a, b = xy(row, i), xy(row, j)
            length = math.hypot(*(b - a))
            if length < 1:
                raise ValueError("Invalid runway endpoints")
            if tag == b"100":
                # The blast pads extend beyond the two runway ends. The
                # displaced thresholds are inside that span.
                axis = (b - a) / length
                a -= metres(row[i+3]) * axis
                b += metres(row[j+3]) * axis
            strips.append(LineString([a, b]).buffer(metres(row[1], .01)/2 + 90))
        elif tag == b"102":
            strips.append(Point(xy(row, 2)).buffer(max(metres(row[5]), metres(row[6])) + 35))
    finish()
    if strips and data.split(None, 1)[0] == b"17":
        # The pad is all there is to a heliport on a roof. The wide circle would
        # take the blocks around it, and a city centre has dozens of them.
        return strips + (airports or pads)
    return strips + (airports or pads or [Point(0, 0).buffer(250)])
