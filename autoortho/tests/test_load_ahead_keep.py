"""The load-ahead keeps a texture X-Plane opens and still warms it
(orthostreamxp-gap-plan.md, "Keep the load-ahead entry when X-Plane opens
the texture")."""

import math
import types

import pytest

from autoortho import getortho, load_ahead

ROW, COL, ZOOM = 21728, 34432, 16


def _rc(lat, lon, zoom=16):
    n = 2 ** zoom
    col = int((lon + 180) / 360 * n) // 16 * 16
    row = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n) // 16 * 16
    return row, col


# ------------------------------------------------------------ the queue


def test_a_requested_texture_stays_queued_and_goes_next():
    warmed = []
    queue = load_ahead.LoadAhead(lambda *t: warmed.append(t) or True, aircraft=lambda: (0.0, 0.0))
    near = _rc(47.0, 8.2)
    asked = _rc(47.0, 8.0)
    queue.note_terrain(*near, "BI", 16)
    queue.note_terrain(*asked, "BI", 16)
    queue.note_texture_request(*asked, 16)
    assert queue.waiting() == 2
    queue.run_once()
    assert warmed[0][:2] == asked  # nearest the focus it set: itself
    queue.run_once()
    assert warmed[1][:2] == near
    assert queue.waiting() == 0 and queue._by_tile == {} and queue._cells == {}


def test_the_known_textures_are_waiting_and_warmed_ones():
    queue = load_ahead.LoadAhead(lambda *t: True)
    first, second = _rc(47.0, 8.0), _rc(47.1, 8.1)
    queue.note_terrain(*first, "BI", 16)
    queue.note_terrain(*second, "GO2", 16)
    queue.run_once()
    known = queue.textures()
    assert sorted(t[:4] for t in known) == sorted(
        [(*first, "BI", 16), (*second, "GO2", 16)]
    )
    for texture in known:
        lat, lon = load_ahead._tile_centre(texture[0], texture[1], texture[3])
        assert texture[4:] == (lat, lon)


# ------------------------------------------------------------ load_ahead_warm


class _HeldCacher:
    def __init__(self, held=True):
        self.held = held

    def is_tile_opened_by_xplane(self, *a):
        return self.held

    def _get_target_zoom_level(self, zoom, row=None, col=None):
        return zoom

    def _resolve_maptype(self, row, col, maptype, zoom):
        return maptype


class _File:
    def __init__(self, finest):
        self.finest = finest
        self.asked = []

    def finest_level(self, row, col, maptype, tilename_zoom, max_zoom):
        self.asked.append((row, col, maptype, tilename_zoom, max_zoom))
        return self.finest


@pytest.fixture
def warm(monkeypatch):
    calls, bumps = [], []
    monkeypatch.setattr(getortho, "is_load_ahead_allowed", lambda **_k: True)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    monkeypatch.setattr(getortho, "bump", lambda key, n=1: bumps.append(key))
    monkeypatch.setattr(
        getortho.spatial_prefetcher,
        "_prefetch_tile",
        lambda row, col, zoom, maptype=None, max_chunks=None, first_mip=0, source="",
        imminent=False: calls.append((first_mip, source)) or (1, True),
    )
    return types.SimpleNamespace(calls=calls, bumps=bumps)


def test_a_held_texture_is_warmed(warm, monkeypatch):
    monkeypatch.setattr(getortho.spatial_prefetcher, "_tile_cacher", _HeldCacher())
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _File(finest=None))
    assert getortho.load_ahead_warm(ROW, COL, "BI", ZOOM)
    assert warm.calls == [(4, "ter")]
    assert "load_ahead_skipped_xp_open" not in warm.bumps


@pytest.mark.parametrize("finest", [0, 3])
def test_a_held_texture_whose_file_has_its_load_level_is_skipped(warm, monkeypatch, finest):
    monkeypatch.setattr(getortho.spatial_prefetcher, "_tile_cacher", _HeldCacher())
    cache = _File(finest=finest)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", cache)
    assert getortho.load_ahead_warm(ROW, COL, "BI", ZOOM)
    assert warm.calls == []
    assert warm.bumps == ["load_ahead_skipped_xp_open"]
    assert cache.asked == [(ROW, COL, "BI", ZOOM, ZOOM)]


def test_a_file_with_only_the_base_does_not_hold_a_4096_px_load_level(warm, monkeypatch):
    monkeypatch.setattr(getortho.spatial_prefetcher, "_tile_cacher", _HeldCacher())
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _File(finest=4))
    assert getortho.load_ahead_warm(ROW, COL, "BI", ZOOM)
    assert warm.calls == [(4, "ter")]


def test_a_texture_nobody_holds_does_not_look_at_its_file(warm, monkeypatch):
    monkeypatch.setattr(getortho.spatial_prefetcher, "_tile_cacher", _HeldCacher(held=False))
    cache = _File(finest=0)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", cache)
    assert getortho.load_ahead_warm(ROW, COL, "BI", ZOOM)
    assert warm.calls == [(4, "ter")] and cache.asked == []


# ------------------------------------------------------------ _prefetch_tile


class _OpenCacher:
    """X-Plane holds the tile: our open makes refs 2."""

    def __init__(self, cache_dir):
        self.tile = getortho.Tile(COL, ROW, "BI", ZOOM, cache_dir=cache_dir, max_zoom=ZOOM)
        self.tile.refs = 1

    def _open_tile(self, row, col, maptype, zoom):
        self.tile.refs += 1
        return self.tile

    def _close_tile(self, row, col, maptype, zoom):
        self.tile.refs -= 1


@pytest.fixture
def held(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "is_prefetch_runtime_allowed", lambda *a, **k: True)
    monkeypatch.setattr(getortho, "is_load_ahead_allowed", lambda *a, **k: True)
    monkeypatch.setattr(getortho, "tile_completion_tracker", None)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "level_build_queue", None)
    submitted, bumps = [], []
    monkeypatch.setattr(
        getortho, "chunk_getter",
        types.SimpleNamespace(submit=lambda chunk, **kw: submitted.append(chunk) or True),
    )
    monkeypatch.setattr(getortho, "bump", lambda key, n=1: bumps.append(key))
    p = getortho.SpatialPrefetcher()
    p._tile_cacher = _OpenCacher(str(tmp_path))
    yield types.SimpleNamespace(prefetcher=p, tile=p._tile_cacher.tile,
                                submitted=submitted, bumps=bumps)
    p._tile_cacher.tile.refs = 0
    p._tile_cacher.tile.close()


@pytest.mark.parametrize("source", ["ter", "start"])
def test_a_held_texture_is_fetched_by_the_load_ahead(held, source):
    submitted, complete = held.prefetcher._prefetch_tile(
        ROW, COL, ZOOM, "BI", first_mip=4, source=source, imminent=True
    )
    # Level 3 of 4096 px, its base level: level 4 is halved from it.
    assert submitted == 4 and complete
    assert all(c.prefetch_load_ahead for c in held.submitted)
    assert "load_ahead_xp_open_fetched" in held.bumps
    assert held.tile.refs == 1  # our open was closed


def test_images_queued_or_in_flight_are_not_asked_again(held):
    tile = held.tile
    level3 = tile._create_chunks(ZOOM - 3).ensure_all()
    level3[0].in_flight = True  # X-Plane's read is fetching it
    level3[1].in_queue = True
    submitted, _complete = held.prefetcher._prefetch_tile(
        ROW, COL, ZOOM, "BI", first_mip=4, source="ter", imminent=True
    )
    assert submitted == 2
    assert level3[0] not in held.submitted and level3[1] not in held.submitted


def test_a_held_texture_with_its_level_built_is_dropped(held):
    tile = held.tile
    for mm in tile.dds.mipmap_list[3:]:
        mm.retrieved = True
    assert held.prefetcher._prefetch_tile(
        ROW, COL, ZOOM, "BI", first_mip=4, source="ter", imminent=True
    ) == (0, True)
    assert held.submitted == []
    assert "prefetch_dropped_xp_open:ter" in held.bumps


def test_a_held_texture_whose_file_has_the_level_is_dropped(held, monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _File(finest=2))
    assert held.prefetcher._prefetch_tile(
        ROW, COL, ZOOM, "BI", first_mip=4, source="ter", imminent=True
    ) == (0, True)
    assert "prefetch_dropped_xp_open:ter" in held.bumps


@pytest.mark.parametrize("source", ["velocity", "paging", "dsf"])
def test_other_prefetch_still_leaves_a_held_texture_to_the_read(held, source):
    assert held.prefetcher._prefetch_tile(
        ROW, COL, ZOOM, "BI", first_mip=2, source=source
    ) == (0, True)
    assert held.submitted == []
    assert f"prefetch_dropped_xp_open:{source}" in held.bumps


def test_the_start_source_runs_before_the_flight(held, monkeypatch):
    monkeypatch.setattr(getortho, "is_prefetch_runtime_allowed", lambda *a, **k: False)
    held.tile.refs = 0  # nobody holds it
    submitted, _complete = held.prefetcher._prefetch_tile(
        ROW, COL, ZOOM, "BI", first_mip=3, source="start", imminent=True, due_s=0.0
    )
    assert submitted == 4
    assert all(c.prefetch_load_ahead and c.prefetch_imminent for c in held.submitted)
    assert held.prefetcher._prefetch_tile(
        ROW, COL + 16, ZOOM, "BI", first_mip=3, source="paging"
    ) == (0, False)
