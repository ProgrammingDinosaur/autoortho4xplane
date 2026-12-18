"""Camera selection, resource recovery and admission of useful work."""
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from autoortho.photogrammetry.adaptive import Governor
from autoortho.photogrammetry.demand import Demand
from autoortho.photogrammetry.geo import Cell, distance
from autoortho.photogrammetry.options import MiB, Options
from autoortho.photogrammetry.planner import Planner, _lookahead, select
from autoortho.photogrammetry.protocol import Row, View

V = View(1, 10, 9, 40.7484, -73.9857, 365, 10, 350, 30, -12, 0, 70, 17,
         40.7484, -73.9857, 350, 0, 30, 365, 1920, 1080, 0, 0, 0, 0, 0, 0, 0, 0)
O = Options(enabled=True)


def test_camera_controls_coverage_and_safe_defaults():
    assert not Options.read(None).enabled
    assert not select(replace(V, flags=3), O) and not select(replace(V, flags=5), O)
    assert select(replace(V, flags=0), O) == ()
    low = Options.read(dict(quality="low")).effective()
    assert (low.max_cells, low.far_m, low.max_level) == (160, 8000, 16)
    assert {p.level for p in select(V, low)} == {16}
    high = Options.read(dict(quality="high")).effective()
    assert (high.max_cells, high.far_m, high.max_level) == (800, 20000, 18)
    custom = Options.read(dict(quality="custom", near_m=7000, far_m=3000,
                               vram_budget_mb=-1, max_level=19, storage_gb="bad"))
    assert (custom.near_m, custom.far_m, custom.vram_budget_mb) == (6000, 6000, 128)
    assert custom.max_level == 16 and custom.storage_gb == 8
    assert {p.level for p in select(replace(V, agl=6000), O)} == {16}
    unknown = select(replace(V, agl=-1), O)
    assert 0 < len(unknown) <= 60 and all(p.level == 16 for p in unknown)
    near = select(V, O)
    assert len(near) <= 400 and len({p.key for p in near}) == len(near)
    assert near[0].cell == Cell.at(V.lat, V.lon) and near[0].texture == 2048
    assert all(p.distance <= O.near_m for p in near if p.level == 18)
    assert [p.score for p in near] == sorted(p.score for p in near)
    synthetic = select(V, O, synthetic=True)
    assert [p.key | 0x80000000 for p in near] == [p.key for p in synthetic]


@pytest.mark.parametrize("lat,lon", [(0, 179.9999), (0, -179.9999), (80, -72), (-80, 3),
                                      (89.999, 155), (-89.9999, -179.9)])
def test_wrap_and_polar_coverage(lat, lon):
    v = replace(V, lat=lat, lon=lon)
    picks = select(v, O)
    assert 0 < len(picks) <= O.max_cells
    assert len(picks) == len({p.key for p in picks})
    assert Cell.at(lat, lon) in [p.cell for p in picks]
    assert all(distance(lat, lon, p.cell.lat, p.cell.lon) < O.far_m+1500 for p in picks)
    if lat == 0:
        assert {-1, 1} == {1 if p.cell.lon > 0 else -1 for p in picks}


def test_attached_track_detached_camera_and_approach():
    v = replace(V, speed=120, track=90)
    assert _lookahead(v, V, O.near_m) == pytest.approx((3000, 0, 120))
    far = replace(v, lat=41, lon=-72)
    assert _lookahead(far, v, O.near_m) == (0, 0, 0)
    x, y, speed = _lookahead(replace(far, lat=41.001, sim_time=11), far, O.near_m)
    assert x == 0 and 1050 < y < 1150 and 105 < speed < 115
    assert replace(far, aircraft_agl=60).approach
    assert not replace(far, aircraft_agl=60, speed=20).approach


def test_replanning_hysteresis_and_pause():
    planner = Planner()
    assert planner.update(V, O, 1., {})
    same = planner.picks
    assert not planner.update(replace(V, heading=32), O, 4., {}) and planner.picks is same
    assert planner.update(replace(V, heading=45), O, 5., {})
    assert planner.update(replace(V, lat=V.lat+.001), O, 6., {})
    assert not planner.update(replace(V, flags=3), O, 7., {})
    assert planner.update(V, O, 8., {})
    assert not planner.update(V, O, 100., {})
    assert planner.update(replace(V, epoch=12), O, 101., {})


def row(pick, level=16, size=1, asset=1):
    return Row(pick.key, asset.to_bytes(16, "little"), pick.cell.lat, pick.cell.lon,
               5., level, MiB//4, size*MiB - MiB//4, 40)


def test_display_overlap_and_no_idle_retry_loop():
    d = Demand(False)
    opts = replace(O, quality="custom", vram_budget_mb=128)
    d.update(V, opts, 0.)
    picks = list(d.picks.values())
    rows = [row(pick, 18, 24, i+1) for i, pick in enumerate(picks[:5])]
    old = row(picks[4], 16, 2, 9)
    records = {r.asset: NS(valid=True, row=r) for r in rows+[old]}
    d.ready = {r.key: r for r in rows}
    d.validated.update(d.ready)
    chosen = d.rows(128, {old.key: old.asset}, records)
    assert len(chosen) == 5 and chosen[old.key] == old
    assert sum(r.weight for r in chosen.values()) < 103*MiB
    d.ready = chosen
    assert (old.key, 18) in d.no_room
    assert not d.rank(1, 128, 98, cached_only={(old.key, 18): old.asset})
    d.update(V, opts, 100.)
    assert (old.key, 18) in d.no_room
    d.update(replace(V, heading=10), opts, 101.)
    assert (old.key, 18) not in d.no_room
    assert d.rank(101, 128, 98, cached_only={(old.key, 18): old.asset})[0][1] == 18


def test_cached_demand_bypasses_unavailable_network_and_ages_retries():
    d = Demand(False)
    d.update(V, O, 10.)
    target = list(d.picks)[12]
    cache = {(target, 16): bytes(16)}
    assert d.rank(10., 512, 5, cached_only=cache)[0][0].key == target
    d.failure(target, 16, "Retry", 10.)
    assert not d.rank(11., 512, 4, cached_only=cache)
    assert d.rank(12., 512, 4, cached_only=cache)
    d.failure(target, 16, "Missing", 12.)
    assert not d.rank(911., 512, 4, cached_only=cache)
    assert d.rank(912., 512, 4, cached_only=cache)
    assert not d.rank(999., 512, 512)


def test_hard_stops_and_delayed_quality_recovery():
    g = Governor()
    for t in range(21):
        g.observe(t, V, "", {"cpu": ["exact_rows"]}, t, True)
    assert g.state == "constrained" and g.level == 3 and g.far_fraction == pytest.approx(.81)
    assert g.losses == 2
    for t in range(21, 51):
        g.observe(t, V, "", {}, 0, True)
    assert g.level == 3
    g.observe(51., V, "", {}, 0, True)
    assert g.level == 2
    for t in range(1, 10):
        g.observe(51+.25*t, replace(V, frame_ms=29), "", {}, 0, True)
    assert g.level == 3 and g.delay == 60
    g.observe(55, V, "", {"cpu": ["memory reserve"]}, 0, True)
    assert g.state == "critical"
    g.observe(56, replace(V, flags=3), "Paused or replaying", {}, 0, True)
    assert g.state == "idle" and not g.frames


def test_fixed_frame_cap_recovers_without_oscillation():
    g = Governor()
    capped = replace(V, frame_ms=33.333)
    g.observe(0., capped, "", {"disk": ["disk_brake"]}, 0, True)
    for t in range(1, 2401):
        g.observe(t/4, capped, "", {}, 0, True)
    assert (g.level, g.state, g.delay) == (0, "normal", 30)
    assert g.transitions < 6 and len(g.frames) == 40
