"""Camera selection, resource recovery and admission of useful work."""
from dataclasses import replace
import math
from types import SimpleNamespace as NS

import pytest

from autoortho.tests.photo_curl import MockCurl

from autoortho.photogrammetry.adaptive import Governor
from autoortho.photogrammetry.demand import UPLOAD_QUEUE, Demand
from autoortho.photogrammetry.geo import Cell, distance
from autoortho.photogrammetry.options import MiB, Options
from autoortho.photogrammetry.planner import Planner, _lookahead, select
from autoortho.photogrammetry.protocol import Row, View

V = View(1, 10, 9, 40.7484, -73.9857, 365, 10, 350, 30, -12, 0, 70, 17,
         40.7484, -73.9857, 350, 0, 30, 365, 1920, 1080, 0, 0, 0, 0, 0, 0, 0, 0)
O = Options(enabled=True)


def test_camera_controls_coverage_and_safe_defaults():
    assert not Options.read(None).enabled
    # A pause or a replay still has a camera, and the time to load for it.
    assert select(replace(V, flags=3), O) == select(replace(V, flags=5), O) == select(V, O)
    assert select(replace(V, flags=0), O) == select(replace(V, flags=2), O) == ()
    low = Options.read(dict(quality="low")).effective()
    assert (low.max_cells, low.far_m, low.max_level) == (160, 8000, 16)
    assert {p.level for p in select(V, low)} == {16}
    high = Options.read(dict(quality="high")).effective()
    assert (high.max_cells, high.far_m, high.max_level) == (800, 20000, 22)
    custom = Options.read(dict(quality="custom", near_m=7000, far_m=3000,
                               graphics_budget_mb=-1, max_level=23, storage_gb="bad"))
    assert (custom.near_m, custom.far_m, custom.graphics_budget_mb) == (6000, 6000, 0)
    assert custom.max_level == 16 and custom.storage_gb == 0
    for depth in (21, 22):
        assert Options.read(dict(quality="custom", max_level=depth)).effective().max_level == depth
        assert Options.read(dict(quality="medium", max_level=depth)).effective().max_level == 20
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


def test_attached_track_detached_camera():
    v = replace(V, speed=120, track=90)
    assert _lookahead(v, V, O.near_m) == pytest.approx((3000, 0, 120))
    far = replace(v, lat=41, lon=-72)
    assert _lookahead(far, v, O.near_m) == (0, 0, 0)
    x, y, speed = _lookahead(replace(far, lat=41.001, sim_time=11), far, O.near_m)
    assert x == 0 and 1050 < y < 1150 and 105 < speed < 115


def test_replanning_hysteresis_and_pause():
    planner = Planner()
    assert planner.update(V, O, 1., {})
    same = planner.picks
    assert not planner.update(replace(V, heading=32), O, 4., {}) and planner.picks is same
    assert planner.update(replace(V, heading=45), O, 5., {})
    assert planner.update(replace(V, lat=V.lat+.001), O, 6., {})
    assert not planner.update(replace(V, flags=2), O, 7., {})
    assert planner.update(V, O, 8., {})
    assert not planner.update(V, O, 100., {})
    assert planner.update(replace(V, epoch=12), O, 101., {})


def row(pick, level=16, size=1, asset=1):
    return Row(pick.key, asset.to_bytes(16, "little"), pick.cell.lat, pick.cell.lon,
               5., level, MiB//4, size*MiB - MiB//4, 40)


MMMX = replace(V, lat=19.43544, lon=-99.08530, agl=350, altitude=2580, heading=0,
               aircraft_lat=19.43544, aircraft_lon=-99.08530, aircraft_alt=2580, track=0)


def test_turn_buffer_keeps_coarse_coverage_and_existing_detail():
    front = {p.key: p for p in select(MMMX, O)}
    low = select(MMMX, replace(O, max_level=16))
    assert list(front) == [p.key for p in low]
    assert all(p.level == 18 for p in front.values() if p.distance < 600)
    rear = [p for p in front.values() if 700 < p.distance < 1450 and
            p.cell.lat < MMMX.lat-.008 and abs(p.cell.lon-MMMX.lon) < .005]
    assert rear and all(p.level == 16 and p.texture == 512 for p in rear)
    for turn in (replace(MMMX, heading=180), replace(MMMX, pitch=-85)):
        target = {p.key: p for p in select(turn, O)}
        assert all(target[p.key].level == 18 for p in rear)
    demand = Demand(False)
    existing = row(rear[0], level=18)
    demand.ready[existing.key] = existing
    demand.validated.add(existing.key)
    demand.update(MMMX, O, 1.)
    chosen = demand.rows(512, {existing.key: existing.asset},
                         {existing.asset: NS(valid=True, row=existing)})
    assert chosen[existing.key] == existing
    assert all(p.key != existing.key for p, _ in demand.rank(1., 512, 0))


@pytest.mark.usefixtures("by_camera")
def test_planner_refreshes_for_ground_height_and_screen_aspect():
    d = Demand(False)
    assert d.update(MMMX, O, 0.)
    initial = list(d.picks.values())
    assert any(p.texture == 2048 for p in initial)
    # The camera altitude can stay fixed while terrain elevation changes.
    d.no_room.add((initial[0].key, 18))
    high = replace(MMMX, agl=1800)
    assert d.update(high, O, .25) and not d.no_room
    assert not any(p.texture == 2048 for p in d.picks.values())
    assert not d.update(replace(high, height=1090, agl=1801), O, .5)
    before = sum(p.level == 18 for p in d.picks.values())
    assert d.update(replace(high, height=2700), O, .75)
    assert sum(p.level == 18 for p in d.picks.values()) > before


@pytest.mark.parametrize("fov", [30, 70, 110])
@pytest.mark.parametrize("pitch", [0, -35, -85])
def test_detail_sector_preserves_screen_corners_at_any_roll(fov, pitch):
    import math
    import numpy as np
    from autoortho.photogrammetry.planner import _detail_sector

    # Sample rays through the entire viewport, including a 90-degree bank.
    # No footprint margin or nearby ring can conceal a missed corner.
    width = math.tan(math.radians(fov/2))
    height = width * MMMX.height / MMMX.width
    tilt = math.radians(pitch)
    rays = []
    for bank in range(-180, 180, 15):
        a = math.radians(bank)
        for x in (-width, 0, width):
            for y in (-height, 0, height):
                side = x*math.cos(a) - y*math.sin(a)
                up = x*math.sin(a) + y*math.cos(a)
                rays.append((math.cos(tilt)-up*math.sin(tilt), abs(side)))
    forward, side = np.array(rays).T
    view = replace(MMMX, pitch=pitch, fov=fov)
    assert np.all(_detail_sector(view, math.radians(fov/2 + 4), forward, side, 0., 2000.))


@pytest.mark.parametrize("turns,blocks", [
    ((180,)*8, 3),                 # A sustained turn cancels after half a second.
    ((180, 0, 0, 0, 0, 0, 0, 0), 8),
    ((180, 180, 0, 180, 180, 180, 180, 180), 6),  # Returning resets the clock.
])
@pytest.mark.usefixtures("by_camera")
def test_detail_transfer_during_turn(tmp_path, turns, blocks):
    from contextlib import closing
    import httpx
    from autoortho.photogrammetry.builder import Job, Outcome
    from autoortho.photogrammetry.rocktree import Deferred, Transport
    from autoortho.photogrammetry.session import Session
    from tools.photogrammetry.flight_report import summarize

    chunk = 16384

    class Stream(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            for _ in turns:
                yield b"x"*chunk

        def close(self):
            self.closed = True

    with closing(Session(tmp_path, ())) as s:
        s.demand.update(MMMX, O, 0.)
        p = next(p for p in s.demand.picks.values() if p.level == 18 and p.distance > 2100)
        base = s.demand.ready[p.key] = row(p)
        s.demand.validated.add(p.key)
        s.job = s.builder.current = Job(s.generation, p, 18, p.texture, None)
        s.builder.stage = "receiving"
        s.gate.clock = lambda: 1.
        s.gate.allow(True)
        total = len(turns)*chunk
        assert s.gate.apply(1, 1., {}, total)
        stream = Stream()

        def receive(n):
            s.gate.receive(n)
            tick = s.gate.transferred // chunk
            view = replace(MMMX, heading=turns[tick-1], seq=tick+1, sim_time=10+tick/4)
            s.demand.update(view, O, tick/4)
            assert p.key in s.demand.picks
            s._review_work(tick/4)

        mock = MockCurl(lambda req: httpx.Response(
            200, stream=stream, headers={"Content-Length": str(total)}))
        tx = s.builder.transport = Transport(s.builder._read, receive, mock)
        if blocks < len(turns):
            with pytest.raises(Deferred, match="View superseded"):
                tx("NodeData/pb=!1m2")
            s.builder.results.put_nowait(Outcome(s.job, error="Deferred"))
            s._collect()
            assert s.job is None and not s.demand.retries
        else:
            assert len(tx("NodeData/pb=!1m2")) == total
        assert stream.closed and tx.requests == 1
        assert s.gate.transferred == tx.bytes == blocks*chunk
        assert s.demand.ready[p.key] == base and p.key in s.demand.validated
        report = summarize([s.status()])
        assert report["outside_cancels"] == 0
        assert report["detail_cancels"] == int(blocks < len(turns))
        assert report["bytes_before_cancel"] == (blocks*chunk if blocks < len(turns) else 0)


def test_camera_cancel_preserves_local_and_protection_work(tmp_path):
    from contextlib import closing
    from autoortho.photogrammetry.builder import Job
    from autoortho.photogrammetry.session import Session

    with closing(Session(tmp_path, ())) as s:
        s.demand.update(MMMX, O, 0.)
        p = next(iter(s.demand.picks.values()))
        s.demand.picks[p.key] = replace(p, level=16)
        s.demand.ready[p.key] = row(p)
        s.job = Job(1, p, 18, 1024, None)
        s.builder.stage = "receiving"
        s._review_work(1.)
        s._review_work(2.)
        assert not s.job.cancel.is_set()  # Inherited revision needs revalidation.
        s.demand.validated.add(p.key)
        s.probe = p, 18, 0.
        for stage, cache_only in (("receiving", True), ("converting", False), ("publishing", False)):
            s.job.cache_only = cache_only
            s.builder.stage = stage
            s._review_work(3.)
            s._review_work(4.)
            assert not s.job.cancel.is_set() and s.probe is None
        s.builder.stage = "receiving"
        s.job.level = 16
        s._review_work(5.)
        s._review_work(6.)
        assert not s.job.cancel.is_set()
        s.demand.picks.clear()
        s._review_work(7.)
        s._review_work(7.1)
        assert s.job.cancel.is_set() and s.outside_cancels == 1 and s.detail_cancels == 0


def test_display_overlap_and_no_idle_retry_loop():
    d = Demand(False)
    opts = replace(O, quality="custom", graphics_budget_mb=128)
    d.update(V, opts, 0.)
    picks = sorted((p for p in d.picks.values() if p.level == 18), key=lambda p: (p.keep, p.key))
    # Far enough apart to keep their order.
    picks = [min(picks, key=lambda p, at=picks[-1].keep*i/4: abs(p.keep-at)) for i in range(5)]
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
    g.observe(56, replace(V, flags=2), "Waiting for X-Plane scenery", {}, 0, True)
    assert g.state == "idle" and not g.frames


def test_startup_cannot_permanently_cap_nearest_textures_or_expand_requests():
    g = Governor()
    for t in range(35):
        g.observe(t, V, "", {"disk": ["row_queue_bytes"]}, 0, True)
    # The MMMX backlog finished with a write after the last row left the queue.
    g.observe(35., V, "", {"disk": ["row_writing"]}, 0, True)
    assert g.level == 3 and not g.startup_detail(35.)
    for t in range(36, 39):
        g.observe(t, V, "", {"disk": ["settling"] if t < 38 else []}, 0, True)
    assert g.startup_detail(38.) and g.level == 3
    d = Demand(False)
    d.update(V, O, 0.)
    picks = list(d.picks.values())
    d.ready = {p.key: row(p) for p in picks}
    d.validated.update(d.ready)
    prior = d.rank(38., 512, 25, True, g.far_fraction)
    after = d.rank(38., 512, 25, True, g.far_fraction, startup_detail=True)
    assert [(p.key, l) for p, l in after] == [(p.key, l) for p, l in prior]
    assert prior[0][0].texture == 1024 and after[0][0].texture == 2048
    assert not d.rank(38., 512, 25, True, g.far_fraction, {}, startup_detail=True)
    for limit in [501., 1550.]:
        d.picks = {p.key: p for p in picks if p.distance >= limit}
        result = d.rank(38., 512, 25, True, g.far_fraction, startup_detail=True)
        if limit > O.near_m/2:
            assert not result
        else:
            assert result and all(p.texture == 1024 for p, _ in result)
    g.observe(39., replace(V, active=1), "", {"disk": ["row_queue_bytes"]}, 0, True)
    for t in range(40, 48):
        g.observe(t, V, "", {}, 0, True)
    assert not g.startup_detail(47.)


@pytest.mark.parametrize("block", ["memory reserve", "CPU reserve", "live_build", "disk_brake"])
def test_real_pressure_excludes_startup_detail(block):
    g = Governor()
    for t in range(11):
        g.observe(t, V, "", {"cpu": [block]}, 0, True)
    for t in range(11, 20):
        g.observe(t, V, "", {}, 0, True)
    assert g.level and not g.startup_detail(19.)


@pytest.mark.parametrize("change", ["frame", "placement", "job"])
def test_startup_detail_ends_when_models_or_frame_time_are_at_risk(change):
    g = Governor()
    for t in range(7):
        g.observe(t, V, "", {"disk": ["row_writing"]}, 0, True)
    view = replace(V, placements=1) if change == "placement" else V
    guard = "Protecting simulator frame time" if change == "frame" else ""
    g.observe(7., view, guard, {"disk": ["row_writing"]}, .1 if change == "job" else 0, True)
    for t in range(8, 15):
        g.observe(t, V, "", {}, 0, True)
    assert g.level and not g.startup_detail(14.)


def test_use_larger_atlas_only_when_warranted_by_projected_size():
    medium = replace(V, width=1920, lat=19.42202, lon=-99.08051, heading=31, agl=5)
    picks = select(medium, O)
    detail = [p for p in picks if p.level == 18]
    assert {p.texture for p in detail} == {1024, 2048}
    assert all(p.distance < 1100 for p in detail if p.texture == 2048)
    assert all(p.texture == 512 for p in picks if p.level == 16)
    assert [p.key for p in picks] == [p.key for p in select(replace(medium, width=3840), O)]
    planner = Planner()
    assert planner.update(medium, O, 1., {})
    assert planner.update(replace(medium, width=3840), O, 2., {})


def test_fixed_frame_cap_recovers_without_oscillation():
    g = Governor()
    capped = replace(V, frame_ms=33.333)
    g.observe(0., capped, "", {"disk": ["disk_brake"]}, 0, True)
    for t in range(1, 2401):
        g.observe(t/4, capped, "", {}, 0, True)
    assert (g.level, g.state, g.delay) == (0, "normal", 30)
    assert g.transitions < 6 and len(g.frames) == 40


def test_return_uses_local_detail_without_bypassing_limits():
    d = Demand(False)
    d.update(V, O, 0.)
    p = next(iter(d.picks.values()))
    assert p.level == 18
    d.picks = {p.key: p}
    cache = {(p.key, 18): b"x"*16}
    assert d.rank(1., 512, 0, cached_only=cache) == [(p, 18)]
    assert d.rank(1., 512, 0, local=cache) == [(p, 18)]
    assert d.rank(1., 512, 0) == [(p, 16)]
    assert d.rank(1., 512, 0, constrained=True, local=cache) == [(p, 16)]
    assert d.rank(1., 128, 110, local=cache) == [(p, 16)]
    assert not d.rank(1., 128, 110, cached_only=cache)
    d.no_room.add((p.key, 18))
    assert d.rank(1., 512, 0, local=cache) == [(p, 16)]
    d.no_room.clear()
    d.failure(p.key, 18, "Retry", 2.)
    assert d.rank(3., 512, 0, local=cache) == [(p, 16)]
    d.failure(p.key, 16, "Protected", 2.)
    assert not d.rank(5., 512, 0, local=cache)
    d.retries.clear()
    d.picks[p.key] = replace(p, remaining_s=3.)
    assert d.rank(6., 512, 0, local=cache)[0][1] == 16
    d.picks[p.key] = replace(p, level=16)
    assert d.rank(7., 512, 0, local=cache)[0][1] == 16


def test_a_fault_of_ours_does_not_hide_an_area_for_a_quarter_of_an_hour():
    d = Demand(False)
    d.failure(5, 16, "Invalid", 100.)
    assert d.retries[5, 16][0] == 102.
    d.failure(5, 16, "Invalid", 102.)
    assert d.retries[5, 16][0] == 112.
    d.failure(6, 16, "Unavailable", 100.)
    assert d.retries[6, 16][0] == 1000.


def test_a_saved_hole_shows_its_small_model_first_behind_a_long_upload_queue():
    d = Demand(False)
    d.update(V, O, 0.)
    p = next(iter(d.picks.values()))
    d.picks = {p.key: p}
    both = {(p.key, 18): b"x"*16, (p.key, 16): b"y"*16}
    assert d.rank(1., 512, 0, local=both, queued=UPLOAD_QUEUE-1) == [(p, 18)]
    assert d.rank(1., 512, 0, local=both, queued=UPLOAD_QUEUE) == [(p, 16)]
    # Never fetch a small model just to shorten the queue.
    assert d.rank(1., 512, 0, local={(p.key, 18): b"x"*16}, queued=UPLOAD_QUEUE) == [(p, 18)]

    # The detailed revision waits until the small one is on screen.
    row = Row(p.key, b"y"*16, p.cell.lat, p.cell.lon, 0., 16, 174904, 1000, 500)
    d.ready, d.validated = {p.key: row}, {p.key}
    assert not d.rank(1., 512, 0, local=both, active={}, queued=UPLOAD_QUEUE)
    assert d.rank(1., 512, 0, local=both, active={p.key: row.asset}, queued=UPLOAD_QUEUE) == [(p, 18)]
    assert d.rank(1., 512, 0, local=both, active={}, queued=0) == [(p, 18)]


@pytest.mark.usefixtures("whole_cells")
def test_denial_drops_unusable_probe_but_keeps_local_reuse():
    from queue import Queue
    from unittest.mock import Mock
    from autoortho.photogrammetry.session import Session

    demand = Demand(False)
    demand.update(V, O, 0.)
    pick = next(iter(demand.picks.values()))
    demand.picks = {pick.key: pick}
    demand.rank = Mock(wraps=demand.rank)
    jobs = Queue()
    asset = b"x"*16
    session = NS(guard="", gate=NS(clear=lambda *args: True), job=None, probe=(pick, 16, 0.),
                 rank_after=0., _ask_terrain=Mock(), start=0., view=V, graphics=512, governor=Governor(),
                 builder=NS(jobs=jobs, transport=None), synthetic=False, denied="Google HTTP 403",
                 persistent=None,
                 demand=demand, max_test_cells=0, cache={}, generation=1, await_publish={},
                 store=NS(records={asset: NS(valid=True)}, retired=set()), terrain={pick.key: object()},
                 state=None, _queued=lambda: 0, ahead_probes={}, fill_count=-1, fill_at=0.,
                 _land=lambda now: None, upcoming=(), sides={}, _room=lambda: False)
    session.builder.preparation, session.builder.wanted = None, ()
    Session._schedule(session, 1.)
    assert session.probe is None and jobs.empty()
    session._ask_terrain.assert_not_called()
    demand.rank.assert_not_called()
    # A later simulator snapshot can supply an existing verified revision.
    session.cache[pick.key, 18] = asset
    Session._schedule(session, 2.)
    job = jobs.get_nowait()
    assert job.cache_only and job.cached == asset and job.level == 18


@pytest.mark.usefixtures("whole_cells")
def test_stale_local_detail_falls_back_to_coarse_without_a_detail_download():
    from queue import Queue
    from autoortho.photogrammetry.session import Session
    from autoortho.photogrammetry.builder import Outcome

    d = Demand(False)
    d.update(V, O, 0.)
    p = next(iter(d.picks.values()))
    d.picks = {p.key: p}
    asset = b"x"*16
    jobs, results = Queue(), Queue()
    b = NS(jobs=jobs, results=results, damaged=Queue(), transport=None)
    s = NS(guard="", gate=NS(clear=lambda *args: True), job=None, probe=None, rank_after=0.,
           start=0., view=V, graphics=512, governor=Governor(), builder=b, synthetic=False,
           denied="", demand=d, max_test_cells=0, cache={(p.key, 18): asset}, generation=1,
           persistent=None,
           store=NS(records={asset: NS(valid=True)}, retired=set()), terrain={p.key: object()},
           await_publish={}, _land=lambda now: None, state=None, _queued=lambda: 0,
           ahead_probes={}, fill_count=-1, fill_at=0., upcoming=(), sides={}, _room=lambda: False)
    s._completed = lambda outcome: Session._completed(s, outcome)
    b.wanted = ()
    b.preparation = None
    Session._schedule(s, 1.)
    first = jobs.get_nowait()
    assert first.cached == asset and first.level == 18 and first.cache_only
    results.put_nowait(Outcome(first, error="CacheMiss"))
    Session._collect(s)
    assert not s.cache
    Session._schedule(s, 2.)
    fallback = jobs.get_nowait()
    assert fallback.level == 16 and not fallback.cached and not fallback.cache_only


def test_turn_pauses_only_new_requests_and_resumes_on_return(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Event
    from unittest.mock import patch
    import httpx
    from autoortho.photogrammetry.rocktree import Transport
    from autoortho.photogrammetry.session import Session
    from tools.photogrammetry.flight_report import summarize

    monkeypatch.setattr(Session, "_any_heading", lambda s: False)  # Work far away.
    with closing(Session(tmp_path, ())) as s:
        def see(seq, heading, pitch=-12):
            now = seq/4
            v = replace(MMMX, seq=seq, heading=heading, pitch=pitch)
            assert s._new_view(v, ("127.0.0.1", 42351), now)
            s.demand.update(v, O, now)
            s._review_work(now)

        gate = s.gate
        gate.allow(True)
        gate.clock = lambda: 1.
        assert gate.apply(1, 1., {}, 65536)
        see(1, 359)
        see(2, 1)
        assert not gate.starts_paused and s.turns == 0
        stop, waiting = Event(), Event()
        calls = []

        class Stream(httpx.SyncByteStream):
            def __iter__(self):
                yield b"x"*16384
                if len(calls) == 1:
                    see(3, 180)
                    assert gate.starts_paused
                yield b"y"*16384

        def reply(req):
            calls.append(1)
            return httpx.Response(200, stream=Stream(), headers={"Content-Length": "32768"})

        def wait(timeout):
            waiting.set()
            return original_wait(timeout)

        s.builder.transport = tx = Transport(
            lambda n: gate.check(stop, "network", amount=n), gate.receive, MockCurl(reply))
        assert len(tx("NodeData/pb=!1")) == 32768
        assert not gate.clear("network") and gate.clear("cpu", "disk")
        original_wait = gate.lock.wait
        with patch.object(gate.lock, "wait", wait), ThreadPoolExecutor(1) as pool:
            future = pool.submit(tx, "NodeData/pb=!2")
            try:
                assert waiting.wait(2)
                assert len(calls) == tx.requests == 1 and gate.needed() == 0
                see(4, 0)
                assert len(future.result(timeout=2)) == 32768
            finally:
                gate.cancel(stop)
        assert tx.requests == 2 and gate.transferred == 65536
        assert not gate.credit and not gate.starts_paused
        report = summarize([s.status()])
        assert report["turns"] == report["held_starts"] == 1
        see(5, 0, -70)
        assert gate.starts_paused
        see(6, 0, -70)
        assert gate.starts_paused
        see(7, 0, -70)
        assert not gate.starts_paused and s.turns == 2


@pytest.mark.usefixtures("by_camera")
def test_downgraded_upgrade_never_starts_next_request(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Event
    from unittest.mock import patch
    import httpx
    from autoortho.photogrammetry.builder import Job
    from autoortho.photogrammetry.rocktree import Transport, Deferred
    from autoortho.photogrammetry.session import Session

    with closing(Session(tmp_path, ())) as s:
        s.demand.update(MMMX, O, 0.)
        pick = next(p for p in s.demand.picks.values() if p.level == 18 and p.distance > 2100)
        s.demand.ready[pick.key] = row(pick)
        s.demand.validated.add(pick.key)
        s.job = s.builder.current = Job(1, pick, 18, 1024, None)
        s.builder.stage = "receiving"
        s.demand.update(replace(MMMX, heading=180), O, .25)
        s._review_work(.25)
        assert s.gate.starts_paused
        s.gate.allow(True)
        s.gate.clock = lambda: 1.
        assert s.gate.apply(1, 1., {}, 32768)
        waiting = Event()
        original_wait = s.gate.lock.wait

        def wait(timeout):
            waiting.set()
            return original_wait(timeout)

        s.builder.transport = tx = Transport(s.builder._read, s.gate.receive, MockCurl(
            lambda req: pytest.fail("stale request reached the transport")))
        with patch.object(s.gate.lock, "wait", wait), ThreadPoolExecutor(1) as pool:
            future = pool.submit(tx, "BulkMetadata/pb=!2")
            try:
                assert waiting.wait(2) and not s.gate.needed()
                s._review_work(.25)
                s._review_work(.5)
                assert not s.job.cancel.is_set() and not future.done()
                s._review_work(.75)
                with pytest.raises(Deferred, match="View superseded"):
                    future.result(timeout=2)
            finally:
                s._cancel()
        assert tx.requests == s.gate.transferred == 0 and not s.gate.starts_paused
        assert s.detail_cancels == 1 and s.gate.held_starts == 1


def test_first_moving_view_of_a_new_scenery_epoch_gets_loading_grace(tmp_path):
    from contextlib import closing
    from autoortho.photogrammetry.session import Session

    with closing(Session(tmp_path, ())) as s:
        for epoch in (1, 2):
            start = 100. * epoch
            view = replace(V, epoch=epoch, seq=epoch)
            assert s._new_view(view, ("127.0.0.1", 10001), start)
            assert (s.start, s.scene_start) == (100., start)  # Fast loading for each scene.
            g = s.governor
            for i in range(25):
                g.observe(start+i/4, view, "", {"disk": ["startup"]}, 0., True)
            assert g.level == 0     # Five seconds of loading before the first model.
            for i in range(25, 145):
                g.observe(start+i/4, view, "", {"disk": ["startup"]}, 0., True)
            assert g.level > 0     # A real, persistent backlog still counts.


def _frame_sample(i, average=8, worst=12, *, first=0, initial=8):
    # Every report covers a quarter of a second. frame_ms is the slowest
    # frame in that interval, not the average of all the frames in it.
    frames = int(250*(min(i, first)/initial + max(i-first, 0)/average))
    return replace(V, frames=frames, elapsed_us=i*250000, frame_ms=worst, active=20)


def test_intermittent_imagery_writes_do_not_hold_back_a_smooth_flight_for_minutes():
    g = Governor()
    for i in range(4*240):
        phase = i % 64
        busy = phase < 32
        g.observe(i/4, _frame_sample(i), "", {"disk": ["row_queue_bytes"]} if busy else {}, 0., True)
        if phase == 31:
            assert g.level and g.state == "constrained"
        if phase >= 44:
            assert not g.level


@pytest.mark.parametrize("slow", [False, True])
def test_recovery_distinguishes_loading_bursts_from_sustained_slow_frames(slow):
    g = Governor()
    # Force an ordinary release after a hard stop to test the probe on its own.
    for i in range(23, 145):
        g.observe(i/4, _frame_sample(i), "", {"disk": ["disk_brake"]} if i == 23 else {}, 0., True)
        if i < 144:
            assert g.level
    assert not g.level
    for i in range(145, 165):
        view = _frame_sample(i, 52 if slow else 11, 64 if slow else 21, first=144)
        g.observe(i/4, view, "", {}, 0., True)
    assert g.level == int(slow)
    assert g.delay == (60. if slow else 30.)


def test_real_contention_and_safety_stops_take_precedence_over_fast_frames():
    g = Governor()
    for i in range(120):
        g.observe(i/4, _frame_sample(i), "", {"network": ["live_network"]}, 0., True)
    assert g.level == 3 and g.live_pressure
    for i in range(120, 140):
        g.observe(i/4, _frame_sample(i), "", {"disk": ["settling"]}, 0., True)
        assert g.level == 3
    for i in range(140, 180):
        g.observe(i/4, _frame_sample(i), "", {"cpu": ["memory reserve"]}, 0., True)
        assert g.level and g.state == "critical"


def test_loading_screen_is_not_a_reason_to_load_less():
    startup = {"cpu": (), "network": ("startup", "row_writing"), "disk": ()}
    for seconds, level in ((12, 0), (40, 2)):
        g = Governor()
        g.observe(0., None, "", {}, 0., False)
        g.observe(1., MMMX, "Camera updates interrupted", {}, 0., False)
        for i in range(seconds*4):
            now = 50+i/4
            guard = "Protecting simulator frame time" if i < 12 else ""
            g.observe(now, MMMX, guard, startup, 0., True)
        assert (g.level > 0) == (level > 0)     # A lasting backlog still counts.
        now += .25
        g.observe(now, MMMX, "", {}, 0., True)
        assert g.state == "recovering"
        g.observe(now+2.1, MMMX, "", {}, 0., True)
        assert g.state == ("recovering" if level else "normal")


@pytest.mark.usefixtures("by_camera")
def test_turn_keeps_loading_what_is_needed_in_any_direction(tmp_path):
    from contextlib import closing
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry.builder import Job
    from autoortho.photogrammetry.session import Session, TURN_REACH

    with closing(Session(tmp_path, ())) as s:
        s.demand.update(MMMX, O, 0.)
        picks = sorted(s.demand.picks.values(), key=lambda p: p.distance)
        near, far = picks[0], next(p for p in picks if p.distance > TURN_REACH)
        s.view, s.last_view = MMMX, 0.

        def turn(pick, whole=True):
            s.turn_origin = MMMX
            s.job = pick and Job(1, pick, 16, 512, None, whole=whole)
            s._review_work(.1)
            return s.gate.starts_paused
        assert not turn(near) and not turn(None)
        assert turn(far)
        assert turn(near, whole=False)      # Selected branches depend on the view.
        # A quarter is ranked by use. Its area tells how far it is.
        assert not turn(replace(near, key=near.key | 257 << 32, distance=9e4))
        s.job = None


def test_gradual_pan_holds_until_stable_but_normal_flight_does_not(tmp_path, monkeypatch):
    from contextlib import closing
    from autoortho.photogrammetry.session import Session

    monkeypatch.setattr(Session, "_any_heading", lambda s: False)
    with closing(Session(tmp_path, ())) as s:
        def sample(seq, heading, **changes):
            now = seq/4
            view = replace(MMMX, heading=heading, seq=seq, **changes)
            assert s._new_view(view, ("127.0.0.1", 42351), now)
            s._review_work(now)
            return s.gate.starts_paused

        for seq in range(1, 10):
            assert not sample(seq, (350 + 2*seq) % 360)
        assert not sample(10, 20)
        for seq, heading in enumerate((32, 41, 50, 59, 59), 11):
            assert sample(seq, heading)
        assert "Camera turning" in s.status()["message"]
        assert not sample(16, 60)
        assert not sample(17, 60)
        assert sample(18, 140)
        assert not sample(19, 240, epoch=MMMX.epoch+1)
        assert s.turns == 2 and not s.recent_angles


@pytest.mark.parametrize("profile", ["runway", "final", "circuit"])
def test_low_flight_keeps_loading_with_only_the_other_guards(tmp_path, profile):
    """Flying low and slow is how buildings are looked at. Only real load may pause it."""
    from contextlib import closing
    from autoortho.photogrammetry.protocol import State
    from autoortho.photogrammetry.session import Session
    height = dict(runway=lambda i: 1., final=lambda i: max(1., 200-3.*i), circuit=lambda i: 90.)[profile]
    with closing(Session(tmp_path, ())) as s:
        s.options, s.graphics = O, 512
        for i in range(80):
            t = 100+i*.25
            v = replace(V, seq=i+1, aircraft_agl=height(i), aircraft_alt=100+height(i), speed=35)
            assert s._new_view(v, ("127.0.0.1", 10001), t)
            s.state = State(0, v.epoch, 1, {}, {}, {})
            s.gate.stamp = t
            assert not s._budget(t)
        s.slow_until, s.slow_since = t+.5, t-1
        assert not s._budget(t)  # One slow frame, or a few.
        s.slow_since = t-5
        assert s._budget(t) == "Protecting simulator frame time"
        s.slow_until, s.graphics = t, 0
        assert s._budget(t) == "Graphics budget unavailable"
        s.graphics = 512
        assert s._budget(t+1.7) == "Waiting for AutoOrtho"


def test_the_beat_of_x_plane_does_not_touch_the_download(tmp_path):
    """Every ten seconds a long frame, and a few more after it. The download ran at a tenth for half of the flight."""
    from contextlib import closing
    from autoortho.photogrammetry.protocol import State
    from autoortho.photogrammetry.session import MAX_STREAMS, Session, SLOW_S
    with closing(Session(tmp_path, ())) as s:
        s.options, s.graphics = O, 4096

        def frame(i, ms):
            t = 100+i/8
            assert s._new_view(replace(V, seq=i+1, frame_ms=ms), ("127.0.0.1", 10001), t)
            s.state = State(0, V.epoch, 1, {}, {}, {})
            s.gate.stamp = t
            s.guard = s._budget(t)
            s.governor.observe(t, s.view, s.guard, {}, 0, True)
            return s._stream_cap(math.inf), s.guard

        for i in range(480):
            ms = {0: 70., 2: 48., 4: 45., 6: 43.}.get(i % 80, 15.)
            assert frame(i, ms) == (MAX_STREAMS, "")
        assert s.governor.p95 <= 70 and not s.governor.level
        # Too slow all the time is another matter.
        seen = [frame(480+i, 70.) for i in range(80)]
        assert seen[int(8*SLOW_S)-1] == (MAX_STREAMS, "") and seen[-1] == (1, "Protecting simulator frame time")
        s.guard = ""
        s.governor.level = 0
        assert [s._stream_cap(rate) for rate in (2, 6, 12, 20, 30, 100)] == [1, 2, 4, 8, 16, MAX_STREAMS]
        s.governor.level = 1
        assert s._stream_cap(math.inf) == 1


def test_visible_local_hole_precedes_rechecking_a_turn_buffer(by_camera):
    d = Demand(False)
    d.update(V, O, 0.)
    a, b, c = list(d.picks.values())[:3]
    ring = replace(a, share=0., score=100., level=18)
    edge = replace(b, share=.003, score=900., level=18)
    nearest = replace(c, share=.22, score=-500., level=18)
    d.picks = {p.key: p for p in (nearest, ring, edge)}
    cache = {(p.key, 18): bytes(16) for p in d.picks.values()}
    assert d.rank(1., 512, 0, cached_only=cache) == [(nearest, 18), (edge, 18), (ring, 18)]
    assert d.rank(1., 512, 0) == [(nearest, 16), (ring, 16), (edge, 16)]
    d.no_room.add((edge.key, 18))
    assert d.rank(1., 512, 0, cached_only=cache) == [(nearest, 18), (ring, 18)]


@pytest.mark.parametrize("fault", [
    "", "pressure", "critical", "guard", "veto", "missing", "regression",
    "slow", "idle", "retry", "prolonged", "unseen", "new_block",
])
def test_short_scenery_load_needs_healthy_frame_samples_and_full_quiet(fault):
    v = replace(V, active=2, placements=5)
    g = Governor()
    for i in range(20):
        g.observe(i*.25, v, "", {}, 0, fault != "unseen")
    block = "live_network" if fault == "pressure" else "memory reserve" if fault == "critical" else "startup"
    guard = "Protecting simulator frame time" if fault == "guard" else ""
    stop = 16 if fault == "prolonged" else 11
    for i in range(5*4, stop*4):
        g.observe(i*.25, v, guard, {"network": [block]}, 0, fault != "unseen")
        assert not g.resume_detail
    assert g.level >= 1
    if fault == "retry":
        g.delay = 60.
    if fault == "idle":
        g.observe(stop-.1, None, "", {}, 0, False)
    for i in range(8):
        g.observe(stop+i*.25, v, "", {"network": ["settling"]}, 0, True)
        assert not g.resume_detail
    for i in range(21):
        ms = 20 if fault == "regression" else 45 if fault == "slow" and i == 14 else 17
        blocked = fault == "veto" or (fault == "new_block" and i == 18)
        g.observe(stop+2+i*.25, replace(v, frame_ms=ms), "",
                  {"cpu": ["settling"]} if blocked else {}, 0, fault != "missing")
        assert g.resume_detail == (not fault and i == 20)
        assert g.state == "recovering" and g.level >= 1
    g.observe(stop+7.25, v, "", {"disk": ["row_writing"]}, 0, True)
    assert not g.resume_detail
