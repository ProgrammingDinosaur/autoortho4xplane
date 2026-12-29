"""Fill the view first, keep every stage busy and prepare before the first camera."""
from collections import OrderedDict, deque
from contextlib import closing
from dataclasses import replace
import os
from queue import Queue
import select
import time
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho.photogrammetry import protocol as wire
from autoortho.photogrammetry import rocktree as r
from autoortho.photogrammetry.airports import Airports
from autoortho.photogrammetry.builder import NEARBY, Builder, Preparation
from autoortho.photogrammetry.coordination import CHUNK, MAX_CREDIT, Gate
from autoortho.photogrammetry.demand import FILLED, Demand, DetailState
from autoortho.photogrammetry.detail import REACH, around
from autoortho.photogrammetry.geo import Cell, distance
from autoortho.photogrammetry.options import MiB
from autoortho.photogrammetry.planner import select as select_cells
from autoortho.photogrammetry.rocktree import Unavailable
from autoortho.photogrammetry.session import OPENING_QUIET, UPLOAD_PACE, Session
from autoortho.tests.test_photogrammetry_planner import O, V
from autoortho.tests.test_photogrammetry_plugin import Peer, row
from autoortho.tests.test_photogrammetry_refinement import CELL, CUSTOM, FLAT, VIEW
from autoortho.tests.test_photogrammetry_waves import city, equal, family, mesh, source, tls  # noqa: F401
from tools.photogrammetry.host import Host

QUIET = dict(network=[], cpu=[], disk=[])
needs_plugin = pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"),
                                  reason="Needs the plugin built against the SDK stub")


@pytest.fixture
def demand():
    d = Demand(False)
    d.update(replace(V, agl=350., pitch=-12., width=1920, height=1080), O, 0.)
    return d


def show(d, picks, level=16):
    for p in picks:
        d.ready[p.key] = NS(level=level, asset=p.key.to_bytes(16, "big"))
        d.validated.add(p.key)


def test_missing_counts_only_ground_that_can_still_be_filled(demand):
    seen = [p for p in demand.picks.values() if p.share]
    total = sum(p.share for p in seen)
    assert demand.missing(1.) == 1.
    show(demand, seen[:5])
    assert demand.missing(1.2) == pytest.approx(1-sum(p.share for p in seen[:5])/total)
    # No mesh, no room and a failure waiting for its retry can fill nothing.
    demand.empty.add(seen[5].key)
    demand.no_room.add((seen[6].key, seen[6].cell.level))
    demand.failure(seen[7].key, seen[7].cell.level, "ValueError", 1.)
    rest = total-sum(p.share for p in seen[5:8])
    assert demand.missing(1.4) == pytest.approx(1-sum(p.share for p in seen[:5])/rest)
    show(demand, seen)
    assert demand.missing(1.6) == 0.


def test_missing_learns_empty_cells_within_a_bounded_number_of_checks(demand):
    calls = []
    cover = NS(expires=9., epoch=4, excludes=lambda cell: calls.append(cell) or True)
    demand.coverage_epoch = 4
    demand.missing(1., cover)
    assert len(calls) == 24 == len(demand.empty)
    demand.coverage_epoch = 3  # Another source revision proves nothing.
    demand.missing(1., cover)
    assert len(calls) == 24


def test_only_the_nearest_building_may_start_before_the_view_is_full(demand):
    seen = sorted((p for p in demand.picks.values() if p.share), key=lambda p: -p.share)
    near = [replace(p, distance=400., share=.05-.01*i, level=18) for i, p in enumerate(seen[:3])]
    choices = [(p, 18) for p in near]
    show(demand, near)
    assert demand.opening(choices, .1) is None  # Too little ground around it.
    show(demand, seen[:8])
    assert demand.opening(choices, .1) is near[0]
    assert demand.opening(choices, .2) is None
    assert demand.opening(choices, .1, {(near[0].key, 18)}) is near[1]
    assert demand.opening([(replace(near[0], distance=900.), 18)], .1) is None
    demand.picks.update({p.key: p for p in near})
    demand.ready[near[1].key].level = 18
    assert demand.opening(choices, .1) is None  # One was given already.
    assert 0 < FILLED < .12
    # A second one follows only if it covers more than all remaining gaps.
    demand.visible = .8
    large = [(replace(near[0], share=.09), 18)]
    assert demand.opening(large, .1) is large[0][0]
    demand.visible = 1.
    assert demand.opening(large, .1) is None
    assert not demand.outweighs(large[0][0], .13)  # The view is still too empty.
    assert not demand.outweighs(replace(near[0], share=.04), 0.)


KEY = next(p.key for p in select_cells(VIEW, CUSTOM) if p.cell == CELL)


@pytest.fixture
def gaps(tmp_path):
    """One close building on screen, with small gaps still open around it."""
    with closing(Session(tmp_path, ())) as s:
        s.options, s.view, s.graphics, s.generation, s.start = CUSTOM, VIEW, 512, 1, 1.
        s.governor.state = "normal"
        gate, real, store, jobs = s.gate, s.builder, s.store, Queue()
        s.gate = NS(clear=lambda *a, **kw: True, starts_paused=False, cancel=lambda event: event.set())
        s._ask_terrain = s._start_side = lambda *a: None
        s.demand.update(VIEW, CUSTOM, 1.)
        block = s.demand.picks[KEY]
        near = sorted((p for p in s.demand.picks.values() if p.key != KEY), key=lambda p: p.distance)[:20]
        rest = [replace(p, level=16, texture=512, share=.05 if i < 8 else .004, distance=2000.)
                for i, p in enumerate(near)]
        s.demand.picks = {p.key: p for p in rest}

        def put(share):
            pick = s.demand.picks[KEY] = replace(block, level=18, texture=2048, share=share, distance=200.)
            show(s.demand, [pick, *rest[:8]])
            row = s.demand.ready[KEY]
            s.demand.coarse_samples[KEY] = row.asset, np.ones((6, 4)), None
            s.state = NS(active={k: r.asset for k, r in s.demand.ready.items()}, pending={})
            return pick

        s.terrain = {k: FLAT for k in (KEY, *s.demand.picks)}
        s._coarse_targets = lambda pick: ((9, 11), ())
        s._preview_target = lambda *a: ()
        s._queued = lambda: 0
        s.builder = NS(jobs=jobs, transport=None, stage="idle", preparation=None, staged=(), coverage=None)
        try:
            yield s, put, jobs
        finally:
            s.gate, s.builder, s.store = gate, real, store


@pytest.mark.usefixtures("whole_cells")
@pytest.mark.parametrize("share", [.3, .03])
def test_first_building_keeps_its_quick_pass_while_the_view_fills(gaps, share):
    s, put, jobs = gaps
    put(share)
    s._schedule(5.)
    job = jobs.get_nowait()
    assert job.pick.cell == CELL and job.level == 18
    # Without the preview there is no wider second pass later.
    assert job.preview == job.focus == (9, 11)
    # It shares the connection unless it is larger than all the gaps.
    assert bool(job.companions) == (share == .03)
    assert CELL not in job.companions


@pytest.mark.usefixtures("whole_cells")
def test_first_building_waits_until_its_detail_is_allowed(gaps):
    s, put, jobs = gaps
    put(.3)
    s.governor.state, s.governor.quiet_since = "recovering", 5.
    s._schedule(5.+OPENING_QUIET-.1)
    assert jobs.get_nowait().level == 16  # The view keeps filling meanwhile.
    s.job, s.rank_after = None, 0.
    s._schedule(5.+OPENING_QUIET+.1)
    job = jobs.get_nowait()
    assert job.level == 18 and job.preview


@pytest.mark.usefixtures("whole_cells")
@pytest.mark.parametrize("case", ["large", "small", "loading", "equal", "sliver"])
def test_wider_pass_of_a_large_building_precedes_the_last_gaps(gaps, case):
    s, put, jobs = gaps
    pick = put(.03 if case == "small" else .3)
    row = s.demand.ready[KEY]
    row.level = 18
    s.cache[KEY, 18] = row.asset
    s.store = NS(records={row.asset: NS(valid=True)}, retired=set())
    detail = r.Refinement((9, 11), preview=(9, 11), work=[None])
    detail.branches = {9: None, 11: None}
    state = s.demand.detail_history[KEY] = DetailState(row.asset, detail, None, (9, 11), (), rendered=VIEW)
    state.adjacent = ((1, 2),)
    state.candidate = ("fill",)  # Selected for longer than the settling time.
    s._focus = lambda pick, resuming=False: (9, 11)
    state.projection = VIEW, pick, (9, 11), (), False
    if case == "loading":
        s.state.pending[KEY] = bytes(16)
    else:
        s.state.pending[1] = bytes(16)  # Another model on its way is no obstacle.
    s.view = replace(VIEW, pending=1)
    if case in ("equal", "sliver"):
        other = next(p for p in s.demand.picks.values() if p.key != KEY and p.key in s.demand.ready)
        s.demand.picks[other.key] = replace(other, level=18, texture=2048, distance=300.,
                                            share=.1 if case == "equal" else .06)
    s._schedule(5.)
    job = jobs.get_nowait()
    if case in ("large", "sliver"):
        assert job.pick.key == KEY and job.expand and job.promotion is detail
        assert job.window_adjacent == state.adjacent and not job.companions
    else:
        assert job.pick.key != KEY and not job.promotion


@pytest.mark.usefixtures("whole_cells")
@pytest.mark.parametrize("case", ["interrupted", "small", "far", "unsettled", "complete"])
def test_interrupted_large_building_is_finished_in_the_cautious_period(gaps, case):
    """The second half of the hotel, 256 m away, stayed coarse for 40 s."""
    s, put, jobs = gaps
    put(.3)
    pick = s.demand.picks[KEY] = replace(s.demand.picks[KEY], distance=400. if case == "far" else 256.,
                                         share=.09 if case == "small" else .3)
    row = s.demand.ready[KEY]
    row.level = 18
    s.cache[KEY, 18] = row.asset
    s.store = NS(records={row.asset: NS(valid=True)}, retired=set())
    detail = r.Refinement((9, 11), preview=() if case == "complete" else (9, 11), work=[None])
    detail.branches = {9: None, 11: None}
    state = s.demand.detail_history[KEY] = DetailState(row.asset, detail, None, (9, 11), (), rendered=VIEW)
    state.candidate = ("fill",)
    state.projection = VIEW, pick, (9, 11), (), False
    s.governor.state, s.governor.level, s.governor.resume_detail = "recovering", 1, case != "unsettled"
    s._schedule(5.)
    job = jobs.get_nowait()
    assert (job.pick.key == KEY and job.expand and job.resuming) == (case == "interrupted")
    assert s.resumed_promotions == int(case == "interrupted")


def test_first_terrain_request_never_overflows_the_shared_list(demand):
    picks = list(demand.picks.values())
    s = NS(serial=0, probe=None, probe_id=0, ahead_probes=OrderedDict())
    full = wire.MAX_GRIDS
    for p in picks[:full]:
        s.serial += 1
        s.ahead_probes[s.serial] = p, 1.
    Session._want_terrain(s, picks[2], 16, 2.)  # Already on its way.
    assert s.probe == (picks[2], 16, 1.) and s.probe_id == 3 and len(s.ahead_probes) == full-1
    s.serial += 1
    s.ahead_probes[s.serial] = picks[full+1], 2.
    Session._want_terrain(s, picks[full+3], 16, 3.)
    assert s.probe[0] is picks[full+3] and len(s.ahead_probes) == full-1
    assert picks[full+1] not in [p for p, _ in s.ahead_probes.values()]  # The furthest one waits.
    sent = []
    s.__dict__.update(token=bytes(16), generation=7, last_probe=0., asked=(), _send=sent.append)
    Session._ask_terrain(s, 3.)
    magic, _, epoch, count, *areas = wire.PROBE.unpack(sent[0])
    assert (magic, epoch, count) == (b"APQ2", 7, wire.MAX_GRIDS) and areas[0] == s.probe_id
    Session._ask_terrain(s, 3.5)  # Unchanged. Repeat it once a second only.
    assert len(sent) == 1
    Session._ask_terrain(s, 4.1)
    assert len(sent) == 2


def test_loads_speed_up_on_even_frames_and_stop_at_one_uneven_frame():
    s = NS(frames=deque(maxlen=12), guard="", governor=NS(level=0), scene_start=0., pace=UPLOAD_PACE[0],
           pace_after=0.)
    even = [Session._slots(s, NS(frame_ms=33.), 1.+i*.25) for i in range(16)]
    assert even[0] == 2 and even[-1] == wire.MAX_LOADS and even == sorted(even)
    assert s.pace == UPLOAD_PACE[1]
    assert Session._slots(s, NS(frame_ms=55.), 5.) == 1 and s.pace == UPLOAD_PACE[0]
    assert Session._slots(s, NS(frame_ms=33.), 5.5) == 1
    assert Session._slots(s, NS(frame_ms=33.), 6.1) == 2
    s.governor.level = 1
    assert Session._slots(s, NS(frame_ms=33.), 7.) == 1



def test_mild_frames_do_not_slow_the_first_loading():
    """27 frames of 19 to 30 ms cost London half of its first minute."""
    def loads(start, now, frame):
        s = NS(frames=deque([10.]*8, maxlen=24), guard="", governor=NS(level=0), scene_start=start,
               pace=UPLOAD_PACE[1], pace_after=0.)
        return Session._slots(s, NS(frame_ms=frame), now)
    assert loads(100., 130., 24.) == wire.MAX_LOADS
    assert loads(100., 130., 26.) == 1   # Below 40 frames a second people see it.
    assert loads(100., 191., 24.) == 1   # In flight the strict rule stays.
    assert loads(0., 30., 24.) == 1      # No valid camera yet.


def test_background_group_arrives_while_the_receiver_builds(city):
    near, _ = family()
    src = source()
    with closing(src.get):
        src.overlap = True
        src.companions = near
        src.get.stream_limit = lambda: 2
        src.pieces(CELL, 16)
        assert src.get.flights == 1 and src.get.flight.done.wait(3.)
        assert src.get.flight.error is None
        src._land()
        assert src.get.flight is None and len(src.staged) >= 2
        before = src.get.requests
        src.overlap, src.companions = False, ()
        staged = tuple(src.staged)
        for cell in staged:
            assert src.pieces(cell, 16)
        assert src.get.requests == before
        assert set(mesh(city).values()) == {1}


def test_background_group_failures_reach_the_receiver(city):
    near, _ = family(4)
    src = source()
    with closing(src.get):
        src.plan(CELL, 16)
        del city.cells[near[0].path()]
        src.overlap, src.companions = True, near
        src._launch()
        src._land(wait=True)
        # Areas that came in before the failure stay. The others get their own request.
        assert near[0] in src.refused_ahead and src.refused_ahead | src.staged == set(near)
        assert not src.refused_ahead & src.staged and {c for _, c in src.ahead.values()} <= src.staged
        src.refused_ahead.clear()
        src.ahead.clear()
        src.staged, src.ahead_bytes = frozenset(), 0
        src.companions = near[1:]
        city.refuse = city.calls+2
        src._launch()
        with pytest.raises(r.Denied):
            src._land(wait=True)
        calls = src.get.requests
        with pytest.raises(r.Denied):
            src.pieces(CELL, 16)
        assert src.get.requests == calls


def test_superseded_background_group_frees_the_connection(city):
    near, _ = family()
    stop = []
    src = source()
    with closing(src.get):
        src.plan(CELL, 16)
        city.server.delay = .4
        src.get.cancelled = lambda: bool(stop)
        src.overlap, src.companions = True, near
        src._launch()
        stop.append(True)
        started = time.monotonic()
        src.get.flight.done.wait(3.)
        assert time.monotonic()-started < 1.5
        stop.clear()
        city.server.delay = .005
        src._land(wait=True)
        assert not src.staged and src.pieces(CELL, 16)


def test_credit_covers_the_measured_rate_ahead_of_its_use():
    clock = [1.]
    gate = Gate(lambda: clock[0])
    gate.allow(True)
    gate.apply(1, clock[0], QUIET, 0)
    gate.stream(True)
    for _ in range(6):
        gate.receive(CHUNK)
        clock[0] += .02
    want = gate.needed()
    assert 4*CHUNK < want <= MAX_CREDIT
    gate.apply(2, clock[0], QUIET, want)
    assert gate.needed() == 0  # Enough until more than a third is used.
    gate.stream(True, "ahead")
    gate.stream(False)
    assert gate.streaming  # The background group still uses the connection.
    gate.stream(False, "ahead")
    assert not gate.streaming and gate.needed() == 0


def test_finished_stage_wakes_the_control_loop(tmp_path):
    with closing(Session(tmp_path, ())) as s:
        b = s.builder
        b.rouse()
        assert not select.select([b.wake], [], [], 0)[0]
        for _ in range(3000):
            b._notify()  # Never blocks, even if nobody listens.
        assert select.select([b.wake], [], [], 0)[0]
        b.rouse()
        assert not select.select([b.wake], [], [], 0)[0]


def test_prepared_packets_need_no_second_request(city):
    near, _ = family(4)
    src = source()
    with closing(src.get):
        src.prepare((CELL, *near), lambda: None)
        assert src.staged == {CELL, *near} and src.ahead_bytes <= r.AHEAD_BUDGET
        before = src.get.requests
        src.companions = ()
        for cell in (CELL, *near):
            assert src.pieces(cell, 16)
        assert src.get.requests == before and not src.ahead
        with pytest.raises(r.Deferred):
            src.get.stream_limit = lambda: 1
            src.prepare(near, lambda: None)


def test_close_detail_of_the_loading_screen_needs_no_second_request(city):
    near, _ = family(2)
    src = source()
    with closing(src.get):
        areas = around((CELL.lat, CELL.lon), (CELL,), 19, 3000)
        assert areas[0] == (CELL, 18) and areas[1][0].level == 17
        src.prepare((CELL, *near), lambda: None)
        src.stock_up(areas, lambda: None)
        assert src.stock and src.stock_requests == len(src.stock) and max(mesh(city).values()) == 1
        assert src.stock_bytes == sum(map(len, src.stock.values()))
        # A long wait on the loading screen frees the other buffers only.
        src.clear_geometry()
        assert src.stock and src.staged == {CELL, *near}
        before, src.split = src.get.requests, True
        for cell, level in ((CELL, 16), *areas):
            assert src.pieces(cell, level)
        assert src.get.requests == before
        assert not src.stock and not src.stock_bytes and src.stock_hits == src.stock_requests
        assert max(mesh(city).values()) == 1


def test_first_view_does_not_wait_for_the_rest_of_the_loading_screen(city):
    """Land offered while packets still arrive is built after the open streams."""
    near, _ = family(4)
    src = source()
    with closing(src.get):
        areas = around((CELL.lat, CELL.lon), (CELL,), 19, 3000)
        src.prepare((CELL, *near), lambda: None)
        # The whole hand-over needs memory only, and keeps every other packet.
        built, before = [], []

        def between():
            if not before:  # The builder also ignores the pauses of that model itself.
                before.append(src.get.requests)
                built.append(src.pieces(CELL, 16))
                assert src.get.requests == before[0] and near[0] in src.staged
        src.between = between
        src.stock_up(areas, lambda: None)
        assert built and built[0] and src.get.requests > before[0]
        assert max(mesh(city).values()) == 1 and CELL not in src.staged

    calls = []
    b = Builder.__new__(Builder)
    b.shutdown = NS(is_set=lambda: False)
    b.gate, b.detail_target, b.stream_cap = NS(clear=lambda *a: True), None, 16
    b.transport, b.side_jobs, b.source, b.wanted = None, Queue(), NS(companions=(1,)), (2,)
    b._lay = lambda main: calls.append(main) is None and len(calls) < 3
    b.current = Preparation((CELL,), (CELL.lat, CELL.lon))
    assert b._more()
    b.side_jobs.put_nowait("land")
    assert not b._more()  # Finish the open packets, ask for no more of them.
    b._between()
    assert calls == [b.current]*3 and b.source.companions == (1,)
    # An ordinary download keeps its line busy, whatever waits.
    b.current = NS(cancel=b.current.cancel, side=False, whole=True)
    assert b._more()


def test_stock_resumes_and_keeps_its_limits(city, monkeypatch):
    near, _ = family(4)
    areas = around((CELL.lat, CELL.lon), (CELL, *near), 18, 3000)
    assert [c for c, level in areas][0] == CELL and {level for _, level in areas} == {18}
    src = source()
    with closing(src.get):
        src.prepare((CELL, *near), lambda: None)
        limit = r.STOCK_BUDGET
        monkeypatch.setattr(r, "STOCK_BUDGET", 1)
        src.stock_up(areas, lambda: None)
        first = set(src.stock)
        # The land, the index pages of the close models and one group of those.
        assert 0 < len(first) <= r.MAX_WAVE and src.get.waves == 3
        monkeypatch.setattr(r, "STOCK_BUDGET", limit)
        src.get.stream_limit = lambda: 1
        with pytest.raises(r.Deferred):
            src.stock_up(areas, lambda: None)
        src.get.stream_limit = lambda: 8
        src.stock_up(areas, lambda: None)
        assert first < set(src.stock) and max(mesh(city).values()) == 1
        # Another source revision or a shortage of memory drops everything.
        src.keep_until = src.clock()+9
        src.reset()
        assert not src.stock and not src.stock_bytes and not src.staged


def test_absent_close_packet_ends_only_its_own_group(city):
    near, _ = family(1)
    src = source()
    with closing(src.get):
        areas = around((CELL.lat, CELL.lon), (CELL, *near), 18, 3000)
        for cell, level in areas:
            src.plan(cell, level)
        path = near[0].path()
        del city.cells[path]
        src.stock_up(areas, lambda: None)
        assert not src.get.denied and not any("!1s"+path in key for key in src.stock)
        assert src.pieces(CELL, 18) and max(mesh(city).values()) <= 2


def test_stock_covers_the_reach_of_every_level_and_skips_protected_ground():
    at = CELL.offset(120., 40.)
    cells = Preparation.nearby(at)
    found = around(at, cells, 22, 3000)
    assert len(found) == len(set(found)) and {level for _, level in found} == {18, 19, 20, 21, 22}
    for level, limit in zip((19, 20, 21, 22), REACH):
        gaps = [distance(*at, c.lat, c.lon)-max(c.size) for c, n in found if n == level]
        assert max(gaps) < limit
    # The closest walls come before the outer ring of the first level.
    first = [level for _, level in found[:40]]
    assert set(first) == {18, 19, 20, 21, 22}
    half = around(at, cells, 22, 3000, lambda c: c.lon < at[1])
    assert half and set(half) < set(found) and all(c.lon >= at[1] for c, _ in half)
    assert {n for _, n in around(at, cells, 18, 3000)} == {18} and not around(at, cells, 16, 3000)


def test_loading_screen_keeps_what_it_prepared(tmp_path, monkeypatch):
    clock = [100.]
    monkeypatch.setattr("autoortho.photogrammetry.session.time.monotonic", lambda: clock[0])
    with closing(Session(tmp_path, ())) as s:
        s.options = replace(O, enabled=True)
        trims = []
        s.builder.trim_geometry = NS(set=lambda: trims.append(clock[0]), is_set=lambda: False, clear=lambda: None)
        for _ in range(4):
            s.poll()
            clock[0] += 20.
        assert s.guard and not trims
        s.start = 1.  # A camera existed. The same wait now frees the buffers.
        s.poll()
        assert trims


def test_preparation_starts_only_without_a_camera(tmp_path):
    with closing(Session(tmp_path, ())) as s:
        s.options = replace(O, enabled=True)
        assert not s._prepare(1.)  # Nobody knows where the aircraft is.
        s.start_hint = CELL.lat, CELL.lon
        assert s._prepare(1.)
        job = s.builder.preparation
        assert isinstance(job, Preparation) and job.cells[0] == CELL
        assert len(job.cells) == NEARBY <= r.MAX_AHEAD-r.MAX_WAVE//2 and len(set(job.cells)) == NEARBY
        assert job.options is s.options
        far = [distance(CELL.lat, CELL.lon, c.lat, c.lon) for c in job.cells]
        assert far == sorted(far) and far[-1] < 3300
        assert s._prepare(2.) and s.builder.preparation is job
        job.finished = 3.
        assert not s._prepare(4.)
        s.start_hint = CELL.offset(900., 0.)
        assert s._prepare(5.) and s.builder.preparation is not job and job.cancel.is_set()
        job = s.builder.preparation
        job.finished, job.error = 6., "Deferred: imagery"
        assert not s._prepare(7.) and s._prepare(9.5)
        s.start = 10.  # The first camera takes over.
        assert not s._prepare(11.)


def test_airport_index_is_read_but_not_written_before_the_camera(tmp_path):
    apt = tmp_path / "apt.dat"
    apt.write_text("I\n1000 Version\n\n1 7300 0 0 MMMX Test\n1302 datum_lat 19.4\n1302 datum_lon -99.1\n"
                   "100 45.0 1 0 0.25 1 3 0 05L 19.42 -99.08 0 0 2 0 0 0 23R 19.45 -99.05 0 0 2 0 0 0\n99\n")
    index = tmp_path / "index"
    with pytest.raises(Unavailable):
        Airports([apt], index, build=False)
    assert not index.exists()
    first = Airports([apt], index)
    again = Airports([apt], index, build=False)
    assert again.count == first.count == 1
    assert again.current([apt]) and not again.current([])
    apt.write_text(apt.read_text()+"\n")
    assert not again.current([apt])


@needs_plugin
def test_grid_list_replaces_the_previous_one_and_repeats_a_lost_reply(tmp_path):
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            seen = []

            def ask(*serials):
                p.sock.sendto(wire.probes(p.token, p.last.epoch, [
                    (n, 40.7484+.006*n, -73.9857, .002, .002) for n in serials]), p.target)

            def reply(n):
                if p.height:
                    seen.append(p.height[2])
                    p.height = None
                return seen[-1:] == [n]
            ask(1, 2, 3)
            p.until(lambda: reply(3))
            assert seen == [1, 2, 3]
            probes = h.stats["probes"]
            ask(2)  # Its datagram was lost.
            p.until(lambda: reply(2))
            assert h.stats["probes"]-probes < 200
            ask(4, 5, 6)
            ask(7)  # The view moved on.
            p.until(lambda: reply(7))
            p.wait(.4)
            assert seen == [1, 2, 3, 2, 7]
        finally:
            p.sock.close()


@needs_plugin
def test_one_grant_allows_several_loads_within_its_bytes(tmp_path):
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.allow = wire.MAX_LOADS
            p.until(lambda: p.last and p.last.moving)
            p.publish([row(i, 1) for i in range(1, 9)])
            p.until(lambda: h.stats["pending"])
            assert h.stats["pending"] == h.stats["loads"] == wire.MAX_LOADS
            p.wait(.5)  # Never a fifth one, nor the same model twice.
            assert h.stats["loads"] == wire.MAX_LOADS and p.last.pending == wire.MAX_LOADS
            assert p.last.pending_ms >= 250
            while h.stats["instances"] < 8:
                p.until(lambda: h.stats["pending"])
                h.finish()
                p.tick()
            assert h.stats["loads"] == 8 and not h.stats["pending"]
            big = [replace(row(i, 2), texture=3*MiB) for i in range(1, 9)]
            p.publish(big)
            p.until(lambda: h.stats["pending"])
            assert h.stats["pending"] == 1  # 4 MiB shared by the whole grant.
        finally:
            p.sock.close()


def test_start_position_reaches_the_worker_until_the_first_camera(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from autoortho.photogrammetry import supervisor
    from autoortho.photogrammetry.admission import VETOES
    from autoortho.photogrammetry.coordination import packet, unpack

    mount = NS(cfg=NS(paths=NS(xplane_path=str(tmp_path)), photogrammetry={"enabled": True}),
               _active_mountpoints=[], _download_broker=NS(mesh_credit=Mock(return_value=8192)))
    monkeypatch.setattr(supervisor.install, "xplane_root", lambda _: tmp_path)
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *a, **kw: NS(pid=os.getpid()))
    monkeypatch.setattr(supervisor, "publish", lambda **record: None)
    control = supervisor.Supervisor(mount)
    control.sock.close()
    control.sock = Mock()
    control.sock.getsockname.return_value = ("127.0.0.1", 13000)
    observed = []
    control.observer = NS(blockers=lambda now, share=False: {k: set() for k in ("network", "cpu", "disk")},
                          observe=lambda index, sample: observed.append(sample))
    control._spawn()

    def give(kind, address, **fields):
        key = control.key if kind == "sample" else control.boot
        control.sock.recvfrom.side_effect = [(packet(key, kind, **fields), address), BlockingIOError()]
        control._receive()

    def sample(start):
        now = time.monotonic()
        give("sample", ("127.0.0.1", 14000), pid=os.getpid(), start=start,
             sample=dict(sequence=1, generation=1, at=now, recorded=now, values=dict.fromkeys(VETOES, 0) | {"startup": 1}))

    def sent():
        now = time.monotonic()
        control.capacity.last = control.last_measure = control.last_report = now
        control.capacity.system_free = 4 << 30
        control._control(now, False)
        return unpack(control.sock.sendto.call_args.args[0], control.boot)

    control.slots, control.senders = {os.getpid(): 0}, {os.getpid(): os.getpid()}
    sample((19.43, -99.08))
    assert control.start_at == (19.43, -99.08) and observed[-1].values["startup"] == 0
    now = time.monotonic()
    give("status", ("127.0.0.1", 15000), pid=os.getpid(), request=0, at=now, seq=1, status=dict(camera=False))
    assert sent()["start"] == [19.43, -99.08]
    give("status", ("127.0.0.1", 15000), pid=os.getpid(), request=0, at=now, seq=2, status=dict(camera=True))
    give("status", ("127.0.0.1", 15000), pid=os.getpid(), request=0, at=now, seq=3, status=dict(camera=False))
    assert sent()["start"] is None  # A pause later in the flight is not a loading screen.
    sample((20., -99.))
    assert control.start_at == (19.43, -99.08) and observed[-1].values["startup"] == 1
