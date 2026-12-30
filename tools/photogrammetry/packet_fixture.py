"""Deterministic synthetic geometry for local provider and refinement tests."""
from functools import lru_cache
import math
import struct

import numpy as np

from autoortho.photogrammetry import geo


def var(n):
    return bytes([n]) if n < 128 else bytes([128 | (n & 127)]) + var(n >> 7)


def field(number, blob):
    return var(number*8 + 2) + var(len(blob)) + blob


def _matrix(cell, suffix, msl):
    """Local quantized source coordinates on the provider sphere."""
    width, depth = cell.size
    x, z = -width/2, -depth/2
    for digit in map(int, suffix):
        width /= 2
        depth /= 2
        x += (digit & 1)*width
        z += (1 - ((digit >> 1) & 1))*depth
    lat, lon = math.radians(cell.lat), math.radians(cell.lon)
    east = np.array([-math.sin(lon), math.cos(lon), 0])
    up = np.array([math.cos(lat)*math.cos(lon), math.cos(lat)*math.sin(lon), math.sin(lat)])
    south = np.cross(east, up)
    mat = np.eye(4)
    mat[:3, :3] = np.column_stack((east*width/256, up, south*depth/256))
    mat[:3, 3] = up*(geo.RADIUS+msl) + x*east + z*south
    return field(1, mat.T.astype("<f8").tobytes())


def packet(cell, suffix, jpg, *, height=20, layers=True, collapsed=False, walls=False, msl=15, solid=False):
    """Four ground quads and four roofs per mesh, optionally with walls."""
    xyz, coords, strip, runs = [], [], [], []
    for i in range(4):
        start = len(strip)
        u = (i & 1)*128
        v = (1-(i >> 1))*128
        for y, origin in ((0, 8), (height, 64)):
            if strip:
                strip.extend((1, 0, 1, 0, 0, 0))
            else:
                strip.extend((0, 0, 0, 0))
            side = 16 if y == 0 else 32
            for dx, dz in ((0, 0), (0, side), (side, 0), (side, side)):
                if walls and y:
                    xyz.append((u+origin+dx, y if dz else 2, v+origin))
                else:
                    xyz.append((u+origin, y, v+origin) if collapsed else (u+origin+dx, y, v+origin+dz))
                coords.append((u+origin+dx, v+origin+dz))
        if solid:
            # Roof above, four outward-facing walls. Ground samples are still
            # independent so the real terrain fitter can estimate the offset.
            for x0, z0, x1, z1 in ((64, 64, 96, 64), (96, 64, 96, 96),
                                   (96, 96, 64, 96), (64, 96, 64, 64)):
                strip.extend((1, 0, 1, 0, 0, 0))
                for xw, zw, uw in ((x0, z0, 0), (x1, z1, 1)):
                    for yw in (0, height):
                        xyz.append((u+xw, yw, v+zw))
                        coords.append((uw*248, 4 if yw else 252))
        runs.append(len(strip)-start)
    vertices = np.diff(xyz, axis=0, prepend=0).astype("u1").T.tobytes()
    uv = (struct.pack("<HH", 255, 255)
          + np.diff(coords, axis=0, prepend=0).astype("u1").T.tobytes() + bytes(len(coords)*2))
    mesh = (field(1, vertices) + field(3, var(len(strip)) + bytes(strip))
            + field(6, field(1, jpg)) + field(7, uv))
    if layers:
        mesh += field(8, var(len(runs)) + bytes(runs))
    return _matrix(cell, suffix, msl) + field(2, mesh)


def _quarter(quad, q, step, x, z, h):
    # Use exactly the same triangulation at every level. Cutting through
    # a quad could otherwise alter a few raster samples after OBJ rounding.
    l = x+step//4*(2 if q & 1 else 1)
    t = z+step//4*(1 if q & 2 else 2)
    r, b = l+step//4, t+step//4
    if q == 2:
        e = step//8
        quad([(x, 0, z), (x, 0, z+e), (x+e, 0, z), (x+e, 0, z+e)])
    quad([(l, h, t), (l, h, b), (r, h, t), (r, h, b)])
    ring = [(l, t), (r, t), (r, b), (l, b), (l, t)]
    for side in (0 if q & 2 else 2, 1 if q & 1 else 3):
        (x, z), (u, v) = ring[side:side+2]
        quad([(x, 0, z), (x, h, z), (u, 0, v), (u, h, v)])


def _chart(uv, n):
    """In the material study, give each generated quad its own UV chart.

    At most 13 quads per tower. The 256-unit grid stays exact at every
    level. Ordinary geometry checks deliberately retain their shared UVs.
    """
    step = 256 // (4*n)
    row, col = divmod(len(uv)//4, 4*n)
    left, top = col*step+1, row*step+1
    right, bottom = left+step-2, top+step-2
    uv.extend(((left, bottom), (left, top), (right, bottom), (right, top)))


@lru_cache(maxsize=32)
def _block_mesh(n, start_x, start_z, jpg, closeup=False, charts=False):
    """The exact same buildings at each subdivision, including every wall.

    A cell contains 16 by 16 towers. Quantization is exact even at L16.
    Adjacent packets share a footprint but never a building. A different
    silhouette during replacement therefore signals a bug in the pipeline.
    """
    step = 256 // n
    xyz, uv, strip = [], [], []
    counts = []

    def quad(points):
        strip.extend((1, 0, 1, 0, 0, 0) if strip else (0, 0, 0, 0))
        xyz.extend(points)
        if charts:
            return _chart(uv, n)
        uv.extend(((4, 252), (4, 4), (252, 252), (252, 4)))

    for digit in range(4):
        begin = len(strip)
        for row in range(n):
            for col in range(n):
                part = int(col >= n/2)+2*int(row < n/2)
                if part != digit:
                    continue
                h = 10+((col+start_x)*5 + (row+start_z)*7) % 19
                if closeup:
                    for q in range(4):
                        _quarter(quad, q, step, col*step, row*step, h)
                    continue
                left, north = step*col+step//4, step*row+step//4
                right, south = left+step//2, north+step//2
                # Independent flat observations for the production MSL fit.
                for y, x, z, edge in ((0, step*col, step*row, step//8),
                                      (h, left, north, step//2)):
                    quad([(x, y, z), (x, y, z+edge), (x+edge, y, z), (x+edge, y, z+edge)])
                ring = [(left, north), (right, north), (right, south), (left, south), (left, north)]
                for (x, z), (u, v) in zip(ring, ring[1:]):
                    quad([(x, 0, z), (x, h, z), (u, 0, v), (u, h, v)])
        counts.append(len(strip)-begin)
    vertices = np.diff(xyz, axis=0, prepend=0).astype("u1").T.tobytes()
    coords = (struct.pack("<HH", 255, 255) + np.diff(uv, axis=0, prepend=0).astype("u1").T.tobytes()
              + bytes(len(uv)*2))
    mesh = (field(1, vertices) + field(3, var(len(strip))+bytes(strip)) + field(6, field(1, jpg))
            + field(7, coords) + field(8, var(4)+b"".join(map(var, counts))))
    return field(2, mesh)


@lru_cache(maxsize=256)
def _quarters(height, suffix, jpg, charts=False):
    """Partition one tower into four roof quadrants with shared outer walls.

    Keep the exact L20 transform for all quarters so the centre and edges
    coincide bit for bit. Each quarter occupies a single L22 subquadrant.
    There are no internal partition walls and no additional foundations.
    """
    xyz, uv, strip = [], [], []
    runs = [0]*4

    def quad(points):
        strip.extend((1, 0, 1, 0, 0, 0) if strip else (0, 0, 0, 0))
        xyz.extend(points)
        if charts:
            return _chart(uv, 1)
        uv.extend(((4, 252), (4, 4), (252, 252), (252, 4)))

    for q in range(4):
        if suffix and int(suffix[0]) != q:
            continue
        if len(suffix) >= 2 and int(suffix[1]) != (q ^ 3):
            continue
        start = len(strip)
        _quarter(quad, q, 256, 0, 0, height)
        runs[q if not suffix else q ^ 3] = len(strip)-start
    if not strip:
        raise ValueError("Requested an unoccupied quarter")
    vertices = np.diff(xyz, axis=0, prepend=0).astype("u1").T.tobytes()
    coords = (struct.pack("<HH", 255, 255)+np.diff(uv, axis=0, prepend=0).astype("u1").T.tobytes()
              + bytes(len(uv)*2))
    mesh = (field(1, vertices) + field(3, var(len(strip))+bytes(strip)) + field(6, field(1, jpg))
            + field(7, coords) + field(8, var(4)+b"".join(map(var, runs))))
    return field(2, mesh)


def city_blocks(cell, suffix, jpg, msl, *, closeup=False, charts=False):
    n, x, z = 16, 0, 0
    for digit in map(int, suffix[:4]):
        n //= 2
        x += (digit & 1)*n
        z += (1-(digit >> 1 & 1))*n
    if closeup and 4 <= len(suffix) <= 6:
        return _matrix(cell, suffix[:4], msl) + _quarters(10+(x*5+z*7) % 19, suffix[4:], jpg, charts)
    if len(suffix) > 4:
        raise ValueError("This test district does not support the requested depth")
    # Only the synthetic height pattern varies among packets at equal depth.
    return _matrix(cell, suffix, msl) + _block_mesh(n, x, z, jpg, closeup, charts)
