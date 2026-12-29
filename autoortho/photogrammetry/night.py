"""Optional, offline night lighting for fitted photogrammetry geometry."""
from collections.abc import Sequence
import ctypes as ct
from functools import lru_cache
import logging
import math
from numbers import Real
from pathlib import Path
import struct
import sys
import zlib

import numpy as np

from . import HELPER_SUFFIX
from .bc1 import LIT_DIRECTIVE as DIRECTIVE, night_dds, rgba_bytes


log = logging.getLogger(__name__)
INDEX = "night-brightness-v1.bin"
LIBRARY = "aophotonight" + HELPER_SUFFIX
WIDTH, HEIGHT, BLOCK = 13500, 6750, 128
COLS = (WIDTH+BLOCK-1)//BLOCK
ROWS = (HEIGHT+BLOCK-1)//BLOCK
# One quarter of the day side by default, one half for matching landmarks.
# The plugin charges both textures against one grant, including the headers.
DAY = b"TEXTURE texture.dds\n"


def _data():
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS)/"photogrammetry"
    return Path(__file__).resolve().parent


class Brightness:
    """Bilinear sample of NASA Black Marble. Brightness is a prior, not a mask."""

    def __init__(self, packed):
        n = COLS*ROWS+1
        begin = 8+4*n
        if not begin <= len(packed) <= 8 << 20:
            raise ValueError("Invalid night index length")
        magic, crc = struct.unpack_from("<4sI", packed)
        if magic != b"ANL1" or zlib.crc32(memoryview(packed)[8:]) != crc:
            raise ValueError("Invalid night index")
        offsets = struct.unpack_from(f"<{n}I", packed, 8)
        if (offsets[0] != 0 or offsets[-1] != len(packed)-begin
                or any(not 0 <= b-a <= BLOCK**2 for a, b in zip(offsets, offsets[1:]))):
            raise ValueError("Bad night index offsets")
        self.offsets = offsets
        self.data = memoryview(packed)[begin:]

    @lru_cache(maxsize=16)
    def _block(self, i):
        start, end = self.offsets[i:i+2]
        if start == end:
            return None
        d = zlib.decompressobj()
        part = d.decompress(self.data[start:end], BLOCK*BLOCK//2+1)
        if not d.eof or d.unused_data or len(part) != BLOCK*BLOCK//2:
            raise ValueError("Invalid brightness samples")
        return part

    def _pixel(self, x, y):
        x %= WIDTH
        y = max(0, min(HEIGHT-1, y))
        block = self._block((y//BLOCK)*COLS + x//BLOCK)
        if block is None:
            return 0.
        pair = block[((y % BLOCK)*BLOCK + x % BLOCK)//2]
        return ((pair >> (4*(x & 1))) & 15)/15.

    def sample(self, lat, lon):
        x, y = (lon+180)*(WIDTH/360)-.5, (90-lat)*(HEIGHT/180)-.5
        i, j = math.floor(x), math.floor(y)
        dx, dy = x-i, y-j
        a = self._pixel(i, j)*(1-dx)+self._pixel(i+1, j)*dx
        b = self._pixel(i, j+1)*(1-dx)+self._pixel(i+1, j+1)*dx
        return a*(1-dy)+b*dy


@lru_cache(maxsize=1)
def _index():
    try:
        with (_data()/INDEX).open("rb") as f:
            return Brightness(f.read((8 << 20)+1))
    except (OSError, ValueError, zlib.error):
        log.warning("No night brightness grid. Using local facade evidence only.")
        return None


def intensity(cell):
    index = _index()
    if index is not None:
        try:
            return index.sample(cell.lat, cell.lon)
        except (ValueError, zlib.error):
            pass
    return .45


LANDMARKS = "night-landmarks-v1.bin"
MARKER = np.dtype([("lat", "<i4"), ("lon", "<i4"), ("kind", "u1"), ("rank", "u1")])
MAX_MARKERS = 32
MAX_USES = 128
# A hint alone never illuminates a mesh. The halo covers the centres of
# large complexes and the approaches of bridges over water.
RADII = (0., 86., 124., 56., 1450., 57., 177., 32., 147., 1000.)


def _decode_markers(packed):
    if not 18 <= len(packed) <= 2_000_008:
        raise ValueError("Bad landmark index size")
    magic, crc = struct.unpack_from("<4sI", packed)
    if magic != b"ANP1" or zlib.crc32(memoryview(packed)[8:]) != crc:
        raise ValueError("Bad landmark index checksum")
    rows = np.frombuffer(packed, dtype=MARKER, offset=8)
    if (np.any(rows["lat"][:-1] > rows["lat"][1:])
            or np.any(rows["lat"] < -9_000_000) or np.any(rows["lat"] > 9_000_000)
            or np.any(rows["lon"] < -18_000_000) or np.any(rows["lon"] > 18_000_000)
            or np.any(rows["kind"] < 1) or np.any(rows["kind"] >= len(RADII))):
        raise ValueError("Invalid landmarks")
    return rows


@lru_cache(maxsize=1)
def _markers():
    try:
        with (_data()/LANDMARKS).open("rb") as f:
            return _decode_markers(f.read(2_000_009))
    except (OSError, ValueError):
        log.warning("No landmark hints. Using the mesh and local brightness.")
        return np.empty(0, dtype=MARKER)


def landmarks(cell):
    """Building hints in east/south metres. Always include the border halo."""
    from .geo import axes, wrap
    lat, lon = cell.lat, cell.lon
    east, north = axes(lat)
    width, height = cell.size
    rows = _markers()
    pad = (height*.5+max(RADII))/north
    first, last = rows["lat"].searchsorted((int((lat-pad)*1e5)-1, int((lat+pad)*1e5)+2))
    nearby, roofs = [], []
    for r in rows[first:last]:
        x = wrap(float(r["lon"])*1.e-5-lon)*east
        kind = int(r["kind"])
        radius = RADII[kind]
        # Large venues can have a map point at an entrance or a different
        # building in the complex. Consider the wider area only for the
        # native canopy test. Keep the original wall radius and point cap.
        reach = 3.5*radius if kind == 6 and cell.level >= 16 else radius
        if abs(x) > width*.5+reach:
            continue
        z = (lat-float(r["lat"])*1.e-5)*north
        rank = int(r["rank"])
        # The centre of a POI is often well inside the building. Weight
        # nearby structures by distance, then require material evidence.
        distance = math.hypot(max(0., abs(x)-width*.5), max(0., abs(z)-height*.5))
        if distance <= reach:
            target = nearby if distance <= radius else roofs
            target.append((x*x+z*z, x, z, kind, radius, min(1., .68+rank/80)))
    ordered = sorted(nearby) + sorted(roofs)
    return np.asarray([r[1:] for r in ordered[:MAX_MARKERS]], dtype="f4").reshape(-1, 5)


def helper_path():
    folder = _data() if getattr(sys, "frozen", False) else _data().parents[1]/"build"/"photogrammetry"
    return folder/LIBRARY


@lru_cache(maxsize=1)
def _engine():
    try:
        lib = ct.CDLL(str(helper_path()))
        fn = lib.ao_night_v5
        fn.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_int,
                       ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_void_p, ct.c_int,
                       ct.c_void_p, ct.c_float, ct.c_void_p, ct.c_void_p, ct.c_int]
        fn.restype = ct.c_int
        # Keep the callable v5 interface, including in builds predating the
        # experiment. Never try to pass a longer argument list to v5.
        extended = getattr(lib, "ao_night_v6", None)
        if extended is not None:
            extended.argtypes = [*fn.argtypes, ct.c_void_p, ct.c_int, ct.c_float,
                                 ct.c_void_p, ct.c_int]
            extended.restype = ct.c_int
            fn.with_usage = extended
        return fn
    except (OSError, AttributeError):
        log.warning("Night texture helper unavailable. Day materials remain usable.")
        return None


def available():
    return _engine() is not None


def _layout(cell, terrain, altitude):
    # A shared metre-scale grid for every child of the same L16 area.
    # Keep the integer offsets separate from floating point local metres.
    width, height = cell.size
    side = cell.span
    px, pz = (cell.col+.5)*side, (cell.row+.5)*side
    # The global bay numbering wraps periodically, including the dateline.
    return np.array([width, height, altitude, *terrain.place,
                     px % 256, pz % 256, side], dtype="f4")


class _InvalidOption(ValueError):
    """Identify the layer to omit if the optional bake cannot use it."""


def _bounded(value, low, high):
    # The context decoder emits plain floats. Avoid repeated numeric ABC
    # checks for each dimension while preserving validation of other inputs.
    if type(value) is float or type(value) is int:
        return low <= value <= high
    return isinstance(value, Real) and not isinstance(value, bool) and low <= value <= high


def _use_rows(uses):
    """Validate before float32 conversion, especially the exact 24-bit IDs."""
    if (not isinstance(uses, Sequence) or isinstance(uses, (str, bytes, bytearray))
            or len(uses) > MAX_USES):
        raise _InvalidOption("uses")
    seen = set()
    rows = []
    for row in uses:
        if len(rows) == MAX_USES or type(row) is not tuple or len(row) != 9:
            raise _InvalidOption("uses")
        x, z, width, depth, angle, height, kind, confidence, ident = row
        if (not _bounded(x, -4000, 4000) or not _bounded(z, -4000, 4000)
                or not _bounded(width, .01, 4000) or not _bounded(depth, .01, 4000)
                or not _bounded(angle, -360, 360) or not _bounded(height, 0, 1100)
                or type(kind) is not int or not 1 <= kind <= 10
                or not _bounded(confidence, 0, 1) or type(ident) is not int
                or not 1 <= ident < 1 << 24 or ident in seen):
            raise _InvalidOption("uses")
        seen.add(ident)
        rows.append(row)
    return np.asarray(rows, dtype="f4").reshape(-1, 9)


def render(cell, terrain, altitude, points, uv, faces, image, *, brightness=None, rgba=None,
           uses=(), palette=0., stats=None):
    """Bake final clockwise OBJ8 faces. All experimental inputs are local and optional.

    Brightness replaces the centre sample in [0, 1]. Positive palette warms
    room light, negative cools it. Each use tuple describes one footprint in
    model metres (east, south, full width, full depth, degrees clockwise from
    east, height or zero, kind, confidence, stable ID). See night_usage.h.
    Optional stats count distinct sides reaching the occupancy decision,
    even if no rooms light up. IDs and corresponding kinds are in ID order.
    """
    if stats is not None:
        if type(stats) is not dict:
            raise ValueError("Expected a night statistics dictionary")
        stats.update(matched_walls=0, matched_buildings=0, matched_ids=(), matched_kinds=())
    fn = _engine()
    if fn is None:
        return None
    if brightness is not None and not _bounded(brightness, 0, 1):
        raise _InvalidOption("brightness")
    if (type(palette) is not float or palette) and not _bounded(palette, -1, 1):
        raise _InvalidOption("palette")
    extra = ()
    matched = None
    if type(uses) is not tuple or uses or palette:
        hints = _use_rows(uses)
        extended = getattr(fn, "with_usage", None)
        if extended is not None and cell.level >= 16 and (len(hints) or palette):
            fn = extended
            if stats is not None and len(hints):
                matched = (ct.c_ubyte * len(hints))()
            extra = (hints.ctypes.data, len(hints), palette, matched,
                     len(hints) if matched is not None else 0)
    size = image.width
    if (image.mode != "RGB" or size not in (512, 1024, 2048) or image.height != size
            or not 3 <= len(points) <= 340_000 or not 1 <= len(faces) <= 240_000):
        raise ValueError("Invalid lighting input")
    xyz = np.ascontiguousarray(points, dtype="f4")
    st = np.ascontiguousarray(uv, dtype="f4")
    idx = np.ascontiguousarray(faces, dtype="i4")
    heights = np.ascontiguousarray(terrain.heights, dtype="f4")
    wet = np.ascontiguousarray(terrain.wet_grid, dtype="u1")
    if (xyz.shape != (len(points), 3) or st.shape != (len(points), 2)
            or idx.shape != (len(faces), 3) or heights.shape not in ((225,), (9,))
            or wet.shape != heights.shape):
        raise ValueError("Unexpected light raster arrays")
    layout = _layout(cell, terrain, altitude)
    if layout.shape != (9,):
        raise ValueError("Unexpected light terrain placement")
    out = bytearray(rgba_bytes(size//2))
    data = image.convert("RGBA").tobytes() if rgba is None else rgba
    if not isinstance(data, bytes) or len(data) != 4*size*size:
        raise ValueError("Bad RGBA atlas stride")
    strength = intensity(cell) if brightness is None else brightness
    marks = landmarks(cell)
    if marks.shape != (len(marks), 5) or marks.dtype != np.dtype("f4") or not marks.flags.c_contiguous:
        raise ValueError("Malformed lighting markers")
    status = fn(xyz.ctypes.data, st.ctypes.data, len(points), idx.ctypes.data, len(idx),
                ct.c_char_p(data), size, heights.ctypes.data, wet.ctypes.data,
                math.isqrt(len(heights)), layout.ctypes.data, strength,
                ct.byref(ct.c_ubyte.from_buffer(out)),
                marks.ctypes.data, len(marks), *extra)
    if status not in (0, size//4, size//2):
        raise ValueError("Invalid or excessive lighting geometry")
    if matched is not None:
        pairs = sorted((int(hints[i, 8]), int(hints[i, 6])) for i, mask in enumerate(matched) if mask)
        stats.update(matched_walls=sum(mask.bit_count() for mask in matched),
                     matched_buildings=len(pairs), matched_ids=tuple(i for i, _ in pairs),
                     matched_kinds=tuple(kind for _, kind in pairs))
    return (status, out) if status else None


def bake(cell, terrain, altitude, points, uv, faces, image, check, *, brightness=None, rgba=None,
         uses=(), palette=0., stats=None, failures=None):
    """An optional effect cannot turn a good day object into a failed conversion."""
    check()
    try:
        if (brightness is None and type(uses) is tuple and not uses
                and type(palette) is float and not palette and stats is None):
            # The ordinary converter never builds or looks up a study context.
            lit = render(cell, terrain, altitude, points, uv, faces, image, rgba=rgba)
        else:
            options = dict(brightness=brightness, uses=uses, palette=palette, stats=stats)
            while True:
                try:
                    lit = render(cell, terrain, altitude, points, uv, faces, image, rgba=rgba, **options)
                    break
                except _InvalidOption as exc:
                    # Drop only the malformed layer. Validation precedes all
                    # array copies and native work, so this still bakes once.
                    key, = exc.args
                    log.warning("Ignoring invalid night %s", key)
                    del options[key]
    except (ValueError, MemoryError, OSError, OverflowError, ct.ArgumentError):
        if failures is not None:
            failures.append("render")
        log.warning("Skipping unsupported night material", exc_info=True)
        return b""
    if lit is None:
        return b""
    check()
    try:
        return night_dds(*lit)
    except (MemoryError, OSError, ValueError):
        if failures is not None:
            failures.append("encode")
        log.warning("Skipping unencodable night material", exc_info=True)
        return b""


def illuminate(obj, lit):
    if lit:
        if not obj.startswith(b"I\n800\nOBJ\n\n"+DAY+b"POINT_COUNTS "):
            raise ValueError("Unexpected day material")
        return obj.replace(DAY, DAY+DIRECTIVE, 1)
    return obj
