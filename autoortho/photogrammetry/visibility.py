"""Estimate the visible part of a fitted mesh once, off the control loop."""
from dataclasses import dataclass, field
import math

import numpy as np

from .geo import NROWS, STEP, cell_width, distance, wrap
from .planner import CLOSE_PIXELS, REFINE_PIXELS, screen


def same_view(old, view):
    """Keep the target stable through centimetre motion and small head jitter."""
    return (old is not None and view is not None and old.epoch == view.epoch and old.width == view.width
            and old.height == view.height and abs(view.fov-old.fov) <= 2
            and abs(wrap(view.heading-old.heading)) <= 4 and abs(view.pitch-old.pitch) <= 4
            and abs(wrap(view.roll-old.roll)) <= 5 and abs(view.altitude-old.altitude) <= 5
            and distance(view.lat, view.lon, old.lat, old.lon) <= 8)


@dataclass(frozen=True, slots=True)
class Sight:
    view: object
    focus: tuple
    deep: tuple
    hits: int
    leaves: tuple = ()
    reach: int = 20
    detail: object = field(default=None, compare=False, repr=False)
    quadrants: tuple = ()
    neighbours: tuple = ()

    def tracked_level(self, view, cell):
        """Keep a visible close-up stable while cheaper wall-centre votes shift.

        These are sparse first-hit positions on the fitted L21/L22 surfaces,
        not tile centres. Discard them after a large move or view change.
        """
        old = self.view
        if (self.detail is None or old.epoch != view.epoch or not view.height or not view.width
                or view.agl < 0 or abs(wrap(view.heading-old.heading)) > 24
                or abs(view.pitch-old.pitch) > 20 or abs(view.altitude-old.altitude) > 40
                or distance(view.lat, view.lon, old.lat, old.lon) > 60):
            return 0
        east, altitude, south = self.detail
        depth, u, v, _, span = screen(view, cell, east, south, altitude-view.altitude)
        visible = (depth > 1) & (u*u+v*v < .92)
        if np.count_nonzero(visible & (span >= 1024)) < 4:
            return 0
        if np.count_nonzero(visible & (span >= CLOSE_PIXELS[22])) >= 4:
            return 22
        return 21


def _leaves(hit, size, close, digit, votes, primary):
    """Spend at most four L20 packets on parts of two adjacent L19 cells.

    Require strong evidence across an edge. Without it the complete main
    quadrant remains the safer choice for moving cameras and small samples.
    """
    if close.sum() < 16:
        return ()
    ranks = np.bincount(digit[close], votes[close], minlength=4)
    adjacent = max((primary ^ 1, primary ^ 2), key=lambda q: ranks[q])
    if ranks[adjacent] < .15*ranks[primary]:
        return ()
    x, z = np.clip(((hit[close][:, (0, 2)]/[size[0], -size[1]]+.5)*16).astype(int), 0, 15).T
    key = digit[close]*4 + (z % 2)*2 + x % 2
    score = np.bincount(key, votes[close], minlength=16)
    order = np.argsort(-score, kind="stable")
    # Nearest significant sample of the primary comes first. Grouped
    # transfers use the source masks to check each leaf before requesting.
    leaves = tuple(divmod(int(k), 4) for k in order
                   if k//4 in (primary, adjacent) and score[k] > 0)[:4]
    if len(leaves) < 3 or {q for q, _ in leaves} != {primary, adjacent}:
        return ()
    return tuple(sorted(leaves, key=lambda pair: pair[0] != primary))


def _front(screen, inv_depth, faces, width, height, *, indexed=False):
    """Frontmost triangle and perspective weights on a sparse grid.

    Screen coordinates are in samples, not full-resolution pixels. Drop
    near-plane straddlers from this hint. Real geometry is never clipped here.
    """
    ok = (inv_depth[faces] > 0).all(axis=1)
    faces = faces[ok]
    pos = screen[faces]
    lower = np.maximum(0, np.ceil(pos.min(axis=1)))
    upper = np.minimum([width-1, height-1], np.floor(pos.max(axis=1)))
    a, b, c = pos.transpose(1, 0, 2)
    ab, ac = b-a, c-a
    det = ab[:, 0]*ac[:, 1]-ab[:, 1]*ac[:, 0]
    keep = (det > 1.e-6) & (lower <= upper).all(axis=1)
    lo = lower[keep].astype(np.int32)
    span = upper[keep].astype(np.int32)-lo+1
    count = span[:, 0]*span[:, 1]
    if not len(count) or count.sum() > 131072:
        return None
    which = np.repeat(np.flatnonzero(keep), count)
    offset = np.arange(len(which))-np.repeat(np.cumsum(count)-count, count)
    dy, dx = np.divmod(offset, np.repeat(span[:, 0], count))
    x, y = np.repeat(lo, count, axis=0).T
    x, y = x+dx, y+dy
    u, v = x-a[which, 0], y-a[which, 1]
    s = (u*ac[which, 1]-v*ac[which, 0])/det[which]
    t = (v*ab[which, 0]-u*ab[which, 1])/det[which]
    inside = (s >= 0) & (t >= 0) & (s+t <= 1.)
    ids = (y*width+x)[inside]
    tri = faces[which[inside]]
    weights = np.column_stack((1-s-t, s, t))[inside]*inv_depth[tri]
    depth = weights.sum(axis=1)
    best = np.zeros(width*height)
    np.maximum.at(best, ids, depth)
    winners = np.flatnonzero(depth == best[ids])
    matched, first = np.unique(ids[winners], return_index=True)
    winner = winners[first]
    result = matched, tri[winner], weights[winner]/depth[winner, None]
    if indexed:
        return (*result, np.flatnonzero(ok)[which[inside][winner]])
    return result


def _texel_rate(screen_xy, uv, depth, weights):
    """Largest texture derivative in atlas texels per screen pixel.

    Derive d(uv/z) and d(1/z) over each projected face. Evaluate their
    quotient at the actual perspective-correct hit. A grazing wall with
    one minified axis should not steal detail from a front-facing facade.
    """
    p, q = (screen_xy[:, 1:]-screen_xy[:, :1]).transpose(1, 0, 2)
    det = p[:, 0]*q[:, 1]-p[:, 1]*q[:, 0]
    # _front discards backfaces, degenerates and near-plane straddlers.
    here = np.einsum("ij,ijk->ik", weights, uv)
    scale = np.einsum("ij,ij->i", weights, depth)/det
    delta = (uv-here[:, None])/depth[:, :, None]
    a, b = (delta[:, 1:]-delta[:, :1]).transpose(1, 0, 2)
    dx = a*q[:, 1:]-b*p[:, 1:]
    dy = b*p[:, :1]-a*q[:, :1]
    return np.sqrt(np.maximum(np.einsum("ij,ij->i", dx, dx),
                              np.einsum("ij,ij->i", dy, dy)))*np.abs(scale)


def project(view, cell, points, faces, origin, sampling=None):
    """Sparse perspective-correct hits, original face IDs, L18 pixel spans and screen radii."""
    nx, ny = 32, max(6, min(24, round(32*view.height/view.width)))
    w, h = cell.size
    x = points[:, 0]+wrap(cell.lon-view.lon)*w/cell_width(cell.row)
    y = (cell.lat-view.lat)*h/STEP-points[:, 2]
    z = points[:, 1]+(origin-view.altitude)
    yaw, pitch, roll = map(math.radians, (view.heading, view.pitch, view.roll))
    fwd, right = x*math.sin(yaw)+y*math.cos(yaw), x*math.cos(yaw)-y*math.sin(yaw)
    depth = fwd*math.cos(pitch)+z*math.sin(pitch)
    up = z*math.cos(pitch)-fwd*math.sin(pitch)
    half = math.tan(math.radians(view.fov/2))
    inverse = np.divide(1., depth, out=np.zeros_like(depth), where=depth > .25)
    u = (right*math.cos(roll)-up*math.sin(roll))*inverse/half
    v = (up*math.cos(roll)+right*math.sin(roll))*inverse/half*view.width/view.height
    screen = np.column_stack(((u+1)*nx/2-.5, (v+1)*ny/2-.5))
    result = _front(screen, inverse, faces, nx, ny, indexed=True)
    if result is None:
        return None
    ids, tri, weights, indices = result
    if len(ids) < 5:
        return None
    hit = np.einsum("ij,ijk->ik", weights, points[tri])
    squared = x*x+y*y+z*z
    slant = np.sqrt((squared[tri]*weights).sum(axis=1))
    span = min(w, h)*min(view.width, 16384)/(8*half*np.maximum(1., slant))
    row, col = np.divmod(ids, nx)
    radius = ((col+.5)*2/nx-1)**2 + ((row+.5)*2/ny-1)**2
    if sampling is not None:
        uv, side = sampling
        pixels = screen[tri]*[view.width/nx, view.height/ny]
        rate = _texel_rate(pixels, uv[tri]*side, depth[tri], weights)
        return hit, indices, span, radius, rate
    return hit, indices, span, radius


def sight(view, cell, parts, terrain, origin, *, sampling=None):
    """Rank actual visible building surfaces rather than occluded wall area.

    Sample at most 768 rays, with a hard work ceiling. Only a tiny vote
    summary escapes the conversion thread. Far or complex views retain the
    continuous wall-centre projection.
    """
    if (view is None or not view.width or not view.height or view.agl < 0
            or cell.row in (0, NROWS-1) or sum(len(p.faces) for p in parts) > 80000 or not parts):
        return None
    points = np.concatenate([p.xyz for p in parts])
    offsets = np.cumsum([0]+[len(p.xyz) for p in parts[:-1]])
    faces = np.concatenate([p.faces+off for p, off in zip(parts, offsets)])
    result = project(view, cell, points, faces, origin, sampling)
    if result is None:
        return None
    hit, indices, span, radius = result[:4]
    w, h = cell.size
    ground, _ = terrain.sample(hit[:, (0, 2)], cell)
    good = (hit[:, 1]+origin > ground+3.) & (span >= REFINE_PIXELS)
    if good.sum() < 5:
        return None
    col, row = np.clip(((hit[:, (0, 2)]/[w, -h]+.5)*8).astype(int), 0, 7).T
    code = (row//4*2+col//4)*4+(row//2%2)*2+col//2%2
    digit = (row % 2)*2 + col % 2
    votes = 1/(1+2*radius)**2
    totals = np.bincount(code[good], votes[good], minlength=16)
    ranks = tuple(int(i) for i in np.argsort(-totals, kind="stable") if totals[i])
    levels = None
    if sampling is not None or any(p.level >= 20 for p in parts):
        ends = np.cumsum([len(p.faces) for p in parts])
        levels = np.array([p.level for p in parts])[np.searchsorted(ends, indices, side="right")]
    close = good & (code == ranks[0]) & (span >= 1024) & (radius < .65)
    if sampling is not None and close.sum() < 5 and not np.any(levels >= 20):
        # A mixed atlas may have kept much less than 512 native texels
        # on the leading L19 surface. Require measured magnification on
        # several first hits, even inside the ordinary 512–1024 px gap.
        hot = good & (code == ranks[0]) & (span >= 512) & (radius < 1.)
        enlarged = hot & (levels == 19) & (result[4] < .95)
        if enlarged.sum() >= 5:
            close = enlarged
    deep = leaves = ()
    if close.sum() >= 5:
        deep = ranks[0], int(np.bincount(digit[close], votes[close], minlength=4).argmax())
        leaves = _leaves(hit, (w, h), close, digit, votes, deep[1])
    reach = 20
    detail = None
    if deep and levels is not None:
        hot = good & (levels >= 20) & (radius < .92)
        if (hot & (span >= CLOSE_PIXELS[21])).sum() >= 8:
            reach = 22 if (hot & (span >= CLOSE_PIXELS[22])).sum() >= 8 else 21
        fine = np.flatnonzero(hot & (levels >= 21))
        if len(fine) >= 4:
            # At most 768 bytes per model, no references to decoded meshes.
            if len(fine) > 64:
                fine = fine[np.arange(64)*len(fine)//64]
            detail = hit[fine].T.astype(np.float32)
            detail[1] += origin
            detail.flags.writeable = False
    # A 2 x 2 footprint can straddle a screen edge, an airport cut or
    # a tall foreground building. Keep a compact list of *visible* L19
    # quadrants. An isolated sample cannot justify another transfer.
    quadrant = 4*code[good]+digit[good]
    counts = np.bincount(quadrant, minlength=64)
    weight = np.bincount(quadrant, votes[good], minlength=64)
    quadrants = tuple(divmod(int(i), 4) for i in np.argsort(-weight, kind="stable")
                      if counts[i] >= 2)
    neighbours = ()
    if sampling is not None and np.any(levels >= 20):
        # At an oblique angle a single tower can dominate the centre
        # while an adjoining facade is still visibly magnified. Score
        # only L19 surfaces that actually won the depth test, including
        # near the top and sides. Two hits must agree on the L20 footprint.
        blurred = good & (levels == 19) & (span >= 512) & (result[4] < .95)
        if blurred.sum() >= 2:
            x, y = np.clip(((hit[blurred][:, (0, 2)]/[w, -h]+.5)*16).astype(int), 0, 15).T
            key = 16*code[blurred] + 4*digit[blurred] + 2*(y % 2) + x % 2
            score = (1.-result[4][blurred]*.5)/(1.+radius[blurred])
            ranks20 = np.bincount(key, score, minlength=256)
            seen = np.bincount(key, minlength=256)
            neighbours = tuple((int(i)//16, int(i)//4 % 4, int(i) % 4)
                               for i in np.argsort(-ranks20, kind="stable") if seen[i] >= 2)[:8]
    return Sight(view, ranks, deep, int(good.sum()), leaves, reach, detail, quadrants, neighbours)
