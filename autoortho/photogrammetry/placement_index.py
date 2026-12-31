"""Lossless placement windows. No remote DSF is ever loaded by X-Plane.

All records, including veto-only rows and polygon corners outside the query,
retain the source order. A window is usable only for one exact physical DSF.
"""
from dataclasses import dataclass
import hashlib
import math
import struct
import zlib

import numpy as np

from . import building_dsf as dsf
from .install import SetupError, plain

ROLES = ("", "native", "extracted", "xworld")
KINDS = ("", "obj", "fac")
# Bump these when eligibility, placement decoding or static clearance changes.
IDENTITY = struct.Struct("<4shhB32s")
WINDOW = struct.Struct("<4dII")
ROW = struct.Struct("<BBBId")
POINT = struct.Struct("<dd")
DEM = struct.Struct("<Idd")
RULES = struct.Struct("<4s32sI")
MAX_TABLE = 8 << 20
MAX_DEM = 26 << 20


@dataclass(frozen=True)
class Layer:
    tile: tuple
    role: str
    digest: bytes

    def key(self):
        lat, lon = self.tile
        if not -90 <= lat < 90 or not -180 <= lon < 180 or len(self.digest) != 32:
            raise ValueError("Invalid scenery identity")
        return IDENTITY.pack(b"AOP1", lat, lon, ROLES.index(self.role), self.digest)


def identify(tile, path, role, stamp, check):
    """Use only the physical files already admitted by building_pack.inspect."""
    plain(path, directory=False)
    if not 0 < stamp[0] <= dsf.MAX_SOURCE:
        raise ValueError("Cannot fingerprint this layer")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            check()
            size += len(chunk)
            if size > stamp[0]:
                raise SetupError("Lower scenery changed during inventory.")
            digest.update(chunk)
    confirm(path, stamp)
    if size != stamp[0]:
        raise SetupError("Incomplete lower scenery file.")
    return Layer(tile, role, digest.digest())


def confirm(path, stamp):
    from .building_pack import _stamp
    plain(path, directory=False)
    if _stamp(path) != stamp:
        raise SetupError("Lower scenery changed during inventory.")


def valid_bounds(bounds):
    return (len(bounds) == 4 and all(type(v) in (int, float) for v in bounds)
            and -180 <= bounds[0] < bounds[2] <= 180 and -90 <= bounds[1] < bounds[3] <= 90)


def covers(outer, inner):
    return (outer[0] <= inner[0] and outer[1] <= inner[1]
            and outer[2] >= inner[2] and outer[3] >= inner[3])


def _columns(raw, width):
    return np.frombuffer(raw, dtype=np.uint8).reshape(-1, width).T.tobytes()


def encode(layer, bounds, rows, check=lambda: None):
    """Group like bytes before compression without quantizing coordinates."""
    if not valid_bounds(bounds):
        raise ValueError("Invalid placement bounds")
    records, points = bytearray(), bytearray()
    for i, row in enumerate(rows):
        if not i % 1024:
            check()
        w, h = row.size or (0, 0)
        kind = KINDS.index(row.kind) | (4 if row.size else 0)
        if row.block:
            if kind != 2 or layer.role != "xworld":
                raise ValueError("Invalid building facade")
            kind = 3
        records.extend(ROW.pack(kind, w, h, len(row.points), row.heading))
        for point in row.points:
            points.extend(POINT.pack(*point))
        if len(points) > dsf.MAX_POINTS * POINT.size:
            raise ValueError("Oversized placement table")
    return (layer.key() + WINDOW.pack(*bounds, len(rows), len(points)//POINT.size)
            + _columns(records, ROW.size) + _columns(points, POINT.size))


def _restore(data, count):
    if count:
        return _columns(data, count)
    return b""


def decode(layer, bounds, data, check, rules=None):
    if (not valid_bounds(bounds) or not IDENTITY.size + WINDOW.size <= len(data) <= MAX_TABLE
            or not data.startswith(layer.key())):
        raise ValueError("Mismatched scenery identity")
    *extent, count, points = WINDOW.unpack_from(data, IDENTITY.size)
    start = IDENTITY.size + WINDOW.size
    end = start + count*ROW.size
    if (not valid_bounds(extent) or not covers(extent, bounds) or count > points
            or points > dsf.MAX_POINTS or len(data) != end + points*POINT.size):
        raise ValueError("Invalid or incomplete placement table")
    records = _restore(data[start:end], count)
    coords = _restore(data[end:], points)
    masks = _read_masks(data, count, rules) if rules is not None else None
    cropped = tuple(extent) != tuple(bounds)
    w, s, e, n = bounds
    result = []
    offset = 0
    for i, (tag, x, y, length, angle) in enumerate(ROW.iter_unpack(records)):
        if not i % 1024:
            check()
        kind = 2 if tag == 3 else tag & 3
        if (tag not in (0, 2, 3, 4, 5) or (tag == 3 and layer.role != "xworld") or not 1 <= length <= points-offset
                or not math.isfinite(angle) or (not tag & 4 and (x or y))
                or (kind and not layer.role)
                or (kind == 1 and (length != 1 or layer.role != "xworld"
                                   or not 6 <= x <= 60 or not 6 <= y <= 60))
                or (kind == 2 and not 3 <= length <= 32)):
            raise ValueError("Invalid placement record")
        pts = tuple(POINT.iter_unpack(coords[offset*POINT.size:(offset+length)*POINT.size]))
        offset += length
        if any(not (-181 <= lon <= 181 and -91 <= lat <= 91) for lon, lat in pts):
            raise ValueError("Invalid placement coordinates")
        if not any(w <= lon <= e and s <= lat <= n for lon, lat in pts):
            if not cropped:
                raise ValueError("Unrelated placement")
            continue
        mask = None
        if masks is not None and kind:
            mask = masks[i]
            if mask >> length:
                raise ValueError("Invalid placement template")
            # A cropped query may omit a blocker near the original window edge.
            # Re-evaluate these rows exactly as on a local read.
            if cropped and any(min(lon-w, e-lon, lat-s, n-lat) < .00025 for lon, lat in pts):
                mask = None
        result.append(dsf.Placement(KINDS[kind], pts, (x, y) if tag & 4 else (), angle, mask, tag == 3))
    if offset != points:
        raise ValueError("Missing placement owner")
    return result


def templates(data, rows):
    """Precompute eligible anchor bits against this layer alone, including vetoes.

    Other layers, current model matches, airport buffers and clusters still
    have to be checked locally. These bits can only veto candidate anchors.
    """
    import shapely
    from .geo import axes
    masks = bytearray(RULES.pack(b"AOR1", hashlib.sha256(data).digest(), len(rows)))
    if not rows:
        return bytes(masks)
    owners = np.repeat(np.arange(len(rows)), [len(r.points) for r in rows])
    points = np.array([point for r in rows for point in r.points])
    tree = shapely.STRtree(shapely.points(points))
    for i, row in enumerate(rows):
        bits = 0
        if row.kind:
            for corner, (lon, lat) in enumerate(row.points):
                if abs(lat) > 75:
                    # Outside the supported latitude. Leave checks to the client.
                    bits |= 1 << corner
                    continue
                a, b = axes(lat)
                x, y = dsf.CLEARANCE/a, dsf.CLEARANCE/b
                box = shapely.box(lon-x, lat-y, lon+x, lat+y)
                if (min(lon % 1, 1-lon % 1) > x and min(lat % 1, 1-lat % 1) > y
                        and np.all(owners[tree.query(box)] == i)):
                    bits |= 1 << corner
        masks.extend(struct.pack("<I", bits))
    return bytes(masks)


def _read_masks(data, count, rules):
    if len(rules) != RULES.size + count*4 or RULES.unpack_from(rules) != (
            b"AOR1", hashlib.sha256(data).digest(), count):
        raise ValueError("Unrelated building templates")
    return struct.unpack_from(f"<{count}I", rules, RULES.size)


def encode_ground(layer, ground):
    grid, scale, bias = ground
    if (layer.role != "native" or grid.shape != (len(grid), len(grid))
            or grid.dtype != np.dtype("<i2")):
        raise ValueError("Invalid terrain cache")
    return layer.key() + DEM.pack(len(grid), scale, bias) + grid.tobytes()


def decode_ground(layer, data):
    start = IDENTITY.size+DEM.size
    if layer.role != "native" or not data.startswith(layer.key()) or not start <= len(data) <= MAX_DEM:
        raise ValueError("Invalid terrain source")
    dim, scale, bias = DEM.unpack_from(data, IDENTITY.size)
    if (not 601 <= dim <= 3601 or not 0 < scale <= 10 or not math.isfinite(bias)
            or len(data) != start + dim*dim*2):
        raise ValueError("Invalid terrain data")
    return np.frombuffer(data, "<i2", offset=start).reshape(dim, dim), scale, bias


def inflate(data, limit, *, wbits=zlib.MAX_WBITS):
    decoder = zlib.decompressobj(wbits)
    try:
        raw = decoder.decompress(data, limit+1)
    except zlib.error as error:
        raise ValueError("Damaged index record") from error
    if len(raw) > limit or not decoder.eof or decoder.unused_data:
        raise ValueError("Truncated or oversized index record")
    return raw
