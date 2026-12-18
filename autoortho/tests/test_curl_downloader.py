"""The in-process downloader (curl_downloader.py), against a local server only.

Never the internet: a ThreadingHTTPServer on 127.0.0.1 answers every request.
Covers the broker client API getortho uses, priorities, cancellation,
timeouts, the size cap, the limiter, 200 requests at once, a clean stop,
counters, the parent's switch and getortho's completion path.
"""

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pytest.importorskip("curl_cffi", reason="curl_cffi is required for the downloader")

import curl_downloader as cd  # noqa: E402

hb = cd._hb

JPEG = b"\xff\xd8\xff"


# ---------------------------------------------------------------------------
# A local server
# ---------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        return None

    def _send(self, status, body=b"", headers=None):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - http.server naming
        owner = self.server.owner
        path = self.path.split("?", 1)[0]
        with owner.lock:
            owner.seen.append(self.path)
            owner.request_headers[self.path] = {k.lower(): v for k, v in self.headers.items()}
            owner.live += 1
            owner.peak = max(owner.peak, owner.live)
        try:
            parts = path.strip("/").split("/")
            if parts[0] == "hold":
                owner.gate(parts[1]).wait(30)
                self._send(200, JPEG + b"held:" + parts[1].encode())
            elif parts[0] == "ok":
                self._send(200, JPEG + path.encode(), {"Content-Type": "image/jpeg"})
            elif parts[0] == "status":
                self._send(int(parts[1]), b"status")
            elif parts[0] == "size":
                self._send(200, b"x" * int(parts[1]))
            elif parts[0] == "chunked":
                total = int(parts[1])
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                sent = 0
                while sent < total:
                    piece = b"y" * min(16384, total - sent)
                    self.wfile.write(b"%x\r\n" % len(piece) + piece + b"\r\n")
                    sent += len(piece)
                self.wfile.write(b"0\r\n\r\n")
            elif parts[0] == "redirect":
                self._send(302, b"", {"Location": "/ok/redirected"})
            elif parts[0] == "notile":
                self._send(200, b"\x89PNG", {"X-VE-Tile-Info": "no-tile"})
            else:
                self._send(404, b"nope")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            with owner.lock:
                owner.live -= 1


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256

    def handle_error(self, request, client_address):
        # Cancelled and stopped transfers drop their connections on purpose.
        if isinstance(sys.exc_info()[1], OSError):
            return
        super().handle_error(request, client_address)


class LocalServer:
    def __init__(self):
        self.lock = threading.Lock()
        self.seen = []
        self.request_headers = {}
        self.live = 0
        self.peak = 0
        self._gates = {}
        self.httpd = _HTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.owner = self
        self.port = self.httpd.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    def url(self, path):
        return self.origin + path

    def gate(self, name):
        with self.lock:
            return self._gates.setdefault(name, threading.Event())

    def release(self, name):
        self.gate(name).set()

    def wait_seen(self, path, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if path in self.seen:
                    return True
            time.sleep(0.01)
        return False

    def close(self):
        with self.lock:
            gates = list(self._gates.values())
        for gate in gates:
            gate.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    srv = LocalServer()
    try:
        yield srv
    finally:
        srv.close()


@pytest.fixture
def make():
    created = []

    def _make(*, start=True, settings=None, **kwargs):
        base = {
            "max_concurrency": 16,
            "max_connections": 16,
            "origin_initial_concurrency": 16,
            "origin_min_concurrency": 1,
            "adaptive_concurrency": True,
        }
        base.update(settings or {})
        kwargs.setdefault("max_pending", 64)
        kwargs.setdefault("queue_timeout", 30.0)
        downloader = cd.InProcessDownloader(settings=base, **kwargs)
        created.append(downloader)
        if start:
            downloader.start()
        return downloader

    yield _make
    for downloader in created:
        downloader.stop(timeout=5.0)


def _one_at_a_time():
    return {
        "max_concurrency": 1,
        "max_connections": 1,
        "origin_initial_concurrency": 1,
        "origin_min_concurrency": 1,
    }


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


FAST = hb.RequestTimeout(connect=5.0, read=10.0, write=1.0, pool=1.0)


# ---------------------------------------------------------------------------
# Requests and responses
# ---------------------------------------------------------------------------

def test_selected_reads_only_the_environment_variable():
    assert cd.selected({}) is False
    assert cd.selected({"AO_DOWNLOADER": "broker"}) is False
    assert cd.selected({"AO_DOWNLOADER": " In_Process "}) is True


def test_get_returns_status_body_and_lowercase_headers(server, make):
    downloader = make()
    response = downloader.get(server.url("/ok/a"), timeout=FAST)
    assert isinstance(response, hb.BrokerResponse)
    assert response.status_code == 200
    assert response.content == JPEG + b"/ok/a"
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["content-length"] == str(len(response.content))
    stats = downloader.stats()
    assert stats["submitted"] == 1 and stats["completed"] == 1
    assert stats["pending"] == 0 and stats["started"] == 1


def test_impersonation_headers_and_no_expect(server, make):
    downloader = make()
    downloader.get(server.url("/ok/h"), {"X-Test": "1", "Referer": "https://example.invalid/"},
                   timeout=FAST)
    sent = server.request_headers["/ok/h"]
    assert sent["x-test"] == "1"
    assert sent["referer"] == "https://example.invalid/"
    assert "Chrome/" in sent["user-agent"]       # impersonating chrome
    assert "gzip" in sent["accept-encoding"]
    assert "expect" not in sent


def test_a_reused_handle_sends_only_its_own_headers(server, make):
    downloader = make(settings=_one_at_a_time())
    downloader.get(server.url("/ok/first"), {"X-First": "1"}, timeout=FAST)
    downloader.get(server.url("/ok/second"), {"X-Second": "2"}, timeout=FAST)
    assert downloader.server_stats()["curl_handles"] == 1        # one handle, reused
    second = server.request_headers["/ok/second"]
    assert second["x-second"] == "2"
    assert "x-first" not in second
    assert "Chrome/" in second["user-agent"]                      # still impersonating
    assert "expect" not in second


def test_redirects_are_followed(server, make):
    downloader = make()
    response = downloader.get(server.url("/redirect"), timeout=FAST)
    assert response.status_code == 200
    assert response.content == JPEG + b"/ok/redirected"


def test_provider_statuses_are_returned_not_raised(server, make):
    downloader = make()
    assert downloader.get(server.url("/status/404"), timeout=FAST).status_code == 404
    notile = downloader.get(server.url("/notile"), timeout=FAST)
    assert notile.headers["x-ve-tile-info"] == "no-tile"


def test_connection_refused_is_a_transport_error(make):
    downloader = make()
    with pytest.raises(hb.BrokerTransportError):
        downloader.get("http://127.0.0.1:9/ok/x", timeout=FAST)


# ---------------------------------------------------------------------------
# Priorities, coalescing, cancellation
# ---------------------------------------------------------------------------

def test_priority_order(server, make):
    downloader = make(settings=_one_at_a_time())
    hold = downloader.submit_async(server.url("/hold/p"), priority=0, timeout=FAST)
    assert server.wait_seen("/hold/p")
    futures = [
        downloader.submit_async(server.url(f"/ok/p{p}"), priority=p, timeout=FAST)
        for p in (50, 10, 30, 0, 20, 150)
    ]
    assert _wait(lambda: downloader.server_stats()["queue_depth"] == 6)
    server.release("p")
    assert hold.result(timeout=10).status_code == 200
    for future in futures:
        assert future.result(timeout=10).status_code == 200
    assert server.seen[1:] == [
        "/ok/p0", "/ok/p10", "/ok/p20", "/ok/p30", "/ok/p50", "/ok/p150"
    ]


def test_reprioritize_moves_a_queued_request_ahead(server, make):
    downloader = make(settings=_one_at_a_time())
    downloader.submit_async(server.url("/hold/r"), priority=0, timeout=FAST)
    assert server.wait_seen("/hold/r")
    late = downloader.submit_async(server.url("/ok/late"), priority=150, timeout=FAST)
    early = downloader.submit_async(server.url("/ok/early"), priority=120, timeout=FAST)
    assert downloader.reprioritize(late.request_id, 5) is True
    assert _wait(lambda: downloader.server_stats()["queue_depth"] == 2)
    server.release("r")
    late.result(timeout=10)
    early.result(timeout=10)
    assert server.seen[1:] == ["/ok/late", "/ok/early"]


def test_identical_requests_share_one_download(server, make):
    downloader = make()
    first = downloader.submit_async(server.url("/hold/c"), timeout=FAST)
    second = downloader.submit_async(server.url("/hold/c"), timeout=FAST)
    third = downloader.submit_async(server.url("/hold/c"), timeout=FAST)
    assert server.wait_seen("/hold/c")
    assert downloader.cancel(third.request_id) is True
    server.release("c")
    assert first.result(timeout=10).content == JPEG + b"held:c"
    assert second.result(timeout=10).content == JPEG + b"held:c"
    assert third.cancelled()
    assert server.seen.count("/hold/c") == 1


def test_cancel_a_queued_request_never_reaches_the_server(server, make):
    downloader = make(settings=_one_at_a_time())
    downloader.submit_async(server.url("/hold/q"), timeout=FAST)
    assert server.wait_seen("/hold/q")
    queued = downloader.submit_async(server.url("/ok/never"), timeout=FAST)
    assert downloader.cancel(queued.request_id) is True
    assert downloader.cancel(queued.request_id) is False      # once only
    with pytest.raises(hb.BrokerCancelledError):
        queued.result(timeout=1)
    server.release("q")
    assert downloader.get(server.url("/ok/after"), timeout=FAST).status_code == 200
    assert "/ok/never" not in server.seen
    assert downloader.stats()["cancelled"] == 1


def test_cancel_a_running_request_frees_its_slot(server, make):
    downloader = make(settings=_one_at_a_time())
    running = downloader.submit_async(server.url("/hold/run"), timeout=FAST)
    assert server.wait_seen("/hold/run")
    assert _wait(lambda: downloader.server_stats()["active_requests"] == 1)
    assert downloader.cancel(running.request_id) is True
    assert running.cancelled()
    # The only slot is free again while the server still holds the first.
    started = time.monotonic()
    assert downloader.get(server.url("/ok/next"), timeout=FAST).status_code == 200
    assert time.monotonic() - started < 5.0
    stats = downloader.server_stats()
    assert stats["entries"] == 0 and stats["active_requests"] == 0


def test_capacity_budget_reserves_live_slots(server, make):
    downloader = make(settings=_one_at_a_time(), max_pending=4, reserved_live_slots=1)
    held = downloader.submit_async(server.url("/hold/cap"), priority=0, timeout=FAST)
    with pytest.raises(hb.BrokerProtocolError):
        downloader.submit_async(server.url("/ok/dup"), request_id=held.request_id)
    background = [
        downloader.submit_async(server.url(f"/ok/bg{i}"), priority=200, timeout=FAST)
        for i in range(2)
    ]
    with pytest.raises(hb.BrokerCapacityError):
        downloader.submit_async(server.url("/ok/bg-extra"), priority=200, timeout=FAST)
    live = downloader.submit_async(server.url("/ok/live"), priority=0, timeout=FAST)
    with pytest.raises(hb.BrokerCapacityError):
        downloader.submit_async(server.url("/ok/live-extra"), priority=0, timeout=FAST)
    stats = downloader.stats()
    assert stats["rejected_capacity"] == 2 and stats["rejected_capacity_live"] == 1
    assert stats["pending_live"] == 2 and stats["pending_background"] == 2
    server.release("cap")
    for future in background + [live]:
        assert future.result(timeout=10).status_code == 200


# ---------------------------------------------------------------------------
# Timeouts, the size cap, the limiter
# ---------------------------------------------------------------------------

def test_provider_timeout_is_a_broker_timeout_and_a_throttle(server, make):
    downloader = make()
    short = hb.RequestTimeout(connect=1.0, read=0.5, write=1.0, pool=1.0)
    started = time.monotonic()
    future = downloader.submit_async(server.url("/hold/slow"), timeout=short)
    error = future.exception(timeout=10)
    assert isinstance(error, hb.BrokerTimeoutError)
    assert not isinstance(error, hb.BrokerQueueTimeoutError)
    assert time.monotonic() - started < 5.0
    origin = downloader.server_stats()["origins"][server.origin]
    assert origin["throttles"] == 1


def test_queue_timeout_is_a_queue_timeout(server, make):
    downloader = make(settings=_one_at_a_time(), live_queue_timeout=0.3)
    downloader.submit_async(server.url("/hold/qt"), priority=0, timeout=FAST)
    assert server.wait_seen("/hold/qt")
    waiting = downloader.submit_async(server.url("/ok/qt"), priority=0, timeout=FAST)
    error = waiting.exception(timeout=5)
    assert isinstance(error, hb.BrokerQueueTimeoutError)
    assert downloader.stats()["timed_out"] == 1
    server.release("qt")
    assert _wait(lambda: downloader.server_stats()["entries"] == 0)
    assert "/ok/qt" not in server.seen


def test_oversize_responses_are_refused(server, make):
    downloader = make(settings={"max_response_bytes": 64 * 1024})
    with pytest.raises(hb.ResponseTooLargeError):
        downloader.get(server.url("/size/200000"), timeout=FAST)   # Content-Length
    with pytest.raises(hb.ResponseTooLargeError):
        downloader.get(server.url("/chunked/200000"), timeout=FAST)  # no length
    assert len(downloader.get(server.url("/size/60000"), timeout=FAST).content) == 60000
    # Neutral for the limiter: a big tile says nothing about the provider's load.
    assert downloader.server_stats()["origins"][server.origin]["throttles"] == 0


def test_429_makes_the_limiter_back_off(server, make):
    downloader = make(settings={
        "origin_initial_concurrency": 16,
        "origin_min_concurrency": 2,
        "origin_decrease_factor": 0.5,
    })
    response = downloader.get(server.url("/status/429"), timeout=FAST)
    assert response.status_code == 429          # getortho decides about retries
    origin = downloader.server_stats()["origins"][server.origin]
    assert origin["throttles"] == 1
    assert origin["decreases"] == 1
    assert origin["limit"] == 8
    assert origin["http_version"].startswith("HTTP/1")


def test_windowed_controller_follows_the_v2_setting(make):
    downloader = make(start=False, settings={"adaptive_controller_v2": True})
    assert downloader._limiter.settings()["controller"] == "windowed_v2"
    plain = make(start=False)
    assert "controller" not in plain._limiter.settings()


def test_200_concurrent_requests(server, make):
    downloader = make(
        settings={"max_concurrency": 256, "max_connections": 100,
                  "origin_initial_concurrency": 100},
        max_pending=512,
    )
    futures = [
        downloader.submit_async(server.url(f"/ok/{i}"), priority=i % 3 * 100, timeout=FAST)
        for i in range(200)
    ]
    for i, future in enumerate(futures):
        response = future.result(timeout=60)
        assert response.status_code == 200
        assert response.content == JPEG + f"/ok/{i}".encode()
    stats = downloader.stats()
    assert stats["completed"] == 200 and stats["pending"] == 0
    assert stats["peak_pending"] == 200
    assert server.peak > 1
    assert downloader.server_stats()["entries"] == 0


def test_configure_moves_the_origin_ceiling(server, make):
    downloader = make()
    assert downloader.configure(origin_max_concurrency=3) is True
    assert _wait(lambda: downloader.server_stats()["adaptive"]["maximum"] == 3)


def test_bandwidth_limit_paces_bodies(server, make):
    downloader = make(settings={"max_bytes_per_second": 256 * 1024})
    started = time.monotonic()
    body = downloader.get(server.url("/size/524288"), timeout=FAST).content
    assert len(body) == 524288
    assert time.monotonic() - started >= 1.0       # 512 KiB at 256 KiB/s, 64 KiB burst
    assert downloader.configure(max_bytes_per_second=0) is True
    started = time.monotonic()
    assert len(downloader.get(server.url("/size/524288"), timeout=FAST).content) == 524288
    assert time.monotonic() - started < 1.0


# ---------------------------------------------------------------------------
# Stop, counters
# ---------------------------------------------------------------------------

def test_clean_stop(server, make):
    downloader = make(settings=_one_at_a_time())
    running = downloader.submit_async(server.url("/hold/stop"), timeout=FAST)
    assert server.wait_seen("/hold/stop")
    queued = [downloader.submit_async(server.url(f"/ok/s{i}"), timeout=FAST) for i in range(3)]
    thread = downloader._thread
    started = time.monotonic()
    downloader.stop(timeout=5.0)
    assert time.monotonic() - started < 3.0
    assert not thread.is_alive()
    for future in [running] + queued:
        assert isinstance(future.exception(timeout=1), hb.BrokerShutdownError)
    assert downloader.pending_count() == 0
    assert downloader._all_handles == [] and downloader._multi is None
    with pytest.raises(hb.BrokerShutdownError):
        downloader.submit_async(server.url("/ok/late"))
    assert downloader.cancel("anything") is False
    assert downloader.reprioritize("anything", 1) is False
    assert downloader.configure(origin_max_concurrency=4) is False
    with pytest.raises(hb.BrokerShutdownError):
        downloader.server_stats()
    downloader.stop()                                   # twice is fine


def test_counters_and_published_state(server, make):
    counts = {}
    published = {}

    def bump_many(values):
        for key, value in values.items():
            counts[key] = counts.get(key, 0) + value

    downloader = make(bump_many=bump_many, set_stat=published.__setitem__,
                      stats_interval=0.05)
    for i in range(3):
        downloader.get(server.url(f"/ok/c{i}"), timeout=FAST)
    downloader.get(server.url("/status/429"), timeout=FAST)
    downloader.stop()
    assert counts["downloader_requests"] == 4
    assert counts["downloader_images"] == 4
    assert counts["downloader_http_429"] == 1
    assert counts["downloader_bytes"] > 0
    assert published[cd.CPU_PER_IMAGE_KEY] >= 0
    state = published[f"{cd.SERVER_STATS_KEY}:{os.getpid()}"]
    assert state["origins"][server.origin]["throttles"] == 1
    assert {"ts", "active_requests", "backlog_depth", "queue_depth"} <= set(state)


def test_a_slow_stats_store_never_holds_up_the_downloads(server, make):
    stalled = threading.Event()
    calls = []

    def slow_set_stat(name, value):
        calls.append(name)
        stalled.wait(5)            # the parent's store is busy

    downloader = make(set_stat=slow_set_stat, stats_interval=0.01)
    downloader.get(server.url("/ok/warm"), timeout=FAST)
    assert _wait(lambda: calls)
    started = time.monotonic()
    for i in range(10):
        assert downloader.get(server.url(f"/ok/slow{i}"), timeout=FAST).status_code == 200
    assert time.monotonic() - started < 3.0
    assert [t.name for t in threading.enumerate()].count("CurlStats") >= 1
    stalled.set()


def test_answered_requests_do_not_pile_up_deadlines(server, make, monkeypatch):
    monkeypatch.setattr(cd.InProcessDownloader, "DEADLINE_SLACK", 8)
    downloader = make()
    for i in range(40):
        downloader.get(server.url(f"/ok/d{i}"), timeout=FAST)
    with downloader._lock:
        assert len(downloader._deadlines) <= 8 + 4 + 2


def test_statistics_failures_never_reach_the_downloads(server, make):
    def broken(*_args):
        raise RuntimeError("stats store is gone")

    downloader = make(bump_many=broken, set_stat=broken, stats_interval=0.01)
    for i in range(3):
        assert downloader.get(server.url(f"/ok/x{i}"), timeout=FAST).status_code == 200
        time.sleep(0.03)


# ---------------------------------------------------------------------------
# Settings, levers, the parent
# ---------------------------------------------------------------------------

def _resolver(**overrides):
    values = {
        "provider_max_in_flight": 40,
        "provider_max_connections": 24,
        "provider_origin_initial_concurrency": 0,
        "provider_adaptive_concurrency": True,
        "provider_adaptive_controller_v2": False,
        "provider_origin_min_concurrency": 4,
        "provider_origin_max_concurrency": 0,
        "provider_origin_increase_step": 1,
        "provider_origin_success_threshold": 8,
        "provider_origin_decrease_factor": 0.5,
        "provider_origin_cooldown_seconds": 5.0,
        "provider_queue_timeout": 60.0,
    }
    values.update(overrides)
    return values.__getitem__


def test_settings_from_resolver_match_the_parent():
    settings = cd.settings_from_resolver(_resolver())
    assert settings["max_concurrency"] == 40
    assert settings["max_connections"] == 24
    assert settings["origin_initial_concurrency"] == 24     # 0: min(in flight, connections)
    assert settings["origin_max_concurrency"] is None       # 0: no separate ceiling
    limiter = cd._limiter_from(settings, hb.DEFAULT_HTTP2_STREAM_LIMIT)
    assert limiter.settings()["maximum"] == 40
    assert limiter.settings()["initial"] == 24
    assert limiter.settings()["http2_stream_limit"] == hb.DEFAULT_HTTP2_STREAM_LIMIT
    assert limiter.settings()["live_reserved_fraction"] == hb.DEFAULT_RESERVED_LIVE_FRACTION


def test_settings_from_environment():
    env = {cd.CONFIG_ENV_VAR: json.dumps({"max_concurrency": 77, "http_client": "auto",
                                          "origin_max_concurrency": None})}
    assert cd.settings_from_environment(env) == {"max_concurrency": 77}
    assert cd.settings_from_environment({cd.CONFIG_ENV_VAR: "not json"}) is None
    assert cd.settings_from_environment({}) is None


def test_create_downloader_prefers_the_parents_settings(server, monkeypatch):
    env = {cd.CONFIG_ENV_VAR: json.dumps({"max_concurrency": 33, "max_connections": 11})}
    downloader = cd.create_downloader(_resolver(), live_queue_timeout=12.0, environ=env)
    try:
        assert downloader._max_concurrency == 33
        assert downloader._max_connections == 11
        assert downloader.max_pending == 40                  # the worker's own budget
        assert downloader._live_queue_timeout == 12.0
        assert downloader.get(server.url("/ok/created"), timeout=FAST).status_code == 200
    finally:
        downloader.stop()


class _FakeLiveSettings:
    def __init__(self, published):
        self._published = published
        self.hooks = {}

    def on_change(self, name, hook):
        self.hooks.setdefault(name, []).append(hook)

    def published(self):
        return dict(self._published)


def test_live_levers_reach_the_downloader(server, make, monkeypatch):
    monkeypatch.setattr(cd, "_levers_installed", False)
    downloader = make(settings={"max_concurrency": 64})
    monkeypatch.setattr(cd, "_current", downloader)
    live = _FakeLiveSettings({"autoortho.provider_origin_max_concurrency": 5})
    cd.install_live_levers(live, _resolver(provider_max_in_flight=12), downloader)
    assert _wait(lambda: downloader.server_stats()["adaptive"]["maximum"] == 5)
    for hook in live.hooks["autoortho.provider_origin_max_concurrency"]:
        hook(0)                                         # 0: largest allowed
    assert _wait(lambda: downloader.server_stats()["adaptive"]["maximum"] == 12)
    for hook in live.hooks["limits.bytes_per_second"]:
        hook(1_000_000)
    assert _wait(lambda: downloader._bucket.rate == 1_000_000)
    cd.install_live_levers(live, _resolver(), downloader)   # hooks only once
    assert len(live.hooks["limits.bytes_per_second"]) == 1


def test_parent_handle_hands_settings_and_adds_up_worker_state():
    now = 1000.0
    rows = {
        f"{cd.SERVER_STATS_KEY}:1": {
            "ts": now - 1, "active_requests": 3, "backlog_depth": 2,
            "origins": {"https://a": {"limit": 8, "ceiling": 90, "active": 3,
                                      "http_version": "HTTP/2"}},
        },
        f"{cd.SERVER_STATS_KEY}:2": {
            "ts": now - 2, "active_requests": 1, "backlog_depth": 0,
            "origins": {"https://a": {"limit": 4, "ceiling": 90, "active": 1}},
        },
        f"{cd.SERVER_STATS_KEY}:3": {"ts": now - 60, "active_requests": 50},   # stale
        "bytes_dl": 5,
    }
    handle = cd.ParentHandle(
        {"max_concurrency": 32, "profile_environment": {"X": "1"}, "http_client": "auto"},
        read_items=rows.items,
        clock=lambda: now,
    )
    env = handle.client_environment()
    assert env[cd.ENV_VAR] == cd.IN_PROCESS
    assert json.loads(env[cd.CONFIG_ENV_VAR]) == {"max_concurrency": 32}
    assert handle.configure(origin_max_concurrency=4) is True
    stats = handle.server_stats(timeout=1.0)
    assert stats["workers"] == 2
    assert stats["active_requests"] == 4 and stats["backlog_depth"] == 2
    assert stats["origins"]["https://a"]["active"] == 4
    assert stats["origins"]["https://a"]["limit"] == 12
    assert stats["origins"]["https://a"]["http_version"] == "HTTP/2"
    assert handle.pids == [] and handle.pid is None
    handle.stop()


def _parent_mount(autoortho_mod):
    mount = autoortho_mod.AOMount.__new__(autoortho_mod.AOMount)
    mount.cfg = SimpleNamespace(
        autoortho=SimpleNamespace(
            http2_enabled=True,
            provider_broker_processes=1,
            max_concurrent_downloads=32,
            http2_max_connections=8,
        )
    )
    mount._download_broker = None
    mount._download_broker_env = {}
    return mount


def _fake_broker_class(created):
    class FakeBroker:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            created.append(self)

        def start(self):
            return None

        def client_environment(self):
            return {"AO_HTTP2_BROKER_ADDR": "tcp://127.0.0.1:1234",
                    "AO_HTTP2_BROKER_TOKEN": "token"}

        def stop(self):
            return None

    return FakeBroker


def test_parent_starts_no_broker_when_selected(monkeypatch):
    import importlib

    autoortho_mod = importlib.import_module("autoortho")
    monkeypatch.setenv("AO_DOWNLOADER", "in_process")
    monkeypatch.delenv("AO_DOWNLOADER_CONFIG", raising=False)
    monkeypatch.delenv("AO_HTTP2_BROKER_ADDR", raising=False)
    created = []
    monkeypatch.setattr(autoortho_mod, "HTTP2Broker", _fake_broker_class(created))
    mount = _parent_mount(autoortho_mod)
    mount.start_download_broker()
    assert created == []
    assert type(mount._download_broker).__name__ == "ParentHandle"
    env = mount._download_broker_env
    assert env["AO_DOWNLOADER"] == "in_process"
    settings = json.loads(env["AO_DOWNLOADER_CONFIG"])
    assert settings["max_concurrency"] == 32
    assert settings["max_response_bytes"] == 8 * 1024 * 1024
    assert "AO_HTTP2_BROKER_ADDR" not in os.environ
    mount.stop_download_broker()


def test_parent_starts_the_broker_by_default(monkeypatch):
    import importlib

    autoortho_mod = importlib.import_module("autoortho")
    monkeypatch.delenv("AO_DOWNLOADER", raising=False)
    monkeypatch.delenv("AO_HTTP2_BROKER_ADDR", raising=False)
    monkeypatch.delenv("AO_HTTP2_BROKER_TOKEN", raising=False)
    created = []
    monkeypatch.setattr(autoortho_mod, "HTTP2Broker", _fake_broker_class(created))
    mount = _parent_mount(autoortho_mod)
    mount.start_download_broker()
    assert len(created) == 1
    assert "AO_DOWNLOADER_CONFIG" not in mount._download_broker_env
    mount.stop_download_broker()


# ---------------------------------------------------------------------------
# getortho: the switch and the completion path, unchanged
# ---------------------------------------------------------------------------

@pytest.fixture
def getortho_mod(monkeypatch):
    import getortho

    monkeypatch.setattr(getortho, "_http2_client", None, raising=False)
    monkeypatch.setattr(getortho, "_http2_client_failed", False, raising=False)
    monkeypatch.setattr(getortho, "tile_completion_tracker", None, raising=False)
    yield getortho
    getortho._close_http2_client()


def test_getortho_imports_nothing_when_off(getortho_mod, monkeypatch):
    monkeypatch.delenv("AO_DOWNLOADER", raising=False)
    monkeypatch.delenv("AO_HTTP2_BROKER_ADDR", raising=False)
    monkeypatch.delenv("AO_HTTP2_BROKER_TOKEN", raising=False)
    saved = {name: sys.modules.pop(name) for name in list(sys.modules)
             if name.endswith("curl_downloader")}
    try:
        assert getortho_mod._get_http2_client() is None
        assert getortho_mod._broker_env_configured() is False
        assert not [name for name in sys.modules if name.endswith("curl_downloader")]
    finally:
        sys.modules.update(saved)


def test_getortho_selects_the_downloader(getortho_mod, monkeypatch):
    monkeypatch.setenv("AO_DOWNLOADER", "in_process")
    monkeypatch.delenv("AO_DOWNLOADER_CONFIG", raising=False)
    assert getortho_mod._broker_env_configured() is True
    client = getortho_mod._get_http2_client()
    assert type(client).__name__ == "InProcessDownloader"
    assert getortho_mod._get_http2_client() is client
    assert client._thread.name == "CurlPoll"
    # A dead client is replaced on the next request, as a broker client is.
    getortho_mod._reset_http2_client(client)
    replacement = getortho_mod._get_http2_client()
    assert replacement is not client
    assert client._thread is None or not client._thread.is_alive()


def _local_tiles(getortho_mod, monkeypatch, server, route):
    def build(chunk, idx):
        return server.url(route(chunk)), {"X-Tile": "1"}, "local", 0

    monkeypatch.setattr(getortho_mod.Chunk, "_build_tile_url", build)


def test_getortho_completion_path_unchanged(getortho_mod, monkeypatch, server, tmp_path):
    monkeypatch.setenv("AO_DOWNLOADER", "in_process")
    monkeypatch.delenv("AO_DOWNLOADER_CONFIG", raising=False)
    _local_tiles(getortho_mod, monkeypatch, server,
                 lambda chunk: f"/ok/{chunk.col}_{chunk.row}" if chunk.row < 50
                 else "/status/404")
    getter = getortho_mod.ChunkGetter(3)
    assert getter._async_stage is not None
    try:
        good = [getortho_mod.Chunk(i, 7, "BI", 13, priority=0, cache_dir=str(tmp_path))
                for i in range(40)]
        bad = [getortho_mod.Chunk(i, 77, "BI", 13, priority=0, cache_dir=str(tmp_path))
               for i in range(4)]
        for chunk in good + bad:
            assert getter.submit(chunk) is True
        for chunk in good + bad:
            assert chunk.ready.wait(timeout=30), f"{chunk} never ready"
        for chunk in good:
            assert chunk.data == JPEG + f"/ok/{chunk.col}_7".encode()
            assert chunk.permanent_failure is False
        for chunk in bad:
            assert chunk.permanent_failure is True
            assert chunk.failure_reason == "404"
        assert _wait(lambda: getter._async_stage.outstanding() == 0)
        client = getortho_mod._get_http2_client()
        assert type(client).__name__ == "InProcessDownloader"
        assert client.stats()["completed"] == 44
        assert server.request_headers["/ok/0_7"]["x-tile"] == "1"
    finally:
        getter.stop()


def test_getortho_cancel_reaches_the_downloader(getortho_mod, monkeypatch, server, tmp_path):
    monkeypatch.setenv("AO_DOWNLOADER", "in_process")
    monkeypatch.delenv("AO_DOWNLOADER_CONFIG", raising=False)
    _local_tiles(getortho_mod, monkeypatch, server, lambda chunk: "/hold/tile")
    getter = getortho_mod.ChunkGetter(2)
    try:
        chunk = getortho_mod.Chunk(900, 2, "BI", 13, priority=0, cache_dir=str(tmp_path))
        assert getter.submit(chunk) is True
        assert _wait(lambda: bool(chunk._broker_request_id))
        assert server.wait_seen("/hold/tile")
        chunk.cancel()
        assert chunk.ready.wait(timeout=10)
        assert _wait(lambda: getter._async_stage.outstanding() == 0)
        assert chunk.cancelled is True and chunk.in_flight is False
        client = getortho_mod._get_http2_client()
        assert _wait(lambda: client.server_stats()["active_requests"] == 0)
        assert client.stats()["cancelled"] == 1
    finally:
        server.release("tile")
        getter.stop()


def test_getortho_blocking_get_uses_the_downloader(getortho_mod, monkeypatch, server):
    monkeypatch.setenv("AO_DOWNLOADER", "in_process")
    monkeypatch.delenv("AO_DOWNLOADER_CONFIG", raising=False)
    chunk = SimpleNamespace(priority=0, tile_id="t", maptype="BI", zoom=13, attempt=1,
                            prefetch=False, _broker_request_id=None)
    response = getortho_mod._profiled_http_get(
        None, server.url("/ok/blocking"), {}, (5, 10), chunk
    )
    assert response.status_code == 200
    assert response.content == JPEG + b"/ok/blocking"
    assert chunk._broker_request_id is None
