"""Geographic cells and local east/up/south coordinates, independent of XPLM."""
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class Cell:
    row: int
    col: int

    @classmethod
    def at(cls, lat, lon):
        if not (-90 <= lat <= 90 and math.isfinite(lon)):
            raise ValueError("Invalid coordinates")
        row = min(NROWS - 1, int((lat + 90) / STEP))
        return cls(row, int((wrap(lon) + 180) / cell_width(row)))

    @property
    def key(self):
        return f"{self.row:04x}{self.col:04x}"

    @property
    def lat(self):
        return -90 + (self.row + 0.5) * STEP

    @property
    def lon(self):
        return -180 + (self.col + 0.5) * cell_width(self.row)

    @property
    def size(self):
        east, north = axes(self.lat)
        return east * cell_width(self.row), north * STEP

    def path(self):
        lat, lon = self.lat, self.lon
        west = int((lon + 180) // 90) * 90 - 180
        south = 0 if lat >= 0 else -90
        span = width = 90
        roots = ("20", "21", "30", "31") if lat >= 0 else ("02", "03", "12", "13")
        path = roots[(west + 180) // 90]
        for _ in range(14):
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
