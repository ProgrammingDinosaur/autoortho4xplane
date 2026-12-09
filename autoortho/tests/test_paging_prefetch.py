"""Item 3: prefetch each tile only to the level X-Plane will want."""

import math
import types

import pytest

from autoortho import getortho, paging_model, prefetch_ledger


# ---------------------------------------------------------------- the model


def test_mip_doubles_with_distance():
    size_m, px, k = 2400.0, 4096, 8000.0
    edge = lambda x: x * size_m / px + size_m / 2  # centre distance for x px
    assert paging_model.mip_for_k(k, edge(k * 0.9), size_m, px) == 0
    assert paging_model.mip_for_k(k, edge(k * 1.5), size_m, px) == 1
    assert paging_model.mip_for_k(k, edge(k * 3), size_m, px) == 2
    assert paging_model.mip_for_k(k, edge(k * 6), size_m, px) == 3


def test_screen_guess_matches_measurement():
    # OrthoStreamXP measured k ~ 7500-8200 with a 3840 px screen at 62 deg.
    assert 7500 <= paging_model.guess_k(3840, 62) <= 8300


def test_fit_recovers_k_from_reads():
    k, size_m, px = 6000.0, 2400.0, 4096
    samples = []
    for i in range(400):
        x = 100 + i * 150.0
        samples.append((x, paging_model.mip_for_k(k, x * size_m / px + size_m / 2, size_m, px)))
    result = paging_model.fit(samples)
    assert result is not None
    assert result.agreement == pytest.approx(1.0)
    assert result.low <= k <= result.high


def _fly(model, true_k, textures=60, size_m=2400.0, start=0):
    """X-Plane asks for each level as the aircraft crosses its ring."""
    for i in range(start, start + textures):
        for level in (3, 2, 1, 0):
            model.note_read(i, level, paging_model.ring_m(true_k, size_m, level) * 0.998, size_m)


def test_model_adopts_the_rings_it_sees():
    model = paging_model.PagingModel()
    _fly(model, 3700.0)
    assert model.fitted is not None
    assert model.k == pytest.approx(3700.0, rel=0.02)
    # A texture's level counts from the top of the file, whatever its width.
    size_m = 2400.0
    assert model.mip_for(paging_model.ring_m(3700.0, size_m, 0) * 0.95, size_m) == 0
    assert model.mip_for(paging_model.ring_m(3700.0, size_m, 0) * 1.05, size_m) == 1


def test_only_the_first_ask_of_a_level_on_a_ring_is_evidence():
    model = paging_model.PagingModel()
    for _ in range(500):
        model.note_read("same", 1, 9000.0, 2400.0)       # asked again
    for i in range(500):
        model.note_read(i, paging_model.BASE_LEVEL, 90_000.0, 2400.0)  # no ring
        model.note_read(i, 0, 100.0, 2400.0)             # over the texture
    assert model.fitted is None and model.k == paging_model.DEFAULT_RING_K


def test_a_screen_keeps_its_measurement_for_the_next_flight(tmp_path):
    store = paging_model.RingStore(str(tmp_path / "data" / "rings.json"))
    model = paging_model.PagingModel(store=store)
    model.use_screen(2560, 62)
    guess = model.k
    assert 3400 < guess < 4200
    _fly(model, 3000.0)
    assert model.k == pytest.approx(3000.0, rel=0.02)

    later = paging_model.PagingModel(store=store)
    later.use_screen(2560, 62.2)
    assert later.k == pytest.approx(3000.0, rel=0.02)
    # Another window: its own guess, and what was measured does not count.
    model.use_screen(3840, 62)
    assert model.k == pytest.approx(guess * 1.5, rel=0.01) and model.fitted is None
    # And back again.
    model.use_screen(2560, 62)
    assert model.k == pytest.approx(3000.0, rel=0.02)


def test_an_unreadable_ring_file_is_no_measurement(tmp_path):
    path = tmp_path / "rings.json"
    path.write_text("[not json", encoding="utf-8")
    store = paging_model.RingStore(str(path))
    assert store.get("2560px-62deg") is None
    path.write_text('{"2560px-62deg": {"k": 5}}', encoding="utf-8")
    assert store.get("2560px-62deg") is None  # no such ring constant


def test_user_k_is_never_replaced():
    model = paging_model.PagingModel(12000)
    model.use_screen(1920, 60)
    assert model.k == 12000


def test_closing_shortens_distance():
    lat, lon = 47.0, 8.0
    ahead_lat = lat + 0.2  # north
    d = paging_model.ground_distance_m(lat, lon, ahead_lat, lon)
    soon = paging_model.soon_distance_m(d, lat, lon, ahead_lat, lon, 0.0, 100.0, 60)
    assert soon == pytest.approx(d - 6000, rel=1e-3)
    behind = paging_model.soon_distance_m(d, lat, lon, ahead_lat, lon, 180.0, 100.0, 60)
    assert behind == d


def test_tile_geometry_zl16():
    lat, lon = paging_model.tile_centre(22880, 34320, 16)
    assert -90 < lat < 90 and -180 < lon < 180
    assert 1500 < paging_model.tile_size_m(lat, 16) < 10000


# ---------------------------------------------------------------- the split


class _Cacher:
    def __init__(self):
        self.opened = set()

    def _get_target_zoom_level(self, zoom, row=None, col=None):
        return zoom

    def is_tile_opened_by_xplane(self, row, col, maptype, zoom):
        return (row, col) in self.opened


@pytest.fixture
def prefetcher(monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "tile_ledger", prefetch_ledger.PrefetchLedger())
    monkeypatch.setattr(getortho, "_paging_model_instance", paging_model.PagingModel())
    p = getortho.SpatialPrefetcher()
    p._tile_cacher = _Cacher()
    calls = []

    def fake_prefetch_tile(row, col, zoom, maptype=None, max_chunks=None, first_mip=0,
                           source="velocity", due_s=None, imminent=False):
        calls.append((row, col, first_mip))
        p.sources.append(source)
        return 1, True

    p.sources = []

    monkeypatch.setattr(p, "_prefetch_tile", fake_prefetch_tile)
    p.calls = calls
    return p


def _tile_at(lat, lon, zoom=16):
    n = 2 ** zoom
    x = int((lon + 180) / 360 * n)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return (y // 16 * 16, x // 16 * 16, "BI", zoom)


def test_split_keeps_near_and_warms_far(prefetcher, monkeypatch):
    monkeypatch.setattr(getortho, "current_camera", lambda: (47.0, 8.0, 300.0, 0.0, 0.0))
    near = _tile_at(47.0, 8.0)
    far = _tile_at(47.0, 9.5)  # ~110 km east
    kept = prefetcher.paging_split([(near, 0.0), (far, 0.0)])
    assert [t for t, _d in kept] == [near]
    assert len(prefetcher.calls) == 1
    row, col, first_mip = prefetcher.calls[0]
    assert (row, col) == far[:2] and first_mip >= 2
    assert prefetcher.sources == ["paging"]


def test_split_without_position_changes_nothing(prefetcher, monkeypatch):
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    tiles = [(_tile_at(47.0, 9.5), 0.0)]
    assert prefetcher.paging_split(tiles) == tiles
    assert prefetcher.calls == []


def test_split_does_not_warm_same_level_twice(prefetcher, monkeypatch):
    monkeypatch.setattr(getortho, "current_camera", lambda: (47.0, 8.0, 300.0, 0.0, 0.0))
    far = _tile_at(47.0, 9.5)
    prefetcher.paging_split([(far, 0.0)])
    prefetcher.paging_split([(far, 0.0)])
    assert len(prefetcher.calls) == 1
