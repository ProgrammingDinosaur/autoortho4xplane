"""Coarse cells in the free slots of another wave, over loopback TLS / HTTP/2."""
from contextlib import closing
from dataclasses import replace
import os
import shutil
import time
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho.photogrammetry import rocktree as r
from autoortho.photogrammetry.builder import Builder, Job, Outcome
from autoortho.photogrammetry.demand import Demand
from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.session import Session
from autoortho.tests.test_photogrammetry_refinement import CELL, CUSTOM, FLAT, VIEW, State
from tools.photogrammetry.loopback import Fixture, certificate
from tools.photogrammetry.simulator.packets import City


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("OpenSSL CLI required for the temporary loopback certificate")
    return certificate(tmp_path_factory.mktemp("h2"), openssl)


@pytest.fixture
def city(tls, monkeypatch):
    from curl_cffi import Curl, CurlOpt

    monkeypatch.setattr(Curl, "_ensure_cacert",
                        lambda handle: handle.setopt(CurlOpt.CAINFO, os.fsencode(tls[0])))
    data = City((CELL.lat, CELL.lon), 15, 0)
    with closing(Fixture(tls, data.respond)) as server:
        server.delay = .005
        monkeypatch.setattr(r, "BASE", server.url)
        data.server = server
        yield data


def mesh(city):
    return {k.split("!1s")[1].split("!")[0]: n for k, n in city.server.paths.items()
            if k.startswith("NodeData/")}


def source(streams=8):
    tx = r.Transport(lambda n: None, lambda n: None)
    tx.stream_limit = lambda: streams
    src = r.Source(tx)
    src.current_epoch()
    tx.window = streams
    return src


def family(count=6):
    """Cells that share the resident metadata page of CELL."""
    cells = [Cell(CELL.row+a, CELL.col+b) for a in range(-3, 4) for b in range(-3, 4)]
    same = [c for c in cells if c != CELL and c.path()[:12] == CELL.path()[:12]]
    other = [c for c in cells if c.path()[:12] != CELL.path()[:12]]
    return same[:count], other


def equal(a, b):
    assert len(a) == len(b) > 0
    for x, y in zip(a, b):
        assert x.jpeg == y.jpeg
        for name in ("xyz", "faces", "uv"):
            np.testing.assert_array_equal(getattr(x, name), getattr(y, name))


def test_one_wave_serves_several_coarse_cells_with_the_same_requests(city):
    near, far = family()
    assert len(near) >= 3 and far
    reference = source()
    with closing(reference.get):
        want = {c: reference.pieces(c, 16) for c in (CELL, *near)}
        alone = mesh(city)
    city.server.paths.clear()
    src = source()
    with closing(src.get):
        src.companions = (*near, far[0])
        equal(src.pieces(CELL, 16), want[CELL])
        assert src.get.waves == 1 and src.ahead_requests == len(near)
        # Another metadata page is never opened for a companion.
        assert src.staged == set(near) and far[0].path() not in mesh(city)
        before = src.get.requests
        src.companions = ()
        for c in near:
            equal(src.pieces(c, 16), want[c])
        assert src.get.requests == before and src.ahead_hits == len(near)
        assert not src.staged and not src.ahead and not src.ahead_bytes
        assert mesh(city) == alone and set(alone.values()) == {1}


def test_all_index_pages_of_a_sharp_model_come_in_one_group(city):
    """There is one for each small piece of ground. One by one, each cost a round trip."""
    city.server.respond = City((CELL.lat, CELL.lon), 15, 0, blocks=True, closeup=True).respond
    cell = Cell(CELL.row << 3, CELL.col << 3, 19)
    src = source(16)
    with closing(src.get) as tx:
        src.split, tx.more = True, lambda: True
        src.pieces(CELL, 16)
        before, alone = tx.requests-tx.parallel_requests, city.server.paths.copy()
        parts = src.pieces(cell, 21)
        opened = [k for k in city.server.paths-alone if k.startswith("BulkMetadata/")]
        assert parts and len(opened) == 5
        # Only the page that names the others.
        assert tx.requests-tx.parallel_requests == before+1 and tx.waves == 2


def test_the_rest_of_a_group_that_ends_early_begins_the_next_one(city):
    city.server.respond = City((CELL.lat, CELL.lon), 15, 0, blocks=True, closeup=True).respond
    cell = Cell(CELL.row << 3, CELL.col << 3, 19)
    whole = source(16)
    with closing(whole.get) as tx:
        whole.split, tx.more = True, lambda: True
        want = whole.pieces(cell, 21)
    src = source(8)
    city.server.paths.clear()
    with closing(src.get) as tx:
        src.split = True  # Never more than the streams that are open.
        src.pieces(CELL, 16)
        before = tx.requests-tx.parallel_requests
        equal(src.pieces(cell, 21), want)
        assert tx.requests-tx.parallel_requests == before+1 and tx.waves == 1+3
        assert set(mesh(city).values()) == {1}


def test_the_next_land_gets_its_pages_before_a_group_ahead(city):
    near, far = family()
    src = source(16)
    with closing(src.get):
        src.pieces(CELL, 16)
        other = far[:3]
        src.overlap, src.companions = True, (near[0], *other)
        before = src.get.requests-src.get.parallel_requests
        src._launch()
        src._land(wait=True)
        # One page serves all of that land, and the first group has it.
        assert src.staged == {near[0], *other} and src.get.waves == 1
        for cell in other:
            src.pieces(cell, 16)
        assert src.get.requests-src.get.parallel_requests == before+1


@pytest.mark.parametrize("fault", [r.Retry("lost"), r.Deferred("busy")])
def test_a_page_for_later_cannot_fail_the_current_model(city, monkeypatch, fault):
    near, far = family()
    src = source(16)
    with closing(src.get):
        src.pieces(CELL, 16)
        src.overlap, src.companions = True, tuple(far[:3])
        monkeypatch.setattr(src, "_page", lambda *a: (_ for _ in ()).throw(fault))
        assert src.pieces(near[0], 16) and not src.staged
        monkeypatch.setattr(src, "_page", lambda *a: (_ for _ in ()).throw(r.Denied("refused")))
        with pytest.raises(r.Denied):
            src.pieces(near[1], 16)


def test_companions_never_displace_the_cell_or_exceed_the_wave(city):
    near, _ = family()
    src = source(4)
    with closing(src.get):
        src.companions = near
        src.pieces(CELL, 16)
        assert city.server.peak == 4 and len(src.staged) == 3
        src.companions = near
        src.pieces(CELL, 18)
        assert city.server.peak == 4
        assert max(mesh(city).values()) == 1


def test_absent_companion_leaves_the_requested_cell_intact(city):
    near, _ = family(3)
    del city.cells[near[1].path()]
    src = source()
    with closing(src.get):
        src.companions = near
        assert src.pieces(CELL, 16)
        assert src.refused_ahead == set(near) and not src.staged and not src.ahead
        calls = src.get.requests
        src.clear_geometry()
        assert src.pieces(CELL, 16) and src.get.requests == calls+1
        # The cells recover on their own terms, and only the absent one fails.
        src.companions = ()
        assert src.pieces(near[0], 16)
        with pytest.raises(r.Missing):
            src.pieces(near[1], 16)


def test_refusal_of_a_companion_ends_the_session(city):
    near, _ = family(3)
    src = source()
    with closing(src.get):
        src.plan(CELL, 16)
        city.refuse = city.calls+3
        src.companions = near
        with pytest.raises(r.Denied):
            src.pieces(CELL, 16)
        calls = src.get.requests
        with pytest.raises(r.Denied):
            src.pieces(near[0], 16)
        assert src.get.requests == calls == sum(city.server.paths.values())
        assert not src.staged and not src.ahead


def test_ahead_memory_is_bounded_and_forgets_whole_cells(city, monkeypatch):
    near, _ = family()
    src = source()
    with closing(src.get):
        monkeypatch.setattr(r, "MAX_AHEAD", 2)
        src.companions = near
        src.pieces(CELL, 16)
        assert len(src.ahead) == 2 and src.staged == {c for _, c in src.ahead.values()}
        assert src.ahead_bytes == sum(len(b) for b, _ in src.ahead.values())
        src.clear_geometry()
        assert not src.ahead and not src.ahead_bytes and not src.staged


def test_side_job_never_opens_a_request(city, tmp_path):
    near, _ = family(2)
    src = source()
    with closing(src.get):
        src.pieces(CELL, 16)
        calls = src.get.requests
        b = object.__new__(Builder)
        b.synthetic, b.source, b.preferred = False, src, ()
        job = Job(1, NS(cell=near[0]), 16, 512, FLAT, side=True)
        with pytest.raises(r.Deferred):
            b._receive(job, Outcome(job), {}, "", None)
        src.companions = near
        src.clear_geometry()
        src.pieces(CELL, 16)
        assert near[0] in src.staged
        src.expires = 0
        with pytest.raises(r.Deferred):
            b._receive(job, Outcome(job), {}, "", None)
        assert src.get.requests == calls+3


def test_upcoming_follows_the_planner_and_skips_finished_work():
    d = Demand(False)
    d.update(VIEW, CUSTOM, 1.)
    want = list(d.picks.values())
    assert [p.key for p in d.upcoming(1., 4)] == [p.key for p in want[:4]]
    d.ready[want[0].key] = object()
    d.empty.add(want[1].key)
    d.retries[want[2].key, 16] = 5., 1
    assert [p.key for p in d.upcoming(1., 2, {(want[3].key, 16): b""})] == [p.key for p in want[4:6]]
    assert d.upcoming(6., 1)[0].key == want[2].key


def test_coarse_cells_are_built_during_an_upgrade(city, tmp_path):
    """Drive the real worker session, builder, transport and converter."""
    with closing(Session(tmp_path, ())) as s:
        s.options, s.view, s.graphics, s.generation = CUSTOM, VIEW, 512, 1
        s.state = State(0, 1, 1, {}, {}, {})
        s.store.reconcile(s.state)
        s.governor.state = "normal"
        s.gate.allow(True)
        s.gate.apply(1, time.monotonic(), {}, 0)
        s.builder.stream_cap = 8
        s._room = lambda: False  # The queue of the receiver is full, as in a large city.
        s.builder._airports = lambda epoch: NS(mask=lambda cell: None)
        s.demand.update(VIEW, CUSTOM, 1.)
        near, _ = family()
        cells = {CELL, *near}
        s.demand.picks = {k: p if p.cell == CELL else replace(p, level=16, texture=512, share=max(p.share, .001))
                          for k, p in s.demand.picks.items() if p.cell in cells}
        assert len(s.demand.picks) >= 4
        s.terrain = {k: FLAT for k in s.demand.picks}
        s._ask_terrain = lambda now: None
        order, seq, until = [], 1, time.monotonic()+20
        collect = s.builder.results.get_nowait

        def seen():
            outcome = collect()
            order.append((outcome.job.pick.cell, outcome.job.level, outcome.job.side, outcome.error))
            return outcome

        s.builder.results.get_nowait = seen
        while time.monotonic() < until:
            seq += 1
            s.gate.apply(seq, time.monotonic(), {}, s.gate.needed())
            s._collect()
            s.await_publish.clear()
            s.rank_after = 0.
            s._schedule(time.monotonic())
            if len({c for c, *_ in order}) == len(s.demand.picks) and any(level == 18 for _, level, *_ in order):
                break
            time.sleep(.004)
        assert not any(error for *_, error in order), order
        assert {c for c, *_ in order} == {p.cell for p in s.demand.picks.values()}
        assert s.builder.side_builds and any(side for *_, side, _ in order)
        assert max(mesh(city).values()) == 1 and not s.errors


@pytest.mark.parametrize("latency,per_second,least,most", [
    (.09, 1000, r.MAX_STREAMS, r.MAX_STREAMS),  # A fast line.
    (.09, 19, 8, 12),    # 10 Mbit/s. More would only queue up, in front of everybody else's.
    (.09, 4, 2, 3),
    (.6, 1000, 16, r.MAX_STREAMS)])  # A satellite. Its round trips need many at once.
def test_a_slow_line_gets_no_more_requests_than_it_can_carry(city, monkeypatch, latency, per_second, least, most):
    near, _ = family()
    src = source(r.MAX_STREAMS)
    finish = r._Wave.finish

    def timed(wave):
        count = len(wave.responses)
        finish(wave)
        rounds = max(1, count/max(1, src.get.window))
        wave.first_body, wave.elapsed, wave.blocked = latency, max(latency*rounds, latency+count/per_second), 0.

    monkeypatch.setattr(r._Wave, "finish", timed)
    with closing(src.get):
        src.pieces(CELL, 16)
        paths = [f"NodeData/pb=!1m2!1s{i}" for i in range(100)]
        city.server.respond = lambda path: (200, bytes(200))
        for _ in range(12):
            src.get.mesh_wave(tuple(paths[:src.get.depth()]))
        assert least <= src.get.window <= most


def test_the_rest_of_a_model_arrives_while_its_first_packets_are_built(city):
    """One growing group brings this model and the next. Each packet is asked for once."""
    near, _ = family(6)
    alone = source(16)
    with closing(alone.get):
        alone.split = True
        want = {c: alone.pieces(c, 18) for c in (CELL, *near)}
    city.server.paths.clear()
    src = source(16)
    with closing(src.get) as tx:
        src.split = src.overlap = True
        tx.more = lambda: True
        for cell in (CELL, *near):
            src.plan(cell, 18)
        order = [(c, 18) for c in (CELL, *near)]
        for i, (cell, level) in enumerate(order):
            src.following = tuple(order[i+1:])
            equal(src.pieces(cell, level), want[cell])
        assert set(mesh(city).values()) == {1}
        # Seven models of 16 packets and more came in fewer groups than models.
        assert tx.flights < len(order) and tx.waves == tx.flights
        assert src.ahead_hits >= .8*sum(mesh(city).values())
        src._land(True)
        assert not src.ahead and not src.ahead_bytes


def test_repeated_packet_in_two_plans_occupies_one_slot():
    """After eviction a later quarter can request the same packet in the same group."""
    src = r.Source(None)
    neighbour = Cell(CELL.row+1, CELL.col)
    src._keep_ahead({CELL: ("parent",), neighbour: ("parent",)}, {"parent": b"body"})
    assert src.ahead_bytes == 4
    assert src._take_ahead("parent") == b"body"
    assert not src.ahead and not src.ahead_bytes


@pytest.mark.parametrize("resource", ("MAX_VERTICES", "MAX_TRIANGLES"))
def test_known_dense_cell_cannot_refill_an_old_queue_after_eviction(city, monkeypatch, resource):
    src = source(16)
    with closing(src.get):
        src.split = True
        src.plan(CELL, 18)
        assert list(src._outline(CELL, 18))  # Cached by an earlier look ahead.
        limit = getattr(r, resource)
        monkeypatch.setattr(r, resource, 500)
        with pytest.raises(ValueError, match="geometry budget"):
            src.pieces(CELL, 18)
        fetched = mesh(city)
        assert fetched
        src.clear_geometry()
        src.following = ((CELL, 18),)
        src._send_ahead([], 0, {}, None, 16)
        src._land(True)
        assert mesh(city) == fetched
        assert src.complete(CELL, 18)
        with pytest.raises(ValueError, match="geometry budget"):
            src.pieces(CELL, 18)
        assert mesh(city) == fetched
        assert src.pieces(CELL, 16)
        monkeypatch.setattr(r, resource, limit)
        # A selective build and a new source revision can both fit.
        src.split = False
        assert src.pieces(CELL, 18, refinement=r.Refinement((), preview=(0,)))
        src.reset()
        src.split = True
        assert src.pieces(CELL, 18)


def test_repeated_lookahead_stops_walking_an_oversized_tree(city, monkeypatch):
    src = source(16)
    with closing(src.get):
        src.split = True
        src.plan(CELL, 18)
        monkeypatch.setattr(r, "MAX_PARTS", 10)
        assert src.complete(CELL, 18)
        hits = src.bulk_hits
        assert src.complete(CELL, 18)
        assert src.bulk_hits == hits
        with pytest.raises(ValueError, match="Too many mesh pieces"):
            src.pieces(CELL, 18)
        assert not mesh(city)
        # Root validation and refusals still take precedence.
        src.expires = 0
        city.refuse = city.calls + 1
        with pytest.raises(r.Denied):
            src.pieces(CELL, 18)


def test_split_layer_summary_requires_every_mesh_and_octant():
    from tools.photogrammetry.packet_fixture import field, var

    def mesh(*runs):
        return field(2, field(8, var(len(runs))+b"".join(map(var, runs))))

    low = mesh(0, 130)
    high = mesh(*([0]*23), 7)
    assert r._occupied(low+high) == 0x82
    assert r._occupied(low+mesh()) == 255
    assert r._occupied(low+field(2, b"")) == 255


def test_split_keeps_partial_parents_and_forgets_old_layers(city, monkeypatch):
    src = source(16)
    with closing(src.get):
        src.split = True
        monkeypatch.setattr(r, "SPLIT_PACKETS", 0)
        monkeypatch.setattr(r, "MAX_OCTANTS", 1)
        node, _ = src.plan(CELL, 16)[0]
        key = node.resource()
        src._decode(node, 0, CELL, lambda: None)
        assert src._replaced(key, 15)
        assert not src._replaced(key, 7)
        assert not src._replaced(replace(node, epoch=node.epoch+1).resource(), 255)
        assert not src.packets
        assert not list(src._stream([(node, 15)], CELL, lambda: None))
        [(part, mask, body)] = src._stream([(node, 7)], CELL, lambda: None)
        assert part == node and mask == 7
        assert src._decode(part, mask, CELL, lambda: None, body=body)
        assert city.server.paths[key] == 2
        other, _ = src.plan(CELL, 18)[0]
        src._decode(other, 0, CELL, lambda: None)
        assert len(src.octants) == 1
        assert not src._replaced(key, 15)
        src.clear_geometry()
        assert not src.octants


def test_split_does_not_refetch_a_fully_replaced_parent_after_eviction(city, monkeypatch):
    """Every child is present. No triangle of a previous level can contribute."""
    from autoortho.photogrammetry.geo import below

    quarters = [Cell.of(k) for k in below(CELL.ident)]
    reference = source(16)
    with closing(reference.get):
        reference.split = True
        reference.pieces(CELL, 18)
        wanted = [reference.pieces(c, 19) for c in quarters]
    once = mesh(city)
    city.server.paths.clear()
    monkeypatch.setattr(r, "SPLIT_PACKETS", 1)
    src = source(16)
    with closing(src.get) as tx:
        src.split = src.overlap = True
        tx.more = lambda: True
        src.pieces(CELL, 18)
        for i, cell in enumerate(quarters):
            src.following = tuple((c, 19) for c in quarters[i+1:])
            equal(src.pieces(cell, 19), wanted[i])
        src._land(True)
        assert not src.ahead and src.ahead_bytes == 0
        assert len(src.packets) <= 1
        assert mesh(city) == once
        assert set(once.values()) == {1}


def test_a_model_uses_its_packets_before_the_group_has_ended(city):
    near, _ = family(3)
    src = source(16)
    with closing(src.get) as tx:
        src.split = src.overlap = True
        tx.more = lambda: True
        for cell in (CELL, *near):
            src.plan(cell, 18)
        src.following = tuple((c, 18) for c in near)
        work = src.plan(CELL, 18)
        running = []
        for _ in src._packets(work, CELL, lambda: None):
            running.append(tx.flight is not None and not tx.flight.done.is_set())
        assert len(running) == len(work) and running[0]
        src._land(True)


def test_a_slow_builder_keeps_the_group_running(city):
    """Building takes longer than the packets. The queue is filled up in between."""
    near, _ = family(6)
    src = source(16)
    with closing(src.get) as tx:
        src.split = src.overlap = True
        tx.more = lambda: True
        for cell in (CELL, *near):
            src.plan(cell, 18)
        work = src.plan(CELL, 18)
        src.following = tuple((c, 18) for c in near[:1])
        for i, _ in enumerate(src._packets(work, CELL, lambda: None)):
            if i == 2:  # Known only now, long after this model began.
                src.following = tuple((c, 18) for c in near)
            time.sleep(.03)
        src._land(True)
        assert src.staged >= set(near) and set(mesh(city).values()) == {1}


def test_restore_page_precedes_queued_meshes_in_a_growing_group():
    flight = r.Flight(None, ("NodeData/pb=!1s0",), {}, None)
    flight.growing, flight.width = True, 8
    flight.take()
    src = r.Source(NS(flight=flight))
    src.overlap = src.split = True
    src.queued = (("warm", 21), ("cold", 18))
    src.persistent = NS(hold=lambda cell, level: cell == "warm")
    missing = r.NoPage("1234", 1)

    def outline(cell, level):
        if cell == "warm":
            raise missing
        return tuple(f"NodeData/pb=!1s{i}" for i in range(1, 24))

    src._outline = outline
    src._refill((), 0, None, 24)
    assert len(flight.waiting) == 24
    assert flight.take() == missing.pages[0].resource


def test_refilling_cannot_push_the_current_model_behind_later_ones():
    """A continuous supply of queued cells used to strand the first model."""
    def key(i):
        return f"NodeData/pb=!1s{i}"

    flight = r.Flight(None, (key(0),), {0: (key(0),)}, None)
    flight.growing = True
    src = r.Source(NS(flight=flight))
    src._outline = lambda other, level: (key(other),)
    for other in range(1, 4):
        src.queued = ((other, 19),)
        src._send_ahead((), 0, {}, 0, 24)
    assert flight.take() == key(0)
    assert set(flight.waiting) == {key(i) for i in range(1, 4)}


@pytest.mark.parametrize("count", [4, 24])
def test_new_land_passes_speculation_but_not_the_current_model(count):
    keys = [f"NodeData/pb=!1s{i}" for i in range(30)]
    flight = r.Flight(None, keys[:count], {0: (keys[0],)}, None)
    flight.growing, flight.width = True, 8
    src = r.Source(NS(flight=flight))
    src.companions = (CELL,)
    src.plan = lambda *a, **kw: [(r.Node("27", 1, 1, 1, 0), 0)]
    land = src.plan()[0][0].resource()
    src._send_ahead((), 0, {}, 0, 24)
    assert [flight.take() for _ in range(3)] == [keys[0], land, keys[1]]


def test_old_predictions_do_not_fetch_a_model_already_received_out_of_order():
    keys = [f"NodeData/pb=!1s{i}" for i in range(4)]
    flight = r.Flight(None, keys[:1], {}, None)
    flight.growing = True
    src = r.Source(NS(flight=flight))
    src.split = True
    src._outline = lambda other, level: (keys[other],)
    src.plan = lambda *a, **kw: ()
    src._assemble = lambda *a, **kw: ()
    src.pieces(1, 19)
    src.following = ((1, 19), (2, 19))  # Queued before model 1 finished.
    src._send_ahead((), 0, {}, 0, 24)
    assert flight.paths == {keys[0], keys[2]}
    src.queued = ((1, 19),)  # An actual retry or rebuild always gets through.
    src._send_ahead((), 0, {}, 0, 24)
    assert flight.paths == set(keys[:3])


def test_refill_reserves_space_for_incoming_and_planned_packets(monkeypatch):
    """A wide refill used to open a full batch for the last few free places."""
    monkeypatch.setattr(r, "AHEAD_BUDGET", 64 << 10)
    keys = [f"NodeData/pb=!1s{i}" for i in range(90)]
    flight = r.Flight(None, keys[44:46], {}, None)
    flight.growing = True
    src = r.Source(NS(flight=flight))
    src._keep_ahead({0: keys[:44]}, dict.fromkeys(keys[:44], bytes(1024)))
    src._outline = lambda other, level: (keys[other],)
    src.following = tuple((i, 19) for i in range(46, 90))
    src._send_ahead((), 0, {}, 0, 24)
    assert list(flight.waiting) == keys[44:48]
    # The next queued job still gets through, even with the forecast full.
    src.queued = ((80, 19),)
    src._send_ahead((), 0, {}, 0, 24)
    assert flight.take() == keys[80]


def test_a_group_ends_after_a_while_so_that_its_speed_counts(city, monkeypatch):
    monkeypatch.setattr(r, "FLIGHT_S", .15)
    near, _ = family(6)
    src = source(16)
    with closing(src.get) as tx:
        src.split = src.overlap = True
        tx.more = lambda: True
        order = [(c, 18) for c in (CELL, *near)]
        for cell, level in order:
            src.plan(cell, level)
        for i, (cell, level) in enumerate(order):
            src.following = tuple(order[i+1:i+2])
            assert src.pieces(cell, level)
            time.sleep(.06)
        assert tx.flights >= 2 and set(mesh(city).values()) == {1}


def test_a_group_that_ends_early_loses_nothing(city):
    """The line takes no more for a moment. The rest goes with the next group."""
    near, _ = family(4)
    src = source(16)
    with closing(src.get) as tx:
        src.split = src.overlap = True
        for cell in (CELL, *near):
            src.plan(cell, 18)
        lone = tx.requests-tx.parallel_requests
        allowed = [3]
        tx.more = lambda: allowed.append(allowed.pop()-1) or allowed[0] >= 0
        order = [(c, 18) for c in (CELL, *near)]
        for i, (cell, level) in enumerate(order):
            src.following = tuple(order[i+1:])
            assert src.pieces(cell, level)
            allowed[0] = 3
        assert set(mesh(city).values()) == {1} and tx.requests-tx.parallel_requests <= lone+1


def test_an_absent_packet_ends_only_the_model_that_needs_it(city):
    near, _ = family(3)
    src = source(16)
    with closing(src.get) as tx:
        src.split = src.overlap = True
        tx.more = lambda: True
        for cell in (CELL, *near):
            src.plan(cell, 18)
        answer, gone = city.server.respond, f"!1s{near[1].path()}"
        city.server.respond = lambda path: ((404, b"none") if path.startswith("NodeData/") and gone in path
                                            else answer(path))
        order = [(c, 18) for c in (CELL, *near)]
        for i, (cell, level) in enumerate(order):
            src.following = tuple(order[i+1:])
            if cell == near[1]:
                with pytest.raises(r.Missing):
                    src.pieces(cell, level)
            else:
                assert src.pieces(cell, level)
        assert not tx.denied


def test_a_refusal_ends_the_growing_group_and_the_session(city):
    near, _ = family(3)
    src = source(16)
    with closing(src.get) as tx:
        src.split = src.overlap = True
        tx.more = lambda: True
        for cell in (CELL, *near):
            src.plan(cell, 18)
        src.following = tuple((c, 18) for c in near)
        city.refuse = city.calls+20
        with pytest.raises(r.Denied):
            for cell in (CELL, *near):
                src.pieces(cell, 18)
        calls = tx.requests
        with pytest.raises(r.Denied):
            src.pieces(near[2], 18)
        assert tx.denied and tx.requests == calls


def test_a_full_growing_group_makes_way_for_the_next(city, monkeypatch):
    near, _ = family(6)
    monkeypatch.setattr(r, "MAX_FLIGHT", 60)
    src = source(16)
    with closing(src.get) as tx:
        src.split = src.overlap = True
        tx.more = lambda: True
        order = [(c, 18) for c in (CELL, *near)]
        for cell, level in order:
            src.plan(cell, level)
        for i, (cell, level) in enumerate(order):
            src.following = tuple(order[i+1:])
            assert src.pieces(cell, level)
        assert tx.flights >= 2 and set(mesh(city).values()) == {1}


def test_land_that_nobody_wants_any_more_makes_room():
    """After a departure it would keep out the next models for the whole flight."""
    near, far = family(6)
    src = r.Source(r.Transport(lambda n: None, lambda n: None))
    with closing(src.get):
        def fill(size):
            src.ahead.clear()
            src.staged, src.ahead_bytes, src.ahead_dropped = frozenset(), 0, 0
            for cell in (*near, *far):
                src._keep_ahead({cell: (cell.path(),)}, {cell.path(): bytes(size)})

        count = len(near)+len(far)
        src.companions, src.expected, src.following = near[:1], frozenset(near[1:3]), ((near[3], 18),)
        fill(8)
        src._make_room(CELL, 8)
        assert len(src.ahead) == count and not src.ahead_dropped  # There is room.
        size = r.AHEAD_BUDGET*3//4//count+1
        fill(size)
        src._make_room(near[4], 8)
        # Only as much as needed, and the oldest of what nobody waits for.
        assert src.ahead_dropped == 1 and src.staged == {*near, *far}-{near[5]}
        assert src.ahead_bytes == (count-1)*size == sum(len(b) for b, _ in src.ahead.values())
        assert src.ahead_dropped_bytes == size
        src.companions = near
        src.expected = frozenset(far)
        fill(size)
        src._make_room(CELL, 8)
        assert len(src.ahead) == count  # All of it is still wanted.


def test_packets_that_nothing_uses_never_fill_the_store_for_good(monkeypatch):
    """Over Rio the ground of some areas could not be measured. Their packets blocked all the others."""
    near, far = family(6)
    cells = (*near, *far)
    clock = [1.]
    src = r.Source(r.Transport(lambda n: None, lambda n: None))
    src.clock = lambda: clock[0]
    monkeypatch.setattr(src, "complete", lambda cell, level: cell.path() in src.ahead)
    monkeypatch.setattr(r, "SWAP", 3)
    with closing(src.get):
        size = r.AHEAD_BUDGET*3//4//len(cells)+1

        def fill():
            src.clear_ahead()
            for cell in cells:
                src._keep_ahead({cell: (cell.path(),)}, {cell.path(): bytes(size)})
            src.ahead_dropped = 0

        # A model that came into view next to the aircraft lacks its packets. The last in line give way.
        fill()
        new = CELL
        src.following = tuple((c, 18) for c in (cells[0], new, *cells[1:]))
        src._make_room(cells[0], 8)
        assert src.ahead_dropped == 1 and src.staged == {*cells}-{cells[-1]} and not src.shelved
        # Not if they are about as far. The same packets would come twice.
        fill()
        src.following = tuple((c, 18) for c in (*cells[:-2], new, *cells[-2:]))
        src._make_room(cells[0], 8)
        assert not src.ahead_dropped
        # Nothing lacks its packets, and yet nobody takes any of them.
        fill()
        src.following = tuple((c, 18) for c in cells)
        src.expected = frozenset(cells[:2])
        clock[0] += r.STUCK_S/2
        src._make_room(cells[3], 8)
        assert not src.ahead_dropped
        clock[0] += r.STUCK_S+1
        src._make_room(cells[3], 8)
        assert src.ahead_dropped == 1 and list(src.shelved) == [cells[0]]
        # They stay away for as long, and then get another chance.
        clock[0] += r.STUCK_S+1
        src._keep_ahead({new: (new.path(),)}, {new.path(): bytes(size)})
        src._make_room(cells[3], 8)
        assert cells[0] not in src.shelved
