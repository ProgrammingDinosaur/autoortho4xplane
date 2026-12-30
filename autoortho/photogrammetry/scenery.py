"""Fit a cell to the loaded terrain, clip it and build an OBJ8 / BC1 pair."""
from dataclasses import dataclass, field, replace
import io
import math

import numpy as np
from PIL import Image

from . import native, night
from .bc1 import DAY_SIDES, LIT_SIZES, dds_bc1
from .elevation import SIDE, Profile
from .surfaces import (CLEARANCE, FLOOR, GROUND, HILLSIDE, RAISE, STAND, WALLED, _normals, clip_walls, excluded,
                       hillside, hillside_town, low_sheets, positions, quay_feet, repair, waves)
from .rocktree import Piece, Unavailable, MAX_TRIANGLES, MAX_VERTICES, MAX_PARTS


# How much more green than red and blue there is in a tree, as a part of all three.
GREEN = .05

MOUNTAIN_LEVEL = 18
MOUNTAIN_ALTITUDE = 2400., 2500.
MOUNTAIN_GRADE = .10, .25
GRADE_RADIUS = 200.
MOUNTAIN_CLEARANCE = 1.88
MAX_AREA_GROWTH = 3.


class NoVisibleGeometry(Unavailable):
    """The complete, fitted mesh contained no faces suitable for display."""


class ClippedReplacement(NoVisibleGeometry):
    def __init__(self, indices):
        super().__init__("A replacement was fully clipped")
        self.indices = tuple(indices)


def raised_area(cell, parts, terrain, protected=None, *, digit=None):
    """Rank competing vertical layers using decoded MSL geometry.

    This is an ordering hint. The normal terrain fit, full airport intersection
    and water checks remain mandatory on the selected set of faces.
    """
    score = 0.
    for part in parts:
        faces = part.faces if digit is None else part.faces[(part.octants & (1 << digit)) != 0]
        if not len(faces):
            continue
        a, b, c = part.xyz[faces].transpose(1, 0, 2)
        centre = (a+b+c)/3.
        ground, _ = terrain.sample(centre[:, (0, 2)], cell)
        raised = centre[:, 1] > ground+3.
        if protected is not None:
            import shapely
            raised &= ~shapely.intersects_xy(protected, centre[:, 0], centre[:, 2])
        if raised.any():
            normal = np.cross(b[raised]-a[raised], c[raised]-a[raised])
            # Prefer real walls over large, nearly horizontal ground patches.
            score += float((np.hypot(normal[:, 0], normal[:, 2])+.15*abs(normal[:, 1])).sum())
    return score


def wall_samples(cell, parts, terrain, origin):
    """One area-weighted centre per 1/16 cell square. No source buffers escape."""
    sums = np.zeros((4, 256), dtype=np.float64)
    for piece in parts:
        a, b, c = piece.xyz[piece.faces].transpose(1, 0, 2)
        normal = np.cross(b-a, c-a)
        area = np.linalg.norm(normal, axis=1)*.5
        steep = np.flatnonzero(np.abs(normal[:, 1]) < area)
        if not len(steep):
            continue
        centre = (a[steep]+b[steep]+c[steep])/3
        ground, _ = terrain.sample(centre[:, (0, 2)], cell)
        height = centre[:, 1]+origin-ground
        use = height > 3
        x, z = centre[use, 0], centre[use, 2]
        col, row = np.clip(((np.array([x, -z]).T/cell.size+.5)*16).astype(int), 0, 15).T
        ids, weights = row*16+col, area[steep][use]
        # Filter walls against the terrain beneath them, but project their
        # fitted MSL height. A hillside need not share the camera's ground.
        altitude = centre[use, 1]+origin
        for i, values in enumerate((weights, weights*x, weights*z, weights*altitude)):
            sums[i] += np.bincount(ids, values, minlength=256)
    bins = np.flatnonzero(sums[0] >= 10.)
    row, col = np.divmod(bins, 16)
    code = (row//8*2+col//8)*4 + (row//4%2)*2 + col//4%2
    child = (row//2%2)*2 + col//2%2
    samples = np.vstack((code, child, sums[1:, bins]/sums[0, bins], sums[0, bins])).astype(np.float32)
    samples.flags.writeable = False
    return samples


def _grid(points, size, width, place=(0., 0., 1.)):
    left, top, side = place
    return np.clip(((points / np.asarray(size) + .5) * side + (left, top)) * (width-1), 0, width-1).T


def _interpolate(grid, u, v):
    width = grid.shape[0]
    i, j = u.astype(int).clip(max=width-2), v.astype(int).clip(max=width-2)
    a, b = u-i, v-j
    return ((grid[j, i]*(1-a) + grid[j, i+1]*a)*(1-b) +
            (grid[j+1, i]*(1-a) + grid[j+1, i+1]*a)*b)


@dataclass(frozen=True)
class Terrain:
    """Odd square of XPLM hits from northwest to southeast, including edges.

    A split cell reads its part of the grid around its ordinary cell.
    """

    heights: tuple
    water: int = 0
    place: tuple = (0., 0., 1.)

    def __post_init__(self):
        if (len(self.heights) not in (9, 225) or not all(-1000 < h < 10000 for h in self.heights)
                or not 0 <= self.water < 1 << len(self.heights)):
            raise ValueError("Bad terrain grid")

    @property
    def wet_grid(self):
        return np.array([(self.water >> i) & 1 for i in range(len(self.heights))], np.int32)

    @property
    def centre(self):
        """Ground height at the origin of the model."""
        left, top, side = self.place
        if side == 1:
            return float(self.heights[len(self.heights)//2])
        width = math.isqrt(len(self.heights))
        at = np.array([left+side/2, top+side/2])*(width-1)
        return float(_interpolate(np.asarray(self.heights).reshape(width, width), at[:1], at[1:])[0])

    def sample(self, points, cell):
        width = math.isqrt(len(self.heights))
        u, v = _grid(points, cell.size, width, self.place)
        h = _interpolate(np.asarray(self.heights).reshape(width, width), u, v)
        wet = self.wet_grid[np.rint(u).astype(int) + width*np.rint(v).astype(int)]
        return h, wet.astype(bool)

    def water_crossing(self, points, faces, cell, reach=0):
        # Integral-image lookup over the full triangle box, so a broad
        # triangle with three dry corners cannot cover a sampled channel.
        width = math.isqrt(len(self.heights))
        integral = self.wet_grid.reshape(width, width).cumsum(0).cumsum(1)
        integral = np.pad(integral, ((1, 0), (1, 0)))
        uv = _grid(points, cell.size, width, self.place).T[faces]
        l, t = np.floor(uv.min(axis=1)).astype(int).T
        r, b = np.ceil(uv.max(axis=1)).astype(int).T + 1
        if reach:
            l, t = np.maximum(l-reach, 0), np.maximum(t-reach, 0)
            r, b = np.minimum(r+reach, width), np.minimum(b+reach, width)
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
    # First vertex of the L19 and L20 groups, in final OBJ8 order.
    detail_starts: tuple = ()
    base_starts: tuple = ()  # First L17 and L18 vertex if the base contains multiple levels.
    sight: object = None
    lit: bytes = b""
    # Admission provenance does not change the rendered asset or its equality.
    lighting_state: str = field(default="unknown", compare=False)
    occupied: int = 15  # One bit for each quarter in octree order.
    town_faces: int = 0  # Source triangles when filtering has left a town sparse.
    low: float = 0.  # Height of the vertices over the origin, rounded outwards.
    high: float = 0.


def _occupied(parts):
    """Where a split must replace geometry that survived the final cut."""
    mask = 0
    for part in parts:
        x, _, z = part.xyz.T
        quarter = (x >= 0).astype(np.uint8) | ((z < 0).astype(np.uint8) << 1)
        mask |= int(np.bitwise_or.reduce(1 << quarter))
        if mask == 15:
            break
    return mask


def _omit_airport_fragments(cell, xyz, above, faces, keep, cut, protected):
    """Omit compact structures opened by the airport cut, across material seams.

    Only join through elevated vertices. Joining on ground contacts would
    connect adjacent houses via the street. Match at OBJ8 position precision
    without welding the actual UVs or normals.
    """
    import shapely

    raised = above > GROUND
    coords = np.rint(xyz[raised] * 1000).astype(np.int32)
    # Sort one opaque 3-int key per position instead of comparing columns.
    keys = coords.view(np.dtype((np.void, 3 * coords.itemsize))).ravel()
    _, first, inverse = np.unique(keys, return_index=True, return_inverse=True)
    ids = np.full(len(xyz), -1, np.int32)
    ids[raised] = inverse
    seeds = ids[faces[cut]].ravel()
    seeds = seeds[seeds >= 0]
    corners = ids[faces[keep]]
    # Every surviving face has a raised corner. Substitute it for ground
    # corners so they add no links. Removed faces must never join buildings.
    corners = np.where(corners < 0, corners.max(axis=1, keepdims=True), corners)
    touched = np.zeros(len(first), bool)
    touched[seeds] = True
    if not touched[corners].any():
        return

    # Merge the labels on each triangle, shortening the parent chains
    # after every pass. Stop as soon as every triangle has one label.
    labels = np.arange(len(first), dtype=np.int32)
    for _ in range(24):
        groups = labels[corners]
        a, b, c = groups.T
        if np.array_equal(a, b) and np.array_equal(b, c):
            break
        low = np.minimum(np.minimum(a, b), c)
        np.minimum.at(labels, groups, low[:, None])
        labels = labels[labels]
    else:
        # Bound work on pathological connectivity. Keep the original cut.
        return

    # Avoid stripping connected streets or creating another cut against a
    # separately streamed cell. Only consider the local airport fringe.
    omit = np.zeros(len(labels), bool)
    omit[labels[seeds]] = True
    groups = labels[corners[:, 0]]
    selected = np.unique(corners[omit[groups]])
    # The end of a low podium, covered walk or driveway can reach the
    # boundary while the tower above it is entirely outside. A contact at
    # the bottom alone is insufficient evidence of a bisected building.
    # Require several independent high vertices above every cut contact.
    # This affects only whole-component cleanup. All crossing faces stay out.
    h = above[raised][first]
    contact = np.zeros(len(labels))
    np.maximum.at(contact, labels[seeds], h[seeds])
    threshold = np.maximum(contact+6., 1.6*contact)
    standing = labels[selected[h[selected] > threshold[labels[selected]]]]
    if len(standing):
        counts = np.bincount(standing, minlength=len(labels))
        omit[counts >= 4] = False
        selected = selected[omit[labels[selected]]]
        if not len(selected):
            return
    points = coords[first[selected]][:, (0, 2)] / 1000
    near = shapely.dwithin(protected, shapely.points(points), 90.)
    interior = (np.abs(points) < np.asarray(cell.size) / 2 - 1.).all(axis=1)
    omit[labels[selected[~(near & interior)]]] = False
    keep[keep] = ~omit[groups]


def _green(pieces, chosen, *, town=False):
    """Which faces show plants, optionally also which have urban texture."""
    result = np.zeros(len(chosen), bool)
    if town:
        built = np.zeros(len(chosen), bool)
    start = 0
    for p in pieces:
        own = (chosen >= start) & (chosen < start+len(p.faces))
        if own.any() and p.jpeg:
            with Image.open(io.BytesIO(p.jpeg)) as im:
                im.draft("RGB", (im.width//8, im.height//8))
                rgb = np.asarray(im.convert("RGB"), float)
            uv = p.uv[p.faces[chosen[own]-start]]
            centre = uv.mean(axis=1, keepdims=True)
            at = np.concatenate((centre, (uv+centre)/2), axis=1)*(rgb.shape[1], rgb.shape[0])
            x, y = np.clip(at.astype(int), 0, (rgb.shape[1]-1, rgb.shape[0]-1)).transpose(2, 0, 1)
            samples = rgb[y, x]
            colour = samples.mean(axis=1)
            red, green, blue = colour.T
            result[own] = 2*green-red-blue > GREEN*(red+green+blue)
            if town:
                varied = samples.mean(axis=2).std(axis=1) > 7.
                built[own] = varied & (colour.mean(axis=1) > 80.) & (np.ptp(colour, axis=1) < 24.)
        start += len(p.faces)
    return (result, built & ~result) if town else result


def _town_relief(cell, xyz, above):
    """House-scale relief about a smooth local offset from the simulator's ground."""
    xz = xyz[:, (0, 2)]
    # Roughly 60 m between samples, the width of a block at level 16.
    width = 11
    u, v = _grid(xz, cell.size, width)
    index = np.rint(v).astype(int)*width+np.rint(u).astype(int)

    def smooth(weights):
        grid = np.bincount(index, weights, minlength=width*width).reshape(width, width)
        for _ in range(2):
            a = np.pad(grid.T, ((1, 1), (0, 0)))
            grid = a[:-2]+2*a[1:-1]+a[2:]
        return grid

    mean = smooth(above)/np.maximum(smooth(None), 1)
    return above-_interpolate(mean, u, v)


def _lower_rim(cell, xyz, height, blocked):
    """Pull the four surrounding knots down enough to put the rim below grade.

    One shift per column keeps vertical faces and UV seams together.
    """
    width = 97  # About 6 m. Taper the edges over one house.
    u, v = _grid(xyz[:, (0, 2)], cell.size, width)
    i = u[blocked].astype(int).clip(max=width-2)
    j = v[blocked].astype(int).clip(max=width-2)
    rim = np.zeros((width, width))
    for x, z in ((i, j), (i+1, j), (i, j+1), (i+1, j+1)):
        np.maximum.at(rim, (z, x), height[blocked]+GROUND)
    return height-_interpolate(rim, u, v)


def _alignment(cell, pieces, terrain, vertices, delta, wet, profile):
    """One smooth vertical shift per column. A quarter reads that of its area."""
    field, residual, raw = profile.fit(cell, pieces, vertices, delta, wet, terrain)
    return _interpolate(field, *_grid(vertices[:, (0, 2)], cell.size, SIDE, terrain.place)), residual, raw


SURF = 3., 1.  # Metres over the sea that still belong to it, in coarse and in close sources.


def sea_level(pieces, vertices, wet):
    """Source height of the open water, or None where there is little of it or it is not level."""
    size, height, offset = [], [], 0
    for p in pieces:
        faces = p.faces[wet[offset:offset+len(p.xyz)][p.faces].all(axis=1)]
        a, b, c = vertices[offset:offset+len(p.xyz)][faces].transpose(1, 0, 2)
        normal = np.cross(b-a, c-a)
        flat = np.abs(normal[:, 1]) > .9*np.linalg.norm(normal, axis=1)
        size.append(.5*np.abs(normal[flat, 1]))
        height.append(((a+b+c)/3)[flat, 1])
        offset += len(p.xyz)
    size, height = np.concatenate(size), np.concatenate(height)
    if size.sum() < 1000.:
        return None
    order = np.argsort(height)
    middle = float(height[order][np.searchsorted(size[order].cumsum(), size.sum()/2)])
    return middle if size[np.abs(height-middle) < 1.].sum() > .5*size.sum() else None


def _shore_walls(xyz, faces, possible):
    """Packets and their octants have vertical skirts even on open water."""
    index = np.flatnonzero(possible)
    if not len(index):
        return possible
    for axis in (0, 2):
        lo, hi = xyz[:, axis].min(), xyz[:, axis].max()
        if hi-lo > .1:
            # A skirt follows the edge or midline to within centimetres.
            mid = (lo+hi)*.5
            along = xyz[:, axis][faces[index]]
            start, end = along.min(axis=1), along.max(axis=1)
            seam = (end <= lo+.05) | (start >= hi-.05) | ((start >= mid-.05) & (end <= mid+.05))
            possible[index[seam]] = False
    return possible


def _smoothstep(value, low, high):
    t = np.clip((value-low)/(high-low), 0., 1.)
    return t*t*(3.-2.*t)


def _mountain_grade(cell, terrain):
    heights = np.asarray(terrain.heights).reshape(SIDE, SIDE)
    dx, dz = np.asarray(cell.parent(16).size)/(SIDE-1)

    def grade(rows, step):
        radius = max(1, min(SIDE//2, round(GRADE_RADIUS/step)))
        i = np.arange(SIDE)
        lo, hi = np.maximum(0, i-radius), np.minimum(SIDE-1, i+radius)
        rise = np.pad(np.abs(np.diff(rows, axis=1)).cumsum(1), ((0, 0), (1, 0)))
        slope = (rise[:, hi]-rise[:, lo])/((hi-lo)*step)
        # Only the grade along a shared border is known on both sides.
        slope[:, [0, -1]] = 0.
        return slope

    return np.hypot(grade(heights, dx), grade(heights.T, dz).T)


def _mountain_lift(cell, pieces, terrain, vertices, ground, above, floor):
    """Bring buried detail just above the probes and fade the L18 cut to the same floor as L20."""
    if (cell.level < 16 or len(terrain.heights) != SIDE*SIDE or max(terrain.heights) <= MOUNTAIN_ALTITUDE[0]
            or not any(p.level >= MOUNTAIN_LEVEL for p in pieces)):
        return None
    uv = _grid(vertices[:, (0, 2)], cell.size, SIDE, terrain.place)
    grade = _interpolate(_mountain_grade(cell, terrain), *uv)
    gate = _smoothstep(ground, *MOUNTAIN_ALTITUDE)*_smoothstep(grade, *MOUNTAIN_GRADE)
    gate *= np.repeat([p.level >= MOUNTAIN_LEVEL for p in pieces], [len(p.xyz) for p in pieces])
    target = MOUNTAIN_CLEARANCE*gate
    fade = _smoothstep(target, 0., GROUND)
    floor -= fade*(floor-GROUND)
    return np.maximum(target-above, 0.)*fade


def _check_lift(xyz, faces, motion, keep):
    changed = keep & (motion[faces] > 0).any(axis=1)
    if not changed.any():
        return
    moved = faces[changed]
    original = xyz[moved]
    original[:, :, 1] -= motion[moved]
    before = _normals(original.astype(float))
    after = _normals(xyz[moved].round(3).astype(float))
    keep[changed] = ((np.sum(before*after, axis=1) > 0) &
                     (np.sum(after*after, axis=1) <= MAX_AREA_GROWTH**2*np.sum(before*before, axis=1)))


def _compact(faces, vertices):
    """Number referenced vertices in source order without sorting every corner."""
    used = np.zeros(vertices, bool)
    used[faces] = True
    indices = np.flatnonzero(used)
    remap = np.empty(vertices, np.intp)
    remap[indices] = np.arange(len(indices))
    return indices, remap[faces]


def fit(cell, pieces, terrain, protected=None, synthetic=False, *, added=0, skipped=None, profile=None):
    # An incomplete quarter can inherit one octant of its parent. The mask
    # removes faces, not their vertices. Only fit and check the part in use.
    if cell.level > 16 and any(0 < p.level < cell.level for p in pieces):
        pieces = list(pieces)
        for i, p in enumerate(pieces):
            if 0 < p.level < cell.level:
                used, remap = _compact(p.faces, len(p.xyz))
                pieces[i] = replace(p, xyz=p.xyz[used], uv=p.uv[used], faces=remap)
    origin = terrain.centre
    vertices = np.concatenate([p.xyz for p in pieces])
    ground, wet = terrain.sample(vertices[:, (0, 2)], cell)
    delta = vertices[:, 1] - ground
    xz = vertices[:, (0, 2)] / cell.size + .5
    if not np.isfinite(vertices).all() or xz.min() < -.1 or xz.max() > 1.1:
        raise ValueError("Inconsistent sector transform")
    surface = None
    if terrain.water and not synthetic:
        # Near a shore the lift of the land would carry the sea with it. Known
        # by its own level, it goes there too.
        level = sea_level(pieces, vertices, wet)
        if level is not None:
            surface = vertices[:, 1] <= level + np.concatenate(
                [np.full(len(p.xyz), SURF[p.level > 16]) for p in pieces])
    if synthetic:
        correction, residual, raw = ground, 0., 0.
    else:
        correction, residual, raw = _alignment(cell, pieces, terrain, vertices, delta, wet, profile or Profile())
        correction = correction + np.where(wet, 0., np.concatenate(
            [np.full(len(p.xyz), RAISE.get(p.level, 0.)) for p in pieces]))
    vertices[:, 1] += correction - origin
    above = vertices[:, 1] + origin - ground
    # Over water there is no street to mistake for the surface.
    floor = GROUND if terrain.water else np.concatenate(
        [np.full(len(p.xyz), FLOOR.get(p.level, GROUND)) for p in pieces])
    motion = None
    if not synthetic and protected is None and not terrain.water:
        motion = _mountain_lift(cell, pieces, terrain, vertices, ground, above, floor)
        if motion is not None:
            vertices[:, 1] += motion
            above += motion
    raised = above > floor
    offsets = np.cumsum([0] + [len(p.xyz) for p in pieces[:-1]])
    keep = np.empty(sum(len(p.faces) for p in pieces), bool)
    cut = np.zeros_like(keep)
    crossing = np.empty_like(keep) if terrain.water else None
    # Never recover a base across a protected footprint or from coarse sheets.
    recover = terrain.water and protected is None and any(p.level > 16 for p in pieces)
    wall = np.zeros_like(keep) if recover else None
    start = 0
    for p, offset in zip(pieces, offsets):
        # Keep terrain and polygon work bounded to one source piece.
        part = slice(offset, offset+len(p.xyz))
        xyz = vertices[part]
        faces = p.faces
        span = slice(start, start + len(faces))
        start += len(faces)
        keep[span] = raised[part][faces].any(axis=1)
        if motion is not None:
            _check_lift(xyz, faces, motion[part], keep[span])
        if terrain.water:
            crossing[span] = terrain.water_crossing(xyz[:, (0, 2)], faces, cell)
            height = above[part][faces]
            bottom = height.min(axis=1)
            stands = bottom > CLEARANCE
            if p.level > 16:
                # The hull of a ship, a quay or a house at a canal goes down to the water.
                a, b, c = xyz[faces].transpose(1, 0, 2)
                normal = np.cross(b-a, c-a)
                steep = np.abs(normal[:, 1]) < .5*np.linalg.norm(normal, axis=1)
                top = height.max(axis=1)
                stands |= steep & (top > CLEARANCE)
                if wall is not None:
                    possible = steep & crossing[span] & (top > 0.) & (bottom >= -GROUND)
                    wall[span] = _shore_walls(xyz, faces, possible)
            keep[span] &= ~crossing[span] | stands
            if surface is not None:
                # Only surviving faces at sea level need the wider shore test.
                at_sea = surface[part][faces].all(axis=1)
                if wall is not None:
                    wall[span] &= ~at_sea
                sea = np.flatnonzero(keep[span] & at_sea)
                if len(sea):
                    keep[span][sea] &= ~terrain.water_crossing(xyz[:, (0, 2)], faces[sea], cell, 1)
        if protected is not None:
            tri = xyz[faces][..., (0, 2)]
            left, bottom, right, upper = protected.bounds
            touched = (keep[span] & (tri[:, :, 0].max(1) >= left-.001) & (tri[:, :, 0].min(1) <= right+.001)
                       & (tri[:, :, 1].max(1) >= bottom-.001) & (tri[:, :, 1].min(1) <= upper+.001))
            if touched.any():
                # Test the full triangle, including edges crossing a runway.
                cut[span][touched] = excluded(protected, tri[touched])
    extra = None
    keep &= ~cut
    # At less than one triangle per 100 square metres, even a whole town
    # may have no standing walls. Leave cliffs and high-rise districts alone.
    town = (cell.level == 16 and not synthetic and protected is None and all(p.level == 16 for p in pieces)
            and len(keep)*100 < math.prod(cell.size)
            and max(np.ptp(terrain.heights), np.ptp(above)) < .2*min(cell.size))
    if keep.any() or town:
        faces = np.concatenate([p.faces.astype(np.int32, copy=False) + int(offset)
                                for p, offset in zip(pieces, offsets)])
        stand = np.concatenate([np.full(len(p.faces), STAND.get(p.level, 0.)) for p in pieces])
        ids = positions(vertices)
        if wall is not None:
            quay_feet(faces, ids, above, keep, wall)
        coarse_hill = None
        if stand.any() and not synthetic:
            hill = hillside(cell, terrain)
            # A short embankment in an otherwise level town is not a hillside.
            if (hill is not None and not terrain.water and cell.level <= 16 and stand.all()
                    and np.ptp(terrain.heights) >= HILLSIDE*min(cell.size)):
                coarse_hill = hill
            town = town and hill is not None and np.mean(hill[0] > WALLED) > .5
            urban = None
            if town:
                def houses():
                    return hillside_town(cell, vertices, faces, ids, above, _town_relief(cell, vertices, above),
                                         lambda: _green(pieces, np.arange(len(faces)), town=True), _lower_rim,
                                         crossing, keep)

                if not terrain.water:
                    urban = houses()
            if urban is None:
                keep &= ~low_sheets(cell, vertices, faces, above, hill, stand, ids,
                                    lambda chosen: _green(pieces, chosen), terrain.place, rugged=coarse_hill is not None)
            else:
                keep = urban
        if terrain.water and not synthetic:
            keep &= ~waves(vertices, faces, above, wet, ids)
        if cut.any():
            _omit_airport_fragments(cell, vertices, above, faces, keep, cut, protected)
        surviving = np.flatnonzero(keep)
        rejected = repair(cell, vertices, faces[surviving], above, water=bool(terrain.water), ids=ids, floor=floor,
                          crossing=crossing[surviving] if crossing is not None else None, hill=coarse_hill)
        if len(rejected):
            keep[surviving[rejected]] = False
        if town and terrain.water and len(surviving)*3 < len(faces):
            # The dry additions touch neither the shore nor its surviving spans.
            urban = houses()
            if urban is not None:
                keep |= urban
        if cut.any() and not terrain.water:
            extra = clip_walls(vertices, faces, vertices[:, 1]+origin-ground, keep, cut, protected,
                               (MAX_VERTICES, MAX_TRIANGLES), ids=ids)

    result = []
    clipped = []
    removed = len(keep) - int(keep.sum())
    start = 0
    for i, (p, offset) in enumerate(zip(pieces, offsets)):
        selected = keep[start:start+len(p.faces)]
        first = start
        start += len(p.faces)
        more = None
        if extra is not None:
            src, weights = extra
            use = (src >= first) & (src < start)
            if use.any():
                more = p.faces[src[use]-first], weights[use]
        if not selected.any() and more is None:
            if added and i >= len(pieces) - added:
                clipped.append(i - (len(pieces) - added))
            continue
        indices, indices_out = _compact(p.faces[selected], len(p.xyz))
        xyz = vertices[offset:offset+len(p.xyz)]
        points, uv = xyz[indices], p.uv[indices]
        if more is not None:
            source, coeff = more
            tail = len(points) + np.arange(len(source)*3).reshape(-1, 3)
            points = np.vstack((points, (coeff @ xyz[source]).reshape(-1, 3)))
            uv = np.vstack((uv, (coeff @ p.uv[source]).reshape(-1, 2)))
            indices_out = np.vstack((indices_out, tail))
        result.append(Piece(points, uv, indices_out, p.jpeg, level=p.level))
    if clipped:
        if skipped is None or len(clipped) == added:
            raise ClippedReplacement(clipped)
        skipped.extend(clipped)
    if not result:
        raise NoVisibleGeometry("No geometry after terrain and airport protection")
    return result, origin, residual, removed, raw


def _partition(rects, size, *, order="height"):
    """Pack crowded close-ups using aligned guillotine cuts.

    Only descriptors participate in the search. Each cut leaves at most two
    free rectangles. Unused space at the end extends its neighbouring chart
    so the lower mips never sample an unpainted patch. A transposed chart
    also transposes its UVs, including the half-texel sampling coordinates.
    """
    boxes = [((w+31) & ~15, (h+31) & ~15, i) for h, w, i in rects]
    if sum(a*b for a, b, _ in boxes) > size*size:
        return None
    root = []
    free = [(size, size, root)]
    # Most panels are tall, but a mixture of portrait, landscape and
    # square charts may fit more tightly if rotation does not affect
    # the order. All variants use the same padded cuts and UV transform.
    if order == "long":
        boxes.sort(key=lambda r: (max(r[:2]), min(r[:2])), reverse=True)
    elif order == "short":
        boxes.sort(key=lambda r: (min(r[:2]), max(r[:2])), reverse=True)
    else:
        boxes.sort(key=lambda r: (r[1], r[0]), reverse=True)
    for w, h, i in boxes:
        best = None
        for j, (width, height, _) in enumerate(free):
            for a, b in ((w, h), (h, w)):
                x, y = width-a, height-b
                if min(x, y) < 0:
                    continue
                if order == "long":
                    slack = min(x, y), max(x, y)
                elif order == "short":
                    slack = max(x, y), min(x, y)
                else:
                    slack = x+y
                rank = slack, x, j, a, b
                if best is None or rank < best:
                    best = rank
        if best is None:
            return None
        _, _, j, a, b = best
        width, height, node = free.pop(j)
        x, y = width-a, height-b
        full_right = x*b > a*y
        right, below = [], []
        node.extend((i, a, b, a != w, full_right, right, below))
        if x:
            free.append((x, height if full_right else b, right))
        if y:
            free.append((a if full_right else width, y, below))

    positions = [None]*len(rects)
    todo = [(root, 0, 0, size, size)]
    while todo:
        node, x, y, width, height = todo.pop()
        i, a, b, transposed, full_right, right, below = node
        if not right:
            a = width
        if not below:
            b = height
        h, w, _ = rects[i]
        positions[i] = [x, y, a, b, w, h, transposed]
        if right:
            todo.append((right, x+a, y, width-a, height if full_right else b))
        if below:
            todo.append((below, x, y+b, a if full_right else width, height-b))
    return positions


def _pack_charts(charts, size, target, *, added=0, child_side=0, deep=0, leaf_side=0,
                 fine=0, fine_side=0, transpose=False, partition=False):
    """Best-fit shelves, ordered by decreasing height. Keep BC1 blocks separate."""
    rects = []
    for i, (long_side, box) in enumerate(charts):
        side = (fine_side if i >= len(charts)-fine else
                leaf_side if i >= len(charts)-deep else
                child_side if i >= len(charts)-added else target)
        scale = min(1., side / long_side)
        w = math.ceil((box[2]-box[0]) * scale)
        h = math.ceil((box[3]-box[1]) * scale)
        rects.append((w, h, i) if transpose else (h, w, i))
    if partition:
        return _partition(rects, size)
    shelves = []
    positions = [None] * len(charts)
    bottom = 0
    for h, w, i in sorted(rects, reverse=True):
        # Two 8 px gutters. Align through mip 2 so adjacent colours never
        # share a BC1 block in the three most detailed levels.
        width, height = (w+31) & ~15, (h+31) & ~15
        shelf = max((s for s in shelves if s[0]+width <= size), default=None)
        if shelf is None:
            if bottom+height > size or width > size:
                return None
            shelf = [0, bottom, height, i]
            shelves.append(shelf)
            bottom += height
        positions[i] = [shelf[0], shelf[1], width, shelf[2], w, h]
        shelf[0] += width
        shelf[3] = i
    # Extend border colours into unused space. Black gaps darken coarse mips.
    for used, _, _, last in shelves:
        positions[last][2] += size-used
    for pos in positions:
        if pos[1] == shelves[-1][1]:
            pos[3] += size-bottom
    if transpose:
        # Change the shelf direction, never the orientation of a texture.
        return [[y, x, h, w, v, u] for x, y, w, h, u, v in positions]
    return positions


def _layout(charts, size, baseline):
    # The regular grid is always available. Bound both layout attempts
    # and extra JPEG work even for many tiny remnants of large images.
    high = min(3 * baseline, max(side for side, _ in charts))
    if high <= baseline:
        return None
    best = _pack_charts(charts, size, high)
    if best is not None:
        return best
    low = baseline
    for _ in range(6):
        if high-low <= 1:
            break
        target = (low+high)//2
        placed = _pack_charts(charts, size, target)
        if placed is None:
            high = target
        else:
            low, best = target, placed
    return best


def _deep_layout(charts, size, baseline, added, deep, fine=0):
    """Preserve L20 and base density, then spend spare texels on L19 first."""
    leaf = max(baseline, 512)

    fine_side, transpose, partition = leaf, False, False

    def place(base, child):
        return _pack_charts(charts, size, base, added=added, child_side=child,
                            deep=deep, leaf_side=leaf, fine=fine, fine_side=fine_side,
                            transpose=transpose, partition=partition)

    if fine:
        # Each descendant spans half a parent's ground width. Give L20
        # its native 512 px and L21+ at least 5/8 of that, so a 512 px
        # source can still gain at least 25% linear density. Try both
        # shelf directions before giving up. No new DDS or larger upload.
        for fine_side in (512, 448, 384, 352, 320):
            for transpose, partition in ((False, False), (True, False), (False, True)):
                if place(baseline, baseline) is not None:
                    break
            else:
                continue
            break
        else:
            return None

    # Same guaranteed fit as before. Test native resolution first as many
    # ground-only materials disappear at terrain clipping. Each trial touches
    # small rectangle descriptors, never the compressed or decoded images.
    best = place(baseline, baseline)
    if best is None and not fine:
        # A shelf can run out of rows even though the same L18/L19
        # charts and full-resolution L20 leaves fit in columns.
        for transpose, partition in ((True, False), (False, True)):
            best = place(baseline, baseline)
            if best is not None:
                break
    if best is None and not fine and baseline > 320:
        # An L19-only fit already allows a 5/8 width. Before dropping a
        # new L20 leaf, try two smaller L19 widths with a stricter floor
        # (7/8 of the original grid, never less than 320 px). Keep every
        # base chart and the full L20 resolution.
        for scale in (15/16, 7/8):
            best = place(baseline, max(320, math.ceil(baseline*scale)))
            if best is not None:
                return best
    if best is None:
        return None
    child = baseline
    for near, section in ((True, charts[len(charts)-added:len(charts)-deep]),
                          (False, charts[:len(charts)-added])):
        lo = baseline
        hi = min(3*baseline, max((side for side, _ in section), default=lo))
        for step in range(6):
            if hi <= lo:
                break
            # Aim at a full source, then narrow to a BC1-aligned shelf.
            goal = hi if step == 0 else (hi+lo+1)//2
            result = place(baseline, goal) if near else place(goal, child)
            if result is None:
                hi = goal-1
            else:
                lo, best = goal, result
        if near:
            child = lo
    return best


def _street_layout(charts, size, baseline, deep, fine, neighbours, *, promoted=0):
    """Fit optional street detail without trading away the main L20 layer.

    Keep the normal base floor and all primary L20 texels. Require at
    least 7/8 linear resolution on L21+ and 5/8 on the optional L20
    neighbours. Each neighbour spans half its parent's ground width.
    For a first L20 promotion, only reduce charts without raised
    geometry. Use the deep layout's L19 floor rounded to a BC1 shelf.
    """
    child = baseline
    if promoted:
        child = min(baseline, max(320, math.ceil(baseline*7/128)*16))
    for close in ((512, 480, 448) if fine else (512,)):
        for side in ((512, 448, 384) if promoted else (512, 448, 384, 320)):
            rects = []
            for i, (source, (x, y, right, bottom)) in enumerate(charts):
                target = (child if len(charts)-promoted <= i < len(charts)-deep else
                          baseline if i < len(charts)-deep else
                          close if i >= len(charts)-fine else
                          side if i in neighbours else 512)
                ratio = min(1., target/source)
                rects.append((math.ceil((bottom-y)*ratio), math.ceil((right-x)*ratio), i))
            for order in ("long", "short", "height"):
                slots = _partition(rects, size, order=order)
                if slots is not None:
                    return slots
    return None


def _chart(im, uv):
    # fit() has already removed unused vertices. Include all interior
    # samples of each triangle and retain a small source filter margin.
    left, top = np.floor(uv.min(axis=0) * im.size).astype(int)
    right, bottom = np.ceil(uv.max(axis=0) * im.size).astype(int)
    return max(im.size), (max(0, int(left)-2), max(0, int(top)-2),
                          min(im.width, int(right)+2), min(im.height, int(bottom)+2))


def _fill_chart(width, height, w, h, sx, sy, turned):
    """Spend spare shelf space without moving a neighbour or shrinking a gutter.

    Work in source orientation. Use one scale for both axes and round
    outwards, just like the packer. Preserve eight edge samples per side
    and never interpolate beyond the original JPEG dimensions.
    """
    if turned:
        width, height = height, width
    x, y = width-16, height-16
    if w >= sx or h >= sy or w >= x or h >= y:
        return w, h
    if x >= sx and y >= sy:
        return sx, sy
    if x*sy <= y*sx:
        return x, (x*sy+sx-1)//sx
    return (y*sx+sy-1)//sy, y


def _either_axis(boxes, size):
    placed = _partition(boxes, size)
    if placed is not None:
        return placed
    placed = _partition([(w, h, i) for h, w, i in boxes], size)
    if placed is not None:
        return [[x, y, a, b, h, w, not turn] for x, y, a, b, w, h, turn in placed]
    return None


def _denser_layout(charts, size, positions, *, added=0, deep=0, fine=0):
    """Try a tighter packing without reducing any already allocated chart.

    Work on descriptors only. Every attempt preserves the final source-
    oriented sizes including spare shelf space, and the same BC1 gutters.
    """
    if not positions or size < 1024 or len(charts) < 8:
        return positions
    dimensions = [(r-x, b-y) for _, (x, y, r, b) in charts]
    current = [_fill_chart(p[2], p[3], p[4], p[5], w, h, len(p) > 6 and p[6])
               for p, (w, h) in zip(positions, dimensions)]
    used = sum(w*h for w, h in current)
    if sum(w*h for w, h in dimensions) < used*1.02:
        return positions
    # A full source or two bounded increases. Try placing the tall or wide
    # materials first. A failed arrangement costs no JPEG or texture work.
    for growth in (None, 1.15, 1.03):
        boxes = []
        for i, ((w, h), (cw, ch)) in enumerate(zip(dimensions, current)):
            if growth is not None:
                ratio = min(1., growth*min(cw/w, ch/h))
                w, h = max(cw, math.ceil(w*ratio)), max(ch, math.ceil(h*ratio))
            boxes.append((h, w, i))
        if sum(w*h for h, w, _ in boxes) < used*1.02:
            continue
        placed = _either_axis(boxes, size)
        if placed is not None:
            positions = placed
            if growth is None:
                return positions
            current = [_fill_chart(*p[2:6], w, h, p[6]) for p, (w, h) in zip(positions, dimensions)]
            used = sum(w*h for w, h in current)
            break

    # Uniform growth can fail when the last few high-resolution materials
    # would still fit on their own. Preserve *all* gains from the first
    # pass, then try the finest remaining group at four source widths.
    if added and size == 2048:
        count = next((n for n in (fine, deep, added) if n and current[-n:] != dimensions[-n:]), 0)
        if not count:
            return positions
        for side in (512, 480, 448, 416):
            boxes = []
            for i, ((w, h), (cw, ch)) in enumerate(zip(dimensions, current)):
                if i >= len(charts)-count:
                    ratio = min(1., side/charts[i][0])
                    cw, ch = max(cw, math.ceil(w*ratio)), max(ch, math.ceil(h*ratio))
                boxes.append((ch, cw, i))
            if sum(w*h for h, w, _ in boxes) < used+size*size//200:
                break
            placed = _either_axis(boxes, size)
            if placed is not None:
                return placed
    return positions


def _paste_chart(atlas, image, x, y, width, height, dx, dy):
    """Replicate the chart edges without copying the whole chart through NumPy."""
    w, h = image.size
    right, bottom = width-w-dx, height-h-dy
    if min(dx, dy, right, bottom) < 0:
        raise ValueError("Chart exceeds atlas slot")
    if image.mode != "RGB":
        image = image.convert("RGB")
    atlas.paste(image, (x+dx, y+dy))
    nearest = Image.Resampling.NEAREST
    if dx:
        atlas.paste(image.resize((dx, h), nearest, box=(0, 0, 1, h)), (x, y+dy))
    if right:
        atlas.paste(image.resize((right, h), nearest, box=(w-1, 0, w, h)), (x+dx+w, y+dy))
    # Repeat the completed rows so the corners also contain the edge colour.
    if dy:
        box = (x, y+dy, x+width, y+dy+1)
        atlas.paste(atlas.resize((width, dy), nearest, box=box), (x, y))
    if bottom:
        box = (x, y+dy+h-1, x+width, y+dy+h)
        atlas.paste(atlas.resize((width, bottom), nearest, box=box), (x, y+dy+h))


def atlas(parts, limit, check=lambda: None, *, added=0, base_count=0, deep=0, neighbours=(), ground=()):
    """Use surviving UV rectangles to improve detail within the same DDS budget."""
    count = len(parts)
    if not 1 <= count <= MAX_PARTS or limit not in (512, 1024, 2048):
        raise ValueError("Atlas limits")
    cols = math.ceil(math.sqrt(count))
    size = min(limit, 1 << (cols * 528 - 1).bit_length())
    step = size // cols
    charts = []
    uvs = [np.clip(p.uv, 0, 1) for p in parts]
    # Read headers only. Keep just one decoded image alive at a time.
    for p, uv in zip(parts, uvs):
        with Image.open(io.BytesIO(p.jpeg), formats=["JPEG"]) as im:
            if im.width > 4096 or im.height > 4096 or im.width * im.height > 4_194_304:
                raise ValueError("Oversized JPEG")
            charts.append(_chart(im, uv))
    baseline = step - 16
    if added:
        # Reserve the base grid's sampling density for unaffected surfaces.
        # Each child spans half the ground width of a parent chart.
        original = min(base_count, count - added + 1)
        baseline = max(baseline, size // math.ceil(math.sqrt(original)) - 16)
    fine = 0
    if deep:
        # Reserve the last charts for the selected L20 surface. Never reduce
        # base sampling or enlarge the upload to fit a deeper branch.
        if not 0 < deep <= added or size != 2048:
            raise Unavailable("No deep texture budget")
        fine = sum(p.level > 20 for p in parts[-deep:])
        if neighbours:
            positions = _street_layout(charts, size, baseline, deep, fine, neighbours)
        elif fine:
            positions = _deep_layout(charts, size, baseline, added, deep, fine)
        else:
            positions = _deep_layout(charts, size, baseline, added, deep)
            if positions is None and 0 < len(ground) < deep:
                positions = _street_layout(charts, size, baseline, deep, 0, ground, promoted=added)
        if positions is None and fine:
            raise Unavailable("Insufficient atlas space for close-up")
        if positions is None:
            raise Unavailable("Insufficient atlas space for level 20")
    else:
        positions = _layout(charts, size, baseline) if count > 1 else None
    if positions is None and baseline > step - 16:
        for scale in (1., .75, .625):
            positions = _pack_charts(charts, size, baseline, added=added,
                                     child_side=math.ceil(baseline * scale))
            if positions is not None:
                break
        if positions is None:
            raise Unavailable("Refinement would reduce base texture detail")
    positions = _denser_layout(charts, size, positions, added=added, deep=deep, fine=fine)
    atlas = Image.new("RGB", (size, size))
    for i, p in enumerate(parts):
        if i and i % 8 == 0:
            check()
        with Image.open(io.BytesIO(p.jpeg), formats=["JPEG"]) as im:
            if positions is None:
                x, y = (i % cols) * step, (i // cols) * step
                # Replicate edge colours through partial rows, unused rows
                # and integer-division remainders without moving any UVs.
                width = size-x if (i+1) % cols == 0 or i+1 == count else step
                height = size-y if i // cols == (count-1) // cols else step
                im.draft("RGB", (step - 16, step - 16))
                im.thumbnail((step - 16, step - 16), Image.Resampling.LANCZOS)
                w, h = im.size
                chart = im
                coords = uvs[i] * [w, h]
            else:
                x, y, width, height, w, h, *oriented = positions[i]
                left, top, right, bottom = charts[i][1]
                w, h = _fill_chart(width, height, w, h, right-left, bottom-top, oriented and oriented[0])
                sx, sy = w/(right-left), h/(bottom-top)
                coords = (uvs[i] * im.size - [left, top]) * [sx, sy]
                # JPEG draft scales the whole source. Use its actual extent
                # for odd dimensions before sampling just the retained box.
                iw, ih = im.size
                draft = im.draft("RGB", (math.ceil(iw*sx), math.ceil(ih*sy)))
                dx, dy = (draft[1][2]/iw, draft[1][3]/ih) if draft else (1., 1.)
                box = (left*dx, top*dy, right*dx, bottom*dy)
                chart = im.resize((w, h), Image.Resampling.LANCZOS, box=box)
                if oriented and oriented[0]:
                    chart = chart.transpose(Image.Transpose.TRANSPOSE)
                    coords = coords[:, ::-1]
                    w, h = h, w
            dx, dy = ((width-w)//2, (height-h)//2) if positions else (8, 8)
            _paste_chart(atlas, chart, x, y, width, height, dx, dy)
            del chart
        coords = (coords + [x+dx, y+dy]) / size
        coords[:, 1] = 1 - coords[:, 1]
        uvs[i] = coords
    return atlas, np.concatenate(uvs)


# Complete square BC1 chains have unique lengths. Identify the actual
# resident side even on reuse without reopening the DDS on the control loop.
BC1_SIDES = {**DAY_SIDES, **{d+size: n for d, n in DAY_SIDES.items() for size in LIT_SIZES[d]}}


def _digits(values, places):
    """Each number with a blank before it, as characters. Zeros stand for nothing.

    The same text as " %.3f" gives, for all values at once. Python would hold
    up every other thread for as long as it writes them one after another.
    """
    values = np.asarray(values)
    rest = np.rint(np.abs(values)*10**places).astype(np.uint64)
    whole = len(str(int(rest.max(initial=0)) // 10**places))
    rest = rest.astype(np.uint32 if whole+places < 10 else np.uint64)
    end = 2+whole
    text = np.zeros((*values.shape, end+(places+1 if places else 0)), np.uint8)
    text[..., 0] = ord(" ")
    text[..., 1] = np.where(np.signbit(values), ord("-"), 0)
    for i in range(places):
        rest, digit = np.divmod(rest, 10)
        text[..., -1-i] = digit+ord("0")
    if places:
        text[..., end] = ord(".")
    for i in range(whole):
        left, digit = np.divmod(rest, 10)
        text[..., end-1-i] = np.where((rest > 0) | (i == 0), digit+ord("0"), 0)
        rest = left
    return text.reshape(len(values), -1)


def _lines(name, *columns):
    """Rows of numbers behind a word, one line each."""
    count = len(columns[0])
    text = np.concatenate((np.broadcast_to(np.frombuffer(name, np.uint8), (count, len(name))), *columns,
                           np.full((count, 1), ord("\n"), np.uint8)), axis=1).ravel()
    return text[text != 0].tobytes()


def _head(points, indices):
    return f"I\n800\nOBJ\n\nTEXTURE texture.dds\nPOINT_COUNTS {points} 0 0 {indices}\n".encode("ascii")


def _native_obj8(lib, parts, points, uv, faces, added, geometry):
    """What obj8() does, in one call that does not hold up the other threads."""
    points, uv = np.array(points, "f4", order="C"), np.ascontiguousarray(uv, "f8")
    starts = [sum(len(p.faces) for p in parts[:len(parts)-added+i]) for i in range(added+1)] if added else ()
    text, count, order = native.obj(lib, points, uv, np.ascontiguousarray(faces, "i4"), starts)
    if text == -1:
        raise NoVisibleGeometry("A replacement lost all faces during export")
    if text == -2:
        raise Unavailable("Degenerate geometry")
    if order is None:
        raise ValueError("Cannot export this model")
    if geometry is not None:
        geometry.extend((points, uv, order))
    return b"%b%bTRIS 0 %d\n" % (_head(len(points), order.size), text, order.size), count


def obj8(parts, uv, *, added=0, geometry=None):
    points = np.concatenate([p.xyz for p in parts])
    offsets = np.cumsum([0] + [len(p.xyz) for p in parts[:-1]])
    indices = np.concatenate([p.faces + offset for p, offset in zip(parts, offsets)])
    if (indices.min() < 0 or indices.max() >= len(points) or not np.isfinite(uv).all()
            or len(uv) != len(points)):
        raise ValueError("Invalid vertex attributes")
    lib = native.engine()
    if lib is not None and np.abs(points).max() < 1e5 and np.abs(uv).max() < 1e3:
        return _native_obj8(lib, parts, points, uv, indices, added, geometry)
    # Match the precision used for seams and the repair checks. Derive
    # shading normals from the actual exported coordinates. Reject strips
    # collapsed or flipped by rounding, including in replacement materials.
    a, b, c = points[indices].transpose(1, 0, 2)
    source = np.cross(b-a, c-a)
    points.round(3, out=points)
    a, b, c = points[indices].transpose(1, 0, 2)
    normals = np.cross(b-a, c-a)
    good = ((np.einsum("ij,ij->i", source, source) > 1.e-10)
            & (np.einsum("ij,ij->i", normals, normals) > 1.e-10)
            & (np.einsum("ij,ij->i", source, normals) > 0))
    del a, b, c, source
    if added:
        # A child can survive terrain clipping with only zero-area faces.
        # Reuse the exporter's final mask before accepting its replacement.
        end = len(good)
        for piece in reversed(parts[-added:]):
            start = end - len(piece.faces)
            if not good[start:end].any():
                raise NoVisibleGeometry("A replacement lost all faces during export")
            end = start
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
    out = io.BytesIO()
    out.write(_head(len(points), size))
    out.write(_lines(b"VT", _digits(points, 3), _digits(smooth, 4), _digits(uv, 6)))
    groups = size // 10 * 10
    if groups:
        out.write(_lines(b"IDX10", _digits(order[:groups].reshape(-1, 10), 0)))
    for i in order[groups:]:
        out.write(b"IDX %d\n" % i)
    out.write(b"TRIS 0 %d\n" % size)
    if geometry is not None:
        # Match the saved OBJ8 winding so the worker and offline previews
        # agree on the undersides of arches and the tops of walls.
        geometry.extend((points, uv, order.reshape(-1, 3)))
    return out.getvalue(), len(indices)


def _town_faces(cell, pieces, terrain, protected, kept, removed):
    """Input count where the coarse cut has left little of a built-up area."""
    count = kept+removed
    if (cell.level != 16 or protected is not None or kept >= 500 or removed <= 2*kept
            or count < 1000 or not all(p.level == 16 for p in pieces)
            or terrain.water.bit_count() > len(terrain.heights)//4):
        return 0
    # Sample by plan area. Counting vertical skirts would hide whole streets.
    area = []
    for p in pieces:
        a, b, c = p.xyz[p.faces].transpose(1, 0, 2)
        area.append(np.abs((b[:, 0]-a[:, 0])*(c[:, 2]-a[:, 2])-(c[:, 0]-a[:, 0])*(b[:, 2]-a[:, 2])))
    total = np.cumsum(np.concatenate(area), dtype=float)
    if total[-1] < math.prod(cell.size):  # Twice the area. Require half a cell.
        return 0
    chosen = np.searchsorted(total, (np.arange(128)+.5)*total[-1]/128)
    green, town = _green(pieces, chosen, town=True)
    return count if town.mean() >= .3 and green.mean() < .25 else 0


def convert(cell, pieces, terrain, texture_size, protected=None, synthetic=False, check=lambda: None,
            *, added=0, base_count=0, deep=0, samples=None, groups=(), camera=None, profile=None,
            neighbours=(), ground=(), lighting=False):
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
    if added and not (0 < added <= len(pieces) and 0 < base_count <= MAX_PARTS):
        raise ValueError("Invalid refinement count")
    if groups and len(groups) != added:
        raise ValueError("Invalid replacement group count")
    skipped = [] if groups else None
    parts, alt, error, removed, raw = fit(cell, pieces, terrain, protected, synthetic,
                                          added=added, skipped=skipped, profile=profile)
    lost = set(skipped) if skipped else None
    if lost:
        # One octant may contain several material meshes. A clipped ground
        # layer must not discard its surviving facade. Only a lost octant
        # needs a parent retry. Ignore empty L19 remnants under valid leaves.
        present = {g for i, g in enumerate(groups) if i not in lost}
        present.update(g[:i] for g in tuple(present) for i in range(2, len(g)))
        missing = [i for i in skipped if groups[i] not in present]
        if missing:
            raise ClippedReplacement(missing)
        deep -= sum(i >= added-deep for i in skipped)
        added -= len(skipped)
    base_starts = ()
    count = len(parts)-added
    if any(p.level == 17 for p in parts[:count]) or (
            any(p.level == 16 for p in parts[:count]) and (added or any(p.level == 18 for p in parts[:count]))):
        parts[:count] = sorted(parts[:count], key=lambda p: p.level)
        base_starts = tuple(sum(len(p.xyz) for p in parts[:count] if p.level < k) for k in (17, 18))
    check()
    # A clipped material may move every subsequent chart. Map surviving
    # tags to the fitted pieces before computing texture floors.
    def indices(selected):
        if not selected:
            return ()
        tags = (g for i, g in enumerate(groups) if not lost or i not in lost)
        return {i for i, tag in enumerate(tags, count) if tag in selected and parts[i].level == 20}
    texture, uv = atlas(parts, texture_size, check, added=added, base_count=base_count, deep=deep,
                        neighbours=indices(neighbours), ground=indices(ground))
    check()
    geometry = [] if lighting and not synthetic and night.available() else None
    obj, triangles = obj8(parts, uv, added=added, geometry=geometry)
    check()
    rgba = [] if geometry else None
    dds = dds_bc1(texture, rgba_out=rgba)
    lit = b""
    state = "no-helper" if lighting and not synthetic else "unlit"
    if geometry:
        failures = []
        lit = night.bake(cell, terrain, alt, *geometry, texture, check, rgba=rgba.pop() if rgba else None,
                         failures=failures)
        state = failures[0] if failures else ("lit" if lit else "unlit")
        geometry.clear()
        obj = night.illuminate(obj, lit)
    if samples is not None:
        check()
        samples.append(wall_samples(cell, parts, terrain, alt))
    starts = ()
    if added:
        # Replacements.assemble appends children and then grandchildren.
        # fit compacts vertices independently and rejects fully clipped children.
        # No triangle in obj8 can cross one of these two boundaries.
        starts = tuple(sum(len(p.xyz) for p in parts[:len(parts)-n]) for n in (added, deep))
        if deep and parts[-1].level > 20:
            # The descendant groups are in increasing level order. If a
            # parent was completely replaced, two boundaries may coincide.
            starts += tuple(sum(len(p.xyz) for p in parts if p.level < level)
                            for level in range(21, parts[-1].level+1))
    hint = None
    if camera is not None:
        from .visibility import sight
        check()
        sampling = (uv, texture.width) if added and parts[-1].level <= 20 else None
        hint = sight(camera, cell, parts, terrain, alt, sampling=sampling)
    occupied = _occupied(parts) if 16 <= cell.level < 20 else 15
    town = 0 if synthetic else _town_faces(cell, pieces, terrain, protected, triangles, removed)
    low = math.floor(10*min(p.xyz[:, 1].min() for p in parts))/10
    high = math.ceil(10*max(p.xyz[:, 1].max() for p in parts))/10
    return Asset(obj, dds, alt, triangles, error, removed, raw, starts, base_starts, hint, lit, state, occupied, town,
                 low, high)
