"""The far textures' share of the download slots (AO_DL_FAR_SHARE, off).

At the loading screen's burst X-Plane's near reads, which need many images
each, held every slot of the download stage, and the reads of textures 20 km
or more out (a row of level 3 or the tail of level 2: a few images each)
waited behind them. With a share, the first middle- or far-band read goes
before the first near read while fewer of them than their share are in
flight; near reads keep the rest of the slots."""

import types

import pytest

from autoortho.tests import test_download_stage as _stage_tests
from autoortho.tests.test_download_stage import (
    _fake_chunk,
    _fill,
    _make_stage,
    _read_chunk,
    _warm_chunk,
    healthy_broker,  # noqa: F401 (fixture)
)

# The stage helpers import getortho as a top-level module (their sys.path
# insert), a module object other than autoortho.getortho: patch that one.
getortho = _stage_tests.getortho


def _stage(monkeypatch, share, max_outstanding=8):
    if share is None:
        monkeypatch.delenv("AO_DL_FAR_SHARE", raising=False)
    else:
        monkeypatch.setenv("AO_DL_FAR_SHARE", str(share))
    return _make_stage(max_outstanding=max_outstanding)


def _take(stage):
    with stage._admit_cv:
        pending = stage._take_admissible_locked()
    return None if pending is None else pending.obj


def _park(stage, objs):
    for obj in objs:
        assert stage.dispatch(obj, (), {}, 0) is True


@pytest.fixture
def counted(monkeypatch):
    names = []
    monkeypatch.setattr(getortho, "bump", lambda name, n=1: names.append(name))
    return names


def test_the_switch():
    share = getortho._far_share_fraction
    assert share({}) == 0.0
    assert share({"AO_DL_FAR_SHARE": "0.25"}) == 0.25
    assert share({"AO_DL_FAR_SHARE": "2"}) == 0.75
    assert share({"AO_DL_FAR_SHARE": "-1"}) == 0.0
    assert share({"AO_DL_FAR_SHARE": "x"}) == 0.0
    assert share({"AO_DL_FAR_SHARE": "nan"}) == 0.0
    assert share({"AO_DL_FAR_SHARE": ""}) == 0.0


def test_off_by_default_near_reads_go_first(healthy_broker, monkeypatch):
    _, stage = _stage(monkeypatch, None)
    try:
        assert stage._share_slots == 0
        assert stage._deferred._share is None
        stage._request_drain = lambda: None
        stage._start = lambda *a: None
        held = _fill(stage, 8, prefetch=False)
        middle = [_read_chunk(13) for _ in range(3)]
        near = [_read_chunk(0) for _ in range(3)]
        _park(stage, middle + near)
        taken = []
        for obj in held[:6]:
            stage._release(obj)
            taken.append(_take(stage))
        assert taken == near + middle
        assert stage._share_outstanding == 0
    finally:
        stage.stop(timeout=2.0)


def test_the_share_goes_before_near_reads_up_to_its_slots(healthy_broker, monkeypatch, counted):
    _, stage = _stage(monkeypatch, 0.25)  # 2 of 8 slots
    try:
        assert stage._share_slots == 2
        stage._request_drain = lambda: None
        stage._start = lambda *a: None
        held = _fill(stage, 8, prefetch=False)  # near reads hold every slot
        near = [_read_chunk(0) for _ in range(3)]
        middle = [_read_chunk(13), _read_chunk(12), _read_chunk(30)]
        _park(stage, near + middle)
        assert stage._deferred.share_size() == 3
        assert stage._deferred.live_size() == 6

        stage._release(held[0])
        first = _take(stage)
        stage._release(held[1])
        second = _take(stage)
        # By priority within the share: 12, then 13.
        assert [first, second] == [middle[1], middle[0]]
        assert first._stage_share_ahead and second._stage_share_ahead
        assert stage._share_outstanding == 2
        # At its share: near reads again, in their order.
        stage._release(held[2])
        assert _take(stage) is near[0]
        stage._release(held[3])
        assert _take(stage) is near[1]
        # A share read finishes: the next goes ahead again.
        stage._release(first)
        assert stage._share_outstanding == 1
        assert _take(stage) is middle[2]
        assert counted.count("dl_far_share_ahead") == 3
        stage._release(held[4])
        assert _take(stage) is near[2]
        assert stage.outstanding() <= 8
    finally:
        stage.stop(timeout=2.0)


def test_without_near_reads_the_far_ones_take_every_slot(healthy_broker, monkeypatch, counted):
    _, stage = _stage(monkeypatch, 0.25)
    try:
        stage._request_drain = lambda: None
        stage._start = lambda *a: None
        held = _fill(stage, 8, prefetch=False)
        middle = [_read_chunk(13) for _ in range(5)]
        _park(stage, middle)
        for obj in held[:5]:
            stage._release(obj)
        assert [_take(stage) for _ in range(5)] == middle
        # In the plain order: not ahead of anything, still counted in.
        assert stage._share_outstanding == 5
        assert counted.count("dl_far_share_ahead") == 0
        assert not any(obj._stage_share_ahead for obj in middle)
        for obj in middle:
            stage._release(obj)
        assert stage._share_outstanding == 0
    finally:
        stage.stop(timeout=2.0)


def test_background_work_and_row_ahead_are_not_the_share(healthy_broker, monkeypatch):
    _, stage = _stage(monkeypatch, 0.25)
    try:
        assert stage._is_share(_read_chunk(13))
        assert stage._is_share(_read_chunk(30))
        assert stage._is_share(_warm_chunk(13))  # the read it waits for
        assert not stage._is_share(_read_chunk(0))
        assert not stage._is_share(_warm_chunk(36))
        assert not stage._is_share(_fake_chunk(prefetch=True, priority=13))
        rows = _fake_chunk(priority=getortho.ROW_AHEAD_WINDOW_PRIORITY)
        rows.fetch_purpose = "read_ahead"
        assert not stage._is_share(rows)
        stage._request_drain = lambda: None
        stage._start = lambda *a: None
        held = _fill(stage, 8, prefetch=False)
        warm = _warm_chunk(36)
        _park(stage, [rows, warm])
        assert stage._deferred.share_size() == 0
        stage._release(held[0])
        assert _take(stage) is rows
        # Background goes after all live work, as before, within its
        # budget (8 - 2 reserved).
        for obj in held[1:4]:
            stage._release(obj)
        assert _take(stage) is warm
    finally:
        stage.stop(timeout=2.0)


def test_a_promoted_far_read_leaves_the_share(healthy_broker, monkeypatch):
    _, stage = _stage(monkeypatch, 0.25)
    try:
        stage._request_drain = lambda: None
        stage._start = lambda *a: None
        _fill(stage, 8, prefetch=False)
        obj = _read_chunk(13)
        obj.chunk_id = "far-1"
        _park(stage, [obj])
        assert stage._deferred.share_size() == 1
        obj.priority = 0  # the texture came near
        assert stage._deferred.reprioritize("far-1", 0)
        assert stage._deferred.share_size() == 0
        assert stage._deferred.live_size() == 1
        obj.priority = 13
        assert stage._deferred.reprioritize("far-1", 13)
        assert stage._deferred.share_size() == 1
        assert len(stage._deferred.items()) == 1
        assert [pending.obj for pending in stage._deferred.drain()] == [obj]
        assert stage._deferred.empty()
    finally:
        stage.stop(timeout=2.0)


def test_the_queue_order_with_a_share_heap_is_the_plain_order():
    queue = getortho._DeferredAdmissionQueue(
        lambda obj: getattr(obj, "prefetch", False),
        share_class=lambda obj: obj.priority >= 10,
    )
    objs = [_read_chunk(p) for p in (13, 0, 30, 6, 12, 0)]
    for n, obj in enumerate(objs):
        obj.chunk_id = f"c{n}"
        queue.put_nowait(types.SimpleNamespace(obj=obj))
    order = []
    while True:
        pending = queue.pop_head(False)
        if pending is None:
            break
        order.append(pending.obj.priority)
    assert order == [0, 0, 6, 12, 13, 30]
    assert queue.empty()


def test_a_share_read_goes_to_the_broker_at_the_near_priority(monkeypatch):
    seen = []

    class Broker:
        def submit_async(self, url, headers=None, priority=0, timeout=None, request_id=None):
            seen.append(priority)
            return types.SimpleNamespace(add_done_callback=lambda fn: None)

        def cancel(self, request_id):
            pass

    monkeypatch.setattr(getortho, "_get_http2_client", lambda: Broker())
    getter = types.SimpleNamespace(
        _settle_attempt=lambda *a, **k: None, _abandon_duplicate_waiters=lambda obj: None
    )
    stage = getortho._BrokerDownloadStage(getter, 4, workers=1)
    try:
        request = getortho._NetworkRequest("http://x.test/b", {}, (5, 10), 0.0, "a", 0, None)
        plain = _read_chunk(13)
        stage._send(getortho._AsyncDownload(plain, (), {}, 0, request))
        ahead = _read_chunk(13)
        ahead._stage_share_ahead = True
        stage._send(getortho._AsyncDownload(ahead, (), {}, 0, request))
        assert seen == [13, getortho.PRIORITY_LIVE]
        # Its release forgets it.
        ahead._stage_share_admitted = True
        stage._share_outstanding = 1
        stage._outstanding = 1
        stage._release(ahead)
        assert ahead._stage_share_ahead is False
        assert stage._share_outstanding == 0
    finally:
        stage._active.clear()  # fake chunks: nothing to cancel
        stage.stop(timeout=0.5)



def test_a_share_read_stays_at_the_near_priority_when_reprioritized(monkeypatch):
    # promote and reprioritize_deferred resend a request's priority to the
    # broker: a share read's must stay the near one it was sent at.
    sent = []

    class Broker:
        def reprioritize(self, request_id, priority):
            sent.append((request_id, priority))
            return True

        def cancel(self, request_id):
            pass

    monkeypatch.setattr(getortho, "_get_http2_client", lambda: Broker())
    getter = types.SimpleNamespace(
        _settle_attempt=lambda *a, **k: None, _abandon_duplicate_waiters=lambda obj: None
    )
    stage = getortho._BrokerDownloadStage(getter, 4, workers=1)
    try:
        ahead = _read_chunk(13)
        ahead._stage_share_ahead = True
        ahead._broker_request_id = "r-ahead"
        plain = _read_chunk(13)
        plain._broker_request_id = "r-plain"
        stage.promote(ahead, 12)
        stage.promote(plain, 12)
        assert sent == [("r-ahead", getortho.PRIORITY_LIVE), ("r-plain", 12)]
        sent.clear()
        stage._active["r-ahead"] = types.SimpleNamespace(obj=ahead)
        stage._active["r-plain"] = types.SimpleNamespace(obj=plain)
        stage.reprioritize_deferred()
        assert sorted(sent) == [("r-ahead", getortho.PRIORITY_LIVE), ("r-plain", 13)]
    finally:
        stage._active.clear()  # fake chunks: nothing to cancel
        stage.stop(timeout=0.5)
