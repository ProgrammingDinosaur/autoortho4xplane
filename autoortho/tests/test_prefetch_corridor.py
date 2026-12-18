"""Prediction plan, PF: the corridor prefetch plans along the true track."""

import math
import types

import pytest

from autoortho import getortho, paging_model, prefetch_corridor, prefetch_ledger
from autoortho.prefetch_corridor import Corridor, deadline_priority, half_width_m, need

K = 3700.0
SIZE_M = 6700.0
LAT, LON = 47.0, 8.0


# ------------------------------------------------------------------ the rule


def test_the_level_is_the_sharpest_ring_crossed_within_the_lead():
    speed, lead = 200.0, 90.0
    travel = speed * lead
    for level in range(paging_model.BASE_LEVEL):
        ring = paging_model.ring_m(K, SIZE_M, level)
        # Reached just within the lead: this level, wanted at its crossing.
        found = need(ring + travel - 100.0, 0.0, SIZE_M, speed, lead, K)
        assert found.level == level
        assert found.when_s == pytest.approx(lead - 100.0 / speed, abs=0.01)
        # Just beyond the lead: still the coarser one.
        assert need(ring + travel + 100.0, 0.0, SIZE_M, speed, lead, K).level == level + 1


def test_a_texture_inside_its_ring_is_due_now_and_one_behind_needs_no_more():
    inside = need(1000.0, 500.0, SIZE_M, 200.0, 90.0, K)
    assert inside.level == 0 and inside.when_s == 0.0
    behind = -paging_model.ring_m(K, SIZE_M, 1) * 0.99
    assert need(behind, 0.0, SIZE_M, 200.0, 90.0, K).level == 1  # it only falls away


def test_a_coarser_ring_crossed_first_is_fetched_first():
    from autoortho.prefetch_corridor import needs

    # Two kilometres before ring 1, and ring 0 within the lead.
    ahead = paging_model.ring_m(K, SIZE_M, 1) + 2000.0
    soon, sharp = needs(ahead, 0.0, SIZE_M, 200.0, 90.0, K)
    assert (soon.level, sharp.level) == (1, 0)
    assert soon.when_s == pytest.approx(10.0) and sharp.when_s > 30.0
    # Far out, one level at a time.
    assert len(needs(paging_model.ring_m(K, SIZE_M, 3) + 15_000.0, 0.0, SIZE_M,
                     200.0, 90.0, K)) == 1 + 1  # the load level is due already
    assert len(needs(1000.0, 0.0, SIZE_M, 200.0, 90.0, K)) == 1


def test_a_texture_beside_the_path_gets_the_level_of_its_nearest_point():
    across = paging_model.ring_m(K, SIZE_M, 1) * 0.9
    found = need(10_000.0, across, SIZE_M, 200.0, 90.0, K)
    assert found.level == 1  # ring 0 never reaches it
    assert found.when_s < 10_000.0 / 200.0  # wanted before it is abeam


def test_the_corridor_reaches_the_level_3_ring_whatever_the_radius():
    ring = paging_model.ring_m(K, SIZE_M, 3)
    assert half_width_m(K, SIZE_M, 10 * 1852.0) == pytest.approx(ring)
    assert half_width_m(K, SIZE_M, 80 * 1852.0) == 80 * 1852.0
    assert half_width_m(K, 4 * SIZE_M, 0.0) == prefetch_corridor.MAX_HALF_WIDTH_M


def test_offsets_turn_with_the_track_and_cross_the_date_line():
    east = Corridor(LAT, LON, 90.0, 200.0, 20_000.0, 600.0)
    along, across = east.offsets(LAT, LON + 0.5)
    assert along == pytest.approx(0.5 * 111320 * math.cos(math.radians(LAT)), rel=1e-3)
    assert abs(across) < 50
    along, across = east.offsets(LAT - 0.1, LON)  # south: on the right of an eastbound
    assert across == pytest.approx(11132.0, rel=1e-3) and abs(along) < 1
    line = Corridor(0.0, 179.9, 90.0, 200.0, 20_000.0, 600.0)
    assert line.covers(0.0, -179.9) and not line.covers(0.0, 178.0)


def test_bounds_hold_everything_the_corridor_covers():
    for track in range(0, 360, 30):
        corridor = Corridor(60.0, 10.0, track, 250.0, 70_000.0, 600.0)
        lat_min, lon_min, lat_max, lon_max = corridor.bounds()
        for i in range(-30, 31):
            for j in range(-30, 31):
                lat, lon = 60.0 + i * 0.1, 10.0 + j * 0.2
                if corridor.covers(lat, lon):
                    assert lat_min <= lat <= lat_max and lon_min <= lon <= lon_max


def test_priorities_go_by_deadline_and_undated_work_goes_last():
    order = [deadline_priority(s) for s in (0.0, 10.0, 60.0, 150.0)]
    assert order == sorted(order) and len(set(order)) == 4
    assert order[0] == getortho.PRIORITY_PREFETCH
    assert deadline_priority(10_000.0) < deadline_priority(math.inf)
    assert deadline_priority(math.inf) < deadline_priority(None, 4)


# -------------------------------------------------------------- the scenery


def _grid(lat, lon, zoom):
    return getortho.TerrainTileLookup._latlon_to_tile(lat, lon, zoom)


def _scenery(tmp_path, zoom=16, reach=14):
    """A terrain folder with a square of textures around LAT, LON."""
    folder = tmp_path / "terrain"
    folder.mkdir()
    row0, col0 = _grid(LAT, LON, zoom)
    tiles = {
        (row0 + 16 * i, col0 + 16 * j, "BI", zoom)
        for i in range(-reach, reach + 1) for j in range(-reach, reach + 1)
    }
    for row, col, maptype, z in tiles:
        (folder / f"{row}_{col}_{maptype}{z}.ter").write_text("")
    return folder, tiles


def _lookup(tmp_path, folder):
    return getortho.TerrainTileLookup(
        str(folder), "test", build_async=False, index_cache_dir=str(tmp_path / "index")
    )


def test_lookup_finds_the_files_in_the_corridor_and_no_others(tmp_path):
    folder, tiles = _scenery(tmp_path)
    airport = (*_grid(LAT + 0.1, LON, 18), "BI", 18)
    (folder / "{}_{}_{}{}.ter".format(*airport)).write_text("")
    lookup = _lookup(tmp_path, folder)
    corridor = Corridor(LAT, LON, 0.0, 100.0, 15_000.0, 120.0)
    found = lookup.get_tiles_in_corridor(lambda _zoom: corridor)
    expected = {
        tile for tile in tiles | {airport}
        if corridor.covers(*paging_model.tile_centre(tile[0], tile[1], tile[3]))
    }
    assert airport in expected and len(expected) > 10
    assert set(found) == expected
    assert found[airport] == pytest.approx(paging_model.tile_centre(airport[0], airport[1], 18))


def test_lookup_finds_streamed_textures_without_a_folder(tmp_path, monkeypatch):
    lookup = _lookup(tmp_path, tmp_path / "no-terrain")
    near = (*_grid(LAT, LON, 16), "BI", 16)
    far = (*_grid(LAT + 3.0, LON, 16), "BI", 16)
    lookup.add_virtual_tiles([near, far, near])
    monkeypatch.setattr(
        getortho.os.path, "exists", lambda _p: pytest.fail("asked the disk")
    )
    corridor = Corridor(LAT, LON, 0.0, 100.0, 15_000.0, 120.0)
    assert set(lookup.get_tiles_in_corridor(lambda _zoom: corridor)) == {near}


# ------------------------------------------------------------ the prefetcher


class _Cacher:
    maptype_override = None

    def _get_target_zoom_level(self, zoom, row=None, col=None):
        return zoom

    def _resolve_maptype(self, row, col, maptype, zoom):
        return maptype

    def _to_tile_id(self, row, col, maptype, zoom):
        return f"{row}_{col}_{maptype}_{zoom}"

    def is_tile_opened_by_xplane(self, row, col, maptype, zoom):
        return False

    tiles = {}


class _Coordinator:
    max_candidates = 256

    def __init__(self):
        self.plans = []

    def make_key(self, row, col, zoom, target_zoom, maptype):
        return (row, col, maptype, zoom)

    def replace_generation(self, source, generation, evidence):
        self.plans.append({e["key"]: e for e in evidence})


class _Flight:
    """A prefetcher over a small scenery, with a clock and an aircraft."""

    def __init__(self, tmp_path, monkeypatch):
        folder, self.tiles = _scenery(tmp_path)
        monkeypatch.setattr(getortho, "_terrain_lookups", [_lookup(tmp_path, folder)])
        monkeypatch.setattr(getortho, "_paging_model_instance", paging_model.PagingModel(K))
        monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
        self.ledger = prefetch_ledger.PrefetchLedger()
        monkeypatch.setattr(getortho, "tile_ledger", self.ledger)
        self.aircraft = types.SimpleNamespace(
            lat=LAT, lon=LON, alt=3000.0, alt_agl_ft=9000.0, hdg=11.0, track=0.0, spd=200.0,
            data_valid=True, connected=True, window_width=0, fov_deg=0,
        )
        monkeypatch.setattr(getortho, "datareftracker", self.aircraft)
        self.now = 1000.0
        monkeypatch.setattr(
            getortho, "time",
            types.SimpleNamespace(monotonic=lambda: self.now, time=lambda: self.now),
        )
        options = {"paging_lead_seconds": 90.0, "paging_k": 0.0}
        monkeypatch.setattr(
            getortho.streaming_options, "number", lambda name: options[name]
        )
        self.prefetcher = getortho.SpatialPrefetcher()
        self.prefetcher._tile_cacher = _Cacher()
        self.prefetcher.prefetch_radius_nm = 10.0
        self.prefetcher.lookahead_sec = 600.0
        self.coordinator = _Coordinator()
        self.prefetcher.set_coordinator(self.coordinator)
        self.coarse = {}      # tile -> finest level queued
        self.queued = []      # (tile, level, due_s)
        self.answer = (1, True)
        monkeypatch.setattr(self.prefetcher, "_prefetch_tile", self._prefetch_tile)

    def _prefetch_tile(self, row, col, zoom, maptype=None, max_chunks=None, first_mip=0,
                       source="", due_s=None, imminent=False):
        assert imminent and due_s >= 0.0
        tile = (row, col, maptype, zoom)
        self.queued.append((tile, first_mip, due_s))
        if self.answer[1]:
            self.coarse[tile] = min(first_mip, self.coarse.get(tile, 99))
        return self.answer

    def cycle(self, seconds=1.0):
        self.prefetcher._do_velocity_prefetch_cycle(self.aircraft.lat, self.aircraft.lon)
        self.now += seconds
        self.aircraft.lat += self.aircraft.spd * seconds / 111320.0

    def offsets(self, tile):
        corridor = Corridor(self.aircraft.lat, self.aircraft.lon, self.aircraft.track,
                            self.aircraft.spd, 0.0, 0.0)
        return corridor.offsets(*paging_model.tile_centre(tile[0], tile[1], tile[3]))


@pytest.fixture
def flight(tmp_path, monkeypatch):
    return _Flight(tmp_path, monkeypatch)


def test_every_ring_crossed_was_prefetched_before(flight):
    """Two minutes north: whatever level X-Plane asks for, at any side of the
    path and wherever the radius setting ends, was queued or planned already."""
    asked = beside = 0
    for second in range(120):
        flight.cycle()
        if second < 30:
            continue
        for tile in flight.tiles:
            along, across = flight.offsets(tile)
            distance = math.hypot(along, across)
            lat, _lon = paging_model.tile_centre(tile[0], tile[1], tile[3])
            size_m = paging_model.tile_size_m(lat, tile[3])
            for level in range(paging_model.BASE_LEVEL):
                ring = paging_model.ring_m(K, size_m, level)
                if not ring - 200.0 < distance <= ring or along < 0:
                    continue
                asked += 1
                beside += abs(across) > 10 * 1852.0
                planned = any(tile in plan for plan in flight.coordinator.plans)
                assert (planned if level == 0 else flight.coarse.get(tile, 99) <= level), (
                    second, level, along, across)
    assert asked > 50 and beside > 10


def test_a_plan_is_ordered_by_the_ring_crossing_and_not_repeated(flight):
    flight.prefetcher.MIN_CORRIDOR_CHUNKS = 256  # less than the scene needs
    flight.cycle()
    # One batch per cycle: each fetch here is one chunk.
    assert len(flight.queued) == 256
    dues = [due for _tile, _level, due in flight.queued]
    assert dues == sorted(dues)
    flight.cycle()
    flight.cycle()
    queued = len(flight.queued)
    flight.cycle()
    assert len(flight.coordinator.plans) == 1 and len(flight.queued) == queued
    flight.now += prefetch_corridor.PLAN_EVERY_S
    flight.cycle()
    assert len(flight.coordinator.plans) == 2
    # Fetched levels are not queued again; only the textures that came nearer.
    assert len(flight.queued) - queued < queued / 4


def test_the_path_is_the_true_track_not_the_heading(flight):
    flight.aircraft.track = 90.0
    flight.cycle()
    sharp = flight.coordinator.plans[0]
    assert sharp
    east = [paging_model.tile_centre(t[0], t[1], t[3])[1] for t in sharp]
    assert max(east) - LON > 2 * (LON - min(east))


def test_the_path_named_to_the_coordinator_stays_until_it_changes(flight):
    def path():
        item = next(iter(flight.coordinator.plans[-1].values()))
        return item["path_start"], item["path_end"]

    flight.cycle()
    first = path()
    flight.now += 6.0
    flight.cycle()
    assert path() == first
    flight.aircraft.track = 30.0  # planned again at once
    flight.cycle()
    assert len(flight.coordinator.plans) == 3 and path() != first


def test_what_xplane_read_or_the_cache_holds_is_not_fetched(flight, monkeypatch):
    held, cached = {}, {}

    class Cache:
        def finest_level(self, row, col, maptype, zoom, max_zoom):
            return cached.get((row, col, maptype, zoom))

    monkeypatch.setattr(getortho, "dynamic_dds_cache", Cache())
    monkeypatch.setattr(getortho, "_partial_direct_reads", lambda: True)
    monkeypatch.setattr(flight.prefetcher, "_tile_ready", lambda *a: False)
    for i, tile in enumerate(sorted(flight.tiles)):
        if i % 3 == 0:
            held[tile] = 0
            flight.ledger.note_read(prefetch_ledger.ledger_key(tile[0], tile[1], tile[3]),
                                    0, flight.now)
        elif i % 3 == 1:
            cached[tile] = 2
    flight.cycle()
    assert flight.queued and flight.coordinator.plans[0]
    for tile, level, _due in flight.queued:
        assert tile not in held and (tile not in cached or level < 2)
    assert not set(flight.coordinator.plans[0]) & set(held)


def test_a_new_target_zoom_is_fetched_anew(flight, monkeypatch):
    for _ in range(4):
        flight.cycle()
    before = len(flight.queued)
    monkeypatch.setattr(
        flight.prefetcher._tile_cacher, "_get_target_zoom_level",
        lambda zoom, row=None, col=None: zoom + 1, raising=False,
    )
    flight.now += prefetch_corridor.PLAN_EVERY_S
    for _ in range(4):
        flight.cycle()
    assert len(flight.queued) > 1.5 * before


def test_parked_plans_nothing_and_a_slow_helicopter_does(flight):
    flight.aircraft.spd = 3.0
    flight.cycle()
    assert flight.coordinator.plans == [] and flight.queued == []
    flight.aircraft.spd = 15.0
    flight.cycle()
    assert flight.coordinator.plans and flight.queued


def test_a_refusing_queue_ends_the_batch_and_the_next_plan_asks_again(flight):
    flight.answer = (0, False)
    flight.cycle()
    assert len(flight.queued) == flight.prefetcher.MAX_REFUSED
    flight.answer = (1, True)
    refused = {tile for tile, _level, _due in flight.queued}
    flight.now += prefetch_corridor.PLAN_EVERY_S
    flight.cycle()
    assert refused <= set(flight.coarse) | set(flight.coordinator.plans[-1])


def test_a_chosen_map_keeps_the_scenerys_textures(flight):
    flight.prefetcher._tile_cacher.maptype_override = "APPLE"
    flight.cycle()
    assert flight.queued
    for (row, col, maptype, zoom), _level, _due in flight.queued:
        assert maptype == "APPLE" and (row, col, "BI", zoom) in flight.tiles


def test_waste_is_counted_from_the_ledger(flight, monkeypatch):
    counted = {}
    monkeypatch.setattr(
        getortho, "bump", lambda name, n=1: counted.__setitem__(name, counted.get(name, 0) + n)
    )
    flight.ledger.note_queued((1, 2, 16), 1, "paging", flight.now)
    flight.ledger.note_chunks((1, 2, 16), {1: 64, 2: 16}, flight.now, 10.0)
    flight.ledger.note_read((1, 2, 16), 2, flight.now + 20)
    flight.now += 400.0
    flight.prefetcher._settle_waste()
    assert counted == {"prefetch_ledger_read_chunks": 16, "prefetch_ledger_unread_chunks": 64}


# ------------------------------------- the tight rule (AO_PAGING_TIGHT, item 10)
# OrthoStreamXP gap plan, levers 2 and 4: the paging and full-detail prefetch
# fetched levels X-Plane never read. The tight rule plans with the rings as
# measured (no RING_MARGIN) and the coarse levels at most 45 s ahead; level 0
# keeps the whole lead.

from autoortho.prefetch_corridor import Need, deferred_levels, needs, tight_needs  # noqa: E402

WIDE_K = K * prefetch_corridor.RING_MARGIN


def test_the_tight_rule_leaves_out_the_ring_margin():
    ring = paging_model.ring_m(K, SIZE_M, 1)
    wide = paging_model.ring_m(WIDE_K, SIZE_M, 1)
    between = (ring + wide) / 2.0
    # Abeam a little ahead, nearest between the ring and the widened ring.
    assert min(n.level for n in needs(5000.0, between, SIZE_M, 200.0, 90.0, WIDE_K)) == 1
    assert min(n.level for n in tight_needs(5000.0, between, SIZE_M, 200.0, 90.0, K)) == 2
    # Inside the ring: level 1 either way.
    inside = ring - 300.0
    assert min(n.level for n in tight_needs(5000.0, inside, SIZE_M, 200.0, 90.0, K)) == 1


def test_the_tight_rule_plans_the_coarse_levels_45_s_ahead():
    ring1 = paging_model.ring_m(K, SIZE_M, 1)
    speed = 100.0
    # Ring 1 crossed in 60 s, ring 0 beyond the lead: today level 1, tight 2.
    in_60 = ring1 + 60.0 * speed
    assert min(n.level for n in needs(in_60, 0.0, SIZE_M, speed, 90.0, WIDE_K)) == 1
    assert min(n.level for n in tight_needs(in_60, 0.0, SIZE_M, speed, 90.0, K)) == 2
    # Crossed in 30 s: level 1 under both.
    in_30 = ring1 + 30.0 * speed
    found = tight_needs(in_30, 0.0, SIZE_M, speed, 90.0, K)
    assert min(n.level for n in found) == 1
    assert all(n.level > 0 for n in found)
    # A shorter lead than the rule's own is kept.
    assert min(n.level for n in tight_needs(in_30, 0.0, SIZE_M, speed, 20.0, K)) == 2


def test_the_tight_rule_keeps_the_whole_lead_for_level_0():
    ring0 = paging_model.ring_m(K, SIZE_M, 0)
    speed = 100.0
    in_60 = ring0 + 60.0 * speed  # inside ring 1 already
    found = tight_needs(in_60, 0.0, SIZE_M, speed, 90.0, K)
    assert [n.level for n in found] == [1, 0]
    assert found[-1].when_s == pytest.approx(60.0, abs=0.01)
    # With 30 s lead for level 0 it would not be wanted yet: it is the
    # lead given, not the coarse one, that plans level 0.
    assert all(n.level > 0 for n in tight_needs(in_60, 0.0, SIZE_M, speed, 30.0, K))


def test_with_todays_numbers_the_tight_rule_is_todays_rule():
    ring3 = paging_model.ring_m(K, SIZE_M, 3)
    for along in range(-20_000, int(ring3) + 30_000, 1500):
        for across in (0.0, 4000.0, 11_000.0, 20_000.0, 40_000.0):
            today = needs(along, across, SIZE_M, 200.0, 90.0, WIDE_K)
            tight = tight_needs(along, across, SIZE_M, 200.0, 90.0, K,
                                margin=prefetch_corridor.RING_MARGIN, coarse_lead_s=90.0)
            assert tight == today, (along, across)


def test_the_levels_left_for_later():
    assert deferred_levels((Need(1, 50.0),), (Need(2, 0.0),)) == (1,)
    assert deferred_levels((Need(3, 0.0), Need(1, 50.0)), (Need(3, 0.0),)) == (1, 2)
    assert deferred_levels((Need(2, 5.0), Need(0, 60.0)), (Need(2, 5.0), Need(1, 30.0))) == (0,)
    assert deferred_levels((Need(1, 50.0),), (Need(1, 40.0),)) == ()
    assert deferred_levels((Need(2, 5.0),), (Need(2, 5.0), Need(0, 60.0))) == ()
    assert deferred_levels((), (Need(2, 0.0),)) == ()


def test_the_tight_switch_is_off_by_default_and_reads_its_numbers(monkeypatch):
    for name in ("AO_PAGING_TIGHT", "AO_PAGING_TIGHT_MARGIN", "AO_PAGING_TIGHT_LEAD"):
        monkeypatch.delenv(name, raising=False)
    assert getortho._paging_tight() is None
    monkeypatch.setenv("AO_PAGING_TIGHT", "1")
    assert getortho._paging_tight() == (1.0, 45.0)
    monkeypatch.setenv("AO_PAGING_TIGHT_MARGIN", "1.03")
    monkeypatch.setenv("AO_PAGING_TIGHT_LEAD", "60")
    assert getortho._paging_tight() == (1.03, 60.0)
    monkeypatch.setenv("AO_PAGING_TIGHT_LEAD", "5")
    monkeypatch.setenv("AO_PAGING_TIGHT_MARGIN", "wide")
    assert getortho._paging_tight() == (1.0, 10.0)
    monkeypatch.setenv("AO_PAGING_TIGHT", "0")
    assert getortho._paging_tight() is None


def _counted(monkeypatch):
    counted = {}

    def bump(name, n=1):
        counted[name] = counted.get(name, 0) + n

    monkeypatch.setattr(getortho, "bump", bump)
    monkeypatch.setattr(
        getortho, "bump_many", lambda items: [bump(k, n) for k, n in items.items()]
    )
    return counted


def _followed(flight):
    return {
        (tile, level): images
        for tile, levels in flight.prefetcher._tight_deferred.items()
        for level, (_when, images) in levels.items()
    }


def _crossing_s(flight, tile, level):
    """Seconds until the aircraft, flying on, crosses ``level``'s ring of
    ``tile`` (None: never), with the rings as measured."""
    along, across = flight.offsets(tile)
    lat, _lon = paging_model.tile_centre(tile[0], tile[1], tile[3])
    ring = paging_model.ring_m(K, paging_model.tile_size_m(lat, tile[3]), level)
    if abs(across) >= ring:
        return None
    return (along - math.sqrt(ring * ring - across * across)) / flight.aircraft.spd


def test_the_tight_rule_fetches_coarser_now_and_keeps_level_0(tmp_path, monkeypatch):
    monkeypatch.delenv("AO_PAGING_TIGHT", raising=False)
    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    off = _Flight(tmp_path / "off", monkeypatch)
    off.prefetcher.MIN_CORRIDOR_CHUNKS = 100_000  # the whole plan in one batch
    off.cycle()
    monkeypatch.setenv("AO_PAGING_TIGHT", "1")
    counted = _counted(monkeypatch)
    on = _Flight(tmp_path / "on", monkeypatch)
    on.prefetcher.MIN_CORRIDOR_CHUNKS = 100_000
    on.cycle()
    sharp_off, sharp_on = set(off.coordinator.plans[0]), set(on.coordinator.plans[0])
    # Level 0: the rings as measured only take textures away.
    assert sharp_on and sharp_on <= sharp_off
    ahead = [
        tile for tile in on.tiles
        if (_crossing_s(off, tile, 0) or -1.0) > 50.0 and _crossing_s(off, tile, 0) < 85.0
    ]
    assert ahead and all(tile in sharp_on for tile in ahead)
    # The coarse levels: never finer than today's but beside level 0, and
    # coarser for some.
    coarser = 0
    for tile in on.tiles:
        if tile in sharp_off:
            continue
        assert on.coarse.get(tile, 99) >= off.coarse.get(tile, 99), tile
        coarser += on.coarse.get(tile, 99) > off.coarse.get(tile, 99)
    assert coarser >= 5
    followed = _followed(on)
    assert followed and counted["paging_tight_deferred_l1"] > 0
    assert sum(n for k, n in counted.items() if k.startswith("paging_tight_deferred_l")) == len(followed)
    assert counted["paging_tight_deferred_images"] == sum(followed.values())
    assert set(followed.values()) <= {getortho._level_images((0, 0, "BI", 16, 16), lv) for lv in range(4)}


def test_with_the_tight_switch_off_nothing_is_followed(flight, monkeypatch):
    monkeypatch.delenv("AO_PAGING_TIGHT", raising=False)
    counted = _counted(monkeypatch)
    for _ in range(12):
        flight.cycle()
    assert flight.queued
    assert not flight.prefetcher._tight_deferred
    assert not [name for name in counted if name.startswith("paging_tight")]


def test_a_level_read_before_the_tight_rule_asked_for_it_is_counted(flight, monkeypatch):
    monkeypatch.setenv("AO_PAGING_TIGHT", "1")
    counted = _counted(monkeypatch)
    flight.cycle()
    followed = _followed(flight)
    (tile, level), _images = sorted(followed.items())[0]
    # Read at that level: it and the coarser levels left for later were
    # all fetched by the read.
    expected = sum(n for (t, lv), n in followed.items() if t == tile and lv >= level)
    flight.ledger.note_read(prefetch_ledger.ledger_key(tile[0], tile[1], tile[3]),
                            level, flight.now)
    flight.now += prefetch_corridor.PLAN_EVERY_S
    flight.cycle()
    assert counted[f"paging_tight_read_first_l{level}"] == 1
    assert counted["paging_tight_read_first_images"] == expected
    assert not [lv for lv in flight.prefetcher._tight_deferred.get(tile, {}) if lv >= level]


def test_a_level_nobody_asked_for_again_is_counted_saved(flight, monkeypatch):
    monkeypatch.setenv("AO_PAGING_TIGHT", "1")
    counted = _counted(monkeypatch)
    flight.cycle()
    first = _followed(flight)
    assert first
    flight.now += flight.prefetcher.TIGHT_FOLLOW_S + 1.0
    flight.cycle()
    # Settled before the new plan, which may leave some for later again.
    assert counted["paging_tight_saved_images"] == sum(first.values())
    assert all(
        when == flight.now - 1.0
        for levels in flight.prefetcher._tight_deferred.values()
        for when, _images in levels.values()
    )


def test_a_level_the_tight_rule_asks_for_later_is_let_go(flight, monkeypatch):
    monkeypatch.setenv("AO_PAGING_TIGHT", "1")
    counted = _counted(monkeypatch)
    flight.cycle()
    first = _followed(flight)
    for _ in range(60):
        flight.cycle()
    let_go = set(first) - set(_followed(flight))
    assert let_go and counted["paging_tight_wanted_later_images"] > 0
    assert "paging_tight_read_first_images" not in counted
    assert "paging_tight_saved_images" not in counted
    for tile, level in let_go:
        if level == 0:
            assert any(tile in plan for plan in flight.coordinator.plans)
        else:
            assert flight.coarse.get(tile, 99) <= level


def test_every_ring_crossed_was_prefetched_before_under_the_tight_rule(flight, monkeypatch):
    """As test_every_ring_crossed_was_prefetched_before, with the switch on:
    the rings as measured and 45 s of lead still put every level X-Plane
    asks for in a plan before it asks."""
    monkeypatch.setenv("AO_PAGING_TIGHT", "1")
    asked = 0
    for second in range(120):
        flight.cycle()
        if second < 30:
            continue
        for tile in flight.tiles:
            along, across = flight.offsets(tile)
            distance = math.hypot(along, across)
            lat, _lon = paging_model.tile_centre(tile[0], tile[1], tile[3])
            size_m = paging_model.tile_size_m(lat, tile[3])
            for level in range(paging_model.BASE_LEVEL):
                ring = paging_model.ring_m(K, size_m, level)
                if not ring - 200.0 < distance <= ring or along < 0:
                    continue
                asked += 1
                planned = any(tile in plan for plan in flight.coordinator.plans)
                assert (planned if level == 0 else flight.coarse.get(tile, 99) <= level), (
                    second, level, along, across)
    assert asked > 50


def test_adaptive_lead_keeps_near_deadlines_and_rechecks_level1():
    early = (Need(2, 0), Need(1, 36), Need(0, 74))
    def adjust(plan, across, size, speed, turn, k, lead=90):
        return prefetch_corridor.adaptive_needs(plan, across, size, speed, turn, k, lead)

    # Level 1 can arrive one cycle before the full-detail plan.
    first = (Need(1, 45),)
    assert adjust(first, 0, SIZE_M, 125, 0, K) == ((), True)
    assert adjust(first, 0, SIZE_M, 125, 0, K, 60) == (first, False)
    assert adjust(first, 0, SIZE_M, 50, 0, K) == (first, False)
    assert adjust(first, 0, SIZE_M, 125, 1, K) == (first, False)
    assert adjust(early, 0, SIZE_M, 170, 0, K) == ((early[0], early[2]), True)
    due = (Need(1, 28), Need(0, 66))
    assert adjust(due, 0, SIZE_M, 170, 0, K) == (due, False)
    for speed, across, turn in [(60, 0, 0), (170, -8400, 0), (170, 0, -0.6)]:
        assert adjust(early, across, SIZE_M, speed, turn, K) == (early[:2], False)
        soon = (Need(1, 5), Need(0, 43))
        assert adjust(soon, across, SIZE_M, speed, turn, K) == (soon, False)
    assert adjust((early[2],), 0, SIZE_M, 100, 1, K) == ((early[2],), False)


@pytest.mark.parametrize("built", [False, True])
def test_adaptive_level1_checks_the_file_again_before_its_deadline(flight, monkeypatch, built):
    monkeypatch.setenv("AO_PAGING_TIGHT", "1")
    monkeypatch.setattr(getortho, "dynamic_dds_cache", object())
    flight.coordinator.whole_tile_enabled = True
    pf = flight.prefetcher
    tile = next(iter(flight.tiles))
    speed = 200.0
    lat = LAT + 0.2
    size = paging_model.tile_size_m(lat, tile[3])
    ahead = paging_model.ring_m(K, size, 1) + speed * 35
    aircraft = lat - ahead / 111320.0
    monkeypatch.setattr(pf, "_corridor_tiles", lambda _: {tile: (lat, LON)})
    finest = [2]
    monkeypatch.setattr(pf, "_cached_level", lambda *a: finest[0])
    pf._plan_corridor(aircraft, LON, 0, speed, flight.now)
    assert tile in pf._level1_recheck
    assert not pf._corridor_queue
    assert tile in flight.coordinator.plans[-1]
    if built:
        finest[0] = 0
    pf._plan_corridor(aircraft + speed * 12 / 111320.0, LON, 0, speed, flight.now + 12)
    assert tile not in pf._level1_recheck
    assert [level for _, level, _ in pf._corridor_queue] == ([] if built else [1])
