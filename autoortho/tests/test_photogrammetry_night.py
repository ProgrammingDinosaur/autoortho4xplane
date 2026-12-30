"""The lighting model stays offline, optional and within the ordinary mesh budgets."""
from dataclasses import replace
from io import BytesIO
import os

import numpy as np
from PIL import Image
import pytest

from autoortho.photogrammetry import bc1, geo, night, scenery, store
from autoortho.photogrammetry.elevation import LEVEL
from autoortho.photogrammetry.obj8 import obj8
from autoortho.photogrammetry.protocol import State
from autoortho.photogrammetry.rocktree import Piece
from tools.photogrammetry import build_night_landmarks as hints
from tools.photogrammetry.simulator import mesh


CELL = geo.Cell.at(19.4326, -99.095)
FLAT = scenery.Terrain((0.,)*225)
WALL = np.array([[-15, 0, 0], [15, 0, 0], [15, 45, 0], [-15, 45, 0]], dtype="f4")
UV = np.array([[.02, .02], [.98, .02], [.98, .98], [.02, .98]], dtype="f4")
FACES = np.array([[0, 1, 2], [0, 2, 3]], dtype="i4")
BLUE = (74, 82, 112)
native = pytest.mark.skipif(not night.available(), reason="Build the light helper")


def image(colour=BLUE, size=512):
    return Image.new("RGB", (size, size), colour)


def render(points=WALL, uv=UV, faces=FACES, terrain=FLAT, colour=BLUE,
           brightness=1., size=512, cell=CELL):
    result = night.render(cell, terrain, 0, points, uv, faces, image(colour, size),
                          brightness=brightness)
    if result:
        side, buf = result
        return np.frombuffer(buf, "u1", 4*side*side).reshape(side, side, 4)[:, :, :3]


def convert(enabled=True):
    buf = BytesIO()
    image().save(buf, "JPEG")
    piece = Piece(WALL.copy(), UV, FACES, buf.getvalue(), level=16)
    return scenery.convert(CELL, [piece], FLAT, 512,
                           profile=scenery.Profile(prior=LEVEL), lighting=enabled)


def put(s, result, check=lambda: None):
    return s.write(CELL, CELL.ident, 16, result, "apt_rev", {"grid": [0]*9}, check)


@pytest.fixture
def workspace(tmp_path):
    with store.Store(tmp_path, 8 << 20, free_space=0) as s:
        s.reconcile(State(0, 1, 1, {}, {}, {}))
        yield s


def test_native_build_includes_worker_helper():
    if os.environ.get("AO_TEST_PHOTO_PLUGIN"):
        from autoortho.photogrammetry import native
        assert night.available()
        assert native.engine() is not None


@pytest.mark.parametrize("lat,lon,kind", [
    (19.43530, -99.14140, 1), (19.43389, -99.14060, 2),
    (19.42056, -99.18190, 1), (19.39460, -99.17412, 2),
    (40.74840, -73.98570, 2), (-33.85678, 151.21530, 1),
    (25.19720, 55.27440, 2), (25.03361, 121.56472, 2),
    (20.59550, -100.37412, 9), (-22.95192, -43.21048, 7),
    (36.8000, 10.17889, 1), (-36.82944, 174.74638, 4),
    (19.33193, -99.19211, 6),
])
def test_worldwide_points_near_the_actual_building(lat, lon, kind):
    cell = geo.Cell.at(lat, lon)
    east, north = geo.axes(cell.lat)
    x, z = (lon-cell.lon)*east, (cell.lat-lat)*north
    local = night.landmarks(cell)
    assert len(local) <= night.MAX_MARKERS
    assert any(k == kind and np.hypot(x-u, z-v) <= r for u, v, k, r, rank in local)
    assert night.intensity(cell) > .60


def test_brightness_is_continuous_at_map_edges_and_resists_corruption():
    data = (night._data()/night.INDEX).read_bytes()
    index = night.Brightness(data)
    assert index.sample(0, -130) < .2
    for lat in (-90, -45, 0, 60, 90):
        assert 0 <= index.sample(lat, 180) == index.sample(lat, -180) <= 1
    assert index.sample(30, 179.999999) == pytest.approx(index.sample(30, -180.000001), abs=1e-6)
    for corrupt in (data[:20], data[:-1], data[:-1]+bytes([data[-1]^1])):
        with pytest.raises(ValueError):
            night.Brightness(corrupt)


def test_point_index_merges_duplicates_and_drops_conflicting_locations():
    points = [("Q1", (120, 430), (3, 50)), ("Q2", (120, 430), (1, 30)),
              ("Q3", (130, 430), (1, 80)), ("Q3", (125, 429), (1, 80))]
    packed = hints.pack(points)
    assert hints.pack(reversed(points)) == packed
    assert night._decode_markers(packed).tolist() == [(120, 430, 1, 30)]
    for invalid in (packed+b"x", packed[:9], hints.pack([("Q1", (0, 0), (1, 30))])[:-1]+b"\0"):
        with pytest.raises(ValueError):
            night._decode_markers(invalid)


def test_landmark_halo_crosses_date_line_and_limits_dense_districts(monkeypatch):
    cell = geo.Cell.at(0, -180)
    items = [(str(i), (round(cell.lat*1e5), 18_000_000-i), (1, 100)) for i in range(60)]
    rows = night._decode_markers(hints.pack(items))
    monkeypatch.setattr(night, "_markers", lambda: rows)
    found = night.landmarks(cell)
    assert found.shape == (night.MAX_MARKERS, 5)
    assert np.all(found[:, 0] < 0) and np.all(found[:, 0] > -cell.size[0]*.5-86)


def test_optional_indexes_missing_or_unreadable_use_local_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(night, "_data", lambda: tmp_path)
    (tmp_path/night.LANDMARKS).write_bytes(b"partial")
    night._markers.cache_clear()
    night._index.cache_clear()
    try:
        assert night.intensity(CELL) == .45
        assert night.landmarks(CELL).shape == (0, 5)
    finally:
        night._markers.cache_clear()
        night._index.cache_clear()


@pytest.mark.parametrize("size", [512, 1024, 2048])
def test_all_valid_atlases_account_for_the_mips_and_both_headers(size):
    day = bc1.byte_count(size)
    for lit in bc1.LIT_SIZES[day]:
        assert day+lit < 4 << 20
        assert scenery.BC1_SIDES[day+lit] == scenery.BC1_SIDES[day] == size
        assert bc1.LIGHT_SIDES[lit] in (size//4, size//2)
        assert lit <= day/4+128


@native
def test_lighting_repeatable_without_a_marker_or_camera(monkeypatch):
    monkeypatch.setattr(night, "landmarks", lambda c: np.empty((0, 5), "f4"))
    a = render()
    assert a.shape == (128, 128, 3)
    assert a.tobytes() == render().tobytes() == render(faces=FACES[::-1]).tobytes()
    assert a.tobytes() == render(terrain=scenery.Terrain((0.,)*9)).tobytes()
    assert .001 < np.mean(np.asarray(a) > 75) < .28
    dark = render(brightness=0)
    assert dark is None or np.mean(dark) < .25*np.mean(a)


@native
def test_matched_landmark_gets_more_texels_only_when_the_wall_exists(monkeypatch):
    monkeypatch.setattr(night, "landmarks", lambda c: np.array([[0, 0, 2, 113, 1]], "f4"))
    assert render(size=1024).shape == (512, 512, 3)
    assert render(size=512).shape == (128, 128, 3)
    assert render(size=1024, cell=CELL.parent(15)).shape == (256, 256, 3)
    assert render(size=1024, colour=(15, 100, 35)) is None


@native
@pytest.mark.parametrize("level", [15, 14])
def test_distant_blobs_glow_but_not_their_flat_roofs_trees_or_water(monkeypatch, level):
    """The far town used to be black: no wall there is as steep or as large as a facade."""
    monkeypatch.setattr(night, "landmarks", lambda c: np.empty((0, 5), "f4"))
    far = CELL.parent(level)
    blob = WALL.copy()
    blob[2:, 1], blob[2:, 2] = 14, 30   # A slanted heap, 14 m high.
    glow = render(points=blob, cell=far)
    assert glow is not None and 4 < glow.mean() < 100 and glow.max() <= 150
    assert np.count_nonzero(glow.max(axis=2)) > .3*glow.shape[0]**2
    flat = blob.copy()
    flat[:, 1] = 12
    for other in (dict(points=flat), dict(points=blob, colour=(32, 70, 45)), dict(points=blob*[1, .05, 1]),
                  dict(points=blob, terrain=scenery.Terrain((0.,)*225, (1 << 225)-1))):
        assert render(cell=far, **other) is None


@native
def test_dark_ground_water_greenery_and_shared_roof_charts():
    roof = WALL[:, [0, 2, 1]].copy()
    roof[:, 1] = 25
    assert render(points=roof) is None
    assert render(points=WALL*.01) is None
    assert render(colour=(32, 70, 45)) is None
    assert render(terrain=scenery.Terrain((0.,)*225, (1 << 225)-1)) is None
    assert render(terrain=scenery.Terrain((48.,)*225)) is None
    for faces in (np.vstack((FACES, FACES+4)), np.vstack((FACES+4, FACES))):
        assert render(points=np.vstack((WALL, roof)), uv=np.vstack((UV, UV)), faces=faces) is None


@native
def test_vertices_indices_dimensions_and_native_budget_are_checked():
    for kw in [dict(points=WALL[:, :2]), dict(uv=UV*1.2), dict(uv=UV[:-1]),
               dict(points=np.full_like(WALL, np.nan)), dict(faces=FACES-1),
               dict(faces=FACES+1), dict(faces=FACES[:, :2]), dict(size=64),
               dict(brightness=float("nan")), dict(faces=np.tile(FACES, (70, 1)))]:
        with pytest.raises(ValueError):
            render(**kw)


@native
def test_old_day_geometry_is_bit_identical_and_no_foreign_material_paths_are_accepted():
    day, lit = convert(False), convert()
    assert lit.lit and not day.lit
    assert day.dds == lit.dds
    assert lit.obj.replace(night.DIRECTIVE, b"") == day.obj
    assert night.illuminate(day.obj, lit.lit) == lit.obj
    assert lit.obj.count(night.DIRECTIVE) == 1
    for old, new in zip(obj8(day.obj, 2), obj8(lit.obj, 2)):
        np.testing.assert_array_equal(old, new)
    for bad in (night.DIRECTIVE*2, b"TEXTURE_LIT ../secret.dds\n", b"TEXTURE_LIT path.dds\n"):
        with pytest.raises(ValueError):
            obj8(lit.obj.replace(night.DIRECTIVE, bad), 2)


def test_unavailable_helper_and_failed_optional_encoding_do_not_block_daylight(monkeypatch):
    expected = convert(False)
    with monkeypatch.context() as local:
        local.setattr(night, "_engine", lambda: None)
        assert convert() == expected

    def fail(*args, **kwargs):
        raise MemoryError

    monkeypatch.setattr(night, "available", lambda: True)
    monkeypatch.setattr(night, "render", fail)
    assert convert() == expected
    monkeypatch.setattr(night, "render", lambda *args, **kw: (128, bytearray(bc1.rgba_bytes(128))))
    monkeypatch.setattr(night, "night_dds", fail)
    assert convert() == expected


def test_cancellation_is_never_interpreted_as_optional_texture_failure(monkeypatch):
    calls = []

    def interrupt():
        calls.append(1)
        if len(calls) == 2:
            raise OSError("cancelled")

    monkeypatch.setattr(night, "render", lambda *args, **kw: (128, bytearray(bc1.rgba_bytes(128))))
    with pytest.raises(OSError, match="cancelled"):
        night.bake(CELL, FLAT, 0, WALL, UV, FACES, image(), interrupt)


@native
def test_mip_chain_preserves_sparse_energy(monkeypatch):
    side, buf = night.render(CELL, FLAT, 0, WALL, UV, FACES, image(), brightness=1)
    lit = bc1.night_dds(side, buf)
    assert len(lit) == bc1.byte_count(128)
    chain = mesh.mips(lit, emissive=True)
    assert [level[0] for level in chain] == [128, 64, 32, 16, 8, 4, 2, 1]
    energies = []
    for n, *_ in chain:
        start = bc1.rgba_bytes(side)-bc1.rgba_bytes(n)
        level = np.frombuffer(buf, "u1", 4*n*n, start).reshape(-1, 4)
        assert (level[:, 3] == 255).all()
        energies.append(np.mean(level[:, :3].astype(float)**2)**.5)
    assert min(energies) > 5 and max(energies)-min(energies) < 2
    with pytest.raises(ValueError):
        mesh.mips(lit[:-8], emissive=True)
    monkeypatch.setattr(bc1, "_encoder", lambda: None)
    assert mesh.mips(bc1.night_dds(side, buf), emissive=True) == chain
    with pytest.raises(ValueError):
        bc1.night_dds(128, buf[:100])


@native
def test_sharing_day_level_preserves_bits_and_checks_the_source():
    rgba = []
    day = bc1.dds_bc1(image(), rgba_out=rgba)
    assert day == bc1.dds_bc1(image())
    args = (CELL, FLAT, 0, WALL, UV, FACES, image())
    assert night.render(*args, rgba=rgba[0] if rgba else None) == night.render(*args)
    with pytest.raises(ValueError, match="stride"):
        night.render(*args, rgba=b"truncated")


@native
def test_immutable_workspace_tracks_day_and_light_versions_and_combined_cost(workspace):
    s = workspace
    plain, lit = convert(False), convert()
    a, b = put(s, plain), put(s, lit)
    assert put(s, lit).asset == b.asset != a.asset
    assert s.verify(a.asset) and s.verify(b.asset)
    assert a.texture == len(plain.dds)
    assert b.texture == a.texture+len(lit.lit)
    for row, files in ((a, store.FILES), (b, store.LIT_FILES)):
        assert {p.name for p in s.folder(row.asset).iterdir()} == set(files)
        model = mesh.read_asset(s.tiles, row.asset.hex())
        assert model.meta["texture"] == row.texture
        assert model.meta["night_bytes"] == len(model.lit) == row.texture-len(plain.dds)
        assert model.meta["triangles"] == lit.triangles
    assert not s.reserved
    s.release(b.asset)
    s.trim(all_unused=True)
    assert s.verify(a.asset) and not s.folder(b.asset).exists()


@native
@pytest.mark.parametrize("owned", [False, True])
def test_restart_keeps_only_live_day_models_and_never_edits_them(tmp_path, owned):
    with store.Store(tmp_path, 8 << 20, free_space=0) as first:
        first.reconcile(State(0, 1, 1, {}, {}, {}))
        original = put(first, convert(False))
        old = first.folder(original.asset)
        before = {p.name: p.read_bytes() for p in old.iterdir()}

    with store.Store(tmp_path, 8 << 20, free_space=0) as fresh:
        active = {CELL.ident: original.asset} if owned else {}
        fresh.reconcile(State(0, 1, 2, active, {}, {}))
        assert (original.asset in fresh.retired) is not owned
        assert (fresh.protect(original.asset) == original) is owned
        if owned:
            fresh.release(original.asset)
        current = put(fresh, convert())
        assert current.asset != original.asset and fresh.verify(current.asset)
        assert {p.name: p.read_bytes() for p in old.iterdir()} == before
        fresh.trim()
        assert old.exists() is owned
        assert fresh.verify(current.asset)


@native
def test_reopen_and_detect_missing_truncated_or_changed_night_map(tmp_path):
    with store.Store(tmp_path, 8 << 20, free_space=0) as s:
        s.reconcile(State(0, 1, 1, {}, {}, {}))
        row = put(s, convert())
    with store.Store(tmp_path, 8 << 20, free_space=0) as s:
        s.reconcile(State(0, 1, 2, {CELL.ident: row.asset}, {}, {}))
        assert s.verify(row.asset)
        file = s.folder(row.asset)/bc1.LIT_FILE
        blob = file.read_bytes()
        for damaged in (blob[:-1]+bytes([blob[-1]^1]), blob[:-4], None):
            if damaged is None:
                file.unlink()
            else:
                file.write_bytes(damaged)
            assert not s.verify(row.asset)
            with pytest.raises(ValueError):
                mesh.read_asset(s.tiles, row.asset.hex())


@native
def test_refuse_inconsistent_material_or_cancelled_staging(workspace):
    s = workspace
    lit = convert()
    for invalid in [replace(lit, lit=b""), replace(lit, lit=lit.lit[:-1]),
                    replace(lit, obj=convert(False).obj)]:
        with pytest.raises(ValueError):
            put(s, invalid)

    def cancel():
        if next(s.tiles.glob(".work-*/"+bc1.LIT_FILE), None):
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        put(s, lit, cancel)
    assert not s.records and not s.reserved and not list(s.tiles.iterdir())


@native
def test_budget_refusal_retries_only_the_day_material(workspace, monkeypatch):
    s = workspace
    normal = s.reserve
    calls = []

    def limited(n, **kw):
        calls.append(n)
        if len(calls) == 1:
            raise store.Full
        normal(n, **kw)

    monkeypatch.setattr(s, "reserve", limited)
    lit = convert()
    row = put(s, lit)
    assert len(calls) == 2 and calls[0] > calls[1]
    assert s.verify(row.asset) and not s.reserved
    assert lit.lit and row.texture == len(lit.dds) and row == put(s, convert(False))
    assert not mesh.read_asset(s.tiles, row.asset.hex()).lit


def test_aqueduct_sources_include_regional_sites_and_reject_mismatched_types():
    row = {name: {"value": value} for name, value in dict(
        item="http://www.wikidata.org/entity/Q123", type="http://www.wikidata.org/entity/Q474",
        coord="Point(-99.025 19.125)", links="2").items()}
    assert list(hints.parse("aqueducts", [row])) == [("Q123", (1912500, -9902500), (9, 2))]
    with pytest.raises(ValueError):
        list(hints.parse("tower", [row]))
    with pytest.raises(ValueError):
        hints.pack([("Q1", (1, 2), (len(night.RADII), 10))])


def mark(monkeypatch, *rows):
    data = np.asarray(rows, "f4").reshape(-1, 5)
    monkeypatch.setattr(night, "landmarks", lambda cell: data)


def panel(points, uv, faces, corners, rect, reverse=False):
    k = len(points)
    points.extend(corners)
    left, low, right, high = rect
    uv.extend(((left, low), (right, low), (right, high), (left, high)))
    faces.extend(k+(FACES[:, ::-1] if reverse else FACES))


def viaduct(*, length=180, solid=False, one_sided=False):
    data = [], [], []
    for j in range(length//2):
        x = 2*j-length/2
        for bottom, top in ((0, 6), (6, 12), (12, 17), (17, 21), (21, 24)):
            if top <= 17 and not solid and abs(x+1-round((x+1)/18)*18) > 2:
                continue
            for back, z in enumerate((-.8,) if one_sided else (-.8, .8)):
                v = .03+.5*back
                panel(*data, [(x, bottom, z), (x+2, bottom, z), (x+2, top, z), (x, top, z)],
                      (.5+x*.95/length, v+bottom*.018, .5+(x+2)*.95/length, v+top*.018), back)
    return data


@native
def test_aqueduct_requires_paired_stone_faces_open_space_and_a_matching_axis(monkeypatch):
    arches = viaduct()
    mark(monkeypatch)
    day = render(*arches, size=1024)
    assert day.shape[:2] == (256, 256)
    mark(monkeypatch, (0, 0, 9, 1000, .7))
    lit = render(*arches, size=1024)
    assert lit.shape[:2] == (512, 512) and lit.mean() > 2*day.mean()
    # The middle pier lights up. At the same height between piers the
    # unused UVs are black, even after the one-pixel chart padding.
    assert lit[400, 256, 0] > 80 and not lit[400, 280].any()
    for data in (viaduct(solid=True), viaduct(one_sided=True)):
        assert render(*data, size=1024).shape[:2] == (256, 256)
    mark(monkeypatch, (0, 205, 9, 1000, 1))
    assert np.array_equal(render(*arches, size=1024), day)


@native
def test_aqueduct_retains_the_colour_of_the_stone_and_lights_the_inside(monkeypatch):
    mark(monkeypatch, (0, 0, 9, 1000, 1.))
    arches = viaduct()
    pale = render(*arches, size=1024, colour=(165, 165, 165))
    rose = render(*arches, size=1024, colour=(181, 162, 155))
    # Compare the same pier on equally bright stone. The lamp should
    # not colour pale stone as strongly as warm masonry.
    rp, gp, bp = map(int, pale[400, 256])
    rr, gr, br = map(int, rose[400, 256])
    assert 0 < bp < gp < rp and 0 < br < gr < rr
    assert gr/rr < gp/rp-.12 and br/rr < bp/rp-.12

    def underside(y, *, roof=False):
        mesh = viaduct()
        panel(*mesh, [(7, y, .6), (11, y, .6), (11, y, -.6), (7, y, -.6)],
              (.46, .48, .54, .52), reverse=roof)
        return render(*mesh, size=1024, colour=(160, 155, 150))[256, 256]

    assert underside(20)[0] > 120
    assert not underside(20, roof=True).any()
    assert not underside(24).any()
    assert not underside(6).any()


@native
def test_worker_lights_the_same_face_winding_as_the_saved_model(monkeypatch):
    captured = []

    def watch(cell, terrain, altitude, vertices, uv, indices, image, check, **kwargs):
        captured.append(indices.copy())
        return b""

    monkeypatch.setattr(night, "bake", watch)
    asset = convert()
    _, indices = obj8(asset.obj, asset.triangles)
    np.testing.assert_array_equal(captured[0], indices.reshape(-1, 3))


@native
def test_split_pier_is_lit_only_with_arch_openings_on_both_sides(monkeypatch):
    mark(monkeypatch, (0, 0, 9, 1000, .8))
    cell = geo.Cell(16*CELL.row, 16*CELL.col, 20)
    area = scenery.Terrain((0.,)*225, 0, cell.place)
    for solid, side in ((False, 512), (True, 256)):
        lit = render(*viaduct(length=32, solid=solid), size=1024, terrain=area, cell=cell)
        assert lit.shape[:2] == (side, side)


@native
def test_short_arcade_at_a_tile_corner_needs_two_openings_and_a_close_marker(monkeypatch):
    cell = geo.Cell(16*CELL.row, 16*CELL.col, 20)
    area = scenery.Terrain((0.,)*225, 0, cell.place)

    def side(data, x=22, z=8):
        mark(monkeypatch, (x, z, 9, 1000, .8))
        result = render(*data, size=1024, terrain=area, cell=cell)
        return result.shape[0]

    fragment = viaduct(length=16)
    assert side(fragment) == 512
    assert side(viaduct(length=16, solid=True)) == 256
    assert side(viaduct(length=16, one_sided=True)) == 256
    assert side(fragment, x=145) == 256
    assert side(fragment, z=55) == 256
    # Close off the right opening while retaining the left one.
    wing = viaduct(length=16)
    for back, z in enumerate((-.8, .8)):
        panel(*wing, [(2, 0, z), (8, 0, z), (8, 17, z), (2, 17, z)],
              (.65, .03+.5*back, .975, .33+.5*back), back)
    assert side(wing) == 256


def roadbed(width=20, lift=38, bend=0.):
    data = [], [], []
    n = 36
    for j in range(n):
        x, y = j/n, (j+1)/n

        def edge(t, side):
            return ((t-.5)*320, lift+bend*(1-(2*t-1)**2), side*width/2)

        panel(*data, [edge(x, -1), edge(x, 1), edge(y, 1), edge(y, -1)],
              (.02, .02+.96*x, .98, .02+.96*y))
    return data


@native
def test_bridge_follows_elevated_curved_deck_without_lighting_unmarked_water(monkeypatch):
    water = scenery.Terrain((0.,)*225, (1 << 225)-1)
    deck = roadbed(bend=10)
    mark(monkeypatch)
    assert render(*deck, terrain=water) is None
    mark(monkeypatch, (0, 0, 4, 1450, 1))
    assert render(*roadbed(lift=2), terrain=water) is None
    assert render(*roadbed(width=250), terrain=water) is None
    assert render(*deck, terrain=FLAT) is None
    assert render(terrain=water) is None
    night_map = render(*deck, terrain=water)
    assert night_map[62:66, 4:18, 0].mean() > 85
    assert night_map[:, :18].mean() > 2*night_map[:, 57:69].mean()


@native
def test_green_cast_on_stone_is_distinct_from_foliage_and_steep_cuts(monkeypatch):
    mark(monkeypatch, (0, 0, 7, 32, .98))
    stone = render(colour=(79, 93, 71))
    assert stone is not None and stone[10:70, 50:78, 0].mean() > 55
    assert render(colour=(19, 105, 42)) is None
    mark(monkeypatch)
    steep = scenery.Terrain(tuple(35.*(i-7) for _ in range(15) for i in range(15)))
    assert render(terrain=steep) is None


@native
def test_uninhabited_antarctic_ground_is_dark():
    cell = geo.Cell.at(-87, 20)
    assert night.intensity(cell) < .1 and not len(night.landmarks(cell))
    ice = WALL[:, [0, 2, 1]].copy()
    ice[:, 1] = 4
    assert render(points=ice, cell=cell, colour=(247, 248, 252), brightness=None) is None


@native
def test_tapered_mast_is_detected_without_a_city_hint(monkeypatch):
    mark(monkeypatch)

    def shaft(taper):
        data = [], [], []
        corners = ((-1, -1), (-1, 1), (1, 1), (1, -1))
        for i, (cx, cz) in enumerate(corners):
            dx, dz = corners[(i+1) % 4]
            for j in range(40):
                r = 4.-taper*j/40
                s = 4.-taper*(j+1)/40
                panel(*data, [(cx*r, j*4, cz*r), (dx*r, j*4, dz*r),
                              (dx*s, j*4+4, dz*s), (cx*s, j*4+4, cz*s)],
                      (.25*i, .025*j, .25*(i+1), .025*(j+1)))
        return render(*data, size=1024)

    taper, tower = shaft(3.6), shaft(0.)
    assert taper.shape[:2] == (512, 512)
    assert tower.shape[:2] == (256, 256)
    assert np.median(taper[:180]) > 80 and np.median(tower[:90]) < 20


@native
def test_office_windows_mix_warm_and_cool_groups_without_moving(monkeypatch):
    mark(monkeypatch)
    wall = WALL.copy()
    wall[2:, 1] = 100
    result = render(points=wall, size=1024)
    assert result.shape == (256, 256, 3)
    # One glass material, no changes in the source photograph. Count only
    # resolved panes on the upper floors, away from the ground wash.
    top = result[8:174].astype(int)
    bright = top[:, :, 1] > 90
    warm = bright & (top[:, :, 0] > top[:, :, 2]+35)
    cool = bright & (top[:, :, 2] > top[:, :, 0]+12)
    assert warm.sum() > bright.sum()*.05
    assert cool.sum() > bright.sum()*.20
    np.testing.assert_array_equal(result, render(points=wall, faces=FACES[::-1], size=1024))


@native
def test_wide_flat_top_is_not_an_unmarked_lattice(monkeypatch):
    # At a cut, a narrow office with a setback passes the old taper test.
    # Its roof stays broad, unlike the tip of a lattice mast.
    corners = ((-1, -1), (-1, 1), (1, 1), (1, -1))
    data = [], [], []
    for i, (cx, cz) in enumerate(corners):
        dx, dz = corners[(i+1) % 4]
        for j in range(40):
            w = 5.
            d = 4.-3*j/40
            e = 4.-3*(j+1)/40
            panel(*data, [(cx*w, j*4, cz*d), (dx*w, j*4, dz*d),
                          (dx*w, j*4+4, dz*e), (cx*w, j*4+4, cz*e)],
                  (.25*i, .025*j, .25*(i+1), .025*(j+1)))
    mark(monkeypatch)
    office = render(*data, size=1024, colour=(157, 131, 104))
    assert office.shape == (512, 512, 3)
    assert np.median(office[180:375]) < 20
    assert np.median(office[:80]) > 80
    mark(monkeypatch, (0, 0, 5, 110, 1))
    tower = render(*data, size=1024, colour=(157, 131, 104))
    assert np.median(tower[180:375]) > 80


@native
def test_tower_wash_stops_at_the_roof_but_windows_continue(monkeypatch):
    data = [], [], []
    for i in range(40):
        panel(*data, [(-15, 5*i, 0), (15, 5*i, 0), (15, 5*i+5, 0), (-15, 5*i+5, 0)],
              (.04, i*.018, .96, (i+1)*.018))
    # A flat terrace with a pale, inset machine room and a low parapet.
    panel(*data, [(-15, 200, 0), (15, 200, 0), (15, 200, 20), (-15, 200, 20)],
          (.04, .73, .96, .76))
    panel(*data, [(-7, 200, 7), (7, 200, 7), (7, 212, 7), (-7, 212, 7)],
          (.10, .78, .60, .99))
    panel(*data, [(-15, 200, 0), (15, 200, 0), (15, 202, 0), (-15, 202, 0)],
          (.65, .78, .95, .99))
    mark(monkeypatch)
    windows = render(*data, colour=(149, 155, 162))
    mark(monkeypatch, (0, 0, 2, 124, 1))
    lit = render(*data, colour=(149, 155, 162))
    assert np.median(lit[2:27, 15:75]) < 10
    assert np.median(lit[2:27, 85:120]) < 10
    assert windows[2:27, 15:75].max() > 50
    np.testing.assert_array_equal(lit[2:27], windows[2:27])


@native
def test_tall_landmark_spire_above_terrace_keeps_its_wash(monkeypatch):
    mark(monkeypatch, (0, 0, 2, 124, 1))
    data = [], [], []
    for i in range(30):
        panel(*data, [(-12, 5*i, 0), (12, 5*i, 0), (12, 5*i+5, 0), (-12, 5*i+5, 0)],
              (.04, i*.021, .96, (i+1)*.021))
    panel(*data, [(-12, 150, 0), (12, 150, 0), (12, 150, 20), (-12, 150, 20)],
          (.04, .65, .96, .70))
    panel(*data, [(-2, 150, 8), (2, 150, 8), (1, 185, 8), (-1, 185, 8)],
          (.40, .72, .60, .99))
    result = render(*data, colour=(148, 149, 150))
    assert np.median(result[3:28, 55:70]) > 150


def rooftop_mast(half=False, shift=0, base=150):
    data = [], [], []
    for i in range(30):
        y = base*i/30
        panel(*data, [(-15, y, 0), (15, y, 0), (15, y+base/30, 0), (-15, y+base/30, 0)],
              (.04, i*.021, .96, (i+1)*.021))
    panel(*data, [(-15, base, 0), (15, base, 0), (15, base, 20), (-15, base, 20)],
          (.04, .65, .96, .70))
    for x in ([-1] if half else [-1, 1]):
        for i in range(12):
            y = base+i*4
            panel(*data, [(x, y, 8), (x, y, 10), (x, y+4, 10), (x, y+4, 8)],
                  (.10 if x<0 else .55, .72+i*.02, .45 if x<0 else .90, .74+i*.02))
    return [(x+shift, y, z) for x, y, z in data[0]], data[1], data[2]


@native
@pytest.mark.parametrize("half", [False, True])
def test_mast_above_offices_has_points_and_only_a_faint_base(monkeypatch, half):
    def mast(*hints, base=150):
        mark(monkeypatch, *hints)
        pixels = render(*rooftop_mast(half, base=base), colour=(150, 150, 150), size=1024)
        # Sample the same side even when the helper chooses a smaller atlas.
        return pixels[int(.04*len(pixels)):int(.28*len(pixels)), int(.24*len(pixels))].astype(int)

    known = mast((15, 8, 2, 124, 1))
    unknown = mast()
    offset = mast((26, 8, 2, 124, 1))
    assert np.median(offset[-15:, 2]) < 8
    # The wider landmark atlas does not change measured beacon elevations.
    np.testing.assert_array_equal(known[:, 0] > 200, offset[:, 0] > 200)
    if half:
        both = render(*rooftop_mast(), colour=(150, 150, 150), size=1024)
        np.testing.assert_array_equal(both[20:143, 122], offset)
    for strip in known, unknown:
        red = (strip[:, 0] > 140) & (strip[:, 1] < 55)
        assert red[:6].any() and red[10:-10].any() and red.mean() < .25
        assert np.median(strip[5:len(strip)//3, 2]) < 8
    assert 15 < np.median(known[-15:, 2]) < 110
    assert np.median(unknown[-15:, 2]) < 8
    assert mast(base=70)[:, 0].max() < 140
    assert np.median(mast((0, 8, 5, 120, 1))[:, 2]) > 140


@native
@pytest.mark.parametrize("axis", [0, 2])
@pytest.mark.parametrize("hint", [False, True])
@pytest.mark.parametrize("height", [48, 30])
def test_cut_office_corner_keeps_windows_and_has_no_warning_lights(monkeypatch, axis, hint, height):
    # Two narrow returns of a much wider office survive on a podium at
    # the cut. Even a nearby high-rise hint cannot make a flat corner a mast.
    edge = CELL.size[axis // 2] / 2

    def place(x, y, z):
        return (edge+x, y, z) if axis == 0 else (z, y, edge+x)

    x, _, z = place(-6, 0, 9)
    hints = [(x, z, 2, 124, 1)] if hint else []
    mark(monkeypatch, *hints)
    data = [], [], []
    for i in range(30):
        y = i*5
        panel(*data, [place(-30, y, 0), place(0, y, 0),
                      place(0, y+5, 0), place(-30, y+5, 0)],
              (.04, i*.021, .96, (i+1)*.021))
    dy = height/12
    for i in range(12):
        y = 150+i*dy
        for u, (x0, z0), (x1, z1) in ((.10, (0, 7), (-2, 8)), (.55, (-2, 8), (0, 11))):
            panel(*data, [place(x0, y, z0), place(x1, y, z1),
                          place(x1, y+dy, z1), place(x0, y+dy, z0)],
                  (u, .72+i*.02, u+.35, .74+i*.02))
    panel(*data, [place(-30, 150, 0), place(0, 150, 0),
                  place(0, 150, 20), place(-30, 150, 20)], (.04, .65, .96, .70))
    result = render(*data, size=1024)
    # Keep the same cornice. A wider upper floor beyond the cut provides
    # the ordinary wall control, with its own disjoint texture rectangle.
    level = 150+height-17
    panel(*data, [place(-8, level, 7), place(-5, level, 7),
                  place(-5, level, 11), place(-8, level, 11)], (.97, .02, .99, .03))
    control = render(*data, size=1024)
    corner = result[:int(.28*len(result))]
    assert not ((corner[:, :, 0] > 200) & (corner[:, :, 1] < 55)).any()
    assert control[:len(corner)].max() > 90
    np.testing.assert_array_equal(corner, control[:len(corner)])


@native
def test_tapered_mast_on_a_mapped_roof_at_the_cut(monkeypatch):
    # A half mast near the border like Latinoamericana. Keep its tip and
    # uplight only when the high-rise point belongs to this roof.
    edge = -CELL.size[0]/2
    points, uv, faces = rooftop_mast(half=True)
    points = [(edge+max(0, x), y, 9+(z-9)*(1.6-(y-150)/40) if z in (8, 10) else z)
              for x, y, z in points]

    def tip(offset):
        mark(monkeypatch, (edge+offset, 9, 2, 124, 1))
        pixels = render(points, uv, faces, size=1024)
        return pixels[20:140, 122].astype(int)

    known = tip(7)
    assert known[:6, 0].max() > 200
    assert 15 < np.median(known[-12:, 2]) < 110
    distant = tip(32)
    assert not ((distant[:, 0] > 200) & (distant[:, 1] < 55)).any()


@native
def test_short_mapped_aerial_cut_above_its_flared_foot(monkeypatch):
    # The foot flares in the first four metres and the last six metres
    # narrow to a needle. The two measurement bands see the same shaft.
    edge = -CELL.size[0]/2
    points, uv, faces = rooftop_mast(half=True)
    for i, (x, y, z) in enumerate(points):
        if z in (8, 10):
            y = 150+(y-150)*.625
            z = 9+(z-9)*(1.5 if y == 150 else .4 if y > 174 else 1)
        points[i] = (edge+max(0, x), y, z)

    def strip(offset):
        mark(monkeypatch, (edge+offset, 9, 2, 124, 1))
        pixels = render(points, uv, faces, size=1024)
        return pixels[20:143, 122].astype(int)

    near = strip(7)
    red = (near[:, 0] > 200) & (near[:, 1] < 55)
    assert red[:8].any() and red[10:-10].any()
    assert 15 < np.median(near[-12:, 2]) < 110
    far = strip(11)
    assert not ((far[:, 0] > 200) & (far[:, 1] < 55)).any()


@native
def test_aerial_peak_crosses_two_edge_profiles(monkeypatch):
    # A distant wall takes the first profile within 110 m. Neither side
    # alone has six tip faces, but they share a peak and the same shelf.
    edge = -CELL.size[0]/2
    mark(monkeypatch, (edge+7, 0, 2, 160, 1))
    data = [], [], []
    panel(*data, [(edge, 0, -115), (edge+8, 0, -115),
                  (edge+8, 50, -115), (edge, 50, -115)], (.01, .01, .03, .20))
    panel(*data, [(edge, 150, -10), (edge+10, 150, -10),
                  (edge+10, 150, 10), (edge, 150, 10)], (.04, .65, .96, .70))
    for z, u in ((-1, .10), (1, .55)):
        for i in range(30):
            y = i*5
            panel(*data, [(edge, y, z*8), (edge+10, y, z*8),
                          (edge+10, y+5, z*8), (edge, y+5, z*8)],
                  (u, i*.021, u+.35, (i+1)*.021))
        for i in range(6):
            y = 150+i*5
            panel(*data, [(edge, y, z), (edge+1.5, y, z),
                          (edge+1.5, y+5, z), (edge, y+5, z)],
                  (u, .72+i*.04, u+.35, .76+i*.04))
    result = render(*data, size=1024)
    for col in (122, 352):
        tip = result[20:30, col]
        assert ((tip[:, 0] > 200) & (tip[:, 1] < 55)).any()


@native
def test_thin_stepped_return_of_a_cut_mast(monkeypatch):
    # The other side of the same cut has only a strip of roof. Its lower
    # collar broadens above that strip, unlike a flat return of a wall.
    edge = CELL.size[0]/2
    mark(monkeypatch, (edge+6, 9, 2, 124, 1))
    data = [], [], []
    for i in range(12):
        y = 150+i*2
        panel(*data, [(edge-.1, y, 8), (edge-.1, y, 10),
                      (edge-.1, y+2, 10), (edge-.1, y+2, 8)],
              (.10, .72+i*.02, .45, .74+i*.02))
    panel(*data, [(edge-.1, 0, 6), (edge-.1, 0, 7),
                  (edge-.1, 150, 7), (edge-.1, 150, 6)], (.04, 0, .96, .62))
    panel(*data, [(edge-.1, 150, 6), (edge, 150, 6),
                  (edge, 150, 12), (edge-.1, 150, 12)], (.04, .64, .96, .68))

    panel(*data, [(edge-1, 132, 5), (edge, 132, 5),
                  (edge, 132, 8), (edge-1, 132, 8)], (.04, .62, .96, .64))

    def lights():
        strip = render(*data, size=1024)[:, 122]
        tip = strip[20:30]
        red = (tip[:, 0] > 200) & (tip[:, 1] < 55)
        return red.any(), np.median(strip[234:238, 2])

    assert not lights()[0]
    panel(*data, [(edge-1.4, 158, 8), (edge, 158, 8),
                  (edge, 158, 10), (edge-1.4, 158, 10)], (.04, .68, .96, .70))
    red, blue = lights()
    assert red and blue > 150


@native
def test_nearby_roof_edge_is_not_a_clear_aerial(monkeypatch):
    mark(monkeypatch, (0, 8, 2, 124, 1))
    points, uv, faces = rooftop_mast()
    panel(points, uv, faces, [(4, 174, 7), (8, 174, 7), (8, 174, 10), (4, 174, 10)],
          (.06, .66, .35, .69))
    result = render(points, uv, faces, size=1024, colour=(150, 150, 150))
    tip = result[21:29, 122].astype(int)
    assert not ((tip[:, 0] > 140) & (tip[:, 1] < 55)).any()


@native
def test_isolated_tip_above_missing_wall_gets_no_warning_light(monkeypatch):
    mark(monkeypatch, (0, 8, 2, 124, 1))
    points, uv, faces = rooftop_mast()
    # A second building or a missing middle can put two disconnected
    # features in the same height profile.
    faces = [f for f in faces if not 162 <= min(points[i][1] for i in f) < 182]
    result = render(points, uv, faces, size=1024, colour=(150, 150, 150))
    tip = result[21:29, 122].astype(int)
    assert not ((tip[:, 0] > 140) & (tip[:, 1] < 55)).any()


@native
def test_close_observation_tower_does_not_take_the_office_mast(monkeypatch):
    points, uv, faces = rooftop_mast()
    # An even taller observation tower shares the office hint's radius.
    for i in range(48):
        y = i*5
        panel(points, uv, faces, [(19, y, 8), (27, y, 8), (27, y+5, 8), (19, y+5, 8)],
              (.965, i*.02, .995, (i+1)*.02))
    mark(monkeypatch, (23, 8, 5, 120, 1), (0, 8, 2, 124, 1))
    result = render(points, uv, faces, size=1024, colour=(150, 150, 150))
    assert np.median(result[50:400, 502, 2]) > 130
    assert np.median(result[25:70, 123, 2]) < 20
    assert result[20:26, 123, 0].max() > 200


@native
def test_antenna_does_not_consume_the_entire_crown(monkeypatch):
    mark(monkeypatch, (0, 0, 2, 120, 1))
    data = [], [], []
    for i in range(40):
        panel(*data, [(-15, 5*i, 0), (15, 5*i, 0), (15, 5*i+5, 0), (-15, 5*i+5, 0)],
              (.04, i*.021, .96, (i+1)*.021))
    # A thin aerial sixty metres above the office floors.
    panel(*data, [(-.3, 200, 0), (.3, 200, 0), (.3, 260, 0), (-.3, 260, 0)],
          (.3, .88, .33, .98))
    result = render(*data, size=1024, colour=(130, 135, 145))
    assert np.median(result[86:94, 50:455]) > 75
    assert np.median(result[258:300, 50:455]) < 25


def test_arena_roof_search_is_bounded_and_gives_local_points_priority(monkeypatch):
    # Live points may mark the entry rather than the roof. Wrap over 180°.
    cell = geo.Cell.at(23., 179.9999)

    def point(key, x, kind):
        lat, lon = cell.offset(x, 0.)
        return str(key), (round(lat*1e5), round(geo.wrap(lon)*1e5)), (kind, 40)

    edge = cell.size[0]/2
    points = [point(0, edge+350, 6), point(1, edge+740, 6), point(2, edge+350, 1)]
    monkeypatch.setattr(night, "_markers", lambda: night._decode_markers(hints.pack(points)))
    found = night.landmarks(cell)
    assert len(found) == 1 and found[0, 2] == 6
    assert found[0, 0] == pytest.approx(edge+350, abs=2)
    assert found[0, 3] == night.RADII[6]
    points.extend(point(i+10, i*3, 1) for i in range(night.MAX_MARKERS))
    local = night.landmarks(cell)
    assert len(local) == night.MAX_MARKERS and np.all(local[:, 2] == 1)


def photographed_wall(colour, panes, *, height=13, cell=CELL):
    # A facade with windows of known position on a fine grid. The test
    # measures the centres of the panes and the cladding separately.
    yy, xx = np.mgrid[:512, :512]
    grid = (xx % 64 >= 14) & (xx % 64 < 50) & (yy % 128 >= 27) & (yy % 128 < 99)
    pixels = np.empty((512, 512, 3), np.uint8)
    pixels[:] = colour
    if panes:
        pixels[grid] = [64, 69, 95]
    v, u = np.mgrid[:17, :33]
    xyz = np.stack((u-16, v*height/16, u*0), axis=2).reshape(-1, 3)
    uv = np.stack((u/32, v/16), axis=2).reshape(-1, 2)
    f = np.arange(v.size).reshape(v.shape)[:-1, :-1].reshape(-1, 1)
    faces = (f+[0, 1, 33, 1, 34, 33]).reshape(-1, 3)
    result = night.render(cell, FLAT, 0, xyz, uv, faces, Image.fromarray(pixels), brightness=1.)
    if result is None:
        return np.zeros((128, 128)), grid[2::4, 2::4]
    side, buf = result
    assert side == 128
    return np.frombuffer(buf, "u1", 4*side*side).reshape(side, side, 4)[:, :, 0], grid[2::4, 2::4]


@native
@pytest.mark.parametrize("latitude,longitude", [(36., 127.), (-30., 119.), (50., -22.), (0., 179.99)])
def test_unmarked_panes_are_preferred_to_blank_cladding_without_losing_office_glass(
        monkeypatch, latitude, longitude):
    mark(monkeypatch)
    cell = geo.Cell.at(latitude, longitude)
    rooms, grid = photographed_wall((208, 204, 203), True, cell=cell)
    shed, _ = photographed_wall((208, 204, 203), False, cell=cell)
    glass, _ = photographed_wall((87, 108, 139), False, cell=cell)
    assert rooms[grid].mean() > 1.6*rooms[~grid].mean()
    assert rooms[grid].mean() > 3*shed.mean()
    assert (glass > 70).mean() > .05 and (shed > 70).mean() < .01
    assert np.array_equal(glass, photographed_wall((87, 108, 139), False, cell=cell)[0])


@native
def test_disconnected_sloping_sheds_cannot_combine_into_a_venue(monkeypatch):
    mark(monkeypatch, (0, 0, 6, night.RADII[6], 1))
    points, uv, faces = canopy("slope", extent=56)
    first = points-[94, 0, 0]
    second = points+[94, 0, 0]
    second[:, 1] = 104.-second[:, 1]
    assert render(np.vstack((first, second)), np.vstack((uv*[.5, 1], uv*[.5, 1]+[.5, 0])),
                  np.vstack((faces, faces+len(points))), colour=(115, 151, 185)) is None


def canopy(shape="curved", extent=80):
    z, x = np.mgrid[-extent:extent+1:4, -extent:extent+1:4].astype("f4")
    y = 55.-.00135*(x*x+z*z)
    if shape == "flat":
        y.fill(52.)
    elif shape == "slope":
        y = 52.+.135*x
    xyz = np.stack((x, y, z), axis=2).reshape(-1, 3)
    uv = .5+np.stack((x, z), axis=2).reshape(-1, 2)/(2.2*extent)
    col = len(x)
    f = np.arange(x.size, dtype="i4").reshape(x.shape)[:-1, :-1].reshape(-1, 1)
    faces = (f+[0, 1, col, 1, col+1, col]).reshape(-1, 3)
    return xyz, uv, faces


@native
def test_translucent_venue_requires_position_shape_area_colour_and_dry_ground(monkeypatch):
    blue = (115, 151, 185)
    shape = canopy()
    mark(monkeypatch)
    assert render(*shape, colour=blue) is None
    mark(monkeypatch, (0, 780, 6, night.RADII[6], 1))
    assert render(*shape, colour=blue) is None
    mark(monkeypatch, (0, 350, 6, night.RADII[6], 1))
    roof = render(*shape, colour=blue)
    assert np.mean(roof[:, :, 2] > 45) > .30
    assert roof[:, :, 2].mean() > 2*roof[:, :, 0].mean()
    assert np.array_equal(roof, render(*shape[:2], shape[2][::-1], colour=blue))
    # A merged area glows like any other raised blob there, without the venue's blue skin.
    far = render(*shape, colour=blue, cell=CELL.parent(15))
    assert far is None or np.all(far[..., 2] <= far[..., 0]*1.3+1)
    assert render(*shape, colour=blue, terrain=scenery.Terrain((0.,)*225, (1 << 225)-1)) is None
    assert render(*shape, colour=blue, terrain=scenery.Terrain((40.,)*225)) is None
    assert render(*shape, colour=(160, 167, 169)) is None
    assert render(*canopy("flat"), colour=blue) is None
    assert render(*canopy("slope"), colour=blue) is None
    assert render(*canopy(extent=16), colour=blue) is None
    points, uv, faces = shape
    # An unlit surface sharing the same atlas coordinates retains its veto.
    both = np.vstack((faces, faces+len(points)))
    assert render(np.vstack((points, points-[0, 52, 0])), np.vstack((uv, uv)),
                  both, colour=blue) is None


@native
@pytest.mark.parametrize("depth,extent", [(1, 24), (2, 20), (4, 12)])
def test_curved_fragment_needs_a_real_cut_at_the_edge(monkeypatch, depth, extent):
    cell = geo.Cell(CELL.row << depth, CELL.col << depth, 16+depth)
    mark(monkeypatch, (0, 0, 6, night.RADII[6], 1))
    points, uv, faces = canopy(extent=extent)
    x, _, z = points.T
    points[:, 1] = 55.-(.175/extent)*(x*x+z*z)
    blue = (115, 151, 185)
    # An isolated patch of this size cannot identify a stadium.
    assert render(points, uv, faces, colour=blue, cell=cell) is None
    for edge in (-1, 1):
        offset = [edge*(cell.size[0]/2-extent), 0, 0]
        cut = render(points+offset, uv, faces, colour=blue, cell=cell)
        assert cut is not None and np.mean(cut[:, :, 2] > 45) > .4
        # A single metal plane at the same edge still fails the shape test.
        shed = points+offset
        shed[:, 1] = 52.+.135*x
        assert render(shed, uv, faces, colour=blue, cell=cell) is None


def grove(slope):
    # Separate UV charts on adjacent 4 m strips. In the sloped version
    # the vertical faces are interleaved with inclined, canopy-like faces.
    data = [], [], []
    n = 12
    for iz in range(n):
        for ix in range(n):
            x, z = (ix-n//2)*4., (iz-n//2)*4.
            rise = 12. if slope and (ix+iz) % 3 else 0.
            panel(*data, [(x, 0, z), (x+4, 0, z), (x+4, 14, z+rise), (x, 14, z+rise)],
                  (ix/n, iz/n, (ix+1)/n, (iz+1)/n))
    return data


@native
def test_blue_shadows_on_dense_slopes_do_not_dark_out_ordinary_glass(monkeypatch):
    mark(monkeypatch)
    tint = (65, 86, 94)
    glass = render(*grove(False), colour=tint)
    neutral = render(*grove(True), colour=(89, 88, 90))
    trees = render(*grove(True), colour=tint)
    assert glass is not None and neutral is not None
    assert np.count_nonzero(glass) > 1000
    assert trees is None or trees.sum() < .4*neutral.sum()


@native
def test_stadium_outer_shell_recovers_shadow_without_lighting_pitch(monkeypatch):
    def wall_at(x, z):
        mark(monkeypatch, (x, z, 6, night.RADII[6], 1))
        return render(colour=(61, 66, 66))

    # A dark daytime texture on a wall facing the field stays legible.
    # Turning the same wall ninety degrees weakens the effect at the rim.
    assert np.median(wall_at(0, 140)) > 65
    assert np.median(wall_at(140, 0)) < 45
    assert np.array_equal(wall_at(0, 0), wall_at(0, 210))
    mark(monkeypatch, (0, 120, 6, night.RADII[6], 1))
    horizontal = WALL[:, [0, 2, 1]].copy()
    horizontal[:, 1] = 25
    assert render(points=horizontal) is None


@native
def test_civic_shadow_stays_local_and_voids_are_dark(monkeypatch):
    mark(monkeypatch, (0, 53, 3, night.RADII[3], 1))
    assert np.median(render(colour=(61, 66, 66))) > 40
    voids = render(colour=(4, 4, 4))
    assert voids is None or np.median(voids) == 0
    mark(monkeypatch, (0, 84, 3, night.RADII[3], 1))
    assert np.median(render(colour=(61, 66, 66))) == 0


@native
@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"), reason="Requires the SDK host")
def test_plugin_admits_and_charges_paired_textures_as_one_instance(workspace, tmp_path):
    from autoortho.photogrammetry.protocol import CLEAR
    from autoortho.tests.test_photogrammetry_plugin import Peer
    from tools.photogrammetry.host import Host

    # The larger material crosses the 3 MiB boundary, so whole-MiB
    # accounting in the SDK view can distinguish a missing night charge.
    material = replace(convert(), dds=bc1.dds_bc1(image(size=2048)),
                       lit=bc1.dds_bc1(image((80, 53, 22), size=1024)))
    row = put(workspace, material)
    assert len(material.dds) < 3 << 20 < row.texture <= 4 << 20
    with Host(tmp_path) as host:
        host.camera(lat=CELL.lat, lon=CELL.lon)
        peer = Peer(host)
        try:
            peer.until(lambda: peer.last and peer.last.moving)
            peer.publish([row])
            peer.until(lambda: host.stats["pending"])
            assert host.path.endswith(f"pg-{row.asset.hex()}/mesh.obj")
            model = mesh.read_asset(workspace.tiles, row.asset.hex())
            assert len(model.dds) + len(model.lit) == row.texture
            host.finish()
            peer.until(lambda: peer.last.active == 1 and not peer.last.pending)
            assert host.stats["instances"] == host.stats["loads"] == 1
            assert peer.last.used_mb == 4
            peer.publish([], CLEAR)
            peer.until(lambda: not host.stats["instances"] and not peer.last.used_mb)
        finally:
            peer.sock.close()


def test_preview_counts_both_bytes_of_model_id_and_checks_background():
    from tools.photogrammetry.night_preview import contribution

    base = np.full((2, 4, 3), 15, dtype="u1")
    lit = base.copy()
    ids = np.zeros((2, 4, 4), dtype="u1")
    ids[0, :, 0] = 1
    ids[1, :2, 1] = 1
    lit[0, 0, 1] += 12
    lit[1, 1, 2] += 90
    lit[1, 3, 0] -= 1
    assert contribution(base, lit, ids) == dict(
        model_pixels=6, lifted_12=2, lifted_48=1, background_changes=1, max_channel_gain=90)
