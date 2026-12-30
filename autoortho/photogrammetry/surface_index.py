"""Read a bounded 3D surface snapshot. No network or geometry compiler imports."""
from enum import Enum
from pathlib import Path
import struct
import sys
import zlib

from .geo import NROWS, cell_width

SOURCE = "https://developers.google.com/maps/documentation/javascript/3d/coverage"
HEADER = struct.Struct("<4sIII")  # source and version, UTC start/end, run count
OFFSET = struct.Struct("<I")
RUN = struct.Struct("<HHB")  # first and last column inclusive, class
START = HEADER.size + (NROWS + 1) * OFFSET.size
LIMIT = 64 << 20
BASE_NAME = "surface-hints-v1.bin"
BASE_MAGIC = b"B3S1"  # positive preparation hints, never a dated survey


class Region(Enum):
    UNKNOWN = 0
    INTERIOR = 1
    MIXED = 2
    OUTSIDE = 3


def _magic(fixture):
    return b"T3S1" if fixture else b"G3S1"


def _columns(row):
    return round(360 / cell_width(row))


class SurfaceIndex:
    """Read one local snapshot. Lookups always take a level-16 cell and UTC time."""

    def __init__(self, compressed, *, fixture=False, baseline=False, positive_only=False):
        if len(compressed) > LIMIT:
            raise ValueError("Compressed surface snapshot exceeds the prototype budget")
        decoder = zlib.decompressobj(wbits=31)
        try:
            data = decoder.decompress(compressed, LIMIT+1)
        except zlib.error as error:
            raise ValueError("Damaged surface snapshot") from error
        if not decoder.eof or decoder.unused_data or not START <= len(data) <= LIMIT:
            raise ValueError("Invalid or oversized surface snapshot")
        magic, self.as_of, self.expires, count = HEADER.unpack_from(data)
        if baseline:
            valid = not fixture and magic == BASE_MAGIC and self.as_of > 0 and self.expires == 0
        else:
            valid = magic == _magic(fixture) and self.as_of < self.expires
        if not valid or not count or len(data) != START + count*RUN.size:
            raise ValueError("Invalid surface snapshot header")

        allowed = (1, 2) if baseline or positive_only else (1, 2, 3)
        offsets = struct.unpack_from(f"<{NROWS+1}I", data, HEADER.size)
        if offsets[0] != 0 or offsets[-1] != count:
            raise ValueError("Invalid surface directory")
        for row, (i, j) in enumerate(zip(offsets, offsets[1:])):
            if not i <= j <= count:
                raise ValueError("Invalid row offset")
            if i == j:
                continue
            limit = _columns(row)
            prev = -1
            for index in range(i, j):
                first, last, kind = RUN.unpack_from(data, START + index*RUN.size)
                if not prev < first <= last < limit or kind not in allowed:
                    raise ValueError("Invalid surface run")
                prev = last
        self._data = data

    @classmethod
    def bundled(cls):
        """Load only the app's optional positive hints, independent of the profile."""
        path = (Path(sys._MEIPASS)/"photogrammetry"/BASE_NAME if getattr(sys, "frozen", False)
                else Path(__file__).with_name(BASE_NAME))
        try:
            with path.open("rb") as f:
                return cls(f.read(LIMIT+1), baseline=True)
        except (OSError, ValueError):
            return None

    def lookup(self, cell, now):
        row, col = cell.row, cell.col
        if cell.level != 16 or not 0 <= row < NROWS or not 0 <= col < _columns(row):
            raise ValueError("Expected a valid level-16 cell")
        if now < self.as_of or (self.expires and now >= self.expires):
            return Region.UNKNOWN
        i, j = struct.unpack_from("<II", self._data, HEADER.size + row*OFFSET.size)
        while i < j:
            mid = (i+j)//2
            first, last, kind = RUN.unpack_from(self._data, START + mid*RUN.size)
            if col < first:
                j = mid
            elif col > last:
                i = mid+1
            else:
                return Region(kind)
        return Region.UNKNOWN

    def region(self, cells, now):
        """Summarize the whole departure window. One missing cell prevents a negative."""
        classes = {self.lookup(c, now) for c in cells}
        if len(classes) == 1:
            return next(iter(classes))
        if Region.INTERIOR in classes or Region.MIXED in classes:
            return Region.MIXED
        return Region.UNKNOWN

    def prioritize(self, cells, now):
        """Preserve distance order within each tier and never drop local discovery."""
        return tuple(sorted(cells, key=lambda c: priority(c, now, self)))


def priority(cell, now, survey, baseline=None):
    """A current survey takes precedence. No source may suppress local discovery."""
    kind = survey.lookup(cell, now) if survey else Region.UNKNOWN
    if kind is Region.UNKNOWN and baseline:
        kind = baseline.lookup(cell, now)
    if kind is Region.OUTSIDE:
        return 2
    return 1 if kind is Region.UNKNOWN else 0
