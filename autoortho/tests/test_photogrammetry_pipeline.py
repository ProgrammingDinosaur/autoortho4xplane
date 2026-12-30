"""Exercise the bounded handoff with real storage, masks and conversion."""
from contextlib import closing
import threading
import time

import pytest

from autoortho.photogrammetry import builder
from autoortho.photogrammetry.coordination import CHUNK, MAX_CREDIT, Gate
from autoortho.tests.test_photogrammetry_refinement import (
    CUSTOM, VIEW, District, FLAT, Session, State,
)


def test_converter_cannot_consume_or_clear_a_waiting_receivers_credit():
    gate = Gate()
    gate.allow(True)
    gate.apply(1, time.monotonic(), {}, 0)
    stop = threading.Event()
    waiting = threading.Event()
    original = gate.lock.wait

    def wait(timeout):
        waiting.set()
        return original(timeout)

    gate.lock.wait = wait
    receiver = threading.Thread(target=gate.check, args=(stop, "network"), kwargs=dict(amount=CHUNK))
    receiver.start()
    try:
        assert waiting.wait(2) and gate.needed()
        gate.check(stop, "cpu", conversion=True)
        gate.check(stop, "disk", conversion=True)
        assert gate.needed()
    finally:
        gate.apply(2, time.monotonic(), {}, CHUNK)
        receiver.join(2)
    assert not receiver.is_alive() and not gate.credit and not gate.needed()


@pytest.mark.parametrize("cancel", [False, True])
def test_next_cell_can_download_during_conversion_but_no_third_job(tmp_path, monkeypatch, cancel):
    converting, release, downloaded = (threading.Event() for _ in range(3))
    real = builder.convert
    keys = []

    def delay(cell, *args, **kwargs):
        if not converting.is_set():
            converting.set()
            assert release.wait(6)
        return real(cell, *args, **kwargs)

    monkeypatch.setattr(builder, "convert", delay)
    with closing(Session(tmp_path, ())) as s:
        s.options, s.view, s.graphics = CUSTOM, VIEW, 512
        s.generation = 1
        s.state = State(0, 1, 1, {}, {}, {})
        s.store.reconcile(s.state)
        s.governor.state = "normal"
        s.gate.clock = lambda: 1.
        s.gate.apply(1, 1., {}, 0)
        s.gate.allow(True)
        s.demand.update(VIEW, CUSTOM, 1.)
        picks = list(s.demand.picks.values())[:3]
        s.demand.picks = {p.key:p for p in picks}
        s.terrain = {p.key: FLAT for p in picks}
        s.builder.stream_cap = 4
        s.builder._airports = lambda epoch: type("Airports", (), {"mask": lambda self, c: None})()

        class LocalSource:
            epoch = 1
            land = staticmethod(lambda: None)
            complete = staticmethod(lambda cell, level: True)

            def pieces(self, cell, level, *args, **kwargs):
                # Use real packet decoding for each approved job.
                keys.append(cell.key)
                parts = District(cell).pieces(cell, level)
                if len(keys) == 2:
                    downloaded.set()
                return parts

        s.builder.source = LocalSource()
        try:
            s._schedule(1.)
            assert converting.wait(3)
            s._collect()
            assert s.finishing and not s.job
            s._schedule(1.5)
            assert downloaded.wait(3)
            for _ in range(10):
                s._collect()
                s._schedule(2.)
            assert len(set(keys)) == len(keys) == 2
            assert s.job is not s.finishing and s.builder.ready.maxsize == 3
            assert s.builder.overlaps == 1
            if cancel:
                s._cancel()
                assert s.finishing.cancel.is_set() and s.job.cancel.is_set()
        finally:
            release.set()
        until = time.monotonic()+3
        while (s.job or s.finishing) and time.monotonic() < until:
            s._collect()
            time.sleep(.005)
        assert not s.job and not s.finishing
        assert len(s.demand.ready) == (0 if cancel else 2)
        assert not s.errors and not s.store.reserved
        assert all(s.store.verify(row.asset) for row in s.demand.ready.values())


def test_early_refill_requires_recent_consumption_and_full_clearance():
    now = [1.]
    gate = Gate(clock=lambda: now[0])
    gate.allow(True)
    gate.apply(1, 1., {}, 2*CHUNK)
    gate.stream(True)
    assert not gate.needed()
    for i in range(2):
        gate.check(threading.Event(), "network", amount=CHUNK)
        gate.receive(CHUNK)
    # Two chunks at once: ask for a quarter second of that traffic, in one grant.
    assert 4*CHUNK < gate.needed() <= MAX_CREDIT
    gate.pause_starts(True)
    assert not gate.needed()
    gate.pause_starts(False)
    for seq, block in enumerate(("network", "disk", "cpu"), 2):
        gate.apply(seq, 1., {block: ["busy"]}, 0)
        assert not gate.needed()
    gate.apply(5, 1., {}, 0)
    assert gate.needed()
    now[0] += .13
    assert not gate.needed()
    gate.stream(False)
    assert not gate.needed() and gate.issued == gate.transferred == 2*CHUNK


@pytest.mark.parametrize("stop", ["pause", "disk", "cpu", "network", "guard", "revoke",
                                  "timeout", "received", "done", "stale"])
def test_opening_hint_needs_live_clearance_and_never_mints_credit(stop):
    from autoortho.photogrammetry.coordination import FIRST_CREDIT, TTL
    now = [2.]
    gate = Gate(clock=lambda: now[0])
    gate.allow(True)
    assert gate.apply(1, now[0], {}, CHUNK)
    gate.opening(True)
    assert gate.needed() == 0
    gate.stream(True)
    gate.opening(True)
    assert gate.needed() == FIRST_CREDIT-CHUNK
    assert gate.issued == CHUNK and not gate.transferred
    assert not gate._take(CHUNK+1)
    if stop == "pause":
        gate.pause_starts(True)
        gate.opening(True)
        gate.pause_starts(False)
    elif stop in ("disk", "cpu", "network"):
        assert gate.apply(2, now[0], {stop: ["busy"]}, 0)
        assert gate.needed() == 0
        gate.opening(True)
        assert gate.apply(3, now[0], {}, 0)
    elif stop == "guard":
        gate.allow(False)
        gate.opening(True)
        gate.allow(True)
    elif stop == "revoke":
        gate.opening(False)
    elif stop == "timeout":
        now[0] += .13
    elif stop == "received":
        gate.check(threading.Event(), "network", amount=CHUNK)
        gate.receive(CHUNK)
    elif stop == "done":
        gate.stream(False)
    elif stop == "stale":
        now[0] += TTL + .01
        assert not gate.needed()
        assert gate.apply(2, now[0], {}, 0)
    assert not gate.needed()
    assert gate.issued == CHUNK and gate.transferred <= CHUNK


def test_parallel_opening_only_requests_when_low():
    from autoortho.photogrammetry.coordination import FIRST_CREDIT
    gate = Gate(clock=lambda: 1.)
    gate.allow(True)
    gate.stream(True)
    assert gate.apply(1, 1., {}, FIRST_CREDIT//2)
    gate.opening(True)
    assert gate.needed() == 0
    gate.check(threading.Event(), "network", amount=CHUNK)
    assert gate.needed() == FIRST_CREDIT//2+CHUNK
    assert gate.apply(2, 1., {}, gate.needed())
    assert not gate.needed()
    gate.opening(False)
    gate.stream(False)
    assert gate.issued == FIRST_CREDIT+CHUNK
    assert gate._take(FIRST_CREDIT)
    assert not gate._take(1)


@pytest.mark.parametrize("mbps,most", [(20, 1 << 20), (100, 6250000), (900, MAX_CREDIT)])
def test_a_group_asks_for_what_the_line_has_carried(mbps, most):
    now = [1.]
    gate = Gate(clock=lambda: now[0])
    gate.allow(True)
    gate.stream(True)
    for i in range(1, 60):
        now[0] = 1+.05*i
        gate.apply(i, now[0], {}, 0)
        gate.receive(int(mbps*125000*.05))
    gate.opening(True)
    assert .9*most <= gate.needed() <= 1.3*most and gate.needed() <= MAX_CREDIT
