"""In-process downloader: one thread drives a libcurl multi handle.

A bench A/B for the CPU row of ``docs/developer/orthostreamxp-gap-plan.md``,
off by default. It is selected only by the environment variable
``AO_DOWNLOADER=in_process``:

* the parent reads it in ``AOMount.start_download_broker`` and starts no
  broker process; it hands the workers the settings it would have given the
  brokers (``AO_DOWNLOADER_CONFIG``) and keeps a :class:`ParentHandle` where
  the broker group was, so the governor still sees the download counters;
* each mount worker reads it in ``getortho._get_http2_client`` and downloads
  on its own ``CurlPoll`` thread instead of asking a broker over ZeroMQ.

Nothing here is imported when the variable is not set, and ``curl_cffi`` is
imported only when a downloader starts.

:class:`InProcessDownloader` implements the part of the broker client API
that getortho uses (``submit_async``, ``get``, ``cancel``, ``reprioritize``,
``pending_count``, ``stats``, ``max_pending``, ``reserved_live_slots``,
``configure``, ``server_stats`` and ``stop``) with the brokers' behaviour:

* the same curl session settings as the brokers' ``AsyncSession``: browser
  impersonation (``chrome``), redirects (8), Accept-Encoding, the cookie
  engine, the certifi CA bundle, the request headers plus ``Expect:``, the
  timeouts (connect, and connect plus read in all) and HTTP/2 multiplexing,
  libcurl's default as in the brokers;
* the same futures, responses and errors (``BrokerFuture``,
  ``BrokerResponse``, ``BrokerTimeoutError`` and the rest from
  ``http2_broker``), so getortho's completion path runs unchanged;
* the same client budget (``max_pending`` with live-reserved slots), queue
  timeouts (a live and a background one), request coalescing, priorities,
  re-prioritisation and cancellation;
* the same adaptive per-origin limiter (``http2_broker``'s controllers, with
  the HTTP/2 stream cap and the live-reserved share), fed the same outcomes,
  and the same total concurrency (``max_concurrency``);
* the same response size cap, enforced by libcurl (Content-Length) and by the
  body writer;
* the same profile stages (``broker.queue_wait``,
  ``broker.time_to_first_byte``, ``broker.body_read``,
  ``broker.http_request``, the limiter's own), plus ``downloader_*``
  counters and the CPU time of the ``CurlPoll`` thread per image.

Threading: callers only touch the client state under ``_lock`` and append
operations to an inbox; the ``CurlPoll`` thread owns the multi handle, the
easy handles, the queue, the origin backlogs and the limiter, exactly as the
broker's event loop owns them. Future callbacks run on ``CurlPoll`` (or on the
caller's thread for ``cancel``), as they ran on the broker client's
dispatcher thread: they must stay short.

Where it differs from the brokers (reported in the bench notes):

* cookies persist per curl handle, not per session (tile providers set none
  that matter, and a shared cookie store would cost a Python lock callback on
  every request);
* the bandwidth limit pauses transfers whose body would overdraw the shared
  byte bucket (``CURL_WRITEFUNC_PAUSE``), where the brokers sleep between body
  chunks; both hold the bytes back through TCP or HTTP/2 flow control;
* one downloader per worker process, where the brokers were shared by all
  workers (the bench runs one shared worker).
"""

from __future__ import annotations

import collections
import heapq
import itertools
import json
import logging
import os
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

try:
    from autoortho import http2_broker as _hb
except ImportError:
    import http2_broker as _hb

log = logging.getLogger(__name__)

BrokerFuture = _hb.BrokerFuture
BrokerResponse = _hb.BrokerResponse
RequestTimeout = _hb.RequestTimeout
BrokerError = _hb.BrokerError
BrokerStartupError = _hb.BrokerStartupError
BrokerShutdownError = _hb.BrokerShutdownError
BrokerCancelledError = _hb.BrokerCancelledError
BrokerCapacityError = _hb.BrokerCapacityError
BrokerProtocolError = _hb.BrokerProtocolError
BrokerTimeoutError = _hb.BrokerTimeoutError
BrokerQueueTimeoutError = _hb.BrokerQueueTimeoutError
BrokerTransportError = _hb.BrokerTransportError
ResponseTooLargeError = _hb.ResponseTooLargeError

__all__ = [
    "ENV_VAR",
    "CONFIG_ENV_VAR",
    "IN_PROCESS",
    "selected",
    "InProcessDownloader",
    "ParentHandle",
    "create_downloader",
    "settings_from_resolver",
    "settings_from_environment",
]

# ---------------------------------------------------------------------------
# Switch and defaults
# ---------------------------------------------------------------------------

#: The only switch: ``AO_DOWNLOADER=in_process``. Unset (the default), the
#: broker processes download as before.
ENV_VAR = "AO_DOWNLOADER"
IN_PROCESS = "in_process"
#: The broker settings the parent worked out, as JSON, for the workers.
CONFIG_ENV_VAR = "AO_DOWNLOADER_CONFIG"

#: The parent gives the brokers this response cap (AOMount).
DEFAULT_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
#: Longest wait in ``curl_multi_poll`` with nothing to do. libcurl shortens it
#: for its own timers, a submission wakes it at once.
POLL_MS = 100
#: How often the poll thread flushes its counters and publishes its state.
STATS_INTERVAL_S = 1.0
#: Published worker state older than this is ignored by the parent.
PUBLISHED_MAX_AGE_S = 10.0
#: Per-worker state key in the shared stats store (``<prefix>:<pid>``).
SERVER_STATS_KEY = "downloader_server_stats"
#: Gauge: CPU time of the CurlPoll thread per finished transfer, in µs.
CPU_PER_IMAGE_KEY = "downloader_cpu_us_per_image"

# The brokers' AsyncSession.request defaults (curl_cffi.requests).
_ACCEPT_ENCODING = b"gzip, deflate, br"
_MAX_REDIRECTS = 8

# libcurl constants.
_CURLMSG_DONE = 1
_CURLE_OK = 0
_CURLE_WRITE_ERROR = 23
_CURLE_OPERATION_TIMEDOUT = 28
_CURLE_FILESIZE_EXCEEDED = 63
_CURLPIPE_MULTIPLEX = 2
_CURLPAUSE_CONT = 0
_CURL_WRITEFUNC_PAUSE = 0x10000001
_CURL_WRITEFUNC_ERROR = 0xFFFFFFFF

_LIVE_THRESHOLD = _hb.DEFAULT_LIVE_PRIORITY_THRESHOLD

#: broker kwargs (AOMount.start_download_broker) the workers need.
SETTINGS_KEYS = (
    "max_concurrency",
    "max_connections",
    "max_pending",
    "max_response_bytes",
    "adaptive_concurrency",
    "adaptive_controller_v2",
    "origin_initial_concurrency",
    "origin_min_concurrency",
    "origin_max_concurrency",
    "origin_increase_step",
    "origin_success_threshold",
    "origin_decrease_factor",
    "origin_cooldown_seconds",
    "queue_timeout",
    "max_bytes_per_second",
)


def selected(environ=None) -> bool:
    """True when ``AO_DOWNLOADER=in_process`` (the bench A/B) is set."""
    environ = os.environ if environ is None else environ
    return str(environ.get(ENV_VAR, "") or "").strip().lower() == IN_PROCESS


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _settings_subset(settings) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in SETTINGS_KEYS:
        value = (settings or {}).get(key)
        if value is None:
            continue
        if isinstance(value, bool) or isinstance(value, (int, float)):
            out[key] = value
        else:
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                continue
    return out


def settings_from_resolver(resolve: Callable[[str], Any]) -> Dict[str, Any]:
    """The broker settings, worked out as ``AOMount.start_download_broker`` does.

    Used by a worker that was not handed the parent's (``AO_DOWNLOADER_CONFIG``).
    The bandwidth limit then comes from the live lever only.
    """
    max_in_flight = int(resolve("provider_max_in_flight"))
    max_connections = min(max_in_flight, int(resolve("provider_max_connections")))
    origin_initial = int(resolve("provider_origin_initial_concurrency"))
    if origin_initial <= 0:
        origin_initial = min(max_in_flight, max_connections)
    return {
        "max_concurrency": max_in_flight,
        "max_connections": max_connections,
        "max_pending": max_in_flight,
        "max_response_bytes": DEFAULT_MAX_RESPONSE_BYTES,
        "adaptive_concurrency": bool(resolve("provider_adaptive_concurrency")),
        "adaptive_controller_v2": bool(resolve("provider_adaptive_controller_v2")),
        "origin_initial_concurrency": origin_initial,
        "origin_min_concurrency": int(resolve("provider_origin_min_concurrency")),
        "origin_max_concurrency": int(resolve("provider_origin_max_concurrency") or 0) or None,
        "origin_increase_step": int(resolve("provider_origin_increase_step")),
        "origin_success_threshold": int(resolve("provider_origin_success_threshold")),
        "origin_decrease_factor": float(resolve("provider_origin_decrease_factor")),
        "origin_cooldown_seconds": float(resolve("provider_origin_cooldown_seconds")),
        "queue_timeout": float(resolve("provider_queue_timeout")),
        "max_bytes_per_second": 0.0,
    }


def settings_from_environment(environ=None) -> Optional[Dict[str, Any]]:
    """The parent's broker settings from ``AO_DOWNLOADER_CONFIG``, else None."""
    environ = os.environ if environ is None else environ
    text = environ.get(CONFIG_ENV_VAR)
    if not text:
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        log.warning("Ignoring an unreadable %s", CONFIG_ENV_VAR)
        return None
    if not isinstance(data, dict):
        return None
    settings = _settings_subset(data)
    return settings or None


def _limiter_from(settings: Dict[str, Any], http2_stream_limit: Optional[int]):
    """The broker's per-origin limiter for these settings.

    The same steps as ``HTTP2Broker.__init__`` (the adaptive config) and
    ``_BrokerCore.__init__`` (the limiter) with no injected transport.
    """
    max_concurrency = max(1, int(settings.get("max_concurrency", _hb.DEFAULT_MAX_CONCURRENCY)))
    max_connections = max(1, int(settings.get("max_connections", _hb.DEFAULT_MAX_CONNECTIONS)))
    origin_initial = int(settings.get(
        "origin_initial_concurrency", _hb.DEFAULT_ORIGIN_INITIAL_CONCURRENCY
    ))
    origin_max = settings.get("origin_max_concurrency")
    adaptive = _hb._adaptive_config(
        enabled=bool(settings.get("adaptive_concurrency", _hb.DEFAULT_ADAPTIVE_CONCURRENCY)),
        initial=min(
            max_connections,
            origin_initial if origin_initial > 0 else max_connections,
        ),
        minimum=int(settings.get("origin_min_concurrency", _hb.DEFAULT_ORIGIN_MIN_CONCURRENCY)),
        maximum=int(origin_max) if origin_max else None,
        step=int(settings.get("origin_increase_step", _hb.DEFAULT_ORIGIN_INCREASE_STEP)),
        success_threshold=int(settings.get(
            "origin_success_threshold", _hb.DEFAULT_ORIGIN_SUCCESS_THRESHOLD
        )),
        decrease_factor=float(settings.get(
            "origin_decrease_factor", _hb.DEFAULT_ORIGIN_DECREASE_FACTOR
        )),
        cooldown=float(settings.get(
            "origin_cooldown_seconds", _hb.DEFAULT_ORIGIN_COOLDOWN_SECONDS
        )),
        windowed=bool(settings.get("adaptive_controller_v2", False)),
    )
    adaptive.setdefault("maximum", max_concurrency)
    adaptive.setdefault("connection_limit", max_connections)
    if http2_stream_limit:
        adaptive.setdefault("http2_stream_limit", int(http2_stream_limit))
    adaptive.setdefault("live_reserved_fraction", _hb.DEFAULT_RESERVED_LIVE_FRACTION)
    adaptive["maximum"] = min(max_concurrency, max(1, int(adaptive["maximum"])))
    windowed = bool(adaptive.pop("windowed", False))
    controller = (
        _hb._WindowedAdaptiveConcurrencyController
        if windowed
        else _hb._AdaptiveConcurrencyController
    )
    return controller(**adaptive)


# ---------------------------------------------------------------------------
# Small pieces owned by the poll thread
# ---------------------------------------------------------------------------

class _ByteBucket:
    """The brokers' download-rate bucket, for a thread instead of a loop.

    A rate of 0 is no limit. Holds at most a quarter second of bytes (at
    least 64 KiB); a transfer whose next body chunk finds it empty is paused
    until it refills.
    """

    __slots__ = ("rate", "capacity", "tokens", "_stamp", "_clock")

    def __init__(self, rate: float = 0.0, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._stamp = clock()
        self.rate = 0.0
        self.capacity = 64 * 1024.0
        self.tokens = self.capacity
        self.set_rate(rate)

    def set_rate(self, rate: float) -> None:
        self._refill()
        self.rate = max(0.0, float(rate or 0.0))
        self.capacity = max(64 * 1024.0, self.rate * 0.25)
        self.tokens = min(self.tokens, self.capacity)

    def _refill(self) -> None:
        now = self._clock()
        if self.rate > 0:
            self.tokens = min(self.capacity, self.tokens + (now - self._stamp) * self.rate)
        self._stamp = now

    def take(self, size: int) -> bool:
        """Debit ``size`` bytes; False (debit nothing) when the bucket is empty."""
        if self.rate <= 0:
            return True
        self._refill()
        if self.tokens <= 0:
            return False
        self.tokens -= size
        return True

    def ready(self) -> bool:
        if self.rate <= 0:
            return True
        self._refill()
        return self.tokens > 0

    def wait_seconds(self) -> float:
        if self.rate <= 0:
            return 0.0
        self._refill()
        return 0.0 if self.tokens > 0 else (-self.tokens + 1.0) / self.rate


class _Body:
    """The body writer: the size cap and the rate bucket, per chunk."""

    __slots__ = ("parts", "size", "limit", "too_large", "bucket", "paused", "ptr")

    def __init__(self, limit: int, bucket: _ByteBucket, paused: set, ptr):
        self.parts: List[bytes] = []
        self.size = 0
        self.limit = int(limit)
        self.too_large = False
        self.bucket = bucket
        self.paused = paused
        self.ptr = ptr

    def write(self, data: bytes) -> int:
        size = len(data)
        bucket = self.bucket
        if bucket.rate > 0 and not bucket.take(size):
            # libcurl keeps this chunk and hands it over again on unpause.
            self.paused.add(self.ptr)
            return _CURL_WRITEFUNC_PAUSE
        total = self.size + size
        if total > self.limit:
            self.too_large = True
            return _CURL_WRITEFUNC_ERROR
        self.size = total
        self.parts.append(data)
        return size

    def value(self) -> bytes:
        parts = self.parts
        if not parts:
            return b""
        if len(parts) == 1:
            return parts[0]
        return b"".join(parts)


class _Head:
    """Collects the response header lines (every hop of a redirect)."""

    __slots__ = ("lines",)

    def __init__(self):
        self.lines: List[bytes] = []

    def write(self, data: bytes) -> None:
        self.lines.append(data)


def _parse_headers(lines) -> Dict[str, str]:
    """Header names lower-cased, as the brokers return them; the last hop only."""
    headers: Dict[str, str] = {}
    for raw in lines:
        line = raw.rstrip(b"\r\n")
        if not line:
            continue
        if line.startswith(b"HTTP/"):
            headers = {}
            continue
        if line[:1] in (b" ", b"\t"):
            continue
        name, sep, value = line.partition(b":")
        if not sep:
            continue
        headers[name.strip().decode("latin-1").lower()] = value.strip().decode("latin-1")
    return headers


def _header_lines(headers: Dict[str, str]) -> List[bytes]:
    """Request header lines as curl_cffi writes them, plus ``Expect:``."""
    lines = []
    for name, value in headers.items():
        if value == "":
            lines.append(f"{name};".encode("latin-1", "replace"))
        else:
            lines.append(f"{name}: {value}".encode("latin-1", "replace"))
    lines.append(b"Expect:")
    return lines


class _Handle:
    """One reusable curl easy handle."""

    __slots__ = ("curl", "ptr")

    def __init__(self, curl):
        self.curl = curl
        self.ptr = curl._curl


class _Entry:
    """One outbound request, shared by every caller that asked for it."""

    __slots__ = (
        "key", "url", "url_bytes", "header_lines", "priority", "timeout",
        "origin", "seq", "revision", "waiters", "started", "parked",
        "cancelled", "queued_at", "started_at", "handle", "body", "head",
    )

    def __init__(self, key, url, url_bytes, header_lines, priority, timeout, origin, seq):
        self.key = key
        self.url = url
        self.url_bytes = url_bytes
        self.header_lines = header_lines
        self.priority = int(priority)
        self.timeout = timeout
        self.origin = origin
        self.seq = seq
        self.revision = 0
        self.waiters: Dict[str, BrokerFuture] = {}
        self.started = False
        self.parked = False
        self.cancelled = False
        self.queued_at = time.monotonic()
        self.started_at = 0.0
        self.handle: Optional[_Handle] = None
        self.body: Optional[_Body] = None
        self.head: Optional[_Head] = None

    @property
    def live(self) -> bool:
        return self.priority < _LIVE_THRESHOLD


class _StatsOutbox:
    """Hands the counters to a ``CurlStats`` thread.

    In a mount worker every statistics call is a round trip to the parent's
    store behind a shared lock; made on the poll thread, a slow store would
    hold up every download. Counters add up while the helper is busy, gauges
    keep their latest value. Nothing is started without a sink.
    """

    def __init__(self, bump_many=None, set_stat=None):
        self._bump_many = bump_many
        self._set_stat = set_stat
        self._lock = threading.Lock()
        self._counts: collections.Counter = collections.Counter()
        self._gauges: Dict[str, Any] = {}
        self._event = threading.Event()
        self._closing = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._bump_many is None and self._set_stat is None:
            return
        self._thread = threading.Thread(target=self._run, name="CurlStats", daemon=True)
        self._thread.start()

    def put(self, counts: Dict[str, int], gauges: Dict[str, Any]) -> None:
        if self._thread is None:
            return
        with self._lock:
            self._counts.update(counts)
            self._gauges.update(gauges)
        self._event.set()

    def close(self) -> None:
        """Flush what is queued, then end the helper (from any thread)."""
        self._closing = True
        self._event.set()

    def join(self, timeout: float) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _run(self) -> None:
        while True:
            self._event.wait()
            self._event.clear()
            closing = self._closing
            self._flush()
            if closing:
                return

    def _flush(self) -> None:
        with self._lock:
            counts, self._counts = self._counts, collections.Counter()
            gauges, self._gauges = self._gauges, {}
        if counts and self._bump_many is not None:
            try:
                self._bump_many(dict(counts))
            except Exception:
                log.debug("Downloader counters failed", exc_info=True)
        if self._set_stat is not None:
            for name, value in gauges.items():
                try:
                    self._set_stat(name, value)
                except Exception:
                    log.debug("Downloader gauge %s failed", name, exc_info=True)


_OP_REQUEST = 1
_OP_CANCEL = 2
_OP_REPRIORITIZE = 3
_OP_CONFIG = 4
_OP_STATS = 5


class _Reply:
    __slots__ = ("event", "value")

    def __init__(self):
        self.event = threading.Event()
        self.value: Any = None


# ---------------------------------------------------------------------------
# The downloader
# ---------------------------------------------------------------------------

class InProcessDownloader:
    """Downloads on one ``CurlPoll`` thread; see the module docstring."""

    #: Stale deadlines (of answered requests) kept before the heap is rebuilt.
    DEADLINE_SLACK = 1024

    def __init__(
        self,
        *,
        max_pending: int = _hb.DEFAULT_MAX_PENDING,
        reserved_live_slots: Optional[int] = None,
        live_priority_threshold: int = _hb.DEFAULT_LIVE_PRIORITY_THRESHOLD,
        queue_timeout: float = 60.0,
        live_queue_timeout: Optional[float] = None,
        settings: Optional[Dict[str, Any]] = None,
        impersonate: str = _hb.CURL_IMPERSONATE,
        http2_stream_limit: Optional[int] = _hb.DEFAULT_HTTP2_STREAM_LIMIT,
        bump_many: Optional[Callable[[Dict[str, int]], Any]] = None,
        set_stat: Optional[Callable[[str, Any], Any]] = None,
        stats_interval: float = STATS_INTERVAL_S,
    ):
        settings = dict(settings or {})
        self._settings = settings
        # -- client side (as _ClientDispatcher / HTTP2Broker.connect) --------
        self._max_pending = max(1, min(_hb.MAX_PENDING_LIMIT, int(max_pending)))
        if reserved_live_slots is None:
            reserved_live_slots = int(round(self._max_pending * _hb.DEFAULT_RESERVED_LIVE_FRACTION))
        self._reserved_live_slots = max(0, min(self._max_pending - 1, int(reserved_live_slots)))
        self._live_priority_threshold = int(live_priority_threshold)
        self._queue_timeout = max(0.1, min(600.0, float(queue_timeout)))
        self._live_queue_timeout = (
            self._queue_timeout
            if live_queue_timeout is None
            else max(0.1, min(self._queue_timeout, float(live_queue_timeout)))
        )
        self._lock = threading.Lock()
        self._pending: Dict[str, BrokerFuture] = {}
        self._deadlines: List = []
        self._inbox: collections.deque = collections.deque()
        self._wake_pending = False
        self._started = False
        self._stopping = False
        self._failure: Optional[BaseException] = None
        self._stats = {
            "submitted": 0,
            "completed": 0,
            "failed": 0,
            "timed_out": 0,
            "cancelled": 0,
            "rejected_capacity": 0,
            "rejected_capacity_live": 0,
            "peak_pending": 0,
            "started": 0,
        }
        # -- server side (as _BrokerCore), owned by the poll thread ----------
        self._max_concurrency = max(1, int(settings.get(
            "max_concurrency", _hb.DEFAULT_MAX_CONCURRENCY
        )))
        self._max_connections = max(1, int(settings.get(
            "max_connections", _hb.DEFAULT_MAX_CONNECTIONS
        )))
        self._max_response_bytes = max(1, int(settings.get(
            "max_response_bytes", DEFAULT_MAX_RESPONSE_BYTES
        )))
        self._limiter = _limiter_from(settings, http2_stream_limit)
        self._bucket = _ByteBucket(float(settings.get("max_bytes_per_second", 0) or 0))
        self._impersonate = str(impersonate or _hb.CURL_IMPERSONATE)
        self._seq = itertools.count()
        self._entries: Dict[tuple, _Entry] = {}
        self._by_rid: Dict[str, _Entry] = {}
        self._heap: List = []
        self._queued: set = set()
        self._backlog: Dict[str, List] = {}
        self._active: Dict[Any, _Entry] = {}
        self._paused: set = set()
        self._free: List[_Handle] = []
        self._all_handles: List[_Handle] = []
        # -- metrics ---------------------------------------------------------
        self._outbox = _StatsOutbox(bump_many, set_stat)
        self._stats_interval = max(0.01, float(stats_interval))
        self._stats_key = f"{SERVER_STATS_KEY}:{os.getpid()}"
        self._counts: collections.Counter = collections.Counter()
        self._total_cpu_us = 0
        self._total_images = 0
        self._cpu_mark = 0.0
        self._next_publish = 0.0
        # -- curl ------------------------------------------------------------
        self._curl_mod = None
        self._ffi = None
        self._lib = None
        self._multi = None
        self._wake_lock = threading.Lock()
        self._multi_alive = False
        self._requote = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @classmethod
    def from_settings(cls, settings: Dict[str, Any], **kwargs) -> "InProcessDownloader":
        """A downloader for the broker settings of ``AOMount.start_download_broker``."""
        kwargs.setdefault("max_pending", int(settings.get("max_pending", _hb.DEFAULT_MAX_PENDING)))
        kwargs.setdefault("queue_timeout", float(settings.get("queue_timeout", 60.0)))
        return cls(settings=settings, **kwargs)

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self._started:
            return
        try:
            import curl_cffi
            from curl_cffi import ffi, lib
            from curl_cffi.requests.utils import requote_uri
        except Exception as exc:
            raise _hb.BrokerUnavailableError(
                f"the in-process downloader needs curl_cffi: {exc}"
            ) from exc
        self._curl_mod = curl_cffi
        self._ffi = ffi
        self._lib = lib
        self._requote = requote_uri
        try:
            from curl_cffi.requests.impersonate import resolve_latest_browser_type
            self._impersonate = resolve_latest_browser_type(self._impersonate)
        except Exception:
            pass
        multi = lib.curl_multi_init()
        if not multi:
            raise BrokerStartupError("curl_multi_init failed")
        # HTTP/2 multiplexing: libcurl's default, as in the brokers'
        # AsyncSession; set so that a different default cannot change it.
        lib.curl_multi_setopt(
            multi,
            int(curl_cffi.CurlMOpt.PIPELINING),
            ffi.new("long*", _CURLPIPE_MULTIPLEX),
        )
        self._multi = multi
        self._multi_alive = True
        try:
            # Fails fast (and on the caller's thread) when the impersonation
            # target or the CA bundle is not usable.
            self._free.append(self._new_handle())
        except Exception as exc:
            self._cleanup_curl()
            raise BrokerStartupError(f"could not set up a curl handle: {exc}") from exc
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="CurlPoll", daemon=True)
        with self._lock:
            self._started = True
            self._stopping = False
            self._failure = None
        self._outbox.start()
        self._thread.start()
        _set_current(self)

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            if not self._started:
                return
            self._stopping = True
        self._stop_event.set()
        self._wake(force=True)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=timeout)
            if thread.is_alive():  # pragma: no cover - pathological
                log.warning("CurlPoll did not stop within %.1fs", timeout)
        self._drain_pending(BrokerShutdownError("downloader is shutting down"))
        self._outbox.join(timeout=1.0)
        _forget_current(self)

    def __enter__(self) -> "InProcessDownloader":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    # -- properties as the broker client --------------------------------------

    @property
    def pid(self) -> Optional[int]:
        return None

    @property
    def max_pending(self) -> int:
        return self._max_pending

    @property
    def reserved_live_slots(self) -> int:
        return self._reserved_live_slots

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def stats(self) -> Dict[str, int]:
        """The client counters ``_ClientDispatcher.stats`` returns."""
        with self._lock:
            snapshot = dict(self._stats)
            snapshot["pending"] = len(self._pending)
            snapshot["pending_live"] = sum(
                1 for fut in self._pending.values() if fut.reserved_live
            )
            snapshot["max_pending"] = self._max_pending
            snapshot["reserved_live_slots"] = self._reserved_live_slots
        snapshot["pending_background"] = snapshot["pending"] - snapshot["pending_live"]
        return snapshot

    def _running_locked(self) -> bool:
        return self._started and not self._stopping and self._failure is None

    def _queue_timeout_for(self, priority) -> float:
        if int(priority) < self._live_priority_threshold:
            return self._live_queue_timeout
        return self._queue_timeout

    # -- requests -----------------------------------------------------------

    def submit_async(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        *,
        priority: int = _hb.DEFAULT_PRIORITY,
        timeout: Optional[RequestTimeout] = None,
        request_id: Optional[str] = None,
    ) -> BrokerFuture:
        """Queue a GET and return its future (``HTTP2Broker.submit_async``)."""
        req_timeout = timeout or RequestTimeout()
        rid = request_id or uuid.uuid4().hex
        priority = int(priority)
        reserved_live = priority < self._live_priority_threshold
        future = BrokerFuture(
            rid,
            priority=priority,
            reserved_live=reserved_live,
            deadline=time.monotonic() + self._queue_timeout_for(priority),
            network_timeout=req_timeout.total_seconds(),
        )
        # The brokers' server turns every header into strings.
        clean_headers = {str(k): str(v) for k, v in dict(headers or {}).items()}
        with self._lock:
            if self._failure is not None:
                raise BrokerShutdownError(f"downloader failed: {self._failure}")
            if not self._started or self._stopping:
                raise BrokerShutdownError("downloader is not running")
            limit = self._max_pending
            if not reserved_live:
                limit -= self._reserved_live_slots
            if len(self._pending) >= limit:
                self._stats["rejected_capacity"] += 1
                if reserved_live:
                    self._stats["rejected_capacity_live"] += 1
                raise BrokerCapacityError(
                    f"downloader has {len(self._pending)} pending requests; "
                    f"limit for this priority is {limit}"
                )
            if rid in self._pending:
                raise BrokerProtocolError(f"duplicate in-flight request id {rid!r}")
            self._pending[rid] = future
            heapq.heappush(self._deadlines, (future.deadline, rid))
            if len(self._deadlines) > self.DEADLINE_SLACK + 4 * len(self._pending):
                self._compact_deadlines_locked()
            self._inbox.append(
                (_OP_REQUEST, rid, str(url), clean_headers, priority, req_timeout, future)
            )
            self._stats["submitted"] += 1
            if len(self._pending) > self._stats["peak_pending"]:
                self._stats["peak_pending"] = len(self._pending)
            wake = not self._wake_pending
            self._wake_pending = True
        if wake:
            self._wake()
        return future

    def get(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        *,
        priority: int = _hb.DEFAULT_PRIORITY,
        timeout: Optional[RequestTimeout] = None,
        request_id: Optional[str] = None,
    ) -> BrokerResponse:
        """Fetch ``url`` and block until it is answered (``HTTP2Broker.get``)."""
        req_timeout = timeout or RequestTimeout()
        future = self.submit_async(
            url, headers, priority=priority, timeout=req_timeout, request_id=request_id
        )
        wait_seconds = (
            self._queue_timeout_for(priority)
            + req_timeout.total_seconds()
            + _hb.CLIENT_TIMEOUT_GRACE_SECONDS
            + 1.0
        )
        try:
            return future.result(timeout=wait_seconds)
        except BrokerTimeoutError:
            self.cancel(future.request_id)
            raise

    def cancel(self, request_id: str) -> bool:
        """Settle ``request_id`` as cancelled and drop its work (best effort)."""
        if not request_id:
            return False
        wake = False
        with self._lock:
            future = self._pending.pop(request_id, None)
            if future is not None:
                self._stats["cancelled"] += 1
            if self._running_locked():
                self._inbox.append((_OP_CANCEL, request_id))
                wake = not self._wake_pending
                self._wake_pending = True
        settled = False
        if future is not None:
            settled = future._settle(None, BrokerCancelledError("request was cancelled"))
        if wake:
            self._wake()
        return settled

    def reprioritize(self, request_id: str, priority: int) -> bool:
        """Raise a queued or origin-parked request (best effort)."""
        if not request_id:
            return False
        return self._post((_OP_REPRIORITIZE, request_id, int(priority)))

    def configure(
        self,
        *,
        origin_max_concurrency: Optional[int] = None,
        max_bytes_per_second: Optional[float] = None,
    ) -> bool:
        """The live levers: the per-origin ceiling and the download rate."""
        return self._post((_OP_CONFIG, origin_max_concurrency, max_bytes_per_second))

    def server_stats(self, *, timeout: float = 5.0) -> Dict[str, Any]:
        """The counters ``_BrokerCore.stats`` returns, from the poll thread."""
        if threading.current_thread() is self._thread:
            return self._server_stats()
        reply = _Reply()
        with self._lock:
            if not self._running_locked():
                raise BrokerShutdownError("downloader is not running")
        if not self._post((_OP_STATS, reply)):
            raise BrokerShutdownError("downloader is not running")
        if not reply.event.wait(timeout):
            raise BrokerTimeoutError("timed out waiting for downloader stats")
        return reply.value

    def _post(self, op) -> bool:
        with self._lock:
            if not self._running_locked():
                return False
            self._inbox.append(op)
            wake = not self._wake_pending
            self._wake_pending = True
        if wake:
            self._wake()
        return True

    def _wake(self, force: bool = False) -> None:
        with self._wake_lock:
            if not self._multi_alive or self._multi is None:
                return
            try:
                self._lib.curl_multi_wakeup(self._multi)
            except Exception:  # pragma: no cover - defensive
                log.debug("curl_multi_wakeup failed", exc_info=True)

    def _drain_pending(self, error: BaseException) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    return
                _rid, future = self._pending.popitem()
            future._settle(None, error)

    # -- the poll thread ----------------------------------------------------

    def _run(self) -> None:
        ffi, lib = self._ffi, self._lib
        running = ffi.new("int *")
        numfds = ffi.new("int *")
        left = ffi.new("int *")
        failure: Optional[BaseException] = None
        try:
            self._cpu_mark = time.thread_time()
            self._next_publish = time.monotonic() + self._stats_interval
            while not self._stop_event.is_set():
                self._process_inbox()
                self._expire_deadlines()
                self._unpause_ready()
                self._admit()
                code = lib.curl_multi_poll(
                    self._multi, ffi.NULL, 0, self._poll_timeout_ms(), numfds
                )
                if code != 0:
                    raise BrokerTransportError(f"curl_multi_poll failed ({code})")
                code = lib.curl_multi_perform(self._multi, running)
                if code not in (0, -1):
                    raise BrokerTransportError(f"curl_multi_perform failed ({code})")
                self._drain_done(left)
                self._maybe_publish()
        except BaseException as exc:  # pragma: no cover - libcurl/cffi failure
            failure = exc
            log.error("In-process downloader failed: %s", exc, exc_info=True)
        finally:
            self._shutdown(failure)

    def _process_inbox(self) -> None:
        with self._lock:
            self._wake_pending = False
            if not self._inbox:
                return
            ops, self._inbox = self._inbox, collections.deque()
        for op in ops:
            kind = op[0]
            try:
                if kind == _OP_REQUEST:
                    self._on_request(*op[1:])
                elif kind == _OP_CANCEL:
                    self._server_cancel(op[1])
                elif kind == _OP_REPRIORITIZE:
                    self._server_reprioritize(op[1], op[2])
                elif kind == _OP_CONFIG:
                    self._server_configure(op[1], op[2])
                elif kind == _OP_STATS:
                    reply = op[1]
                    try:
                        reply.value = self._server_stats()
                    finally:
                        reply.event.set()
            except Exception:
                log.exception("In-process downloader operation %r failed", kind)

    def _poll_timeout_ms(self) -> int:
        timeout = POLL_MS
        with self._lock:
            if self._inbox:
                return 0
            deadline = self._peek_deadline_locked()
        if deadline is not None:
            timeout = min(timeout, max(0, int((deadline - time.monotonic()) * 1000.0) + 1))
        if self._paused:
            wait = self._bucket.wait_seconds()
            timeout = min(timeout, max(1, int(wait * 1000.0) + 1))
        return max(0, timeout)

    def _compact_deadlines_locked(self) -> None:
        """Drop the deadlines of answered requests (they pile up otherwise)."""
        self._deadlines = [
            (future.deadline, rid) for rid, future in self._pending.items()
        ]
        heapq.heapify(self._deadlines)

    def _peek_deadline_locked(self) -> Optional[float]:
        while self._deadlines:
            deadline, rid = self._deadlines[0]
            future = self._pending.get(rid)
            if future is not None and future.deadline == deadline:
                return deadline
            heapq.heappop(self._deadlines)
        return None

    def _expire_deadlines(self) -> None:
        now = time.monotonic()
        expired = []
        with self._lock:
            while True:
                deadline = self._peek_deadline_locked()
                if deadline is None or deadline > now:
                    break
                _deadline, rid = heapq.heappop(self._deadlines)
                future = self._pending.pop(rid, None)
                if future is None:
                    continue
                self._stats["timed_out"] += 1
                expired.append((rid, future))
        for rid, future in expired:
            if future.started:
                error: BaseException = BrokerTimeoutError(
                    "timed out after the downloader started the provider request"
                )
            else:
                error = BrokerQueueTimeoutError("timed out waiting in the downloader queue")
                self._counts["downloader_queue_timeouts"] += 1
            future._settle(None, error)
            self._server_cancel(rid)

    def _mark_started(self, waiters) -> None:
        now = time.monotonic()
        with self._lock:
            for rid, future in waiters:
                if self._pending.get(rid) is not future or future.started:
                    continue
                future.started = True
                future.deadline = (
                    now + future.network_timeout + _hb.CLIENT_TIMEOUT_GRACE_SECONDS
                )
                heapq.heappush(self._deadlines, (future.deadline, rid))
                self._stats["started"] += 1

    # -- server side: queue, coalescing, origins ----------------------------

    def _on_request(self, rid, url, headers, priority, timeout, future) -> None:
        if future.done():
            return  # cancelled or expired before the poll thread saw it
        key = _hb._dedupe_key("GET", url, headers)
        entry = self._entries.get(key)
        if entry is not None and not entry.cancelled:
            entry.waiters[rid] = future
            self._by_rid[rid] = entry
            self._counts["downloader_coalesced"] += 1
            if priority < entry.priority and not entry.started:
                self._raise_priority(entry, priority)
            if entry.started:
                self._mark_started([(rid, future)])
            return
        try:
            url_bytes = self._requote(url).encode()
        except Exception:
            url_bytes = url.encode("utf-8", "surrogateescape")
        entry = _Entry(
            key,
            url,
            url_bytes,
            _header_lines(headers),
            priority,
            timeout,
            _hb._origin_key(url),
            next(self._seq),
        )
        entry.waiters[rid] = future
        self._entries[key] = entry
        self._by_rid[rid] = entry
        self._enqueue(entry)

    def _enqueue(self, entry: _Entry) -> None:
        heapq.heappush(self._heap, (entry.priority, entry.seq, entry.revision, entry))
        self._queued.add(entry)
        if len(self._heap) > 64 + 2 * len(self._queued):
            self._heap = [
                (e.priority, e.seq, e.revision, e) for e in self._queued
            ]
            heapq.heapify(self._heap)

    def _raise_priority(self, entry: _Entry, priority: int) -> None:
        entry.priority = int(priority)
        entry.revision += 1
        if entry.parked:
            heapq.heappush(
                self._backlog.setdefault(entry.origin, []),
                (entry.priority, entry.seq, entry.revision, entry),
            )
            self._compact_backlog(entry.origin)
        else:
            self._enqueue(entry)

    def _server_reprioritize(self, rid, priority) -> None:
        entry = self._by_rid.get(rid)
        if (
            entry is None
            or entry.cancelled
            or entry.started
            or int(priority) >= entry.priority
        ):
            return
        self._raise_priority(entry, int(priority))

    def _server_cancel(self, rid) -> None:
        entry = self._by_rid.pop(rid, None)
        if entry is None:
            return
        entry.waiters.pop(rid, None)
        if entry.waiters:
            return  # other callers still wait for this request
        entry.cancelled = True
        self._queued.discard(entry)
        entry.parked = False
        if entry.handle is not None:
            self._abort(entry)
        if self._entries.get(entry.key) is entry:
            self._entries.pop(entry.key, None)

    def _server_configure(self, origin_max_concurrency, max_bytes_per_second) -> None:
        applied = {}
        if origin_max_concurrency is not None:
            ceiling = max(1, min(self._max_concurrency, int(origin_max_concurrency)))
            applied["origin_max_concurrency"] = self._limiter.set_maximum(ceiling)
            for origin in list(self._backlog):
                self._resume_waiting_origins(origin)
        if max_bytes_per_second is not None:
            rate = max(0.0, float(max_bytes_per_second))
            self._bucket.set_rate(rate)
            applied["max_bytes_per_second"] = rate
        if applied:
            log.info("Downloader levers: %s", applied)

    def _park(self, entry: _Entry) -> None:
        entry.parked = True
        heapq.heappush(
            self._backlog.setdefault(entry.origin, []),
            (entry.priority, entry.seq, entry.revision, entry),
        )
        self._compact_backlog(entry.origin)
        self._limiter.note_deferred(entry.origin)

    def _resume_origin(self, origin: str) -> None:
        backlog = self._backlog.get(origin)
        if not backlog:
            return
        slots = self._limiter.available(origin)
        background_slots = self._limiter.available(origin, live=False)
        while backlog and slots > 0:
            priority, seq, revision, entry = heapq.heappop(backlog)
            if (
                revision != entry.revision
                or not entry.parked
                or entry.cancelled
                or not entry.waiters
            ):
                continue
            if not entry.live:
                if background_slots <= 0:
                    heapq.heappush(backlog, (priority, seq, revision, entry))
                    break
                background_slots -= 1
            entry.parked = False
            self._enqueue(entry)
            slots -= 1
        if not backlog:
            self._backlog.pop(origin, None)

    def _resume_waiting_origins(self, preferred_origin: str) -> None:
        self._resume_origin(preferred_origin)
        for origin in list(self._backlog):
            if origin != preferred_origin:
                self._resume_origin(origin)

    def _compact_backlog(self, origin: str) -> None:
        backlog = self._backlog.get(origin)
        if not backlog:
            return
        live = sum(
            1 for _p, _s, revision, entry in backlog
            if entry.parked and not entry.cancelled and entry.waiters
            and revision == entry.revision
        )
        if len(backlog) <= max(32, live * 2):
            return
        backlog[:] = [
            item for item in backlog
            if item[2] == item[3].revision and item[3].parked
            and not item[3].cancelled and item[3].waiters
        ]
        heapq.heapify(backlog)

    def _backlog_depth(self) -> int:
        return sum(
            1 for entry in self._entries.values()
            if entry.parked and not entry.cancelled and entry.waiters
        )

    def _admit(self) -> None:
        heap = self._heap
        while heap and len(self._active) < self._max_concurrency:
            _priority, _seq, revision, entry = heapq.heappop(heap)
            if (
                revision != entry.revision
                or entry not in self._queued
                or entry.cancelled
                or entry.started
                or not entry.waiters
            ):
                continue
            self._queued.discard(entry)
            if not self._limiter.try_acquire(entry.origin, live=entry.live):
                self._park(entry)
                continue
            self._start(entry)

    # -- transfers ----------------------------------------------------------

    def _new_handle(self) -> _Handle:
        curl_cffi = self._curl_mod
        CurlOpt = curl_cffi.CurlOpt
        curl = curl_cffi.Curl()
        # The options the brokers' AsyncSession sets on every request that do
        # not change between requests, in its order: Accept-Encoding before
        # the impersonation.
        curl.setopt(CurlOpt.COOKIEFILE, b"")
        curl.setopt(CurlOpt.FOLLOWLOCATION, 1)
        curl.setopt(CurlOpt.MAXREDIRS, _MAX_REDIRECTS)
        curl.setopt(CurlOpt.ACCEPT_ENCODING, _ACCEPT_ENCODING)
        curl.setopt(CurlOpt.MAX_RECV_SPEED_LARGE, 0)
        if curl.impersonate(self._impersonate, default_headers=True) != 0:
            curl.close()
            raise BrokerStartupError(f"impersonating {self._impersonate} is not supported")
        curl.setopt(CurlOpt.MAXFILESIZE_LARGE, self._max_response_bytes)
        curl._ensure_cacert()
        handle = _Handle(curl)
        self._all_handles.append(handle)
        return handle

    def _take_handle(self) -> _Handle:
        if self._free:
            return self._free.pop()
        return self._new_handle()

    def _recycle(self, handle: _Handle) -> None:
        try:
            # Frees the request's header list and drops the body writers.
            handle.curl.clean_handles_and_buffers()
        except Exception:
            self._close_handle(handle)
            return
        if len(self._free) < self._max_concurrency:
            self._free.append(handle)
        else:
            self._close_handle(handle)

    def _close_handle(self, handle: _Handle) -> None:
        try:
            handle.curl.close()
        except Exception:
            log.debug("Closing a curl handle failed", exc_info=True)
        try:
            self._all_handles.remove(handle)
        except ValueError:
            pass

    def _prepare(self, handle: _Handle, entry: _Entry) -> None:
        CurlOpt = self._curl_mod.CurlOpt
        curl = handle.curl
        curl.setopt(CurlOpt.URL, entry.url_bytes)
        curl.setopt(CurlOpt.HTTPHEADER, entry.header_lines)
        body = _Body(self._max_response_bytes, self._bucket, self._paused, handle.ptr)
        head = _Head()
        curl.setopt(CurlOpt.WRITEFUNCTION, body.write)
        curl.setopt(CurlOpt.HEADERDATA, head)
        connect = max(0.1, float(entry.timeout.connect))
        read = max(0.1, float(entry.timeout.read))
        curl.setopt(CurlOpt.CONNECTTIMEOUT_MS, int(connect * 1000))
        curl.setopt(CurlOpt.TIMEOUT_MS, int((connect + read) * 1000))
        entry.body = body
        entry.head = head

    def _start(self, entry: _Entry) -> None:
        now = time.monotonic()
        entry.started = True
        entry.started_at = now
        self._record_stage(
            "broker.queue_wait",
            (now - entry.queued_at) * 1000.0,
            details={
                "priority": entry.priority,
                "waiters": len(entry.waiters),
                "origin": entry.origin,
            },
        )
        self._mark_started(list(entry.waiters.items()))
        handle = None
        try:
            handle = self._take_handle()
            self._prepare(handle, entry)
            code = self._lib.curl_multi_add_handle(self._multi, handle.ptr)
            if code != 0:
                raise BrokerTransportError(f"curl_multi_add_handle failed ({code})")
        except Exception as exc:
            self._limiter.release(entry.origin)
            if handle is not None:
                self._recycle(handle)
            error = exc if isinstance(exc, BrokerError) else BrokerTransportError(f"curl: {exc}")
            self._counts["downloader_transport_errors"] += 1
            if self._entries.get(entry.key) is entry:
                self._entries.pop(entry.key, None)
            self._deliver(entry, None, error)
            self._resume_waiting_origins(entry.origin)
            return
        entry.handle = handle
        self._active[handle.ptr] = entry
        self._counts["downloader_requests"] += 1

    def _abort(self, entry: _Entry) -> None:
        """Stop a running transfer whose last caller cancelled it."""
        handle = entry.handle
        entry.handle = None
        self._active.pop(handle.ptr, None)
        self._paused.discard(handle.ptr)
        try:
            self._lib.curl_multi_remove_handle(self._multi, handle.ptr)
        except Exception:
            log.debug("curl_multi_remove_handle failed", exc_info=True)
        self._limiter.release(entry.origin)
        self._record_stage(
            "broker.http_request",
            (time.monotonic() - entry.started_at) * 1000.0,
            outcome="cancelled",
            details={"priority": entry.priority, "waiters": 0, "origin": entry.origin},
        )
        entry.body = entry.head = None
        self._counts["downloader_cancelled"] += 1
        self._recycle(handle)
        self._resume_waiting_origins(entry.origin)

    def _unpause_ready(self) -> None:
        if not self._paused or not self._bucket.ready():
            return
        # In place: the body writers hold this very set, and a transfer can
        # pause again inside curl_easy_pause below.
        paused = list(self._paused)
        self._paused.clear()
        for ptr in paused:
            if ptr not in self._active:
                continue
            try:
                # May hand over the held chunk at once (and pause it again).
                self._lib.curl_easy_pause(ptr, _CURLPAUSE_CONT)
            except Exception:
                log.debug("curl_easy_pause failed", exc_info=True)

    def _drain_done(self, left) -> None:
        lib, ffi = self._lib, self._ffi
        while True:
            msg = lib.curl_multi_info_read(self._multi, left)
            if msg == ffi.NULL:
                return
            if msg.msg != _CURLMSG_DONE:
                continue
            ptr = msg.easy_handle
            code = int(msg.data.result)
            entry = self._active.pop(ptr, None)
            lib.curl_multi_remove_handle(self._multi, ptr)
            self._paused.discard(ptr)
            if entry is None:
                continue
            self._complete(entry, code)

    def _curl_message(self, curl, code: int) -> str:
        try:
            error = curl._get_error(code, "perform")
            if error is not None:
                return str(error)
        except Exception:
            pass
        try:
            return f"({code}) " + self._ffi.string(self._lib.curl_easy_strerror(code)).decode()
        except Exception:
            return f"({code})"

    def _complete(self, entry: _Entry, code: int) -> None:
        CurlInfo = self._curl_mod.CurlInfo
        handle = entry.handle
        entry.handle = None
        curl = handle.curl
        body, head = entry.body, entry.head
        entry.body = entry.head = None
        now = time.monotonic()
        latency = now - entry.started_at
        queue_depth = len(self._queued)
        response: Optional[BrokerResponse] = None
        error: Optional[BaseException] = None
        received = body.size if body is not None else 0
        try:
            if (body is not None and body.too_large) or code == _CURLE_FILESIZE_EXCEEDED:
                error = ResponseTooLargeError(
                    f"response body exceeded bound of {self._max_response_bytes} bytes"
                )
                self._counts["downloader_oversize"] += 1
            elif code == _CURLE_OPERATION_TIMEDOUT:
                error = BrokerTimeoutError(f"curl: {self._curl_message(curl, code)}")
                self._counts["downloader_timeouts"] += 1
            elif code != _CURLE_OK:
                error = BrokerTransportError(f"curl: {self._curl_message(curl, code)}")
                self._counts["downloader_transport_errors"] += 1
            else:
                status = int(curl.getinfo(CurlInfo.RESPONSE_CODE))
                version = _hb._curl_http_version(curl.getinfo(CurlInfo.HTTP_VERSION))
                ttfb = float(curl.getinfo(CurlInfo.STARTTRANSFER_TIME))
                total = float(curl.getinfo(CurlInfo.TOTAL_TIME))
                content = body.value() if body is not None else b""
                headers = _parse_headers(head.lines if head is not None else ())
                self._limiter.note_http_version(entry.origin, version, self._max_connections)
                self._record_stage(
                    "broker.time_to_first_byte",
                    ttfb * 1000.0,
                    outcome="ok" if status < 400 else "failed",
                    details={"status_code": status, "http_version": version},
                )
                self._record_stage(
                    "broker.body_read",
                    max(0.0, total - ttfb) * 1000.0,
                    details={"response_bytes": len(content), "http_version": version},
                )
                self._limiter.on_outcome(
                    entry.origin,
                    status_code=status,
                    latency_seconds=latency,
                    slow_threshold_seconds=max(1.0, entry.timeout.read),
                    ttfb_seconds=ttfb,
                    response_bytes=len(content),
                    is_live=entry.live,
                    queue_depth=queue_depth,
                )
                response = BrokerResponse(status, content, headers)
                self._counts["downloader_bytes"] += len(content)
                if status == 429:
                    self._counts["downloader_http_429"] += 1
                elif status >= 500:
                    self._counts["downloader_http_5xx"] += 1
        except Exception as exc:
            response = None
            error = BrokerTransportError(f"curl: {exc}")
        if error is not None:
            self._limiter.on_outcome(
                entry.origin, error=error, is_live=entry.live, queue_depth=queue_depth
            )
        self._limiter.release(entry.origin)
        self._counts["downloader_images"] += 1
        self._total_images += 1
        self._record_stage(
            "broker.http_request",
            latency * 1000.0,
            outcome="ok" if error is None else "failed",
            details={
                "priority": entry.priority,
                "waiters": len(entry.waiters),
                "origin": entry.origin,
                "response_bytes": received,
            },
        )
        if self._entries.get(entry.key) is entry:
            self._entries.pop(entry.key, None)
        self._deliver(entry, response, error)
        self._recycle(handle)
        self._resume_waiting_origins(entry.origin)

    def _deliver(self, entry: _Entry, response, error) -> None:
        waiters = list(entry.waiters.items())
        entry.waiters.clear()
        for rid, _future in waiters:
            if self._by_rid.get(rid) is entry:
                self._by_rid.pop(rid, None)
        settle = []
        with self._lock:
            for rid, future in waiters:
                if self._pending.get(rid) is future:
                    del self._pending[rid]
                    self._stats["completed" if error is None else "failed"] += 1
                    settle.append(future)
        for future in settle:
            future._settle(response, error)

    # -- stats --------------------------------------------------------------

    @staticmethod
    def _record_stage(stage, duration_ms, **kwargs) -> None:
        try:
            _hb.record_stage(stage, duration_ms, **kwargs)
        except Exception:
            pass

    def _server_stats(self) -> Dict[str, Any]:
        entries = tuple(self._entries.values())
        active = len(self._active)
        return {
            "active_requests": active,
            "active_live_requests": sum(
                1 for e in entries if e.handle is not None and e.live
            ),
            "active_background_requests": sum(
                1 for e in entries if e.handle is not None and not e.live
            ),
            "parked_live_requests": sum(1 for e in entries if e.parked and e.live),
            "parked_background_requests": sum(
                1 for e in entries if e.parked and not e.live
            ),
            "available_background_permits": max(0, self._max_concurrency - active),
            "queue_depth": len(self._queued),
            "backlog_depth": self._backlog_depth(),
            "entries": len(entries),
            "max_concurrency": self._max_concurrency,
            "paused_transfers": len(self._paused),
            "curl_handles": len(self._all_handles),
            "adaptive": self._limiter.settings(),
            "origins": self._limiter.snapshot(),
            "transport": {},
            "downloader": IN_PROCESS,
        }

    def _published_stats(self) -> Dict[str, Any]:
        """What the parent's governor reads from a broker, kept small."""
        stats = self._server_stats()
        origins = {}
        for origin, row in (stats.get("origins") or {}).items():
            origins[origin] = {
                name: row.get(name)
                for name in ("limit", "ceiling", "active", "peak_active",
                             "throttles", "http_version")
                if name in row
            }
        return {
            "ts": time.time(),
            "active_requests": stats["active_requests"],
            "queue_depth": stats["queue_depth"],
            "backlog_depth": stats["backlog_depth"],
            "entries": stats["entries"],
            "max_concurrency": stats["max_concurrency"],
            "origins": origins,
        }

    def _maybe_publish(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now < self._next_publish:
            return
        self._next_publish = now + self._stats_interval
        try:
            cpu = time.thread_time()
            spent_us = int(max(0.0, cpu - self._cpu_mark) * 1_000_000)
            self._cpu_mark = cpu
            self._total_cpu_us += spent_us
            if spent_us:
                self._counts["downloader_cpu_us"] += spent_us
            counts = {name: int(value) for name, value in self._counts.items() if value}
            self._counts.clear()
            gauges: Dict[str, Any] = {self._stats_key: self._published_stats()}
            if self._total_images:
                gauges[CPU_PER_IMAGE_KEY] = round(self._total_cpu_us / self._total_images, 1)
            self._outbox.put(counts, gauges)
            _hb.profile_gauge("broker.active_requests", len(self._active))
            _hb.profile_gauge("broker.queue_depth", len(self._queued))
            _hb.profile_gauge("broker.client_pending", len(self._pending))
        except Exception:
            log.debug("Downloader statistics failed", exc_info=True)

    # -- shutdown -----------------------------------------------------------

    def _shutdown(self, failure: Optional[BaseException]) -> None:
        with self._lock:
            self._stopping = True
            self._failure = failure
        if failure is None:
            error: BaseException = BrokerShutdownError("downloader is shutting down")
        else:
            error = BrokerError(f"downloader failed: {failure}")
        try:
            self._maybe_publish(force=True)
        except Exception:
            pass
        for entry in list(self._active.values()):
            handle = entry.handle
            entry.handle = None
            if handle is not None:
                try:
                    self._lib.curl_multi_remove_handle(self._multi, handle.ptr)
                except Exception:
                    pass
                try:
                    self._limiter.release(entry.origin)
                except Exception:
                    pass
        self._active.clear()
        self._paused.clear()
        for entry in list(self._entries.values()):
            try:
                self._deliver(entry, None, error)
            except Exception:
                log.debug("Settling a request at shutdown failed", exc_info=True)
        self._entries.clear()
        self._by_rid.clear()
        self._queued.clear()
        self._heap = []
        self._backlog.clear()
        self._drain_pending(error)
        self._cleanup_curl()
        self._outbox.close()

    def _cleanup_curl(self) -> None:
        with self._wake_lock:
            self._multi_alive = False
            multi, self._multi = self._multi, None
        if multi is not None:
            try:
                self._lib.curl_multi_cleanup(multi)
            except Exception:
                log.debug("curl_multi_cleanup failed", exc_info=True)
        for handle in list(self._all_handles):
            self._close_handle(handle)
        self._free = []


# ---------------------------------------------------------------------------
# Worker side: creation and the live levers
# ---------------------------------------------------------------------------

_current_lock = threading.Lock()
_current: Optional[InProcessDownloader] = None
_levers_installed = False


def _set_current(downloader: InProcessDownloader) -> None:
    global _current
    with _current_lock:
        _current = downloader


def _forget_current(downloader: InProcessDownloader) -> None:
    global _current
    with _current_lock:
        if _current is downloader:
            _current = None


def _origin_ceiling(value, resolve) -> Optional[int]:
    try:
        ceiling = int(float(value or 0))
    except (TypeError, ValueError):
        return None
    if ceiling <= 0:
        # 0 is "largest allowed", as AOMount.publish_levers reads it.
        try:
            ceiling = int(resolve("provider_max_in_flight"))
        except Exception:
            return None
    return ceiling


def _apply_levers(downloader, values: Dict[str, Any], resolve) -> None:
    if downloader is None:
        return
    kwargs: Dict[str, Any] = {}
    if "autoortho.provider_origin_max_concurrency" in values:
        ceiling = _origin_ceiling(values["autoortho.provider_origin_max_concurrency"], resolve)
        if ceiling is not None:
            kwargs["origin_max_concurrency"] = ceiling
    if "limits.bytes_per_second" in values:
        try:
            kwargs["max_bytes_per_second"] = max(0.0, float(values["limits.bytes_per_second"] or 0))
        except (TypeError, ValueError):
            pass
    if kwargs:
        downloader.configure(**kwargs)


def install_live_levers(live_settings, resolve, downloader=None) -> None:
    """Take the parent's download levers from LiveSettings.

    With brokers the parent configures them directly (``publish_levers``); the
    in-process downloaders live in the workers, which read the same levers
    from the stats store. Levers published before this downloader existed
    are applied at once.
    """
    global _levers_installed
    with _current_lock:
        install = not _levers_installed
        _levers_installed = True
    if install:
        for name in ("autoortho.provider_origin_max_concurrency", "limits.bytes_per_second"):
            live_settings.on_change(
                name,
                lambda value, _name=name: _apply_levers(_current, {_name: value}, resolve),
            )
    try:
        published = live_settings.published()
    except Exception:
        published = {}
    _apply_levers(downloader or _current, published or {}, resolve)


def create_downloader(
    resolve: Callable[[str], Any],
    *,
    live_queue_timeout: Optional[float] = None,
    bump_many=None,
    set_stat=None,
    live_settings=None,
    environ=None,
) -> InProcessDownloader:
    """Start this worker's downloader (getortho, ``AO_DOWNLOADER=in_process``).

    The broker settings come from the parent (``AO_DOWNLOADER_CONFIG``), else
    from this process's config; the client budget and queue timeouts from
    this process's config, as a broker client takes them.
    """
    settings = settings_from_environment(environ) or settings_from_resolver(resolve)
    downloader = InProcessDownloader.from_settings(
        settings,
        max_pending=int(resolve("provider_max_in_flight")),
        queue_timeout=float(resolve("provider_queue_timeout")),
        live_queue_timeout=live_queue_timeout,
        bump_many=bump_many,
        set_stat=set_stat,
    )
    downloader.start()
    if live_settings is not None:
        try:
            install_live_levers(live_settings, resolve, downloader)
        except Exception:
            log.debug("Could not follow the download levers", exc_info=True)
    log.info(
        "In-process downloader started (AO_DOWNLOADER=in_process): concurrency=%d, "
        "connections=%d, pending=%d, impersonate=%s",
        downloader._max_concurrency,
        downloader._max_connections,
        downloader.max_pending,
        downloader._impersonate,
    )
    return downloader


# ---------------------------------------------------------------------------
# Parent side
# ---------------------------------------------------------------------------

def _merge_server_stats(rows) -> Dict[str, Any]:
    """Add up the workers' published stats, as ``BrokerGroup.server_stats`` does."""
    merged: Dict[str, Any] = {"origins": {}}
    count = 0
    for stats in rows:
        count += 1
        for key, value in stats.items():
            if key == "ts":
                continue
            if key == "origins":
                for origin, row in (value or {}).items():
                    target = merged["origins"].setdefault(origin, {})
                    for name, number in (row or {}).items():
                        if isinstance(number, (int, float)) and not isinstance(number, bool):
                            target[name] = target.get(name, 0) + number
                        else:
                            target.setdefault(name, number)
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                merged[key] = merged.get(key, 0) + value
            else:
                merged.setdefault(key, value)
    merged["workers"] = count
    return merged


class ParentHandle:
    """Stands where the broker group stood when ``AO_DOWNLOADER=in_process``.

    It starts nothing. ``client_environment`` hands the workers the broker
    settings; ``server_stats`` adds up what the workers' downloaders publish
    (for the governor); ``configure`` is a no-op because the workers take the
    levers from LiveSettings.
    """

    pid = None

    def __init__(self, settings=None, *, read_items=None, clock=time.time):
        self._settings = _settings_subset(settings or {})
        self._read_items = read_items
        self._clock = clock

    @property
    def pids(self) -> List[int]:
        return []

    def start(self) -> None:
        return None

    def stop(self, timeout: float = 5.0) -> None:
        return None

    def client_environment(self) -> Dict[str, str]:
        return {
            ENV_VAR: IN_PROCESS,
            CONFIG_ENV_VAR: json.dumps(self._settings, sort_keys=True),
        }

    def configure(self, **_levers) -> bool:
        return True

    def _items(self):
        if self._read_items is not None:
            return list(self._read_items())
        try:
            from autoortho.aostats import STATS
        except ImportError:
            from aostats import STATS
        return list(STATS.items())

    def server_stats(self, *, timeout: float = 5.0) -> Dict[str, Any]:
        now = self._clock()
        prefix = SERVER_STATS_KEY + ":"
        rows = []
        for key, value in self._items():
            if not (isinstance(key, str) and key.startswith(prefix) and isinstance(value, dict)):
                continue
            try:
                if now - float(value.get("ts", 0)) > PUBLISHED_MAX_AGE_S:
                    continue
            except (TypeError, ValueError):
                continue
            rows.append(value)
        return _merge_server_stats(rows)
