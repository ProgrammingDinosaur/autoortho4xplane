"""Fit a cell to the loaded terrain, clip it and build an OBJ8 / BC1 pair."""
from dataclasses import dataclass
import io
import math
import struct

import numpy as np
from PIL import Image

from .rocktree import Piece, Unavailable, MAX_TRIANGLES, MAX_VERTICES, MAX_PARTS


def _grid(points, size, width):
    return np.clip((points / np.asarray(size) + .5) * (width-1), 0, width-1).T


def _interpolate(grid, u, v):
    width = grid.shape[0]
    i, j = u.astype(int).clip(max=width-2), v.astype(int).clip(max=width-2)
    a, b = u-i, v-j
    return ((grid[j, i]*(1-a) + grid[j, i+1]*a)*(1-b) +
            (grid[j+1, i]*(1-a) + grid[j+1, i+1]*a)*b)


@dataclass(frozen=True)
class Terrain:
    """Odd square of XPLM hits from northwest to southeast, including edges."""

    heights: tuple
    water: int = 0

    def __post_init__(self):
        if (len(self.heights) not in (9, 225) or not all(-1000 < h < 10000 for h in self.heights)
                or not 0 <= self.water < 1 << len(self.heights)):
            raise ValueError("Bad terrain grid")

    @property
    def wet_grid(self):
        return np.array([(self.water >> i) & 1 for i in range(len(self.heights))], np.int32)

    def sample(self, points, cell):
        width = math.isqrt(len(self.heights))
        u, v = _grid(points, cell.size, width)
        h = _interpolate(np.asarray(self.heights).reshape(width, width), u, v)
        wet = self.wet_grid[np.rint(u).astype(int) + width*np.rint(v).astype(int)]
        return h, wet.astype(bool)

    def water_crossing(self, points, faces, cell):
        # Integral-image lookup over the full triangle box, so a broad
        # triangle with three dry corners cannot cover a sampled channel.
        width = math.isqrt(len(self.heights))
        integral = self.wet_grid.reshape(width, width).cumsum(0).cumsum(1)
        integral = np.pad(integral, ((1, 0), (1, 0)))
        uv = _grid(points, cell.size, width).T[faces]
        l, t = np.floor(uv.min(axis=1)).astype(int).T
        r, b = np.ceil(uv.max(axis=1)).astype(int).T + 1
        return (integral[b, r]-integral[b, l]-integral[t, r]+integral[t, l]) > 0


@dataclass(slots=True)
class Asset:
    obj: bytes
    dds: bytes
    altitude: float
    triangles: int
    residual: float
    removed: int
    raw_residual: float = 0.


def _offset(cell, pieces, vertices, delta, wet):
    """Use near-ground, upward-facing surfaces to estimate a small local bias.

    Rocktree heights are already sea-level estimates. A lone roof, an
    underground layer or an arbitrary lowest vertex is not a datum. Ground
    farther than one plausible correction from the loaded surface is
    unresolved. The correction goes to zero along shared sector edges.
    """
    horizontal = np.zeros(len(delta), dtype=bool)
    start = 0
    for p in pieces:
        a, b, c = p.xyz[p.faces].transpose(1, 0, 2)
        n = np.cross(b-a, c-a)
        flat = n[:, 1] > .8 * np.linalg.norm(n, axis=1)
        horizontal[start+p.faces[flat]] = True
        start += len(p.xyz)
    xz = vertices[:, (0, 2)]
    u, v = _grid(xz, cell.size, 5)
    bins = np.rint(u).astype(int) + 5*np.rint(v).astype(int)
    # Separate observed ground from structures using the loaded terrain.
    # Ignore large, implausible offsets instead of dragging high roofs down.
    eligible = horizontal & ~wet & (np.abs(delta) <= 5)
    if not np.any(eligible):
        if wet.any() and np.any(delta[wet] > 3):
            return np.zeros_like(delta), 0., 0.
        raise Unavailable("No ground observations near active terrain")
    samples = np.full(25, np.nan)
    sites = []
    indices = np.flatnonzero(eligible)
    grouped = bins[indices]
    order = np.argsort(grouped)
    keys, starts, counts = np.unique(grouped[order], return_index=True, return_counts=True)
    for k, pos, count in zip(keys, starts, counts):
        if count >= 3:
            site = indices[order[pos:pos+count]]
            sites.append(site)
            samples[k] = np.median(delta[site])
    ok = np.isfinite(samples)
    if ok.sum() < 3:
        raise Unavailable("Insufficient ground coverage")
    raw = float(np.quantile(np.abs(samples[ok]), .95))
    grid = np.clip(np.nan_to_num(samples.reshape(5, 5)), -3., 3.)
    # Fade only in the final terrain-probe interval. Forcing entire outer
    # bins to zero threw away observations up to a quarter cell inland.
    edge = np.minimum.reduce((u, v, 4-u, 4-v))
    blend = np.clip(edge * 14 / 4, 0., 1.)
    adjustment = _interpolate(grid, u, v) * blend
    # Compare the same observations before and after fitting, including
    # the edge taper and interpolation actually used by the exported mesh.
    fitted = [np.median(delta[site]-adjustment[site]) for site in sites]
    residual = float(np.quantile(np.abs(fitted), .95))
    if residual > 4.5:
        raise Unavailable("Uncertain terrain fit")
    return -adjustment, residual, raw


def fit(cell, pieces, terrain, protected=None, synthetic=False):
    origin = float(terrain.heights[len(terrain.heights)//2])
    vertices = np.concatenate([p.xyz for p in pieces])
    ground, wet = terrain.sample(vertices[:, (0, 2)], cell)
    delta = vertices[:, 1] - ground
    xz = vertices[:, (0, 2)] / cell.size + .5
    if not np.isfinite(vertices).all() or xz.min() < -.1 or xz.max() > 1.1:
        raise ValueError("Inconsistent sector transform")
    if synthetic:
        correction, residual, raw = ground, 0., 0.
    else:
        correction, residual, raw = _offset(cell, pieces, vertices, delta, wet)
    result = []
    removed = start = 0
    for p in pieces:
        size = len(p.xyz)
        xyz = p.xyz.copy()
        xyz[:, 1] += correction[start:start+size] - origin
        above = xyz[:, 1] + origin - ground[start:start+size]
        start += size
        faces = p.faces
        top = above[faces].max(axis=1)
        keep = top > 1.6
        if terrain.water:
            crossing = terrain.water_crossing(xyz[:, (0, 2)], faces, cell)
            keep &= ~crossing | (above[faces].min(axis=1) > 3)
        if protected is not None:
            import shapely
            tri = xyz[faces][..., (0, 2)]
            left, bottom, right, upper = protected.bounds
            touched = (keep & (tri[:, :, 0].max(1) >= left) & (tri[:, :, 0].min(1) <= right)
                       & (tri[:, :, 1].max(1) >= bottom) & (tri[:, :, 1].min(1) <= upper))
            if touched.any():
                # Test the full triangle, including edges crossing a runway.
                keep[touched] = ~shapely.intersects(protected, shapely.polygons(tri[touched]))
        removed += len(faces) - int(keep.sum())
        if not keep.any():
            continue
        indices, remap = np.unique(faces[keep].reshape(-1), return_inverse=True)
        result.append(Piece(xyz[indices], p.uv[indices], remap.reshape(-1, 3), p.jpeg))
    if not result:
        raise Unavailable("No geometry after terrain and airport protection")
    return result, origin, residual, removed, raw


def atlas(parts, limit):
    """Pack in stable order, preserving aspect ratios and replicated gutters."""
    count = len(parts)
    if not 1 <= count <= MAX_PARTS or limit not in (512, 1024, 2048):
        raise ValueError("Atlas limits")
    cols = math.ceil(math.sqrt(count))
    size = min(limit, 1 << (cols * 528 - 1).bit_length())
    step = size // cols
    atlas = Image.new("RGB", (size, size))
    uvs = []
    for i, p in enumerate(parts):
        x, y = (i % cols) * step, (i // cols) * step
        with Image.open(io.BytesIO(p.jpeg), formats=["JPEG"]) as im:
            if im.width > 4096 or im.height > 4096 or im.width * im.height > 4_194_304:
                raise ValueError("Oversized JPEG")
            im.draft("RGB", (step - 16, step - 16))
            im.thumbnail((step - 16, step - 16), Image.Resampling.LANCZOS)
            rgb = np.asarray(im.convert("RGB"))
        h, w, _ = rgb.shape
        patch = np.pad(rgb, ((8, step-h-8), (8, step-w-8), (0, 0)), mode="edge")
        atlas.paste(Image.fromarray(patch), (x, y))
        coords = (np.clip(p.uv, 0, 1) * [w, h] + [x + 8, y + 8]) / size
        coords[:, 1] = 1 - coords[:, 1]
        uvs.append(coords)
    return atlas, np.concatenate(uvs)


def dds_bc1(image):
    """The Pillow BC1 encoder writes one level. Include the full chain to 1x1."""
    if image.width != image.height or image.width & (image.width - 1) or image.width > 2048:
        raise ValueError("Expected square power-of-two atlas")
    result = bytearray()
    mip_count = image.width.bit_length()
    for level in range(mip_count):
        buf = io.BytesIO()
        image.convert("RGBA").save(buf, format="DDS", pixel_format="DXT1")
        data = buf.getvalue()
        expected = 8 * ((image.width + 3) // 4) ** 2
        if data[84:88] != b"DXT1" or len(data) != 128 + expected:
            raise ValueError("Invalid BC1 level")
        if level == 0:
            result.extend(data[:128])
            struct.pack_into("<I", result, 8, 0x000A1007)
            struct.pack_into("<I", result, 20, expected)
            struct.pack_into("<I", result, 28, mip_count)
            struct.pack_into("<I", result, 108, 0x00401008)
        result.extend(data[128:])
        if image.width > 1:
            image = image.resize((image.width//2, image.height//2), Image.Resampling.BOX)
    return bytes(result)


def obj8(parts, uv):
    points = np.concatenate([p.xyz for p in parts])
    offsets = np.cumsum([0] + [len(p.xyz) for p in parts[:-1]])
    indices = np.concatenate([p.faces + offset for p, offset in zip(parts, offsets)])
    if (indices.min() < 0 or indices.max() >= len(points) or not np.isfinite(uv).all()
            or len(uv) != len(points)):
        raise ValueError("Invalid vertex attributes")
    a, b, c = points[indices].transpose(1, 0, 2)
    normals = np.cross(b - a, c - a)
    good = np.linalg.norm(normals, axis=1) > 1e-5
    normals, indices = normals[good], indices[good]
    if not len(indices):
        raise Unavailable("Degenerate geometry")
    # Source strips are counter-clockwise. OBJ8 requires clockwise faces
    # with outward normals. Preserve UV and hard seams at separate vertices.
    smooth = np.zeros_like(points)
    for corner in indices.T:
        np.add.at(smooth, corner, normals)
    lengths = np.linalg.norm(smooth, axis=1)
    smooth[lengths < 1e-6] = [0, 1, 0]
    smooth /= np.linalg.norm(smooth, axis=1)[:, None]
    order = indices[:, [0, 2, 1]].ravel()
    size = len(order)
    head = f"I\n800\nOBJ\n\nTEXTURE texture.dds\nPOINT_COUNTS {len(points)} 0 0 {size}\n"
    out = io.BytesIO()
    out.write(head.encode("ascii"))
    fmt = b"VT %.3f %.3f %.3f %.4f %.4f %.4f %.6f %.6f\n"
    out.writelines(fmt % tuple(row) for row in np.column_stack((points, smooth, uv)).tolist())
    groups = size // 10 * 10
    fmt = b"IDX10" + b" %d" * 10 + b"\n"
    out.writelines(fmt % tuple(row) for row in order[:groups].reshape(-1, 10).tolist())
    for i in order[groups:]:
        out.write(b"IDX %d\n" % i)
    out.write(b"TRIS 0 %d\n" % size)
    return out.getvalue(), len(indices)


def convert(cell, pieces, terrain, texture_size, protected=None, synthetic=False, check=lambda: None):
    if (not pieces or len(pieces) > MAX_PARTS or sum(len(p.xyz) for p in pieces) > MAX_VERTICES
            or sum(len(p.faces) for p in pieces) > MAX_TRIANGLES):
        raise ValueError("Cell outside conversion limits")
    check()
    for part in pieces:
        if (part.xyz.ndim != 2 or part.xyz.shape[1] != 3 or not len(part.xyz)
                or part.uv.shape != (len(part.xyz), 2) or not np.isfinite(part.uv).all()
                or part.faces.ndim != 2 or part.faces.shape[1] != 3 or not len(part.faces)
                or part.faces.dtype.kind not in "iu" or part.faces.min() < 0
                or part.faces.max() >= len(part.xyz)):
            raise ValueError("Invalid mesh arrays")
    parts, alt, error, removed, raw = fit(cell, pieces, terrain, protected, synthetic)
    check()
    texture, uv = atlas(parts, texture_size)
    check()
    obj, triangles = obj8(parts, uv)
    check()
    dds = dds_bc1(texture)
    return Asset(obj, dds, alt, triangles, error, removed, raw)
