"""What the receiver takes next, and which models may be built side by side."""
from contextlib import closing
from dataclasses import replace
from queue import Queue
import threading
import time
from types import SimpleNamespace as NS

import pytest

from autoortho.photogrammetry import builder, detail, rocktree as r, zone
from autoortho.photogrammetry.builder import Builder, Job
from autoortho.photogrammetry.demand import Demand
from autoortho.photogrammetry.geo import Cell, below, wrap
from autoortho.photogrammetry.session import Session
from autoortho.tests.test_photogrammetry_refinement import CELL, CUSTOM, District, FLAT, State, VIEW


class Packets:
    """A source that knows only which models are complete in memory."""

    def __init__(self, *here):
        self.here, self.queued, self.fed = set(here), (), 0

    def land(self):
        pass

    def complete(self, cell, level):
        return (cell.ident, level) in self.here

    def feed(self):
        self.fed += 1
        return self.fed < 5


def queue(source, *jobs):
    b = object.__new__(Builder)
    b.source, b.queued, b.jobs = source, [], Queue()
    b.gate = NS(clear=lambda *names: True)
    for job in jobs:
        b.jobs.put(job)
    return b


def job(key, level=18, age=0.):
    made = Job(1, NS(cell=Cell.of(key), key=key), level, 1024, FLAT, whole=True)
    made.created = time.monotonic()-age
    return made


KEYS = below(CELL.ident)


def test_a_complete_model_goes_before_one_that_still_waits():
    source = Packets((KEYS[1], 18))
    first, second = job(KEYS[0]), job(KEYS[1])
    b = queue(source, first, second)
    assert b._next_job() is second and b.queued == [first]
    assert source.queued == ()  # Nothing had to be announced yet.


def test_the_receiver_keeps_the_line_busy_until_one_is_complete():
    source = Packets()
    b = queue(source, job(KEYS[0]), job(KEYS[1]))
    feed = source.feed

    def arrives():
        if source.fed == 2:
            source.here.add((KEYS[1], 18))
        return feed()

    source.feed = arrives
    assert b._next_job().pick.key == KEYS[1] and source.fed == 3
    assert [cell.ident for cell, _ in source.queued] == list(KEYS[:2])


@pytest.mark.parametrize("age,fed", ((0., 5), (builder.PASSED_S+1, 0)))
def test_nothing_waits_for_ever(age, fed):
    """Without anything on its way, or after a while, the oldest one gets the line to itself."""
    source = Packets(*((KEYS[1], 18),) if age else ())
    b = queue(source, job(KEYS[0], age=age), job(KEYS[1]))
    assert b._next_job().pick.key == KEYS[0] and source.fed == fed


@pytest.mark.parametrize("name", ("land", "feed", "complete"))
@pytest.mark.parametrize("fault", (r.Denied("Google HTTP 403"), r.Retry("Mesh transport error 7"), KeyError("ours")))
def test_a_fault_between_two_models_belongs_to_a_model(name, fault):
    """A refusal must reach the session. An end of the thread would start a new worker, and new requests."""
    source, owners = Packets(), []

    def broken(*args):
        owners.append(b.current)
        raise fault

    b = queue(source, job(KEYS[0]), job(KEYS[1]))
    b.current = None
    setattr(source, name, broken)
    got = b._next_job()
    assert got.pick.key == KEYS[0] and got.fault is fault and owners == [got]
    assert b.current is None and [j.pick.key for j in b.queued] == [KEYS[1]]
    seen = []
    b.results, b._notify = NS(put_nowait=seen.append), lambda: None
    b._process(b._build, got, builder.Outcome(got))
    assert [o.error for o in seen] == ["Invalid" if isinstance(fault, KeyError) else type(fault).__name__]


def test_requests_between_two_models_have_an_owner():
    source, owners = Packets(), []
    b = queue(source, job(KEYS[0]), job(KEYS[1]))
    b.current, b.transport, b.shutdown = None, None, threading.Event()
    feed = source.feed
    source.feed = lambda: owners.append(b._stop_event()) or feed()
    first = b._next_job()
    assert owners and set(owners) == {first.cancel}
    assert b._stop_event() is b.shutdown


def test_a_cancelled_job_leaves_the_queue_first():
    gone = job(KEYS[1])
    gone.cancel.set()
    b = queue(Packets(), job(KEYS[0]), gone)
    assert b._next_job() is gone


@pytest.mark.parametrize("resource", ["disk", "cpu"])
def test_idle_receiver_recovers_side_jobs_after_a_veto(tmp_path, resource):
    with closing(Session(tmp_path, ())) as s:
        b = s.builder
        s.gate.clock = lambda: 1.
        s.gate.allow(True)
        s.gate.apply(1, 1., {resource: ["busy"]}, 0)
        idle, built = threading.Event(), []
        b._prepare = idle.set
        b._build = lambda item, outcome: built.append(item.pick.key)
        for i in range(builder.MAX_SIDES):
            key = Cell(CELL.row+i, CELL.col).ident
            item = s.sides[key] = job(key, level=16)
            item.side = True
            b.offer(item)
        assert idle.wait(3) and not b.backlog and not built
        assert b.side_jobs.qsize() == builder.MAX_SIDES

        # No new job or wake-up. Local packets need no network grant.
        keys = list(s.sides)
        s.gate.apply(2, 1., {"network": ["busy"]}, 0)
        deadline = time.monotonic()+2
        while s.sides and time.monotonic() < deadline:
            s._collect()
            time.sleep(.005)
        assert built == keys
        assert not s.sides and b.side_jobs.empty() and b.results.empty()


def test_neighbours_follow_each_other_and_others_do_not_wait(tmp_path, monkeypatch):
    """Two areas share the heights of their edge, so the second one needs the fit of the first."""
    release, started, received = threading.Event(), [], []
    real = builder.convert

    def slow(cell, *args, **kwargs):
        started.append(cell)
        if cell == CELL:
            assert release.wait(8)
        return real(cell, *args, **kwargs)

    class Local(Packets):
        epoch = 1

        def complete(self, cell, level):
            return True

        def pieces(self, cell, level, *args, **kwargs):
            received.append(cell)
            return District(cell).pieces(cell, level)

    monkeypatch.setattr(builder, "convert", slow)
    beside, away = Cell(CELL.row+1, CELL.col+1), Cell(CELL.row+4, CELL.col)
    with closing(Session(tmp_path, ())) as s:
        s.options, s.view, s.graphics, s.generation = CUSTOM, VIEW, 512, 1
        s.state = State(0, 1, 1, {}, {}, {})
        s.store.reconcile(s.state)
        s.gate.clock = lambda: 1.
        s.gate.apply(1, 1., {}, 0)
        s.gate.allow(True)
        s.demand.update(VIEW, CUSTOM, 1.)
        s.builder._airports = lambda epoch: NS(mask=lambda cell: None)
        s.builder.source = Local()
        home = s.demand.picks[CELL.ident]
        try:
            for cell in (CELL, beside, away):
                pick = replace(home, key=cell.ident, cell=cell, level=18, texture=1024)
                s.demand.picks[pick.key] = pick
                s.sides[pick.key] = Job(1, pick, 18, 1024, FLAT, whole=True)
                s.builder.jobs.put_nowait(s.sides[pick.key])
            until = time.monotonic()+5
            while s.sides.keys() & {away.ident} and time.monotonic() < until:
                s._collect()
                time.sleep(.005)
            assert set(received) == {CELL, beside, away} and set(started) == {CELL, away}
        finally:
            release.set()
        until = time.monotonic()+5
        while s.sides and time.monotonic() < until:
            s._collect()
            time.sleep(.005)
        assert started[-1] == beside and not s.sides and not s.errors
        assert {(1, CELL), (1, beside), (1, away)} <= s.builder.alignment.fits.keys()


def test_touching_areas():
    assert builder._touch(CELL, CELL) and builder._touch(CELL, Cell(CELL.row-1, CELL.col+1))
    assert not builder._touch(CELL, Cell(CELL.row+2, CELL.col)) and not builder._touch(CELL, Cell(CELL.row, CELL.col-2))


def test_the_last_quarter_keeps_the_place_of_its_area():
    """The other three are on display only when it is there too."""
    d = Demand(False)
    d.update(VIEW, CUSTOM, 1.)
    home = d.picks[CELL.ident]
    picks = [replace(home, key=k, cell=Cell.of(k), level=18, texture=1024, distance=500.+100*i)
             for i, k in enumerate(KEYS)]
    d.picks.update({p.key: p for p in picks})
    d.fitted.add(CELL.ident)
    d.split = detail.Plan(parts={p.key: p.distance for p in picks}, sharp=set(KEYS), children={CELL.ident: KEYS})
    first = d.quarters(1., 9)
    # Together, and with the place of the best one.
    assert {p.key for p in first} == set(KEYS) and {p.distance for p in first} == {500.}
    for p in picks[:3]:
        d.ready[p.key] = NS(level=p.cell.sharpest, key=p.key)
        d.validated.add(p.key)
    last, = d.quarters(1.2, 9)
    assert last.key == KEYS[3] and last.distance == 0.


def test_the_reach_of_the_levels_grows_together():
    assert detail.widened(detail.REACH, 1.) == pytest.approx(detail.REACH)
    assert detail.widened(detail.REACH, zone.GROW) == pytest.approx(detail.FAR)
    half = detail.widened(detail.REACH[:2], (1+zone.GROW)/2)
    assert half == pytest.approx([(a+b)/2 for a, b in zip(detail.REACH[:2], detail.FAR)])


def test_the_frame_of_an_area():
    for cell in (CELL, Cell.of(KEYS[2]), CELL.parent(14)):
        lat, lon, width, height = cell.frame
        assert (lat, wrap(lon), width, height) == pytest.approx((cell.lat, wrap(cell.lon), cell.width, cell.height))
        assert Cell.of(cell.ident) == cell


def test_a_limit_of_the_governor_takes_effect_at_once():
    d = Demand(False)
    d.graphics, d.reach, d.reach_at = 3072, zone.GROW, float("inf")
    d.staged = type("All", (), {"__contains__": lambda self, cell: True})()
    d.update(VIEW, CUSTOM, 1.)
    far = lambda: max(p.zone for p in d.picks.values() if p.level == 18)
    out = lambda: max(p.distance for p in d.picks.values())
    before, land = far(), out()
    d.limits = 1., .5
    d.regroup = True
    d.update(replace(VIEW, seq=2), CUSTOM, 9.)
    assert d.reach == 1. and far() <= CUSTOM.near_m < before and out() < .7*land
    d.limits = zone.GROW, 1.
    d.update(replace(VIEW, seq=3), CUSTOM, 20.)
    assert out() == land
