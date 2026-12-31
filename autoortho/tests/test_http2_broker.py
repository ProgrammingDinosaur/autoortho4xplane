"""Unit tests for autoortho.http2_broker (the shared HTTP/2 download broker).

These tests exercise the broker entirely in "in-process" mode: the broker
server runs on a background thread of the test process (instead of a
spawned subprocess) and is handed a deterministic ``httpx.MockTransport``,
so nothing here touches the network or depends on external services.

Requires: httpx (with the optional ``h2`` extra for HTTP/2 support), pyzmq
and msgpack. If any of these are missing the whole module is skipped so the
test suite still collects cleanly.
"""

import asyncio
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

httpx = pytest.importorskip("httpx", reason="httpx is required for http2_broker")
pytest.importorskip("zmq", reason="pyzmq is required for http2_broker")
pytest.importorskip("msgpack", reason="msgpack is required for http2_broker")

import http2_broker as hb  # noqa: E402  (import after importorskip guards)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_broker(handler, **kwargs):
    """Build and start an in-process HTTP2Broker backed by a MockTransport."""
    transport = httpx.MockTransport(handler)
    broker = hb.HTTP2Broker(in_process=True, transport=transport, **kwargs)
    broker.start()
    return broker


def run_in_thread(fn, *args, **kwargs):
    """Run fn(*args, **kwargs) on a background thread, capturing result/exception."""
    box = {}

    def _runner():
        try:
            box["result"] = fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - want to capture any exception
            box["error"] = exc

    thread = threading.Thread(target=_runner)
    thread.start()
    return thread, box


@pytest.fixture(autouse=True)
def _cleanup_running_brokers():
    """Safety net: ensure every broker created in a test is stopped afterwards."""
    created = []
    orig_init = hb.HTTP2Broker.__init__

    def _tracking_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        created.append(self)

    hb.HTTP2Broker.__init__ = _tracking_init
    try:
        yield
    finally:
        hb.HTTP2Broker.__init__ = orig_init
        for broker in created:
            try:
                broker.stop(timeout=2.0)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Basic response compatibility
# ---------------------------------------------------------------------------

def test_response_is_duck_type_compatible():
    async def handler(request):
        return httpx.Response(200, content=b"hello world", headers={"X-Test": "1"})

    broker = make_broker(handler)
    resp = broker.get("http://example.test/tile")

    assert resp.status_code == 200
    assert resp.content == b"hello world"
    assert resp.headers.get("x-test") == "1"
    # close() must be a harmless no-op, like requests/httpx responses.
    resp.close()
    resp.close()


def test_provider_redirects_are_followed():
    requests_seen = []

    async def handler(request):
        requests_seen.append(str(request.url))
        if request.url.path == "/tile":
            return httpx.Response(
                301,
                headers={"Location": "https://example.test/imagery"},
            )
        return httpx.Response(200, content=b"redirected-tile")

    broker = make_broker(handler)
    response = broker.get("http://example.test/tile")

    assert response.status_code == 200
    assert response.content == b"redirected-tile"
    assert requests_seen == [
        "http://example.test/tile",
        "https://example.test/imagery",
    ]


def test_attached_client_does_not_stop_owner():
    async def handler(request):
        return httpx.Response(200, content=b"shared")

    owner = make_broker(handler)
    attached = hb.HTTP2Broker.connect(owner._address, owner._token)

    assert attached.get("http://example.test/tile").content == b"shared"
    attached.stop()
    assert owner.get("http://example.test/tile").content == b"shared"


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def test_request_with_invalid_token_is_rejected():
    async def handler(request):  # pragma: no cover - should never be reached
        return httpx.Response(200, content=b"should-not-be-called")

    broker = make_broker(handler)
    # Simulate a tampered/stale client: swap in a bogus token after the
    # handshake has already succeeded with the real one.
    broker._token = "not-the-real-token"

    with pytest.raises(hb.BrokerAuthError):
        broker.get("http://example.test/secure")


def test_handshake_fails_with_wrong_token_before_start_completes():
    async def handler(request):  # pragma: no cover
        return httpx.Response(200, content=b"unused")

    transport = httpx.MockTransport(handler)
    broker = hb.HTTP2Broker(in_process=True, transport=transport, handshake_timeout=1.0)
    # Force the handshake itself to use a token that won't match the one the
    # server stores internally, by monkeypatching _handshake to send a bad
    # token, without touching internals of the running server.
    real_handshake = broker._handshake

    def _bad_handshake():
        broker._token = "corrupted-before-handshake"
        real_handshake()

    broker._handshake = _bad_handshake
    with pytest.raises(hb.BrokerStartupError):
        broker.start()


# ---------------------------------------------------------------------------
# Priority ordering
# ---------------------------------------------------------------------------

def test_priority_queue_services_lower_numbers_first():
    order = []
    order_lock = threading.Lock()
    gate = threading.Event()

    async def handler(request):
        url = str(request.url)
        if url.endswith("/gate"):
            while not gate.is_set():
                await asyncio.sleep(0.01)
        with order_lock:
            order.append(url.rsplit("/", 1)[-1])
        return httpx.Response(200, content=url.encode())

    broker = make_broker(handler, max_concurrency=1)

    # Occupy the single worker so later, differently-prioritized requests
    # are guaranteed to still be sitting in the priority queue together.
    t_gate, _ = run_in_thread(broker.get, "http://example.test/gate")
    time.sleep(0.2)

    t_b, _ = run_in_thread(broker.get, "http://example.test/b", priority=5)
    t_c, _ = run_in_thread(broker.get, "http://example.test/c", priority=1)
    t_d, _ = run_in_thread(broker.get, "http://example.test/d", priority=10)
    time.sleep(0.3)

    gate.set()
    for t in (t_gate, t_b, t_c, t_d):
        t.join(timeout=5)

    assert order == ["gate", "c", "b", "d"]


def test_indexed_broker_queue_rejects_same_key_tombstone():
    work = hb._AsyncIndexedPriorityQueue()
    old = hb._CoalescedEntry(
        key=("GET", "same", ()),
        method="GET",
        url="http://example.test/same",
        headers={},
        priority=0,
        timeout=hb.RequestTimeout(),
        seq=1,
    )
    replacement = hb._CoalescedEntry(
        key=old.key,
        method="GET",
        url=old.url,
        headers={},
        priority=100,
        timeout=hb.RequestTimeout(),
        seq=2,
    )
    middle = hb._CoalescedEntry(
        key=("GET", "middle", ()),
        method="GET",
        url="http://example.test/middle",
        headers={},
        priority=50,
        timeout=hb.RequestTimeout(),
        seq=3,
    )
    work.put_nowait((0, old.seq, 0, old))
    work.remove(old.key)
    work.put_nowait((100, replacement.seq, 0, replacement))
    work.put_nowait((50, middle.seq, 0, middle))
    assert asyncio.run(work.get())[3] is middle


def _broker_queue_item(name, priority=0, sequence=0, revision=0):
    entry = hb._CoalescedEntry(
        key=("GET", name, ()),
        method="GET",
        url=f"http://example.test/{name}",
        headers={},
        priority=priority,
        timeout=hb.RequestTimeout(),
        seq=sequence,
        priority_revision=revision,
    )
    return priority, sequence, revision, entry


@pytest.mark.parametrize("batch_size", [1, 8, 512])
def test_indexed_broker_queue_only_wakes_consumers_for_available_work(batch_size):
    async def scenario():
        work = hb._AsyncIndexedPriorityQueue()
        consumers = [asyncio.create_task(work.get()) for _ in range(512)]
        try:
            await asyncio.sleep(0)
            suspended = [task.get_coro().cr_await for task in consumers]
            assert all(wait is not None for wait in suspended)

            for index in range(batch_size):
                work.put_nowait(_broker_queue_item(str(index), sequence=index))
            await asyncio.sleep(0)

            completed = [task for task in consumers if task.done()]
            assert len(completed) == batch_size
            assert len({task.result()[3].key for task in completed}) == batch_size
            assert work.qsize() == 0
            for task, original_wait in zip(consumers, suspended):
                if not task.done():
                    # Idle consumers must stay asleep, not wake and re-wait.
                    assert task.get_coro().cr_await is original_wait
        finally:
            for task in consumers:
                task.cancel()
            await asyncio.gather(*consumers, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_after_put", [False, True])
def test_indexed_broker_queue_cancelled_consumer_does_not_strand_work(
    cancel_after_put,
):
    async def scenario():
        work = hb._AsyncIndexedPriorityQueue()
        consumers = [asyncio.create_task(work.get()) for _ in range(2)]
        item = _broker_queue_item("tile")
        try:
            await asyncio.sleep(0)
            if cancel_after_put:
                work.put_nowait(item)
            consumers[0].cancel()
            if not cancel_after_put:
                work.put_nowait(item)

            with pytest.raises(asyncio.CancelledError):
                await consumers[0]
            assert await asyncio.wait_for(consumers[1], timeout=1.0) == item
            assert work.qsize() == 0
        finally:
            for task in consumers:
                task.cancel()
            await asyncio.gather(*consumers, return_exceptions=True)

    asyncio.run(scenario())


def test_indexed_broker_queue_reprioritization_does_not_wake_extra_consumers():
    async def scenario():
        work = hb._AsyncIndexedPriorityQueue()
        consumers = [asyncio.create_task(work.get()) for _ in range(3)]
        old = _broker_queue_item("promoted", priority=100, sequence=1)
        promoted = (0, 1, 1, old[3])
        other = _broker_queue_item("other", priority=50, sequence=2)
        try:
            await asyncio.sleep(0)
            suspended = [task.get_coro().cr_await for task in consumers]
            work.put_nowait(old)
            work.put_nowait(promoted)
            work.put_nowait(other)
            await asyncio.sleep(0)

            assert consumers[0].result() == promoted
            assert consumers[1].result() == other
            assert not consumers[2].done()
            assert consumers[2].get_coro().cr_await is suspended[2]
            assert work.qsize() == 0
        finally:
            for task in consumers:
                task.cancel()
            await asyncio.gather(*consumers, return_exceptions=True)

    asyncio.run(scenario())


def test_indexed_broker_queue_removed_item_does_not_strand_next_put():
    async def scenario():
        work = hb._AsyncIndexedPriorityQueue()
        consumers = [asyncio.create_task(work.get()) for _ in range(2)]
        removed = _broker_queue_item("removed")
        replacement = _broker_queue_item("replacement", sequence=1)
        try:
            await asyncio.sleep(0)
            work.put_nowait(removed)
            work.remove(removed[3].key)
            await asyncio.sleep(0)
            assert not any(task.done() for task in consumers)

            work.put_nowait(replacement)
            done, pending = await asyncio.wait(
                consumers, timeout=1.0, return_when=asyncio.FIRST_COMPLETED
            )
            assert len(done) == 1
            assert len(pending) == 1
            assert next(iter(done)).result() == replacement
            assert work.qsize() == 0
        finally:
            for task in consumers:
                task.cancel()
            await asyncio.gather(*consumers, return_exceptions=True)

    asyncio.run(scenario())


def test_indexed_broker_queue_cancel_all_waiters_leaves_queue_reusable():
    async def scenario():
        work = hb._AsyncIndexedPriorityQueue()
        consumers = [asyncio.create_task(work.get()) for _ in range(512)]
        await asyncio.sleep(0)
        for task in consumers:
            task.cancel()
        outcomes = await asyncio.gather(*consumers, return_exceptions=True)

        assert all(isinstance(outcome, asyncio.CancelledError) for outcome in outcomes)
        assert not work._getters
        assert work.qsize() == 0

        item = _broker_queue_item("after-cancellation")
        work.put_nowait(item)
        assert await asyncio.wait_for(work.get(), timeout=1.0) == item
        assert work.qsize() == 0

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Deduplication / coalescing
# ---------------------------------------------------------------------------

def test_identical_requests_are_coalesced_into_one_http_call():
    call_count = 0
    call_lock = threading.Lock()

    async def handler(request):
        nonlocal call_count
        with call_lock:
            call_count += 1
        await asyncio.sleep(0.2)
        return httpx.Response(200, content=b"shared-body")

    broker = make_broker(handler, max_concurrency=4)

    threads = []
    boxes = []
    for _ in range(5):
        t, box = run_in_thread(broker.get, "http://example.test/dedup")
        threads.append(t)
        boxes.append(box)
    for t in threads:
        t.join(timeout=5)

    assert call_count == 1
    for box in boxes:
        assert "error" not in box
        assert box["result"].content == b"shared-body"


def test_requests_with_different_headers_are_not_coalesced():
    seen_headers = []
    seen_lock = threading.Lock()

    async def handler(request):
        with seen_lock:
            seen_headers.append(request.headers.get("x-variant"))
        return httpx.Response(200, content=b"ok")

    broker = make_broker(handler)

    broker.get("http://example.test/same-url", headers={"X-Variant": "a"})
    broker.get("http://example.test/same-url", headers={"X-Variant": "b"})

    assert sorted(seen_headers) == ["a", "b"]


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------

def test_cancel_queued_request_never_reaches_transport():
    calls = []
    calls_lock = threading.Lock()
    gate = threading.Event()

    async def handler(request):
        url = str(request.url)
        if url.endswith("/gate"):
            while not gate.is_set():
                await asyncio.sleep(0.01)
        with calls_lock:
            calls.append(url)
        return httpx.Response(200, content=b"ok")

    broker = make_broker(handler, max_concurrency=1)

    t_gate, _ = run_in_thread(broker.get, "http://example.test/gate")
    time.sleep(0.2)  # gate request occupies the sole worker

    t_target, box = run_in_thread(broker.get, "http://example.test/target", request_id="target-req")
    time.sleep(0.2)  # target request is now sitting in the priority queue

    broker.cancel("target-req")
    time.sleep(0.2)
    gate.set()

    t_gate.join(timeout=5)
    t_target.join(timeout=5)

    assert isinstance(box.get("error"), hb.BrokerCancelledError)
    assert all(not url.endswith("/target") for url in calls)


def test_cancel_one_waiter_leaves_other_waiter_unaffected():
    calls = []
    calls_lock = threading.Lock()

    async def handler(request):
        with calls_lock:
            calls.append(str(request.url))
        await asyncio.sleep(0.3)
        return httpx.Response(200, content=b"shared")

    broker = make_broker(handler, max_concurrency=2)

    t1, box1 = run_in_thread(broker.get, "http://example.test/shared", request_id="req-1")
    t2, box2 = run_in_thread(broker.get, "http://example.test/shared", request_id="req-2")
    time.sleep(0.1)

    broker.cancel("req-1")

    t1.join(timeout=5)
    t2.join(timeout=5)

    assert isinstance(box1.get("error"), hb.BrokerCancelledError)
    assert "error" not in box2
    assert box2["result"].content == b"shared"
    assert len(calls) == 1  # still only one outbound HTTP call for both waiters


# ---------------------------------------------------------------------------
# Timeouts
# ---------------------------------------------------------------------------

def test_request_times_out_when_response_takes_too_long():
    async def handler(request):
        await asyncio.sleep(2.0)
        return httpx.Response(200, content=b"too-slow")

    broker = make_broker(handler)

    start = time.monotonic()
    with pytest.raises(hb.BrokerTimeoutError):
        broker.get(
            "http://example.test/slow",
            timeout=hb.RequestTimeout(connect=0.1, read=0.1, write=0.1, pool=0.1),
        )
    elapsed = time.monotonic() - start
    assert elapsed < 1.5  # must not wait for the full 2s handler delay


def test_coalesced_trickling_request_has_absolute_timeout():
    class TricklingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.05)
                yield b"x"

    async def handler(request):
        return httpx.Response(200, stream=TricklingStream())

    broker = make_broker(handler)
    timeout = hb.RequestTimeout(
        connect=0.1,
        read=0.1,
        write=0.1,
        pool=0.1,
    )
    first = broker.submit_async(
        "http://example.test/trickle",
        timeout=timeout,
    )
    time.sleep(0.1)
    second = broker.submit_async(
        "http://example.test/trickle",
        timeout=timeout,
    )

    for future in (first, second):
        with pytest.raises(hb.BrokerTimeoutError):
            future.result(timeout=2.0)


def test_queue_wait_does_not_consume_network_timeout():
    gate = threading.Event()

    async def handler(request):
        if request.url.path == "/gate":
            while not gate.is_set():
                await asyncio.sleep(0.01)
        return httpx.Response(200, content=request.url.path.encode())

    broker = make_broker(
        handler,
        max_concurrency=1,
        queue_timeout=3.0,
    )
    gate_future = broker.submit_async(
        "http://example.test/gate",
        timeout=hb.RequestTimeout(
            connect=5.0,
            read=5.0,
            write=5.0,
            pool=5.0,
        ),
    )
    time.sleep(0.1)
    queued = broker.submit_async(
        "http://example.test/queued",
        timeout=hb.RequestTimeout(
            connect=0.1,
            read=0.1,
            write=0.1,
            pool=0.1,
        ),
    )

    # This exceeds the queued request's complete HTTP timeout budget. It must
    # remain pending because that budget is armed only after STARTED.
    time.sleep(1.1)
    assert queued.done() is False

    gate.set()
    assert gate_future.result(timeout=5.0).content == b"/gate"
    assert queued.result(timeout=5.0).content == b"/queued"
    assert queued.started_at - queued.created_at >= 1.0


def test_queue_timeout_is_reported_separately():
    gate = threading.Event()

    async def handler(request):
        if request.url.path == "/gate":
            while not gate.is_set():
                await asyncio.sleep(0.01)
        return httpx.Response(200, content=b"ok")

    broker = make_broker(
        handler,
        max_concurrency=1,
        queue_timeout=0.2,
    )
    first = broker.submit_async("http://example.test/gate")
    time.sleep(0.05)
    queued = broker.submit_async("http://example.test/queued")

    try:
        with pytest.raises(
            hb.BrokerQueueTimeoutError,
            match="broker queue",
        ):
            queued.result(timeout=2.0)
    finally:
        gate.set()

    assert first.result(timeout=5.0).status_code == 200


def test_live_requests_use_the_shorter_queue_timeout():
    gate = threading.Event()

    async def handler(request):
        if request.url.path == "/gate":
            while not gate.is_set():
                await asyncio.sleep(0.01)
        return httpx.Response(200, content=b"ok")

    broker = make_broker(
        handler,
        max_concurrency=1,
        queue_timeout=5.0,
        live_queue_timeout=0.2,
    )
    first = broker.submit_async("http://example.test/gate", priority=0)
    time.sleep(0.05)
    live = broker.submit_async("http://example.test/live", priority=0)
    background = broker.submit_async(
        "http://example.test/background",
        priority=hb.DEFAULT_LIVE_PRIORITY_THRESHOLD,
    )

    try:
        with pytest.raises(hb.BrokerQueueTimeoutError):
            live.result(timeout=2.0)
        # Background work keeps the full queue timeout.
        assert background.done() is False
    finally:
        gate.set()

    assert first.result(timeout=5.0).status_code == 200
    assert background.result(timeout=5.0).status_code == 200


def test_requests_arriving_as_the_idle_receive_times_out_are_not_lost(
    monkeypatch,
):
    # The server's receive loop wakes on a timer to check for a stop.
    # Cancelling its pending receive there dropped a request that had just
    # arrived; the request then sat out the client's queue timeout.
    monkeypatch.setattr(hb._RouterServer, "_STOP_POLL_SECONDS", 0.002)

    async def handler(request):
        return httpx.Response(200, content=b"ok")

    # Room for every request, so a lost one shows as a queue timeout.
    broker = make_broker(handler, queue_timeout=2.0, max_pending=1024)
    futures = []
    for index in range(400):
        futures.append(broker.submit_async(f"http://example.test/t/{index}"))
        # Gaps around the poll interval, so requests land as it expires.
        time.sleep(0.001 * (index % 4))

    lost = 0
    for future in futures:
        try:
            assert future.result(timeout=5.0).status_code == 200
        except hb.BrokerQueueTimeoutError:
            lost += 1
    assert lost == 0


def test_live_queue_timeout_never_exceeds_queue_timeout():
    async def handler(request):  # pragma: no cover - never reached
        return httpx.Response(200)

    broker = hb.HTTP2Broker(
        in_process=True,
        transport=httpx.MockTransport(handler),
        queue_timeout=5.0,
        live_queue_timeout=30.0,
    )
    assert broker._queue_timeout_for(0) == 5.0
    assert broker._queue_timeout_for(hb.DEFAULT_LIVE_PRIORITY_THRESHOLD) == 5.0


# ---------------------------------------------------------------------------
# Bounded payload / response size
# ---------------------------------------------------------------------------

def test_oversized_request_payload_is_rejected_before_sending():
    async def handler(request):  # pragma: no cover - should never be reached
        return httpx.Response(200, content=b"unused")

    broker = make_broker(handler, max_request_bytes=128)

    huge_headers = {"X-Huge": "a" * 1000}
    with pytest.raises(hb.BrokerProtocolError):
        broker.get("http://example.test/x", headers=huge_headers)


def test_oversized_response_body_is_rejected():
    async def handler(request):
        return httpx.Response(200, content=b"x" * 4096)

    broker = make_broker(handler, max_response_bytes=64)

    with pytest.raises(hb.ResponseTooLargeError):
        broker.get("http://example.test/big")


def test_oversized_response_declared_via_content_length_is_rejected_early():
    async def handler(request):
        # Content-Length lies about a huge body up front; the real body is
        # tiny, but the broker must reject based on the declared length
        # without needing to read it.
        return httpx.Response(
            200,
            content=b"ok",
            headers={"Content-Length": str(10 * 1024 * 1024)},
        )

    broker = make_broker(handler, max_response_bytes=64)

    with pytest.raises(hb.ResponseTooLargeError):
        broker.get("http://example.test/lying-content-length")


# ---------------------------------------------------------------------------
# Startup failure / unavailable dependency
# ---------------------------------------------------------------------------

def test_startup_failure_propagates_as_broker_startup_error():
    def bad_server_factory(**kwargs):
        raise RuntimeError("simulated startup failure")

    broker = hb.HTTP2Broker(in_process=True, server_factory=bad_server_factory)
    with pytest.raises(hb.BrokerStartupError):
        broker.start()


def test_handshake_timeout_propagates_as_broker_startup_error():
    class _HangingServer:
        """Binds nothing new, never answers HELLO -- forces a handshake timeout."""

        def __init__(self, **kwargs):
            self._router = kwargs["router"]

        async def run(self):
            await asyncio.Event().wait()

    broker = hb.HTTP2Broker(
        in_process=True,
        server_factory=_HangingServer,
        handshake_timeout=0.3,
    )
    with pytest.raises(hb.BrokerStartupError):
        broker.start()


def test_server_loop_crash_is_reported_instead_of_plain_timeout():
    class _CrashingServer:
        def __init__(self, **kwargs):
            self._router = kwargs["router"]

        async def run(self):
            raise RuntimeError("simulated selector failure")

    broker = hb.HTTP2Broker(
        in_process=True,
        server_factory=_CrashingServer,
        handshake_timeout=1.0,
    )
    with pytest.raises(
        hb.BrokerStartupError,
        match="simulated selector failure",
    ):
        broker.start()
    assert broker._zmq_ctx is None


def test_windows_broker_uses_selector_event_loop(monkeypatch):
    monkeypatch.setattr(hb.sys, "platform", "win32")
    loop = hb._new_broker_event_loop()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
    finally:
        hb._close_broker_event_loop(loop)


def test_missing_dependency_raises_broker_unavailable_error(monkeypatch):
    monkeypatch.setattr(hb, "httpx", None)
    broker = hb.HTTP2Broker()
    with pytest.raises(hb.BrokerUnavailableError):
        broker.start()


def test_transport_requires_in_process_mode():
    async def handler(request):  # pragma: no cover
        return httpx.Response(200)

    with pytest.raises(ValueError):
        hb.HTTP2Broker(transport=httpx.MockTransport(handler), in_process=False)


# ---------------------------------------------------------------------------
# Graceful shutdown
# ---------------------------------------------------------------------------

def test_graceful_stop_joins_server_thread_and_rejects_further_requests():
    async def handler(request):
        return httpx.Response(200, content=b"ok")

    broker = make_broker(handler)
    resp = broker.get("http://example.test/x")
    assert resp.status_code == 200

    threads_before = threading.active_count()
    broker.stop(timeout=2.0)

    # Give the daemon thread a brief moment to fully unwind after join().
    deadline = time.monotonic() + 2.0
    while threading.active_count() >= threads_before and time.monotonic() < deadline:
        time.sleep(0.05)
    assert threading.active_count() < threads_before

    with pytest.raises(hb.BrokerShutdownError):
        broker.get("http://example.test/x")

    # Calling stop() again must be a harmless no-op.
    broker.stop(timeout=2.0)


def test_context_manager_starts_and_stops_broker():
    async def handler(request):
        return httpx.Response(200, content=b"ctx-ok")

    transport = httpx.MockTransport(handler)
    with hb.HTTP2Broker(in_process=True, transport=transport) as broker:
        resp = broker.get("http://example.test/ctx")
        assert resp.content == b"ctx-ok"
    assert broker._started is False


# ---------------------------------------------------------------------------
# Asynchronous / pipelined client
# ---------------------------------------------------------------------------

def test_async_client_exceeds_legacy_thread_cap():
    """More than 64 requests may be outstanding without 64 blocked threads."""

    total = 96
    gate = threading.Event()
    peak = {"value": 0}
    live = {"value": 0}

    async def handler(request):
        live["value"] += 1
        peak["value"] = max(peak["value"], live["value"])
        try:
            while not gate.is_set():
                await asyncio.sleep(0.01)
        finally:
            live["value"] -= 1
        return httpx.Response(200, content=request.url.path.encode())

    broker = make_broker(
        handler,
        max_concurrency=total,
        max_connections=total,
        max_pending=total,
    )

    threads_before = threading.active_count()
    futures = [
        broker.submit_async(f"http://example.test/tile/{i}") for i in range(total)
    ]

    deadline = time.monotonic() + 10.0
    while peak["value"] < total and time.monotonic() < deadline:
        time.sleep(0.01)
    assert peak["value"] == total, f"only {peak['value']} concurrent requests"

    # The whole batch is in flight, yet no per-request client threads exist.
    assert threading.active_count() - threads_before < 8
    assert broker.pending_count() == total

    gate.set()

    for i, future in enumerate(futures):
        resp = future.result(timeout=10.0)
        assert resp.status_code == 200
        assert resp.content == f"/tile/{i}".encode()

    assert broker.pending_count() == 0
    stats = broker.stats()
    assert stats["submitted"] == total
    assert stats["completed"] == total
    assert stats["peak_pending"] == total


def test_max_pending_is_strictly_bounded():
    gate = threading.Event()

    async def handler(request):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, content=b"ok")

    broker = make_broker(handler, max_pending=4, reserved_live_slots=0)

    futures = [broker.submit_async(f"http://example.test/{i}") for i in range(4)]
    assert broker.pending_count() == 4

    with pytest.raises(hb.BrokerCapacityError):
        broker.submit_async("http://example.test/overflow")

    assert broker.pending_count() == 4
    assert broker.stats()["rejected_capacity"] == 1

    gate.set()
    for future in futures:
        assert future.result(timeout=10.0).content == b"ok"
    assert broker.pending_count() == 0


def test_reserved_slots_keep_live_capacity_for_live_requests():
    gate = threading.Event()

    async def handler(request):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, content=b"ok")

    broker = make_broker(handler, max_pending=4, reserved_live_slots=2)

    background = [
        broker.submit_async(f"http://example.test/bg/{i}", priority=500)
        for i in range(2)
    ]
    # Background work stops at max_pending - reserved_live_slots ...
    with pytest.raises(hb.BrokerCapacityError):
        broker.submit_async("http://example.test/bg/extra", priority=500)

    # ... but the reserved slots are still available to live requests.
    live = [
        broker.submit_async(f"http://example.test/live/{i}", priority=0)
        for i in range(2)
    ]
    with pytest.raises(hb.BrokerCapacityError):
        broker.submit_async("http://example.test/live/extra", priority=0)

    stats = broker.stats()
    assert stats["pending"] == 4
    assert stats["pending_live"] == 2
    assert stats["pending_background"] == 2
    assert stats["rejected_capacity_live"] == 1

    gate.set()
    for future in background + live:
        assert future.result(timeout=10.0).status_code == 200


def test_cancelled_future_completes_exactly_once():
    gate = threading.Event()

    async def handler(request):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, content=b"late")

    broker = make_broker(handler, max_pending=8)

    future = broker.submit_async("http://example.test/slow")
    calls = []
    future.add_done_callback(calls.append)

    assert broker.cancel(future.request_id) is True
    # A redundant cancel must not settle the future a second time.
    assert broker.cancel(future.request_id) is False

    with pytest.raises(hb.BrokerCancelledError):
        future.result(timeout=5.0)
    assert future.cancelled() is True

    gate.set()
    time.sleep(0.3)

    assert len(calls) == 1
    assert broker.pending_count() == 0
    assert broker.stats()["cancelled"] == 1


def test_done_callback_runs_once_per_future_under_load():
    async def handler(request):
        return httpx.Response(200, content=b"ok")

    broker = make_broker(handler, max_pending=64)

    counts = {}
    lock = threading.Lock()

    def _record(future):
        with lock:
            counts[future.request_id] = counts.get(future.request_id, 0) + 1

    futures = []
    for i in range(64):
        future = broker.submit_async(f"http://example.test/{i}")
        future.add_done_callback(_record)
        futures.append(future)

    for future in futures:
        future.result(timeout=10.0)

    time.sleep(0.2)
    assert len(counts) == 64
    assert set(counts.values()) == {1}


def test_async_timeout_settles_future_with_timeout_error():
    gate = threading.Event()

    async def handler(request):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, content=b"never")

    broker = make_broker(handler, max_pending=4)
    future = broker.submit_async(
        "http://example.test/timeout",
        timeout=hb.RequestTimeout(connect=0.1, read=0.1, write=0.1, pool=0.1),
    )

    with pytest.raises(hb.BrokerTimeoutError):
        future.result(timeout=10.0)
    assert broker.pending_count() == 0

    gate.set()


def test_blocking_get_still_works_alongside_async_submissions():
    async def handler(request):
        return httpx.Response(200, content=request.url.path.encode())

    broker = make_broker(handler, max_pending=32)

    pipelined = [broker.submit_async(f"http://example.test/a/{i}") for i in range(8)]
    resp = broker.get("http://example.test/sync")

    assert resp.status_code == 200
    assert resp.content == b"/sync"
    for i, future in enumerate(pipelined):
        assert future.result(timeout=10.0).content == f"/a/{i}".encode()
    assert broker.pending_count() == 0


def test_shutdown_settles_outstanding_futures():
    gate = threading.Event()

    async def handler(request):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, content=b"never")

    broker = make_broker(handler, max_pending=8)
    futures = [broker.submit_async(f"http://example.test/{i}") for i in range(4)]

    # Keep the handlers blocked until stop() returns: opening the gate first
    # let a request finish with 200 before shutdown on a fast runner.
    started = time.monotonic()
    try:
        broker.stop(timeout=5.0)
    finally:
        gate.set()
    assert time.monotonic() - started < 5.0

    for future in futures:
        assert future.done() is True
        assert future.exception() is not None


# ---------------------------------------------------------------------------
# Multipart (low-copy) IPC
# ---------------------------------------------------------------------------

def test_reply_frames_keep_body_out_of_msgpack():
    """The metadata frame must not carry the JPEG bytes."""
    payload = b"\xff\xd8\xff\xe0" + b"J" * 4096

    async def handler(request):
        return httpx.Response(200, content=payload)

    captured = []
    orig_handle = hb._ClientDispatcher._handle_reply

    def _spy(self, reply, body=None):
        captured.append((dict(reply), body))
        return orig_handle(self, reply, body)

    hb._ClientDispatcher._handle_reply = _spy
    try:
        broker = make_broker(handler)
        resp = broker.get("http://example.test/tile.jpg")
    finally:
        hb._ClientDispatcher._handle_reply = orig_handle

    assert resp.content == payload
    assert captured, "no reply was observed"
    reply, body = captured[-1]
    assert body == payload
    assert "content" not in reply
    assert reply["content_length"] == len(payload)


def test_empty_body_round_trips_as_empty_frame():
    async def handler(request):
        return httpx.Response(204, content=b"")

    broker = make_broker(handler)
    resp = broker.get("http://example.test/empty")

    assert resp.status_code == 204
    assert resp.content == b""


def test_build_response_accepts_legacy_embedded_content():
    """Older servers embedded the body in msgpack; the client still accepts it."""
    dispatcher = hb._ClientDispatcher.__new__(hb._ClientDispatcher)
    dispatcher._max_response_bytes = hb.DEFAULT_MAX_RESPONSE_BYTES

    resp = dispatcher._build_response(
        {"type": "RESPONSE", "id": "x", "status_code": 200, "headers": {},
         "content": b"legacy", "content_length": 6},
        None,
    )
    assert resp.content == b"legacy"


def test_build_response_rejects_truncated_body():
    dispatcher = hb._ClientDispatcher.__new__(hb._ClientDispatcher)
    dispatcher._max_response_bytes = hb.DEFAULT_MAX_RESPONSE_BYTES

    with pytest.raises(hb.BrokerProtocolError):
        dispatcher._build_response(
            {"type": "RESPONSE", "id": "x", "status_code": 200, "headers": {},
             "content_length": 99},
            b"short",
        )


def test_build_response_enforces_client_size_bound():
    dispatcher = hb._ClientDispatcher.__new__(hb._ClientDispatcher)
    dispatcher._max_response_bytes = 8

    with pytest.raises(hb.ResponseTooLargeError):
        dispatcher._build_response(
            {"type": "RESPONSE", "id": "x", "status_code": 200, "headers": {},
             "content_length": 16},
            b"0123456789abcdef",
        )


def test_large_body_survives_multipart_round_trip():
    payload = bytes(range(256)) * 2048  # 512 KiB

    async def handler(request):
        return httpx.Response(200, content=payload)

    broker = make_broker(handler)
    resp = broker.get("http://example.test/big.jpg")

    assert resp.content == payload
    assert len(resp.content) == len(payload)


def test_coalescing_still_delivers_body_to_every_waiter():
    gate = threading.Event()
    payload = b"shared-body" * 512

    async def handler(request):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, content=payload)

    broker = make_broker(handler, max_pending=16)
    futures = [broker.submit_async("http://example.test/same.jpg") for _ in range(5)]
    time.sleep(0.1)
    gate.set()

    for future in futures:
        assert future.result(timeout=10.0).content == payload


def test_server_response_bound_still_enforced_over_multipart():
    async def handler(request):
        return httpx.Response(200, content=b"x" * 4096)

    broker = make_broker(handler, max_response_bytes=1024)

    with pytest.raises(hb.ResponseTooLargeError):
        broker.get("http://example.test/toobig")


# ---------------------------------------------------------------------------
# Adaptive per-origin concurrency: controller unit tests
# ---------------------------------------------------------------------------

class _FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _controller(**kwargs):
    clock = _FakeClock()
    kwargs.setdefault("initial", 4)
    kwargs.setdefault("minimum", 2)
    kwargs.setdefault("maximum", 16)
    kwargs.setdefault("success_threshold", 3)
    kwargs.setdefault("cooldown", 1.0)
    return hb._AdaptiveConcurrencyController(clock=clock, **kwargs), clock


def test_controller_starts_at_ceiling_when_initial_is_zero():
    ctl, _ = _controller(initial=0)
    assert ctl.limit_for("https://a.test") == 16


def test_controller_additive_increase_after_sustained_success():
    ctl, _ = _controller()
    origin = "https://tiles.test"

    assert ctl.limit_for(origin) == 4
    for _ in range(3):
        ctl.on_outcome(origin, status_code=200)
    assert ctl.limit_for(origin) == 4, "must not grow before the threshold"

    ctl.on_outcome(origin, status_code=200)
    assert ctl.limit_for(origin) == 5

    for _ in range(5):
        ctl.on_outcome(origin, status_code=200)
    assert ctl.limit_for(origin) == 6


def test_controller_does_not_ramp_on_slow_success():
    ctl, _ = _controller(initial=4, success_threshold=1)
    origin = "https://tiles.test"

    for _ in range(20):
        verdict = ctl.on_outcome(
            origin,
            status_code=200,
            latency_seconds=5.0,
            slow_threshold_seconds=4.0,
        )
        assert verdict == "slow"

    assert ctl.limit_for(origin) == 4


def test_controller_holds_ramp_during_overload_cooldown():
    ctl, clock = _controller(
        initial=8,
        success_threshold=1,
        cooldown=5.0,
        decrease_factor=0.5,
    )
    origin = "https://tiles.test"
    ctl.on_outcome(origin, status_code=503)
    assert ctl.limit_for(origin) == 4

    for _ in range(20):
        ctl.on_outcome(origin, status_code=200)
    assert ctl.limit_for(origin) == 4

    clock.advance(5.0)
    for _ in range(4):
        ctl.on_outcome(origin, status_code=200)
    assert ctl.limit_for(origin) == 5


def test_controller_caps_http1_to_connection_limit():
    ctl, _ = _controller(initial=16, maximum=64, success_threshold=1)
    origin = "https://tiles.test"

    ctl.note_http_version(origin, "HTTP/1.1", connection_limit=8)

    assert ctl.limit_for(origin) == 8
    for _ in range(20):
        ctl.on_outcome(origin, status_code=200)
    assert ctl.limit_for(origin) == 8
    snapshot = ctl.snapshot()[origin]
    assert snapshot["ceiling"] == 8
    assert snapshot["http_version"] == "HTTP/1.1"


def test_controller_shares_http1_connections_across_origins():
    ctl, _ = _controller(
        initial=8,
        maximum=16,
        connection_limit=4,
    )
    first = "http://mts0.test"
    second = "http://mts1.test"
    ctl.note_http_version(first, "HTTP/1.1", connection_limit=4)
    ctl.note_http_version(second, "HTTP/1.1", connection_limit=4)

    assert ctl.try_acquire(first)
    assert ctl.try_acquire(first)
    assert ctl.try_acquire(second)
    assert ctl.try_acquire(second)
    assert not ctl.try_acquire(first)
    assert not ctl.try_acquire(second)

    ctl.release(first)
    assert ctl.try_acquire(second)


def test_http1_observation_is_not_lifted_by_redirect_target_http2():
    ctl, _ = _controller(initial=16, maximum=64)
    origin = "http://redirecting.test"

    ctl.note_http_version(origin, "HTTP/1.1", connection_limit=8)
    ctl.note_http_version(origin, "HTTP/2", connection_limit=8)

    assert ctl.limit_for(origin) == 8
    assert ctl.snapshot()[origin]["http_version"] == "HTTP/1.1"


def test_controller_allows_http2_to_ramp_to_global_ceiling():
    ctl, _ = _controller(initial=4, maximum=16, success_threshold=1)
    origin = "https://tiles.test"

    ctl.note_http_version(origin, "HTTP/2", connection_limit=2)
    for _ in range(200):
        ctl.on_outcome(origin, status_code=200)

    assert ctl.limit_for(origin) == 16


def test_controller_never_exceeds_maximum():
    ctl, _ = _controller(initial=15, maximum=16, success_threshold=1)
    origin = "https://tiles.test"
    for _ in range(20):
        ctl.on_outcome(origin, status_code=200)
    assert ctl.limit_for(origin) == 16


@pytest.mark.parametrize("status", [429, 500, 503])
def test_controller_multiplicative_decrease_on_overload(status):
    ctl, clock = _controller(initial=10, decrease_factor=0.5)
    origin = "https://tiles.test"

    ctl.on_outcome(origin, status_code=status)
    assert ctl.limit_for(origin) == 5

    clock.advance(2.0)
    ctl.on_outcome(origin, status_code=status)
    assert ctl.limit_for(origin) == 2


def test_controller_decreases_on_timeout_and_transport_error():
    ctl, clock = _controller(initial=10, decrease_factor=0.5)
    origin = "https://tiles.test"

    assert ctl.on_outcome(origin, error=hb.BrokerTimeoutError("slow")) == "throttle"
    assert ctl.limit_for(origin) == 5

    clock.advance(2.0)
    assert ctl.on_outcome(
        origin, error=httpx.ConnectError("boom")
    ) == "throttle"
    assert ctl.limit_for(origin) == 2


@pytest.mark.parametrize("status", [403, 410])
def test_controller_ignores_provider_policy_statuses(status):
    ctl, _ = _controller(initial=8)
    origin = "https://tiles.test"

    for _ in range(10):
        assert ctl.on_outcome(origin, status_code=status) == "neutral"
    assert ctl.limit_for(origin) == 8


def test_controller_cooldown_collapses_a_failure_burst():
    ctl, clock = _controller(initial=16, decrease_factor=0.5, cooldown=5.0)
    origin = "https://tiles.test"

    for _ in range(6):
        ctl.on_outcome(origin, status_code=503)
    assert ctl.limit_for(origin) == 8, "burst must produce a single decrease"

    clock.advance(5.0)
    ctl.on_outcome(origin, status_code=503)
    assert ctl.limit_for(origin) == 4


def test_controller_floor_protects_low_volume_origins():
    ctl, clock = _controller(initial=8, minimum=3, decrease_factor=0.5)
    origin = "https://tiles.test"
    for _ in range(10):
        ctl.on_outcome(origin, status_code=503)
        clock.advance(2.0)
    assert ctl.limit_for(origin) == 3


def test_controller_recovers_after_a_decrease():
    ctl, clock = _controller(initial=8, decrease_factor=0.5, success_threshold=2)
    origin = "https://tiles.test"

    ctl.on_outcome(origin, status_code=503)
    assert ctl.limit_for(origin) == 4

    clock.advance(1.0)
    for _ in range(9):
        ctl.on_outcome(origin, status_code=200)
    assert ctl.limit_for(origin) == 6


def test_controller_keeps_origins_independent():
    ctl, _ = _controller(initial=8, decrease_factor=0.5)
    bad, good = "https://bad.test", "https://good.test"

    ctl.on_outcome(bad, status_code=503)
    assert ctl.limit_for(bad) == 4
    assert ctl.limit_for(good) == 8

    assert ctl.try_acquire(good) is True
    assert ctl.active_for(bad) == 0


def test_controller_permits_are_bounded_and_released():
    ctl, _ = _controller(initial=2)
    origin = "https://tiles.test"

    assert ctl.try_acquire(origin) is True
    assert ctl.try_acquire(origin) is True
    assert ctl.try_acquire(origin) is False

    ctl.release(origin)
    assert ctl.try_acquire(origin) is True
    assert ctl.snapshot()[origin]["peak_active"] == 2


def test_controller_disabled_is_a_passthrough():
    ctl, _ = _controller(enabled=False, initial=1, maximum=16)
    origin = "https://tiles.test"
    for _ in range(10):
        assert ctl.try_acquire(origin) is True
    ctl.on_outcome(origin, status_code=503)
    assert ctl.limit_for(origin) == 16


def test_controller_rejects_invalid_decrease_factor():
    with pytest.raises(ValueError):
        hb._AdaptiveConcurrencyController(decrease_factor=1.0)
    with pytest.raises(ValueError):
        hb._AdaptiveConcurrencyController(decrease_factor=0.0)


def test_windowed_controller_holds_on_isolated_timeout():
    clock = _FakeClock()
    ctl = hb._WindowedAdaptiveConcurrencyController(
        clock=clock,
        initial=10,
        minimum=2,
        maximum=100,
        window_seconds=1.0,
    )
    origin = "https://tiles.test"

    ctl.on_outcome(origin, error=hb.BrokerTimeoutError("isolated"))
    clock.advance(1.0)
    ctl.on_outcome(origin, status_code=200, response_bytes=1024)

    assert ctl.limit_for(origin) == 10


def test_windowed_controller_does_not_probe_on_slow_successes():
    clock = _FakeClock()
    ctl = hb._WindowedAdaptiveConcurrencyController(
        clock=clock,
        initial=4,
        minimum=2,
        maximum=16,
        window_seconds=1.0,
    )
    origin = "https://tiles.test"
    ctl._state(origin).active = 4
    for _ in range(3):
        assert ctl.on_outcome(
            origin,
            status_code=200,
            latency_seconds=5.0,
            slow_threshold_seconds=4.0,
            response_bytes=1000,
            queue_depth=1,
        ) == "slow"
    clock.advance(1.0)
    assert ctl.on_outcome(
        origin,
        status_code=200,
        latency_seconds=5.0,
        slow_threshold_seconds=4.0,
        response_bytes=1000,
        queue_depth=1,
    ) == "slow"
    assert ctl.limit_for(origin) == 4


def test_windowed_controller_reduces_sustained_overload():
    clock = _FakeClock()
    ctl = hb._WindowedAdaptiveConcurrencyController(
        clock=clock,
        initial=20,
        minimum=2,
        maximum=100,
        window_seconds=1.0,
    )
    origin = "https://tiles.test"
    for _ in range(3):
        ctl.on_outcome(origin, status_code=503)
    clock.advance(1.0)
    ctl.on_outcome(origin, status_code=503)

    assert ctl.limit_for(origin) == 10


def test_windowed_controller_applies_decrease_cooldown():
    clock = _FakeClock()
    ctl = hb._WindowedAdaptiveConcurrencyController(
        clock=clock,
        initial=20,
        minimum=2,
        maximum=100,
        window_seconds=1.0,
        cooldown=5.0,
    )
    origin = "https://tiles.test"
    for _ in range(3):
        ctl.on_outcome(origin, status_code=503)
    clock.advance(1.0)
    ctl.on_outcome(origin, status_code=503)
    assert ctl.limit_for(origin) == 10

    for _ in range(3):
        ctl.on_outcome(origin, status_code=503)
    clock.advance(1.0)
    ctl.on_outcome(origin, status_code=503)
    assert ctl.limit_for(origin) == 10


def test_windowed_controller_probes_by_five_percent_and_rolls_back():
    clock = _FakeClock()
    ctl = hb._WindowedAdaptiveConcurrencyController(
        clock=clock,
        initial=20,
        minimum=2,
        maximum=100,
        window_seconds=1.0,
    )
    origin = "https://tiles.test"
    ctl._state(origin).active = 20
    for _ in range(4):
        ctl.on_outcome(
            origin,
            status_code=200,
            response_bytes=1000,
            ttfb_seconds=0.05,
            queue_depth=1,
        )
    clock.advance(1.0)
    ctl.on_outcome(
        origin,
        status_code=200,
        response_bytes=1000,
        ttfb_seconds=0.05,
        queue_depth=1,
    )
    assert ctl.limit_for(origin) == 21

    ctl._state(origin).active = 21
    for _ in range(3):
        ctl.on_outcome(
            origin,
            status_code=200,
            response_bytes=10,
            ttfb_seconds=0.05,
            queue_depth=1,
        )
    clock.advance(1.0)
    ctl.on_outcome(
        origin,
        status_code=200,
        response_bytes=10,
        ttfb_seconds=0.05,
        queue_depth=1,
    )
    assert ctl.limit_for(origin) == 21

    ctl._state(origin).active = 21
    for _ in range(3):
        ctl.on_outcome(
            origin,
            status_code=200,
            response_bytes=10,
            ttfb_seconds=0.05,
            queue_depth=1,
        )
    clock.advance(1.0)
    ctl.on_outcome(
        origin,
        status_code=200,
        response_bytes=10,
        ttfb_seconds=0.05,
        queue_depth=1,
    )
    assert ctl.limit_for(origin) == 20


def test_windowed_controller_holds_low_demand_latency_regression():
    clock = _FakeClock()
    ctl = hb._WindowedAdaptiveConcurrencyController(
        clock=clock,
        initial=20,
        minimum=2,
        maximum=100,
        window_seconds=1.0,
    )
    origin = "https://tiles.test"
    window = ctl._window(origin)
    window.stable_p95 = 0.05
    window.stable_limit = 20

    for _ in range(3):
        ctl.on_outcome(
            origin,
            status_code=200,
            ttfb_seconds=1.0,
            queue_depth=0,
        )
    clock.advance(1.0)
    ctl.on_outcome(
        origin,
        status_code=200,
        ttfb_seconds=1.0,
        queue_depth=0,
    )

    assert ctl.limit_for(origin) == 20


def test_transport_lifecycle_metrics_are_disabled_by_default():
    metrics = hb._TransportLifecycleMetrics()

    asyncio.run(metrics.trace_callback()("connection.connect_tcp.complete", {}))

    assert metrics.snapshot() == {
        "keepalive_reuses": 0,
        "requests_per_connection": 0.0,
        "duration_seconds": {},
        "cdn_endpoints": {},
        "observed_open_connections": 0,
        "max_observed_connection_age_seconds": 0.0,
        "enabled": False,
    }


def test_transport_lifecycle_metrics_aggregate_supported_events():
    clock = _FakeClock()
    metrics = hb._TransportLifecycleMetrics(True, clock=clock)
    trace = metrics.trace_callback()

    asyncio.run(trace("connection.connect_tcp.started", {}))
    clock.advance(0.1)
    asyncio.run(trace("connection.connect_tcp.complete", {}))
    asyncio.run(trace("connection.start_tls.started", {}))
    clock.advance(0.2)
    asyncio.run(trace("connection.start_tls.complete", {}))
    asyncio.run(trace("http2.send_request_headers.started", {}))
    asyncio.run(trace("http2.send_request_headers.complete", {}))
    asyncio.run(trace("http2.send_request_headers.started", {}))
    asyncio.run(trace("http2.send_request_headers.complete", {}))

    snapshot = metrics.snapshot()

    assert snapshot["tcp_connections_opened"] == 1
    assert snapshot["tls_handshakes"] == 1
    assert snapshot["requests_started"] == 2
    assert snapshot["keepalive_reuses"] == 1
    assert snapshot["requests_per_connection"] == 2.0


def test_windowed_controller_rebaselines_and_recovers_after_overload():
    clock = _FakeClock()
    ctl = hb._WindowedAdaptiveConcurrencyController(
        clock=clock,
        initial=20,
        minimum=2,
        maximum=100,
        window_seconds=1.0,
    )
    origin = "https://tiles.test"
    for _ in range(3):
        ctl.on_outcome(origin, status_code=503)
    clock.advance(1.0)
    ctl.on_outcome(origin, status_code=503)
    assert ctl.limit_for(origin) == 10

    clock.advance(5.0)
    ctl._state(origin).active = 10
    for _ in range(3):
        ctl.on_outcome(
            origin,
            status_code=200,
            response_bytes=1000,
            ttfb_seconds=0.05,
            queue_depth=1,
        )
    clock.advance(1.0)
    ctl.on_outcome(
        origin,
        status_code=200,
        response_bytes=1000,
        ttfb_seconds=0.05,
        queue_depth=1,
    )
    assert ctl.limit_for(origin) > 10


def test_windowed_controller_ignores_neutral_failures():
    clock = _FakeClock()
    ctl = hb._WindowedAdaptiveConcurrencyController(
        clock=clock,
        initial=20,
        minimum=2,
        maximum=100,
        window_seconds=1.0,
    )
    origin = "https://tiles.test"
    for _ in range(3):
        assert ctl.on_outcome(
            origin,
            error=hb.ResponseTooLargeError("policy"),
        ) == "neutral"
    clock.advance(1.0)
    ctl.on_outcome(
        origin,
        error=hb.ResponseTooLargeError("policy"),
    )
    assert ctl.limit_for(origin) == 20


def test_windowed_controller_does_not_rollback_after_idle_sample():
    clock = _FakeClock()
    ctl = hb._WindowedAdaptiveConcurrencyController(
        clock=clock,
        initial=20,
        minimum=2,
        maximum=100,
        window_seconds=1.0,
    )
    origin = "https://tiles.test"
    ctl._state(origin).active = 20
    for _ in range(3):
        ctl.on_outcome(
            origin,
            status_code=200,
            response_bytes=1000,
            queue_depth=1,
        )
    clock.advance(1.0)
    ctl.on_outcome(
        origin,
        status_code=200,
        response_bytes=1000,
        queue_depth=1,
    )
    assert ctl.limit_for(origin) == 21

    clock.advance(30.0)
    ctl.on_outcome(
        origin,
        status_code=200,
        response_bytes=10,
        queue_depth=1,
    )
    assert ctl.limit_for(origin) == 21


def test_origin_key_normalizes_scheme_and_host():
    assert hb._origin_key("https://Tiles.Test:443/a/b?c=1") == "https://tiles.test:443"
    assert hb._origin_key("http://a.test/x") == "http://a.test"
    assert hb._origin_key("not a url") == "unknown"


# ---------------------------------------------------------------------------
# Adaptive per-origin concurrency: end-to-end through the broker
# ---------------------------------------------------------------------------

def test_origin_concurrency_never_exceeds_limit():
    limit = 4
    gate = threading.Event()
    state = {"live": 0, "peak": 0}
    lock = threading.Lock()

    async def handler(request):
        with lock:
            state["live"] += 1
            state["peak"] = max(state["peak"], state["live"])
        try:
            while not gate.is_set():
                await asyncio.sleep(0.01)
        finally:
            with lock:
                state["live"] -= 1
        return httpx.Response(200, content=b"ok")

    broker = make_broker(
        handler,
        max_concurrency=32,
        max_connections=32,
        max_pending=64,
        origin_initial_concurrency=limit,
        origin_success_threshold=10_000,  # never ramp up during the test
    )
    futures = [broker.submit_async(f"http://one.test/{i}") for i in range(24)]

    deadline = time.monotonic() + 3.0
    while state["peak"] < limit and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.3)
    assert state["peak"] == limit

    gate.set()
    for future in futures:
        assert future.result(timeout=10.0).status_code == 200
    assert state["peak"] == limit


def test_saturated_origin_does_not_starve_another_origin():
    gate = threading.Event()
    served_fast = threading.Event()

    async def handler(request):
        if request.url.host == "slow.test":
            while not gate.is_set():
                await asyncio.sleep(0.01)
            return httpx.Response(200, content=b"slow")
        served_fast.set()
        return httpx.Response(200, content=b"fast")

    broker = make_broker(
        handler,
        max_concurrency=8,
        max_connections=8,
        max_pending=64,
        origin_initial_concurrency=2,
        origin_success_threshold=10_000,
    )
    slow = [broker.submit_async(f"http://slow.test/{i}") for i in range(24)]
    time.sleep(0.2)

    fast = broker.submit_async("http://fast.test/now")
    assert fast.result(timeout=5.0).content == b"fast"
    assert served_fast.is_set()

    gate.set()
    for future in slow:
        assert future.result(timeout=10.0).status_code == 200


def test_server_stats_reports_origin_table():
    async def handler(request):
        return httpx.Response(200, content=b"ok")

    broker = make_broker(
        handler,
        origin_initial_concurrency=5,
        origin_min_concurrency=2,
    )
    broker.get("http://stats.test/tile")

    stats = broker.server_stats(timeout=5.0)

    assert stats["adaptive"]["enabled"] is True
    assert stats["adaptive"]["initial"] == 5
    assert stats["adaptive"]["minimum"] == 2
    assert "http://stats.test" in stats["origins"]
    entry = stats["origins"]["http://stats.test"]
    assert entry["limit"] == 5
    assert entry["active"] == 0
    assert entry["peak_active"] >= 1
    assert entry["throttles"] == 0


def test_server_stats_shows_throttle_reduction():
    async def handler(request):
        return httpx.Response(503, content=b"busy")

    broker = make_broker(
        handler,
        origin_initial_concurrency=8,
        origin_min_concurrency=2,
        origin_decrease_factor=0.5,
        origin_cooldown_seconds=0.0,
    )
    for i in range(3):
        assert broker.get(f"http://busy.test/{i}").status_code == 503

    stats = broker.server_stats(timeout=5.0)
    entry = stats["origins"]["http://busy.test"]
    assert entry["throttles"] == 3
    assert entry["decreases"] >= 1
    assert entry["limit"] < 8


def test_adaptive_limit_is_clamped_to_global_max_concurrency():
    async def handler(request):
        return httpx.Response(200, content=b"ok")

    broker = make_broker(
        handler,
        max_concurrency=3,
        max_connections=3,
        origin_initial_concurrency=99,
    )
    broker.get("http://clamp.test/tile")
    stats = broker.server_stats(timeout=5.0)

    assert stats["adaptive"]["maximum"] == 3
    assert stats["origins"]["http://clamp.test"]["limit"] == 3


def test_parked_requests_are_settled_on_shutdown():
    gate = threading.Event()

    async def handler(request):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, content=b"ok")

    broker = make_broker(
        handler,
        max_concurrency=8,
        max_pending=32,
        origin_initial_concurrency=1,
        origin_min_concurrency=1,
    )
    futures = [broker.submit_async(f"http://park.test/{i}") for i in range(6)]
    time.sleep(0.2)

    gate.set()
    broker.stop(timeout=5.0)

    for future in futures:
        assert future.done() is True


def _wait_for_backlog(broker, expected, timeout=5.0):
    deadline = time.monotonic() + timeout
    depth = None
    while time.monotonic() < deadline:
        depth = broker.server_stats(timeout=2.0)["backlog_depth"]
        if depth == expected:
            return depth
        time.sleep(0.02)
    raise AssertionError(f"backlog stayed at {depth}, expected {expected}")


def test_saturated_origin_parks_instead_of_holding_workers():
    gate = threading.Event()

    async def handler(request):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, content=request.url.path.encode())

    broker = make_broker(
        handler,
        max_concurrency=8,
        max_pending=32,
        origin_initial_concurrency=1,
        origin_min_concurrency=1,
        origin_success_threshold=10_000,
    )
    futures = [broker.submit_async(f"http://park2.test/p{i}") for i in range(5)]

    _wait_for_backlog(broker, 4)
    stats = broker.server_stats(timeout=2.0)
    assert stats["origins"]["http://park2.test"]["active"] == 1
    assert stats["origins"]["http://park2.test"]["deferred"] >= 4

    gate.set()
    for future in futures:
        assert future.result(timeout=15.0).status_code == 200
    assert broker.server_stats(timeout=2.0)["backlog_depth"] == 0


def test_coalesced_live_waiter_reprioritizes_parked_origin_entry():
    gate = threading.Event()
    order = []

    async def handler(request):
        order.append(request.url.path)
        if request.url.path == "/gate":
            while not gate.is_set():
                await asyncio.sleep(0.01)
        return httpx.Response(200, content=request.url.path.encode())

    broker = make_broker(
        handler,
        max_concurrency=4,
        max_pending=16,
        origin_initial_concurrency=1,
        origin_min_concurrency=1,
        origin_success_threshold=10_000,
    )
    gate_future = broker.submit_async(
        "http://priority-park.test/gate", priority=100
    )
    first_background = broker.submit_async(
        "http://priority-park.test/first", priority=100
    )
    promoted_background = broker.submit_async(
        "http://priority-park.test/promoted", priority=100
    )
    _wait_for_backlog(broker, 2)

    live_waiter = broker.submit_async(
        "http://priority-park.test/promoted", priority=0
    )
    stats = broker.server_stats(timeout=2.0)
    assert stats["parked_live_requests"] == 1
    assert stats["parked_background_requests"] == 1

    gate.set()
    for future in (
        gate_future,
        first_background,
        promoted_background,
        live_waiter,
    ):
        assert future.result(timeout=10.0).status_code == 200
    assert order == ["/gate", "/promoted", "/first"]


def test_explicit_reprioritize_promotes_parked_origin_entry():
    gate = threading.Event()
    order = []

    async def handler(request):
        order.append(request.url.path)
        if request.url.path == "/gate":
            while not gate.is_set():
                await asyncio.sleep(0.01)
        return httpx.Response(200, content=request.url.path.encode())

    broker = make_broker(
        handler,
        max_concurrency=4,
        max_pending=16,
        origin_initial_concurrency=1,
        origin_min_concurrency=1,
        origin_success_threshold=10_000,
    )
    gate_future = broker.submit_async(
        "http://explicit-priority.test/gate", priority=100
    )
    first = broker.submit_async(
        "http://explicit-priority.test/first", priority=100
    )
    promoted = broker.submit_async(
        "http://explicit-priority.test/promoted",
        priority=100,
        request_id="promote-me",
    )
    _wait_for_backlog(broker, 2)
    assert broker.reprioritize("promote-me", 0)

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        stats = broker.server_stats(timeout=2.0)
        if stats["parked_live_requests"] == 1:
            break
        time.sleep(0.02)
    assert stats["parked_live_requests"] == 1

    gate.set()
    for future in (gate_future, first, promoted):
        assert future.result(timeout=10.0).status_code == 200
    assert order == ["/gate", "/promoted", "/first"]


def test_cancelling_parked_requests_does_not_strand_the_origin():
    gate = threading.Event()

    async def handler(request):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, content=request.url.path.encode())

    broker = make_broker(
        handler,
        max_concurrency=8,
        max_pending=32,
        origin_initial_concurrency=1,
        origin_min_concurrency=1,
        origin_success_threshold=10_000,
    )
    futures = [broker.submit_async(f"http://cancel.test/p{i}") for i in range(5)]
    _wait_for_backlog(broker, 4)

    for future in futures:
        broker.cancel(future.request_id)
    for future in futures:
        with pytest.raises(hb.BrokerCancelledError):
            future.result(timeout=5.0)

    _wait_for_backlog(broker, 0)

    gate.set()
    assert broker.get("http://cancel.test/after").content == b"/after"


# ---------------------------------------------------------------------------
# HTTP/2 stream capacity
# ---------------------------------------------------------------------------

def test_controller_caps_http2_origins_to_stream_limit():
    ctl, _ = _controller(
        initial=0,
        maximum=320,
        minimum=64,
        http2_stream_limit=90,
    )
    origin = "https://tiles.test"

    # Before any response reveals the protocol, the first wave is capped too.
    assert ctl.limit_for(origin) == 90
    ctl.note_http_version(origin, "HTTP/2", connection_limit=160)
    for _ in range(500):
        ctl.on_outcome(origin, status_code=200)
    assert ctl.limit_for(origin) == 90


def test_controller_http1_origins_are_not_bound_by_stream_limit():
    ctl, _ = _controller(initial=0, maximum=200, http2_stream_limit=90)
    origin = "https://tiles.test"

    ctl.note_http_version(origin, "HTTP/1.1", connection_limit=160)
    assert ctl.limit_for(origin) == 160


def test_controller_reserves_permits_for_live_requests():
    ctl, _ = _controller(initial=8, maximum=8, live_reserved_fraction=0.25)
    origin = "https://tiles.test"

    for _ in range(6):
        assert ctl.try_acquire(origin, live=False)
    assert not ctl.try_acquire(origin, live=False)
    assert ctl.available(origin, live=False) == 0
    assert ctl.available(origin, live=True) == 2
    assert ctl.try_acquire(origin, live=True)
    assert ctl.try_acquire(origin, live=True)
    assert not ctl.try_acquire(origin, live=True)


def test_local_protocol_error_does_not_throttle_origin():
    ctl, _ = _controller(initial=10)
    origin = "https://tiles.test"

    verdict = ctl.on_outcome(
        origin,
        error=httpx.LocalProtocolError("Max outbound streams is 100, 100 open"),
    )
    assert verdict == "neutral"
    assert ctl.limit_for(origin) == 10


def test_stream_capacity_error_is_detected_through_exception_chain():
    h2_exceptions = pytest.importorskip("h2.exceptions")
    try:
        try:
            raise h2_exceptions.TooManyStreamsError("full")
        except h2_exceptions.TooManyStreamsError as inner:
            raise httpx.LocalProtocolError("wrapped") from inner
    except httpx.LocalProtocolError as exc:
        assert hb._is_stream_capacity_error(exc)
    assert hb._is_stream_capacity_error(
        httpx.LocalProtocolError("Max outbound streams is 100, 100 open")
    )
    assert not hb._is_stream_capacity_error(httpx.ReadError(""))


def test_stream_capacity_error_is_requeued_instead_of_failing():
    calls = 0
    lock = threading.Lock()

    async def handler(request):
        nonlocal calls
        with lock:
            calls += 1
            attempt = calls
        if attempt <= 2:
            raise httpx.LocalProtocolError(
                "Max outbound streams is 100, 100 open"
            )
        return httpx.Response(200, content=b"tile")

    broker = make_broker(handler, max_concurrency=4)

    assert broker.get("http://streams.test/tile").content == b"tile"
    assert calls == 3


def test_stream_capacity_error_fails_after_bounded_retries():
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        raise httpx.LocalProtocolError("Max outbound streams is 100, 100 open")

    broker = make_broker(handler, max_concurrency=4)

    with pytest.raises(hb.BrokerTransportError) as excinfo:
        broker.get("http://streams.test/never")
    assert calls == hb._STREAM_CAPACITY_RETRIES + 1
    assert "LocalProtocolError" in str(excinfo.value)


def test_transport_errors_map_to_typed_client_error():
    async def handler(request):
        raise httpx.ReadError("")

    broker = make_broker(handler, max_concurrency=4)

    with pytest.raises(hb.BrokerTransportError) as excinfo:
        broker.get("http://reset.test/tile")
    # Empty exception messages still identify the failure type.
    assert "ReadError" in str(excinfo.value)


def test_httpcore_stream_reset_closes_abandoned_h2_stream():
    h2_connection = pytest.importorskip("h2.connection")
    h2_config = pytest.importorskip("h2.config")
    httpcore_http2 = pytest.importorskip("httpcore._async.http2")
    sync = pytest.importorskip("httpcore._synchronization")

    assert hb._install_httpcore_stream_reset()
    assert hb._install_httpcore_stream_reset()  # idempotent

    state = h2_connection.H2Connection(
        config=h2_config.H2Configuration(client_side=True)
    )
    state.initiate_connection()
    state.send_headers(
        1,
        [
            (":method", "GET"),
            (":path", "/"),
            (":scheme", "https"),
            (":authority", "tiles.test"),
        ],
        end_stream=True,
    )
    assert state.open_outbound_streams == 1

    class _FakeConnection:
        _h2_state = state
        _events = {1: []}
        _connection_terminated = None
        _state = httpcore_http2.HTTPConnectionState.ACTIVE
        _keepalive_expiry = None
        _used_all_stream_ids = False

        def __init__(self):
            self._max_streams_semaphore = sync.AsyncSemaphore(1)
            self._state_lock = sync.AsyncLock()

    fake = _FakeConnection()

    async def _close():
        await fake._max_streams_semaphore.acquire()
        await httpcore_http2.AsyncHTTP2Connection._response_closed(fake, 1)

    asyncio.run(_close())

    assert state.open_outbound_streams == 0
    assert 1 not in fake._events


# ---------------------------------------------------------------------------
# Several broker processes (BrokerGroup / MultiBrokerClient)
# ---------------------------------------------------------------------------

def _group_of_two(handler):
    brokers = [
        hb.HTTP2Broker(in_process=True, transport=httpx.MockTransport(handler))
        for _ in range(2)
    ]
    group = hb.BrokerGroup(brokers)
    group.start()
    return group


def test_group_client_spreads_requests_and_keeps_each_url_on_one_broker():
    seen = []

    async def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, content=request.url.path.encode())

    group = _group_of_two(handler)
    try:
        env = group.client_environment()
        addresses = env["AO_HTTP2_BROKER_ADDR"].split(",")
        tokens = env["AO_HTTP2_BROKER_TOKEN"].split(",")
        assert len(addresses) == len(tokens) == 2
        client = hb.MultiBrokerClient.connect(addresses, tokens)
        try:
            urls = [f"http://example.test/tile/{i}" for i in range(40)]
            futures = [client.submit_async(u) for u in urls]
            assert [f.result(timeout=5).content for f in futures] == [
                f"/tile/{i}".encode() for i in range(40)
            ]
            # Each URL has one home broker, and both brokers get work.
            homes = {u: client._client_for(u) for u in urls}
            assert all(client._client_for(u) is homes[u] for u in urls)
            assert len(set(map(id, homes.values()))) == 2
            assert client.get("http://example.test/one").content == b"/one"
            assert client.max_pending == client.clients[0].max_pending
            assert client.stats()["brokers"] == 2
            # Finished requests are forgotten.
            assert client._owners == {}
        finally:
            client.stop()
    finally:
        group.stop()


def test_group_client_cancels_on_the_owning_broker():
    gate = threading.Event()

    async def handler(request):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, content=b"late")

    group = _group_of_two(handler)
    try:
        env = group.client_environment()
        client = hb.MultiBrokerClient.connect(
            env["AO_HTTP2_BROKER_ADDR"].split(","),
            env["AO_HTTP2_BROKER_TOKEN"].split(","),
        )
        try:
            future = client.submit_async("http://example.test/slow")
            assert client.cancel(future.request_id) is True
            with pytest.raises(hb.BrokerCancelledError):
                future.result(timeout=5)
        finally:
            gate.set()
            client.stop()
    finally:
        group.stop()


def test_group_shares_levers_and_adds_up_server_stats():
    async def handler(request):
        return httpx.Response(200, content=b"ok")

    group = _group_of_two(handler)
    try:
        configured = []
        for broker in group.brokers:
            broker.configure = lambda **kw: configured.append(kw) or True
        group.configure(origin_max_concurrency=9, max_bytes_per_second=1000.0)
        assert configured == [
            {"origin_max_concurrency": 9, "max_bytes_per_second": 500.0},
        ] * 2

        for index, broker in enumerate(group.brokers):
            broker.server_stats = lambda timeout=5.0, i=index: {
                "active_requests": 3 + i,
                "backlog_depth": 1,
                "origins": {"https://t.example": {"active": 2, "limit": 10, "ceiling": 10}},
            }
        stats = group.server_stats(timeout=1.0)
        assert stats["active_requests"] == 7
        assert stats["backlog_depth"] == 2
        assert stats["origins"]["https://t.example"] == {"active": 4, "limit": 20, "ceiling": 20}
        assert stats["brokers"] == 2
    finally:
        for broker in group.brokers:
            broker.__dict__.pop("configure", None)
            broker.__dict__.pop("server_stats", None)
        group.stop()


# ---------------------------------------------------------------------------
# HTTP client choice (curl_cffi / httpx)
# ---------------------------------------------------------------------------

def test_injected_transport_always_uses_httpx():
    assert hb.resolve_http_client("curl", transport=object()) == "httpx"


def test_http_client_falls_back_to_httpx_without_curl(monkeypatch):
    monkeypatch.setattr(hb, "curl_available", lambda: False)
    assert hb.resolve_http_client("auto") == "httpx"
    assert hb.resolve_http_client("curl") == "httpx"
    assert hb.resolve_http_client("httpx") == "httpx"
    monkeypatch.setattr(hb, "curl_available", lambda: True)
    assert hb.resolve_http_client("auto") == "curl"
    assert hb.resolve_http_client("nonsense") == "curl"
    assert hb.resolve_http_client("httpx") == "httpx"


def test_curl_http_version_names():
    assert hb._curl_http_version(3) == "HTTP/2"
    assert hb._curl_http_version(2) == "HTTP/1.1"
    assert hb._curl_http_version(30) == "HTTP/3"
    assert hb._curl_http_version(None) == "HTTP/1.1"


def _curl_transport_with(monkeypatch, behaviour, max_bytes=1024):
    pytest.importorskip("curl_cffi")
    transport = hb._CurlTransport(4, max_bytes)

    class Session:
        async def request(self, *args, **kwargs):
            return behaviour(*args, **kwargs)

        async def close(self):
            pass

    transport._session = Session()
    return transport


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_curl_transport_returns_httpx_shaped_response(monkeypatch):
    from types import SimpleNamespace

    seen = {}

    def behaviour(method, url, **kwargs):
        seen.update(kwargs, method=method, url=url)
        return SimpleNamespace(
            status_code=200, http_version=3, content=b"jpeg",
            headers={"Content-Type": "image/jpeg", "X-VE-Tile-Info": "x"},
        )

    transport = _curl_transport_with(monkeypatch, behaviour)

    async def go():
        async with transport.stream("GET", "https://t.example/a", {"User-Agent": "u"},
                                    hb.RequestTimeout(connect=2, read=3, write=3, pool=3)) as resp:
            body = b"".join([chunk async for chunk in resp.aiter_bytes()])
            return resp, body

    resp, body = _run(go())
    assert (resp.status_code, resp.http_version, body) == (200, "HTTP/2", b"jpeg")
    assert resp.headers == {"content-type": "image/jpeg", "x-ve-tile-info": "x"}
    assert seen["timeout"] == (2.0, 3.0) and seen["allow_redirects"] is True
    assert seen["headers"] == {"User-Agent": "u"}


def test_curl_errors_become_broker_errors(monkeypatch):
    from curl_cffi.requests import exceptions as curl_errors

    def timeout(*a, **k):
        raise curl_errors.Timeout("slow")

    def reset(*a, **k):
        raise curl_errors.ConnectionError("reset")

    t = hb.RequestTimeout(connect=1, read=1, write=1, pool=1)
    for behaviour, expected in ((timeout, hb.BrokerTimeoutError), (reset, hb.BrokerTransportError)):
        transport = _curl_transport_with(monkeypatch, behaviour)

        async def go():
            async with transport.stream("GET", "https://t.example/a", {}, t):
                pass

        with pytest.raises(expected):
            _run(go())
    # Both shrink the origin's budget, like httpx timeouts and resets did.
    assert hb._classify_origin_outcome(error=hb.BrokerTransportError("x")) == "throttle"
    assert hb._classify_origin_outcome(error=hb.BrokerTimeoutError("x")) == "throttle"


def test_curl_transport_bounds_the_body(monkeypatch):
    from types import SimpleNamespace

    transport = _curl_transport_with(
        monkeypatch,
        lambda *a, **k: SimpleNamespace(status_code=200, http_version=3, content=b"x" * 2048, headers={}),
        max_bytes=1024,
    )

    async def go():
        async with transport.stream("GET", "https://t.example/a", {},
                                    hb.RequestTimeout(connect=1, read=1, write=1, pool=1)):
            pass

    with pytest.raises(hb.ResponseTooLargeError):
        _run(go())
