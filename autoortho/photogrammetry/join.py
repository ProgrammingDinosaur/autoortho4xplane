"""Neighbouring finished models as one, for fewer objects in X-Plane.

X-Plane looks at each object now and then, whatever its size. Two thousand of
them cost a flight over Mexico City 4 ms in some frames. Here some neighbours
become one model with the same triangles and the very same texture blocks.
"""
from dataclasses import dataclass
import io
import math

import numpy as np
from PIL import Image

from . import native
from .bc1 import DAY_SIDES, LIGHT_SIDES, LIT_DIRECTIVE, LIT_SIZES, _header, _portable
from .obj8 import _HEADER, obj8
from .protocol import WholeRow


MOST_SIDE = 4096
_, MAX_GEOMETRY, MAX_TRIANGLES = WholeRow.MOST


@dataclass(slots=True)
class Joined:
    """What Store.write() needs of a model."""
    obj: bytes
    dds: bytes
    lit: bytes
    altitude: float
    triangles: int


def frame(lat, lon, height):
    """A place from the centre of the Earth, and its east, up and south."""
    a, b = math.radians(lat), math.radians(lon)
    ecc = 6.6943799901413165e-3
    n = 6378137/math.sqrt(1-ecc*math.sin(a)**2)
    at = np.array([(n+height)*math.cos(a)*math.cos(b), (n+height)*math.cos(a)*math.sin(b),
                   (n*(1-ecc)+height)*math.sin(a)])
    return at, np.array([(-math.sin(b), math.cos(b), 0.),
                         (math.cos(a)*math.cos(b), math.cos(a)*math.sin(b), math.sin(a)),
                         (math.sin(a)*math.cos(b), math.sin(a)*math.sin(b), -math.cos(a))])


def sides(size):
    """Sides of the day and the night texture in this many bytes. The second can be 0."""
    for total, side in DAY_SIDES.items():
        if size == total:
            return side, 0
        if size-total in LIT_SIZES[total]:
            return side, LIGHT_SIDES[size-total]
    raise ValueError("Unknown texture")


def sheet(days):
    """Width and height of the smallest texture that holds squares of these sides."""
    area = sum(day*day for day in days)
    side = 1 << math.isqrt(area-1).bit_length()
    return side, side if 2*area > side*side else side//2


def fits(rows, most=MOST_SIDE):
    """Whether these models can be one, and still look the same."""
    if (len(rows) < 2 or sum(row.triangles for row in rows) > MAX_TRIANGLES
            or sum(row.geometry for row in rows) > MAX_GEOMETRY):
        return False
    pairs = [sides(row.texture) for row in rows]
    # Lights of another sharpness would need a new picture, softer than the old one.
    return len({day//lit for day, lit in pairs if lit}) < 2 and sheet([day for day, _ in pairs])[0] <= most


def _pack(days):
    """Corner of each square. From large to small along a Z curve there are never gaps."""
    result, area = [None]*len(days), 0
    for i in sorted(range(len(days)), key=lambda i: -days[i]):
        x = y = 0
        for bit in range(area.bit_length()):
            if area >> bit & 1:
                if bit & 1:
                    y |= 1 << bit//2
                else:
                    x |= 1 << bit//2
        result[i] = x, y
        area += days[i]*days[i]
    return result


def _side(dds):
    return int.from_bytes(dds[12:16], "little")


def _levels(dds):
    """Blocks of each level of a square BC1 file, by its side."""
    result, side, start = {}, _side(dds), 128
    while side >= 4:
        n = side >> 2
        result[side] = np.frombuffer(dds, "V8", n*n, start).reshape(n, n)
        start += 8*n*n
        side >>= 1
    return result


def texture(corners, sources, width, height):
    """Copy the blocks of square textures into one, level by level. None is a black one.

    corners are at the size of the largest level. A texture that has shrunk
    to less than a block at some level comes from the level before.
    """
    result, sizes = _header(width, height)
    parts = [dds and _levels(dds) for dds in sources]
    whole = [dds and _side(dds) for dds in sources]
    offset, last = 128, None
    for level, size in enumerate(sizes):
        w, h = max(1, width >> level), max(1, height >> level)
        if any(side and side >> level < 4 for side in whole):
            if last is None:
                head = bytes(_header(2*w, 2*h)[0][:128])
                with Image.open(io.BytesIO(head+bytes(result[offset-sizes[level-1]:offset]))) as image:
                    last = image.convert("RGB")
            last = last.resize((w, h), Image.Resampling.BOX)
            result[offset:offset+size] = _portable(last.convert("RGBA"), size)
        target = np.frombuffer(result, "V8", size//8, offset).reshape(max(1, h >> 2), max(1, w >> 2))
        for (x, y), levels, side in zip(corners, parts, whole):
            if side and side >> level >= 4:
                blocks = levels[side >> level]
                x, y = x >> level+2, y >> level+2
                target[y:y+len(blocks), x:x+len(blocks)] = blocks
        offset += size
    return bytes(result)


def _part(lib, obj, head, move, place, base):
    """Text of the points and the indices of one model within the whole."""
    n, m = map(int, head.groups())
    if n <= 0 or m <= 0 or m % 3:
        raise ValueError("Cannot join a damaged model")
    if lib is not None:
        text = np.frombuffer(obj, np.uint8, offset=head.end())
        room = 100*n
        out, index = np.empty(room, "u1"), np.empty(m, "i4")
        size = lib.ao_mesh_part_v1(text.ctypes.data, len(text), n, m, move.ctypes.data, place.ctypes.data,
                                   base, out.ctypes.data, room, index.ctypes.data)
        if size < 0:
            raise ValueError(f"Cannot join a model ({size})")
        return out[:size].tobytes(), index
    from .scenery import _digits, _lines
    v, index = obj8(obj, m//3)
    v = v.astype(float)
    return (_lines(b"VT", _digits(v[:, :3] @ move[:, :3].T + move[:, 3], 3), _digits(v[:, 3:6], 4),
                   _digits(v[:, 6:]*place[:2]+place[2:], 6)), index+base)


def join(area, models):
    """One model for models, pairs of a cell inside area and its files."""
    days = [_side(model.dds) for _, model in models]
    width, height = sheet(days)
    if width > MOST_SIDE:
        raise ValueError("Too large for one texture")
    corners = _pack(days)
    altitude = round(sum(model.altitude for _, model in models)/len(models), 3)
    home, axes = frame(area.lat, area.lon, altitude)
    lib = native.engine()
    points, order, total = [], [], 0
    for (cell, model), (x, y), day in zip(models, corners, days):
        head = _HEADER.match(model.obj)
        if not head:
            raise ValueError("Unsupported OBJ8 header or material")
        at, own = frame(cell.lat, cell.lon, model.altitude)
        # OBJ8 counts from the lower left corner.
        place = np.array([day/width, day/height, x/width, 1-(y+day)/height])
        text, index = _part(lib, model.obj, head, np.column_stack((axes @ own.T, axes @ (at-home))), place, total)
        points.append(text)
        order.append(index)
        total += int(head[1])
    order = np.concatenate(order).astype("i4")
    dds = texture(corners, [model.dds for _, model in models], width, height)
    lit = b""
    shares = {day//_side(model.lit) for (_, model), day in zip(models, days) if model.lit}
    if shares:
        # The two pictures share their coordinates, so also their proportions.
        if len(shares) > 1:
            raise ValueError("Night textures of different sharpness")
        share = shares.pop()
        lit = texture([(x//share, y//share) for x, y in corners], [model.lit for _, model in models],
                      width//share, height//share)
    head = (b"I\n800\nOBJ\n\nTEXTURE texture.dds\n"+(LIT_DIRECTIVE if lit else b"")
            + b"POINT_COUNTS %d 0 0 %d\n" % (total, len(order)))
    return Joined(b"".join((head, *points, _indices(lib, order), b"TRIS 0 %d\n" % len(order))),
                  dds, lit, altitude, len(order)//3)


def _indices(lib, order):
    if lib is not None:
        room = 16*len(order)+16
        text = np.empty(room, "u1")
        return text[:lib.ao_mesh_index_v1(order.ctypes.data, len(order), text.ctypes.data, room)].tobytes()
    from .scenery import _digits, _lines
    whole = len(order)//10*10
    return (_lines(b"IDX10", _digits(order[:whole].reshape(-1, 10), 0)) if whole else b"") + b"".join(
        b"IDX %d\n" % i for i in order[whole:])
