"""Helper programs that build models beside the worker."""
import io
import threading
import time

import numpy as np
from PIL import Image
import pytest

from autoortho.photogrammetry import scenery, workshop
from autoortho.photogrammetry.elevation import encode, SIDE
from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.rocktree import Deferred

CELL = Cell.at(19.43, -99.09)
LAND = scenery.Terrain((15.,)*225)
LEVEL = encode(np.zeros((SIDE, SIDE)))
PAINT = io.BytesIO()
Image.effect_noise((1024, 1024), 80).convert("RGB").save(PAINT, "JPEG")


def tower(high=40.):
    """A box on level ground that conversion keeps."""
    x = np.array([[-20, -20], [20, -20], [20, 20], [-20, 20]], float)
    xyz = np.concatenate([np.insert(x, 1, h, axis=1) for h in (15., 15.+high)])
    walls = [f for i in range(4) for j in ((i+1) % 4,) for f in ((i, i+4, j), (j, i+4, j+4))]
    return scenery.Piece(xyz, np.zeros((8, 2)), np.array([*walls, (4, 6, 5), (4, 7, 6)], np.int32),
                         PAINT.getvalue(), level=18)


def order(shop, build=scenery.convert, check=lambda: None, high=40.):
    profile, samples = scenery.Profile(prior=LEVEL), []
    asset = shop.convert(build, check, CELL, [tower(high)], LAND, 512, profile=profile, samples=samples)
    return asset, profile.result, samples


@pytest.fixture(scope="module")
def shop():
    s = workshop.Workshop(2)
    s.open()
    until = time.monotonic()+20
    while len(s.pids) < 2 and time.monotonic() < until:
        time.sleep(.05)
    assert len(s.pids) == 2
    yield s
    s.close()


def test_a_helper_builds_the_same_model(shop):
    here, there = order(workshop.Workshop()), order(shop, build=None)
    assert here[0] == there[0] and here[1] == there[1] == LEVEL
    assert len(here[2]) == len(there[2]) == 1


def test_an_error_arrives_as_it_was(shop):
    with pytest.raises(scenery.NoVisibleGeometry, match="No geometry"):
        order(shop, build=None, high=.01)
    assert len(shop.pids) == 2


def test_a_cancelled_model_stops_waiting_and_the_helper_goes_on(shop):
    def cancelled():
        raise Deferred("Outdated")
    for _ in range(3):  # More often than there are helpers.
        with pytest.raises(Deferred):
            shop.convert(None, cancelled, CELL, [tower()]*90, LAND, 2048, profile=scenery.Profile(prior=LEVEL))
    assert order(shop, build=None)[0]
    assert len(shop.pids) == 2


def test_a_dead_helper_costs_no_model():
    s = workshop.Workshop(1)
    s.open()
    while not s.pids:
        time.sleep(.05)
    s.all[0].child.kill()
    s.all[0].child.wait()
    assert order(s)[0]  # Built here.
    until = time.monotonic()+20
    while not s.pids and time.monotonic() < until:
        time.sleep(.05)
    assert order(s, build=None)[0] and s.built == 1  # Another one took its place.
    child = s.all[0].child
    s.close()
    assert child.poll() is not None and order(s)[0]


def test_close_while_a_helper_starts_or_reports_a_broken_link(monkeypatch):
    from types import SimpleNamespace

    s = workshop.Workshop(1)
    closed = []
    helper = SimpleNamespace(close=lambda: closed.append(True))

    def finish_starting():
        s.close()
        return helper

    s.all.append(None)
    monkeypatch.setattr(workshop, "_Helper", finish_starting)
    s._start()
    assert closed == [True] and not s.all and not s.free
    s._discard(helper)  # A concurrent build also observed the closed connection.
    assert closed == [True] and not s.failures


@pytest.mark.parametrize("shutdown", [False, True])
def test_a_stalled_helper_is_reaped_even_during_startup(monkeypatch, shutdown):
    """A child that connected can still stop before the handshake finishes."""
    from contextlib import nullcontext
    from types import SimpleNamespace as NS

    started, killed, reaped = threading.Event(), threading.Event(), threading.Event()

    def accept():
        started.set()
        killed.wait(3)
        raise EOFError()

    door = NS(accept=accept, address=("127.0.0.1", 1), _listener=NS(_socket=NS(settimeout=lambda s: None)))
    child = NS(kill=killed.set, wait=lambda timeout: reaped.set())
    monkeypatch.setattr(workshop, "Listener", lambda *a, **kw: nullcontext(door))
    monkeypatch.setattr(workshop, "launch", lambda env: child)
    monkeypatch.setattr(workshop, "START_S", 15. if shutdown else .1)
    s = workshop.Workshop(1)
    try:
        s.open()
        assert started.wait(2)
        assert s.convert(lambda **kw: "local", lambda: None) == "local"
        if shutdown:
            s.close()
        assert reaped.wait(1) and killed.is_set()
    finally:
        killed.set()
        s.close()


def test_a_cancelled_reply_is_drained_outside_the_pool_lock():
    from types import SimpleNamespace as NS

    calls = []
    helper = workshop._Helper.__new__(workshop._Helper)
    helper.late = True
    helper.link = NS(poll=lambda *a: True, send=lambda job: calls.append("send"),
                     recv=lambda: calls.append("recv") or ("reply",))
    s = workshop.Workshop(1)
    s.all.append(helper)
    s.free.append(helper)
    assert s._take(lambda: None) is helper
    assert not calls
    assert helper.build(lambda: None, ()) == ("reply",)
    assert calls == ["recv", "send", "recv"] and not helper.late


@pytest.mark.parametrize("blocked", ["send", "recv"])
def test_stopped_helper_cannot_hold_up_an_ipc_transfer(monkeypatch, blocked):
    """poll() cannot protect a blocked send or a reply that stops after its header."""
    from types import SimpleNamespace

    killed = threading.Event()

    def exchange(operation):
        if operation == blocked:
            if killed.wait(2):
                raise EOFError()
            pytest.fail("Stuck in helper transfer")

    def start(helper):
        helper.child = SimpleNamespace(pid=1, kill=killed.set, wait=lambda timeout: None)
        helper.link = SimpleNamespace(send=lambda job: exchange("send"), poll=lambda timeout: True,
                                      recv=lambda: exchange("recv"), close=lambda: None)

    monkeypatch.setattr(workshop._Helper, "connect", start)
    monkeypatch.setattr(workshop, "STUCK_S", .1)
    s = workshop.Workshop(1)
    try:
        s.open()
        until = time.monotonic()+2
        while not s.pids and time.monotonic() < until:
            time.sleep(.005)
        assert s.pids
        monkeypatch.setattr(s, "open", lambda: None)  # No replacement for this test.
        assert s.convert(lambda **kw: "local", lambda: None) == "local"
        assert killed.is_set() and s.failures == 1 and not s.pids
    finally:
        s.close()


def test_cancelled_job_cannot_leave_a_stopped_helper_busy_forever():
    from types import SimpleNamespace

    helper = workshop._Helper.__new__(workshop._Helper)
    helper.link = SimpleNamespace(poll=lambda: False)
    helper.late = True
    helper.until = time.monotonic()-1
    with pytest.raises(workshop.Broken):
        helper.ready()


def test_without_a_working_helper_everything_is_built_here(monkeypatch):
    def broken():
        raise OSError("Blocked")
    monkeypatch.setattr(workshop, "_Helper", broken)
    s = workshop.Workshop(4)
    s.open()
    until = time.monotonic()+5
    while s.count and time.monotonic() < until:
        time.sleep(.01)
    assert s.count == 0 and order(s)[0]
    before = threading.active_count()
    s.open()
    assert threading.active_count() == before


def test_the_number_of_helpers_follows_the_limit_of_the_user(monkeypatch):
    monkeypatch.setattr(workshop.os, "cpu_count", lambda: 32)
    for limit, count in (("0", 4), ("", 4), ("8", 2), ("4", 1), ("2", 1)):
        monkeypatch.setenv(workshop.THREADS, limit)
        assert workshop.helpers() == count
