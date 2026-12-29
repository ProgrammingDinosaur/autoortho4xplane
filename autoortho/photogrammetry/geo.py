"""Geographic cells and local east/up/south coordinates, independent of XPLM."""
from dataclasses import dataclass
from functools import lru_cache
import math

import numpy as np


STEP = 90 / (1 << 14)
RADIUS = 6_371_009.72
DEG = math.pi * RADIUS / 180
NROWS = 1 << 15


def wrap(lon):
    return (lon + 180) % 360 - 180


def cell_width(row):
    # The longitude subdivisions stop at each polar cap.
    edge = min(row, NROWS - 1 - row)
    return STEP * (1 << (14 - edge.bit_length()))


def axes(lat):
    """Metres per degree of longitude and latitude on the WGS84 ellipsoid."""
    phi = math.radians(lat)
    ecc = 6.6943799901413165e-3
    w = 1-ecc*math.sin(phi)**2
    n = 6378137*math.pi/180/math.sqrt(w)
    return n*math.cos(phi), n*(1-ecc)/w


# Coarsest merged area, 4 x 4 ordinary cells, and the finest split one,
# 1/16 of a cell along each side. Same limits as wire.h.
TOP_LEVEL = 14
FINE_LEVEL = 20


@lru_cache(maxsize=1 << 15)
def above(key):
    """Catalog keys of the areas that contain this one, nearest first. Not to be changed."""
    tag, row, col = key >> 32, key >> 16 & 65535, key & 65535
    result = []
    if tag >= 256:
        place = key & 0xffffffff
        for depth in range((tag >> 8)-1, -1, -1):
            tag = depth << 8 | (tag & 255) >> 2 if depth else 0
            result.append(tag << 32 | place)
    result += [tag+i << 32 | row >> i << 16 | col >> i for i in range(1, 17-TOP_LEVEL-tag)]
    return result


@lru_cache(maxsize=4096)
def below(key):
    """Catalog keys of the four quarters of an ordinary or split cell."""
    tag, place = key >> 32, key & 0xffffffff
    if 0 < tag < 256 or tag >> 8 >= FINE_LEVEL-16:
        raise ValueError("Cannot split this cell")
    return tuple((((tag >> 8)+1) << 8 | (tag & 63) << 2 | i) << 32 | place for i in range(4))


# Each plan looks at the same few thousand cells as the one before.
@lru_cache(maxsize=1 << 16)
def _cell(ident):
    row, col, tag = ident >> 16 & 0x7fff, ident & 65535, ident >> 32
    if tag < 256:
        return Cell(row, col, 16-tag)
    for i in range((tag >> 8)-1, -1, -1):
        digit = tag >> 2*i & 3
        row, col = row << 1 | digit >> 1, col << 1 | digit & 1
    return Cell(row, col, 16+(tag >> 8))


@lru_cache(maxsize=1 << 16)
def _parent(row, col, up, level):
    return Cell(row >> up, col >> up, level)


@lru_cache(maxsize=1 << 16)
def _frame(row, col, level):
    cell = Cell(row, col, level)
    return cell.lat, cell.lon, cell.width, cell.height


def level_of(key):
    tag = key >> 32
    return 16+(tag >> 8) if tag >= 256 else 16-tag


@dataclass(frozen=True, slots=True)
class Cell:
    """One octree footprint. Level 16 is the ordinary cell of 600 m or so.

    Levels 15 and 14 merge 2 x 2 and 4 x 4 of them for the distance. All
    of them share one longitude width except in the row next to each pole.
    Levels 17 to 20 are quarters of quarters for the closest buildings.
    """
    row: int
    col: int
    level: int = 16

    @classmethod
    def at(cls, lat, lon):
        if not (-90 <= lat <= 90 and math.isfinite(lon)):
            raise ValueError("Invalid coordinates")
        row = min(NROWS - 1, int((lat + 90) / STEP))
        return cls(row, int((wrap(lon) + 180) / cell_width(row)))

    @staticmethod
    def of(ident):
        """From a catalog key. Ignore the flag of a generated fixture."""
        return _cell(ident)

    def parent(self, level):
        return _parent(self.row, self.col, self.level-level, level)

    @property
    def frame(self):
        """Latitude, longitude, width and height, for plans that ask for them all the time."""
        return _frame(self.row, self.col, self.level)

    @property
    def ident(self):
        """The catalog key.

        Bits 32 and up count the merged levels, or hold the depth of a split
        cell times 256 plus two bits per depth: 1 is east and 2 is north.
        """
        depth = self.level-16
        if depth <= 0:
            return -depth << 32 | self.row << 16 | self.col
        tag = depth
        for i in range(depth-1, -1, -1):
            tag = tag << 2 | (self.row >> i & 1) << 1 | self.col >> i & 1
        tag = depth << 8 | tag & (1 << 2*depth)-1
        return tag << 32 | (self.row >> depth) << 16 | self.col >> depth

    @property
    def key(self):
        return f"{self.ident:08x}"

    @property
    def base(self):
        """Source level of the first model of this cell, as sharp as its area."""
        return self.level if self.level <= 16 else self.level+1

    @property
    def sharpest(self):
        return self.level+2 if self.level > 16 else 18 if self.level == 16 else self.level

    @property
    def span(self):
        """Ordinary cells along each side."""
        return 1 << 16-self.level if self.level <= 16 else 1/(1 << self.level-16)

    @property
    def height(self):
        return STEP * self.span

    @property
    def width(self):
        return cell_width(int(self.row * self.span)) * self.span

    @property
    def place(self):
        """Northwest corner and side, as fractions of its ordinary cell."""
        n = 1 << max(0, self.level-16)
        return (self.col % n)/n, (n-1-self.row % n)/n, 1/n

    @property
    def lat(self):
        return -90 + (self.row + 0.5) * self.height

    @property
    def lon(self):
        return -180 + (self.col + 0.5) * self.width

    @property
    def size(self):
        east, north = axes(self.lat)
        return east * self.width, north * self.height

    def path(self):
        lat, lon = self.lat, self.lon
        west = int((lon + 180) // 90) * 90 - 180
        south = 0 if lat >= 0 else -90
        span = width = 90
        roots = ("20", "21", "30", "31") if lat >= 0 else ("02", "03", "12", "13")
        path = roots[(west + 180) // 90]
        for _ in range(self.level-2):
            span /= 2
            digit = 0
            if lat >= south + span:
                south += span
                digit |= 2
            if south != -90 and south + span != 90:
                width /= 2
                if lon >= west + width:
                    west += width
                    digit |= 1
            path += str(digit)
        return path

    def offset(self, east, south):
        x, z = axes(self.lat)
        return self.lat - south / z, wrap(self.lon + east / x)


def distance(lat, lon, a, b):
    x = wrap(b - lon) * math.cos(math.radians((lat + a) / 2))
    return DEG * math.hypot(a - lat, x)


def tangent(points, cell):
    """Convert provider spherical Earth coordinates to a WGS84 tangent frame.

    Keep double precision until the sector origin has been subtracted. Y is
    the source height measured in metres about the sea-level cell origin.
    """
    xyz = np.asarray(points, dtype=np.float64)
    x, y, z = xyz.T
    rho = np.hypot(x, y)
    height = np.hypot(rho, z) - RADIUS
    if not np.isfinite(height).all() or np.max(np.abs(height)) >= 12000:
        raise ValueError("Invalid source elevation")
    phi = np.arctan2(z, rho)
    theta = np.arctan2(y, x)
    lat, lon = math.radians(cell.lat), math.radians(cell.lon)
    ecc = 6.6943799901413165e-3
    sin, cos = np.sin(phi), np.cos(phi)
    s, c = math.sin(lat), math.cos(lat)
    n = 6378137 / np.sqrt(1 - ecc * sin * sin)
    n0 = 6378137 / math.sqrt(1 - ecc * s * s)
    horizontal = (n + height) * cos
    east = horizontal * np.sin(theta - lon)
    radial = horizontal * np.cos(theta - lon) - n0 * c
    vertical = (n * (1 - ecc) + height) * sin - n0 * (1 - ecc) * s
    out = np.column_stack((east, c * radial + s * vertical, s * radial - c * vertical))
    if np.max(np.abs(out[:, (0, 2)])) > 3000:
        raise ValueError("Mesh outside requested cell")
    return out.astype(np.float32)
