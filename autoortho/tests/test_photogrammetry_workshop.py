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


@pytest.mark.skipif(workshop.sys.platform != "win32", reason="Windows helper mapping")
def test_mapped_build_survives_reuse_before_publication():
    from types import SimpleNamespace as NS

    helper = workshop._Helper()
    obj = b"x" * (1 << 20)
    asset = NS(obj=obj, dds=b"day", lit=b"night")
    block, location = workshop._pack(asset, None)
    assert block is not None and not asset.obj and not asset.dds and not asset.lit
    try:
        helper.link = NS(recv=lambda: (None, asset, [], b"profile", location))
        reply = helper._reply()
        other = NS(obj=b"y" * len(obj), dds=b"two", lit=b"")
        reused, second = workshop._pack(other, block)
        assert reused is block
        helper.link = NS(recv=lambda: (None, other, None, None, second))
        assert helper._reply()[1].lit == b""
        assert reply == (None, NS(obj=obj, dds=b"day", lit=b"night"), [], b"profile")
    finally:
        block.close()


def test_mapping_unavailable_keeps_the_entire_ordinary_reply(monkeypatch):
    from types import SimpleNamespace as NS

    def unavailable(**kwargs):
        raise OSError("No mapping")

    monkeypatch.setattr(workshop, "sys", NS(platform="win32"))
    monkeypatch.setattr(workshop, "SharedMemory", unavailable)
    obj = b"x" * (1 << 20)
    asset = NS(obj=obj, dds=b"day", lit=b"night")
    assert workshop._pack(asset, None) == (None, ())
    assert (asset.obj, asset.dds, asset.lit) == (obj, b"day", b"night")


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


def test_extra_helpers_reserve_imagery_and_shared_memory(monkeypatch):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry.adaptive import Brake

    mib = 1 << 20
    brake = Brake()
    cap = NS(threads=32, load=lambda: 20, system_free=8192*mib, worker_rss=384*mib,
             ram_limit=0, rss=1024*mib)
    status = dict(admission="normal", reductions=0, graphics_mb=2048)

    def room(shared=False, free=4096):
        card = NS(free=free, shared=shared)
        return workshop.extra_helpers(cap, brake, card, 3072, status)

    assert room() == 4
    for shared in (False, True):  # No reading of the card, no allowance.
        card = NS(free=4096, shared=shared)
        assert workshop.extra_helpers(cap, brake, card, None, status) == 0
    cap.threads = 8
    assert room() == 0
    cap.threads = 32
    brake.reason = "imagery"
    assert room() == 0
    brake.reason, brake.load = "", 75.
    assert room() == 0
    brake.load = 0.
    cap.load = lambda: 62.5  # Twelve free, eleven for the imagery burst and existing workers.
    assert room() == 1
    cap.load = lambda: 10
    status["reductions"] = 1
    assert room() == 0
    status["reductions"] = 0
    cap.system_free = (1408+workshop.HELPER_MB)*mib
    assert room() == 1 and room(shared=True) == 0
    cap.system_free = 8192*mib
    # Resident textures are already in free RAM. Reserve just the unspent 1024 MiB.
    assert room(shared=True, free=1408+1024+2*workshop.HELPER_MB) == 2
    cap.ram_limit = cap.rss+(384+workshop.HELPER_MB-1)*mib
    assert room() == 0
    cap.ram_limit = 0
    cap.worker_rss = 840*mib
    assert room() == 0
    monkeypatch.setattr(workshop.sys, "platform", "darwin")
    cap.worker_rss = 384*mib
    assert workshop.extra_helpers(cap, brake, None, 3072, status) == 0


def test_an_already_waiting_land_job_gets_the_next_free_converter():
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace as NS
    s = workshop.Workshop(4)
    s.all = [NS(link=True, ready=lambda: True) for _ in range(4)]
    waiting, resume = threading.Event(), threading.Event()

    def check():
        waiting.set()
        assert resume.wait(3)

    with ThreadPoolExecutor(max_workers=2) as pool:
        land = pool.submit(s._take, check, land=True)
        try:
            assert waiting.wait(2)
            s._back(s.all[0])
            blocked = threading.Event()
            detail = pool.submit(s._take, blocked.set)
            assert blocked.wait(2)
            # The detail job can use the second converter while the first
            # stays available to the earlier land job.
            s._back(s.all[1])
            assert detail.result(2) is s.all[1]
            resume.set()
            assert land.result(2) is s.all[0]
        finally:
            resume.set()
            with s.lock:
                s.closed = True
                s.lock.notify_all()


def test_bursts_with_idle_helpers_between_them_do_not_start_more_children(monkeypatch):
    from types import SimpleNamespace as NS
    monkeypatch.setattr(workshop.os, "cpu_count", lambda: 32)
    monkeypatch.setenv(workshop.THREADS, "32")
    s = workshop.Workshop(4)
    s.all = [NS(link=True) for _ in range(4)]
    monkeypatch.setattr(s, "open", lambda: pytest.fail("Launched a child for a burst"))
    for now in range(10, 20):
        s.free, s.waiters = s.all[:2], 0
        s.adjust(4, now)
        s.free, s.waiters = [], 2
        s.adjust(4, now+.2)
        s.adjust(4, now+.8)
    assert s.count == 4


@pytest.mark.parametrize("pressure", [False, True])
def test_grow_for_waiting_conversions_then_reap_unused_children(monkeypatch, pressure, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry.builder import Builder, FINE_LANES, LAND_LANES
    from autoortho.photogrammetry.coordination import Gate

    closed = []

    class Helper:
        link = child = None

        def connect(self):
            self.link, self.child = True, NS(pid=id(self))

        def watch(self):
            pass

        def ready(self):
            return True

        def close(self):
            closed.append(id(self))

    def until(predicate):
        end = time.monotonic()+3.
        while not predicate():
            assert time.monotonic() < end
            time.sleep(.005)

    monkeypatch.setattr(workshop, "_Helper", Helper)
    monkeypatch.setattr(workshop.os, "cpu_count", lambda: 32)
    limit = 8 if pressure else 6
    monkeypatch.setenv(workshop.THREADS, str(4*limit))
    b = Builder(tmp_path, (), None, Gate())
    s = b.shop = workshop.Workshop(workshop.helpers())
    now = [10.]
    actual = s.adjust
    monkeypatch.setattr(s, "adjust", lambda extra, t: actual(extra, now[0]))
    try:
        assert s.maximum == limit and s.count == 4
        s.open()
        until(lambda: len(s.free) == 4)
        busy = [s._take(lambda: None) for _ in range(4)]
        b.adjust_helpers(4)
        now[0] += 1.
        b.adjust_helpers(4)
        assert s.count == 4  # All in use, but no finished work waits.
        with ThreadPoolExecutor(max_workers=1) as pool:
            for target in range(5, limit+1):
                deadline = time.monotonic()+4

                def check():
                    if time.monotonic() > deadline:
                        raise TimeoutError("No helper became available")

                waiting = pool.submit(s._take, check)
                until(lambda: s.waiters)
                now[0] += 2.
                b.adjust_helpers(4)
                assert s.count == target-1
                now[0] += .3
                b.adjust_helpers(4)
                assert s.count == target
                busy.append(waiting.result(3))
        assert len(b.lanes) > FINE_LANES+LAND_LANES
        if pressure:
            b.adjust_helpers(0)
            assert s.count == 4 and not closed  # No interrupted conversion.
            assert s.grow_after >= now[0]+workshop.RECOVER_S
        for h in busy:
            s._back(h)
        if not pressure:
            assert s.count == limit
            now[0] += 4.
            b.adjust_helpers(4)
        until(lambda: len(closed) == limit-4)
        assert s.count == len(s.pids) == 4 and not s.failures
    finally:
        b.close()
    assert len(set(closed)) == len(closed) == limit
    assert not any(lane.is_alive() for lane in b.lanes)
