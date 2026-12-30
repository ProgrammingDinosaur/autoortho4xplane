"""Offline v6 comparison. AO_TEST_PHOTO_NIGHT can select a private build.

Set AO_TEST_PHOTO_NIGHT_V5 to compare against a separate original DLL too.
No simulator, source data, cache or user settings are needed.
"""
from concurrent.futures import ThreadPoolExecutor
import ctypes as ct
from io import BytesIO
import os

import numpy as np
from PIL import Image
import pytest

from autoortho.photogrammetry import bc1, geo, night, scenery


CELL = geo.Cell.at(33, -70)
FLAT = scenery.Terrain((0.,)*9)
WALL = np.array([[-16, 0, 0], [16, 0, 0], [16, 26, 0], [-16, 26, 0]], "f4")
UV = np.array([[0, 0], [1, 0], [1, 1], [0, 1]], "f4")
FACES = np.array([[0, 1, 2], [0, 2, 3]], "i4")  # Clockwise, inward normal +Z.
BLUE = (74, 82, 112)
NONE = dict(matched_walls=0, matched_buildings=0, matched_ids=(), matched_kinds=())


def hint(x=0, z=8, width=32, depth=16, angle=0, height=26, kind=4, confidence=.98, ident=253):
    return x, z, width, depth, angle, height, kind, confidence, ident


def model(points=WALL, uv=UV, faces=FACES, *, cell=CELL, terrain=FLAT, size=512, colour=BLUE):
    return cell, terrain, 0, points, uv, faces, Image.new("RGB", (size, size), colour)


def pixels(rendered):
    side, buf = rendered
    return np.frombuffer(buf, "u1", 4*side*side).reshape(side, side, 4)[:, :, :3]


@pytest.fixture(autouse=True)
def helper(monkeypatch):
    engine = night._engine
    selected = os.getenv("AO_TEST_PHOTO_NIGHT")
    if selected:
        monkeypatch.setattr(night, "LIBRARY", os.path.abspath(selected))
    monkeypatch.setattr(night, "landmarks", lambda cell: np.empty((0, 5), "f4"))
    monkeypatch.setattr(night, "intensity", lambda cell: 1.)
    engine.cache_clear()
    try:
        fn = engine()
        if not selected and not hasattr(fn, "with_usage"):
            pytest.skip("Build the v6 lighting helper")
        assert hasattr(fn, "with_usage")
        yield fn
    finally:
        engine.cache_clear()


def test_independent_abcd_and_bake_uses_the_same_mips():
    args = model()
    variants = ({}, dict(brightness=.41), dict(uses=[hint()]), dict(brightness=.41, uses=[hint()]))
    results = []
    for i, options in enumerate(variants):
        stats = {}
        result = night.render(*args, **options)
        assert result[0] == 128
        assert night.bake(*args, lambda: None, **options, stats=stats) == bc1.night_dds(*result)
        assert stats == (NONE if i < 2 else dict(matched_walls=1, matched_buildings=1,
                                                 matched_ids=(253,), matched_kinds=(4,)))
        results.append(pixels(result))
    a, b, c, d = results
    assert not np.array_equal(a, c) and not np.array_equal(b, d)
    assert b.mean() < a.mean() and d.mean() < c.mean()
    zero = night.render(*args, brightness=0, uses=[hint()])
    assert zero is None or pixels(zero).mean() < .12*c.mean()
    assert args[-1].getextrema() == tuple((v, v) for v in BLUE)


@pytest.mark.parametrize("level,size", [(14, 512), (15, 512), (16, 512), (16, 1024), (20, 2048)])
def test_v5_bytes_and_unavailable_extension(monkeypatch, helper, level, size):
    cell = CELL.parent(level) if level <= 16 else geo.Cell(CELL.row*16, CELL.col*16, 20)
    terrain = scenery.Terrain((0.,)*225, place=cell.place)
    wall = WALL.copy()
    if level < 16:
        wall[2:, 1:] = (14, 30)  # Existing merged model treatment.
    if size == 2048:
        monkeypatch.setattr(night, "landmarks", lambda c: np.array([[0, 0, 1, 110, 1]], "f4"))
    args = model(wall, terrain=terrain, cell=cell, size=size)
    direct = night.render(*args, brightness=.78)
    dds = night.bake(*args, lambda: None, brightness=.78)
    assert direct and dds
    assert direct == night.render(*args, brightness=.78, uses=(), palette=0.)
    if level < 16:
        stats = {}
        assert direct == night.render(*args, brightness=.78, uses=[hint()], palette=-1, stats=stats)
        assert stats == NONE
    # Exercise v6 with an explicitly empty context, bypassing Python's fast path.
    monkeypatch.setattr(night, "_engine", lambda: lambda *a: helper.with_usage(*a, None, 0, 0., None, 0))
    assert night.render(*args, brightness=.78) == direct
    old = os.getenv("AO_TEST_PHOTO_NIGHT_V5")
    if old:
        v5 = ct.CDLL(os.path.abspath(old)).ao_night_v5
        v5.argtypes, v5.restype = helper.argtypes, helper.restype
    else:
        def v5(*a):
            return helper(*a)
    monkeypatch.setattr(night, "_engine", lambda: v5)
    stats = {}
    options = dict(brightness=.78, uses=[hint()], palette=1., stats=stats)
    assert direct == night.render(*args, **options)
    assert dds == night.bake(*args, lambda: None, **options)
    assert stats == NONE


@pytest.mark.parametrize("rows", [
    [hint(z=-8)], [hint(z=0)], [hint(z=10)], [hint(x=32)], [hint(angle=45)],
    [hint(width=96)], [hint(width=10)], [hint(height=9)], [hint(height=90)],
    [hint(confidence=.79)], [hint(), hint(kind=3, ident=1)],
    [hint(), hint(x=1, kind=5, ident=1)],
    [hint(confidence=.90), hint(confidence=.84, kind=5, ident=1)],
    [hint(), hint(z=-8, kind=3, ident=1)],  # Shared wall, even with opposite winding.
    [hint(ident=i+1, confidence=.7 if i else 1) for i in range(128)],  # Crowded local bin.
])
def test_wrong_neighbour_or_conflict_is_byte_identical_to_generic(rows):
    args = model()
    stats = {}
    expected = night.render(*args)
    assert night.render(*args, uses=rows, stats=stats) == expected
    assert night.render(*args, uses=rows[::-1], stats=stats) == expected
    assert stats == NONE


def test_rotated_wall_missing_height_and_bounded_neighbourhood():
    # Rotate around the footprint centre in the east/south plane.
    angle = 31.
    c, s = np.cos(np.radians(angle)), np.sin(np.radians(angle))
    points = WALL.copy()
    points[:, [0, 2]] = (points[:, [0, 2]]-[0, 8]) @ [[c, s], [-s, c]] + [17, -23]
    args = model(points)
    row = hint(17, -23, angle=angle, height=0, confidence=.9, ident=16777215)
    stats = {}
    expected = night.render(*args, uses=[row])
    assert expected != night.render(*args)
    neighbours = [hint(17, -23, angle=angle, confidence=.54)]
    neighbours.extend(hint(x=170, ident=i+1) for i in range(126))
    assert expected == night.render(*args, uses=neighbours+[row], stats=stats)
    assert stats == dict(matched_walls=1, matched_buildings=1, matched_ids=(16777215,), matched_kinds=(4,))
    assert night.render(*args, uses=[hint(17, -23, angle=-angle)]) == night.render(*args)


def test_counts_distinct_sides_and_sorted_ids_without_shared_state():
    # Two inward facing, parallel sides and one neighbouring frontage.
    xyz = np.vstack((WALL, WALL+[0, 0, 16], WALL+[60, 0, 0]))
    uv = np.vstack([(UV+[i, 0])/[3, 1] for i in range(3)])
    faces = np.vstack((FACES, FACES[:, ::-1]+4, FACES+8))
    rows = [hint(), hint(60, kind=3, ident=17)]
    args = model(xyz, uv, faces)

    def run(reverse):
        stats = {}
        result = night.render(*args, uses=rows[::-1] if reverse else rows, stats=stats)
        return result, stats

    expected, stats = run(False)
    assert stats == dict(matched_walls=3, matched_buildings=2, matched_ids=(17, 253), matched_kinds=(3, 4))
    assert expected == night.render(*model(xyz, uv, faces[::-1]), uses=rows)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(item == (expected, stats) for item in pool.map(run, [True, False, True, False]))


def test_clipped_wall_and_stable_groups_through_subdivision_and_uv_repack():
    base = geo.Cell.at(0, 0)
    child = geo.Cell(base.row*16+8, base.col*16+8, 20)
    east, north = geo.axes(base.lat)
    masks = []
    for level in range(16, 21):
        cell = child.parent(level)
        x, z = (child.lon-cell.lon)*east, (cell.lat-child.lat)*north
        terrain = scenery.Terrain((0.,)*225, place=cell.place)
        args = model(WALL+[x, 0, z], cell=cell, terrain=terrain)
        stats = {}
        lit = night.render(*args, uses=[hint(x, z+8)], stats=stats)
        assert stats["matched_walls"] == 1
        # Ignore the generic stone wash below 8 m and local tint/intensity.
        masks.append(pixels(lit)[:-44].max(2) > 0)
    assert masks[0].any() and all(np.array_equal(masks[0], m) for m in masks[1:])
    mirrored = model(uv=UV*[-1, 1]+[1, 0])
    assert np.array_equal(pixels(night.render(*mirrored, uses=[hint()]))[:, ::-1],
                          pixels(night.render(*model(), uses=[hint()])))
    # Only a short middle section of a long exterior wall is in the child.
    row = hint(x=40, width=128)
    night.render(*model(cell=child), uses=[row], stats=stats)
    assert stats["matched_walls"] == 1
    night.render(*model(), uses=[row], stats=stats)
    assert stats == NONE


def test_static_use_profiles_keep_retail_on_the_ground_and_industry_sparse():
    args = model(WALL*[5, 1, 1])
    rates = {}
    for kind in range(1, 11):
        panels = [pixels(night.render(*args, uses=[hint(width=160, kind=kind, ident=i)]))
                  for i in (1, 4, 100, 16777215)]
        lit = np.stack(panels).max(3) > 35
        rates[kind] = lit.mean()
        if kind in (6, 10):
            assert lit[:, -15:].mean() > 1.25*lit[:, :-15].mean()
    assert rates[5] > rates[3] and rates[4] > rates[2] > rates[1]
    assert min(rates[1], rates[3]) > max(rates[k] for k in (7, 8, 9))


@pytest.mark.parametrize("uses", [(), (hint(),)])
def test_palette_direction_and_luminance_with_and_without_uses(uses):
    args = model()
    values = []
    for palette in (-1., 0., 1.):
        lit = night.render(*args, uses=uses, palette=palette)
        rgb = pixels(lit).astype(float)
        with Image.open(BytesIO(bc1.night_dds(*lit))) as image:
            decoded = np.asarray(image.convert("RGB"), float)
        values.append([rgb, decoded])
    for cool, neutral, warm in zip(*values):
        assert cool[:, :, 0].mean() < neutral[:, :, 0].mean() < warm[:, :, 0].mean()
        assert cool[:, :, 2].mean() > neutral[:, :, 2].mean() > warm[:, :, 2].mean()
        energy = np.mean(np.stack([cool, neutral, warm])**2 @ [.2126, .7152, .0722], axis=(1, 2))
        np.testing.assert_allclose(energy, energy[1], rtol=.025)


def test_roofs_water_trees_cuts_and_conflicting_uvs_veto_usage():
    roof = WALL[:, [0, 2, 1]].copy()
    roof[:, 1] = 26
    cases = [model(roof), model(WALL*[1, .02, 1]), model(colour=(28, 105, 35)),
             model(colour=(70, 87, 92)), model(terrain=scenery.Terrain((0.,)*9, 511)),
             model(faces=FACES[:1]), model(faces=FACES[:, ::-1])]
    for other in (roof, WALL+[0, 0, 40]):
        for order in (1, -1):
            cases.append(model(np.vstack((WALL, other)), np.vstack((UV, UV)),
                               np.vstack((FACES, FACES+4))[::order]))
    for args in cases:
        stats = {}
        assert night.render(*args, uses=[hint()], stats=stats) == night.render(*args)
        assert stats == NONE


@pytest.mark.parametrize("kind", [1, 2, 3, 5, 6, 7, 8])
def test_landmark_materials_keep_their_own_treatment(monkeypatch, kind):
    data = np.array([[0, 75 if kind == 6 else 0, kind, night.RADII[kind], 1]], "f4")
    monkeypatch.setattr(night, "landmarks", lambda c: data)
    args = model()
    stats = {}
    assert night.render(*args, uses=[hint()], palette=1, stats=stats) == night.render(*args)
    assert night.render(*args, palette=-1) == night.render(*args)
    assert stats == NONE


@pytest.mark.parametrize("bad", [
    None, "1", [hint()[:-1]], [list(hint())], [hint(), hint()], [hint()]*129,
    [hint(x=float("nan"))], [hint(angle=float("inf"))], [hint(width=0)], [hint(depth=-2)],
    [hint(height=-1)], [hint(kind=0)], [hint(kind=11)], [hint(kind=True)],
    [hint(confidence=1.00000001)], [hint(ident=0)], [hint(ident=7.5)], [hint(ident=1 << 24)],
])
def test_reject_malformed_use_before_cast(bad):
    with pytest.raises(ValueError, match="uses"):
        night.render(*model(), uses=bad)


def test_bake_drops_only_invalid_layers_and_honours_cancellation(monkeypatch):
    args = model()
    stats = {}
    options = dict(uses=[hint()], brightness=.55, stats=stats)
    for invalid in (-1.00000001, 1.00000001, float("nan"), True):
        with pytest.raises(ValueError, match="palette"):
            night.render(*args, palette=invalid)
    expected = night.bake(*args, lambda: None, **options)
    assert night.bake(*args, lambda: None, **options, palette=2) == expected
    assert stats["matched_walls"] == 1
    invalid = dict(uses=[hint(ident=0)], brightness=.55, palette=-1, stats=stats)
    assert night.bake(*args, lambda: None, **invalid) == night.bake(
        *args, lambda: None, brightness=.55, palette=-1)
    assert stats == NONE
    assert night.bake(*args, lambda: None, brightness=float("nan"), uses=[hint()]) == night.bake(
        *args, lambda: None, uses=[hint()])
    calls = []

    def stop():
        calls.append(1)
        if len(calls) == 2:
            raise OSError("cancelled")

    with pytest.raises(OSError, match="cancelled"):
        night.bake(*args, stop, **options)
    monkeypatch.setattr(night, "_engine", lambda: None)
    assert night.bake(*args, lambda: None, **options) == b""
    assert stats == NONE


def test_native_row_and_result_bounds_are_independent_of_python(monkeypatch, helper):
    rows = np.asarray([hint(), hint(x=150, ident=2)], "f4")
    output = (ct.c_ubyte * 4)(97, 97, 97, 97)
    ptr = ct.byref(output, 1)

    def probe(*base):
        fn = helper.with_usage
        for count, palette, result, size in [
            (-1, 0, None, 0), (129, 0, None, 0), (2, float("nan"), None, 0),
            (2, -2, None, 0), (2, 0, ptr, 1), (2, 0, ptr, 129), (2, 0, None, 2),
        ]:
            assert fn(*base, rows.ctypes.data, count, palette, result, size) == -1
        assert fn(*base, None, 1, 0, ptr, 2) == -1
        for field, value in enumerate([float("inf"), 5000, 0, -2, float("nan"), -1, 3.5, 2, 2]):
            bad = rows.copy()
            bad[0, field] = value
            assert fn(*base, bad.ctypes.data, 2, 0, ptr, 2) == -1
        assert tuple(output) == (97, 97, 97, 97)
        return fn(*base, rows.ctypes.data, 2, 0, ptr, 2)

    monkeypatch.setattr(night, "_engine", lambda: probe)
    assert night.render(*model())
    assert tuple(output) == (97, 1, 0, 97)


def test_extra_path_has_the_same_uv_budget():
    with pytest.raises(ValueError, match="excessive"):
        night.render(*model(faces=np.tile(FACES, (70, 1))), uses=[hint()], palette=-1)


def test_airport_cut_precedes_matching_and_synthetic_keeps_day_only(monkeypatch):
    import shapely
    from autoortho.photogrammetry.elevation import LEVEL
    from autoortho.photogrammetry.rocktree import Piece

    jpeg = BytesIO()
    model()[-1].save(jpeg, "JPEG")
    # Source winding is reversed by the OBJ8 exporter. Only the far wall
    # survives the airport mask, and the near hint cannot claim it.
    parts = [Piece(WALL+[x, 0., 0.], UV, FACES[:, ::-1], jpeg.getvalue(), level=16)
             for x in (0., 110.)]
    protected = shapely.box(-25, -25, 25, 25)
    args = CELL, parts, FLAT, 512, protected
    profile = scenery.Profile(prior=LEVEL)
    baseline = scenery.convert(*args, profile=profile, lighting=True)
    bake = night.bake
    stats = {}

    def offline(*inputs, **kwargs):
        assert np.min(inputs[3][:, 0]) > 90
        return bake(*inputs, **kwargs, uses=[hint(), hint(x=110, ident=7)], stats=stats)

    monkeypatch.setattr(night, "bake", offline)
    candidate = scenery.convert(*args, profile=profile, lighting=True)
    assert stats["matched_ids"] == (7,)
    assert candidate.obj == baseline.obj and candidate.dds == baseline.dds
    assert candidate.lit != baseline.lit and len(candidate.lit) == len(baseline.lit)
    stats.clear()
    synthetic = scenery.convert(*args, synthetic=True, lighting=True)
    assert not stats and not synthetic.lit
    assert synthetic == scenery.convert(*args, synthetic=True, lighting=False)
