"""Check the final fitted geometry, including intentional non-repairs."""
import io

import numpy as np
import pytest
import shapely
from PIL import Image

from autoortho.photogrammetry import scenery
from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.elevation import LEVEL
from autoortho.photogrammetry.surfaces import FLOOR, GROUND, RAISE, STAND, clip_walls, hillside, low_sheets, positions, repair
from tools.photogrammetry.simulator.quality import profile

CELL = Cell.at(19.43544, -99.08530)
LAND = scenery.Terrain((15.,)*225)


def wall(xs=(-110., -5., 10.), z=0., low=0., high=12.):
    xyz = np.array([(x, y, z) for x in xs for y in (low, high)], float)
    uv = (xyz[:, :2]+110.)/200.
    faces = np.array([[0, 2, 1], [1, 2, 3], [2, 4, 3], [3, 4, 5]], np.int32)
    return scenery.Piece(xyz, uv, faces, b"")


@pytest.mark.parametrize("flip", [False, True])
@pytest.mark.parametrize("angle", [0., .001, .6, -.65])
def test_wall_cut_retains_original_uv_and_winding(flip, angle):
    p = wall()
    p.xyz[:, 2] += angle*p.xyz[:, 0]
    if flip:
        p.faces = p.faces[:, ::-1]
    original = p.xyz.copy()
    mask = shapely.box(0, -40, 40, 40)
    (new,), *_ = scenery.fit(CELL, [p], LAND, mask, synthetic=True)
    assert len(new.faces) == 5
    assert -.011 < new.xyz[:, 0].max()*np.hypot(1., angle) < -.009
    a, b, c = new.xyz[new.faces].transpose(1, 0, 2)
    assert ((np.cross(b-a, c-a)[:, 2] < 0) == flip).all()
    np.testing.assert_allclose(new.uv, (new.xyz[:, :2]+110.)/200.)
    np.testing.assert_allclose(new.xyz[:, 2], angle*new.xyz[:, 0], atol=1.e-10)
    footprint = shapely.convex_hull(shapely.multipoints(new.xyz[new.faces][..., (0, 2)].round(3)))
    assert shapely.disjoint(mask, footprint).all()
    np.testing.assert_array_equal(p.xyz, original)


def test_recovery_refuses_crossings_capacity_and_shoreline():
    p = wall()
    cut = np.array([False, False, True, True])
    mask = shapely.box(0, -5, 40, 5)
    for budget in ((6, 20), (100, 5)):
        assert clip_walls(p.xyz, p.faces, p.xyz[:, 1], ~cut, cut, mask, budget) is None
    # A second, thin strip crosses the outside segment. Do not trust the
    # signs of vertices or the first binary search.
    double = shapely.union(mask, shapely.box(-4, -2, -3, 2))
    (fragment,), *_ = scenery.fit(CELL, [p], LAND, double, synthetic=True)
    for face in fragment.xyz[fragment.faces][..., (0, 2)]:
        assert shapely.disjoint(double, shapely.convex_hull(shapely.multipoints(face)))
    (wet,), *_ = scenery.fit(CELL, [p], scenery.Terrain(LAND.heights, 1), mask, synthetic=True)
    assert len(wet.faces) == 2 and wet.xyz[:, 0].max() == -5.


def test_one_water_probe_does_not_leave_a_dry_wall_hanging():
    land = scenery.Terrain(LAND.heights, 1 << 112)
    house = wall((-200., -160., -120.), low=1.4)
    pier = wall((-12., 0., 12.), low=1.4)
    house.level = pier.level = 18
    dry, wet = scenery.fit(CELL, [house, pier], land, synthetic=True)[0]
    np.testing.assert_allclose(dry.xyz[::2, 1], -.05)
    np.testing.assert_allclose(wet.xyz, pier.xyz)
    for piece, source in ((dry, house), (wet, pier)):
        np.testing.assert_array_equal(piece.xyz[:, (0, 2)], source.xyz[:, (0, 2)])
        np.testing.assert_array_equal(piece.faces, source.faces)
        np.testing.assert_array_equal(piece.uv, source.uv)


def test_shoreline_contact_protects_both_copies_of_a_shared_corner():
    land = scenery.Terrain(LAND.heights, 1 << 112)
    house = wall((-200., -150., -100.), low=1.4)
    bridge = wall((-100., 100., 160.), low=1.4)
    house.level = bridge.level = 18
    dry, crossing = scenery.fit(CELL, [house, bridge], land, synthetic=True)[0]
    # All corners sample dry, but the bridge crosses a channel.
    assert not land.sample(bridge.xyz[:, (0, 2)], CELL)[1].any()
    assert dry.xyz[0, 1] == pytest.approx(-.05)
    assert dry.xyz[-2, 1] == crossing.xyz[0, 1] == pytest.approx(1.4)


def test_exposed_land_footing_only():
    p = wall(low=1.4)
    feet = p.xyz[:, 1] < 2.
    for water in (False, True):
        xyz = p.xyz.copy()
        before = profile(CELL, xyz, p.faces, xyz[:, 1], None)
        reject = repair(CELL, xyz, p.faces, xyz[:, 1].copy(), water=water)
        after = profile(CELL, xyz, p.faces, xyz[:, 1], None)
        assert not len(reject) and before["low_open_m"] == 120
        assert after["low_open_m"] == (120 if water else 0)
        np.testing.assert_array_equal(xyz[:, (0, 2)], p.xyz[:, (0, 2)])
        np.testing.assert_array_equal(xyz[~feet], p.xyz[~feet])
        np.testing.assert_allclose(xyz[feet, 1], 1.4 if water else -.05)
    # Duplicate a low edge with a material split and no exterior contact.
    xyz = np.array([[0, 1, 0], [10, 1, 0], [5, 6, -3],
                    [0, 1, 0], [10, 1, 0], [5, 6, 3]], float)
    original = xyz.copy()
    repair(CELL, xyz, np.array([[0, 1, 2], [4, 3, 5]]), xyz[:, 1].copy())
    np.testing.assert_array_equal(original, xyz)


@pytest.mark.parametrize("level", [14, 15, 16, 17, 18, 19, 20])
def test_coarse_street_does_not_cut_through_the_terrain(level):
    """A coarse surface wanders metres around the street. Its tilted faces flicker."""
    cell = CELL.parent(level) if level < 16 else CELL
    limit, lift = FLOOR.get(level, GROUND), RAISE.get(level, 0.)

    def patch(x, height):
        """A gently tilted square next to a house wall."""
        xyz = np.array([[x, 15.2, 0], [x+30, 15.2, 0], [x+30, 15+height, 30], [x, 15+height, 30]], float)
        return scenery.Piece(xyz, np.zeros((4, 2)), np.array([[0, 2, 1], [0, 3, 2]], np.int32), b"", level=level)
    tall = max(limit+3., STAND.get(level, 0.)+1.)  # Higher than a coarse sheet has to be.
    low, high = patch(-200., limit-lift-.2), patch(100., tall-lift)
    fitted, *_ = scenery.fit(cell, [low, high], LAND, profile=scenery.Profile(prior=LEVEL))
    assert len(fitted) == 1 and fitted[0].xyz[:, 0].min() == 100.
    # The town stands at least this much above the terrain, its feet still on it.
    top = fitted[0].xyz[:, 1].max()+fitted_origin(cell)
    assert top == pytest.approx(15+tall) and fitted[0].xyz[:, 1].min()+fitted_origin(cell) <= 15.+GROUND


def slope(cell, grade, bump=0.):
    """Terrain that rises to the east, or a flat city with one high knot."""
    x = (np.arange(15)/14-.5)*cell.size[0]
    grid = np.tile(100.+grade*x, (15, 1))
    grid[7, 7] += bump
    return scenery.Terrain(tuple(grid.ravel()))


def sheet(cell, land, level, off, tower=0., n=13, sides=4):
    """A source surface this far above the terrain, with a tower of 40 m in the middle.

    With fewer sides it is a step: one wall and a sheet behind it that comes down again.
    """
    x = (np.arange(n)/(n-1)-.5)*.98
    u, v = (g.ravel() for g in np.meshgrid(x, x))
    place = np.stack([u*cell.size[0], v*cell.size[1]], 1)
    lift = off*np.cos(u*2.*np.pi)**2  # It drifts away from the terrain and back.
    xyz = np.stack([place[:, 0], land.sample(place, cell)[0]+lift, place[:, 1]], 1)
    k = np.arange(n*n).reshape(n, n)
    a, b, c, d = (k[i, j].ravel() for i, j in ((np.s_[:-1], np.s_[:-1]), (np.s_[:-1], np.s_[1:]),
                                               (np.s_[1:], np.s_[1:]), (np.s_[1:], np.s_[:-1])))
    faces = np.concatenate((np.stack((a, c, b), 1), np.stack((a, d, c), 1))).astype(np.int32)
    if tower:
        corners = np.array([(-20., -20.), (20., -20.), (20., 20.), (-20., 20.)])
        if sides == 1:
            corners[2:, 1] = 150.  # So long that its other sides are no walls.
        low = land.sample(corners, cell)[0]
        roof = low+off+tower*(np.ones(4) if sides == 4 else np.array([1., 1., 0., 0.]))
        box = np.concatenate([np.stack([corners[:, 0], y, corners[:, 1]], 1) for y in (low, roof)])
        walls = [(i, (i+1) % 4) for i in range(4)][:sides]
        faces = np.concatenate([faces, np.array(
            [f for i, j in walls for f in ((i, i+4, j), (j, i+4, j+4))]+[(4, 6, 5), (4, 7, 6)], np.int32)+len(xyz)])
        xyz = np.concatenate([xyz, box])
    return scenery.Piece(xyz, np.zeros((len(xyz), 2)), faces, b"", level=level)


@pytest.mark.parametrize("level", [14, 15, 16])
def test_a_coarse_sheet_does_not_cover_the_simulators_own(level):
    """On the MMMX43 flight they hid the imagery on the hills, and on the MMMX47 flight all over Paris."""
    cell = CELL.parent(level) if level < 16 else CELL
    settled = scenery.Profile(prior=LEVEL)
    share = []
    for grade in (0., .15):
        land = slope(cell, grade)
        # No taller than what a hillside drifts, then with a real tower on it.
        tall = sheet(cell, land, level, .8*STAND[level], tower=4.*STAND[level])
        kept = scenery.fit(cell, [tall], land, profile=settled)[0]
        assert max(p.xyz[:, 1].max()+land.centre-100. for p in kept) > 3.9*STAND[level]
        share.append(sum(len(p.faces) for p in kept)/len(tall.faces))
        with pytest.raises(scenery.NoVisibleGeometry):
            scenery.fit(cell, [sheet(cell, land, level, .8*STAND[level])], land, profile=settled)
    assert max(share) < .05
    # Seen on the MMMX47 flight: a ridge that the source has far too high. It has one wall at most.
    with pytest.raises(scenery.NoVisibleGeometry):
        scenery.fit(cell, [sheet(cell, land, level, 0., tower=4.*STAND[level], sides=1)], land, profile=settled)
    # On level ground a step of this height is the edge of a town. That stays.
    level_ground = slope(cell, 0.)
    assert scenery.fit(cell, [sheet(cell, level_ground, level, 0., tower=4.*STAND[level], sides=1)], level_ground,
                       profile=settled)[0]


@pytest.mark.parametrize("wide, high, stays", [(320., 42., True), (30., 5., True), (30., 3., False)])
def test_stadiums_and_low_houses_stay_on_level_ground(wide, high, stays):
    """A stadium roof is wider than the area that is searched for the ground. Houses are lower than on hills."""
    n, r = 37, wide/2
    x = np.sort(np.concatenate([(np.arange(n-4)/(n-5)-.5)*.98*CELL.size[0], [-r, -r-1, r, r+1]]))
    u, v = (g.ravel() for g in np.meshgrid(x, x))
    y = 15.+np.where(np.maximum(np.abs(u), np.abs(v)) <= r, high, 0.)
    k = np.arange(n*n).reshape(n, n)
    a, b, c, d = (k[i, j].ravel() for i, j in ((np.s_[:-1], np.s_[:-1]), (np.s_[:-1], np.s_[1:]),
                                               (np.s_[1:], np.s_[1:]), (np.s_[1:], np.s_[:-1])))
    faces = np.concatenate((np.stack((a, c, b), 1), np.stack((a, d, c), 1))).astype(np.int32)
    xyz = np.stack([u, y, v], 1)
    low = low_sheets(CELL, xyz, faces, y-15., None, np.full(len(faces), STAND[16]), positions(xyz))
    roof = (y[faces]-15. == high).all(1)
    assert roof.any() and low[roof].all() != stays and low[(y[faces] == 15.).all(1)].all()


def test_finer_models_keep_every_surface():
    hill = slope(CELL, .15)
    assert hillside(CELL, LAND) is None and hillside(CELL, slope(CELL, .02)) is None
    share, error = hillside(CELL, hill)
    assert share.min() == 1. and 3. < error.min() <= error.max() < 12.
    assert hillside(Cell.of(CELL.ident).parent(14), slope(CELL.parent(14), .15))[0].shape == (15, 15)
    settled = scenery.Profile(prior=LEVEL)
    kept = scenery.fit(CELL, [sheet(CELL, hill, level=18, off=5.)], hill, profile=settled)[0]
    assert sum(len(p.faces) for p in kept) > 60
    with pytest.raises(scenery.NoVisibleGeometry):
        scenery.fit(CELL, [sheet(CELL, hill, level=16, off=5.)], hill, profile=settled)


def test_buried_parent_does_not_cut_a_fine_cliff():
    # Corcovado. A coarse octant far below grade triggered the sheet test
    # on a fine cliff. The local ground estimate bridged a recess in it.
    cell = Cell(CELL.row*2+1, CELL.col*2+1, 17)
    land = scenery.Terrain(slope(CELL, .3).heights, place=cell.place)
    cliff = sheet(cell, land, level=18, off=0.)
    cliff.xyz[:, 1] += 35.
    # Fold the middle strip under the lip. In plan, a higher face
    # occupies the same pixels as the lower part of the cliff.
    strip = cliff.xyz.reshape(13, 13, 3)
    strip[6:8, :, 1] -= 20.
    strip[6:8, :, 2] -= 50.
    buried = sheet(cell, land, level=16, off=0.)
    buried.xyz[:, 1] -= 100.
    settled = scenery.Profile(prior=LEVEL)
    fine, = scenery.fit(cell, [cliff], land, profile=settled)[0]
    mixed, = scenery.fit(cell, [buried, cliff], land, profile=settled)[0]
    np.testing.assert_array_equal(mixed.faces, fine.faces)
    np.testing.assert_array_equal(mixed.xyz, fine.xyz)


def hillside_houses(land, shift, *, green=False, houses=True):
    # Low houses 40 m apart. The coarse mesh has lost every vertical wall.
    n = 31
    patch = sheet(CELL, land, 16, 0., n=n)
    uv = patch.xyz[:, (0, 2)]/CELL.size+.5
    patch.xyz[:, 1] += shift+8.*np.sin(uv[:, 0]*2*np.pi)
    if houses:
        patch.xyz[:, 1].reshape(n, n)[1::2, 1::2] += 6.
    grey = np.random.default_rng(42).integers(60, 200, (32, 32), dtype=np.uint8)
    texture = np.stack((grey, grey+50 if green else grey, grey), axis=2)
    data = io.BytesIO()
    Image.fromarray(texture).resize((256, 256), Image.Resampling.NEAREST).save(data, "JPEG")
    return scenery.Piece(patch.xyz, uv, patch.faces, data.getvalue(), level=16)


@pytest.mark.parametrize("shift", [-18., 15.])
def test_a_hillside_town_follows_the_ground_even_with_no_walls(shift):
    land = slope(CELL, .1)
    town = hillside_houses(land, shift)
    source = town.xyz.copy()
    (p,), *_ = scenery.fit(CELL, [town], land, profile=scenery.Profile(prior=LEVEL))
    assert np.array_equal(town.xyz, source)
    assert .15 < len(p.faces)/len(town.faces) < .85
    height = p.xyz[:, 1]+land.centre-land.sample(p.xyz[:, (0, 2)], CELL)[0]
    assert 2. < height.max() < 9.
    # The boundary of every opening, including at the cell edge, reaches grade.
    edges = np.concatenate([p.faces[:, [i-1, i]] for i in range(3)])
    edge, count = np.unique(np.sort(edges, axis=1), axis=0, return_counts=True)
    assert height[edge[count == 1]].max() <= .01


def test_a_hillside_town_stops_before_water():
    land = scenery.Terrain(slope(CELL, .1).heights, 1 << 112)
    town = hillside_houses(land, 15.)
    (p,), *_ = scenery.fit(CELL, [town], land, profile=scenery.Profile(prior=LEVEL))
    assert land.water_crossing(town.xyz[:, (0, 2)], town.faces, CELL).any()
    assert not land.water_crossing(p.xyz[:, (0, 2)], p.faces, CELL).any()


def test_a_hillside_town_needs_both_texture_and_local_relief_and_clear_land():
    land = slope(CELL, .1)
    for piece, mask in [(hillside_houses(land, 15., green=True), None),
                        (hillside_houses(land, 15., houses=False), None),
                        (hillside_houses(land, 15.), shapely.box(-400, -400, 400, 400))]:
        with pytest.raises(scenery.NoVisibleGeometry):
            scenery.fit(CELL, [piece], land, mask, profile=scenery.Profile(prior=LEVEL))


def test_steep_town_reports_the_missing_houses_to_the_saved_model(tmp_path):
    # This slope is outside the safe range for the correction. One tower
    # survives the ordinary wall cut. An airport or bare ridge gets no bonus.
    from dataclasses import replace
    from autoortho.photogrammetry import store
    from autoortho.photogrammetry.protocol import State

    land = slope(CELL, .24)
    town = hillside_houses(land, 0.)
    patch = sheet(CELL, land, 16, 0., tower=40., n=31)
    patch.xyz[:len(town.xyz)] = town.xyz
    piece = scenery.Piece(patch.xyz, patch.xyz[:, (0, 2)]/CELL.size+.5, patch.faces, town.jpeg, level=16)
    result = scenery.convert(CELL, [piece], land, 512, profile=scenery.Profile(prior=LEVEL))
    assert 0 < result.triangles < 500
    assert result.town_faces == len(piece.faces)
    with store.Store(tmp_path, 8 << 20, free_space=0) as workspace:
        workspace.reconcile(State(0, 1, 1, {}, {}, {}))
        row = workspace.write(CELL, CELL.ident, 16, result, "town", {"grid": [0]*9})
        assert row.town_faces == result.town_faces
        assert workspace.verify(row.asset)
        assert store._read(workspace.folder(row.asset), row.asset).row.town_faces == row.town_faces
    rock = replace(piece, jpeg=picture((135, 135, 135)))
    plain = scenery.convert(CELL, [rock], land, 512, profile=scenery.Profile(prior=LEVEL))
    assert not plain.town_faces
    airport = scenery.convert(CELL, [piece], land, 512, shapely.box(90, 20, 140, 70),
                              profile=scenery.Profile(prior=LEVEL))
    assert not airport.town_faces


def picture(rgb):
    data = io.BytesIO()
    Image.new("RGB", (64, 64), rgb).save(data, "JPEG")
    return data.getvalue()


@pytest.mark.parametrize("grade, rgb, stays", [(.15, (130, 120, 115), True), (.15, (80, 125, 110), False),
                                               (0., (80, 125, 110), True), (.6, (130, 120, 115), False)])
def test_forest_and_cliffs_leave_the_hills_and_buildings_stay(grade, rgb, stays):
    """In Rio treetops covered every slope, and a third of Sugarloaf hung in the air."""
    land = slope(CELL, grade)
    part = sheet(CELL, land, 16, 0., tower=40.)
    part.jpeg = picture(rgb)
    if not stays:
        with pytest.raises(scenery.NoVisibleGeometry):
            scenery.fit(CELL, [part], land, profile=scenery.Profile(prior=LEVEL))
        return
    assert scenery.fit(CELL, [part], land, profile=scenery.Profile(prior=LEVEL))[0]


@pytest.mark.parametrize("window", [1, 7, 13, 15, 31, 63])
def test_coarse_ground_matches_square_filters_at_every_edge(window):
    from PIL import ImageFilter
    from autoortho.photogrammetry.surfaces import _ground

    grid = np.random.default_rng(17).random((64, 64), dtype="f4")
    expected = Image.fromarray(grid).filter(ImageFilter.MinFilter(window)).filter(ImageFilter.MaxFilter(window))
    np.testing.assert_array_equal(_ground(grid, window), np.asarray(expected))


@pytest.mark.parametrize("level", [14, 15, 16])
def test_opposite_slopes_do_not_turn_a_forested_ridge_into_flat_ground(level):
    cell = CELL.parent(level)
    step = cell.size[0]/14
    grid = 800. - .65*step*abs(np.arange(15)-7)
    land = scenery.Terrain(tuple(np.tile(grid, 15)))
    # The two ends of the slope measurement are at the same height.
    # At the crest, a coarse green patch follows the terrain above it.
    span = step*.45
    xz = np.array([[-span, -span], [0., span], [span, -span]])
    ground = land.sample(xz, cell)[0]
    xyz = np.column_stack((xz[:, 0], ground+STAND[level]+1, xz[:, 1]))
    forest = picture((70, 120, 75))
    patch = scenery.Piece(xyz, np.zeros((3, 2)), np.array([[0, 1, 2]], np.int32), forest, level=level)
    fitted = scenery.Profile(prior=LEVEL)
    with pytest.raises(scenery.NoVisibleGeometry):
        scenery.fit(cell, [patch], land, profile=fitted)
    # A bare roof on a hillside is level even if its material looks green.
    roof = xyz.copy()
    roof[:, 1] = xyz[:, 1].max()
    panel = scenery.Piece(roof, patch.uv, patch.faces, forest, level=level)
    assert scenery.fit(cell, [panel], land, profile=fitted)[0]
    # A single steep facade at a cell or material boundary is not a hill.
    facade = wall((-span, 0., span), low=800., high=850.)
    facade.level, facade.jpeg = level, forest
    assert scenery.fit(cell, [facade], land, profile=fitted)[0]
    # A walled structure must still stand, even with the same material.
    building = sheet(cell, land, level, 0., tower=100.)
    building.jpeg = forest
    parts = scenery.fit(cell, [building], land, profile=fitted)[0]
    assert max(p.xyz[:, 1].max() for p in parts) > 80.


@pytest.mark.parametrize("level", [14, 15, 16])
@pytest.mark.parametrize("case", ["edge", "viaduct", "town", "gentle", "water", "near", "mixed", "low", "finer"])
def test_only_steep_unsupported_hillside_pieces_go(level, case):
    cell = CELL.parent(level)
    land = slope(cell, {"town": 0., "gentle": .05}.get(case, .15))
    if case == "water":
        land = scenery.Terrain(land.heights, (1 << 225)-1)
    half = cell.size[0]/2 if case == "viaduct" else 20.
    edge = cell.size[1]/2
    panel = wall((-half, 0., half), 0. if case == "near" else edge, 0., 50.)
    panel.level = 18 if case == "finer" else level
    clearance = 10. - RAISE.get(level, 0.) if case == "low" else 30.
    panel.xyz[:, 1] += land.sample(panel.xyz[:, (0, 2)], cell)[0] + clearance
    panel.faces = np.vstack((panel.faces, panel.faces[:, ::-1]))
    parts = [panel]
    if case in ("near", "mixed"):
        # An offset support underneath, or buildings elsewhere on the same hill.
        z = -1. if case == "near" else 0.
        base = wall((-5., 0., 5.), z, 100., 129.)
        base.level = level
        base.faces = np.vstack((base.faces, base.faces[:, ::-1]))
        parts.append(base)
    fitted = scenery.Profile(prior=LEVEL)
    if case == "edge":
        with pytest.raises(scenery.NoVisibleGeometry):
            scenery.fit(cell, parts, land, profile=fitted)
    else:
        result = scenery.fit(cell, parts, land, profile=fitted)[0]
        assert len(result) == len(parts) and len(result[0].faces) == len(panel.faces)


def test_keep_a_high_deck_and_a_panel_supported_across_a_seam():
    land = slope(CELL, .15)
    panel = wall((-20., 0., 20.), 0., 130., 150.)
    panel.level = 16
    # Two walls and a short flat deck. The walls have more faces than the top.
    xyz = np.vstack((panel.xyz, panel.xyz-[0., 0., 7.]))
    faces = np.vstack((panel.faces, panel.faces[:, ::-1]+6, [(1, 3, 7), (3, 9, 7), (3, 5, 9), (5, 11, 9)]))
    deck = scenery.Piece(xyz, np.zeros((len(xyz), 2)), faces, b"", level=16)
    (kept,), *_ = scenery.fit(CELL, [deck], land, profile=scenery.Profile(prior=LEVEL))
    assert len(kept.faces) == len(faces)
    # A separate packet contains the foot of the wall, with its own UVs.
    foot = wall((-20., 0., 20.), 0., 100., 130.)
    foot.level = 16
    foot.faces = np.vstack((foot.faces, foot.faces[:, ::-1]))
    panel.faces = np.vstack((panel.faces, panel.faces[:, ::-1]))
    kept = scenery.fit(CELL, [panel, foot], land, profile=scenery.Profile(prior=LEVEL))[0]
    assert [len(p.faces) for p in kept] == [len(panel.faces), len(foot.faces)]


def test_a_gently_rising_green_deck_with_two_sides_stays_on_a_crest():
    heights = np.full((15, 15), 45.)
    heights[:, 7] = 100.
    land = scenery.Terrain(tuple(heights.ravel()))
    xyz = np.array([[x, y+.04*x, z] for y in (120., 130.) for z in (-5., 5.) for x in (-100., 100.)])
    faces = np.array([[0, 1, 4], [1, 5, 4], [2, 6, 3], [3, 6, 7], [4, 5, 6], [5, 7, 6]], np.int32)
    deck = scenery.Piece(xyz, np.zeros((len(xyz), 2)), faces, picture((70, 120, 75)), level=16)
    (kept,), *_ = scenery.fit(CELL, [deck], land, profile=scenery.Profile(prior=LEVEL))
    assert len(kept.faces) == len(faces)


@pytest.mark.parametrize("green, rugged", [(False, True), (True, False), (True, True)])
def test_a_green_crest_can_have_walls_at_its_cut_edges(green, rugged):
    # Relief at column 5 makes column 7 a ridge, but the canopy continues into column 8.
    heights = np.full((15, 15), 100.)
    heights[:, 5] = 45. if rugged else 75.
    land = scenery.Terrain(tuple(heights.ravel()))
    xyz = np.array([[-30., 102., 0.], [-10., 130., 0.], [20., 145., 0.], [-10., 112., 0.],
                    [10., 120., 20.], [35., 134., 20.], [45., 118., 0.]])
    faces = np.array([[0, 1, 3], [1, 3, 2], [3, 4, 2], [2, 4, 5], [2, 5, 6]], np.int32)
    jpeg = picture((70, 120, 75) if green else (130, 120, 115))
    patch = scenery.Piece(xyz, np.zeros((len(xyz), 2)), faces, jpeg, level=16)
    fitted = scenery.Profile(prior=LEVEL)
    if green and rugged:
        with pytest.raises(scenery.NoVisibleGeometry):
            scenery.fit(CELL, [patch], land, profile=fitted)
    else:
        (kept,), *_ = scenery.fit(CELL, [patch], land, profile=fitted)
        assert len(kept.faces) == len(faces)


def fitted_origin(cell):
    return LAND.centre


@pytest.mark.parametrize("case", ["panel", "ground", "near", "roof", "edge", "large", "seam"])
def test_remove_only_unsupported_vertical_panels(case):
    panel = np.array([[0, 11, 0], [8, 11, 0], [0, 19, 0]], float)
    extra = np.array([[5, 0, 0], [4, 10, 0], [4, 8, 0]], float)
    if case == "ground":
        panel[0, 1] = 4.
    if case == "roof":
        panel[2] = (0, 11, 10)
    if case == "edge":
        panel[:, 0] += CELL.size[0]/2-10
    if case == "large":
        panel[1, 0] = 42.
    if case == "seam":
        extra[1] = panel[0]+.0004
    elif case != "near":
        extra[:, 2] = -25.
    xyz = np.vstack((panel, extra))
    faces = np.array([[0, 1, 2], [3, 4, 5]], np.int32)
    result = repair(CELL, xyz, faces, xyz[:, 1].copy())
    assert list(result) == ([0] if case == "panel" else [])


def test_airport_exclusion_includes_vertical_lines_rounding_and_point_hits():
    mask = shapely.box(0., -1., 1., 1.)
    tri = np.asarray([
        [(-.00049, 0.), (-1., 0.), (-1., 5.)],
        [(-.002, 0.), (-.002, 1.), (-.002, 0.)],
        [(-5., 0.), (5., 0.), (5., 0.)],
        [(.5, 0.), (.5, 0.), (.5, 0.)],
        [(-5., -3.), (10., -3.), (2., 9.)],
    ])
    assert scenery.excluded(mask, tri).tolist() == [True, False, True, True, True]
    # An entire wall that would round onto the mask must also be caught
    # by the inexpensive bounds check before the precise predicate.
    with pytest.raises(scenery.NoVisibleGeometry):
        scenery.fit(CELL, [wall(xs=(-200., -150., -105.), z=-.00049)], LAND,
                    shapely.box(-210., 0., -100., 5.), synthetic=True)


def test_boundary_tessellation_error_is_bounded_and_legacy_reproducible():
    from autoortho.photogrammetry.airports import _curve
    points = [(np.array([0., 0.]), np.array([0., 1300.])),
              (np.array([900., 0.]), np.array([900., -1300.])),
              (np.array([400., -200.]), None)]
    legacy = _curve(points, legacy=True)
    assert len(legacy) == 48
    result = _curve(points)
    p = np.linspace(0, 1, 4001)
    x, y = 900*p*p*(3-2*p), 3900*p*(1-p)
    assert shapely.distance(shapely.points(x, y), shapely.LineString(result)).max() < .5
    points[0] = points[0][0], np.array([1000., 80000.])
    with pytest.raises(ValueError, match="Unbounded"):
        _curve(points)


def test_settling_a_vertical_sliver_preserves_incident_faces_at_obj_precision():
    # Two low corners in the same column would collapse if both went to
    # grade. One is also a UV split shared by a nearly vertical neighbour.
    xyz = np.array([[0., .3, 0.], [0., 1.2, 0.], [1., 3., 0.],
                    [0., 1.2, 0.], [.02, 1.57, 0.], [.1, 4., 0.]], float)
    faces = np.array([[0, 1, 2], [3, 4, 5]])
    original = xyz.copy()
    repair(CELL, xyz, faces, xyz[:, 1].copy())
    assert xyz[1, 1] == xyz[3, 1]

    def normals(points):
        a, b, c = points.round(3)[faces].transpose(1, 0, 2)
        return np.cross(b-a, c-a)
    assert (np.sum(normals(original)*normals(xyz), axis=1) > 0).all()


def test_local_slivers_do_not_disable_a_different_building():
    p = wall(low=.9)
    extra = np.asarray([[5., .3, -80.], [5., 1.4, -80.], [6., 2., -80.]])
    xyz = np.vstack((p.xyz, extra))
    faces = np.vstack((p.faces, [6, 7, 8]))
    repair(CELL, xyz, faces, xyz[:, 1].copy())
    np.testing.assert_allclose(xyz[:6:2, 1], -.05)
    assert xyz[6, 1] < xyz[7, 1]


def test_protect_triangles_that_collapse_only_at_export_precision():
    xyz = np.array([[-.00327488, 1.07609, 0.], [-.0027494, 1.46855, 0.],
                    [-.01287009, 6.39947, 0.]])
    original = xyz.copy()
    faces = np.array([[0, 1, 2]])
    repair(CELL, xyz, faces, xyz[:, 1].copy())
    assert xyz[1, 1] > xyz[0, 1]
    from tools.photogrammetry.simulator.quality import deformation
    result = deformation(original, xyz, faces)
    assert not any(result[k] for k in ("collapsed", "flipped", "stretched"))
    xyz[:2, 1] = -.05
    assert deformation(original, xyz, faces)["collapsed"] == 1
    uv = np.zeros((3, 2))
    tiny = scenery.Piece(xyz, uv, faces, b"")
    with pytest.raises(scenery.NoVisibleGeometry):
        scenery.obj8([tiny], uv, added=1)
    # Passing a larger part alongside it must retain the other valid faces.
    p = wall()
    _, count = scenery.obj8([p, tiny], np.vstack((p.uv, uv)))
    assert count == len(p.faces)
    np.testing.assert_allclose(xyz[0, 0], -.00327488)


@pytest.mark.parametrize("kind", ["street", "pair", "double"])
@pytest.mark.parametrize("keep", ["no", "edge", "wet", "neighbour", "corner"])
def test_detached_scraps_require_no_support_and_no_cell_seam(kind, keep):
    # Duplicate positions in another material to exercise the UV seam rule.
    if kind == "double":
        face = np.array([[0., 2., 0.], [5., 1., 0.], [2., 8., 0.]])
        patch = np.vstack((face, face[::-1]))
    else:
        patch = np.array([[0., -.4, 0.], [0., 2.1, 8.], [12., 1., 0.]])
        if kind == "pair":
            patch = np.vstack((patch, [patch[1], [12., 3., 8.], patch[2]]))
    if keep == "edge":
        patch[:, 0] += CELL.size[0]/2-3.-patch[:, 0].max()
    extra = np.array([[-30., 1., 0.], [-40., 20., 0.], [-30., 4., -20.],
                      [-30., 4., -20.], [-40., 20., 0.], [-30., 1., 0.]])
    if keep == "corner":
        extra[0] = patch[0]
    if keep == "neighbour":
        extra[0] = patch[0]+[.4, 0., -.6]
    xyz = np.vstack((patch, extra))
    faces = np.arange(len(xyz)).reshape(-1, 3)
    result = repair(CELL, xyz, faces, xyz[:, 1].copy(), water=keep == "wet")
    assert list(result) == (list(range(len(patch)//3)) if keep == "no" else [])


def test_keep_small_roof_and_two_sided_anchored_wall():
    xyz = np.array([[0., 4., 0.], [0., 4., 8.], [5., 4., 0.],
                    [22., 0., 0.], [22., 8., 0.], [30., 0., 0.],
                    [22., 8., 0.], [22., 0., 0.], [30., 0., 0.]])
    assert not len(repair(CELL, xyz, np.arange(9).reshape(-1, 3), xyz[:, 1].copy()))


@pytest.mark.parametrize("tower", [False, True])
def test_cut_low_podium_preserves_tall_neighbour(tower):
    # The link and canopy meet at 5 m AGL. The cut touches only the canopy.
    # A connected high wall outside the mask must keep its upper windows.
    porch = wall((-18., -5., 3.), high=5.)
    wing = wall((-40., -31., -25., -18.), low=5., high=30. if tower else 9.)
    wing.faces = np.vstack([wing.faces, [[4, 6, 5], [5, 6, 7]]])
    mask = shapely.box(0., -5., 20., 5.)
    if not tower:
        with pytest.raises(scenery.NoVisibleGeometry):
            scenery.fit(CELL, [porch, wing], LAND, mask, synthetic=True)
        return
    output, *_ = scenery.fit(CELL, [porch, wing], LAND, mask, synthetic=True)
    np.testing.assert_array_equal(output[-1].xyz, wing.xyz)
    for piece in output:
        assert (piece.xyz[:, 0] < 0.).all()
        footprint = shapely.convex_hull(shapely.multipoints(piece.xyz[piece.faces][..., (0, 2)].round(3)))
        assert shapely.disjoint(footprint, mask).all()


@pytest.mark.parametrize("kind", ["ring", "strip", "concave", "islands"])
def test_fast_airport_exclusion_matches_all_exact_intersections(kind):
    from autoortho.photogrammetry.surfaces import excluded, _exact
    rng = np.random.default_rng(20261223)
    mask = {
        "ring": shapely.box(-20, -20, 35, 35).difference(shapely.box(-16, -16, 18, 18)),
        "strip": shapely.box(-.01, -100, .01, 100),
        "concave": shapely.Polygon([(-50, -50), (50, -50), (0, 0), (50, 50), (-50, 50)]),
        "islands": shapely.union(shapely.box(-40, -35, -8., 45.), shapely.box(20., -45., 80., 60.)),
    }[kind]
    shapely.prepare(mask)
    mid = rng.uniform(-120., 120., (4400, 1, 2))
    tri = mid + rng.uniform(-1., 1., (len(mid), 3, 2))*rng.choice([.1, 4., 8., 9., 16., 80.], (len(mid), 1, 1))
    tri[::4, 2] = tri[::4, 1]
    tri[::20] = tri[::20, :1]
    tri[:5] = [[[x, -8], [x, 8], [x-16, 0]] for x in (-.01099, -.011, -.01101, -16., 8.)]
    tri[5] = [[-.5, -.5], [-.5, .5], [.5, -.25]]
    assert np.array_equal(excluded(mask, tri), _exact(mask, tri))


@pytest.mark.parametrize("offset", [0., .00012, -.00012])
def test_vertical_foot_meets_the_street_without_collapsing_a_uv_split(offset):
    from tools.photogrammetry.simulator.quality import deformation
    # The first two points lie in one column in the exported OBJ. The wall
    # continues in a separate chart above and the foot is shared below.
    xyz = np.array([[0., .32, 0.], [offset, 1.21, 0.], [1., 3.4, 0.],
                    [offset, 1.21, 0.], [0., 4., 0.], [1., 3.4, 0.],
                    [0., .32, 0.], [1., 3.4, 0.], [2., .25, 0.]])
    before = xyz.copy()
    faces = np.arange(len(xyz)).reshape(-1, 3)
    repair(CELL, xyz, faces, xyz[:, 1].copy())
    assert xyz[0, 1] == pytest.approx(-.05)
    np.testing.assert_array_equal(xyz[0], xyz[6])
    np.testing.assert_array_equal(xyz[1], xyz[3])
    np.testing.assert_array_equal(xyz[:, [0, 2]], before[:, [0, 2]])
    assert xyz[1, 1] - xyz[0, 1] >= .4*(1.21-.32)
    info = deformation(before, xyz, faces)
    assert not any(info[k] for k in ("flipped", "collapsed", "stretched"))


@pytest.mark.parametrize("case", ["scrap", "shore", "roof", "ground", "near", "thick", "wide", "edge"])
def test_only_remove_small_unsupported_reverse_triangle_on_dry_land(case):
    panel = np.array([[0., 9., 1.], [6., 9.25, 2.], [3., 9.6, 6.]])
    support = np.array([[5., 0., 1.], [4., 8., 2.], [3., 7., 3.]])
    if case != "near":
        support[:, 2] -= 24.
    if case == "wide":
        panel[1, 0] += 7.
    if case == "edge":
        panel[:, 0] += CELL.size[0]/2 - 7.
    if case == "ground":
        panel[0, 1] = 0.
    opposite = panel[::-1].copy()
    if case == "thick":
        opposite[0, 1] += .1
    xyz = np.vstack((panel, opposite, support))
    faces = np.arange(9, dtype="i4").reshape(3, 3)
    if case == "roof":
        faces[1] = faces[1, ::-1]
    result = repair(CELL, xyz, faces, xyz[:, 1].copy(), water=case == "shore")
    assert list(result) == ([0, 1] if case == "scrap" else [])


@pytest.mark.parametrize("case", ["floating", "uv", "touching", "roof", "water", "nearby", "bridge", "below",
                                  "edge", "low", "long", "thin", "flipped", "duplicate"])
def test_isolated_volume_needs_a_closed_dry_shell_and_a_clear_footprint(case):
    # The top and underside dominate the normal sum. An open roof patch
    # must survive even when its supports fall outside this particular LOD.
    base = np.array([[0, 12, 0], [10, 12, 0], [10, 12, 12], [0, 12, 12]], float)
    if case == "low":
        base[:, 1] = 7.
    if case == "edge":
        base[:, 0] += CELL.size[0]/2-12
    if case == "long":
        base[:, 0] *= 3
    height = .04 if case == "thin" else 2.
    box = np.vstack((base, base + [0., height, 0.]))
    faces = [[0, 1, 2], [2, 3, 0], [4, 6, 5], [4, 7, 6]]
    for i in range(4):
        j = (i+1) % 4
        faces.extend(([i, j+4, j], [i, i+4, j+4]))
    if case == "flipped":
        faces[0].reverse()
    if case == "duplicate":
        faces.append(faces[0])
    if case == "roof":
        faces = faces[:-2]
    support = np.array([[2., 0., 3.], [5., 0., 6.], [3., 3., 4.]])
    if case == "nearby":
        support[:, 0] += 13.
    elif case == "bridge":
        support[:, 1] += [0., 12., 10.]
    elif case != "below":
        support[:, 0] += 100.
    if case == "touching":
        # Adjacent closed pieces share one material-split vertical edge.
        box = np.vstack((box*.75, box*.75+[7.5, 0., 9.]))
        faces = np.vstack((faces, np.asarray(faces)+8))
    if case == "uv":
        box = box[np.ravel(faces)]
        faces = np.arange(len(box)).reshape(-1, 3)
    full = np.vstack((faces, np.arange(len(box), len(box)+3)))
    xyz = np.vstack((box, support))
    before = xyz.copy()
    bad = repair(CELL, xyz, full, xyz[:, 1].copy(), water=case == "water")
    assert sorted(bad) == (list(range(len(faces))) if case in ("floating", "uv", "touching") else [])
    np.testing.assert_array_equal(xyz, before)


@pytest.mark.parametrize("level", [20, 22])
def test_water_cut_keeps_the_real_base_of_a_subdivided_quay(level):
    # The clearance test used to leave the top of the terminal hanging
    # above the water. The lower course has its own material and UVs.
    land = scenery.Terrain((0.,)*225, 1 << 112)
    lower, upper = (wall((-6., 0., 6.), low=a, high=b) for a, b in ((0., 2.4), (2.4, 8.)))
    lower.level = upper.level = level
    lower.uv += .25
    # A separate low patch on the water is not the foot of this wall.
    separate = wall((-6., 0., 6.), z=8., low=0., high=2.4)
    separate.level = level
    parts, _, _, removed, _ = scenery.fit(
        CELL, [lower, upper, separate], land, profile=scenery.Profile(prior=LEVEL))
    assert removed == len(separate.faces)
    assert len(parts) == 2
    for fitted, source in zip(parts, (lower, upper)):
        np.testing.assert_array_equal(fitted.xyz, source.xyz)
        np.testing.assert_array_equal(fitted.uv, source.uv)
        np.testing.assert_array_equal(fitted.faces, source.faces)


@pytest.mark.parametrize("case", ["cut", "supported", "airborne", "bank", "roof"])
def test_a_hillside_wall_must_still_stand_after_the_forest_cut(case):
    # Fold in a steep source sheet. Both sides together pass the wall
    # test. Removing the wooded slope leaves just the upper lip in the air.
    land = slope(CELL, .15)
    xz = np.array([[-10., 0.], [10., 0.], [-10., 2.], [10., 2.]])
    base = land.sample(xz, CELL)[0] + (20. if case in ("airborne", "bank") else 0.)
    xyz = np.concatenate([np.column_stack((xz[:, 0], base+h, xz[:, 1])) for h in (0., 20., 40.)])
    faces = np.array([[0, 4, 1], [1, 4, 5], [4, 8, 5], [5, 8, 9],
                      [2, 3, 6], [3, 7, 6], [6, 7, 10], [7, 11, 10],
                      [8, 10, 9], [9, 10, 11]], np.int32)
    if case == "bank":
        # The upper section connects to the terrain by a sloping sheet.
        # That distant ground is not the foot of a wall here.
        xyz = np.vstack((xyz, [[-10., 98.5, -90.], [10., 101.5, -90.]]))
        faces = np.vstack((faces, np.array([[0, 12, 1], [1, 12, 13]], np.int32)))
    wood = np.ones(len(faces), bool)
    if case == "roof":
        wood[-2:] = False
    else:
        wood[0 if case == "supported" else 2:4] = False
    above = xyz[:, 1]-land.sample(xyz[:, (0, 2)], CELL)[0]
    low = low_sheets(CELL, xyz, faces, above, hillside(CELL, land),
                     np.full(len(faces), STAND[16]), positions(xyz), lambda i: wood[i])
    # A suspended structure without a base here was already aloft in the source.
    expected = np.ones(len(faces), bool) if case == "cut" else wood
    np.testing.assert_array_equal(low, expected)


def test_water_clearance_does_not_restore_a_deep_skirt_or_a_protected_wall():
    land = scenery.Terrain((0.,)*225, 1 << 112)
    upper = wall((-6., 0., 6.), low=2.4, high=8.)
    skirt = wall((-6., 0., 6.), low=-20., high=2.4)
    upper.level = skirt.level = 22
    fitted = scenery.Profile(prior=LEVEL)
    (part,), *_ = scenery.fit(CELL, [skirt, upper], land, profile=fitted)
    np.testing.assert_array_equal(part.xyz, upper.xyz)
    # The lower course alone reaches the mask.
    lower = wall((-6., 0., 6.), low=0., high=2.4)
    lower.level = 22
    lower.xyz[::2, 2] = 1.
    (part,), *_ = scenery.fit(CELL, [lower, upper], land, shapely.box(-10., .5, 10., 10.), profile=fitted)
    np.testing.assert_array_equal(part.xyz, upper.xyz)


def test_water_cut_needs_a_shared_wall_edge_not_a_single_corner():
    land = scenery.Terrain((0.,)*225, 1 << 112)
    lower = wall((-6., 0., 6.), low=0., high=2.4)
    upper = wall((-6., 0., 6.), low=2.4, high=8.)
    # The first triangle meets a foot at just one point. The second
    # touches both ends of the upper course, but spans two of its edges.
    xyz = np.array([[6., 0., 0.], [7., 0., 0.], [7., 2., 0.],
                    [-6., 2.4, 0.], [6., 2.4, 0.], [0., 0., 1.]])
    loose = scenery.Piece(xyz, np.zeros((6, 2)), np.arange(6).reshape(-1, 3), b"")
    lower.level = upper.level = loose.level = 20
    parts, _, _, removed, _ = scenery.fit(CELL, [lower, upper, loose], land, profile=scenery.Profile(prior=LEVEL))
    assert removed == 2
    assert len(parts) == 2
    for fitted, source in zip(parts, (lower, upper)):
        np.testing.assert_array_equal(fitted.xyz, source.xyz)


@pytest.mark.parametrize("axis", [0, 2])
@pytest.mark.parametrize("interior", [False, True])
def test_water_cut_leaves_vertical_skirts_at_the_packet_edge_alone(axis, interior):
    # Vertical strips bordering the flat open water in Santa Monica.
    land = scenery.Terrain((0.,)*225, 1 << 112)
    lower = wall((-6., 0., 6.), low=0., high=2.4)
    upper = wall((-6., 0., 6.), low=2.4, high=3.2)
    lower.level = upper.level = 18
    lower.xyz = np.vstack((lower.xyz, [0., 0., 12.]))
    lower.uv = np.vstack((lower.uv, [.5, 1.]))
    lower.faces = np.vstack((lower.faces, np.array([[0, 6, 4]], np.int32)))
    if interior:
        # A seam between two child octants runs through the midpoint.
        lower.xyz = np.vstack((lower.xyz, [0., 0., -12.]))
        lower.uv = np.vstack((lower.uv, [.5, 0.]))
        lower.faces = np.vstack((lower.faces, np.array([[0, 4, 7]], np.int32)))
    if axis == 0:
        for p in (lower, upper):
            p.xyz = p.xyz[:, (2, 1, 0)]
    (part,), *_ = scenery.fit(CELL, [lower, upper], land, profile=scenery.Profile(prior=LEVEL))
    np.testing.assert_array_equal(part.xyz, upper.xyz)


def test_water_cut_can_split_a_wall_on_its_diagonal():
    # One endpoint of the open edge already reaches grade, the other hangs.
    land = scenery.Terrain((0.,)*225, 1 << 112)
    xyz = np.array([[0., -.2, 0.], [1.5, 3.2, 0.], [-3., 2.4, 0.], [-3., -.2, 0.]])
    faces = np.array([[0, 1, 2], [0, 2, 3]], np.int32)
    source = scenery.Piece(xyz, np.zeros((4, 2)), faces, b"", level=20)
    (part,), *_ = scenery.fit(CELL, [source], land, profile=scenery.Profile(prior=LEVEL))
    np.testing.assert_array_equal(part.xyz, xyz)
    np.testing.assert_array_equal(part.faces, faces)


def test_a_single_low_tip_does_not_make_a_quay_footing():
    # Restoring just the point below an open edge can create a new spike.
    land = scenery.Terrain((0.,)*225, 1 << 112)
    upper = wall((-6., 0., 6.), low=2.4, high=7.)
    upper.level = 20
    xyz = np.array([[-6., 2.4, 0.], [-3., .1, 0.], [0., 2.4, 0.]])
    tip = scenery.Piece(xyz, np.zeros((3, 2)), np.array([[0, 1, 2]], np.int32), b"", level=20)
    (part,), *_ = scenery.fit(CELL, [upper, tip], land, profile=scenery.Profile(prior=LEVEL))
    np.testing.assert_array_equal(part.xyz, upper.xyz)


def mountain(cell=CELL, altitude=2700., grade=.3, water=0):
    z = np.linspace(-.5, .5, 15)*cell.size[1]
    return scenery.Terrain(tuple(np.repeat(altitude+grade*z, 15)), water)


def slope_piece(terrain, x, level, gap=-2.):
    xyz = np.array([(x, 0., -10.), (x, 0., 10.), (x-np.sign(x)*10., 0., 0.)])
    xyz[:, 1] = terrain.sample(xyz[:, (0, 2)], CELL)[0]+gap
    return scenery.Piece(xyz, np.zeros((3, 2)), np.array([[0, 1, 2]], np.int32), b"", level=level)


@pytest.mark.parametrize("west_level", [18, 20])
def test_mountain_seam_survives_different_fits(west_level):
    east = Cell(CELL.row, CELL.col+1)
    edges = []
    for cell, side, level, gap in [(CELL, 1, west_level, -2.), (east, -1, 20, -5.)]:
        terrain = mountain(cell)
        piece = slope_piece(terrain, side*cell.size[0]/2, level, gap)
        (part,), origin, *_ = scenery.fit(cell, [piece], terrain, profile=scenery.Profile(prior=LEVEL))
        edges.append(part.xyz[:2, 1]+origin)
    np.testing.assert_allclose(edges[0], [2697.+1.88, 2703.+1.88])
    np.testing.assert_array_equal(*edges)


@pytest.mark.parametrize("case", ["low", "flat", "protected", "water", "coarse"])
def test_mountain_clamp_skips_other_surfaces(case):
    terrain = mountain(altitude=2240. if case == "low" else 2700.,
                       grade=.05 if case == "flat" else .3, water=int(case == "water"))
    protected = shapely.box(-50., -50., -40., -40.) if case == "protected" else None
    level = 17 if case == "coarse" else 20
    low = slope_piece(terrain, 30., level)
    high = slope_piece(terrain, 60., level, 8.)
    (part,), origin, *_ = scenery.fit(CELL, [low, high], terrain, protected, profile=scenery.Profile(prior=LEVEL))
    np.testing.assert_array_equal(part.xyz+[0., origin, 0.], high.xyz)


def test_mountain_clamp_rejects_reversed_face_and_preserves_high_vertices():
    terrain = mountain()
    # The low end would rise past the other two vertices, reversing the normal.
    xyz = np.array([(0., 2702.05, 0.), (0., 2690., 1.), (1., 2702.05, 0.)])
    sliver = scenery.Piece(xyz, np.zeros((3, 2)), np.array([[0, 1, 2]], np.int32), b"", level=20)
    slope = slope_piece(terrain, 30., 20, [-2., -2., 6.])
    (part,), origin, *_ = scenery.fit(CELL, [sliver, slope], terrain, profile=scenery.Profile(prior=LEVEL))
    np.testing.assert_allclose(part.xyz[:, 1]+origin, [2697.+1.88, 2703.+1.88, 2706.])
