"""Unit tests for the asynchronous chunk download stage in ``getortho``.

These cover the split of ``Chunk.get()`` into a non-blocking
``begin_network_attempt`` / ``finish_network_attempt`` pair, and the admission
rules of ``_BrokerDownloadStage`` (bounded outstanding work with slots reserved
for live requests).  Nothing here touches the network.
"""

import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aoconfig  # noqa: E402
import getortho  # noqa: E402


JPEG = b"\xff\xd8\xff" + b"\x00" * 64


class FakeResponse:
    def __init__(self, status_code=200, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {"content-type": "image/jpeg"}
        self.closed = False

    def close(self):
        self.closed = True


class FakeFuture:
    def __init__(self, response=None, error=None):
        self._response = response
        self._error = error

    def exception(self):
        return self._error

    def result(self):
        if self._error is not None:
            raise self._error
        return self._response


@pytest.fixture
def chunk(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "tile_completion_tracker", None, raising=False)
    return getortho.Chunk(
        1, 2, "BI", 13, cache_dir=str(tmp_path), tile_id="tile-1"
    )


def _prepare(chunk):
    request = chunk.begin_network_attempt()
    assert isinstance(request, getortho._NetworkRequest)
    return request


# ---------------------------------------------------------------------------
# begin_network_attempt
# ---------------------------------------------------------------------------

def test_begin_network_attempt_reports_backoff_instead_of_sleeping(chunk):
    chunk.attempt = 5
    request = _prepare(chunk)

    assert request.delay == pytest.approx(0.5)
    assert chunk.attempt == 6
    assert request.url.startswith("https://t.ssl.ak.tiles.virtualearth.net/")
    assert chunk.download_started.is_set()


def test_begin_network_attempt_stops_after_max_attempts(chunk):
    chunk.attempt = getortho.MAX_TOTAL_ATTEMPTS
    outcome = chunk.begin_network_attempt()

    assert isinstance(outcome, getortho._AttemptOutcome)
    assert outcome.resolved is True
    assert chunk.permanent_failure is True
    assert chunk.failure_reason == "max_total_attempts"
    assert chunk.ready.is_set()


def test_begin_network_attempt_honours_cancellation(chunk):
    chunk.cancelled = True
    outcome = chunk.begin_network_attempt()

    assert isinstance(outcome, getortho._AttemptOutcome)
    assert outcome.resolved is True
    assert chunk.data is None


# ---------------------------------------------------------------------------
# finish_network_attempt
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("header", ["X-VE-Tile-Info", "x-ve-tile-info"])
def test_provider_no_tile_answer_fails_chunk_for_good(chunk, header):
    # Bing's no-imagery answer: HTTP 200, a 1 KB PNG and this header.
    request = _prepare(chunk)
    outcome = chunk.finish_network_attempt(
        request,
        FakeResponse(
            200,
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
            headers={header: "no-tile", "content-type": "image/png"},
        ),
    )

    assert outcome.resolved is True
    assert chunk.permanent_failure is True
    assert chunk.failure_reason == "no_imagery"
    assert chunk.data == b""
    assert chunk.ready.is_set()
    assert not os.path.exists(chunk.cache_path)


def test_successful_response_persists_and_marks_ready(chunk):
    request = _prepare(chunk)
    outcome = chunk.finish_network_attempt(request, FakeResponse(200, JPEG))

    assert outcome.resolved is True
    assert outcome.retry_request is None
    assert chunk.data == JPEG
    assert chunk.ready.is_set()
    assert chunk.permanent_failure is False


def test_non_jpeg_body_is_rejected_but_still_resolves(chunk):
    request = _prepare(chunk)
    outcome = chunk.finish_network_attempt(
        request, FakeResponse(200, b"<html>nope</html>")
    )

    assert outcome.resolved is True
    assert chunk.data == b""
    assert chunk.ready.is_set()


def test_permanent_status_is_terminal(chunk):
    request = _prepare(chunk)
    outcome = chunk.finish_network_attempt(request, FakeResponse(404))

    assert outcome.resolved is True
    assert chunk.permanent_failure is True
    assert chunk.failure_reason == "404"
    assert chunk.ready.is_set()


def test_transient_status_requests_backoff_without_sleeping(chunk):
    request = _prepare(chunk)
    outcome = chunk.finish_network_attempt(request, FakeResponse(429))

    assert outcome.resolved is False
    assert outcome.requeue_delay > 0
    assert chunk.permanent_failure is False
    assert chunk.retry_count == 1


def test_transient_status_gives_up_after_max_retries(chunk):
    request = _prepare(chunk)
    chunk.retry_count = getortho.MAX_TRANSIENT_RETRIES[503] - 1
    outcome = chunk.finish_network_attempt(request, FakeResponse(503))

    assert outcome.resolved is True
    assert chunk.permanent_failure is True
    assert chunk.failure_reason == "503_max_retries"


def test_apple_403_rotates_token_once_then_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "tile_completion_tracker", None, raising=False)
    resets = []

    class FakeAppleTokenService:
        generation = 7
        version = "v1"
        apple_token = "token-a"

        def snapshot(self, wait=True):
            return (
                self.apple_token,
                self.version,
                self.generation,
                True,
            )

        def reset_apple_maps_token(
            self,
            expected_generation=None,
            status_code=None,
        ):
            resets.append(expected_generation)
            FakeAppleTokenService.generation += 1
            FakeAppleTokenService.apple_token = "token-b"

    monkeypatch.setattr(
        getortho, "apple_token_service", FakeAppleTokenService(), raising=False
    )
    chunk = getortho.Chunk(3, 4, "APPLE", 14, cache_dir=str(tmp_path))

    request = _prepare(chunk)
    assert "token-a" in request.url

    outcome = chunk.finish_network_attempt(request, FakeResponse(403))
    assert resets == [7]
    assert outcome.resolved is False
    retry = outcome.retry_request
    assert retry is not None
    assert "token-b" in retry.url
    assert retry.apple_retried is True
    assert retry.delay == 0.0

    # A second 403 on the retry must not rotate the token again.
    outcome = chunk.finish_network_attempt(retry, FakeResponse(403))
    assert resets == [7]
    assert outcome.retry_request is None
    assert outcome.resolved is False


# ---------------------------------------------------------------------------
# error handling
# ---------------------------------------------------------------------------

def test_cancellation_error_is_terminal_and_silent(chunk):
    request = _prepare(chunk)
    outcome = chunk.finish_network_attempt(
        request, error=getortho.BrokerCancelledError("cancelled")
    )

    assert outcome.resolved is True
    assert outcome.requeue_delay == 0.0
    assert outcome.retry_request is None
    assert chunk.cancelled is True
    assert chunk.ready.is_set()


def test_connection_error_requests_backoff(chunk):
    request = _prepare(chunk)
    outcome = chunk.finish_network_attempt(
        request, error=getortho.requests.exceptions.ConnectionError("boom")
    )

    assert outcome.resolved is False
    assert outcome.requeue_delay > 0
    assert chunk.cancelled is False


def test_broker_timeouts_stop_retrying_and_use_fallback(chunk):
    request = _prepare(chunk)
    outcome = None
    for _ in range(getortho.MAX_BROKER_TIMEOUT_ATTEMPTS):
        outcome = chunk.finish_network_attempt(
            request,
            error=getortho.BrokerTimeoutError(
                "provider request timed out"
            ),
        )

    assert outcome.resolved is True
    assert outcome.requeue_delay == 0.0
    assert chunk.permanent_failure is True
    assert chunk.failure_reason == "broker_timeout"
    assert chunk.ready.is_set()


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def unanswered(monkeypatch):
    clock = _Clock()
    registry = getortho.UnansweredChunks(hold_s=300.0, clock=clock)
    monkeypatch.setattr(getortho, "unanswered_chunks", registry)
    return registry, clock


def _time_out_for_good(chunk):
    request = _prepare(chunk)
    for _ in range(getortho.MAX_BROKER_TIMEOUT_ATTEMPTS):
        chunk.finish_network_attempt(
            request, error=getortho.BrokerTimeoutError("provider request timed out")
        )
    assert chunk.failure_reason == "broker_timeout"


def test_an_image_that_timed_out_for_good_is_not_waited_for_again(
    chunk, unanswered, tmp_path
):
    """The same image asked for again by another open of the texture waited
    another 39 s on the loading screen (ref1, 2026-12-09). Now it settles at
    once and the lower-zoom fallbacks fill it."""
    registry, _clock = unanswered
    _time_out_for_good(chunk)
    assert registry.holds(chunk)

    again = getortho.Chunk(1, 2, "BI", 13, cache_dir=str(tmp_path), tile_id="tile-2")
    getter = getortho.ChunkGetter.__new__(getortho.ChunkGetter)

    assert getortho.ChunkGetter.submit(getter, again) is False

    assert again.permanent_failure and again.failure_reason == "unanswered"
    assert again.ready.is_set() and again.data == b""


def test_a_prefetch_of_it_counts_as_failed_not_as_no_room(
    chunk, unanswered, tmp_path, monkeypatch
):
    _time_out_for_good(chunk)
    again = getortho.Chunk(1, 2, "BI", 13, cache_dir=str(tmp_path))
    getter = getortho.ChunkGetter.__new__(getortho.ChunkGetter)
    getter.WORKING = threading.Event()
    getter.WORKING.set()
    monkeypatch.setattr(getortho, "_prefetch_allowed_for", lambda obj: True)

    status = getortho.ChunkGetter.submit_prefetch(getter, again)

    assert status == getortho.PrefetchSubmitStatus.CANCELLED
    assert again.failure_reason == "unanswered" and again.ready.is_set()


def test_it_is_tried_again_once_the_hold_ends(chunk, unanswered, tmp_path):
    registry, clock = unanswered
    _time_out_for_good(chunk)
    other = getortho.Chunk(2, 2, "BI", 13, cache_dir=str(tmp_path))
    assert not registry.holds(other)  # only that image

    clock.now += 301.0

    assert not registry.holds(chunk)


def test_an_unanswered_image_is_not_taken_for_one_the_provider_lacks(chunk, unanswered):
    """A stretched level from it is not saved (R23): the provider may answer
    on the next flight."""
    _time_out_for_good(chunk)
    assert chunk.failure_reason not in getortho._PROVIDER_LACKS
    assert "unanswered" not in getortho._PROVIDER_LACKS


def test_the_memory_of_unanswered_images_stays_bounded(tmp_path, monkeypatch):
    clock = _Clock()
    registry = getortho.UnansweredChunks(hold_s=300.0, clock=clock)
    monkeypatch.setattr(getortho.UnansweredChunks, "MAX_ENTRIES", 3)
    chunks = [getortho.Chunk(i, 0, "BI", 13, cache_dir=str(tmp_path)) for i in range(5)]
    for c in chunks:
        registry.note(c)
    assert len(registry._until) == 3
    assert registry.holds(chunks[-1])


def test_unrelated_retries_do_not_consume_broker_timeout_budget(chunk):
    request = _prepare(chunk)
    chunk.attempt = 10

    outcome = chunk.finish_network_attempt(
        request,
        error=getortho.BrokerTimeoutError("provider request timed out"),
    )

    assert outcome.resolved is False
    assert chunk.broker_timeout_count == 1
    assert chunk.permanent_failure is False


@pytest.mark.parametrize("wrapped", [False, True])
def test_queue_timeouts_retry_soon_without_using_timeout_budget(chunk, wrapped):
    # A request that expired in the broker queue never reached the provider:
    # it must not count toward the timeout budget that fails a chunk for good.
    request = _prepare(chunk)
    for _ in range(getortho.MAX_BROKER_TIMEOUT_ATTEMPTS + 1):
        error = getortho.BrokerQueueTimeoutError("timed out waiting in broker queue")
        if wrapped:
            # The synchronous path re-raises broker timeouts as requests ones.
            try:
                raise getortho.requests.exceptions.Timeout(str(error)) from error
            except getortho.requests.exceptions.Timeout as exc:
                error = exc
        outcome = chunk.finish_network_attempt(request, error=error)

        assert outcome.resolved is False
        assert outcome.requeue_delay == 0.25
    assert chunk.broker_timeout_count == 0
    assert chunk.permanent_failure is False


def test_unexpected_error_does_not_backoff(chunk):
    request = _prepare(chunk)
    outcome = chunk.finish_network_attempt(request, error=ValueError("weird"))

    assert outcome.resolved is False
    assert outcome.requeue_delay == 0.0


# ---------------------------------------------------------------------------
# Getter finalisation
# ---------------------------------------------------------------------------

class _StubGetter(getortho.Getter):
    def __init__(self):
        self.submitted = []
        self.abandoned = []
        self._inflight_objs = set()
        self._inflight_objs_lock = threading.Lock()

    def submit(self, obj, *args, **kwargs):
        self.submitted.append(obj)
        return True

    def _abandon_duplicate_waiters(self, obj):
        self.abandoned.append(obj)


@pytest.fixture
def retries(monkeypatch):
    # Drive both queues ourselves. No sockets, workers or real-time sleeps.
    monkeypatch.setattr(getortho.ChunkGetter, "_create_async_stage", lambda self: None)
    monkeypatch.setattr(getortho, "_prefetch_allowed_for", lambda obj: True)
    monkeypatch.setattr(getortho, "_get_http2_client", lambda: None)
    monkeypatch.setattr(getortho.Chunk, "get_cache", lambda self: False)
    getter = getortho.ChunkGetter(0)
    getter._queued_chunk_objs = {}
    getter._queued_chunk_ids = set()
    getter._queued_chunk_waiters = {}
    return getter


def _take(getter, obj):
    queue = getter.prefetch_queue if obj.prefetch else getter.live_queue
    item = queue.get_nowait()
    queue.task_done()
    assert item[0] is obj
    obj.in_flight, obj.in_queue = True, False
    getter._inflight_objs.add(obj)


@pytest.mark.parametrize("cancel_first", [True, False])
@pytest.mark.parametrize("failure", [500, 503, "timeout"])
def test_cancelled_retry_hands_off_once_to_live_reader(
    retries, chunk, tmp_path, failure, cancel_first
):
    getter = retries
    chunk.prefetch = True
    chunk.priority = getortho.PRIORITY_PREFETCH + 4
    assert getter.submit(chunk)
    _take(getter, chunk)
    request = _prepare(chunk)
    if failure == "timeout":
        outcome = chunk.finish_network_attempt(
            request, error=getortho.BrokerTimeoutError("timeout")
        )
    else:
        outcome = chunk.finish_network_attempt(request, FakeResponse(failure))
    assert outcome.requeue_delay > 0 and not outcome.resolved

    def reader(priority):
        return getortho.Chunk(1, 2, "BI", 13, priority=priority, cache_dir=str(tmp_path))

    first, urgent, late = reader(18), reader(0), reader(7)
    settled = []
    for obj in (chunk, first, urgent, late):
        obj.add_settled_callback(settled.append)
    if cancel_first:
        chunk.cancel()
    assert getter.submit(first)
    assert getter.submit(urgent)
    if not cancel_first:
        chunk.cancel()

    # Run the delayed callback. The urgent read now owns exactly one retry.
    getter._settle_attempt(chunk, (), {}, False, quiet=True)
    assert getter._queued_chunk_objs.get(chunk.chunk_id) is urgent
    assert getter.queue_depths() == {"live": 1, "prefetch": 0}
    assert urgent.attempt == 1 and urgent.retry_count == chunk.retry_count
    assert urgent.broker_timeout_count == chunk.broker_timeout_count
    assert getter.submit(late)
    # An obsolete completion cannot erase the new owner or wake its readers.
    getter._settle_attempt(chunk, (), {}, True, quiet=True)
    assert chunk.chunk_id in getter._queued_chunk_ids
    assert not any(c.ready.is_set() for c in (first, urgent, late))
    _take(getter, urgent)
    again = urgent.finish_network_attempt(_prepare(urgent), FakeResponse(503))
    assert again.requeue_delay > 0
    assert getter._settle_attempt(urgent, (), {}, False, quiet=True)
    _take(getter, urgent)
    assert urgent.finish_network_attempt(_prepare(urgent), FakeResponse(200, JPEG)).resolved
    getter._settle_attempt(urgent, (), {}, True, quiet=True)
    assert all(c.ready.is_set() and c.data == JPEG for c in (first, urgent, late))
    assert all(settled.count(c) == 1 and not c.in_queue and not c.in_flight
               for c in (chunk, first, urgent, late))
    assert not getter._inflight_objs
    assert not getter._queued_chunk_objs and not getter._queued_chunk_ids
    assert not getter._queued_chunk_waiters and getter.live_queue.empty()


@pytest.mark.parametrize("shutdown", [True, False])
def test_cancelled_owner_with_terminal_callback(retries, chunk, tmp_path, shutdown):
    getter = retries
    assert getter.submit(chunk)
    _take(getter, chunk)
    other = getortho.Chunk(1, 2, "BI", 13, cache_dir=str(tmp_path))
    assert getter.submit(other)
    chunk.cancel()
    if shutdown:
        getter.WORKING.clear()
    getter._settle_attempt(chunk, (), {}, True, quiet=True)
    if shutdown:
        assert other.cancelled and other.ready.is_set() and not other.in_queue
        assert not getter._queued_chunk_objs and getter.live_queue.empty()
    else:
        assert not other.ready.is_set()
        _take(getter, other)
        assert other.finish_network_attempt(_prepare(other), FakeResponse(200, JPEG)).resolved
        getter._settle_attempt(other, (), {}, True, quiet=True)
        assert other.data == JPEG
    assert not getter._queued_chunk_waiters


def test_broker_backoff_keeps_a_reader_after_owner_deadline(
    retries, chunk, tmp_path, monkeypatch
):
    """Exercise the real scheduler, admission and completion threads."""
    from concurrent.futures import Future

    sent = []
    backoff = threading.Event()

    class Broker:
        def submit_async(self, url, *, request_id, **kwargs):
            sent.append(request_id)
            future = Future()
            future.request_id = request_id
            future.set_result(FakeResponse(500) if len(sent) == 1 else FakeResponse(200, JPEG))
            return future

    monkeypatch.setattr(getortho, "_get_http2_client", lambda: Broker())
    getter = retries
    stage = getortho._BrokerDownloadStage(getter, 4, workers=1)
    getter._async_stage = stage
    schedule = stage._schedule

    def after_error(delay, fn, *args):
        if fn == getter._settle_attempt:
            # The provider has replied. The retry timer now owns the work.
            chunk.release_after_deadline()
            assert getter.submit(other)
            backoff.set()
        schedule(delay, fn, *args)

    monkeypatch.setattr(stage, "_schedule", after_error)
    other = getortho.Chunk(1, 2, "BI", 13, cache_dir=str(tmp_path))
    settled = threading.Event()
    other.add_settled_callback(lambda _: settled.set())
    try:
        assert getter.submit(chunk)
        _take(getter, chunk)
        assert stage.dispatch(chunk, (), {}, 0)
        assert backoff.wait(2) and chunk.cancelled
        obj, args, kwargs = getter.live_queue.get(timeout=3)
        getter.live_queue.task_done()
        assert obj is other
        obj.in_flight, obj.in_queue = True, False
        assert stage.dispatch(obj, args, kwargs, 0)
        assert settled.wait(2)
        assert other.data == JPEG and len(sent) == 2
        assert stage.outstanding() == 0 and getter.live_queue.empty()
        assert not getter._queued_chunk_waiters and not getter._queued_chunk_objs
    finally:
        getter.stop()


def test_cancelled_waiter_is_released_and_stale_cancel_leaves_new_owner(
    retries, chunk, tmp_path
):
    getter = retries
    assert getter.submit(chunk)
    _take(getter, chunk)
    duplicate = getortho.Chunk(1, 2, "BI", 13, cache_dir=str(tmp_path))
    assert getter.submit(duplicate)
    duplicate.cancel()
    chunk.cancel()
    getter._settle_attempt(chunk, (), {}, False, quiet=True)
    assert not duplicate.in_queue and duplicate._settled
    assert getter.live_queue.empty() and not getter._queued_chunk_objs

    newer = getortho.Chunk(1, 2, "BI", 13, cache_dir=str(tmp_path),
                          priority=getortho.PRIORITY_PREFETCH)
    newer.prefetch = True
    assert getter.submit(newer)
    assert getter.cancel_chunks([chunk]) == 0
    assert getter._queued_chunk_objs[chunk.chunk_id] is newer
    assert getter.cancel_chunks([newer]) == 1
    assert not getter._queued_chunk_objs and newer.cancelled


def test_http_outcomes_count_successes_and_errors_once(chunk, monkeypatch):
    from collections import Counter
    counts = Counter()
    monkeypatch.setattr(getortho, "bump_many", counts.update)
    monkeypatch.setattr(getortho, "bump", lambda k, n=1: counts.update({k: n}))
    for status in (500, 503, 200):
        chunk.finish_network_attempt(_prepare(chunk), FakeResponse(status, JPEG))
    assert (counts["req_ok"], counts["req_err"]) == (1, 2)


def test_finalize_does_not_resubmit_cancelled_chunks(chunk):
    getter = _StubGetter()
    chunk.cancelled = True
    chunk.in_flight = True
    getter._inflight_objs.add(chunk)

    assert getter._finalize_attempt(chunk, (), {}, False) is False
    assert getter.submitted == []
    assert chunk.in_flight is False
    assert chunk not in getter._inflight_objs


def test_finalize_does_not_resubmit_permanent_failures(chunk):
    getter = _StubGetter()
    chunk.permanent_failure = True

    assert getter._finalize_attempt(chunk, (), {}, False) is False
    assert getter.submitted == []


def test_finalize_resubmits_transient_failures(chunk):
    getter = _StubGetter()
    chunk.in_flight = True

    assert getter._finalize_attempt(chunk, (), {}, False) is True
    assert getter.submitted == [chunk]


def test_finalize_abandons_waiters_when_resubmit_is_refused(chunk):
    class _RefusingGetter(_StubGetter):
        def submit(self, obj, *args, **kwargs):
            return False

    getter = _RefusingGetter()
    assert getter._finalize_attempt(chunk, (), {}, False) is False
    assert getter.abandoned == [chunk]


# ---------------------------------------------------------------------------
# Stage admission
# ---------------------------------------------------------------------------

class _RecordingGetter:
    def __init__(self):
        self.settled = []
        self.abandoned = []

    def _settle_attempt(self, obj, args, kwargs, resolved, error=None,
                        quiet=False):
        self.settled.append((obj, resolved, error, quiet))

    def _abandon_duplicate_waiters(self, obj):
        self.abandoned.append(obj)
        obj.cancelled = True


def _make_stage(max_outstanding=8):
    getter = _RecordingGetter()
    stage = getortho._BrokerDownloadStage(getter, max_outstanding, workers=1)
    return getter, stage


def _fake_chunk(prefetch=False, priority=0):
    obj = getortho.Chunk.__new__(getortho.Chunk)
    obj.prefetch = prefetch
    obj.priority = priority
    return obj


def test_stage_reserves_capacity_for_live_requests():
    _, stage = _make_stage(max_outstanding=8)
    try:
        # 8 slots, 2 reserved => background may take at most 6.
        for _ in range(6):
            assert stage._try_admit(_fake_chunk(prefetch=True)) is True
        assert stage._try_admit(_fake_chunk(prefetch=True)) is False

        # Live work can still use the reserved remainder.
        assert stage._try_admit(_fake_chunk(priority=0)) is True
        assert stage._try_admit(_fake_chunk(priority=0)) is True
        assert stage._try_admit(_fake_chunk(priority=0)) is False
        assert stage.outstanding() == 8
    finally:
        stage.stop(timeout=2.0)


def test_stage_releases_slots():
    _, stage = _make_stage(max_outstanding=4)
    try:
        obj = _fake_chunk(prefetch=True)
        assert stage._try_admit(obj) is True
        assert stage.outstanding() == 1
        stage._release(obj)
        assert stage.outstanding() == 0
    finally:
        stage.stop(timeout=2.0)


def test_stage_release_uses_admission_class_after_live_promotion():
    _, stage = _make_stage(max_outstanding=4)
    try:
        obj = _fake_chunk(prefetch=True, priority=100)
        assert stage._try_admit(obj) is True
        assert stage._background_outstanding == 1
        obj.prefetch = False
        obj.priority = 0
        stage._release(obj)
        assert stage._background_outstanding == 0
        assert stage.outstanding() == 0
    finally:
        stage.stop(timeout=2.0)


def test_targeted_stale_cancel_keeps_promoted_deferred_work():
    _, stage = _make_stage(max_outstanding=4)
    try:
        obj = _fake_chunk(prefetch=False, priority=0)
        obj.chunk_id = "promoted"
        pending = getortho._DeferredDispatch(obj, (), {}, 0)
        stage._deferred.put_nowait(
            pending,
            item_key=obj.chunk_id,
            item_priority=obj.priority,
        )
        assert stage.cancel_deferred_chunks({obj.chunk_id}) == 0
        assert stage.deferred_depth() == 1
    finally:
        stage.stop(timeout=2.0)


def test_stale_cancel_cannot_remove_a_new_deferred_prefetch():
    _, stage = _make_stage(max_outstanding=4)
    try:
        obj = _fake_chunk(prefetch=True, priority=100)
        obj.chunk_id = "replacement"
        pending = getortho._DeferredDispatch(obj, (), {}, 0)
        stage._deferred.put_nowait(pending, item_key=obj.chunk_id, item_priority=100)
        assert stage.cancel_deferred_chunks({obj.chunk_id: object()}) == 0
        assert stage.deferred_depth() == 1
        assert stage.cancel_deferred_chunks({obj.chunk_id: obj}) == 1
    finally:
        stage.stop(timeout=2.0)


def test_stage_classifies_healing_priority_as_background():
    _, stage = _make_stage(max_outstanding=4)
    try:
        assert stage._is_background(
            _fake_chunk(priority=getortho.PRIORITY_NETWORK_HEALING)
        ) is True
        assert stage._is_background(
            _fake_chunk(priority=getortho.PRIORITY_LIVE)
        ) is False
    finally:
        stage.stop(timeout=2.0)


def test_stage_declines_unknown_call_shapes():
    getter, stage = _make_stage(max_outstanding=4)
    try:
        obj = _fake_chunk()
        assert stage.dispatch(obj, ("positional",), {}, 0) is False
        assert stage.dispatch(obj, (), {"session": object()}, 0) is False
        assert stage.outstanding() == 0
        assert getter.settled == []
    finally:
        stage.stop(timeout=2.0)


def test_stage_scheduler_runs_deferred_work():
    _, stage = _make_stage(max_outstanding=4)
    try:
        done = threading.Event()
        stage._schedule(0.01, done.set)
        assert done.wait(timeout=5.0) is True
    finally:
        stage.stop(timeout=2.0)


def test_completion_exception_releases_admission_and_settles():
    getter, stage = _make_stage(max_outstanding=4)
    obj = _fake_chunk()
    obj.tile_id = "tile"
    obj.chunk_id = "chunk"
    obj._broker_request_id = "request"
    obj.finish_network_attempt = lambda *_args: (_ for _ in ()).throw(
        RuntimeError("token refresh failed")
    )
    state = getortho._AsyncDownload(
        obj,
        (),
        {},
        0,
        object(),
    )
    state.started_at = getortho.time.monotonic()

    try:
        assert stage._try_admit(obj)
        stage._apply_result(
            state,
            FakeFuture(response=FakeResponse(403)),
        )

        assert stage.outstanding() == 0
        assert len(getter.settled) == 1
        assert getter.settled[0][0] is obj
        assert getter.settled[0][1] is False
        assert isinstance(getter.settled[0][2], RuntimeError)
    finally:
        stage.stop(timeout=2.0)


# ---------------------------------------------------------------------------
# Strict admission: capacity never falls back to a synchronous download
# ---------------------------------------------------------------------------

@pytest.fixture
def healthy_broker(monkeypatch):
    """Pretend a broker client is available without opening a socket."""

    sentinel = object()
    monkeypatch.setattr(getortho, "_get_http2_client", lambda: sentinel)
    return sentinel


def _fill(stage, count, prefetch=True):
    held = []
    for _ in range(count):
        obj = _fake_chunk(prefetch=prefetch,
                          priority=getortho.PRIORITY_PREFETCH if prefetch else 0)
        assert stage._try_admit(obj) is True
        held.append(obj)
    return held


def test_dispatch_defers_instead_of_falling_back_to_sync(healthy_broker):
    getter, stage = _make_stage(max_outstanding=4)
    try:
        started = []
        stage._start = lambda obj, args, kwargs, idx: started.append(obj)
        _fill(stage, 4, prefetch=False)

        obj = _fake_chunk(priority=0)
        assert stage.dispatch(obj, (), {}, 0) is True, (
            "a full stage must keep ownership instead of forcing a "
            "synchronous request"
        )
        assert started == []
        assert stage.deferred_depth() == 1
        assert stage.outstanding() == 4
        assert getter.settled == []
    finally:
        stage.stop(timeout=2.0)


def test_release_admits_deferred_work(healthy_broker):
    _, stage = _make_stage(max_outstanding=2)
    try:
        started = []
        stage._start = lambda obj, args, kwargs, idx: started.append(obj)
        held = _fill(stage, 2, prefetch=False)

        deferred = _fake_chunk(priority=0)
        assert stage.dispatch(deferred, (), {}, 0) is True
        assert stage.deferred_depth() == 1

        stage._release(held[0])

        deadline = time.monotonic() + 5.0
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started == [deferred]
        assert stage.deferred_depth() == 0
        assert stage.outstanding() == 2
    finally:
        stage.stop(timeout=2.0)


def test_deferred_queue_serves_live_work_first(healthy_broker):
    _, stage = _make_stage(max_outstanding=4)
    try:
        started = []
        stage._start = lambda obj, args, kwargs, idx: started.append(obj)
        held = _fill(stage, 4, prefetch=False)

        background = _fake_chunk(prefetch=True,
                                 priority=getortho.PRIORITY_PREFETCH)
        live = _fake_chunk(priority=0)
        assert stage.dispatch(background, (), {}, 0) is True
        assert stage.dispatch(live, (), {}, 0) is True
        assert stage.deferred_depth() == 2

        stage._release(held[0])
        deadline = time.monotonic() + 5.0
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started == [live], "live work must overtake queued prefetch"
    finally:
        stage.stop(timeout=2.0)


def test_background_saturation_still_lets_live_work_proceed(healthy_broker):
    """Prefetch fills its whole budget; a live chunk still gets a slot."""

    _, stage = _make_stage(max_outstanding=8)
    try:
        started = []
        stage._start = lambda obj, args, kwargs, idx: started.append(obj)
        # 8 slots, 2 reserved for live => background saturates at 6.
        held = _fill(stage, 6, prefetch=True)
        assert stage._try_admit(_fake_chunk(prefetch=True)) is False

        queued_background = [
            _fake_chunk(prefetch=True, priority=getortho.PRIORITY_PREFETCH)
            for _ in range(5)
        ]
        for obj in queued_background:
            assert stage.dispatch(obj, (), {}, 0) is True
        assert stage.deferred_depth() == 5

        live = _fake_chunk(priority=0)
        assert stage.dispatch(live, (), {}, 0) is True

        deadline = time.monotonic() + 5.0
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started == [live], (
            "the reserved live slots must be usable while prefetch is "
            "saturated and queued"
        )
        assert stage.deferred_depth() == 5

        # Freeing background slots then releases queued prefetch work.
        stage._release(held[0])
        stage._release(held[1])
        deadline = time.monotonic() + 5.0
        while len(started) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started[1] in queued_background
    finally:
        stage.stop(timeout=2.0)


def test_deferred_overflow_requeues_quietly_instead_of_going_sync(healthy_broker):
    getter, stage = _make_stage(max_outstanding=2)
    try:
        stage._max_deferred = 1
        stage._BACKPRESSURE_TIMEOUT = 0.05
        stage._start = lambda obj, args, kwargs, idx: None
        _fill(stage, 2, prefetch=False)

        first = _fake_chunk(priority=0)
        assert stage.dispatch(first, (), {}, 0) is True
        assert stage.deferred_depth() == 1

        overflow = _fake_chunk(priority=0)
        assert stage.dispatch(overflow, (), {}, 0) is True, (
            "overflow must be requeued, never handed back for a synchronous "
            "download"
        )
        assert stage.deferred_depth() == 1
        assert getter.settled == [(overflow, False, None, True)]
    finally:
        stage.stop(timeout=2.0)


def test_dispatch_declines_when_no_broker_is_available(monkeypatch):
    getter, stage = _make_stage(max_outstanding=2)
    monkeypatch.setattr(getortho, "_get_http2_client", lambda: None)
    try:
        assert stage.dispatch(_fake_chunk(priority=0), (), {}, 0) is False
        assert getter.settled == []
    finally:
        stage.stop(timeout=2.0)


def test_stop_retires_deferred_chunks(healthy_broker):
    getter, stage = _make_stage(max_outstanding=1)
    try:
        stage._start = lambda obj, args, kwargs, idx: None
        _fill(stage, 1, prefetch=False)
        parked = _fake_chunk(priority=0)
        assert stage.dispatch(parked, (), {}, 0) is True
        assert stage.deferred_depth() == 1
    finally:
        stage.stop(timeout=2.0)

    assert getter.abandoned == [parked]
    assert getter.settled == [(parked, False, None, True)]
    assert stage.deferred_depth() == 0


def test_shutdown_race_retires_deferring_chunk(healthy_broker):
    """Stop racing an in-progress defer must not spawn a sync download."""

    getter, stage = _make_stage(max_outstanding=1)
    stage._start = lambda obj, args, kwargs, idx: None
    _fill(stage, 1, prefetch=False)
    stage.stop(timeout=2.0)

    late = _fake_chunk(priority=0)
    # dispatch() already declined (the stage is gone), but a caller that got
    # past that check must still be handled without touching the network.
    assert stage.dispatch(late, (), {}, 0) is False
    assert stage._defer(getortho._DeferredDispatch(late, (), {}, 0)) is True
    assert getter.abandoned == [late]
    assert getter.settled == [(late, False, None, True)]


def test_peak_outstanding_never_exceeds_configured_admission(healthy_broker):
    """Hammer dispatch from several threads; the bound must hold exactly."""

    max_outstanding = 6
    getter, stage = _make_stage(max_outstanding=max_outstanding)
    admitted = []
    admitted_lock = threading.Lock()

    def _fake_start(obj, args, kwargs, idx):
        with admitted_lock:
            admitted.append(obj)
        # Return the slot the way a completed download would.
        stage._release(obj)

    try:
        stage._start = _fake_start
        chunks = [_fake_chunk(priority=0) for _ in range(200)]

        def _worker(items):
            for obj in items:
                assert stage.dispatch(obj, (), {}, 0) is True

        threads = [
            threading.Thread(target=_worker, args=(chunks[i::4],))
            for i in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30.0)

        deadline = time.monotonic() + 10.0
        while stage.deferred_depth() and time.monotonic() < deadline:
            time.sleep(0.01)

        assert stage.deferred_depth() == 0
        assert len(admitted) == len(chunks)
        assert stage.peak_outstanding() <= max_outstanding
        assert getter.settled == []
    finally:
        stage.stop(timeout=2.0)


# ---------------------------------------------------------------------------
# Ordered admission, and the start warm's images as background work
# (2026-12-14 smoke replay: reads at 13 waited 8.6 s at the start while the
# workers admitted the warm's images at 36-47 into every slot that freed)
# ---------------------------------------------------------------------------

def _read_chunk(priority=13):
    """X-Plane's read of a middle-distance texture."""
    return _fake_chunk(priority=priority)


def _warm_chunk(priority=36):
    """An image of the start warm's plan (its band: 36 to 47, rest 50)."""
    obj = _fake_chunk(priority=priority)
    obj.fetch_purpose = getortho.START_WARM_PURPOSE
    return obj


class _PressureRecorder:
    def __init__(self):
        self.calls = []

    def update_download_pressure(self, active, *, prefetch_in_flight=None,
                                 slots=None):
        self.calls.append((active, prefetch_in_flight, slots))


def _until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_the_warms_planned_images_are_background_work():
    _, stage = _make_stage(max_outstanding=8)
    try:
        floor = min(getortho.start_focus.PRIORITIES
                    + (getortho.start_focus.RING_PRIORITY,))
        assert floor == 36
        assert getortho._start_warm_background_floor() == 36
        for priority in (36, 40, 44, 47, getortho.PRIORITY_READ_AHEAD):
            assert stage._is_background(_warm_chunk(priority)) is True
            # Not prefetch: prefetch's cancellations leave them alone.
            assert stage._is_prefetch(_warm_chunk(priority)) is False
        # Raised by a read below the band, or a read the warm adopted (its
        # priority + 1): live.
        for priority in (35, 31, 21, 13, 1, 0):
            assert stage._is_background(_warm_chunk(priority)) is False
        # The same priorities for other work: live, as before.
        for purpose in (None, "read_ahead", "fallback"):
            obj = _fake_chunk(priority=40)
            obj.fetch_purpose = purpose
            assert stage._is_background(obj) is False
        assert stage._is_background(_fake_chunk(prefetch=True)) is True
        assert stage._is_prefetch(_fake_chunk(prefetch=True)) is True
        assert stage._is_background(
            _fake_chunk(priority=getortho.PRIORITY_PREFETCH)
        ) is True
    finally:
        stage.stop(timeout=2.0)


def test_the_warms_floor_never_reaches_a_rows_window(monkeypatch):
    settings = getortho.start_warm_state.settings
    monkeypatch.setattr(settings, "priorities", (5, 6, 7, 8))
    monkeypatch.setattr(settings, "ring_priority", 9)
    assert getortho._start_warm_background_floor() == (
        getortho.ROW_AHEAD_WINDOW_PRIORITY + 1
    )
    monkeypatch.setattr(settings, "priorities", (40, 44, 45, 46))
    monkeypatch.setattr(settings, "ring_priority", 38)
    assert getortho._start_warm_background_floor() == 38


def test_a_free_slot_goes_to_the_deferred_reads_not_the_warm(healthy_broker):
    """The burst: reads at 13 deferred behind a full stage, then the warm
    floods the workers. Each slot that frees goes to a read first, then the
    warm takes the background budget only."""

    _, stage = _make_stage(max_outstanding=8)
    try:
        started = []
        stage._start = lambda obj, args, kwargs, idx: started.append(obj)
        # Only the workers admit here: no drain on the scheduler thread.
        stage._request_drain = lambda: None
        held = _fill(stage, 8, prefetch=False)
        reads = [_read_chunk(13) for _ in range(3)]
        for obj in reads:
            assert stage.dispatch(obj, (), {}, 0) is True
        assert stage.deferred_depth() == 3 and started == []

        warm = [_warm_chunk(36 + n % 12) for n in range(40)]
        for n, obj in enumerate(warm):
            if n < 6:
                stage._release(held[n])
            assert stage.dispatch(obj, (), {}, 0) is True
        # The first three slots freed went to the reads; of the next three,
        # the warm got one: its budget is 8 - 2 reserved, and five live
        # downloads still held slots.
        assert started[:3] == reads
        assert all(obj in warm for obj in started[3:])
        assert started[3] is warm[0]  # first by priority, then arrival
        assert stage._background_outstanding == len(started) - 3
        assert stage.outstanding() <= 8
        # A later read goes at once, ahead of every deferred warm image.
        late = _read_chunk(13)
        stage._release(held[6])
        assert stage.dispatch(late, (), {}, 0) is True
        assert started[-1] is late
        assert stage.deferred_depth() == len(warm) - (len(started) - 4)
    finally:
        stage.stop(timeout=2.0)


def test_the_drain_serves_deferred_reads_before_the_warm(healthy_broker):
    _, stage = _make_stage(max_outstanding=8)
    try:
        started = []
        stage._start = lambda obj, args, kwargs, idx: started.append(obj)
        held = _fill(stage, 8, prefetch=False)
        warm = [_warm_chunk(36 + n % 12) for n in range(30)]
        for obj in warm:
            assert stage.dispatch(obj, (), {}, 0) is True
        reads = [_read_chunk(13), _read_chunk(12), _read_chunk(14)]
        for obj in reads:
            assert stage.dispatch(obj, (), {}, 0) is True
        assert started == []
        assert stage.deferred_depth() == len(warm) + len(reads)

        for obj in held:
            stage._release(obj)
        # 3 reads, then the warm up to its budget: 8 - 2 reserved.
        assert _until(lambda: len(started) >= 6)
        time.sleep(0.05)
        assert len(started) == 6
        assert started[:3] == [reads[1], reads[0], reads[2]]
        assert started[3:] == [warm[0], warm[12], warm[24]]  # all at 36
        assert stage._background_outstanding == 3
    finally:
        stage.stop(timeout=2.0)


def test_the_reserved_live_slots_stay_free_of_the_warm(healthy_broker, monkeypatch):
    pressure = _PressureRecorder()
    monkeypatch.setattr(getortho, "live_pressure_controller", pressure)
    _, stage = _make_stage(max_outstanding=8)
    try:
        started = []
        stage._start = lambda obj, args, kwargs, idx: started.append(obj)
        warm = [_warm_chunk(36 + n % 12) for n in range(20)]
        for obj in warm:
            assert stage.dispatch(obj, (), {}, 0) is True
        assert started == warm[:6]
        assert stage.outstanding() == 6
        assert stage._background_outstanding == 6
        assert stage.deferred_depth() == 14
        assert stage._deferred.live_size() == 0
        # The warm alone holds no live pressure (it gates prefetch and the
        # load-ahead only as background work in flight).
        active, in_flight, slots = pressure.calls[-1]
        assert active is False and in_flight == 6 and slots == 8
        # A read takes a reserved slot at once.
        read = _read_chunk(13)
        assert stage.dispatch(read, (), {}, 0) is True
        assert started[-1] is read
        assert pressure.calls[-1][0] is True
    finally:
        stage.stop(timeout=2.0)


def test_a_warm_image_a_read_raises_becomes_live_work(healthy_broker):
    _, stage = _make_stage(max_outstanding=4)
    try:
        started = []
        stage._start = lambda obj, args, kwargs, idx: started.append(obj)
        stage._request_drain = lambda: None
        _fill(stage, 4, prefetch=False)
        image = _warm_chunk(40)
        image.chunk_id = "warm-image"
        other = _warm_chunk(36)
        other.chunk_id = "warm-other"
        for obj in (other, image):
            assert stage.dispatch(obj, (), {}, 0) is True
        assert stage._deferred.live_size() == 0
        assert stage._deferred.background_size() == 2
        # A stale object with this ID cannot re-key its successor.
        stale = _warm_chunk(40)
        stale.chunk_id = image.chunk_id
        assert stage.promote(stale, 13) is False
        assert stage._deferred.head(True).obj is other
        # ChunkGetter.promote sets the priority, then asks the stage.
        image.priority = 13
        assert stage.promote(image, 13) is True
        assert stage._deferred.live_size() == 1
        assert stage._deferred.head(False) is not None
        assert stage._deferred.head(False).obj is image
        assert stage._deferred.head(True).obj is other
        # reprioritize_deferred re-keys by class too.
        other.priority = 12
        stage.reprioritize_deferred()
        assert stage._deferred.live_size() == 2
        assert stage._deferred.head(False).obj is other
    finally:
        stage.stop(timeout=2.0)


def test_prefetch_cancellation_leaves_the_warms_images(healthy_broker):
    _, stage = _make_stage(max_outstanding=4)
    try:
        stage._start = lambda obj, args, kwargs, idx: None
        stage._request_drain = lambda: None
        _fill(stage, 4, prefetch=False)
        warm = _warm_chunk(40)
        warm.chunk_id = "warm"
        prefetch = _fake_chunk(prefetch=True, priority=getortho.PRIORITY_PREFETCH)
        prefetch.chunk_id = "prefetch"
        for obj in (warm, prefetch):
            assert stage.dispatch(obj, (), {}, 0) is True
        assert stage.deferred_depth() == 2
        assert stage.cancel_deferred_chunks({"warm", "prefetch"}) == 1
        assert stage.deferred_depth() == 1
        assert stage.cancel_deferred(prefetch_only=True) == 0
        assert stage.deferred_depth() == 1
        assert stage.cancel_deferred(prefetch_only=False) == 1
        assert stage.deferred_depth() == 0
    finally:
        stage.stop(timeout=2.0)


def test_a_full_deferred_queue_drops_warm_images_for_a_read(healthy_broker):
    getter, stage = _make_stage(max_outstanding=2)
    try:
        stage._max_deferred = 3
        stage._start = lambda obj, args, kwargs, idx: None
        stage._request_drain = lambda: None
        _fill(stage, 2, prefetch=False)
        warm = [_warm_chunk(36 + n) for n in range(3)]
        for obj in warm:
            assert stage.dispatch(obj, (), {}, 0) is True
        assert stage.deferred_depth() == 3
        read = _read_chunk(13)
        assert stage.dispatch(read, (), {}, 0) is True
        assert stage.deferred_depth() == 3
        assert stage._deferred.live_size() == 1
        # The last of the warm's went back to the work queue (quietly).
        assert getter.settled == [(warm[2], False, None, True)]
    finally:
        stage.stop(timeout=2.0)


def test_a_stage_full_of_background_work_still_drains(healthy_broker):
    """No live work waits: background work (prefetch and the warm's) is
    served as slots free, the warm's ahead of prefetch."""

    getter, stage = _make_stage(max_outstanding=8)
    try:
        started = []
        held = _fill(stage, 6, prefetch=True)  # the whole background budget

        def _fake_start(obj, args, kwargs, idx):
            started.append(obj)
            stage._release(obj)  # a download that ends at once

        stage._start = _fake_start
        warm = [_warm_chunk(47 - n % 12) for n in range(24)]
        prefetch = [
            _fake_chunk(prefetch=True, priority=getortho.PRIORITY_PREFETCH)
            for _ in range(24)
        ]
        for obj in prefetch[:12] + warm + prefetch[12:]:
            assert stage.dispatch(obj, (), {}, 0) is True
        assert started == []
        assert stage.deferred_depth() == 48

        for obj in held:
            stage._release(obj)
        assert _until(lambda: len(started) == 48)
        assert stage.deferred_depth() == 0
        assert _until(lambda: stage.outstanding() == 0)
        assert stage._background_outstanding == 0
        assert set(map(id, started[:24])) == set(map(id, warm))
        assert set(map(id, started[24:])) == set(map(id, prefetch))
        priorities = [obj.priority for obj in started[:24]]
        assert priorities == sorted(priorities)
        assert getter.settled == []
    finally:
        stage.stop(timeout=2.0)


def test_ordered_admission_from_many_workers_loses_nothing(healthy_broker):
    """Workers dispatch reads, the warm's images and prefetch while slots
    free on another thread and a reader raises warm images: every chunk is
    started once, nothing is left deferred, no thread hangs."""

    import queue as queue_mod

    max_outstanding = 8
    getter = _RecordingGetter()
    stage = getortho._BrokerDownloadStage(
        getter, max_outstanding, workers=1, max_deferred=4096
    )
    inflight = queue_mod.Queue()
    started = []
    started_lock = threading.Lock()
    done = threading.Event()

    def _fake_start(obj, args, kwargs, idx):
        with started_lock:
            started.append(obj)
        inflight.put(obj)

    def _completer():
        while not (done.is_set() and inflight.empty()):
            try:
                obj = inflight.get(timeout=0.01)
            except queue_mod.Empty:
                continue
            stage._release(obj)

    chunks = []
    for n in range(900):
        kind = n % 3
        if kind == 0:
            obj = _read_chunk(12 + n % 9)
        elif kind == 1:
            obj = _warm_chunk(36 + n % 12)
        else:
            obj = _fake_chunk(prefetch=True, priority=getortho.PRIORITY_PREFETCH)
        obj.chunk_id = f"c{n}"
        chunks.append(obj)
    raised = [obj for obj in chunks[1::3]][::4]

    def _worker(items):
        for obj in items:
            assert stage.dispatch(obj, (), {}, 0) is True

    def _raiser():
        for obj in raised:
            obj.priority = 13
            stage.promote(obj, 13)
            stage.prefetch_capacity_snapshot(0, 0)

    try:
        stage._start = _fake_start
        completers = [threading.Thread(target=_completer) for _ in range(2)]
        workers = [
            threading.Thread(target=_worker, args=(chunks[i::4],))
            for i in range(4)
        ]
        threads = workers + [threading.Thread(target=_raiser)]
        for t in completers + threads:
            t.start()
        for t in threads:
            t.join(timeout=60.0)
        assert not any(t.is_alive() for t in threads), "a worker hung"
        assert _until(lambda: len(started) == len(chunks), timeout=30.0)
        done.set()
        for t in completers:
            t.join(timeout=10.0)
        assert not any(t.is_alive() for t in completers)

        assert len(started) == len(chunks)
        assert len({id(obj) for obj in started}) == len(chunks)
        assert stage.deferred_depth() == 0
        assert stage.outstanding() == 0
        assert stage._background_outstanding == 0
        assert stage.peak_outstanding() <= max_outstanding
        assert getter.settled == []
    finally:
        done.set()
        stage.stop(timeout=2.0)


def test_one_dispatch_admits_a_bounded_batch_and_leaves_the_rest_to_the_drain(
    healthy_broker,
):
    _, stage = _make_stage(max_outstanding=64)
    try:
        started = []
        drains = []
        stage._start = lambda obj, args, kwargs, idx: started.append(obj)
        stage._request_drain = lambda: drains.append(1)
        held = _fill(stage, 64, prefetch=False)
        reads = [_read_chunk(13) for _ in range(20)]
        for obj in reads:
            assert stage.dispatch(obj, (), {}, 0) is True
        assert started == []
        for obj in held[:20]:
            stage._release(obj)
        drains.clear()
        late = _read_chunk(14)
        assert stage.dispatch(late, (), {}, 0) is True
        assert started == reads[: stage._ADMIT_BATCH]
        assert drains  # the drain admits the rest
        assert stage.deferred_depth() == 20 - stage._ADMIT_BATCH + 1
    finally:
        stage.stop(timeout=2.0)


# ---------------------------------------------------------------------------
# Admission wait counters (dl_admit_wait)
# ---------------------------------------------------------------------------

def test_admission_bands():
    band = getortho._admission_band
    assert band(_fake_chunk(prefetch=True, priority=13)) == "prefetch"
    assert band(_fake_chunk(priority=getortho.PRIORITY_PREFETCH)) == "prefetch"
    assert band(_fake_chunk(priority=getortho.PRIORITY_NETWORK_HEALING)) == "prefetch"
    assert band(_read_chunk(0)) == "near"
    assert band(_read_chunk(6)) == "near"
    assert band(_read_chunk(12)) == "middle"
    assert band(_read_chunk(20)) == "middle"
    assert band(_read_chunk(30)) == "far"
    assert band(_read_chunk(36)) == "far"
    window = getortho.ROW_AHEAD_WINDOW_PRIORITY
    rows = _fake_chunk(priority=window)
    rows.fetch_purpose = "read_ahead"
    assert band(rows) == "row_ahead"
    rows.priority = getortho.PRIORITY_READ_AHEAD
    assert band(rows) == "row_ahead"
    assert band(_warm_chunk(window)) == "row_ahead"  # a read raised it
    assert band(_warm_chunk(36)) == "warm"
    assert band(_warm_chunk(47)) == "warm"
    assert band(_warm_chunk(getortho.PRIORITY_READ_AHEAD)) == "warm"
    # A warm image a middle read waits for counts as that read's.
    assert band(_warm_chunk(13)) == "middle"


def test_admission_wait_buckets():
    bucket = getortho._admit_wait_bucket
    assert bucket(0) == "le10"
    assert bucket(10) == "le10"
    assert bucket(10.5) == "le50"
    assert bucket(8000) == "le8000"
    assert bucket(16000) == "le16000"
    assert bucket(16001) == "gt16000"


def test_admission_wait_is_counted_once_by_band(monkeypatch):
    from download_ledger import CounterBuffer

    counted = []
    monkeypatch.setattr(getortho, "_dl_counts", CounterBuffer(every_s=0.0))
    monkeypatch.setattr(getortho, "bump_many", counted.append)
    monkeypatch.setattr(getortho, "_download_phase", lambda: "flight")
    read = _read_chunk(13)
    getortho._note_admission_asked(read, now=100.0)
    getortho._account_admission(read, now=100.3)
    assert counted == [{
        "dl_admit_wait:middle:flight:le500": 1,
        "dl_admit_wait_ms:middle:flight": 300,
    }]
    # Once per admission: the next start (a retry) counts nothing.
    getortho._account_admission(read, now=101.0)
    assert len(counted) == 1
    assert read._admit_asked_at is None
    # A chunk never asked through the getter (tests, healing) counts nothing.
    getortho._account_admission(_read_chunk(13), now=101.0)
    assert len(counted) == 1
    warm = _warm_chunk(40)
    getortho._note_admission_asked(warm, now=100.0)
    getortho._account_admission(warm, now=109.0)
    assert counted[-1] == {
        "dl_admit_wait:warm:flight:le16000": 1,
        "dl_admit_wait_ms:warm:flight": 9000,
    }


def test_the_stages_start_counts_the_admission_wait(monkeypatch):
    from download_ledger import CounterBuffer

    counted = []
    monkeypatch.setattr(getortho, "_dl_counts", CounterBuffer(every_s=0.0))
    monkeypatch.setattr(getortho, "bump_many", counted.append)
    monkeypatch.setattr(getortho, "_download_phase", lambda: "load")
    getter, stage = _make_stage(max_outstanding=4)
    try:
        obj = _read_chunk(2)

        def _fail(**_kwargs):
            raise RuntimeError("no network here")

        obj.begin_network_attempt = _fail
        getortho._note_admission_asked(obj)
        assert stage._try_admit(obj)
        stage._start(obj, (), {}, 0)
        assert len(counted) == 1
        (counts,) = counted
        assert counts["dl_admit_wait_ms:near:load"] >= 0
        assert sum(
            n for name, n in counts.items()
            if name.startswith("dl_admit_wait:near:load:")
        ) == 1
        assert stage.outstanding() == 0
        assert getter.settled and getter.settled[0][0] is obj
    finally:
        stage.stop(timeout=2.0)


# ---------------------------------------------------------------------------
# Worker pool sizing
# ---------------------------------------------------------------------------

def test_worker_count_follows_dispatch_workers_with_broker(monkeypatch):
    monkeypatch.setenv("AO_HTTP2_BROKER_ADDR", "tcp://127.0.0.1:5599")
    monkeypatch.setenv("AO_HTTP2_BROKER_TOKEN", "token")
    monkeypatch.setattr(getortho, "HTTP2Broker", object, raising=False)
    monkeypatch.setattr(
        getortho,
        "resolve_provider_setting",
        lambda name, cfg=None: {"download_dispatch_workers": 4}.get(name, 128),
    )

    assert getortho._broker_env_configured() is True
    assert getortho._resolve_getter_workers() == 4


def test_worker_count_keeps_legacy_sizing_without_broker(monkeypatch):
    monkeypatch.delenv("AO_HTTP2_BROKER_ADDR", raising=False)
    monkeypatch.delenv("AO_HTTP2_BROKER_TOKEN", raising=False)
    monkeypatch.setattr(
        getortho,
        "resolve_provider_setting",
        lambda name, cfg=None: {"download_dispatch_workers": 4}.get(name, 128),
    )
    monkeypatch.setattr(getortho.CFG, "autoortho", getortho.CFG.autoortho)
    monkeypatch.setenv("AO_RUN_MODE", "mount_worker")

    assert getortho._broker_env_configured() is False
    workers = getortho._resolve_getter_workers()
    assert workers > 4


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def test_provider_settings_defaults():
    from types import SimpleNamespace

    cfg = SimpleNamespace(autoortho=SimpleNamespace())
    assert aoconfig.resolve_provider_setting("provider_max_in_flight", cfg) == 320
    assert aoconfig.resolve_provider_setting("provider_max_connections", cfg) == 160
    assert aoconfig.resolve_provider_setting("download_dispatch_workers", cfg) == 4
    assert aoconfig.resolve_provider_setting("provider_queue_timeout", cfg) == 60.0


def test_legacy_aliases_apply_only_when_new_setting_is_default():
    from types import SimpleNamespace

    legacy_only = SimpleNamespace(
        autoortho=SimpleNamespace(max_concurrent_downloads=64)
    )
    assert (
        aoconfig.resolve_provider_setting("provider_max_in_flight", legacy_only)
        == 64
    )

    both = SimpleNamespace(
        autoortho=SimpleNamespace(
            max_concurrent_downloads=64, provider_max_in_flight=256
        )
    )
    assert (
        aoconfig.resolve_provider_setting("provider_max_in_flight", both) == 256
    )

    untouched = SimpleNamespace(
        autoortho=SimpleNamespace(max_concurrent_downloads=256)
    )
    assert (
        aoconfig.resolve_provider_setting("provider_max_in_flight", untouched)
        == 320
    )

    extreme_legacy = SimpleNamespace(
        autoortho=SimpleNamespace(max_concurrent_downloads=2000)
    )
    assert (
        aoconfig.resolve_provider_setting(
            "provider_max_in_flight",
            extreme_legacy,
        )
        == 256
    )


def test_provider_settings_are_clamped_and_fault_tolerant():
    from types import SimpleNamespace

    huge = SimpleNamespace(autoortho=SimpleNamespace(provider_max_in_flight=99999))
    assert aoconfig.resolve_provider_setting("provider_max_in_flight", huge) == 1024

    junk = SimpleNamespace(autoortho=SimpleNamespace(provider_max_in_flight="nope"))
    assert aoconfig.resolve_provider_setting("provider_max_in_flight", junk) == 320


def test_explicit_modern_provider_setting_wins_over_legacy(tmp_path):
    path = tmp_path / ".autoortho"
    path.write_text(
        "[autoortho]\n"
        "provider_max_in_flight = 320\n"
        "max_concurrent_downloads = 2000\n",
        encoding="utf-8",
    )

    cfg = aoconfig.AOConfig(str(path))

    assert aoconfig.resolve_provider_setting(
        "provider_max_in_flight",
        cfg,
    ) == 320
    assert cfg.autoortho.max_concurrent_downloads == 256


def test_legacy_provider_setting_is_migrated_once(tmp_path):
    path = tmp_path / ".autoortho"
    path.write_text(
        "[autoortho]\n"
        "max_concurrent_downloads = 2000\n",
        encoding="utf-8",
    )

    cfg = aoconfig.AOConfig(str(path))

    assert cfg.autoortho.provider_max_in_flight == 256
    assert cfg.autoortho.max_concurrent_downloads == 256
    assert aoconfig.resolve_provider_setting(
        "provider_max_in_flight",
        cfg,
    ) == 256

    reloaded = aoconfig.AOConfig(str(path))
    assert reloaded.autoortho.provider_max_in_flight == 256
    assert reloaded.autoortho.max_concurrent_downloads == 256


def test_saved_modern_default_remains_authoritative(tmp_path):
    path = tmp_path / ".autoortho"
    original = aoconfig.AOConfig(str(path))
    assert original.autoortho.provider_max_in_flight == 320

    text = path.read_text(encoding="utf-8")
    text = text.replace(
        "max_concurrent_downloads = 256",
        "max_concurrent_downloads = 2000",
    )
    path.write_text(text, encoding="utf-8")

    reloaded = aoconfig.AOConfig(str(path))

    assert reloaded.autoortho.provider_max_in_flight == 320
    assert reloaded.autoortho.max_concurrent_downloads == 256
    assert aoconfig.resolve_provider_setting(
        "provider_max_in_flight",
        reloaded,
    ) == 320


def test_worker_reload_uses_fresh_legacy_value(tmp_path, monkeypatch):
    path = tmp_path / ".autoortho"
    path.write_text(
        "[autoortho]\n"
        "max_concurrent_downloads = 64\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AO_RUN_MODE", "mount_worker")
    cfg = aoconfig.AOConfig(str(path))
    assert cfg.autoortho.provider_max_in_flight == 64

    path.write_text(
        "[autoortho]\n"
        "max_concurrent_downloads = 96\n",
        encoding="utf-8",
    )
    cfg.load()

    assert cfg.autoortho.provider_max_in_flight == 96
    assert aoconfig.resolve_provider_setting(
        "provider_max_in_flight",
        cfg,
    ) == 96


def test_trace_keeps_dispatch_and_timeout_history_without_changing_retry(
    chunk, unanswered, monkeypatch
):
    from late_read_trace import LateReadTrace

    registry, clock = unanswered
    trace = LateReadTrace(clock)
    monkeypatch.setattr(getortho, "_late_trace", trace)
    monkeypatch.setattr(getortho, "_imminent_promotion", True)
    getter, stage = _make_stage(max_outstanding=4)
    scheduled = []
    monkeypatch.setattr(stage, "_schedule", lambda delay, *args: scheduled.append(delay))
    try:
        request = _prepare(chunk)
        state = getortho._AsyncDownload(chunk, (), {}, 0, request)
        chunk._trace_plan = (12, clock() + 20)
        trace.queued(chunk)
        for attempt in range(3):
            assert stage._try_admit(chunk)
            state.started_at = clock()
            future = FakeFuture(error=getortho.BrokerTimeoutError("private URL"))
            future.started_at = clock() + 1
            clock.now += 14
            stage._apply_result(state, future)
            assert stage.outstanding() == 0
        history = trace.images[chunk.chunk_id]
        assert len(history) == 3
        assert history[0][4] - history[0][3] == 1
        assert history[0][1][0] == 12 and "private" not in repr(history)
        assert len(scheduled) == 2 and all(delay > 0 for delay in scheduled)
        assert registry.holds(chunk) and chunk.broker_timeout_count == 3
        assert chunk.ready.is_set() and chunk.permanent_failure
        assert len(getter.settled) == 1
    finally:
        stage.stop(timeout=2.0)
