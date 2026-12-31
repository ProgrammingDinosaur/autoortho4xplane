"""Synthetic streets with known height, probes on roofs and decoy surfaces."""

from dataclasses import replace
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho.photogrammetry import elevation, scenery, store
from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.rocktree import Piece, Unavailable

CELL = Cell.at(19.43544, -99.08530)
TERRAIN = scenery.Terrain((2244.,)*225)


def street(depth, span=1., count=36, shift=(0., 0.), cell=CELL):
    ix, iz = np.meshgrid(np.linspace(-.495, .495, count), np.linspace(-.495, .495, count))
    x, z = np.stack([ix.ravel(), iz.ravel()])*np.asarray(cell.size)[:, None]*np.broadcast_to(span, (2,))[:, None]
    y = 2244. - (depth(x, z) if callable(depth) else depth)
    v = np.column_stack([x+shift[0], np.broadcast_to(y, x.shape), z+shift[1]])
    k = np.arange(count**2).reshape((count, count))[:-1, :-1].ravel()
    f = k[:, None]+np.array([0, count, 1, 1, count, count+1])
    return Piece(v, np.zeros((len(v), 2)), f.reshape(-1, 3).astype("i4"), b"")


def wall(bottom, height, x=-5., z=0.):
    v = np.array([(x, bottom, z), (x+10, bottom, z), (x+10, bottom+height, z), (x, bottom+height, z)])
    return Piece(v, np.zeros((4, 2)), np.array([[0, 1, 2], [0, 2, 3]]), b"")


def fitted(parts, terrain=TERRAIN, cell=CELL, profile=None):
    xyz = np.concatenate([p.xyz for p in parts])
    ground, wet = terrain.sample(xyz[:, (0, 2)], cell)
    return scenery._alignment(cell, parts, terrain, xyz, xyz[:, 1]-ground,
                              wet, profile or elevation.Profile())[0]


def houses(depth, share=.6, count=24, height=(3., 7.)):
    """Low blocks covering most of the area, with walls down to the street."""
    rng = np.random.default_rng(4)
    parts = []
    w, d = np.array(CELL.size)/count
    half = .5*np.sqrt(share)
    for i in range(count):
        for j in range(count):
            x, z = ((i+.5)*w-CELL.size[0]/2, (j+.5)*d-CELL.size[1]/2)
            low = 2244.-(depth(x, z) if callable(depth) else depth)
            top = low+rng.uniform(*height)
            a, b, c, e = x-half*w, x+half*w, z-half*d, z+half*d
            ring = np.array([(a, c), (b, c), (b, e), (a, e)])
            v = np.array([(x, low, z) for x, z in ring]+[(x, top, z) for x, z in ring])
            f = [(4, 7, 6), (4, 6, 5)]
            for k in range(4):
                m = (k+1) % 4
                f += [(k, k+4, m+4), (k, m+4, m)]
            parts.append(Piece(v, np.zeros((8, 2)), np.array(f, "i4"), b""))
    return parts


def tilt(parts):
    """Largest slope of the shift between knots, in percent."""
    field, *_ = elevation.Profile().fit(CELL, parts, np.concatenate([p.xyz for p in parts]),
                                        np.concatenate([p.xyz for p in parts])[:, 1]-2244.)
    dx, dz = np.array(CELL.size)/14
    return 100*max(np.abs(np.diff(field, axis=1)).max()/dx, np.abs(np.diff(field, axis=0)).max()/dz)


@pytest.mark.parametrize("depth", [5.5, 0., -3.])
def test_low_city_moves_as_one_piece(depth):
    # Roofs cover more ground than streets. The feet of the walls decide.
    parts = [*houses(depth), street(depth)]
    shifts = fitted(parts)
    assert np.abs(shifts-depth).max() < .35
    assert tilt(parts) < .5
    without_streets = fitted(houses(depth))
    assert np.abs(without_streets-depth).max() < .6


def test_a_slow_regional_offset_is_followed():
    def depth(x, z):
        return 4.+3.*x/CELL.size[0]
    parts = [*houses(depth), street(depth)]
    xyz = np.concatenate([p.xyz for p in parts])
    assert np.abs(fitted(parts)-depth(xyz[:, 0], xyz[:, 2])).max() < .6
    assert tilt(parts) < 1.


@pytest.mark.parametrize("depth", [8., 3., -4.])
def test_local_disagreement_never_bends_a_building(depth):
    # Half of the area sits on another level. No facade may follow that step.
    parts = [street(lambda x, z: np.where(np.abs(z) < 150., depth, 0.)), wall(2244.-depth, 31.)]
    assert tilt(parts) < 4.
    moved = np.unique(np.round(fitted(parts), 3))
    assert np.ptp(moved) < 9.
    xyz = np.concatenate([p.xyz for p in parts])
    assert np.ptp(fitted(parts)[-4:]) < .4   # 10 m of facade
    np.testing.assert_array_equal(np.concatenate([p.xyz for p in parts]), xyz)


@pytest.mark.parametrize("disturbance", ["isolated", "roof", "narrow"])
def test_road_competing_with_decoy_layers(disturbance):
    other = dict(isolated=street(9., .018, 30), roof=street(-25.),
                 narrow=street(7., (.018, 1.), 60))[disturbance]
    parts = [street(0.), other, wall(2244., 6.)]
    assert np.max(np.abs(fitted(parts))) < .3


def test_open_water_never_decides_the_ground():
    wet = scenery.Terrain(TERRAIN.heights, sum(1 << i for i in range(225) if i % 15 < 7))
    parts = [street(lambda x, z: np.where(x < -20., 5., 1.)), wall(2243., 9., x=100.)]
    shift = fitted(parts, wet)
    x = np.concatenate([p.xyz for p in parts])[:, 0]
    assert np.abs(shift[x > 0.]-1.).max() < .3
    assert np.abs(shift[x < -80.]-5.).max() < .3  # Its own surface comes level with the water.
    ship = [wall(2247., 9., x=-200.)]
    assert not fitted(ship, scenery.Terrain(TERRAIN.heights, (1 << 225)-1)).any()


# A coarse terrain that starts to climb long before the real hill does, as X-Plane's can beside the sea.
_EAST, _SOUTH = np.meshgrid(np.arange(15.), np.arange(15.))
RISING = np.round(np.maximum(0., (_EAST-4.)*(1.8+.32*np.minimum(_SOUTH, 6.)))+2.1*np.maximum(0., _SOUTH-7.)**2)


def on(ground, parts):
    """Models made for level ground of 2244 m, put on this one."""
    for p in parts:
        p.xyz[:, 1] += ground(p.xyz[:, 0], p.xyz[:, 2])-2244.
    return parts


def test_houses_rise_where_the_simulators_slope_covers_a_level_town():
    land = scenery.Terrain(tuple(RISING.ravel()), sum(1 << i for i, h in enumerate(RISING.ravel()) if h == 0))

    def ground(x, z):  # In truth level up to the foot of the hill.
        h, _ = land.sample(np.column_stack((x, z)), CELL)
        return np.where(h <= 25., np.minimum(h, 4.), np.where(h < 40., 4.+(h-25.)*2.4, h))
    town = on(ground, houses(0., height=(8., 9.)))
    parts = [*town, *on(ground, [street(0.)])]
    xyz = np.concatenate([p.xyz for p in parts])
    roofs = np.concatenate([[False]*4+[True]*4 for _ in town]+[[False]*(len(xyz)-8*len(town))])
    h, wet = land.sample(xyz[:, (0, 2)], CELL)
    block = roofs & (h > 8.) & (h < 25.)
    before = elevation.Profile().fit(CELL, parts, xyz, xyz[:, 1]-h, wet)[0]
    before = scenery._interpolate(before, *scenery._grid(xyz[:, (0, 2)], CELL.size, 15))
    after = fitted(parts, land)
    hidden = [np.mean((xyz[:, 1]+shift-h)[block] < 2.) for shift in (before, after)]
    assert hidden[0] > .8 and hidden[1] < .2  # The rim of the covered part stays.
    # Nothing floats either, and no roof leans by more than the ground itself does.
    feet = ~roofs & (h > 8.) & (h < 25.)
    assert np.quantile((xyz[:, 1]+after-h)[feet], .95) < 4.
    slopes = np.hypot(*np.gradient(RISING, CELL.size[1]/14, CELL.size[0]/14))
    lean = np.array([np.ptp(after[8*i:8*i+4])/14. for i in range(len(town)) if h[8*i:8*i+4].max() < 25.])
    assert np.quantile(lean, .9) < .16 and lean.max() < .1+.35*slopes.max()


def test_only_wide_ground_rises():
    def shift(depth):
        return np.abs(fitted([street(depth, count=80)])).max()
    # A sunken road of 25 m and a building pit of 50 m keep the area where it is.
    assert shift(lambda x, z: np.where(np.abs(x) < 12., 9., 0.)) < .3
    assert shift(lambda x, z: np.where((np.abs(x) < 25.) & (np.abs(z) < 25.), 15., 0.)) < .3
    assert shift(lambda x, z: np.where(np.hypot(x, z) < 170., 9., 0.)) > 6.


def test_missing_points_take_the_height_around_them():
    side = elevation.SIDE
    truth = np.add.outer(np.arange(side)*10., np.arange(side)*2.)
    flags = np.ones((side, side), int)
    flags[:, 9:] = 2
    h = truth.copy()
    for r, c in ((0, 0), (5, 5), (5, 6), (7, 12), (14, 14)):
        flags[r, c], h[r, c] = 0, 0.
    h[3, 3] = 5e4  # Not a height either.
    heights, water = elevation.patched(h.ravel(), flags.ravel())
    assert np.abs(np.reshape(heights, (side, side))-truth).max() <= 6
    kept = flags > 0
    kept[3, 3] = False
    assert (np.reshape(heights, (side, side))[kept] == truth[kept]).all()
    assert [bool(water >> i & 1) for i in range(side*side)] == [c >= 9 for r in range(side) for c in range(side)]
    flags[:3] = 0
    assert elevation.patched(h.ravel(), flags.ravel()) is None


def test_heights_above_the_old_limit_survive_storage():
    field = np.linspace(-6., 77., 225).reshape(15, 15)
    data = elevation.encode(field)
    assert np.abs(elevation.decode(data)-field).max() <= .5
    assert store._alignment(dict(epoch=1, ground_dm=data.hex()))["lift"] == data


def test_a_shore_does_not_lift_the_sea():
    """In Rio the bay stood 3 to 7 m above the water, with blue edges."""
    x = np.arange(15)
    land = scenery.Terrain(tuple(np.tile(np.where(x < 8, 0., 9.), 15)), sum(1 << i for i in range(225) if i % 15 < 8))
    shore = CELL.size[0]*(7.5/14-.5)

    def ground(px, pz):  # The source has the shore 6 m lower, and small waves.
        return np.where(px < shore, .8*np.sin(px/9.), 3.)
    ship, house = replace(wall(0., 12., x=-150.), level=18), wall(3., 12., x=150.)
    parts = [on(ground, [street(0.)])[0], ship, house]
    output, origin, *_ = scenery.fit(CELL, parts, land)
    left = np.concatenate([p.xyz for p in output])
    left[:, 1] += origin
    at_sea = left[left[:, 0] < shore-20.]
    assert len(at_sea) == 4 and at_sea[:, 1].min() == pytest.approx(0., abs=1.)
    on_land = left[left[:, 0] > 140.]
    assert on_land[:, 1].max() == pytest.approx(21., abs=1.)


# Probes on roofs


def relief(kind):
    y, x = np.mgrid[:15, :15].astype(float)
    return 2236.+dict(flat=0.*x, slope=2.*x+y, hill=60.*np.exp(-((x-7)**2+(y-7)**2)/12.),
                      summit=np.maximum(0., 40.-9.*np.hypot(x-7, y-7)), terrace=np.where(x > 9, 12., 0.),
                      bank=np.where(y > 11, 9., .4*x))[kind]


@pytest.mark.parametrize("kind", ["flat", "slope", "hill", "summit", "terrace", "bank"])
def test_natural_ground_stays_as_probed(kind):
    h = tuple(relief(kind).ravel().tolist())
    assert elevation.bare(h) == h


@pytest.mark.parametrize("kind", ["flat", "slope", "bank"])
def test_probed_roofs_become_ground(kind):
    ground = relief(kind)
    h = ground.copy()
    h[3, 4] += 12.
    h[8:10, 6:9] += 15.
    h[9, 9] += 11.   # A lower wing against the higher block
    h[0, 10] += 9.
    clean = np.reshape(elevation.bare(tuple(h.ravel().tolist())), (15, 15))
    assert np.abs(clean-ground).max() < 2.
    untouched = h == ground
    np.testing.assert_array_equal(clean[untouched], h[untouched])
    assert elevation.bare(tuple(clean.ravel().tolist())) == tuple(clean.ravel().tolist())


def test_roofed_probe_neither_lifts_nor_cuts_a_tower():
    h = np.full((15, 15), 2244.)
    h[6:9, 7:9] += 15.
    parts = [street(3.), wall(2241., 40.)]
    clean = scenery.Terrain(elevation.bare(tuple(h.ravel().tolist())))
    output, origin, *_ = scenery.fit(CELL, parts, clean)
    assert origin == 2244.
    tower = next(p for p in output if len(p.faces) == 2)
    assert tower.xyz[:, 1].min() == pytest.approx(0., abs=.2)
    assert np.ptp(tower.xyz[:, 1]) == pytest.approx(40.)


def test_wet_knots_are_not_roofs():
    h = np.full(225, 0.)
    h[112] = 12.
    assert elevation.bare(tuple(h), 1 << 112) == tuple(h)
    assert elevation.bare(tuple(h))[112] == 0.
    assert elevation.bare((1., 2., 3.)) == (1., 2., 3.)


@pytest.mark.parametrize(("dr", "dc"), [(1, 0), (-1, 0), (0, 1), (0, -1)])
def test_shared_line_survives_repeated_level_changes(dr, dc):
    history = elevation.History()
    job = NS(terrain=TERRAIN, epoch=22)
    other = Cell(CELL.row+dr, CELL.col+dc)
    edge = np.linspace(6., 9., 15)
    grid = np.zeros((15, 15))
    src = (0 if dr == 1 else -1, slice(None)) if dr else (slice(None), -1 if dc == 1 else 0)
    dst = (-1 if dr == 1 else 0, slice(None)) if dr else (slice(None), 0 if dc == 1 else -1)
    grid[src] = edge
    history.remember(job, CELL, 99, elevation.encode(grid))
    p = history.begin(job, other, 99)
    lifted = p.fit(other, (), np.empty((0, 3)), np.array([]))[0]
    np.testing.assert_array_equal(lifted[dst], elevation.decode(elevation.encode(grid))[src])
    # Without a street of its own the area continues that of its neighbour.
    assert np.max(np.abs(np.diff(lifted, axis=int(bool(dc))))) <= .6
    assert lifted.min() > 4.
    history.remember(job, other, 99, p.result)
    after = history.begin(job, other, 99)
    np.testing.assert_array_equal(after.fit(other, (), np.empty((0, 3)), np.array([]))[0], lifted)
    assert after.result == p.result
    assert not history.begin(job, other, 100).edges
    job.epoch += 1
    assert not history.begin(job, other, 99).prior
    job.epoch -= 1
    job.terrain = scenery.Terrain((2246.,)*225)
    assert not history.begin(job, other, 99).edges


def test_invalid_stored_profile_never_influences_heights():
    values = (b"\x20"*225).hex()
    for bad in ("", values[1:], "XY"*225, "ff"*225, " "*450, [0]*225):
        assert store._alignment(dict(epoch=1018, ground_dm=bad)) == {}
    assert store._alignment(dict(epoch=1018, ground_dm=values)) == dict(source_epoch=1018, lift=bytes.fromhex(values))


def test_full_depressed_street_establishes_a_datum():
    parts = [street(8.), wall(2236., 5.)]
    output, _, fitted_error, _, raw_error = scenery.fit(CELL, parts, TERRAIN)
    assert len(output) == 1
    assert output[0].xyz[:, 1].min() == pytest.approx(0., abs=.06)
    assert raw_error == pytest.approx(8., abs=.06)
    assert fitted_error == pytest.approx(0., abs=.06)
    # Deeper than any fit of a whole city, but wide ground rises by itself.
    output, *_ = scenery.fit(CELL, [street(18.), wall(2226., 35.)], TERRAIN)
    assert output[0].xyz[:, 1].min() == pytest.approx(0., abs=.6)


@pytest.mark.parametrize(("dr", "dc"), [(1, -1), (-1, -1), (1, 1), (-1, 1)])
def test_corner_loaded_before_either_common_edge(dr, dc):
    job = NS(terrain=TERRAIN, epoch=5)
    h = elevation.History()
    grid = np.zeros((15, 15))
    grid[0 if dr > 0 else -1, 0 if dc < 0 else -1] = 7.
    h.remember(job, CELL, 8, elevation.encode(grid))
    for i, j in ((dr, dc), (dr, 0), (0, dc)):
        cell = Cell(CELL.row+i, CELL.col+j)
        p = h.begin(job, cell, 8)
        measured = p.fit(cell, (), np.empty((0, 3)), np.array([]))[0]
        assert measured[0 if dr-2*i > 0 else -1, 0 if dc-2*j < 0 else -1] == 7.
        h.remember(job, cell, 8, p.result)
