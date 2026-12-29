"""Read nearby placement anchors from DSFs. Generate property-only overlays.

See developer.x-plane.com/article/dsf-file-format-specification/. All input
layers are read-only. Never follow library references or edit a source DSF.
"""
from dataclasses import dataclass, field
import hashlib
import math
from pathlib import Path
import re
import struct

from .install import SetupError, plain

HALF_WIDTH = 1.5  # metres either side of an isolated placement, not a city rectangle
CLEARANCE = 4.
MAX_SOURCE = 96 << 20
MAX_POINTS = 150_000
MAX_ZONES = 2048
HEADER = b"XPLNEDSF\x01\0\0\0"
# Only ordinary buildings, never a pack-wide match or a guessed size.
BUILDING = re.compile(
    rb"simheaven/(?:houses/house|residential/residential|industrial/industrial|commercial/commercial)"
    rb"_(\d{1,2})x(\d{1,2})(?:x\d{1,2})?\.obj", re.IGNORECASE)
FACADE = re.compile(
    rb"simheaven/facades/(?:residential|industrial|commercial)(?:-\d{2})?\.fac", re.IGNORECASE)
NATIVE = re.compile(rb"lib/g1[02]/autogen/(?:point_building|urban_high_ireg)_[\dx_]+\.fac")


def relative(tile):
    lat, lon = tile
    return Path("Earth nav data") / f"{lat//10*10:+03d}{lon//10*10:+04d}" / f"{lat:+03d}{lon:+04d}.dsf"


def _properties(tile):
    lat, lon = tile
    if not -90 <= lat < 90 or not -180 <= lon < 180:
        raise ValueError("Invalid DSF tile")
    return {"sim/west": lon, "sim/south": lat, "sim/east": lon+1, "sim/north": lat+1}


@dataclass(frozen=True, slots=True, order=True)
class Zone:
    kind: str
    lon: float
    lat: float

    @property
    def tile(self):
        return math.floor(self.lat), math.floor(self.lon)

    def value(self):
        from .geo import axes
        x, z = axes(self.lat)
        dx, dy = HALF_WIDTH/x, HALF_WIDTH/z
        if (self.kind not in ("obj", "fac") or abs(self.lat) > 75
                or min(self.lon % 1, 1-self.lon % 1) < CLEARANCE/x
                or min(self.lat % 1, 1-self.lat % 1) < CLEARANCE/z):
            raise ValueError("Unsafe exclusion")
        return f"{self.lon-dx:.9f}/{self.lat-dy:.9f}/{self.lon+dx:.9f}/{self.lat+dy:.9f}"


def _atom(tag, body=b""):
    return tag[::-1]+struct.pack("<I", len(body)+8)+body


def _footer(data):
    # Mandatory DSF file checksum for interoperability with X-Plane.
    return hashlib.md5(data, usedforsecurity=False).digest()


def overlay(tile, zones):
    """No scenery references, placements, terrain patches or library overrides."""
    if len(zones) > MAX_ZONES or any(z.tile != tile for z in zones):
        raise ValueError("Invalid exclusion list")
    props = [*_properties(tile).items(), ("sim/planet", "earth"), ("sim/overlay", 1)]
    props.extend(("sim/exclude_"+z.kind, z.value()) for z in sorted(zones))
    table = "".join(f"{k}\0{v}\0" for k, v in props).encode("ascii")
    defs = b"".join(_atom(t) for t in (b"TERT", b"OBJT", b"POLY", b"NETW", b"DEMN"))
    body = HEADER+_atom(b"HEAD", _atom(b"PROP", table))+_atom(b"DEFN", defs)+_atom(b"GEOD")+_atom(b"CMDS")
    return body+_footer(body)


def _atoms(data):
    pos = 0
    while pos < len(data):
        tag, size = struct.unpack_from("<4sI", data, pos)
        if not 8 <= size <= len(data)-pos:
            raise ValueError("Bad DSF atom")
        yield tag[::-1], data[pos+8:pos+size]
        pos += size


def _one(data, name):
    atom, = [part for tag, part in _atoms(data) if tag == name]
    return atom


def _strings(data):
    if len(data) > 4 << 20 or (data and data[-1] != 0):
        raise ValueError("Bad DSF string table")
    return bytes(data).split(b"\0")[:-1]


def _unpack(path, check):
    plain(path, directory=False)
    if not 0 < path.stat().st_size <= MAX_SOURCE:
        raise SetupError("Scenery file is too large to check safely.")
    with path.open("rb") as f:
        archive = f.read(6) == b"7z\xbc\xaf\x27\x1c"
    if archive:
        if __package__.startswith("autoortho."):
            from autoortho.utils.sevenzip import SevenZipFile
        else:
            from utils.sevenzip import SevenZipFile
        data = bytearray()
        with SevenZipFile(str(path)) as dsf, dsf.stream() as stream:
            while chunk := stream.read(1 << 20):
                check()
                data.extend(chunk)
                if len(data) > MAX_SOURCE:
                    raise ValueError("Large compressed DSF")
    else:
        with path.open("rb") as f:
            data = f.read(MAX_SOURCE+1)
    view = memoryview(data)
    if (not 28 <= len(view) <= MAX_SOURCE or view[:12] != HEADER
            or _footer(view[:-16]) != view[-16:]):
        raise ValueError("Unverified DSF")
    return view[12:-16]


def _plane(pool, offset, count):
    import numpy as np
    code = pool[offset]
    offset += 1
    if code in (0, 1):
        values = np.frombuffer(pool, "<u2", count, offset)
        offset += count*2
    elif code in (2, 3):
        values = np.empty(count, "<u2")
        done = 0
        while done < count:
            run = pool[offset]
            offset += 1
            n = run & 127
            if not n or done+n > count:
                raise ValueError("Invalid DSF run")
            if run & 128:
                values[done:done+n] = struct.unpack_from("<H", pool, offset)[0]
                offset += 2
            else:
                values[done:done+n] = np.frombuffer(pool, "<u2", n, offset)
                offset += n*2
            done += n
    else:
        raise ValueError("Unsupported DSF encoding")
    if code & 1:
        values = np.cumsum(values, dtype=np.uint16)
    return values, offset


def _coordinates(pool, scale, bounds):
    """Decode only pools that could contain an anchor in the requested area."""
    import numpy as np
    count, planes = struct.unpack_from("<IB", pool)
    if not 0 < count <= 65536 or not 2 <= planes <= 32 or len(scale) != planes*8:
        raise ValueError("Invalid DSF pool")
    weights = np.frombuffer(scale, "<f4").reshape(-1, 2).astype(float)
    if not np.isfinite(weights).all() or np.any(weights[:2, 0] <= 0):
        raise ValueError("Invalid DSF scales")
    w, s, e, n = bounds
    (dx, x), (dy, y) = weights[:2]
    if x > e or y > n or x+dx < w or y+dy < s:
        return None
    offset = 5
    xyz = []
    for factor, bias in weights[:3]:
        values, offset = _plane(pool, offset, count)
        xyz.append(values*(factor/65535.)+bias if factor else values)
    nearby = (xyz[0] >= w) & (xyz[0] <= e) & (xyz[1] >= s) & (xyz[1] <= n)
    return (np.array(xyz).T, nearby, planes) if nearby.any() else None


@dataclass(frozen=True, slots=True)
class Placement:
    # Empty kind means veto only. A polygon can disappear at any one of its corners.
    kind: str
    points: tuple
    size: tuple = ()
    heading: float = 0.
    # Static candidate corners from an exact, signed placement window.
    template: int | None = field(default=None, compare=False, repr=False)
    block: bool = False  # Exact X-World building.fac, checked against its polygon.


_U16 = struct.Struct("<H").unpack_from
_U32 = struct.Struct("<I").unpack_from
_FIXED = {2: 4, 6: 1, 10: 4, 16: 0, 17: 1, 18: 9, 25: 4, 28: 4, 31: 4}
_LIST = {9: 2, 11: 4, 23: 2, 24: 4, 26: 2, 27: 4, 29: 2, 30: 4, 32: 1}


def _commands(data, pools, objects, polygons, source, check):
    result = []
    total = pos = tick = 0
    selected = definition = None
    while pos < len(data):
        if pos >= tick:
            check()
            tick = pos+65536
        op = data[pos]
        pos += 1
        if op == 1:
            selected = _U16(data, pos)[0]
            pos += 2
        elif op == 3:
            definition = data[pos]
            pos += 1
        elif op == 4:
            definition = _U16(data, pos)[0]
            pos += 2
        elif op == 5:
            definition = _U32(data, pos)[0]
            pos += 4
        elif op in (7, 8, 12, 13, 14, 15):
            # Terrain, vector and raster data have their own exclusion types.
            # Only object and polygon commands address the 16-bit vertex pools.
            start = pos
            if op == 7:
                pos += 2
            elif op == 8:
                pos += 4
            elif op == 12:
                pos += 3+2*data[pos+2]
            elif op == 13:
                pos += 6
            elif op == 14:
                n = data[pos+2]
                pos += 3
                for _ in range(n):
                    pos += 1+2*data[pos]
            else:
                # Encoded winding count is followed by one more endpoint.
                pos += 5+2*data[pos+2]
            # A vector may select a 32-bit pool. Check the 16-bit pool
            # only when an object or a polygon actually references it.
            if selected is None or selected >= len(pools) or pools[selected] is False:
                raise ValueError("Missing placement pool")
            if definition is None or definition >= len(objects if op in (7, 8) else polygons):
                raise ValueError("Missing placement definition")
            pool = pools[selected]
            if pool is None:
                continue  # A valid pool wholly outside our bounds.
            coords, nearby, planes = pool
            if op == 7:
                first = _U16(data, start)[0]
                ids = (first,) if nearby[first] else ()
            elif op in (8, 13, 15):
                first = _U16(data, start+(0 if op == 8 else 2 if op == 13 else 3))[0]
                end = _U16(data, pos-2)[0]
                if not 0 <= first < end <= len(coords):
                    raise ValueError("Invalid coordinate range")
                ids = range(first, end) if nearby[first:end].any() else ()
            elif op == 12:
                ids = struct.unpack_from(f"<{data[start+2]}H", data, start+3)
            else:
                ids = []
                loc = start+3
                while loc < pos:
                    ids.extend(struct.unpack_from(f"<{data[loc]}H", data, loc+1))
                    loc += 1+2*data[loc]
            if not ids:
                continue
            if op in (7, 8):
                name = objects[definition]
                match = BUILDING.fullmatch(name) if source == "xworld" and planes == 3 else None
                size = tuple(map(int, match.groups())) if match else ()
                ok = size and all(6 <= side <= 60 for side in size)
                for i in ids:
                    if nearby[i]:
                        x, y, heading = coords[i, :3]
                        result.append(Placement("obj" if ok else "", ((x, y),), size, heading))
                        total += 1
            else:
                name = polygons[definition].lower()
                if name.endswith((b".for", b".pol", b".lin", b".bch")):
                    continue
                if not any(nearby[i] for i in ids):
                    continue
                block = (source == "xworld" and name == b"simheaven/facades/building.fac"
                         and op in (12, 13) and planes <= 3 and 3 <= len(ids) <= 32)
                good = (op in (12, 13) and planes <= 3 and 3 <= len(ids) <= 32 and
                        ((source == "xworld" and FACADE.fullmatch(name))
                         or (source in ("native", "extracted") and NATIVE.fullmatch(name))))
                # Include every vertex, even if outside the coverage area.
                # AGS, AGB, strings and unknown primitives always veto.
                result.append(Placement("fac" if good or block else "",
                                        tuple((coords[i, 0], coords[i, 1]) for i in ids), block=block))
                total += len(ids)
            if total > MAX_POINTS:
                raise ValueError("Too many placement anchors")
        elif op in _FIXED:
            pos += _FIXED[op]
        elif op in _LIST:
            pos += 1+_LIST[op]*data[pos]
        elif op == 33:
            pos += 2+_U16(data, pos)[0]
        elif op == 34:
            pos += 4+_U32(data, pos)[0]
        else:
            raise ValueError(f"Unsupported DSF command {op}")
    if pos != len(data):
        raise ValueError("Truncated command stream")
    return result


def _elevation(data, defs):
    """A stock post-centred DEM, south to north. Never infer missing heights."""
    import numpy as np
    layers = _strings(_one(defs, b"DEMN"))
    if b"elevation" not in layers:
        return None
    rasters = _one(data, b"DEMS")
    meta = [p for k, p in _atoms(rasters) if k == b"DEMI"]
    pixels = [p for k, p in _atoms(rasters) if k == b"DEMD"]
    if not len(layers) == len(meta) == len(pixels):
        raise ValueError("Invalid DSF raster count")
    i = layers.index(b"elevation")
    ver, size, flags, width, height, scale, bias = struct.unpack("<BBHIIff", meta[i])
    if (ver != 1 or size != 2 or flags != 5 or width != height or not 601 <= width <= 3601
            or not 0 < scale <= 10 or not math.isfinite(bias) or len(pixels[i]) != 2*width*height):
        return None
    return np.frombuffer(pixels[i], "<i2").reshape(height, width).copy(), scale, bias


def placements(path, tile, source, bounds, check=lambda: None, *, ground=None):
    """Spatially bounded lookup. Any unsupported relevant file vetoes the tile."""
    check()
    data = _unpack(path, check)
    check()
    raw = _strings(_one(_one(data, b"HEAD"), b"PROP"))
    keys = raw[::2]
    if any(keys.count(key.encode()) != 1 for key in _properties(tile)) or keys.count(b"sim/overlay") > 1:
        raise ValueError("Missing or duplicate tile properties")
    props = dict(zip(keys, raw[1::2], strict=True))
    if any(props.get(k.encode()) != str(v).encode() for k, v in _properties(tile).items()):
        raise ValueError("DSF tile bounds do not match")
    if source in ("xworld", "extracted") and props.get(b"sim/overlay") != b"1":
        raise ValueError("Not a building overlay")
    defs = _one(data, b"DEFN")
    if ground is not None and source == "native":
        grid = _elevation(data, defs)
        if grid is not None and tile not in ground:
            ground[tile] = grid
    objects = _strings(_one(defs, b"OBJT"))
    polygons = _strings(_one(defs, b"POLY"))
    if not objects and all(p.lower().endswith((b".for", b".pol", b".lin", b".bch")) for p in polygons):
        return []
    geod = _one(data, b"GEOD")
    pools = [p for k, p in _atoms(geod) if k == b"POOL"]
    scales = [s for k, s in _atoms(geod) if k == b"SCAL"]
    if not 0 < len(pools) == len(scales) <= 65536:
        raise ValueError("Bad DSF pool count")
    decoded = [None]*len(pools)
    count = 0
    for i, (pool, scale) in enumerate(zip(pools, scales)):
        if not i % 128:
            check()
        if len(pool) == 5 and not _U32(pool)[0]:
            decoded[i] = False
            continue
        values = _coordinates(pool, scale, bounds)
        if values is not None:
            decoded[i] = values
            count += len(values[0])
            if count > 1_500_000:
                raise ValueError("Too many local coordinates")
    return _commands(_one(data, b"CMDS"), decoded, objects, polygons, source, check)
