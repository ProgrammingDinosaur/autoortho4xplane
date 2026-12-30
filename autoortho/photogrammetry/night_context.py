"""Immutable experimental lighting context for saved meshes.

Only numerical material hints. No URL, flight state, scenery exclusions or
interaction with the model store. A generation is pinned for an experiment.
"""
from dataclasses import dataclass
from functools import lru_cache
import math
from pathlib import Path
import struct
import zlib

import numpy as np

from .geo import Cell, NROWS, axes, cell_width


MAGIC = b"NLX1"
SIDE = 8                          # 8 x 8 L16 cells per independent block
MAX_BYTES = 128 << 20
MAX_BLOCKS = 1 << 20
MAX_RAW = 256 << 10
MAX_CANDIDATES = 128
GROUP_SIZE = 1024                 # At most 22 KiB to coalesce small footprint lists
MAX_EDGE_M = 200
# magic, level, side, curve, reserved, generation, scale, upper, count, provenance
HEADER = struct.Struct("<4s4B IffI32s")
CHECK = struct.Struct("<I")
ENTRY = struct.Struct("<IIII")    # block key, offset, stored length, raw CRC
LIGHT = struct.Struct("<BBbB")    # level, valid | confidence, tint, activity
BUILDING = struct.Struct("<iiHHHHBBI")  # E7 degrees, dm, centidegrees, kind, score, ID
SHAPE = np.dtype([("lat", "<i4"), ("lon", "<i4"), ("width", "<u2"),
                  ("depth", "<u2"), ("angle", "<u2"), ("height", "<u2"),
                  ("kind", "u1"), ("score", "u1"), ("identity", "<u4")])
SAMPLES = SIDE * SIDE * LIGHT.size
PREFIX = SAMPLES + (SIDE*SIDE + 1)*2
CURVES = ("log", "linear", "sqrt")


def address(cell):
    return ((cell.row // SIDE << 16) | cell.col // SIDE,
            cell.row % SIDE * SIDE + cell.col % SIDE)


@dataclass(frozen=True, slots=True)
class Context:
    strength: float
    confidence: float = 0.
    uses: tuple = ()
    palette: float = 0.
    reason: str = ""


def _read(data, address):
    offset, size, expected = address
    decoder = zlib.decompressobj()
    raw = decoder.decompress(data[offset:offset+size], MAX_RAW+1)
    if (not decoder.eof or decoder.unused_data or len(raw) < PREFIX or len(raw) > MAX_RAW
            or zlib.crc32(raw) != expected):
        raise ValueError("Damaged night block")
    offsets = struct.unpack_from(f"<{SIDE*SIDE+1}H", raw, SAMPLES)
    if (offsets[0] or any(a > b for a, b in zip(offsets, offsets[1:]))
            or PREFIX + offsets[-1]*BUILDING.size != len(raw)):
        raise ValueError("Bad footprint offsets")
    for level, quality, tint, kind in LIGHT.iter_unpack(raw[:SAMPLES]):
        if ((quality <= 128 and (level or quality)) or tint == -128 or kind):
            raise ValueError("Bad light sample")
    shapes = np.frombuffer(raw, dtype=SHAPE, offset=PREFIX)
    if len(shapes) and (np.any((shapes["lat"] < -900000000) | (shapes["lat"] >= 900000000))
            or np.any((shapes["lon"] < -1800000000) | (shapes["lon"] >= 1800000000))
            or np.any((shapes["width"] < 20) | (shapes["width"] > 10*MAX_EDGE_M))
            or np.any((shapes["depth"] < 20) | (shapes["depth"] > 10*MAX_EDGE_M))
            or np.any((shapes["height"] > 11000) | (shapes["angle"] >= 18000))
            or np.any((shapes["kind"] < 1) | (shapes["kind"] > 10))
            or np.any((shapes["identity"] == 0) | (shapes["identity"] > 0xffffff))
            or not shapes["score"].all()):
        raise ValueError("Bad building record")
    return raw, offsets, shapes


class Index:
    """Bounded, generation-local block cache. The caller owns this snapshot."""

    @classmethod
    def open(cls, path):
        with Path(path).open("rb") as f:
            return cls(f.read(MAX_BYTES+1))

    def __init__(self, data):
        if not isinstance(data, bytes) or not HEADER.size+CHECK.size < len(data) <= MAX_BYTES:
            raise ValueError("Invalid lighting index length")
        magic, level, side, curve, reserved, generation, scale, upper, count, source = HEADER.unpack_from(data)
        begin = HEADER.size + CHECK.size
        start = begin + count*ENTRY.size
        if (magic != MAGIC or (level, side) != (16, SIDE) or curve >= len(CURVES)
                or reserved or not generation or not 0 < scale <= 1.e6 or not 0 < upper <= 1.e6
                or not 0 < count <= MAX_BLOCKS or start >= len(data)):
            raise ValueError("Unexpected lighting header")
        directory = memoryview(data)[begin:start]
        if CHECK.unpack_from(data, HEADER.size)[0] != zlib.crc32(directory, zlib.crc32(data[:HEADER.size])):
            raise ValueError("Bad lighting directory checksum")
        prev = -1
        for key, offset, stored, crc in ENTRY.iter_unpack(directory):
            if (key <= prev or key >> 16 >= NROWS//SIDE or (key & 65535) >= 65536//SIDE
                    or offset != start or not 0 < stored <= MAX_RAW+128):
                raise ValueError("Bad lighting directory")
            prev, start = key, start+stored
        if start != len(data):
            raise ValueError("Bad lighting payload length")
        self.generation, self.source = generation, source.hex()
        self.scale, self.upper, self.curve = scale, upper, CURVES[curve]
        self.directory, self.count = directory, count

        @lru_cache(maxsize=16)
        def decode(key):
            lo, hi = 0, count
            while lo < hi:
                mid = (lo+hi)//2
                candidate, *addr = ENTRY.unpack_from(directory, mid*ENTRY.size)
                if key < candidate:
                    hi = mid
                elif key > candidate:
                    lo = mid+1
                else:
                    try:
                        return _read(data, addr)
                    except (zlib.error, ValueError):
                        return False
            return None
        self._block = decode

    def verify(self):
        """Offline publication check. Runtime lookups decode only touched blocks."""
        n = 0
        for key, *_ in ENTRY.iter_unpack(self.directory):
            block = self._block(key)
            if not block:
                raise ValueError("Damaged lighting block")
            raw, offsets, shapes = block
            for i, (start, end) in enumerate(zip(offsets, offsets[1:])):
                row = (key >> 16)*SIDE + i//SIDE
                col = (key & 65535)*SIDE + i%SIDE
                if col >= round(360/cell_width(row)) and (
                        end != start or any(LIGHT.unpack_from(raw, i*LIGHT.size))):
                    raise ValueError("Invalid polar cell")
                for item in shapes[start:end]:
                    c = Cell.at(int(item["lat"])*1e-7, int(item["lon"])*1e-7)
                    if address(c) != (key, i):
                        raise ValueError("Misplaced building")
            n += len(shapes)
        return n

    def _ambient(self, cell, baseline):
        # All quarters share a parent. For a sheet, a missing child retains
        # the baseline instead of making the other samples brighter.
        parent = cell.parent(16) if cell.level > 16 else cell
        side = int(parent.span)
        delta = quality = colour = 0.
        missing = False
        for dy in range(side):
            for dx in range(side):
                key, i = address(Cell(parent.row*side+dy, parent.col*side+dx))
                block = self._block(key)
                if not block:
                    missing |= block is False
                    continue
                level, q, tint, _ = LIGHT.unpack_from(block[0], i*LIGHT.size)
                weight = (q & 127)/127.
                delta += weight*(level/255.-baseline)
                quality += weight
                colour += tint/127.
        count = side*side
        return max(0., min(1., baseline+delta/count)), quality/count, colour/count, missing

    def _halo(self, south, north, lon, reach):
        """Filter neighbouring cells in one array pass where possible.

        A single dense cell stays a view of its bounded source block.
        Never join a whole dense city into a second temporary array.
        """
        def group():
            return parts[0] if len(parts) == 1 else np.frombuffer(b"".join(parts), dtype=SHAPE)

        parts, count = [], 0
        for row in range(south, north+1):
            step = cell_width(row)
            cols = round(360 / step)
            first = math.floor((lon+180-reach)/step)
            last = math.floor((lon+180+reach)/step)
            for col in range(first, last+1):
                key, i = address(Cell(row, col % cols))
                block = self._block(key)
                if block is False:
                    if parts:
                        yield group()
                    yield None
                    return
                if block is None:
                    continue
                _, offsets, shapes = block
                nearby = shapes[offsets[i]:offsets[i+1]]
                if not len(nearby):
                    continue
                if count and count+len(nearby) > GROUP_SIZE:
                    yield group()
                    parts, count = [], 0
                parts.append(nearby)
                count += len(nearby)
        if parts:
            yield group()

    def _buildings(self, cell):
        if cell.level < 16 or abs(cell.lat) >= 85:
            return (), "aggregate"
        lat, lon = cell.lat, cell.lon
        xscale, zscale = axes(lat)
        w, h = xscale*cell.width, zscale*cell.height
        margin = MAX_EDGE_M*.71 + 10.
        north = Cell.at(lat+(h*.5+margin)/zscale, lon)
        south = Cell.at(lat-(h*.5+margin)/zscale, lon)
        reach = (w*.5+margin)/xscale
        candidates = []
        for nearby in self._halo(south.row, north.row, lon, reach):
            if nearby is None:
                return (), "corrupt halo"
            # Narrow the candidate list before passing it to native code.
            x = (nearby["lon"]*1.e-7-lon+180.) % 360. - 180.
            z = (lat-nearby["lat"]*1.e-7)*zscale
            x *= xscale
            radius = np.hypot(nearby["width"].astype("f4"), nearby["depth"])*.05+6.
            valid = (np.abs(x) <= w*.5+radius) & (np.abs(z) <= h*.5+radius)
            indexes = np.flatnonzero(valid)
            if len(candidates)+len(indexes) > MAX_CANDIDATES:
                return (), "crowded"
            if not len(indexes):
                continue
            # Unpack the bounded selection together. Reading seven named
            # NumPy scalars per building held the GIL in every converter.
            for j, row_data in zip(indexes, nearby[indexes].tolist()):
                _, _, width, depth, angle, height, kind, score, ident = row_data
                candidates.append((float(x[j]), float(z[j]), width*.1, depth*.1,
                                   angle*.01, height*.1, kind, score/255., ident))
        candidates.sort(key=lambda r: r[-1])
        if any(a[-1] == b[-1] for a, b in zip(candidates, candidates[1:])):
            return (), "ambiguous identity"
        return tuple(candidates), "" if candidates else "no candidate"

    def lookup(self, cell, baseline, *, buildings=True, radiance=True, colour=False):
        if not 0 <= baseline <= 1:
            raise ValueError("Invalid brightness prior")
        strength, confidence, tint, bad = self._ambient(cell, baseline) if radiance or colour else (
            baseline, 0., 0., False)
        hints, why = self._buildings(cell) if buildings else ((), "disabled")
        return Context(strength if radiance else baseline, confidence if radiance else 0.,
                       hints, tint if colour and cell.level >= 16 else 0.,
                       "corrupt light block" if bad else why)
