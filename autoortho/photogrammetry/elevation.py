"""Place source geometry on the loaded terrain without bending a building.

Two surfaces rarely agree: the terrain mesh can be metres off over a whole
city, and a probe also hits the hard roofs of the simulator's own buildings.
Remove the roofs from the probed grid, then move each area by one very smooth
field, estimated from its streets and the feet of its walls.
"""

from collections import OrderedDict
from dataclasses import dataclass
from functools import lru_cache
import threading

import numpy as np

from .geo import Cell, NROWS, cell_width
from .rocktree import Unavailable


# 15 knots per side coincide with the SDK probes. Two survey squares per
# interval prevent a tightly subdivided roof from dominating the estimate.
SIDE = 15
BINS = 2*SIDE-1
MAX_GAPS = 2*SIDE  # Points of a grid that X-Plane may leave out. Two rows of it.
MAX_LIFT = 13.
MAX_DROP = 6.
LEVELS = np.arange(-MAX_DROP, MAX_LIFT+.1, .5)
BIAS = 60      # stored as one byte per knot: decimetres above -6 m
STEPS = BIAS+round(10*MAX_LIFT)  # then metres, up to 77 m
MAX_CODE = STEPS+64
# A slope of the simulator can lie over a level part of the town. In Rio it hid
# whole blocks, and the forest on a hill. Such ground rises by itself, where at
# least so many metres of it are covered over some 100 m. A coarse surface never
# wanders that far. It rises slowly, or the buildings would lean: so many metres
# per metre, and a part of the simulator's own slope on top.
BURIED = 2.5, 4.5
RISE, WITH_SLOPE = .08, .3
DEEP = np.arange(-MAX_DROP, 78.1, .5)
# Water is level, and the two surfaces rarely differ by more than this there.
SEA, SEA_AREA = 6., 4000.
LEVEL = bytes([BIAS])*(SIDE*SIDE)


def encode(field):
    field = np.asarray(field)
    codes = np.where(field > MAX_LIFT, STEPS+np.rint(field-MAX_LIFT), np.rint(field*10.)+BIAS)
    return np.clip(codes, 0, MAX_CODE).astype(np.uint8).tobytes()


def decode(data):
    codes = np.frombuffer(data, np.uint8).reshape(SIDE, SIDE).astype(float)
    return np.where(codes > STEPS, MAX_LIFT+codes-STEPS, (codes-BIAS)/10.)


@lru_cache(maxsize=1)
def _pairs():
    i = np.arange(SIDE*SIDE).reshape(SIDE, SIDE)
    return (np.concatenate((i[:, :-1].ravel(), i[:-1].ravel())),
            np.concatenate((i[:, 1:].ravel(), i[1:].ravel())))


@lru_cache(maxsize=1)
def _rows():
    """Three knots in a line, both ways along rows and columns."""
    i = np.arange(SIDE*SIDE).reshape(SIDE, SIDE)
    lines = [np.stack([g[:, :-2].ravel(), g[:, 1:-1].ravel(), g[:, 2:].ravel()]) for g in (i, i.T)]
    line = np.concatenate(lines, axis=1)
    return np.concatenate((line, line[::-1]), axis=1)


def patched(heights, flags):
    """The grid and its water, with the few points filled in that X-Plane did not answer. None if too many.

    Off the coast of Rio some areas failed for minutes. One point in 225 was
    enough to leave out all the buildings of an area.
    """
    h = np.asarray(heights, float).reshape(SIDE, SIDE)
    flags = np.asarray(tuple(flags)).reshape(SIDE, SIDE)
    seen = np.isin(flags, (1, 2)) & (h > -1000) & (h < 10000)
    wet = np.where(seen, flags == 2, 0.)
    if seen.sum() < SIDE*SIDE-MAX_GAPS:
        return None
    h = np.where(seen, h, 0.)
    while not seen.all():
        around = np.pad(seen, 1).astype(float)
        count = around[:-2, 1:-1]+around[2:, 1:-1]+around[1:-1, :-2]+around[1:-1, 2:]
        new = ~seen & (count > 0)
        for field in h, wet:
            f = np.pad(field*seen, 1)
            field[new] = (f[:-2, 1:-1]+f[2:, 1:-1]+f[1:-1, :-2]+f[1:-1, 2:])[new]/count[new]
        seen |= new
    return tuple(h.ravel().tolist()), sum(1 << i for i, w in enumerate(wet.ravel()) if w >= .5)


def bare(heights, water=0):
    """Replace probes that hit a roof with the ground around them.

    X-Plane reports the top of any hard object. Such a roof is a small group
    of knots with an abrupt drop on every side to ground that is level by
    comparison. A summit keeps falling away and a terrace has higher ground
    behind it. Both stay as they are.
    """
    if len(heights) != SIDE*SIDE:
        return tuple(heights)
    h = np.asarray(heights, float)
    a, b = _pairs()
    rise = np.abs(h[a]-h[b])
    step = max(3., 3.*float(np.median(rise)))
    if rise.max() < step:
        return tuple(heights)
    wet = np.array([water >> i & 1 for i in range(SIDE*SIDE)], bool)
    linked = (rise < step) & ~wet[a] & ~wet[b]
    label = np.arange(SIDE*SIDE)
    while True:
        old = label.copy()
        low = np.minimum(label[a[linked]], label[b[linked]])
        np.minimum.at(label, a[linked], low)
        np.minimum.at(label, b[linked], low)
        label = label[label]
        if np.array_equal(old, label):
            break
    size = np.bincount(label, minlength=len(h))
    small = (size > 0) & (size <= 24)
    top, bottom = np.where(h[a] > h[b], a, b), np.where(h[a] > h[b], b, a)
    roof = np.zeros(len(h), bool)
    peak, rim, beyond = _rows()
    abrupt = h[peak]-h[rim] > 3.*np.abs(h[rim]-h[beyond])
    # A lower roof can lean on a higher one. Take the highest away first.
    for _ in range(8):
        cross = (rise >= step) & ~roof[a] & ~roof[b] & (label[a] != label[b])
        above = np.bincount(label[bottom[cross]], minlength=len(h))
        below = np.bincount(label[top[cross]], minlength=len(h))
        edge = ((label[peak] != label[rim]) & (label[peak] != label[beyond])
                & ~(roof[peak] | roof[rim] | roof[beyond]))
        lines = np.bincount(label[peak[edge]], minlength=len(h))
        sharp = np.bincount(label[peak[edge & abrupt]], minlength=len(h))
        alone = (small & (above == 0) & (below >= np.maximum(2., 1.2*np.sqrt(size)))
                 & (lines >= 1) & (sharp >= .6*lines))
        found = alone[label] & ~roof & ~wet
        if not found.any():
            break
        roof |= found
    if not roof.any() or roof.sum() > len(h)//2:
        return tuple(heights)
    ground = h.reshape(SIDE, SIDE)
    hole = roof.reshape(SIDE, SIDE)
    # A smooth patch from the rim, exact where the probe was on the ground.
    fill = np.where(hole, np.median(ground[~hole]), ground)
    for _ in range(300):
        p = np.pad(fill, 1, mode="edge")
        new = np.where(hole, .25*(p[:-2, 1:-1]+p[2:, 1:-1]+p[1:-1, :-2]+p[1:-1, 2:]), ground)
        done = np.abs(new-fill).max() < .01
        fill = new
        if done:
            break
    return tuple(round(float(z), 2) if r else z for z, r in zip(fill.ravel(), roof))


def _observations(cell, xyz, faces, delta, wet, *, sloping=False):
    """Weight and clearance of level surfaces and of the lowest wall corners.

    sloping also takes hillsides, for areas that have hardly anything else.
    """
    faces = faces[~wet[faces].any(axis=1)]
    a, b, c = xyz[faces].transpose(1, 0, 2)
    normal = np.cross(b-a, c-a)
    length = np.linalg.norm(normal, axis=1)
    flat = (normal[:, 1] > (.4 if sloping else .9)*length) & (normal[:, 1] > .1)
    p = xyz[faces[flat]][:, :, (0, 2)]
    bias = -delta[faces[flat]]
    area = .5*normal[flat, 1]
    xy, depth = p.mean(axis=1), bias.mean(axis=1)
    # Sample large street faces at three additional interior positions.
    # Preserve their total weight. Do not treat shared vertices as votes.
    wide = area > 180.
    if wide.any():
        area[wide] *= .25
        samples = .25*xy[wide, None] + .75*p[wide]
        d = .25*depth[wide, None] + .75*bias[wide]
        xy = np.concatenate((xy, samples.reshape(-1, 2)))
        depth = np.concatenate((depth, d.ravel()))
        area = np.concatenate((area, np.repeat(area[wide], 3)))
    steep = (np.abs(normal[:, 1]) < .5*length) & (length > 1.)
    if steep.any():
        side = faces[steep]
        foot = side[np.arange(len(side)), np.argmin(xyz[side][:, :, 1], axis=1)]
        xy = np.concatenate((xy, xyz[foot][:, (0, 2)]))
        depth = np.concatenate((depth, -delta[foot]))
        area = np.concatenate((area, np.minimum(.15*length[steep], 40.)))
    u, v = np.rint((xy/cell.size+.5)*(BINS-1)).astype(np.int32).T
    ok = ((depth >= DEEP[0]) & (depth <= DEEP[-1]) &
          (u >= 0) & (u < BINS) & (v >= 0) & (v < BINS))
    return (v*BINS+u)[ok], depth[ok], area[ok]


def _lowest(indices, depth, weights, levels, share):
    """Survey squares, the level of the lowest surface with that share of them, and their weight."""
    ok = depth <= levels[-1]
    n = len(levels)
    bins = indices[ok]*n + np.rint(2*(depth[ok]-levels[0])).astype(np.int32)
    hist = np.bincount(bins, weights=weights[ok], minlength=BINS*BINS*n).reshape(BINS*BINS, n)
    total = hist.sum(axis=1)
    used = np.flatnonzero(total >= 20.)
    deep = hist[used, ::-1].cumsum(axis=1)
    return used, n-1-np.argmax(deep >= share*total[used, None], axis=1), total[used]


def _street(indices, depth, weights):
    """The lowest substantial surface of every survey square, one vote each.

    A square of 20 m almost always contains some street, yard or wall foot.
    Roofs cannot outvote them, whatever area they cover, and a triangle
    below the ground is too small to matter.
    """
    used, k, total = _lowest(indices, depth, weights, LEVELS, .1)
    votes = np.zeros((BINS*BINS, len(LEVELS)))
    votes[used, k] = np.minimum(1., total/100.)
    return votes.reshape(BINS, BINS, len(LEVELS))


def _cover(indices, depth, weights):
    """How deep the ground of every survey square lies below the terrain. A pit in it does not count."""
    result = np.full(BINS*BINS, np.nan)
    used, k, _ = _lowest(indices, depth, weights, DEEP, .25)
    result[used] = DEEP[k]
    return result.reshape(BINS, BINS)


def _around(grid, choose, outside):
    """The least, largest or mean value of each square and its eight neighbours."""
    p = np.pad(grid, 1, **({"mode": "edge"} if outside is None else {"constant_values": outside}))
    n, m = grid.shape
    return choose(np.stack([p[1+i:1+i+n, 1+j:1+j+m] for i in (-1, 0, 1) for j in (-1, 0, 1)]), axis=0)


def _rise(deep, field, fixed, cell, heights):
    """What the field lacks where the simulator's terrain still covers wide parts of the ground."""
    fine = np.empty((BINS, BINS))
    fine[::2, ::2] = field
    fine[1::2, ::2] = (field[1:]+field[:-1])/2
    fine[:, 1::2] = (fine[:, 2::2]+fine[:, :-1:2])/2
    gap = deep-fine
    # Nothing narrower than five squares: a sunken road or a pit stays below.
    wide = np.where(np.isfinite(gap), gap, np.inf)
    for _ in range(2):
        wide = _around(wide, np.min, np.inf)
    wide = np.where(np.isfinite(wide), wide, 0.)
    for _ in range(2):
        wide = _around(wide, np.max, -np.inf)
    if wide.max() <= BURIED[0]:
        return 0.
    wide *= np.clip((wide-BURIED[0])/(BURIED[1]-BURIED[0]), 0., 1.)
    rise = np.where(fixed, 0., _around(wide, np.mean, None)[::2, ::2])
    dx, dz = np.asarray(cell.size)/(SIDE-1)
    slope = np.hypot(*np.gradient(heights, dz, dx))
    step = (RISE+WITH_SLOPE*slope)*min(dx, dz)
    for _ in range(2*SIDE):
        p = np.pad(rise, 1, constant_values=np.inf)
        new = np.minimum(rise, np.minimum(np.minimum(p[:-2, 1:-1], p[2:, 1:-1]),
                                          np.minimum(p[1:-1, :-2], p[1:-1, 2:]))+step)
        if np.array_equal(new, rise):
            break
        rise = new
    return rise


def _sea(xyz, faces, delta, wet):
    """Area and lift of each level face on open water."""
    faces = faces[wet[faces].all(axis=1)]
    a, b, c = xyz[faces].transpose(1, 0, 2)
    normal = np.cross(b-a, c-a)
    lift = -delta[faces].mean(axis=1)
    use = (np.abs(normal[:, 1]) > .9*np.linalg.norm(normal, axis=1)) & (np.abs(lift) <= SEA)
    return .5*np.abs(normal[use, 1]), lift[use]


@lru_cache(maxsize=1)
def _stiffness():
    a, b = _pairs()
    g = np.zeros((len(a), SIDE*SIDE))
    k = np.arange(len(a))
    g[k, a], g[k, b] = -1., 1.
    first = g.T @ g
    return 2.*first + 8.*first @ first


def _boxes(votes):
    """Five by five survey squares at each terrain knot, clipped at the edge."""
    i = np.pad(votes, ((3, 2), (3, 2), (0, 0))).cumsum(0).cumsum(1)
    return i[5::2, 5::2]-i[:-5:2, 5::2]-i[5::2, :-5:2]+i[:-5:2, :-5:2]


def _solve(votes, edges=()):
    """One stiff sheet through the consistent votes and the committed edges."""
    known = np.full((SIDE, SIDE), np.nan)
    for target, values in edges:
        known[target] = values
    fixed = np.isfinite(known).ravel()
    near = float(np.median(known.ravel()[fixed])) if fixed.any() else None
    count = np.convolve(votes.sum(axis=(0, 1)), np.ones(5), "same")
    if count.max(initial=0.) < 1.5:
        if near is None:
            return None
        votes = np.zeros_like(votes)
        start = near
    else:
        trust = 1. if near is None else np.maximum(.1, 1.-np.abs(LEVELS-near)/6.)
        start = float(LEVELS[np.argmax(count*trust)])
    local = _boxes(votes)
    stiff = _stiffness()
    field = np.full((SIDE, SIDE), start)
    free = ~fixed
    if not free.any():
        return known
    pull = stiff[np.ix_(free, fixed)] @ known.ravel()[fixed] if fixed.any() else 0.
    core = stiff[np.ix_(free, free)]
    for i in range(12):
        # Begin with a wide gate, then ignore roofs and trenches.
        reach = max(2.5, 4.-.2*i)
        t = (LEVELS-field[..., None])/reach
        w = local*np.maximum(0., 1.-t*t)**2
        mass = w.sum(axis=2)
        mean = (w*LEVELS).sum(axis=2)/np.maximum(mass, 1e-9)
        k = np.minimum(1., mass/6.).ravel()[free]
        a = core.copy()
        a[np.diag_indices_from(a)] += k+1e-6
        result = known.ravel().copy()
        result[free] = np.linalg.solve(a, k*mean.ravel()[free]+1e-6*start-pull)
        field = result.reshape(SIDE, SIDE)
    return field


def survey(cell, pieces, vertices, delta, wet, sloping=False):
    """Votes for the lift of each square, the depth of its ground, and the lift of open water or None."""
    offset = 0
    samples, water = [], []
    for p in pieces:
        stop = offset+len(p.xyz)
        part = vertices[offset:stop], p.faces, delta[offset:stop], wet[offset:stop]
        samples.append(_observations(cell, *part, sloping=sloping))
        if part[-1].any():
            water.append(_sea(*part))
        offset = stop
    if not samples:
        return np.zeros((BINS, BINS, len(LEVELS))), np.full((BINS, BINS), np.nan), None
    samples = [np.concatenate(v) for v in zip(*samples)]
    level = None
    if water:
        area, lift = (np.concatenate(v) for v in zip(*water))
        if area.sum() >= SEA_AREA:
            order = np.argsort(lift)
            level = float(lift[order][np.searchsorted(area[order].cumsum(), area.sum()/2)])
    return _street(*samples), _cover(*samples), level


def _misfit(votes, field):
    """95th percentile of the street error after and before the shift."""
    local = _boxes(votes)
    d = LEVELS-field[..., None]
    w = np.where(np.abs(d) <= 3., local, 0.)
    mass = w.sum(axis=2)
    ok = mass >= 1.
    if not ok.any():
        return 0., 0.
    left = (w*d).sum(axis=2)[ok]/mass[ok]
    return tuple(float(np.quantile(np.abs(e), .95)) for e in (left, left+field[ok]))


@dataclass
class Profile:
    """One conversion's immutable neighbouring constraints and pending result."""

    prior: bytes = b""
    edges: tuple = ()
    result: bytes = b""

    def fit(self, cell, pieces, vertices, delta, wet=None, terrain=None):
        """Upward shift at each terrain knot, or Unavailable. Also its errors.

        terrain has the probed heights. Without it, no part of the area rises
        by itself and water moves with the land.
        """
        if self.prior:
            # Never move a displayed area on a change of detail.
            self.result = self.prior
            return decode(self.prior), 0., 0.
        if wet is None:
            wet = np.zeros(len(vertices), bool)
        votes, deep, sea = survey(cell, pieces, vertices, delta, wet)
        field = _solve(votes, self.edges)
        if field is None:
            # A steep mountain, or one that the terrain has far too high. The two
            # surfaces need not meet everywhere there. Any fit beats a hole.
            votes, deep, _ = survey(cell, pieces, vertices, delta, wet, sloping=True)
            field = _solve(votes, self.edges)
            if field is None and np.isfinite(deep).any():
                field = np.full((SIDE, SIDE), np.clip(np.nanmedian(deep), -MAX_DROP, MAX_LIFT))
        if field is None:
            if wet.any() and np.any(delta[wet] > 3.):
                field = np.zeros((SIDE, SIDE))   # a ship or a pier over open water
            else:
                raise Unavailable("No ground observations near active terrain")
        if terrain is not None and len(terrain.heights) == SIDE*SIDE:
            fixed = np.zeros((SIDE, SIDE), bool)
            for target, _ in self.edges:
                fixed[target] = True
            field = field+_rise(deep, field, fixed, cell, np.reshape(terrain.heights, (SIDE, SIDE)))
            if sea is not None:
                # A fit for the shore lifted a bay in Rio by up to 8 m, with its ships.
                open_water = terrain.wet_grid.reshape(SIDE, SIDE)
                share = np.clip(2.*_around(open_water.astype(float), np.mean, None)-1., 0., 1.)
                share[(open_water == 0) | fixed] = 0.
                field = field+share*(sea-field)
        self.result = encode(field)
        field = decode(self.result)
        return field, *_misfit(votes, field)


MOST_FITS = 4096  # Areas. All of those on display and some more.


class History:
    """Keep shared heights stable during refinement. Never store a mesh here."""

    def __init__(self):
        self.entries = OrderedDict()
        self.fits = OrderedDict()
        self.latest = OrderedDict()  # Of any model, for an area without a close one.
        self.lock = threading.RLock()

    def settle(self, job, cell, field):
        """The heights of a close model, for the quarters that will replace it."""
        with self.lock:
            key = job.epoch, cell
            self.fits[key] = job.terrain.heights, field
            self.fits.move_to_end(key)
            while len(self.fits) > MOST_FITS:
                self.fits.popitem(last=False)

    def quarter(self, job, cell):
        with self.lock:
            key = job.epoch, cell.parent(16)
            heights, field = self.fits.get(key) or self.latest.get(key, (None, b""))
        return Profile(prior=field) if field and heights == job.terrain.heights else None

    def remember(self, job, cell, epoch, profile):
        if cell.level != 16 or len(profile) != SIDE*SIDE or len(job.terrain.heights) != SIDE*SIDE:
            return
        with self.lock:
            key = (job.epoch, epoch, cell)
            self.entries[key] = job.terrain, profile
            self.entries.move_to_end(key)
            while len(self.entries) > MOST_FITS:
                self.entries.popitem(last=False)
            self.latest[job.epoch, cell] = job.terrain.heights, profile
            self.latest.move_to_end((job.epoch, cell))
            while len(self.latest) > MOST_FITS:
                self.latest.popitem(last=False)

    def adopt(self, job, cell, epoch, field, compatible, *, adjacent=None):
        """Recheck edges and register a restored result atomically with fresh fits."""
        with self.lock:
            # A new probe can differ even while the same area is on screen.
            active = self.entries.get((job.epoch, epoch, cell))
            if active and active[1] != field:
                return False
            profile = (self.quarter(job, cell) if cell.level > 16 else
                       self.begin(job, cell, epoch, adjacent=adjacent))
            if not compatible(profile, field):
                return False
            self.remember(job, cell, epoch, field)
            if job.whole and job.level == 18 and cell.level == 16:
                self.settle(job, cell, field)
            return True

    def begin(self, job, cell, epoch, *, adjacent=None):
        if cell.level != 16 or len(job.terrain.heights) != SIDE*SIDE:
            return Profile()
        edges = []
        width = cell_width(cell.row)
        with self.lock:
            old, field = self.entries.get((job.epoch, epoch, cell), (None, b""))
            if old == job.terrain:
                return Profile(prior=field)
            heights = np.asarray(job.terrain.heights).reshape(SIDE, SIDE)
            # A diagonally loaded neighbour can establish a corner before
            # either side arrives. Let both sides inherit that value.
            for dr, dc in ((1, 1), (1, -1), (-1, 1), (-1, -1),
                           (1, 0), (-1, 0), (0, -1), (0, 1)):
                row = cell.row+dr
                if not 0 <= row < NROWS or cell_width(row) != width:
                    continue
                other = Cell(row, (cell.col+dc) % round(360/width))
                record = self.entries.get((job.epoch, epoch, other))
                if not record and not adjacent:
                    continue
                r = (0, -1) if dr > 0 else (-1, 0)
                c = (0, -1) if dc < 0 else (-1, 0)
                dest = (r[0] if dr else slice(None), c[0] if dc else slice(None))
                src = (r[1] if dr else slice(None), c[1] if dc else slice(None))
                if adjacent:
                    record = adjacent(other, record, dest, src)
                    if not record:
                        continue
                terrain, data = record
                previous = np.asarray(terrain.heights).reshape(SIDE, SIDE)[src]
                # The shift does not depend on single knots. Two areas can
                # fill the same roof differently and still share their edge.
                if np.median(np.abs(previous-heights[dest])) <= .5:
                    edges.append((dest, decode(data)[src]))
        return Profile(edges=tuple(edges))
