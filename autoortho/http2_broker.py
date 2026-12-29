"""Shared HTTP/2 download broker.

This module implements a small, self-contained broker that centralizes
outbound HTTP/2 GET traffic behind a single process, so that many callers
(threads, and potentially multiple worker processes) can share connection
pools, request coalescing, prioritization and bounded concurrency instead of
each opening their own client.

Architecture
------------
* The broker server (`_RouterServer` + `_BrokerCore`) runs its own asyncio
  event loop and owns a single `httpx.AsyncClient(http2=True)`. It normally
  runs inside a dedicated ``multiprocessing`` process started with the
  ``spawn`` start method (`_ProcessRuntime`), but can also run on a
  background thread inside the caller's own process (`_ThreadRuntime`) for
  tests or embedding scenarios that want to inject a fake transport.
* IPC between callers and the broker uses ``zmq``: the server binds a
  ``ROUTER`` socket on ``127.0.0.1`` (random port, loopback only). Each
  `HTTP2Broker` handle owns a single ``DEALER`` socket that is only ever
  touched by its dispatcher thread (`_ClientDispatcher`), since zmq
  sockets are not safe to share across threads.
* Requests and control messages are small dictionaries encoded with
  ``msgpack`` and sent as a single frame. Replies that carry a body (a
  JPEG tile, for example) are sent as **two** frames: msgpack metadata
  (status, headers, ``content_length``) followed by the raw body. The
  payload is therefore never packed into, or unpacked out of, a msgpack
  buffer -- it travels straight from the HTTP read into the zmq message
  and back out as ``BrokerResponse.content``.
* Every message sent to the broker must carry a per-broker-instance auth
  token generated with `secrets.token_urlsafe`, verified with a
  constant-time comparison. The token (and any header that looks like a
  credential) is never written to logs.
* Requests are coalesced by ``(method, url, normalized headers)``: if a
  second caller asks for the same resource while the first request is
  still queued or in flight, both share the single outbound HTTP call.
  Cancelling one caller's request only cancels the shared work once no
  other caller is still waiting on it.

Public surface
--------------
* `HTTP2Broker` -- client handle: `start()`, `stop()`, `get()`,
  `submit_async()`, `cancel()`.
* `BrokerFuture` -- handle for an in-flight asynchronous request. Completes
  exactly once with a `BrokerResponse` or a `BrokerError`.
* `BrokerResponse` -- minimal response object exposing ``status_code``,
  ``content``, ``headers`` and a no-op ``close()``, so it's a drop-in
  replacement anywhere a ``requests``/``httpx`` response was used.
* `RequestTimeout` -- per-request connect/read/write/pool timeout bundle.
* Exceptions: `BrokerError` and its subclasses (see below).

Client concurrency model
------------------------
`HTTP2Broker` owns exactly one ``DEALER`` socket, driven by a dedicated
dispatcher thread (`_ClientDispatcher`). Callers never touch that socket:
`submit_async()` appends an envelope to a lock-protected outbox and wakes
the dispatcher through an ``inproc`` PUSH/PULL pair, then returns a
`BrokerFuture`. This decouples the number of outstanding requests from the
number of caller threads -- hundreds of requests can be in flight without
one blocked Python thread each. `get()` is implemented on top of
`submit_async()` and keeps its original blocking semantics.

Admission control is bounded: at most ``max_pending`` requests may be
outstanding, and ``reserved_live_slots`` of those are reserved for
requests whose ``priority`` is below ``live_priority_threshold``, so
prefetch/healing traffic can never consume the whole budget.

Adaptive per-origin concurrency
-------------------------------
The server additionally bounds how many requests may be *executing* per
origin (``scheme://host:port``) with an AIMD controller
(`_AdaptiveConcurrencyController`): the per-origin cap grows by
``step`` after a run of successful responses and shrinks multiplicatively
when an origin answers with 429/5xx or times out. 403/410 are provider
policy answers, not overload signals, and never shrink the cap. Requests
for a saturated origin are parked in a per-origin backlog instead of
occupying a worker, so a slow provider cannot starve the others.

Testing without the network
----------------------------
``HTTP2Broker(in_process=True, transport=<httpx.AsyncBaseTransport>)`` runs
the server on a background thread of the *same* process instead of
spawning a child, so a fake/deterministic ``httpx`` transport (for example
``httpx.MockTransport``) can be handed to it directly, without pickling and
without any real network access.
"""

from __future__ import annotations

import asyncio
import collections
import heapq
import itertools
import logging
import contextlib
import math
import zlib
import multiprocessing
import os
import queue as _queue_module
import secrets
import sys
import threading
import time
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

try:
    from autoortho.diagnostics import profile_gauge, record_stage
except ImportError:
    try:
        from diagnostics import profile_gauge, record_stage
    except ImportError:  # pragma: no cover - standalone broker use
        def profile_gauge(_name, _value):
            return None

        def record_stage(_stage, _duration_ms, **_kwargs):
            return None

class _LazyModule:
    """A module imported on first use.

    Performance plan, item 5: ``httpx`` (with ``click`` and ``pygments``,
    which its command line pulls in) added about 23 MB to every broker
    process, though brokers use curl whenever it is installed. ``loaded``
    says whether it was imported without importing it.
    """

    def __init__(self, name):
        self._name = name
        self._module = None
        self._failed = False
        self._lock = threading.Lock()

    def _load(self):
        if self._module is None and not self._failed:
            with self._lock:
                if self._module is None and not self._failed:
                    try:
                        self._module = __import__(self._name)
                    except ImportError:
                        self._failed = True
        return self._module

    @property
    def loaded(self) -> bool:
        return self._module is not None

    @property
    def available(self) -> bool:
        return self._load() is not None

    def __getattr__(self, attribute):
        module = self._load()
        if module is None:
            raise AttributeError(f"{self._name} is not installed")
        return getattr(module, attribute)


httpx = _LazyModule("httpx")
# The httpx HTTP/2 extra, checked only when a broker uses httpx.
h2 = _LazyModule("h2")

try:
    import zmq
    import zmq.asyncio
except ImportError:  # pragma: no cover - exercised via BrokerUnavailableError
    zmq = None

try:
    import msgpack
except ImportError:  # pragma: no cover - exercised via BrokerUnavailableError
    msgpack = None


__all__ = [
    "HTTP2Broker",
    "BrokerGroup",
    "MultiBrokerClient",
    "BrokerFuture",
    "BrokerResponse",
    "RequestTimeout",
    "BrokerError",
    "BrokerUnavailableError",
    "BrokerStartupError",
    "BrokerProtocolError",
    "BrokerAuthError",
    "BrokerTimeoutError",
    "BrokerQueueTimeoutError",
    "BrokerRetiredError",
    "BrokerShutdownError",
    "BrokerCancelledError",
    "BrokerCapacityError",
    "BrokerTransportError",
    "ResponseTooLargeError",
]


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

DEFAULT_MAX_REQUEST_BYTES = 64 * 1024
DEFAULT_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
DEFAULT_HANDSHAKE_TIMEOUT = 10.0
DEFAULT_MAX_CONCURRENCY = 8
DEFAULT_MAX_CONNECTIONS = 16
DEFAULT_PRIORITY = 10

# Client-side admission control. `max_pending` bounds the number of request
# envelopes that may be outstanding on the single DEALER socket at once, which
# is what decouples download concurrency from the caller thread count.
DEFAULT_MAX_PENDING = 128
MAX_PENDING_LIMIT = 4096
# Requests numerically below this priority are treated as live/foreground work
# and may draw on the reserved slice of `max_pending`. getortho uses
# PRIORITY_LIVE=0..~20 for live mipmaps and >=100 for prefetch/healing.
DEFAULT_LIVE_PRIORITY_THRESHOLD = 100
MAX_MESH_CREDIT = 8 * 1024 * 1024  # Largest single grant for 3D scenery. See photogrammetry/coordination.py.
# Fraction of `max_pending` that only live requests may occupy.
DEFAULT_RESERVED_LIVE_FRACTION = 0.25
# Extra wall time granted on top of the per-request timeout before the client
# gives up on a reply that the server should already have produced.
CLIENT_TIMEOUT_GRACE_SECONDS = 0.5
# Upper bound on how long the dispatcher may sit in poll() with no work, so
# stop requests and newly expired deadlines are noticed promptly.
_DISPATCHER_POLL_MS = 250

# Adaptive per-origin concurrency (server side). The controller starts at
# `initial`, adds `step` after `success_threshold` consecutive good responses
# and multiplies by `decrease_factor` when an origin signals overload
# (429/5xx/timeout), never dropping below `minimum` nor rising above the
# process-wide `max_concurrency`.
#
# `initial = 0` means "start at the ceiling": by default the controller only
# ever *reacts* to overload, so a healthy provider sees exactly the same
# concurrency it saw before adaptive control existed. Operators who prefer a
# gentle ramp can set a positive initial value.
DEFAULT_ADAPTIVE_CONCURRENCY = True
DEFAULT_ORIGIN_MIN_CONCURRENCY = 2
DEFAULT_ORIGIN_INITIAL_CONCURRENCY = 0
DEFAULT_ORIGIN_INCREASE_STEP = 1
DEFAULT_ORIGIN_SUCCESS_THRESHOLD = 8
DEFAULT_ORIGIN_DECREASE_FACTOR = 0.5
DEFAULT_ORIGIN_COOLDOWN_SECONDS = 5.0

# HTTP statuses that are provider policy answers rather than overload
# signals. They must never shrink an origin's concurrency budget.
_NEUTRAL_STATUS_CODES = frozenset({403, 410})

# httpcore multiplexes every request for one origin onto a single HTTP/2
# connection, and imagery CDNs commonly advertise
# SETTINGS_MAX_CONCURRENT_STREAMS = 100 (Bing does). Admitting more requests
# than that only parks them inside httpcore, where they burn their timeouts,
# so HTTP/2 origins are capped a little below the common server limit.
DEFAULT_HTTP2_STREAM_LIMIT = 90
# A request rejected locally because the connection had no free stream never
# reached the provider. It is re-queued this many times before failing.
_STREAM_CAPACITY_RETRIES = 3
_STREAM_CAPACITY_RETRY_DELAY = 0.05

# Header names (case-insensitive) that must never be written verbatim to logs.
_REDACT_HEADER_NAMES = frozenset({
    "authorization",
    "cookie",
    "set-cookie",
    "proxy-authorization",
})


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class BrokerError(Exception):
    """Base class for all http2_broker errors."""


class BrokerUnavailableError(BrokerError):
    """A required optional dependency (httpx, pyzmq, msgpack) is missing."""


class BrokerStartupError(BrokerError):
    """The broker process/thread failed to start or complete its handshake."""


class BrokerProtocolError(BrokerError):
    """A message violated the wire protocol (malformed, oversized, unknown)."""


class BrokerAuthError(BrokerProtocolError):
    """A message was rejected because its auth token was missing/invalid."""


class BrokerTimeoutError(BrokerError):
    """A request (or the handshake) exceeded its allotted timeout."""


class BrokerQueueTimeoutError(BrokerTimeoutError):
    """A request expired before the broker started it (never reached the provider).

    Local saturation or a lost request, not a provider failure: callers retry
    it rather than count it against the provider.
    """


class BrokerRetiredError(BrokerQueueTimeoutError):
    """The broker holding a request left its group (BrokerGroup.retire_broker).

    Nothing failed: the request is sent again, at once, to another broker
    of the group. A queue timeout to callers, so it is retried without
    counting against the provider and without the reset a
    :class:`BrokerShutdownError` gets (which would drop the clients of every
    other broker of the group too).
    """


class BrokerShutdownError(BrokerError):
    """A request was rejected because the broker is stopped/stopping."""


class BrokerCancelledError(BrokerError):
    """A request was cancelled via `HTTP2Broker.cancel` or `BrokerFuture.cancel`."""


class BrokerCapacityError(BrokerError):
    """A request was refused because the client's pending budget is full."""


class BrokerTransportError(BrokerError):
    """The provider connection failed (reset, refused or protocol error)."""


class ResponseTooLargeError(BrokerProtocolError):
    """A response body exceeded the configured maximum size."""


_ERROR_TYPE_MAP: Dict[str, type] = {
    "BrokerError": BrokerError,
    "BrokerUnavailableError": BrokerUnavailableError,
    "BrokerStartupError": BrokerStartupError,
    "BrokerProtocolError": BrokerProtocolError,
    "BrokerAuthError": BrokerAuthError,
    "BrokerTimeoutError": BrokerTimeoutError,
    "BrokerShutdownError": BrokerShutdownError,
    "BrokerCancelledError": BrokerCancelledError,
    "BrokerCapacityError": BrokerCapacityError,
    "BrokerTransportError": BrokerTransportError,
    "ResponseTooLargeError": ResponseTooLargeError,
    # httpx transport failures. Without these, connection resets and
    # protocol errors arrive as generic BrokerProtocolError and are retried
    # with no backoff.
    "ConnectError": BrokerTransportError,
    "ReadError": BrokerTransportError,
    "WriteError": BrokerTransportError,
    "CloseError": BrokerTransportError,
    "NetworkError": BrokerTransportError,
    "ProxyError": BrokerTransportError,
    "ProtocolError": BrokerTransportError,
    "LocalProtocolError": BrokerTransportError,
    "RemoteProtocolError": BrokerTransportError,
    "TransportError": BrokerTransportError,
    # Common httpx timeout exceptions collapse to a single client-side type.
    "ConnectTimeout": BrokerTimeoutError,
    "ReadTimeout": BrokerTimeoutError,
    "WriteTimeout": BrokerTimeoutError,
    "PoolTimeout": BrokerTimeoutError,
    "TimeoutException": BrokerTimeoutError,
    "TimeoutError": BrokerTimeoutError,
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _redact_headers(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    """Return a copy of *headers* safe to include in a log message."""
    redacted: Dict[str, str] = {}
    for key, value in (headers or {}).items():
        lowered = key.lower()
        if lowered in _REDACT_HEADER_NAMES or "token" in lowered or "secret" in lowered or "key" in lowered:
            redacted[key] = "***"
        else:
            redacted[key] = value
    return redacted


def _normalize_headers(headers: Optional[Dict[str, str]]) -> Tuple[Tuple[str, str], ...]:
    """Normalize headers (case-insensitive, sorted) for dedupe-key purposes."""
    if not headers:
        return ()
    return tuple(sorted((str(k).lower(), str(v)) for k, v in headers.items()))


def _dedupe_key(method: str, url: str, headers: Optional[Dict[str, str]]):
    return (str(method).upper(), str(url), _normalize_headers(headers))


def _origin_key(url: str) -> str:
    """Return ``scheme://host:port`` for *url*, the adaptive-control key."""
    try:
        parts = urlsplit(url)
    except Exception:
        return "unknown"
    scheme = (parts.scheme or "https").lower()
    netloc = (parts.netloc or "").lower()
    if not netloc:
        return "unknown"
    return f"{scheme}://{netloc}"


def _safe_url_for_log(url: str) -> str:
    try:
        parts = urlsplit(url)
        query = []
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            lowered = key.lower()
            if (
                "token" in lowered
                or "key" in lowered
                or "secret" in lowered
                or "auth" in lowered
            ):
                value = "***"
            query.append((key, value))
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), "")
        )
    except Exception:
        return "<invalid-url>"


def _module_available(module) -> bool:
    if module is None:
        return False
    return bool(getattr(module, "available", True))


def _require_dependencies(*, require_http2: bool = False) -> None:
    missing = []
    if (require_http2 or httpx is None) and not _module_available(httpx):
        missing.append("httpx")
    if zmq is None:
        missing.append("pyzmq")
    if msgpack is None:
        missing.append("msgpack")
    if require_http2 and not _module_available(h2):
        missing.append("h2")
    if missing:
        raise BrokerUnavailableError(
            "http2_broker requires the following packages, which are not "
            "installed: " + ", ".join(missing)
        )


def _new_broker_event_loop() -> asyncio.AbstractEventLoop:
    """Return a loop compatible with zmq.asyncio on every platform.

    Windows defaults to ProactorEventLoop, which lacks add_reader and makes
    pyzmq fail as soon as ROUTER.recv_multipart() starts unless Tornado happens
    to be installed. The broker has no need for proactor-specific subprocess
    support, so a selector loop is the direct and dependency-free solution.
    """
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop()
    return asyncio.new_event_loop()


def _close_broker_event_loop(loop: asyncio.AbstractEventLoop) -> None:
    try:
        loop.run_until_complete(loop.shutdown_asyncgens())
    except Exception:
        pass
    try:
        loop.close()
    except Exception:
        pass


def _encode(obj: Dict[str, Any]) -> bytes:
    if msgpack is None:
        raise BrokerUnavailableError("msgpack is required for broker IPC but is not installed")
    return msgpack.packb(obj, use_bin_type=True)


def _decode(buf: bytes) -> Dict[str, Any]:
    if msgpack is None:
        raise BrokerUnavailableError("msgpack is required for broker IPC but is not installed")
    try:
        obj = msgpack.unpackb(buf, raw=False, strict_map_key=False)
    except Exception as exc:
        raise BrokerProtocolError(f"failed to decode broker message: {exc}") from exc
    if not isinstance(obj, dict):
        raise BrokerProtocolError("broker message envelope must be a mapping")
    return obj


@dataclass(frozen=True)
class RequestTimeout:
    """Per-request connect/read/write/pool timeout, in seconds."""

    connect: float = 5.0
    read: float = 30.0
    write: float = 10.0
    pool: float = 5.0

    def __post_init__(self):
        for name in ("connect", "read", "write", "pool"):
            value = float(getattr(self, name))
            if not math.isfinite(value) or value <= 0 or value > 600:
                raise ValueError(
                    f"{name} timeout must be finite and between 0 and 600 seconds"
                )

    def to_dict(self) -> Dict[str, float]:
        return {"connect": self.connect, "read": self.read, "write": self.write, "pool": self.pool}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RequestTimeout":
        data = data or {}
        return cls(
            connect=float(data.get("connect", 5.0)),
            read=float(data.get("read", 30.0)),
            write=float(data.get("write", 10.0)),
            pool=float(data.get("pool", 5.0)),
        )

    def total_seconds(self) -> float:
        """Approximate worst-case wall time for a single request round-trip."""
        return self.connect + self.write + self.read + self.pool


class BrokerResponse:
    """Minimal response object, duck-type compatible with requests/httpx.

    Exposes ``status_code``, ``content`` and ``headers`` attributes plus a
    no-op ``close()`` so existing call sites written against
    ``requests``/``httpx`` responses keep working unmodified.
    """

    __slots__ = ("status_code", "content", "headers")

    def __init__(self, status_code: int, content: bytes, headers: Optional[Dict[str, str]] = None):
        self.status_code = status_code
        self.content = content or b""
        self.headers = headers or {}

    def close(self) -> None:
        # Content is already fully buffered; nothing to release.
        return None

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return f"BrokerResponse(status_code={self.status_code}, content_len={len(self.content)})"


# ---------------------------------------------------------------------------
# Client-side: asynchronous request handles
# ---------------------------------------------------------------------------

class BrokerFuture:
    """Handle for one in-flight broker request.

    A future is completed **exactly once**, by whichever of the following
    happens first: a response arrives, the broker reports an error, the
    per-request deadline expires, the caller cancels it, the broker shuts
    down, or the client dispatcher fails. Completion is enforced by the
    dispatcher, which removes the future from its pending map under a lock
    before settling it.

    Done callbacks receive the future itself and always run on the client
    dispatcher thread. They must be short and non-blocking; hand work off to
    another queue rather than performing I/O inline.
    """

    __slots__ = (
        "request_id",
        "priority",
        "reserved_live",
        "created_at",
        "deadline",
        "network_timeout",
        "started",
        "started_at",
        "_lock",
        "_event",
        "_result",
        "_error",
        "_done",
        "_callbacks",
    )

    def __init__(
        self,
        request_id: str,
        *,
        priority: int,
        reserved_live: bool,
        deadline: float,
        network_timeout: float,
    ):
        self.request_id = request_id
        self.priority = priority
        self.reserved_live = reserved_live
        self.created_at = time.monotonic()
        self.deadline = deadline
        self.network_timeout = max(0.1, float(network_timeout))
        self.started = False
        self.started_at = None
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._result: Optional[BrokerResponse] = None
        self._error: Optional[BaseException] = None
        self._done = False
        self._callbacks: Optional[List[Callable[["BrokerFuture"], Any]]] = []

    # -- completion (dispatcher side) ----------------------------------

    def _settle(
        self,
        result: Optional[BrokerResponse],
        error: Optional[BaseException],
    ) -> bool:
        """Complete this future. Returns False if it was already done."""
        with self._lock:
            if self._done:
                return False
            self._done = True
            self._result = result
            self._error = error
            callbacks, self._callbacks = self._callbacks, None
        self._event.set()
        for callback in callbacks or ():
            self._invoke_callback(callback)
        return True

    def _invoke_callback(self, callback: Callable[["BrokerFuture"], Any]) -> None:
        try:
            callback(self)
        except Exception:
            # A misbehaving callback must never take the dispatcher thread
            # down or prevent the remaining callbacks from running.
            log.exception("Broker future callback failed for %s", self.request_id)

    # -- consumer side --------------------------------------------------

    def done(self) -> bool:
        return self._done

    def cancelled(self) -> bool:
        return self._done and isinstance(self._error, BrokerCancelledError)

    def add_done_callback(self, callback: Callable[["BrokerFuture"], Any]) -> None:
        with self._lock:
            if not self._done:
                self._callbacks.append(callback)  # type: ignore[union-attr]
                return
        self._invoke_callback(callback)

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._event.wait(timeout)

    def exception(self, timeout: Optional[float] = None) -> Optional[BaseException]:
        if not self._event.wait(timeout):
            raise BrokerTimeoutError("timed out waiting for broker response")
        return self._error

    def result(self, timeout: Optional[float] = None) -> BrokerResponse:
        """Block until completion; return the response or raise the error."""
        if not self._event.wait(timeout):
            raise BrokerTimeoutError("timed out waiting for broker response")
        if self._error is not None:
            raise self._error
        # A settled future always carries either a result or an error.
        return self._result  # type: ignore[return-value]

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        state = "done" if self._done else "pending"
        return f"BrokerFuture({self.request_id}, priority={self.priority}, {state})"


class _ClientDispatcher:
    """Owns the single client DEALER socket and multiplexes requests on it.

    All socket traffic happens on `_run`'s thread. Producer threads only
    append to a lock-protected outbox/pending map and then poke an ``inproc``
    PUSH socket (guarded by its own mutex, which provides the full memory
    barrier zmq requires when a socket is used from more than one thread).
    """

    def __init__(
        self,
        *,
        ctx,
        address: str,
        cancel_factory: Callable[[str], Dict[str, Any]],
        max_pending: int,
        reserved_live_slots: int,
        live_priority_threshold: int,
        max_request_bytes: int,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ):
        self._ctx = ctx
        self._address = address
        self._cancel_factory = cancel_factory
        self._max_pending = max(1, min(MAX_PENDING_LIMIT, int(max_pending)))
        self._reserved_live_slots = max(
            0, min(self._max_pending - 1, int(reserved_live_slots))
        )
        self._live_priority_threshold = int(live_priority_threshold)
        self._max_request_bytes = int(max_request_bytes)
        self._max_response_bytes = int(max_response_bytes)

        self._lock = threading.Lock()
        self._pending: Dict[str, BrokerFuture] = {}
        self._deadlines: List[Tuple[float, str]] = []
        self._outbox: "collections.deque" = collections.deque()
        self._stopping = False
        self._failure: Optional[BaseException] = None
        # Its broker is leaving the group (MultiBrokerClient.apply_routing):
        # what it cannot finish settles as BrokerRetiredError, retried at
        # once on another broker, not as a shutdown of the whole client.
        self._retiring = False

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._dealer = None
        self._wake_pull = None
        self._wake_push = None
        self._wake_lock = threading.Lock()
        # A request was queued and its wake sent since the dispatcher last
        # found the outbox empty (_flush_outbox): it will see whatever is
        # queued meanwhile, without another. Under _lock, with the outbox. In
        # a burst of downloads every image used to send one, 5 % of what the
        # worker's Python code ran (ref1load, 2026-12-15).
        self._wake_sent = False

        self._stats = {
            "submitted": 0,
            "completed": 0,
            "failed": 0,
            "timed_out": 0,
            "cancelled": 0,
            "rejected_capacity": 0,
            "rejected_capacity_live": 0,
            "peak_pending": 0,
        }

    # -- lifecycle ------------------------------------------------------

    def start(self) -> None:
        wake_address = f"inproc://ao-broker-wake-{uuid.uuid4().hex}"
        self._wake_pull = self._ctx.socket(zmq.PULL)
        self._wake_pull.setsockopt(zmq.LINGER, 0)
        self._wake_pull.bind(wake_address)
        self._wake_push = self._ctx.socket(zmq.PUSH)
        self._wake_push.setsockopt(zmq.LINGER, 0)
        # A single queued wake byte is enough; extra pokes may be dropped.
        self._wake_push.setsockopt(zmq.SNDHWM, 4)
        self._wake_push.connect(wake_address)

        self._dealer = self._ctx.socket(zmq.DEALER)
        self._dealer.setsockopt(zmq.LINGER, 0)
        self._dealer.setsockopt(zmq.SNDHWM, max(1024, self._max_pending * 4))
        self._dealer.setsockopt(zmq.RCVHWM, max(1024, self._max_pending * 4))
        self._dealer.connect(self._address)

        self._thread = threading.Thread(
            target=self._run,
            name="http2-broker-client",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            self._stopping = True
        self._stop_event.set()
        self._wake()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
            if thread.is_alive():  # pragma: no cover - pathological
                log.warning(
                    "Broker client dispatcher did not stop within %.1fs", timeout
                )
        # The dispatcher owns (and closes) the DEALER/PULL sockets; the PUSH
        # socket belongs to the producer side and is closed here.
        with self._wake_lock:
            push, self._wake_push = self._wake_push, None
            if push is not None:
                try:
                    push.close(0)
                except Exception:
                    log.debug("Failed to close broker wake socket", exc_info=True)
        # Anything still pending after the thread exited (or if it never
        # started) must still be settled exactly once.
        self._drain_pending(self.closed_error("broker client is shutting down"))

    def mark_retiring(self) -> None:
        """Its broker leaves the group: see ``closed_error``."""
        self._retiring = True

    def closed_error(self, message: str) -> BrokerError:
        """The error for work this client can no longer do."""
        if self._retiring:
            return BrokerRetiredError(f"{message}; its broker left the group")
        return BrokerShutdownError(message)

    def is_running(self) -> bool:
        thread = self._thread
        return (
            not self._stopping
            and self._failure is None
            and thread is not None
            and thread.is_alive()
        )

    # -- producer API ---------------------------------------------------

    def is_live_priority(self, priority: int) -> bool:
        return int(priority) < self._live_priority_threshold

    def submit(
        self,
        envelope: Dict[str, Any],
        *,
        priority: int,
        deadline: float,
        network_timeout: float,
    ) -> BrokerFuture:
        payload = _encode(envelope)
        if len(payload) > self._max_request_bytes:
            raise BrokerProtocolError(
                f"request payload ({len(payload)} bytes) exceeds the maximum "
                f"of {self._max_request_bytes} bytes"
            )

        request_id = str(envelope["id"])
        reserved_live = self.is_live_priority(priority)
        future = BrokerFuture(
            request_id,
            priority=int(priority),
            reserved_live=reserved_live,
            deadline=deadline,
            network_timeout=network_timeout,
        )

        with self._lock:
            if self._failure is not None:
                raise BrokerShutdownError(
                    f"broker client dispatcher failed: {self._failure}"
                )
            if self._stopping:
                raise self.closed_error("broker client is shutting down")
            limit = self._max_pending
            if not reserved_live:
                limit -= self._reserved_live_slots
            if len(self._pending) >= limit:
                self._stats["rejected_capacity"] += 1
                if reserved_live:
                    self._stats["rejected_capacity_live"] += 1
                raise BrokerCapacityError(
                    f"broker client has {len(self._pending)} pending requests; "
                    f"limit for this priority is {limit}"
                )
            if request_id in self._pending:
                raise BrokerProtocolError(
                    f"duplicate in-flight broker request id {request_id!r}"
                )
            self._pending[request_id] = future
            heapq.heappush(self._deadlines, (deadline, request_id))
            self._outbox.append(payload)
            self._stats["submitted"] += 1
            if len(self._pending) > self._stats["peak_pending"]:
                self._stats["peak_pending"] = len(self._pending)
            wake = not self._wake_sent
            self._wake_sent = True

        if wake:
            self._wake()
        return future

    def cancel(self, request_id: str) -> bool:
        """Settle *request_id* as cancelled and tell the server to drop it."""
        if not request_id:
            return False
        cancel_payload = self._cancel_payload(request_id)
        with self._lock:
            future = self._pending.pop(request_id, None)
            if cancel_payload is not None:
                self._outbox.append(cancel_payload)
            if future is not None:
                self._stats["cancelled"] += 1
        settled = False
        if future is not None:
            settled = future._settle(
                None, BrokerCancelledError("request was cancelled")
            )
        self._wake()
        return settled

    def send_control(self, message: Dict[str, Any]) -> None:
        with self._lock:
            self._outbox.append(_encode(message))
        self._wake()

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def stats(self) -> Dict[str, int]:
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

    # -- internals ------------------------------------------------------

    def _cancel_payload(self, request_id: str) -> Optional[bytes]:
        try:
            return _encode(self._cancel_factory(request_id))
        except Exception:
            log.debug("Could not encode broker cancel envelope", exc_info=True)
            return None

    def _wake(self) -> None:
        with self._wake_lock:
            push = self._wake_push
            if push is None:
                return
            try:
                push.send(b"\x01", zmq.NOBLOCK)
            except zmq.Again:
                # A wake is already queued; the dispatcher will see our work.
                pass
            except zmq.ZMQError:
                log.debug("Broker wake socket unavailable", exc_info=True)

    def _run(self) -> None:
        poller = zmq.Poller()
        poller.register(self._dealer, zmq.POLLIN)
        poller.register(self._wake_pull, zmq.POLLIN)
        failure: Optional[BaseException] = None
        try:
            while not self._stop_event.is_set():
                self._flush_outbox()
                events = dict(poller.poll(timeout=self._poll_timeout_ms()))
                if self._wake_pull in events:
                    self._drain_wake()
                if self._dealer in events:
                    self._drain_replies()
                self._expire_deadlines()
                profile_gauge("broker.client_pending", len(self._pending))
            # Final flush so queued CANCEL/SHUTDOWN envelopes reach the server.
            self._flush_outbox()
        except Exception as exc:
            failure = exc
            log.error("Broker client dispatcher failed: %s", exc, exc_info=True)
        finally:
            with self._lock:
                self._stopping = True
                self._failure = failure
            for sock in (self._dealer, self._wake_pull):
                try:
                    if sock is not None:
                        sock.close(0)
                except Exception:
                    log.debug("Failed closing broker client socket", exc_info=True)
            self._dealer = None
            self._wake_pull = None
            if failure is not None:
                self._drain_pending(
                    BrokerError(f"broker client dispatcher failed: {failure}")
                )
            else:
                self._drain_pending(
                    self.closed_error("broker client is shutting down")
                )

    def _poll_timeout_ms(self) -> int:
        with self._lock:
            # A non-empty outbox here means a send hit EAGAIN; retry soon but
            # do not spin the CPU while the send buffer drains.
            backlog = 5 if self._outbox else None
            deadline = self._peek_deadline_locked()
        if backlog is not None:
            return backlog
        if deadline is None:
            return _DISPATCHER_POLL_MS
        remaining_ms = int((deadline - time.monotonic()) * 1000.0)
        return max(0, min(_DISPATCHER_POLL_MS, remaining_ms))

    def _peek_deadline_locked(self) -> Optional[float]:
        while self._deadlines:
            deadline, request_id = self._deadlines[0]
            future = self._pending.get(request_id)
            if future is not None and future.deadline == deadline:
                return deadline
            heapq.heappop(self._deadlines)
        return None

    def _flush_outbox(self) -> None:
        dealer = self._dealer
        if dealer is None:
            return
        while True:
            with self._lock:
                if not self._outbox:
                    self._wake_sent = False  # the next request wakes it
                    return
                payload = self._outbox.popleft()
            try:
                dealer.send(payload, zmq.NOBLOCK)
            except zmq.Again:
                # Send buffer is full; retry on the next loop iteration.
                with self._lock:
                    self._outbox.appendleft(payload)
                return

    def _drain_wake(self) -> None:
        sock = self._wake_pull
        while sock is not None:
            try:
                sock.recv(zmq.NOBLOCK)
            except zmq.Again:
                return

    def _drain_replies(self) -> None:
        dealer = self._dealer
        while dealer is not None:
            try:
                frames = dealer.recv_multipart(zmq.NOBLOCK)
            except zmq.Again:
                return
            if not frames:
                log.warning("Discarding empty broker reply")
                continue
            if len(frames) > 2:
                log.warning(
                    "Discarding broker reply with %d frames (expected 1 or 2)",
                    len(frames),
                )
                continue
            try:
                reply = _decode(frames[0])
            except BrokerProtocolError as exc:
                log.warning("Discarding undecodable broker reply: %s", exc)
                continue
            body = frames[1] if len(frames) == 2 else None
            self._handle_reply(reply, body)

    def _build_response(
        self, reply: Dict[str, Any], body: Optional[bytes]
    ) -> BrokerResponse:
        """Assemble a `BrokerResponse` from the metadata + body frames.

        ``body`` is ``None`` for a single-frame reply, in which case the
        payload is read from the metadata (older/embedded encoding).
        """
        content = reply.get("content", b"") if body is None else body
        if content is None:
            content = b""
        if not isinstance(content, (bytes, bytearray, memoryview)):
            raise BrokerProtocolError(
                f"broker response body has type {type(content).__name__}"
            )
        if not isinstance(content, bytes):
            content = bytes(content)
        declared = reply.get("content_length")
        if declared is not None and int(declared) != len(content):
            raise BrokerProtocolError(
                f"broker response declared {declared} bytes but carried "
                f"{len(content)}"
            )
        if len(content) > self._max_response_bytes:
            raise ResponseTooLargeError(
                f"response body ({len(content)} bytes) exceeds the client "
                f"bound of {self._max_response_bytes} bytes"
            )
        return BrokerResponse(
            status_code=reply.get("status_code", 0),
            content=content,
            headers=reply.get("headers", {}),
        )

    def _handle_reply(
        self, reply: Dict[str, Any], body: Optional[bytes] = None
    ) -> None:
        request_id = reply.get("id")
        if request_id is None:
            log.debug("Discarding broker reply without a request id")
            return
        request_id = str(request_id)

        msg_type = reply.get("type")
        if msg_type == "STARTED":
            with self._lock:
                future = self._pending.get(request_id)
                if future is None or future.started:
                    return
                future.started = True
                future.started_at = time.monotonic()
                future.deadline = (
                    future.started_at
                    + future.network_timeout
                    + CLIENT_TIMEOUT_GRACE_SECONDS
                )
                heapq.heappush(
                    self._deadlines,
                    (future.deadline, request_id),
                )
                self._stats.setdefault("started", 0)
                self._stats["started"] += 1
            return

        result: Optional[BrokerResponse] = None
        error: Optional[BaseException] = None
        if msg_type == "RESPONSE":
            try:
                result = self._build_response(reply, body)
            except BrokerError as exc:
                error = exc
        elif msg_type == "ERROR":
            err = reply.get("error", {}) or {}
            exc_cls = _ERROR_TYPE_MAP.get(
                err.get("type", "BrokerError"), BrokerProtocolError
            )
            if exc_cls is BrokerShutdownError and self._retiring:
                # The retired broker stopped with this request still held.
                exc_cls = BrokerRetiredError
            error = exc_cls(err.get("message", "broker request failed"))
        else:
            error = BrokerProtocolError(f"unexpected reply type: {msg_type!r}")

        with self._lock:
            future = self._pending.pop(request_id, None)
            if future is None:
                return
            if error is None:
                self._stats["completed"] += 1
            else:
                self._stats["failed"] += 1

        future._settle(result, error)

    def _expire_deadlines(self) -> None:
        now = time.monotonic()
        while True:
            with self._lock:
                deadline = self._peek_deadline_locked()
                if deadline is None or deadline > now:
                    return
                _deadline, request_id = heapq.heappop(self._deadlines)
                future = self._pending.pop(request_id, None)
                if future is None:
                    continue
                self._stats["timed_out"] += 1
                cancel_payload = self._cancel_payload(request_id)
                if cancel_payload is not None:
                    self._outbox.append(cancel_payload)
            future._settle(
                None,
                BrokerTimeoutError(
                    "timed out after broker started provider request"
                )
                if future.started
                else BrokerQueueTimeoutError(
                    "timed out waiting in broker queue"
                ),
            )

    def _drain_pending(self, error: BaseException) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    return
                _request_id, future = self._pending.popitem()
            future._settle(None, error)


# ---------------------------------------------------------------------------
# Server-side: coalescing + priority queue + bounded outbound concurrency
# ---------------------------------------------------------------------------

@dataclass
class _CoalescedEntry:
    key: tuple
    method: str
    url: str
    headers: Dict[str, str]
    priority: int
    timeout: RequestTimeout
    origin: str = "unknown"
    seq: int = 0
    priority_revision: int = 0
    waiters: Dict[str, bytes] = field(default_factory=dict)  # request_id -> zmq identity
    task: Optional["asyncio.Task"] = None
    cancelled: bool = False
    parked: bool = False
    started: bool = False
    stream_capacity_retries: int = 0
    queued_at: float = field(default_factory=time.monotonic)


ReplyCallback = Callable[..., "asyncio.Future"]


class _AsyncIndexedPriorityQueue:
    """Revisioned priority queue with targeted, cancellation-safe wakeups."""

    def __init__(self):
        self._heap = []
        self._entries = {}
        self._getters: collections.deque[asyncio.Future[None]] = collections.deque()
        self._tombstones = 0

    def put_nowait(self, item):
        priority, sequence, revision, entry = item
        key = entry.key
        is_new = key not in self._entries
        if not is_new:
            self._tombstones += 1
        self._entries[key] = item
        heapq.heappush(
            self._heap,
            (priority, sequence, revision, key),
        )
        if self._tombstones > max(32, len(self._entries)):
            self._compact()
        if is_new:
            self._wake_next_getter()

    def _wake_next_getter(self):
        while self._getters:
            getter = self._getters.popleft()
            if not getter.done():
                getter.set_result(None)
                break

    async def get(self):
        while True:
            while self._heap:
                priority, sequence, revision, key = heapq.heappop(
                    self._heap
                )
                item = self._entries.get(key)
                if (
                    item is None
                    or item[1] != sequence
                    or item[2] != revision
                ):
                    self._tombstones = max(0, self._tombstones - 1)
                    continue
                self._entries.pop(key, None)
                return priority, sequence, revision, item[3]
            getter = asyncio.get_running_loop().create_future()
            self._getters.append(getter)
            try:
                await getter
            except asyncio.CancelledError:
                getter.cancel()
                try:
                    self._getters.remove(getter)
                except ValueError:
                    pass  # Already removed by the producer that woke us.
                if self._entries and not getter.cancelled():
                    # Cancellation after wakeup must pass the work to a sleeper.
                    self._wake_next_getter()
                raise

    def remove(self, key):
        if self._entries.pop(key, None) is not None:
            self._tombstones += 1
            if self._tombstones > max(32, len(self._entries)):
                self._compact()

    def qsize(self):
        return len(self._entries)

    def task_done(self):
        return None

    def _compact(self):
        self._heap = [
            (priority, sequence, revision, key)
            for key, (priority, sequence, revision, _entry) in (
                self._entries.items()
            )
        ]
        heapq.heapify(self._heap)
        self._tombstones = 0


@dataclass
class _OriginState:
    """Mutable AIMD state for one origin."""

    limit: int
    ceiling: int
    active: int = 0
    peak_active: int = 0
    successes: int = 0
    throttles: int = 0
    increases: int = 0
    decreases: int = 0
    deferred: int = 0
    http_version: str = "unknown"
    last_decrease: float = float("-inf")


def _classify_origin_outcome(
    status_code: Optional[int] = None,
    error: Optional[BaseException] = None,
) -> str:
    """Map one request outcome onto ``success`` / ``throttle`` / ``neutral``.

    Only genuine overload signals (429, 5xx, timeouts and transport-level
    failures) shrink an origin's budget. Provider policy answers -- 403 and
    410 in particular -- are neutral: they say nothing about how much load
    the origin can take, and penalising them would collapse concurrency for
    a provider that simply refuses some tiles.
    """
    if error is not None:
        if isinstance(error, (BrokerTimeoutError, ResponseTooLargeError)):
            return "throttle" if isinstance(error, BrokerTimeoutError) else "neutral"
        if isinstance(error, BrokerTransportError):
            return "throttle"
        if getattr(httpx, "loaded", httpx is not None):
            # Without httpx imported, the error cannot be one of its own.
            if isinstance(error, httpx.TimeoutException):
                return "throttle"
            if isinstance(error, httpx.LocalProtocolError):
                # Raised by our own HTTP/2 stack (for example a full stream
                # table); it says nothing about the provider's capacity.
                return "neutral"
            if isinstance(error, httpx.TransportError):
                return "throttle"
        return "neutral"
    if status_code is None:
        return "neutral"
    status = int(status_code)
    if status in _NEUTRAL_STATUS_CODES:
        return "neutral"
    if status == 429 or status >= 500:
        return "throttle"
    return "success"


class _AdaptiveConcurrencyController:
    """Bounded additive-increase / multiplicative-decrease limiter per origin.

    The controller never hands out more than ``maximum`` permits for one
    origin and never shrinks below ``minimum``, so a low-volume origin keeps
    a usable floor even after a bad patch. ``cooldown`` collapses a burst of
    simultaneous failures into a single decrease, which stops one bad second
    from driving the budget straight to the floor.

    All state is plain data mutated from the broker's event loop thread, so
    no locking is needed; the injectable ``clock`` keeps tests deterministic.
    """

    def __init__(
        self,
        *,
        enabled: bool = DEFAULT_ADAPTIVE_CONCURRENCY,
        initial: int = DEFAULT_ORIGIN_INITIAL_CONCURRENCY,
        minimum: int = DEFAULT_ORIGIN_MIN_CONCURRENCY,
        maximum: int = DEFAULT_MAX_CONCURRENCY,
        step: int = DEFAULT_ORIGIN_INCREASE_STEP,
        success_threshold: int = DEFAULT_ORIGIN_SUCCESS_THRESHOLD,
        decrease_factor: float = DEFAULT_ORIGIN_DECREASE_FACTOR,
        cooldown: float = DEFAULT_ORIGIN_COOLDOWN_SECONDS,
        connection_limit: Optional[int] = None,
        http2_stream_limit: Optional[int] = None,
        live_reserved_fraction: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.enabled = bool(enabled)
        self._maximum = max(1, int(maximum))
        # Streams one HTTP/2 connection can carry. None leaves HTTP/2 origins
        # bounded only by ``maximum`` (injected test transports).
        self._http2_stream_limit = (
            max(1, int(http2_stream_limit))
            if http2_stream_limit
            else None
        )
        # Share of each origin's permits that background work may not use, so
        # in-flight prefetch can never occupy every slot a live request needs.
        self._live_reserved_fraction = min(
            0.9, max(0.0, float(live_reserved_fraction))
        )
        self._minimum = max(1, min(self._maximum, int(minimum)))
        initial_value = int(initial)
        # 0 (or negative) means "start at the ceiling" -- react to overload
        # only, which keeps default behaviour identical to a fixed limiter.
        if initial_value <= 0:
            initial_value = self._maximum
        self._initial = max(self._minimum, min(self._maximum, initial_value))
        self._step = max(1, int(step))
        self._success_threshold = max(1, int(success_threshold))
        factor = float(decrease_factor)
        if not (0.0 < factor < 1.0):
            raise ValueError(
                "decrease_factor must be strictly between 0 and 1, "
                f"got {decrease_factor!r}"
            )
        self._decrease_factor = factor
        self._cooldown = max(0.0, float(cooldown))
        self._connection_limit = max(
            1,
            int(
                connection_limit
                if connection_limit is not None
                else self._maximum
            ),
        )
        self._http1_active = 0
        self._clock = clock
        self._origins: Dict[str, _OriginState] = {}

    # -- state ----------------------------------------------------------

    def _state(self, origin: str) -> _OriginState:
        state = self._origins.get(origin)
        if state is None:
            state = _OriginState(
                limit=self._initial,
                ceiling=self._http2_ceiling(),
            )
            self._origins[origin] = state
        return state

    def _http2_ceiling(self) -> int:
        # Origins start with the HTTP/2 cap: the first wave of requests is
        # admitted before any response has revealed the protocol version.
        if self._http2_stream_limit is None:
            return self._maximum
        return min(self._maximum, self._http2_stream_limit)

    def note_http_version(
        self,
        origin: str,
        http_version: str,
        connection_limit: int,
    ) -> None:
        """Prevent HTTP/1.x work from queueing behind the connection pool."""
        state = self._state(origin)
        version = str(http_version or "unknown").upper()
        if state.http_version.startswith("HTTP/1"):
            return
        state.http_version = version
        if version.startswith("HTTP/1"):
            state.ceiling = max(
                self._minimum,
                min(self._maximum, int(connection_limit)),
            )
            if state.limit > state.ceiling:
                state.limit = state.ceiling
                state.successes = 0
                self._report(origin, state, "protocol_cap")
            self._http1_active = sum(
                candidate.active
                for candidate in self._origins.values()
                if candidate.http_version.startswith("HTTP/1")
            )
        elif version.startswith("HTTP/2"):
            state.ceiling = self._http2_ceiling()
            if state.limit > state.ceiling:
                state.limit = state.ceiling
                state.successes = 0
                self._report(origin, state, "protocol_cap")

    def set_maximum(self, maximum: int) -> int:
        """Move the ceiling every origin works under (the governor's lever).

        Never below the controller's floor. Origins over the new ceiling are
        cut at once; a raised ceiling only lets them climb, response by
        response. Returns the maximum in effect.
        """
        self._maximum = max(self._minimum, int(maximum))
        for origin, state in self._origins.items():
            if state.http_version.startswith("HTTP/1"):
                state.ceiling = max(
                    self._minimum,
                    min(self._maximum, self._connection_limit),
                )
            else:
                state.ceiling = self._http2_ceiling()
            if state.limit > state.ceiling:
                state.limit = state.ceiling
                state.successes = 0
                self._report(origin, state, "governor_cap")
        return self._maximum

    def limit_for(self, origin: str) -> int:
        state = self._state(origin)
        configured = state.limit if self.enabled else self._maximum
        return min(configured, state.ceiling)

    def active_for(self, origin: str) -> int:
        return self._state(origin).active

    def _limit_for_priority(self, origin: str, live: bool) -> int:
        limit = self.limit_for(origin)
        if live or self._live_reserved_fraction <= 0.0 or limit < 4:
            return limit
        return max(1, limit - int(limit * self._live_reserved_fraction))

    def available(self, origin: str, live: bool = True) -> int:
        state = self._state(origin)
        available = max(
            0,
            self._limit_for_priority(origin, live) - state.active,
        )
        if state.http_version.startswith("HTTP/1"):
            available = min(
                available,
                max(0, self._connection_limit - self._http1_active),
            )
        return available

    # -- permits --------------------------------------------------------

    def try_acquire(self, origin: str, live: bool = True) -> bool:
        state = self._state(origin)
        if state.active >= self._limit_for_priority(origin, live):
            return False
        if (
            state.http_version.startswith("HTTP/1")
            and self._http1_active >= self._connection_limit
        ):
            return False
        state.active += 1
        if state.http_version.startswith("HTTP/1"):
            self._http1_active += 1
        if state.active > state.peak_active:
            state.peak_active = state.active
        return True

    def release(self, origin: str) -> None:
        state = self._state(origin)
        if (
            state.active > 0
            and state.http_version.startswith("HTTP/1")
        ):
            self._http1_active = max(0, self._http1_active - 1)
        state.active = max(0, state.active - 1)

    def note_deferred(self, origin: str) -> None:
        self._state(origin).deferred += 1

    # -- feedback -------------------------------------------------------

    def on_outcome(
        self,
        origin: str,
        *,
        status_code: Optional[int] = None,
        error: Optional[BaseException] = None,
        latency_seconds: Optional[float] = None,
        slow_threshold_seconds: Optional[float] = None,
        ttfb_seconds: Optional[float] = None,
        response_bytes: int = 0,
        is_live: bool = False,
        queue_depth: int = 0,
    ) -> str:
        verdict = _classify_origin_outcome(status_code, error)
        if (
            verdict == "success"
            and latency_seconds is not None
            and slow_threshold_seconds is not None
            and latency_seconds >= slow_threshold_seconds
        ):
            # A technically successful but slow request is not evidence that
            # the origin can accept more concurrency. Keep the current limit
            # and discard any partial ramp window.
            self._state(origin).successes = 0
            return "slow"
        if verdict == "success":
            self._on_success(origin)
        elif verdict == "throttle":
            self._on_throttle(origin)
        return verdict

    def _on_success(self, origin: str) -> None:
        state = self._state(origin)
        if self._clock() - state.last_decrease < self._cooldown:
            state.successes = 0
            return
        state.successes += 1
        required_successes = max(
            self._success_threshold,
            state.limit,
        )
        if state.successes < required_successes:
            return
        state.successes = 0
        if state.limit >= state.ceiling:
            return
        state.limit = min(state.ceiling, state.limit + self._step)
        state.increases += 1
        self._report(origin, state, "increase")

    def _on_throttle(self, origin: str) -> None:
        state = self._state(origin)
        state.throttles += 1
        state.successes = 0
        now = self._clock()
        if now - state.last_decrease < self._cooldown:
            # Still inside the cooldown for the previous decrease: one bad
            # burst must not multiply the budget down repeatedly.
            return
        state.last_decrease = now
        if state.limit <= self._minimum:
            return
        reduced = int(state.limit * self._decrease_factor)
        if reduced >= state.limit:
            reduced = state.limit - 1
        state.limit = max(self._minimum, reduced)
        state.decreases += 1
        self._report(origin, state, "decrease")

    def _report(self, origin: str, state: _OriginState, action: str) -> None:
        log.debug(
            "Adaptive concurrency %s for %s: limit=%d active=%d throttles=%d",
            action,
            origin,
            state.limit,
            state.active,
            state.throttles,
        )
        record_stage(
            "broker.origin_limit_change",
            0.0,
            outcome=action,
            details={
                "origin": origin,
                "limit": state.limit,
                "active": state.active,
                "ceiling": state.ceiling,
                "http_version": state.http_version,
                "throttles": state.throttles,
            },
        )

    # -- reporting ------------------------------------------------------

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        return {
            origin: {
                "limit": state.limit,
                "ceiling": state.ceiling,
                "http_version": state.http_version,
                "active": state.active,
                "peak_active": state.peak_active,
                "throttles": state.throttles,
                "increases": state.increases,
                "decreases": state.decreases,
                "deferred": state.deferred,
            }
            for origin, state in self._origins.items()
        }

    def settings(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "initial": self._initial,
            "minimum": self._minimum,
            "maximum": self._maximum,
            "step": self._step,
            "success_threshold": self._success_threshold,
            "decrease_factor": self._decrease_factor,
            "cooldown": self._cooldown,
            "http1_connection_limit": self._connection_limit,
            "http1_active": self._http1_active,
            "http2_stream_limit": self._http2_stream_limit,
            "live_reserved_fraction": self._live_reserved_fraction,
        }


@dataclass
class _StablePoint:
    concurrency: int
    requests_per_second: float
    bytes_per_second: float
    p50_ttfb: float
    p95_ttfb: float
    error_rate: float


@dataclass
class _WindowObservation:
    started_at: float
    completed: int = 0
    response_bytes: int = 0
    throttles: int = 0
    errors: int = 0
    slow: int = 0
    live: int = 0
    background: int = 0
    peak_active: int = 0
    ttfb: collections.deque = field(
        default_factory=lambda: collections.deque(maxlen=2048)
    )
    stable_limit: int = 0
    stable_throughput: float = 0.0
    stable_p95: float = 0.0
    probe_from: int = 0
    backlog_samples: int = 0
    bad_utilized_windows: int = 0
    probe_utilized_windows: int = 0
    stable_point: Optional[_StablePoint] = None


class _WindowedAdaptiveConcurrencyController(_AdaptiveConcurrencyController):
    """Two-second, throughput-aware controller with bounded proportional steps."""

    def __init__(self, *args, window_seconds=2.0, **kwargs):
        super().__init__(*args, **kwargs)
        self._window_seconds = max(0.25, float(window_seconds))
        self._windows: Dict[str, _WindowObservation] = {}

    def _window(self, origin: str) -> _WindowObservation:
        window = self._windows.get(origin)
        if window is None:
            state = self._state(origin)
            window = _WindowObservation(
                started_at=self._clock(),
                stable_limit=state.limit,
            )
            self._windows[origin] = window
        return window

    @staticmethod
    def _percentile(values, percentile):
        ordered = sorted(values)
        if not ordered:
            return 0.0
        index = min(
            len(ordered) - 1,
            max(0, int(math.ceil(len(ordered) * percentile)) - 1),
        )
        return float(ordered[index])

    def on_outcome(
        self,
        origin: str,
        *,
        status_code: Optional[int] = None,
        error: Optional[BaseException] = None,
        latency_seconds: Optional[float] = None,
        slow_threshold_seconds: Optional[float] = None,
        ttfb_seconds: Optional[float] = None,
        response_bytes: int = 0,
        is_live: bool = False,
        queue_depth: int = 0,
    ) -> str:
        verdict = _classify_origin_outcome(status_code, error)
        if verdict == "neutral":
            return verdict
        slow = bool(
            verdict == "success"
            and latency_seconds is not None
            and slow_threshold_seconds is not None
            and latency_seconds >= slow_threshold_seconds
        )
        window = self._window(origin)
        now = self._clock()
        if (
            now - window.started_at > self._window_seconds * 2.0
        ):
            window = _WindowObservation(
                started_at=now,
                stable_limit=window.stable_limit,
                stable_throughput=window.stable_throughput,
                stable_p95=window.stable_p95,
                probe_from=window.probe_from,
                bad_utilized_windows=window.bad_utilized_windows,
                probe_utilized_windows=window.probe_utilized_windows,
                stable_point=window.stable_point,
            )
            self._windows[origin] = window
        window.completed += 1
        window.response_bytes += max(0, int(response_bytes))
        window.peak_active = max(
            window.peak_active,
            self._state(origin).active,
        )
        if queue_depth > 0:
            window.backlog_samples += 1
        if is_live:
            window.live += 1
        else:
            window.background += 1
        if ttfb_seconds is not None:
            window.ttfb.append(max(0.0, float(ttfb_seconds)))
        elif latency_seconds is not None:
            window.ttfb.append(max(0.0, float(latency_seconds)))
        if verdict == "throttle":
            window.throttles += 1
            self._state(origin).throttles += 1
        elif slow:
            window.slow += 1
        if self._clock() - window.started_at >= self._window_seconds:
            self._evaluate_window(origin, queue_depth)
        return "slow" if slow else verdict

    def _evaluate_window(self, origin: str, queue_depth: int) -> None:
        state = self._state(origin)
        window = self._window(origin)
        elapsed = max(self._window_seconds, self._clock() - window.started_at)
        completed = max(1, window.completed)
        requests_per_second = window.completed / elapsed
        throughput = window.response_bytes / elapsed
        p50 = self._percentile(window.ttfb, 0.50)
        p95 = self._percentile(window.ttfb, 0.95)
        throttle_ratio = window.throttles / completed
        error_ratio = (window.throttles + window.errors) / completed
        utilization = window.peak_active / max(1, state.limit)
        backlog_ratio = window.backlog_samples / completed
        eligible = (
            window.completed >= 4
            and utilization >= 0.75
            and backlog_ratio >= 0.25
        )
        action = "hold"
        can_decrease = (
            self._clock() - state.last_decrease >= self._cooldown
        )
        stable_point = window.stable_point
        stable_p95 = (
            stable_point.p95_ttfb
            if stable_point is not None
            else window.stable_p95
        )
        latency_regressed = (
            stable_p95 > 0
            and p95 > stable_p95 * 1.50
        )
        moderate_error = 0.05 <= error_ratio < 0.20
        bad_utilized_window = eligible and (
            latency_regressed or moderate_error
        )
        bad_windows = (
            window.bad_utilized_windows + 1
            if bad_utilized_window
            else 0
        )

        # Genuine overload responses are actionable immediately and may cross
        # the stable safety floor.
        if error_ratio >= 0.50 and window.completed >= 4 and can_decrease:
            state.limit = max(self._minimum, int(state.limit * 0.50))
            state.decreases += 1
            state.last_decrease = self._clock()
            action = "severe_decrease"
        elif throttle_ratio >= 0.20 and window.completed >= 4 and can_decrease:
            state.limit = max(self._minimum, int(state.limit * 0.65))
            state.decreases += 1
            state.last_decrease = self._clock()
            action = "overload_decrease"
        elif bad_windows >= 2 and can_decrease:
            stable_limit = (
                stable_point.concurrency
                if stable_point is not None
                else window.stable_limit or state.limit
            )
            safety_floor = max(
                self._minimum,
                int(math.ceil(stable_limit * 0.50)),
            )
            state.limit = max(
                safety_floor,
                min(state.limit - 1, int(state.limit * 0.85)),
            )
            state.decreases += 1
            state.last_decrease = self._clock()
            action = "moderate_decrease"
            bad_windows = 0
        elif (
            window.probe_from
            and window.stable_throughput > 0
            and throughput < window.stable_throughput * 0.90
            and eligible
            and can_decrease
        ):
            window.probe_utilized_windows += 1
            if window.probe_utilized_windows >= 2:
                state.limit = max(
                    self._minimum,
                    min(state.ceiling, window.probe_from),
                )
                state.decreases += 1
                state.last_decrease = self._clock()
                action = "probe_rollback"
            else:
                action = "probe_observing"
        elif (
            eligible
            and can_decrease
            and error_ratio < 0.02
            and window.slow == 0
            and (
                window.stable_throughput <= 0
                or throughput >= window.stable_throughput * 0.98
            )
            and (
                window.stable_p95 <= 0
                or p95 <= max(0.001, window.stable_p95) * 1.25
            )
            and state.limit < state.ceiling
        ):
            previous = state.limit
            state.limit = min(
                state.ceiling,
                state.limit + max(1, int(math.ceil(state.limit * 0.05))),
            )
            state.increases += 1
            action = "window_increase"
            window.probe_from = previous
            window.probe_utilized_windows = 0

        clean = eligible and error_ratio < 0.02 and window.slow == 0 and action not in {
            "probe_rollback",
            "severe_decrease",
            "overload_decrease",
            "moderate_decrease",
        }
        if action in {
            "severe_decrease",
            "overload_decrease",
            "moderate_decrease",
        }:
            window.stable_limit = state.limit
            window.stable_throughput = 0.0
            window.stable_p95 = 0.0
            window.probe_from = 0
            window.stable_point = None
        if clean and throughput >= window.stable_throughput:
            window.stable_limit = state.limit
            window.stable_throughput = throughput
            if p95 > 0:
                window.stable_p95 = p95
            window.stable_point = _StablePoint(
                concurrency=state.limit,
                requests_per_second=requests_per_second,
                bytes_per_second=throughput,
                p50_ttfb=p50,
                p95_ttfb=p95,
                error_rate=error_ratio,
            )
        if action != "hold":
            self._report(origin, state, action)
        record_stage(
            "broker.origin_window",
            elapsed * 1000.0,
            outcome=action,
            details={
                "origin": origin,
                "limit": state.limit,
                "active_peak": window.peak_active,
                "utilization": utilization,
                "backlog_ratio": backlog_ratio,
                "completed": window.completed,
                "live_completed": window.live,
                "background_completed": window.background,
                "requests_per_second": requests_per_second,
                "bytes_per_second": throughput,
                "p50_ttfb": p50,
                "p95_ttfb": p95,
                "error_rate": error_ratio,
                "eligible": eligible,
            },
        )

        self._windows[origin] = _WindowObservation(
            started_at=self._clock(),
            stable_limit=window.stable_limit or state.limit,
            stable_throughput=window.stable_throughput,
            stable_p95=window.stable_p95,
            probe_from=(
                window.probe_from
                if action in {"window_increase", "probe_observing"}
                else 0
            ),
            bad_utilized_windows=bad_windows,
            probe_utilized_windows=(
                window.probe_utilized_windows
                if action in {"window_increase", "probe_observing"}
                else 0
            ),
            stable_point=window.stable_point,
        )

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        snapshot = super().snapshot()
        for origin, row in snapshot.items():
            window = self._windows.get(origin)
            if window is not None:
                row.update(
                    {
                        "controller": "windowed_v2",
                        "stable_limit": window.stable_limit,
                        "stable_throughput": window.stable_throughput,
                        "window_completed": window.completed,
                    }
                )
        return snapshot

    def settings(self) -> Dict[str, Any]:
        settings = super().settings()
        settings.update(
            {
                "controller": "windowed_v2",
                "window_seconds": self._window_seconds,
            }
        )
        return settings


class _TransportLifecycleMetrics:
    """Aggregate supported httpcore trace events without retaining requests."""

    def __init__(self, enabled=False, *, clock=time.monotonic):
        self.enabled = bool(enabled)
        self._clock = clock
        self._counts = collections.Counter()
        self._duration_total = collections.Counter()
        self._connection_started = collections.OrderedDict()
        self._endpoints = collections.Counter()

    def trace_callback(self):
        started = {}

        async def trace(name, info):
            if not self.enabled:
                return
            now = self._clock()
            event = str(name)
            base, _, phase = event.rpartition(".")
            if phase == "started":
                started[base] = now
                self._counts[f"{base}.started"] += 1
            elif phase in {"complete", "failed"}:
                self._counts[f"{base}.{phase}"] += 1
                began = started.pop(base, None)
                if began is not None:
                    self._duration_total[base] += max(0.0, now - began)

            if event.endswith("connect_tcp.complete"):
                self._counts["tcp_connections_opened"] += 1
                stream = info.get("return_value") or info.get("network_stream")
                if stream is not None:
                    self._connection_started[id(stream)] = now
                    self._connection_started.move_to_end(id(stream))
                    while len(self._connection_started) > 4096:
                        self._connection_started.popitem(last=False)
                    try:
                        endpoint = stream.get_extra_info("server_addr")
                    except (AttributeError, OSError):
                        endpoint = None
                    if endpoint:
                        self._endpoints[str(endpoint)] += 1
                        if len(self._endpoints) > 256:
                            for stale, _count in self._endpoints.most_common()[
                                128:
                            ]:
                                del self._endpoints[stale]
            elif event.endswith("start_tls.complete"):
                self._counts["tls_handshakes"] += 1
            elif event.endswith("send_request_headers.started"):
                self._counts["requests_started"] += 1
            elif event.endswith("close.complete"):
                stream = info.get("network_stream")
                opened = (
                    self._connection_started.pop(id(stream), None)
                    if stream is not None
                    else None
                )
                if opened is not None:
                    self._counts["connections_closed"] += 1
                    self._duration_total["connection_lifetime"] += max(
                        0.0,
                        now - opened,
                    )
            if "resolve" in event and phase == "complete":
                self._counts["dns_resolutions"] += 1
            if (
                phase == "failed"
                and ("connect" in base or "tls" in base)
            ):
                self._counts["connection_establishment_failures"] += 1

        return trace

    def snapshot(self):
        now = self._clock()
        while self._connection_started:
            _key, opened = next(iter(self._connection_started.items()))
            if now - opened <= 3600.0:
                break
            self._connection_started.popitem(last=False)
        requests = self._counts.get("requests_started", 0)
        opened = self._counts.get("tcp_connections_opened", 0)
        result = dict(self._counts)
        result["keepalive_reuses"] = max(0, requests - opened)
        result["requests_per_connection"] = (
            requests / opened if opened else 0.0
        )
        result["duration_seconds"] = dict(self._duration_total)
        result["cdn_endpoints"] = dict(self._endpoints.most_common(16))
        result["observed_open_connections"] = len(self._connection_started)
        result["max_observed_connection_age_seconds"] = max(
            (now - opened for opened in self._connection_started.values()),
            default=0.0,
        )
        result["enabled"] = self.enabled
        return result


_httpcore_stream_reset_installed = False


def _install_httpcore_stream_reset() -> bool:
    """Reset HTTP/2 streams that httpcore abandons before they complete.

    httpcore 1.0.x frees its stream semaphore when a response is closed early
    (timeout, cancellation, read error) but never resets the stream, so h2
    keeps counting it as open. Every abandoned request therefore leaks one of
    the server's concurrent-stream slots, and DATA that later arrives for it
    is dropped without returning connection flow-control credit. Once enough
    leak, each new request on the connection fails with
    "Max outbound streams is 100, 100 open" until the connection closes.

    Resetting the stream closes it in h2 immediately; the RST_STREAM frame is
    flushed with the connection's next write, and h2 acknowledges any late
    DATA on reset streams itself. Pure Python and idempotent; returns False
    when the installed httpcore does not have the expected internals.
    """
    global _httpcore_stream_reset_installed
    if _httpcore_stream_reset_installed:
        return True
    try:
        from httpcore._async import http2 as httpcore_http2
        import h2.errors
        import h2.exceptions
    except ImportError:
        return False
    connection_cls = getattr(httpcore_http2, "AsyncHTTP2Connection", None)
    original = getattr(connection_cls, "_response_closed", None)
    if original is None:
        return False
    if getattr(original, "_autoortho_stream_reset", False):
        _httpcore_stream_reset_installed = True
        return True

    async def _response_closed(self, stream_id: int) -> None:
        try:
            stream = self._h2_state.streams.get(stream_id)
            if stream is not None and not stream.closed:
                self._h2_state.reset_stream(
                    stream_id,
                    error_code=h2.errors.ErrorCodes.CANCEL,
                )
        except (AttributeError, h2.exceptions.ProtocolError):
            pass
        await original(self, stream_id)

    _response_closed._autoortho_stream_reset = True
    connection_cls._response_closed = _response_closed
    _httpcore_stream_reset_installed = True
    return True


# ---------------------------------------------------------------------------
# HTTP clients
# ---------------------------------------------------------------------------
#
# httpx is pure Python: one broker's event loop spent most of a CPU core on
# it at about 200 tiles a second. curl_cffi drives libcurl (HTTP/2 in C, a
# browser's TLS fingerprint): several times the requests per core and a lower
# time to first byte from tile CDNs. It is used when installed; httpx stays
# the fallback and the transport tests inject.

HTTP_CLIENTS = ("auto", "curl", "httpx")
CURL_IMPERSONATE = "chrome"


def curl_available() -> bool:
    try:
        import curl_cffi.requests  # noqa: F401
    except Exception:
        return False
    return True


def resolve_http_client(choice: str, transport: Any = None) -> str:
    """The client a broker uses: an injected transport means httpx."""
    if transport is not None:
        return "httpx"
    choice = str(choice or "auto").strip().lower()
    if choice not in HTTP_CLIENTS:
        choice = "auto"
    if choice in ("auto", "curl") and curl_available():
        return "curl"
    if choice == "curl":
        log.warning("curl_cffi is not installed; the broker uses httpx")
    return "httpx"


class _CurlResponse:
    """The parts of an httpx streaming response the broker reads."""

    __slots__ = ("status_code", "headers", "http_version", "history", "_content")

    def __init__(self, status_code, headers, http_version, content):
        self.status_code = int(status_code)
        self.headers = headers
        self.http_version = http_version
        self.history = ()
        self._content = content

    async def aiter_bytes(self):
        if self._content:
            yield self._content


def _curl_http_version(value) -> str:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return "HTTP/1.1"
    if number in (3, 4, 5):
        return "HTTP/2"
    if number in (30, 31):
        return "HTTP/3"
    return "HTTP/1.1"


class _CurlTransport:
    """One curl_cffi session shared by the broker's request workers."""

    def __init__(self, max_clients: int, max_response_bytes: int):
        from curl_cffi.requests import AsyncSession

        self._session = AsyncSession(
            impersonate=CURL_IMPERSONATE,
            max_clients=max(1, int(max_clients)),
        )
        self._max_response_bytes = int(max_response_bytes)

    def stream(self, method, url, headers, timeout):
        return self._request(method, url, headers, timeout)

    @contextlib.asynccontextmanager
    async def _request(self, method, url, headers, timeout):
        from curl_cffi.requests import exceptions as curl_errors

        try:
            resp = await self._session.request(
                method,
                url,
                headers=dict(headers or {}),
                timeout=(max(0.1, float(timeout.connect)), max(0.1, float(timeout.read))),
                allow_redirects=True,
                max_redirects=8,
            )
        except curl_errors.Timeout as exc:
            raise BrokerTimeoutError(f"curl: {exc}") from exc
        except (curl_errors.RequestException, curl_errors.CurlError) as exc:
            raise BrokerTransportError(f"curl: {exc}") from exc
        content = resp.content or b""
        if len(content) > self._max_response_bytes:
            raise ResponseTooLargeError(
                f"response body exceeded bound of {self._max_response_bytes} bytes"
            )
        headers_out = {str(k).lower(): v for k, v in resp.headers.items()}
        yield _CurlResponse(
            resp.status_code,
            headers_out,
            _curl_http_version(getattr(resp, "http_version", None)),
            content,
        )

    async def aclose(self) -> None:
        try:
            await self._session.close()
        except Exception:
            log.debug("Closing the curl session failed", exc_info=True)


def _is_stream_capacity_error(exc: BaseException) -> bool:
    """True when the local HTTP/2 stack had no free stream for the request."""
    current: Optional[BaseException] = exc
    for _depth in range(4):
        if current is None:
            return False
        if h2 is not None:
            too_many = getattr(
                getattr(h2, "exceptions", None),
                "TooManyStreamsError",
                None,
            )
            if too_many is not None and isinstance(current, too_many):
                return True
        if "Max outbound streams" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False


class _ByteRateLimiter:
    """Token bucket for downloaded bytes, shared by every request.

    Holds at most a quarter second of bytes, so bursts stay short; a body
    chunk larger than the bucket waits for the tokens it lacks.
    """

    def __init__(self, bytes_per_second: float, *, clock=time.monotonic, sleep=None):
        self.rate = float(bytes_per_second)
        self.capacity = max(64 * 1024.0, self.rate * 0.25)
        self._tokens = self.capacity
        self._clock = clock
        self._stamp = clock()
        self._sleep = sleep or asyncio.sleep
        self._lock = asyncio.Lock()

    def set_rate(self, bytes_per_second: float) -> None:
        self._refill()
        self.rate = float(bytes_per_second)
        self.capacity = max(64 * 1024.0, self.rate * 0.25)
        self._tokens = min(self._tokens, self.capacity)

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(
            self.capacity, self._tokens + (now - self._stamp) * self.rate
        )
        self._stamp = now

    async def consume(self, size: int) -> None:
        async with self._lock:
            self._refill()
            self._tokens -= size
            if self._tokens < 0:
                await self._sleep(-self._tokens / self.rate)
                self._refill()

    def try_spare_bytes(self, requested: int) -> int:
        """On the broker event loop only. Never queue behind an imagery read.

        Retain at least 80% of the burst for imagery. A lost or expired
        allowance is deliberately never refunded into a new rate epoch.
        """
        if self._lock.locked() or requested <= 0:
            return 0
        self._refill()
        n = int(max(0, min(requested, self.rate * .05,
                           self._tokens - .8 * self.capacity)))
        self._tokens -= n
        return n


class _Slowdown:
    """Whether images take longer to arrive than on a free line.

    3D scenery uses the same line and may fill it. Only this shows that the
    two compete, whatever the line can carry. Each host is compared with its
    own best time, which slowly gives way when the host itself gets slower.
    """
    FACTOR, MARGIN = 1.5, 0.03  # Slow: this many times the best, plus seconds.
    LEAST = 4  # Requests within SPAN seconds before they say anything.
    SPAN = 1.0
    DRIFT = 300.0  # The best time grows by a factor of e in this many seconds.
    SMALL = 4096  # Bytes. The placeholder for a missing image arrives sooner.

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._running: Dict[int, tuple] = {}
        self._ended: collections.deque = collections.deque(maxlen=512)
        self._hosts: Dict[str, list] = {}  # [best seconds, since, times being collected]
        self._ids = itertools.count()

    def begin(self, origin: str) -> int:
        ident = next(self._ids)
        self._running[ident] = (origin, self._clock())
        return ident

    def end(self, ident: int, size: int = 0) -> None:
        origin, started = self._running.pop(ident)
        if size < self.SMALL:
            return
        now = self._clock()
        seconds = now - started
        allowed = self._allowed(origin, now)
        if allowed is not None:
            self._ended.append((now, seconds > allowed))
        host = self._hosts.setdefault(origin, [None, now, []])
        host[2].append(seconds)
        if len(host[2]) >= 8:
            typical = sorted(host[2])[len(host[2]) // 2]
            host[2].clear()
            if host[0] is not None:
                typical = min(typical, host[0] * math.exp((now - host[1]) / self.DRIFT))
            host[0], host[1] = typical, now

    def _allowed(self, origin: str, now: float) -> Optional[float]:
        best, since, _ = self._hosts.get(origin) or (None, now, None)
        if best is None:
            return None
        return self.FACTOR * best * math.exp((now - since) / self.DRIFT) + self.MARGIN

    def slow(self) -> bool:
        now = self._clock()
        votes = [late for at, late in self._ended if now - at <= self.SPAN]
        # On a full line the ends themselves come late.
        for origin, started in self._running.values():
            allowed = self._allowed(origin, now)
            if allowed is not None and now - started > allowed:
                votes.append(True)
        return len(votes) >= self.LEAST and 2 * sum(votes) > len(votes)


class _BrokerCore:
    """Owns the httpx client, priority queue and coalescing/cancellation state."""

    def __init__(
        self,
        *,
        max_concurrency: int,
        max_connections: int,
        max_response_bytes: int,
        reply_cb: ReplyCallback,
        transport: Any = None,
        adaptive: Optional[Dict[str, Any]] = None,
        transport_trace: bool = False,
        max_bytes_per_second: float = 0.0,
        http_client: str = "auto",
    ):
        self.http_client = resolve_http_client(http_client, transport)
        _require_dependencies(require_http2=transport is None and self.http_client == "httpx")
        if (
            transport is None
            and self.http_client == "httpx"
            and not _install_httpcore_stream_reset()
        ):
            log.warning(
                "httpcore internals changed; abandoned HTTP/2 streams will "
                "not be reset"
            )
        self._client = None
        if self.http_client == "httpx":
            limits = httpx.Limits(
                max_connections=max_connections,
                max_keepalive_connections=max_connections,
            )
            client_kwargs: Dict[str, Any] = {
                "http2": transport is None,
                # Match requests.get(), which historically followed imagery
                # provider redirects. Several providers redirect HTTP tile URLs
                # to HTTPS and must not be reported as failed with a 301/302.
                "follow_redirects": True,
                "limits": limits,
            }
            if transport is not None:
                client_kwargs["transport"] = transport
            self._client = httpx.AsyncClient(**client_kwargs)
        self._curl = (
            _CurlTransport(max_concurrency, max_response_bytes)
            if self.http_client == "curl" else None
        )
        log.info("Broker HTTP client: %s", self.http_client)
        self._max_response_bytes = max_response_bytes
        self._max_concurrency = max(1, int(max_concurrency))
        self._max_connections = max(1, int(max_connections))
        self._reply_cb = reply_cb
        self._queue = _AsyncIndexedPriorityQueue()
        self._seq = itertools.count()
        self._entries: Dict[tuple, _CoalescedEntry] = {}
        self._by_request_id: Dict[str, _CoalescedEntry] = {}
        self._workers: list = []
        self._stopping = False
        self._active_requests = 0
        self.slowdown = _Slowdown()
        self._transport_metrics = _TransportLifecycleMetrics(
            transport_trace
        )
        # [limits] bandwidth_mbps: bodies are read no faster than this, so
        # TCP flow control slows the servers down too.
        self._rate = (
            _ByteRateLimiter(max_bytes_per_second)
            if max_bytes_per_second and max_bytes_per_second > 0
            else None
        )

        adaptive_kwargs = dict(adaptive or {})
        adaptive_kwargs.setdefault("maximum", self._max_concurrency)
        adaptive_kwargs.setdefault("connection_limit", self._max_connections)
        if transport is None:
            adaptive_kwargs.setdefault(
                "http2_stream_limit", DEFAULT_HTTP2_STREAM_LIMIT
            )
        adaptive_kwargs.setdefault(
            "live_reserved_fraction", DEFAULT_RESERVED_LIVE_FRACTION
        )
        adaptive_kwargs["maximum"] = min(
            self._max_concurrency, max(1, int(adaptive_kwargs["maximum"]))
        )
        windowed = bool(adaptive_kwargs.pop("windowed", False))
        controller = (
            _WindowedAdaptiveConcurrencyController
            if windowed
            else _AdaptiveConcurrencyController
        )
        self._limiter = controller(**adaptive_kwargs)
        # Entries waiting for a permit on their origin. They are parked here
        # rather than blocking a worker, so a saturated (or throttled)
        # provider can never starve the other origins.
        self._backlog: Dict[str, list] = {}

    async def start(self) -> None:
        self._workers = [asyncio.create_task(self._worker_loop()) for _ in range(self._max_concurrency)]

    def configure(
        self,
        *,
        origin_max_concurrency: Optional[int] = None,
        max_bytes_per_second: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Change the live levers: the per-origin ceiling and the rate.

        The ceiling cannot exceed the worker count the broker started with.
        A rate of 0 removes the bandwidth limit.
        """
        applied: Dict[str, Any] = {}
        if origin_max_concurrency is not None:
            ceiling = max(1, min(self._max_concurrency, int(origin_max_concurrency)))
            applied["origin_max_concurrency"] = self._limiter.set_maximum(ceiling)
            for origin in list(self._backlog):
                self._resume_waiting_origins(origin)
        if max_bytes_per_second is not None:
            rate = max(0.0, float(max_bytes_per_second))
            if rate <= 0:
                self._rate = None
            elif self._rate is None:
                self._rate = _ByteRateLimiter(rate)
            else:
                self._rate.set_rate(rate)
            applied["max_bytes_per_second"] = rate
        if applied:
            log.info("Broker levers: %s", applied)
        return applied

    async def stop(self) -> None:
        self._stopping = True
        for entry in list(self._entries.values()):
            if entry.task is not None and not entry.task.done():
                entry.task.cancel()
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        # Queued and parked entries never started a task, so nothing else will
        # ever answer their waiters: settle them here instead of letting the
        # client sit until its deadline expires.
        for entry in list(self._entries.values()):
            await self._fail_waiters(
                entry,
                "BrokerShutdownError",
                "broker is shutting down",
            )
        self._entries.clear()
        self._backlog.clear()
        if self._client is not None:
            await self._client.aclose()
        if self._curl is not None:
            await self._curl.aclose()

    async def _fail_waiters(
        self, entry: _CoalescedEntry, error_type: str, message: str
    ) -> None:
        for request_id in list(entry.waiters):
            identity = entry.waiters.pop(request_id, None)
            if identity is None:
                continue
            self._by_request_id.pop(request_id, None)
            await self._reply_cb(identity, {
                "type": "ERROR", "id": request_id,
                "error": {"type": error_type, "message": message},
            })

    async def submit(
        self,
        *,
        identity: bytes,
        request_id: str,
        method: str,
        url: str,
        headers: Dict[str, str],
        priority: int,
        timeout: RequestTimeout,
    ) -> None:
        if self._stopping:
            await self._reply_cb(identity, {
                "type": "ERROR", "id": request_id,
                "error": {"type": "BrokerShutdownError", "message": "broker is shutting down"},
            })
            return

        key = _dedupe_key(method, url, headers)
        entry = self._entries.get(key)
        if entry is not None and not entry.cancelled:
            entry.waiters[request_id] = identity
            self._by_request_id[request_id] = entry
            if priority < entry.priority and not entry.started:
                entry.priority = priority
                entry.priority_revision += 1
                queued = (
                    entry.priority,
                    entry.seq,
                    entry.priority_revision,
                    entry,
                )
                if entry.parked:
                    heapq.heappush(
                        self._backlog.setdefault(entry.origin, []),
                        queued,
                    )
                    self._compact_backlog(entry.origin)
                else:
                    self._queue.put_nowait(queued)
            log.debug("Coalesced request %s into existing entry for %s", request_id, url)
            if entry.started:
                await self._reply_cb(
                    identity,
                    {"type": "STARTED", "id": request_id},
                )
            return

        entry = _CoalescedEntry(
            key=key,
            method=method,
            url=url,
            headers=dict(headers),
            priority=priority,
            timeout=timeout,
            origin=_origin_key(url),
            seq=next(self._seq),
        )
        entry.waiters[request_id] = identity
        self._entries[key] = entry
        self._by_request_id[request_id] = entry
        self._queue.put_nowait(
            (priority, entry.seq, entry.priority_revision, entry)
        )

    async def cancel(self, request_id: Optional[str]) -> None:
        if not request_id:
            return
        entry = self._by_request_id.pop(request_id, None)
        if entry is None:
            return

        identity = entry.waiters.pop(request_id, None)
        if identity is not None:
            await self._reply_cb(identity, {
                "type": "ERROR", "id": request_id,
                "error": {"type": "BrokerCancelledError", "message": "request was cancelled"},
            })

        if entry.waiters:
            # Other callers are still waiting on this coalesced request; keep it alive.
            return

        entry.cancelled = True
        self._queue.remove(entry.key)
        self._unpark(entry)
        if entry.task is not None and not entry.task.done():
            entry.task.cancel()
        self._entries.pop(entry.key, None)

    async def reprioritize(
        self,
        request_id: Optional[str],
        priority: int,
    ) -> bool:
        if not request_id:
            return False
        entry = self._by_request_id.get(request_id)
        if (
            entry is None
            or entry.cancelled
            or entry.started
            or int(priority) >= entry.priority
        ):
            return False
        entry.priority = int(priority)
        entry.priority_revision += 1
        queued = (
            entry.priority,
            entry.seq,
            entry.priority_revision,
            entry,
        )
        if entry.parked:
            heapq.heappush(
                self._backlog.setdefault(entry.origin, []),
                queued,
            )
            self._compact_backlog(entry.origin)
        else:
            self._queue.put_nowait(queued)
        return True

    # -- per-origin admission --------------------------------------------

    def _park(self, entry: _CoalescedEntry) -> None:
        """Hold *entry* until its origin has a free permit.

        Called only after `try_acquire` failed. Nothing awaits between that
        check and this append, so the permit state cannot change underneath
        us and a wakeup can never be lost: the eventual `release` for the
        origin is what re-queues this entry.
        """
        entry.parked = True
        heapq.heappush(
            self._backlog.setdefault(entry.origin, []),
            (
                entry.priority,
                entry.seq,
                entry.priority_revision,
                entry,
            ),
        )
        self._compact_backlog(entry.origin)
        self._limiter.note_deferred(entry.origin)
        profile_gauge("broker.origin_backlog", self._backlog_depth())

    def _unpark(self, entry: _CoalescedEntry) -> None:
        if not entry.parked:
            return
        entry.parked = False
        backlog = self._backlog.get(entry.origin)
        if backlog is None:
            return
        if not any(
            queued_entry is not entry
            and queued_entry.parked
            and not queued_entry.cancelled
            for _priority, _seq, revision, queued_entry in backlog
            if revision == queued_entry.priority_revision
        ):
            self._backlog.pop(entry.origin, None)

    def _resume_origin(self, origin: str) -> None:
        backlog = self._backlog.get(origin)
        if not backlog:
            return
        slots = self._limiter.available(origin)
        background_slots = self._limiter.available(origin, live=False)
        while backlog and slots > 0:
            _priority, _seq, revision, entry = heapq.heappop(backlog)
            if (
                revision != entry.priority_revision
                or not entry.parked
                or entry.cancelled
                or not entry.waiters
            ):
                continue
            if not self._is_live(entry):
                if background_slots <= 0:
                    # The heap is priority ordered: everything left is
                    # background work, and only live-reserved permits remain.
                    heapq.heappush(
                        backlog,
                        (_priority, _seq, revision, entry),
                    )
                    break
                background_slots -= 1
            entry.parked = False
            self._queue.put_nowait(
                (
                    entry.priority,
                    entry.seq,
                    entry.priority_revision,
                    entry,
                )
            )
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
        active = sum(
            entry.parked
            and not entry.cancelled
            and bool(entry.waiters)
            and revision == entry.priority_revision
            for _priority, _seq, revision, entry in backlog
        )
        if len(backlog) <= max(32, active * 2):
            return
        backlog[:] = [
            item
            for item in backlog
            if (
                item[2] == item[3].priority_revision
                and item[3].parked
                and not item[3].cancelled
                and item[3].waiters
            )
        ]
        heapq.heapify(backlog)

    @staticmethod
    def _is_live(entry: _CoalescedEntry) -> bool:
        return entry.priority < DEFAULT_LIVE_PRIORITY_THRESHOLD

    def _requeue_after_stream_capacity(self, entry: _CoalescedEntry) -> None:
        # The entry stayed registered while it waited, so new submissions
        # coalesced onto it and cancellations already pruned its waiters.
        if (
            self._stopping
            or entry.cancelled
            or not entry.waiters
            or self._entries.get(entry.key) is not entry
        ):
            if not entry.waiters and self._entries.get(entry.key) is entry:
                self._entries.pop(entry.key, None)
            return
        entry.priority_revision += 1
        self._queue.put_nowait(
            (entry.priority, entry.seq, entry.priority_revision, entry)
        )

    def _backlog_depth(self) -> int:
        return sum(
            entry.parked and not entry.cancelled and bool(entry.waiters)
            for entry in self._entries.values()
        )

    def spare_mesh_bytes(self, requested: int, share: bool = False) -> int:
        # This is a local credit only. No mesh URL or transfer ever enters
        # the imagery queue, retry logic, origin windows or alternate routes.
        # Images that queue get all of the line. share: images in flight are
        # fine, and the parent lowers the speed when they get slower.
        if self._queue.qsize() or self._backlog or not 0 < requested <= MAX_MESH_CREDIT:
            return 0
        if not share and (self._entries or self._active_requests):
            return 0
        return self._rate.try_spare_bytes(requested) if self._rate else requested

    def stats(self) -> Dict[str, Any]:
        """Server-side counters, returned to clients via the STATS message."""
        entries = tuple(self._entries.values())
        active_live = sum(
            entry.started
            and entry.priority < DEFAULT_LIVE_PRIORITY_THRESHOLD
            for entry in entries
        )
        active_background = sum(
            entry.started
            and entry.priority >= DEFAULT_LIVE_PRIORITY_THRESHOLD
            for entry in entries
        )
        parked_live = sum(
            entry.parked
            and entry.priority < DEFAULT_LIVE_PRIORITY_THRESHOLD
            for entry in entries
        )
        parked_background = sum(
            entry.parked
            and entry.priority >= DEFAULT_LIVE_PRIORITY_THRESHOLD
            for entry in entries
        )
        return {
            "active_requests": self._active_requests,
            "active_live_requests": active_live,
            "active_background_requests": active_background,
            "parked_live_requests": parked_live,
            "parked_background_requests": parked_background,
            "available_background_permits": max(
                0, self._max_concurrency - self._active_requests
            ),
            "queue_depth": self._queue.qsize(),
            "backlog_depth": self._backlog_depth(),
            "entries": len(self._entries),
            "max_concurrency": self._max_concurrency,
            "adaptive": self._limiter.settings(),
            "origins": self._limiter.snapshot(),
            "transport": self._transport_metrics.snapshot(),
        }

    async def _worker_loop(self) -> None:
        while True:
            _priority, _seq, revision, entry = await self._queue.get()
            acquired = False
            try:
                if (
                    revision != entry.priority_revision
                    or entry.cancelled
                    or not entry.waiters
                    or entry.started
                ):
                    continue
                if not self._limiter.try_acquire(
                    entry.origin,
                    live=self._is_live(entry),
                ):
                    self._park(entry)
                    continue
                acquired = True
                record_stage(
                    "broker.queue_wait",
                    (time.monotonic() - entry.queued_at) * 1000.0,
                    details={
                        "priority": entry.priority,
                        "waiters": len(entry.waiters),
                        "origin": entry.origin,
                    },
                )
                entry.started = True
                for request_id, identity in list(entry.waiters.items()):
                    if request_id not in entry.waiters:
                        continue
                    await self._reply_cb(
                        identity,
                        {"type": "STARTED", "id": request_id},
                    )
                entry.task = asyncio.create_task(self._execute(entry))
                try:
                    await entry.task
                except asyncio.CancelledError:
                    if self._stopping:
                        raise
            except asyncio.CancelledError:
                raise
            finally:
                entry.task = None
                if acquired:
                    self._limiter.release(entry.origin)
                    self._resume_waiting_origins(entry.origin)
                self._queue.task_done()

    async def _execute(self, entry: _CoalescedEntry) -> None:
        message: Optional[Dict[str, Any]] = None
        body: Optional[bytes] = None
        request_started = time.monotonic()
        outcome = "ok"
        requeue_delay: Optional[float] = None
        arrived = 0
        timing = self.slowdown.begin(entry.origin)
        self._active_requests += 1
        profile_gauge("broker.active_requests", self._active_requests)
        try:
            timeout = None
            if self._curl is None:
                timeout = httpx.Timeout(
                    connect=entry.timeout.connect,
                    read=entry.timeout.read,
                    write=entry.timeout.write,
                    pool=entry.timeout.pool,
                )
            # httpx timeouts are inactivity limits for individual socket phases.
            # A server that continuously trickles bytes can otherwise keep a
            # coalesced request alive indefinitely as new waiters join it.
            async with asyncio.timeout(entry.timeout.total_seconds()):
                extensions = None
                if self._transport_metrics.enabled:
                    extensions = {
                        "trace": self._transport_metrics.trace_callback()
                    }
                if self._curl is not None:
                    stream = self._curl.stream(
                        entry.method, entry.url, entry.headers, entry.timeout
                    )
                else:
                    stream = self._client.stream(
                        entry.method,
                        entry.url,
                        headers=entry.headers,
                        timeout=timeout,
                        extensions=extensions,
                    )
                async with stream as resp:
                    headers_received = time.monotonic()
                    observed_versions = [
                        history.http_version
                        for history in resp.history
                    ] + [resp.http_version]
                    observed_version = (
                        "HTTP/1.1"
                        if any(
                            str(version).upper().startswith("HTTP/1")
                            for version in observed_versions
                        )
                        else resp.http_version
                    )
                    self._limiter.note_http_version(
                        entry.origin,
                        observed_version,
                        self._max_connections,
                    )
                    record_stage(
                        "broker.time_to_first_byte",
                        (headers_received - request_started) * 1000.0,
                        outcome="ok" if resp.status_code < 400 else "failed",
                        details={
                            "status_code": resp.status_code,
                            "http_version": resp.http_version,
                        },
                    )
                    content_length = resp.headers.get("content-length")
                    if content_length is not None and int(content_length) > self._max_response_bytes:
                        raise ResponseTooLargeError(
                            f"response Content-Length {content_length} exceeds bound {self._max_response_bytes}"
                        )
                    chunks = []
                    total = 0
                    body_started = time.monotonic()
                    async for chunk in resp.aiter_bytes():
                        if self._rate is not None:
                            await self._rate.consume(len(chunk))
                        total += len(chunk)
                        if total > self._max_response_bytes:
                            raise ResponseTooLargeError(
                                f"response body exceeded bound of {self._max_response_bytes} bytes"
                            )
                        chunks.append(chunk)
                    record_stage(
                        "broker.body_read",
                        (time.monotonic() - body_started) * 1000.0,
                        details={
                            "response_bytes": total,
                            "http_version": resp.http_version,
                        },
                    )
                    body = b"".join(chunks)
                    arrived = total if resp.status_code == 200 else 0
                    self._limiter.on_outcome(
                        entry.origin,
                        status_code=resp.status_code,
                        latency_seconds=(
                            time.monotonic() - request_started
                        ),
                        slow_threshold_seconds=max(
                            1.0,
                            entry.timeout.read,
                        ),
                        ttfb_seconds=headers_received - request_started,
                        response_bytes=total,
                        is_live=(
                            entry.priority
                            < DEFAULT_LIVE_PRIORITY_THRESHOLD
                        ),
                        queue_depth=self._queue.qsize(),
                    )
                    # The body travels in its own zmq frame; only the (small)
                    # metadata is msgpack-encoded.
                    message = {
                        "type": "RESPONSE",
                        "status_code": resp.status_code,
                        "headers": dict(resp.headers),
                        "content_length": len(body),
                    }
        except asyncio.CancelledError:
            outcome = "cancelled"
            # Cancelled either because the last waiter unsubscribed (waiters
            # is already empty -- nobody to notify) or because the broker is
            # shutting down while waiters are still pending (notify them).
            await self._fail_waiters(
                entry, "BrokerShutdownError", "broker is shutting down"
            )
            self._entries.pop(entry.key, None)
            raise
        except TimeoutError:
            outcome = "failed"
            error = BrokerTimeoutError(
                "provider request exceeded its absolute timeout"
            )
            self._limiter.on_outcome(
                entry.origin,
                error=error,
                is_live=(
                    entry.priority < DEFAULT_LIVE_PRIORITY_THRESHOLD
                ),
                queue_depth=self._queue.qsize(),
            )
            message = {
                "type": "ERROR",
                "error": {
                    "type": "BrokerTimeoutError",
                    "message": str(error),
                },
            }
        except Exception as exc:
            if (
                _is_stream_capacity_error(exc)
                and entry.stream_capacity_retries < _STREAM_CAPACITY_RETRIES
                and not self._stopping
            ):
                # The request never left this process: the connection's
                # stream table was full. Re-queue it locally instead of
                # failing the chunk or penalising the provider.
                entry.stream_capacity_retries += 1
                entry.started = False
                requeue_delay = (
                    _STREAM_CAPACITY_RETRY_DELAY
                    * entry.stream_capacity_retries
                )
                outcome = "deferred"
            else:
                outcome = "failed"
                self._limiter.on_outcome(
                    entry.origin,
                    error=exc,
                    is_live=(
                        entry.priority < DEFAULT_LIVE_PRIORITY_THRESHOLD
                    ),
                    queue_depth=self._queue.qsize(),
                )
                detail = str(exc) or repr(exc)
                message = {
                    "type": "ERROR",
                    "error": {
                        "type": type(exc).__name__,
                        "message": f"{type(exc).__name__}: {detail}",
                    },
                }
        finally:
            if requeue_delay is None:
                self._entries.pop(entry.key, None)
            self.slowdown.end(timing, arrived)
            self._active_requests = max(0, self._active_requests - 1)
            profile_gauge("broker.active_requests", self._active_requests)
            profile_gauge("broker.queue_depth", self._queue.qsize())
            profile_gauge(
                f"broker.origin_limit.{entry.origin}",
                self._limiter.limit_for(entry.origin),
            )
            record_stage(
                "broker.http_request",
                (time.monotonic() - request_started) * 1000.0,
                outcome=outcome,
                details={
                    "priority": entry.priority,
                    "waiters": len(entry.waiters),
                    "origin": entry.origin,
                },
            )

        if requeue_delay is not None:
            asyncio.get_running_loop().call_later(
                requeue_delay,
                self._requeue_after_stream_capacity,
                entry,
            )
            return

        if message is not None:
            for request_id, identity in dict(entry.waiters).items():
                self._by_request_id.pop(request_id, None)
                out = dict(message)
                out["id"] = request_id
                await self._reply_cb(identity, out, body)
            entry.waiters.clear()


# ---------------------------------------------------------------------------
# Server-side: zmq ROUTER message dispatch
# ---------------------------------------------------------------------------

class _RouterServer:
    """Binds/owns the ROUTER socket and dispatches decoded messages to `_BrokerCore`."""

    # How often the receive loop looks at the stop flag while idle.
    _STOP_POLL_SECONDS = 0.5

    def __init__(self, *, router, token: str, config: Dict[str, Any], transport: Any = None):
        self._router = router
        self._token = token
        self._max_request_bytes = int(config.get("max_request_bytes", DEFAULT_MAX_REQUEST_BYTES))
        self._stop_event = asyncio.Event()
        self._handlers = set()
        self._core = _BrokerCore(
            max_concurrency=config.get("max_concurrency", DEFAULT_MAX_CONCURRENCY),
            max_connections=config.get("max_connections", DEFAULT_MAX_CONNECTIONS),
            max_response_bytes=config.get("max_response_bytes", DEFAULT_MAX_RESPONSE_BYTES),
            reply_cb=self._send,
            transport=transport,
            adaptive=config.get("adaptive"),
            transport_trace=bool(config.get("transport_trace", False)),
            max_bytes_per_second=float(config.get("max_bytes_per_second", 0) or 0),
            http_client=str(config.get("http_client", "auto")),
        )

    async def _send(
        self,
        identity: bytes,
        message: Dict[str, Any],
        body: Optional[bytes] = None,
    ) -> None:
        """Send one reply: metadata frame, plus a body frame when present.

        ``copy=False`` hands the already-materialised body buffer to zmq
        without copying it again, which is the whole point of keeping the
        JPEG out of the msgpack envelope.
        """
        try:
            frames = [identity, _encode(message)]
            if message.get("type") == "RESPONSE":
                frames.append(body if body is not None else b"")
            await self._router.send_multipart(frames, copy=False)
        except Exception:
            log.debug("Failed to send broker reply to client", exc_info=True)

    async def run(self) -> None:
        await self._core.start()
        # One receive stays pending across the idle stop checks. Cancelling
        # it on a timeout (asyncio.wait_for) dropped any message zmq had
        # already handed to it: a lost REQUEST left its chunk waiting out the
        # client's queue timeout (12 s for a live read) before a retry.
        recv = None
        try:
            while not self._stop_event.is_set():
                if recv is None:
                    recv = asyncio.ensure_future(self._router.recv_multipart())
                done, _pending = await asyncio.wait(
                    {recv}, timeout=self._STOP_POLL_SECONDS
                )
                if not done:
                    continue
                frames, recv = recv.result(), None
                if len(frames) != 2:
                    log.warning(
                        "Dropping broker message with %d frames (expected 2)",
                        len(frames),
                    )
                    continue
                identity, raw = frames
                # The loop holds tasks only weakly: keep each handler alive
                # until it finishes.
                task = asyncio.create_task(self._handle_message(identity, raw))
                self._handlers.add(task)
                task.add_done_callback(self._handlers.discard)
        finally:
            if recv is not None:
                recv.cancel()
            await self._core.stop()
            self._router.close(0)

    async def _handle_message(self, identity: bytes, raw: bytes) -> None:
        if len(raw) > self._max_request_bytes:
            log.warning("Dropping oversized broker message (%d bytes)", len(raw))
            return

        try:
            msg = _decode(raw)
        except BrokerProtocolError as exc:
            await self._send(identity, {"type": "ERROR", "error": {"type": "BrokerProtocolError", "message": str(exc)}})
            return

        token = msg.get("token")
        if not token or not isinstance(token, str) or not secrets.compare_digest(token, self._token):
            log.warning("Rejected broker message: invalid or missing auth token")
            if msg.get("type") in ("HELLO", "REQUEST", "STATS"):
                await self._send(identity, {
                    "type": "ERROR", "id": msg.get("id"),
                    "error": {"type": "BrokerAuthError", "message": "invalid auth token"},
                })
            return

        mtype = msg.get("type")
        if mtype == "HELLO":
            await self._send(
                identity,
                {"type": "HELLO_ACK", "id": msg.get("id")},
            )
        elif mtype == "REQUEST":
            await self._handle_request(identity, msg)
        elif mtype == "STATS":
            await self._handle_stats(identity, msg)
        elif mtype == "MESH_CREDIT":
            requested = msg.get("bytes")
            credit = (self._core.spare_mesh_bytes(requested, msg.get("share") is True)
                      if type(requested) is int else 0)
            payload = _encode({"credit": credit, "slow": self._core.slowdown.slow()})
            await self._send(identity, {
                "type": "RESPONSE", "id": msg.get("id"), "status_code": 200,
                "headers": {"content-type": "application/msgpack"},
                "content_length": len(payload),
            }, payload)
        elif mtype == "CANCEL":
            await self._core.cancel(msg.get("id"))
        elif mtype == "CONFIG":
            self._core.configure(
                origin_max_concurrency=msg.get("origin_max_concurrency"),
                max_bytes_per_second=msg.get("max_bytes_per_second"),
            )
        elif mtype == "REPRIORITIZE":
            await self._core.reprioritize(
                msg.get("id"), int(msg.get("priority", DEFAULT_PRIORITY))
            )
        elif mtype == "SHUTDOWN":
            self._stop_event.set()
        else:
            await self._send(identity, {
                "type": "ERROR", "id": msg.get("id"),
                "error": {"type": "BrokerProtocolError", "message": f"unknown message type {mtype!r}"},
            })

    async def _handle_stats(self, identity: bytes, msg: Dict[str, Any]) -> None:
        """Answer a STATS request as a normal RESPONSE with a msgpack body."""
        payload = _encode(self._core.stats())
        await self._send(
            identity,
            {
                "type": "RESPONSE",
                "id": msg.get("id"),
                "status_code": 200,
                "headers": {"content-type": "application/msgpack"},
                "content_length": len(payload),
            },
            payload,
        )

    async def _handle_request(self, identity: bytes, msg: Dict[str, Any]) -> None:
        try:
            request_id = str(msg["id"])
            url = str(msg["url"])
            method = str(msg.get("method", "GET"))
            headers = {str(k): str(v) for k, v in dict(msg.get("headers") or {}).items()}
            priority = int(msg.get("priority", DEFAULT_PRIORITY))
            req_timeout = RequestTimeout.from_dict(msg.get("timeout") or {})
        except (KeyError, TypeError, ValueError) as exc:
            await self._send(identity, {
                "type": "ERROR", "id": msg.get("id"),
                "error": {"type": "BrokerProtocolError", "message": f"malformed request: {exc}"},
            })
            return

        log.debug(
            "Broker request %s %s headers=%s",
            method,
            _safe_url_for_log(url),
            _redact_headers(headers),
        )
        await self._core.submit(
            identity=identity, request_id=request_id, method=method, url=url,
            headers=headers, priority=priority, timeout=req_timeout,
        )


# ---------------------------------------------------------------------------
# Server runtimes: out-of-process (production) and in-thread (tests/embedding)
# ---------------------------------------------------------------------------

def _adaptive_config(
    *,
    enabled: bool = DEFAULT_ADAPTIVE_CONCURRENCY,
    initial: int = DEFAULT_ORIGIN_INITIAL_CONCURRENCY,
    minimum: int = DEFAULT_ORIGIN_MIN_CONCURRENCY,
    maximum: Optional[int] = None,
    step: int = DEFAULT_ORIGIN_INCREASE_STEP,
    success_threshold: int = DEFAULT_ORIGIN_SUCCESS_THRESHOLD,
    decrease_factor: float = DEFAULT_ORIGIN_DECREASE_FACTOR,
    cooldown: float = DEFAULT_ORIGIN_COOLDOWN_SECONDS,
    windowed: bool = False,
) -> Dict[str, Any]:
    """Normalize the adaptive-concurrency knobs into a picklable dict."""
    config: Dict[str, Any] = {
        "enabled": bool(enabled),
        "initial": int(initial),
        "minimum": int(minimum),
        "step": int(step),
        "success_threshold": int(success_threshold),
        "decrease_factor": float(decrease_factor),
        "cooldown": float(cooldown),
        "windowed": bool(windowed),
    }
    if maximum is not None:
        config["maximum"] = int(maximum)
    return config


def _server_config(
    *,
    max_concurrency,
    max_connections,
    max_request_bytes,
    max_response_bytes,
    profile_environment=None,
    adaptive=None,
    transport_trace=False,
    max_bytes_per_second=0.0,
    http_client="auto",
) -> Dict[str, Any]:
    return {
        "max_concurrency": max_concurrency,
        "max_connections": max_connections,
        "max_request_bytes": max_request_bytes,
        "max_response_bytes": max_response_bytes,
        "profile_environment": dict(profile_environment or {}),
        "adaptive": dict(adaptive or {}),
        "transport_trace": bool(transport_trace),
        "max_bytes_per_second": float(max_bytes_per_second or 0),
        "http_client": str(http_client or "auto"),
    }


PARENT_WATCHDOG_INTERVAL_SECONDS = 1.0
PARENT_WATCHDOG_HARD_EXIT_SECONDS = 10.0


class _ParentWatchdog:
    """Shuts a spawned broker down when the process that started it is gone.

    The broker runs as a daemon ``multiprocessing`` child, but daemon children
    are only reaped by the parent's normal ``atexit`` path. If the parent
    crashes, is killed, or leaves through ``os._exit``, nothing tells the
    broker, and it would keep serving an empty ROUTER socket forever.

    Two independent signals are checked, and either one is enough:

    * ``multiprocessing.parent_process().sentinel``: on Windows a handle to the
      parent process, on POSIX the read end of a pipe whose write end only the
      parent holds. It becomes ready when the parent exits.
    * the parent PID itself, through ``psutil.Process.is_running()``, which
      also compares the creation time so a reused PID is not mistaken for the
      parent.

    When the parent is gone, ``on_parent_exit`` is called once to start a
    clean shutdown. If the process is still alive ``hard_exit_after`` seconds
    later, it is ended with ``os._exit``.
    """

    def __init__(
        self,
        parent_pid: Optional[int],
        on_parent_exit: Callable[[], None],
        *,
        interval: float = PARENT_WATCHDOG_INTERVAL_SECONDS,
        hard_exit_after: Optional[float] = PARENT_WATCHDOG_HARD_EXIT_SECONDS,
        sentinel: Any = "auto",
    ):
        self._parent_pid = parent_pid
        self._on_parent_exit = on_parent_exit
        self._interval = max(0.05, float(interval))
        self._hard_exit_after = hard_exit_after
        if sentinel == "auto":
            parent = multiprocessing.parent_process()
            sentinel = getattr(parent, "sentinel", None) if parent is not None else None
        self._sentinel = sentinel
        self._parent_proc = None
        self._parent_gone_at_start = False
        if parent_pid is not None:
            try:
                import psutil

                self._parent_proc = psutil.Process(int(parent_pid))
            except ImportError:
                pass
            except Exception as exc:  # psutil.NoSuchProcess and friends
                if type(exc).__name__ == "NoSuchProcess":
                    self._parent_gone_at_start = True
        self._stop = threading.Event()
        self._triggered = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def enabled(self) -> bool:
        return (
            self._sentinel is not None
            or self._parent_proc is not None
            or self._parent_gone_at_start
        )

    @property
    def triggered(self) -> bool:
        return self._triggered.is_set()

    def start(self) -> "_ParentWatchdog":
        if not self.enabled:
            log.debug("Broker parent watchdog disabled: no parent handle or PID")
            return self
        self._thread = threading.Thread(
            target=self._run, name="http2-broker-parent-watchdog", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop watching. Has no effect once the parent was found gone."""
        self._stop.set()

    def _sentinel_ready(self, timeout: float) -> bool:
        if self._sentinel is None:
            if timeout > 0:
                self._stop.wait(timeout)
            return False
        try:
            from multiprocessing.connection import wait as _mp_wait

            return bool(_mp_wait([self._sentinel], timeout=timeout))
        except (OSError, ValueError):
            # An invalid or closed handle means the parent side went away.
            return True

    def _pid_alive(self) -> bool:
        if self._parent_gone_at_start:
            return False
        proc = self._parent_proc
        if proc is None:
            return True
        try:
            if not proc.is_running():
                return False
            if sys.platform == "win32":
                # Windows has no zombies, and status() there lists every process
                # on the system (a few ms each second in every broker).
                return True
            # A zombie parent on POSIX has exited but not been reaped yet.
            status = proc.status()
            return status != "zombie"
        except Exception as exc:
            if type(exc).__name__ in ("NoSuchProcess", "ZombieProcess"):
                return False
            # AccessDenied and other errors: no proof the parent is gone.
            return True

    def parent_alive(self, timeout: float = 0.0) -> bool:
        if self._sentinel_ready(timeout):
            return False
        return self._pid_alive()

    def _run(self) -> None:
        while not self._stop.is_set():
            if self.parent_alive(self._interval):
                continue
            if self._stop.is_set():
                return
            log.warning(
                "Broker parent process %s is gone; shutting the broker down",
                self._parent_pid,
            )
            try:
                self._on_parent_exit()
            except Exception:
                log.debug("Broker parent-exit callback failed", exc_info=True)
            finally:
                # Set after the callback so "triggered" means the shutdown
                # request has been made.
                self._triggered.set()
            if self._hard_exit_after is None:
                return
            # This thread is a daemon, so it only gets here if the process
            # is still alive after the grace period.
            time.sleep(float(self._hard_exit_after))
            log.warning(
                "Broker did not exit %.0fs after its parent died; forcing exit",
                float(self._hard_exit_after),
            )
            try:
                logging.shutdown()
            except Exception:
                pass
            os._exit(0)
            return


def _process_entrypoint(token: str, handshake_queue, config: Dict[str, Any]) -> None:
    """Entrypoint for the spawned broker process. Must stay picklable/top-level."""
    profiler_started = False
    profile_environment = config.get("profile_environment") or {}
    if profile_environment:
        import os

        os.environ.update(
            {str(key): str(value) for key, value in profile_environment.items()}
        )
        try:
            try:
                from autoortho.diagnostics import start_worker_profiler_from_env
            except ImportError:
                from diagnostics import start_worker_profiler_from_env
            profiler_started = (
                start_worker_profiler_from_env(
                    "http2-broker", helper=True
                ) is not None
            )
        except Exception as exc:
            log.warning("Could not start broker performance diagnostics: %s", exc)
    try:
        # httpx and its HTTP/2 extra only when this broker uses them.
        _require_dependencies(
            require_http2=resolve_http_client(config.get("http_client", "auto"), None)
            == "httpx"
        )
    except BrokerUnavailableError as exc:
        handshake_queue.put(("error", str(exc)))
        return
    loop = _new_broker_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(
            _serve_process(token, handshake_queue, config)
        )
    except BaseException as exc:  # pragma: no cover - process boundary
        message = f"{type(exc).__name__}: {exc}"
        try:
            handshake_queue.put(("runtime_error", message))
        except Exception:
            pass
        log.error("Broker process crashed: %s", message)
    finally:
        _close_broker_event_loop(loop)
        if profiler_started:
            try:
                try:
                    from autoortho.diagnostics import stop_active_profiler
                except ImportError:
                    from diagnostics import stop_active_profiler
                stop_active_profiler()
            except Exception as exc:
                log.warning("Could not finalize broker diagnostics: %s", exc)


async def _serve_process(token: str, handshake_queue, config: Dict[str, Any]) -> None:
    ctx = zmq.asyncio.Context()
    router = ctx.socket(zmq.ROUTER)
    router.setsockopt(zmq.LINGER, 0)
    try:
        port = router.bind_to_random_port("tcp://127.0.0.1")
    except Exception as exc:
        handshake_queue.put(("error", f"{type(exc).__name__}: {exc}"))
        return

    try:
        server = _RouterServer(router=router, token=token, config=config)
    except Exception as exc:
        handshake_queue.put(("error", f"{type(exc).__name__}: {exc}"))
        router.close(0)
        return

    handshake_queue.put(("ok", port))
    loop = asyncio.get_running_loop()

    def _request_stop() -> None:
        try:
            loop.call_soon_threadsafe(server._stop_event.set)
        except RuntimeError:
            pass  # loop already closed: the broker is exiting anyway

    watchdog = _ParentWatchdog(
        config.get("parent_pid"),
        _request_stop,
        interval=float(
            config.get("parent_watchdog_interval", PARENT_WATCHDOG_INTERVAL_SECONDS)
        ),
    ).start()
    try:
        await server.run()
    finally:
        watchdog.stop()
        ctx.destroy(linger=0)


class _ProcessRuntime:
    """Runs the broker server in a dedicated spawn-safe multiprocessing process."""

    def __init__(self, *, token: str, config: Dict[str, Any]):
        self._token = token
        self._config = config
        self._mp_ctx = multiprocessing.get_context("spawn")
        self._queue = self._mp_ctx.Queue()
        self._process: Optional[multiprocessing.process.BaseProcess] = None

    def start(self, handshake_timeout: float) -> int:
        config = dict(self._config)
        config.setdefault("parent_pid", os.getpid())
        self._process = self._mp_ctx.Process(
            target=_process_entrypoint,
            args=(self._token, self._queue, config),
            daemon=True,
            name="http2-broker",
        )
        self._process.start()
        try:
            status, payload = self._queue.get(timeout=handshake_timeout)
        except _queue_module.Empty:
            self._force_stop(timeout=1.0)
            raise BrokerStartupError("timed out waiting for broker process to start")
        if status != "ok":
            self._force_stop(timeout=1.0)
            raise BrokerStartupError(f"broker process failed to start: {payload}")
        return int(payload)

    def stop(self, timeout: float = 5.0) -> None:
        if self._process is None:
            return
        self._process.join(timeout=timeout)
        self._force_stop(timeout=max(0.0, timeout / 2))

    def _force_stop(self, timeout: float) -> None:
        proc = self._process
        if proc is None or not proc.is_alive():
            return
        proc.terminate()
        proc.join(timeout=timeout)
        if proc.is_alive():
            log.warning("Broker process did not exit after terminate(); killing it")
            proc.kill()
            proc.join(timeout=timeout)

    def is_alive(self) -> bool:
        proc = self._process
        return proc is not None and proc.is_alive()

    def diagnostic(self) -> Optional[str]:
        messages = []
        while True:
            try:
                status, payload = self._queue.get_nowait()
            except _queue_module.Empty:
                break
            if status in ("error", "runtime_error"):
                messages.append(str(payload))
        proc = self._process
        if proc is not None and not proc.is_alive():
            messages.append(
                f"broker process exited with code {proc.exitcode}"
            )
        return "; ".join(messages) or None

    @property
    def pid(self) -> Optional[int]:
        return getattr(self._process, "pid", None)


class _ThreadRuntime:
    """Runs the broker server on a background thread of the caller's process.

    Used for tests and for any in-process embedding scenario that wants to
    hand the broker a fake ``httpx`` transport directly (no pickling, no
    real network access required).
    """

    def __init__(self, *, token: str, config: Dict[str, Any], transport: Any = None, server_factory=None):
        self._token = token
        self._config = config
        self._transport = transport
        self._server_factory = server_factory or _RouterServer
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._server: Any = None
        self._server_task: Optional[asyncio.Task] = None
        self._zmq_ctx = None
        self._runtime_error: Optional[str] = None
        self._stopping = False

    def start(self, handshake_timeout: float) -> int:
        ready: "_queue_module.Queue" = _queue_module.Queue()

        def _run() -> None:
            loop = _new_broker_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            ctx = zmq.asyncio.Context()
            self._zmq_ctx = ctx
            router = ctx.socket(zmq.ROUTER)
            router.setsockopt(zmq.LINGER, 0)
            try:
                port = router.bind_to_random_port("tcp://127.0.0.1")
            except Exception as exc:
                ready.put(("error", f"{type(exc).__name__}: {exc}"))
                loop.close()
                return
            try:
                server = self._server_factory(router=router, token=self._token, config=self._config, transport=self._transport)
            except Exception as exc:
                ready.put(("error", f"{type(exc).__name__}: {exc}"))
                router.close(0)
                loop.close()
                return
            self._server = server
            ready.put(("ok", port))
            try:
                self._server_task = loop.create_task(server.run())
                loop.run_until_complete(self._server_task)
            except BaseException as exc:  # pragma: no cover - thread boundary
                if not (
                    self._stopping
                    and isinstance(exc, asyncio.CancelledError)
                ):
                    self._runtime_error = f"{type(exc).__name__}: {exc}"
                    log.error(
                        "In-process broker server crashed: %s",
                        self._runtime_error,
                    )
            finally:
                try:
                    ctx.destroy(linger=0)
                except Exception:
                    pass
                _close_broker_event_loop(loop)

        self._thread = threading.Thread(target=_run, name="http2-broker-inprocess", daemon=True)
        self._thread.start()
        try:
            status, payload = ready.get(timeout=handshake_timeout)
        except _queue_module.Empty:
            raise BrokerStartupError("timed out waiting for in-process broker to start")
        if status != "ok":
            raise BrokerStartupError(f"in-process broker failed to start: {payload}")
        return int(payload)

    def is_alive(self) -> bool:
        thread = self._thread
        return not self._stopping and thread is not None and thread.is_alive()

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping = True
        stop_event = getattr(self._server, "_stop_event", None)
        loop = self._loop
        if loop is not None:
            try:
                def _request_stop():
                    if stop_event is not None:
                        stop_event.set()
                    task = self._server_task
                    if task is not None and not task.done():
                        task.cancel()

                loop.call_soon_threadsafe(_request_stop)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                log.warning("In-process broker thread did not stop within %.1fs", timeout)

    def diagnostic(self) -> Optional[str]:
        if self._runtime_error:
            return self._runtime_error
        if self._thread is not None and not self._thread.is_alive():
            return "broker server thread exited unexpectedly"
        return None


# ---------------------------------------------------------------------------
# Public client-facing broker handle
# ---------------------------------------------------------------------------

class HTTP2Broker:
    """Client handle for the shared HTTP/2 download broker.

    Typical production usage::

        broker = HTTP2Broker()
        broker.start()
        try:
            resp = broker.get("https://example.com/tile.jpg", priority=5)
        finally:
            broker.stop()

    Test/embedding usage, with no subprocess and no real network access::

        transport = httpx.MockTransport(handler)
        broker = HTTP2Broker(in_process=True, transport=transport)
        broker.start()

    Pipelined usage, where many requests are outstanding without one
    blocked caller thread each::

        futures = [broker.submit_async(url, priority=0) for url in urls]
        for future in futures:
            future.add_done_callback(on_tile_bytes)
    """

    def __init__(
        self,
        *,
        in_process: bool = False,
        transport: Any = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        handshake_timeout: float = DEFAULT_HANDSHAKE_TIMEOUT,
        max_pending: int = DEFAULT_MAX_PENDING,
        reserved_live_slots: Optional[int] = None,
        live_priority_threshold: int = DEFAULT_LIVE_PRIORITY_THRESHOLD,
        server_factory=None,
        profile_environment: Optional[Dict[str, str]] = None,
        adaptive_concurrency: bool = DEFAULT_ADAPTIVE_CONCURRENCY,
        adaptive_controller_v2: bool = False,
        origin_initial_concurrency: int = DEFAULT_ORIGIN_INITIAL_CONCURRENCY,
        origin_min_concurrency: int = DEFAULT_ORIGIN_MIN_CONCURRENCY,
        origin_max_concurrency: Optional[int] = None,
        origin_increase_step: int = DEFAULT_ORIGIN_INCREASE_STEP,
        origin_success_threshold: int = DEFAULT_ORIGIN_SUCCESS_THRESHOLD,
        origin_decrease_factor: float = DEFAULT_ORIGIN_DECREASE_FACTOR,
        origin_cooldown_seconds: float = DEFAULT_ORIGIN_COOLDOWN_SECONDS,
        queue_timeout: float = 60.0,
        live_queue_timeout: Optional[float] = None,
        transport_trace: bool = False,
        max_bytes_per_second: float = 0.0,
        http_client: str = "auto",
    ):
        if transport is not None and not in_process:
            raise ValueError("transport injection is only supported with in_process=True")

        self._in_process = in_process
        self.imagery_slow = False  # As of the last mesh_credit.
        self._transport = transport
        self._server_factory = server_factory
        self._max_concurrency = max_concurrency
        self._max_connections = max_connections
        self._max_request_bytes = max_request_bytes
        self._max_response_bytes = max_response_bytes
        self._handshake_timeout = handshake_timeout
        self._queue_timeout = max(0.1, min(600.0, float(queue_timeout)))
        # Live requests (a read is waiting) expire sooner, so one that never
        # left the queue is retried instead of holding its chunk for the
        # whole queue timeout.
        self._live_queue_timeout = (
            self._queue_timeout
            if live_queue_timeout is None
            else max(0.1, min(self._queue_timeout, float(live_queue_timeout)))
        )
        self._max_pending = max(1, min(MAX_PENDING_LIMIT, int(max_pending)))
        if reserved_live_slots is None:
            reserved_live_slots = int(
                round(self._max_pending * DEFAULT_RESERVED_LIVE_FRACTION)
            )
        self._reserved_live_slots = max(
            0, min(self._max_pending - 1, int(reserved_live_slots))
        )
        self._live_priority_threshold = int(live_priority_threshold)
        self._profile_environment = dict(profile_environment or {})
        self._transport_trace = bool(transport_trace)
        self._max_bytes_per_second = max(0.0, float(max_bytes_per_second or 0))
        self._http_client = str(http_client or "auto")
        self._adaptive = _adaptive_config(
            enabled=adaptive_concurrency,
            initial=min(
                max(1, int(max_connections)),
                (
                    int(origin_initial_concurrency)
                    if int(origin_initial_concurrency) > 0
                    else int(max_connections)
                ),
            ),
            minimum=origin_min_concurrency,
            maximum=origin_max_concurrency,
            step=origin_increase_step,
            success_threshold=origin_success_threshold,
            decrease_factor=origin_decrease_factor,
            cooldown=origin_cooldown_seconds,
            windowed=adaptive_controller_v2,
        )

        self._token = secrets.token_urlsafe(32)
        self._zmq_ctx = None
        self._runtime = None
        self._address: Optional[str] = None
        self._dispatcher: Optional[_ClientDispatcher] = None
        self._started = False
        self._stopped = False
        self._owns_runtime = True
        self._retiring = False

    # -- lifecycle ----------------------------------------------------

    def start(self) -> None:
        """Start the broker server and complete the auth handshake.

        Raises `BrokerUnavailableError` if a required dependency is
        missing, or `BrokerStartupError` if the process/thread fails to
        start or the handshake does not complete within
        ``handshake_timeout`` seconds.
        """
        if self._started:
            return
        _require_dependencies(
            require_http2=(
                not self._in_process
                or (
                    self._transport is None
                    and self._server_factory is None
                )
            )
        )

        self._zmq_ctx = zmq.Context()
        config = _server_config(
            max_concurrency=self._max_concurrency,
            max_connections=self._max_connections,
            max_request_bytes=self._max_request_bytes,
            max_response_bytes=self._max_response_bytes,
            profile_environment=self._profile_environment,
            adaptive=self._adaptive,
            transport_trace=self._transport_trace,
            max_bytes_per_second=self._max_bytes_per_second,
            http_client=self._http_client,
        )

        if self._in_process:
            runtime = _ThreadRuntime(token=self._token, config=config, transport=self._transport, server_factory=self._server_factory)
        else:
            runtime = _ProcessRuntime(token=self._token, config=config)

        try:
            port = runtime.start(self._handshake_timeout)
        except BrokerError:
            self._close_sockets()
            raise
        except Exception as exc:
            self._close_sockets()
            raise BrokerStartupError(f"failed to start broker: {exc}") from exc

        self._runtime = runtime
        self._address = f"tcp://127.0.0.1:{port}"

        try:
            self._handshake()
        except Exception:
            try:
                runtime.stop(timeout=1.0)
            except Exception:  # pragma: no cover - best-effort cleanup
                pass
            self._runtime = None
            self._address = None
            self._close_sockets()
            raise

        try:
            self._start_dispatcher()
        except Exception as exc:
            try:
                runtime.stop(timeout=1.0)
            except Exception:  # pragma: no cover - best-effort cleanup
                pass
            self._runtime = None
            self._address = None
            self._close_sockets()
            raise BrokerStartupError(
                f"failed to start broker client dispatcher: {exc}"
            ) from exc

        self._started = True

    def stop(self, timeout: float = 5.0) -> None:
        """Ask the broker to shut down gracefully, then force-stop it."""
        if not self._started or self._stopped:
            return
        self._stopped = True
        if self._owns_runtime:
            self._send_control_message({"type": "SHUTDOWN", "token": self._token})

        if self._owns_runtime and self._runtime is not None:
            self._runtime.stop(timeout=timeout)

        dispatcher, self._dispatcher = self._dispatcher, None
        if dispatcher is not None:
            dispatcher.stop(timeout=timeout)

        self._close_sockets()
        self._started = False

    def mark_retiring(self) -> None:
        """This client's broker leaves its group (MultiBrokerClient).

        What it can no longer do settles as :class:`BrokerRetiredError`,
        retried at once on another broker, instead of
        :class:`BrokerShutdownError`, which resets the worker's whole client.
        """
        self._retiring = True
        dispatcher = self._dispatcher
        if dispatcher is not None:
            dispatcher.mark_retiring()

    def _closed_error(self, message: str) -> BrokerError:
        if self._retiring:
            return BrokerRetiredError(f"{message}; its broker left the group")
        return BrokerShutdownError(message)

    @property
    def alive(self) -> bool:
        """True while this broker takes requests: started, not stopped, its
        dispatcher running and, for a broker this object runs, its process
        (or thread) alive."""
        if not self._started or self._stopped:
            return False
        if self._owns_runtime:
            is_alive = getattr(self._runtime, "is_alive", None)
            if is_alive is not None and not is_alive():
                return False
        dispatcher = self._dispatcher
        return dispatcher is not None and dispatcher.is_running()

    def client_environment(self) -> Dict[str, str]:
        if not self._started or not self._address:
            raise BrokerShutdownError("broker is not running")
        return {
            "AO_HTTP2_BROKER_ADDR": self._address,
            "AO_HTTP2_BROKER_TOKEN": self._token,
        }

    @property
    def pid(self) -> Optional[int]:
        return getattr(self._runtime, "pid", None)

    @property
    def max_pending(self) -> int:
        return self._max_pending

    @property
    def reserved_live_slots(self) -> int:
        return self._reserved_live_slots

    def pending_count(self) -> int:
        """Number of requests currently outstanding on the client socket."""
        dispatcher = self._dispatcher
        return dispatcher.pending_count() if dispatcher is not None else 0

    def stats(self) -> Dict[str, int]:
        """Snapshot of client dispatcher counters (for diagnostics/tests)."""
        dispatcher = self._dispatcher
        if dispatcher is None:
            return {
                "pending": 0,
                "max_pending": self._max_pending,
                "reserved_live_slots": self._reserved_live_slots,
            }
        return dispatcher.stats()

    @classmethod
    def connect(
        cls,
        address: str,
        token: str,
        *,
        max_pending: int = DEFAULT_MAX_PENDING,
        reserved_live_slots: Optional[int] = None,
        live_priority_threshold: int = DEFAULT_LIVE_PRIORITY_THRESHOLD,
        max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
        queue_timeout: float = 60.0,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        live_queue_timeout: Optional[float] = None,
    ) -> "HTTP2Broker":
        """Attach a client-only handle to an existing broker process."""
        # A client speaks to the broker over ZeroMQ only: no httpx needed.
        _require_dependencies(require_http2=False)
        if not address.startswith("tcp://127.0.0.1:"):
            raise BrokerProtocolError(
                "broker clients may only connect to a loopback TCP endpoint"
            )
        if not token:
            raise BrokerAuthError("broker auth token is required")
        broker = cls(
            max_pending=max_pending,
            reserved_live_slots=reserved_live_slots,
            live_priority_threshold=live_priority_threshold,
            max_request_bytes=max_request_bytes,
            queue_timeout=queue_timeout,
            max_response_bytes=max_response_bytes,
            live_queue_timeout=live_queue_timeout,
        )
        broker._token = token
        broker._address = address
        broker._zmq_ctx = zmq.Context()
        broker._runtime = None
        broker._owns_runtime = False
        try:
            broker._handshake()
            broker._start_dispatcher()
        except Exception:
            broker._close_sockets()
            raise
        broker._started = True
        return broker

    # -- requests -------------------------------------------------------

    def submit_async(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        *,
        priority: int = DEFAULT_PRIORITY,
        timeout: Optional[RequestTimeout] = None,
        request_id: Optional[str] = None,
    ) -> BrokerFuture:
        """Queue a GET without blocking and return its `BrokerFuture`.

        The request is written to the shared client socket by the dispatcher
        thread, so an arbitrary number of requests can be outstanding without
        a Python thread each. Raises `BrokerCapacityError` immediately when
        the pending budget for this priority class is exhausted; requests
        below ``live_priority_threshold`` may additionally draw on the
        reserved live slots.
        """
        if not self._started or self._stopped:
            raise self._closed_error("broker is not running")
        dispatcher = self._dispatcher
        if dispatcher is None:
            raise self._closed_error("broker client dispatcher is not running")

        req_timeout = timeout or RequestTimeout()
        req_id = request_id or uuid.uuid4().hex
        envelope = {
            "type": "REQUEST",
            "token": self._token,
            "id": req_id,
            "method": "GET",
            "url": url,
            "headers": dict(headers or {}),
            "priority": int(priority),
            "timeout": req_timeout.to_dict(),
        }
        deadline = time.monotonic() + self._queue_timeout_for(priority)
        return dispatcher.submit(
            envelope,
            priority=int(priority),
            deadline=deadline,
            network_timeout=req_timeout.total_seconds(),
        )

    def get(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        *,
        priority: int = DEFAULT_PRIORITY,
        timeout: Optional[RequestTimeout] = None,
        request_id: Optional[str] = None,
    ) -> BrokerResponse:
        """Fetch *url*, blocking the calling thread until a response arrives.

        Lower ``priority`` values are serviced first. Identical requests
        (same URL and normalized headers) issued concurrently share a
        single outbound HTTP call. Raises a `BrokerError` subclass on
        failure (see module docstring).
        """
        req_timeout = timeout or RequestTimeout()
        future = self.submit_async(
            url,
            headers,
            priority=priority,
            timeout=req_timeout,
            request_id=request_id,
        )
        # The dispatcher already enforces the same deadline; the extra second
        # only covers scheduling jitter before it settles the future.
        wait_seconds = (
            self._queue_timeout_for(priority)
            + req_timeout.total_seconds()
            + CLIENT_TIMEOUT_GRACE_SECONDS
            + 1.0
        )
        try:
            return future.result(timeout=wait_seconds)
        except BrokerTimeoutError:
            self.cancel(future.request_id)
            raise

    def _queue_timeout_for(self, priority) -> float:
        if int(priority) < self._live_priority_threshold:
            return self._live_queue_timeout
        return self._queue_timeout

    def cancel(self, request_id: str) -> bool:
        """Cancel a previously issued request by id (best effort).

        The matching future, if still pending, is settled with
        `BrokerCancelledError` and the broker is asked to drop the work.
        Returns True when this call is the one that settled the future.
        """
        if not request_id:
            return False
        dispatcher = self._dispatcher
        if dispatcher is None:
            return False
        return dispatcher.cancel(request_id)

    def reprioritize(self, request_id: str, priority: int) -> bool:
        """Best-effort priority update for queued or origin-parked work."""
        if not request_id or not self._started or self._stopped:
            return False
        dispatcher = self._dispatcher
        if dispatcher is None:
            return False
        dispatcher.send_control(
            {
                "type": "REPRIORITIZE",
                "token": self._token,
                "id": request_id,
                "priority": int(priority),
            }
        )
        return True

    def configure(
        self,
        *,
        origin_max_concurrency: Optional[int] = None,
        max_bytes_per_second: Optional[float] = None,
    ) -> bool:
        """Change the per-origin ceiling and/or the bandwidth limit live.

        Best effort, like ``reprioritize``: returns False when the broker is
        not running.
        """
        if not self._started or self._stopped:
            return False
        dispatcher = self._dispatcher
        if dispatcher is None:
            return False
        message: Dict[str, Any] = {"type": "CONFIG", "token": self._token}
        if origin_max_concurrency is not None:
            message["origin_max_concurrency"] = int(origin_max_concurrency)
        if max_bytes_per_second is not None:
            message["max_bytes_per_second"] = float(max_bytes_per_second)
        dispatcher.send_control(message)
        return True

    def mesh_credit(self, requested: int, *, share: bool = False, timeout: float = .075) -> int:
        """Bounded control request from the parent. Workers use separate clients."""
        dispatcher = self._dispatcher
        if not self._started or self._stopped or dispatcher is None or requested <= 0:
            return 0
        envelope = {
            "type": "MESH_CREDIT", "token": self._token, "id": uuid.uuid4().hex,
            "bytes": min(requested, MAX_MESH_CREDIT), "share": bool(share),
        }
        future = dispatcher.submit(
            envelope, priority=DEFAULT_LIVE_PRIORITY_THRESHOLD + 1,
            deadline=time.monotonic()+timeout, network_timeout=timeout,
        )
        try:
            answer = _decode(future.result(timeout=timeout).content)
            self.imagery_slow = answer.get("slow") is True
            n = answer["credit"]
            return n if type(n) is int and 0 <= n <= requested else 0
        except Exception:
            return 0

    def server_stats(self, *, timeout: float = 5.0) -> Dict[str, Any]:
        """Ask the broker server for its counters (blocking round trip).

        Includes the adaptive per-origin table: ``limit``, ``active``,
        ``peak_active``, ``throttles``, ``increases``, ``decreases`` and how
        often requests for that origin had to wait for a permit.
        """
        if not self._started or self._stopped:
            raise BrokerShutdownError("broker is not running")
        dispatcher = self._dispatcher
        if dispatcher is None:
            raise BrokerShutdownError("broker client dispatcher is not running")
        envelope = {
            "type": "STATS",
            "token": self._token,
            "id": uuid.uuid4().hex,
        }
        future = dispatcher.submit(
            envelope,
            priority=0,
            deadline=time.monotonic() + timeout,
            network_timeout=timeout,
        )
        response = future.result(timeout=timeout + CLIENT_TIMEOUT_GRACE_SECONDS)
        return _decode(response.content)

    # -- internals --------------------------------------------------------

    def _start_dispatcher(self) -> None:
        if self._dispatcher is not None:
            return

        def _cancel_envelope(request_id: str) -> Dict[str, Any]:
            return {"type": "CANCEL", "token": self._token, "id": request_id}

        dispatcher = _ClientDispatcher(
            ctx=self._zmq_ctx,
            address=self._address,
            cancel_factory=_cancel_envelope,
            max_pending=self._max_pending,
            reserved_live_slots=self._reserved_live_slots,
            live_priority_threshold=self._live_priority_threshold,
            max_request_bytes=self._max_request_bytes,
            max_response_bytes=self._max_response_bytes,
        )
        dispatcher.start()
        self._dispatcher = dispatcher

    def _send_control_message(self, message: Dict[str, Any]) -> None:
        """Send a fire-and-forget control frame on a short-lived socket.

        Control frames are rare (shutdown), and using a dedicated socket
        keeps them independent of the dispatcher's lifecycle while still
        allowing zmq to flush the frame in the background.
        """
        ctx = self._zmq_ctx
        if ctx is None or not self._address:
            return
        sock = None
        try:
            sock = ctx.socket(zmq.DEALER)
            sock.setsockopt(zmq.LINGER, 1000)
            sock.connect(self._address)
            sock.send(_encode(message))
        except Exception:
            log.debug("Failed to send broker control message", exc_info=True)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:  # pragma: no cover - best-effort cleanup
                    log.debug("Failed to close broker control socket", exc_info=True)

    def _handshake(self) -> None:
        sock = self._zmq_ctx.socket(zmq.DEALER)
        sock.setsockopt(zmq.LINGER, 0)
        try:
            sock.connect(self._address)
            poller = zmq.Poller()
            poller.register(sock, zmq.POLLIN)
            handshake_id = uuid.uuid4().hex
            hello = _encode(
                {
                    "type": "HELLO",
                    "token": self._token,
                    "id": handshake_id,
                }
            )
            deadline = time.monotonic() + self._handshake_timeout
            next_send = 0.0
            while time.monotonic() < deadline:
                now = time.monotonic()
                if now >= next_send:
                    sock.send(hello)
                    next_send = now + 0.25
                remaining_ms = max(
                    1,
                    min(250, int((deadline - now) * 1000)),
                )
                events = dict(poller.poll(timeout=remaining_ms))
                if sock not in events:
                    diagnostic = self._runtime_diagnostic()
                    if diagnostic:
                        raise BrokerStartupError(
                            "broker server exited before handshake: "
                            + diagnostic
                        )
                    continue
                reply = _decode(sock.recv())
                if reply.get("id") not in (None, handshake_id):
                    continue
                if reply.get("type") == "ERROR":
                    err = reply.get("error", {})
                    raise BrokerStartupError(
                        "broker handshake rejected: "
                        + err.get("message", "unknown error")
                    )
                if reply.get("type") == "HELLO_ACK":
                    return
                raise BrokerStartupError(
                    f"unexpected handshake reply: {reply.get('type')!r}"
                )
            diagnostic = self._runtime_diagnostic()
            suffix = f": {diagnostic}" if diagnostic else ""
            raise BrokerStartupError(
                "broker handshake timed out" + suffix
            )
        finally:
            sock.close(0)

    def _runtime_diagnostic(self) -> Optional[str]:
        runtime = self._runtime
        if runtime is None:
            return None
        diagnostic = getattr(runtime, "diagnostic", None)
        if diagnostic is None:
            return None
        try:
            return diagnostic()
        except Exception:
            return None

    def _close_sockets(self) -> None:
        dispatcher, self._dispatcher = self._dispatcher, None
        if dispatcher is not None:
            dispatcher.stop(timeout=2.0)
        if self._zmq_ctx is not None:
            try:
                self._zmq_ctx.destroy(linger=0)
            except Exception:  # pragma: no cover - best-effort cleanup
                log.debug("Failed to destroy broker zmq context", exc_info=True)
            self._zmq_ctx = None

    def __enter__(self) -> "HTTP2Broker":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

# ---------------------------------------------------------------------------
# Several broker processes
# ---------------------------------------------------------------------------
#
# One broker is one Python event loop running httpx, and it tops out near one
# CPU core: about 200 tiles a second through AutoOrtho's pipeline (430 for a
# bare httpx loop) however many requests it is allowed in flight. A busy
# scenery load needs several times that, so the parent can start several
# brokers and the workers spread their requests over them. Each URL always
# goes to the same broker, so identical requests still share one download.

ADDRESS_SEPARATOR = ","


# How long a retiring broker stays draining before the group waits for it
# to empty: two of the workers' routing polls (MultiBrokerClient.watch_routing,
# every second) and some. Until every worker has seen it draining, one may
# still send it requests, so "it holds none" means nothing before then.
ROUTING_SETTLE_S = 2.5


class BrokerGroup:
    """Several broker processes behind the parent's single broker handle.

    With a ``factory``, the group can grow to ``max_brokers`` and shrink back
    (performance plan, item 5): one broker serves a flight in cruise (about
    24 requests a second; one is good for about 200), more start while a
    flight loads. Workers learn the current set from the routing table the
    group publishes (``publish``, the stats store in AutoOrtho); a broker
    being retired is first marked draining, so workers send it nothing new,
    and is stopped once it holds no request (after ``routing_settle_s``, by
    which every worker has seen it draining). Once the group is stopped, no
    broker starts again.
    """

    def __init__(self, brokers, *, factory=None, max_brokers=None, publish=None,
                 on_started=None, routing_settle_s: float = ROUTING_SETTLE_S):
        self._brokers = list(brokers)
        if not self._brokers:
            raise ValueError("a broker group needs at least one broker")
        self._factory = factory
        self.max_brokers = max(len(self._brokers), int(max_brokers or len(self._brokers)))
        self._publish = publish
        self._on_started = on_started
        self._draining: List[Any] = []
        self._generation = 0
        self._scale_lock = threading.Lock()
        self._last_config: Dict[str, Any] = {}
        self.routing_settle_s = max(0.0, float(routing_settle_s))
        # Set by stop(), under _scale_lock: add_broker starts nothing after.
        self._stopped = False
        self._stop_event = threading.Event()

    @property
    def imagery_slow(self) -> bool:
        """Images take longer to arrive than on a free line, as of the last mesh_credit."""
        return any(broker.imagery_slow for broker in tuple(self._brokers))

    @property
    def scalable(self) -> bool:
        return self._factory is not None and self.max_brokers > 1

    def routing_table(self) -> Dict[str, Any]:
        """What workers route by: every live broker, and those draining."""
        envs = [broker.client_environment() for broker in self._brokers]
        draining = {
            broker.client_environment()["AO_HTTP2_BROKER_ADDR"]
            for broker in self._draining
        }
        return {
            "generation": self._generation,
            "addresses": [env["AO_HTTP2_BROKER_ADDR"] for env in envs],
            "tokens": [env["AO_HTTP2_BROKER_TOKEN"] for env in envs],
            "draining": sorted(draining),
        }

    def _publish_routing(self) -> None:
        self._generation += 1
        if self._publish is None:
            return
        try:
            self._publish(self.routing_table())
        except Exception:
            log.debug("Could not publish the broker routing table", exc_info=True)

    def add_broker(self) -> bool:
        """Start one more broker (up to ``max_brokers``). True if started."""
        if self._factory is None:
            return False
        with self._scale_lock:
            if self._stopped or len(self._brokers) >= self.max_brokers:
                return False
            broker = self._factory()
            broker.start()
            self._brokers.append(broker)
            self._reapply_config()
            self._publish_routing()
        if self._on_started is not None:
            try:
                self._on_started(broker, len(self._brokers) - 1)
            except Exception:
                log.debug("Broker start hook failed", exc_info=True)
        log.info("Started download broker %d of at most %d", len(self._brokers), self.max_brokers)
        return True

    def retire_broker(self, *, drain_timeout: float = 90.0, poll: float = 0.5) -> bool:
        """Drain the newest broker and stop it. Never the first. True if retired."""
        with self._scale_lock:
            if self._stopped or len(self._brokers) <= 1:
                return False
            broker = self._brokers[-1]
            self._draining.append(broker)
            self._publish_routing()
        # Workers stop routing to it within their poll interval: until all
        # of them have seen the table, one may still send it requests.
        # Requests it already holds finish (or reach the broker's queue
        # timeout); workers retry what it could not finish elsewhere.
        if self.routing_settle_s > 0:
            # A timed Windows wait can expire a timer tick early. Check the
            # elapsed interval before assuming both routing polls ran.
            settled_at = time.monotonic() + self.routing_settle_s
            while (remaining := settled_at - time.monotonic()) > 0:
                if self._stop_event.wait(remaining):
                    break
        deadline = time.monotonic() + max(0.0, drain_timeout)
        while time.monotonic() < deadline:
            try:
                stats = broker.server_stats(timeout=2.0) or {}
            except Exception:
                break
            if not int(stats.get("entries", 0) or 0):
                break
            if self._stop_event.wait(poll):
                break
        with self._scale_lock:
            if broker in self._draining:
                self._draining.remove(broker)
            if broker in self._brokers:
                self._brokers.remove(broker)
            self._reapply_config()
            self._publish_routing()
        try:
            broker.stop()
        except Exception:
            log.debug("Failed stopping a retired broker", exc_info=True)
        log.info("Retired a download broker; %d running", len(self._brokers))
        return True

    def _reapply_config(self) -> None:
        if self._last_config:
            try:
                self.configure(**self._last_config)
            except Exception:
                log.debug("Broker reconfigure after scaling failed", exc_info=True)

    @property
    def brokers(self):
        return tuple(self._brokers)

    def start(self) -> None:
        started = []
        try:
            for broker in self._brokers:
                broker.start()
                started.append(broker)
        except Exception:
            for broker in started:
                try:
                    broker.stop()
                except Exception:
                    log.debug("Failed stopping a broker of a group", exc_info=True)
            raise

    def stop(self, timeout: float = 5.0) -> None:
        # Under the scaling lock: a broker add_broker is starting finishes
        # first and is stopped here with the others, and none starts after.
        self._stop_event.set()
        with self._scale_lock:
            self._stopped = True
            brokers = list(self._brokers)
        for broker in brokers:
            try:
                broker.stop(timeout=timeout)
            except Exception:
                log.debug("Failed stopping a broker of a group", exc_info=True)

    def client_environment(self) -> Dict[str, str]:
        envs = [broker.client_environment() for broker in self._brokers]
        env = {
            "AO_HTTP2_BROKER_ADDR": ADDRESS_SEPARATOR.join(
                env["AO_HTTP2_BROKER_ADDR"] for env in envs
            ),
            "AO_HTTP2_BROKER_TOKEN": ADDRESS_SEPARATOR.join(
                env["AO_HTTP2_BROKER_TOKEN"] for env in envs
            ),
        }
        if self.scalable:
            # Workers follow the published routing table (BrokerGroup docs).
            env["AO_HTTP2_BROKER_DYNAMIC"] = "1"
        return env

    @property
    def pid(self) -> Optional[int]:
        return self._brokers[0].pid

    @property
    def pids(self) -> List[int]:
        return [broker.pid for broker in self._brokers if broker.pid]

    def configure(
        self,
        *,
        origin_max_concurrency: Optional[int] = None,
        max_bytes_per_second: Optional[float] = None,
    ):
        """Apply the live levers: the rate is shared out, the ceiling is not.

        Requests are routed by URL hash, so one broker may briefly hold more
        than its share; each keeps the whole ceiling and the workers' in-flight
        budget bounds the total.
        """
        parts = len(self._brokers)
        if origin_max_concurrency is not None:
            self._last_config["origin_max_concurrency"] = origin_max_concurrency
        if max_bytes_per_second is not None:
            self._last_config["max_bytes_per_second"] = max_bytes_per_second
        kwargs: Dict[str, Any] = {}
        if origin_max_concurrency is not None:
            kwargs["origin_max_concurrency"] = int(origin_max_concurrency)
        if max_bytes_per_second is not None:
            rate = float(max_bytes_per_second)
            kwargs["max_bytes_per_second"] = rate / parts if rate > 0 else 0.0
        return [broker.configure(**kwargs) for broker in self._brokers]

    def mesh_credit(self, requested: int, *, share: bool = False, timeout: float = .075) -> int:
        """Check every route, including generation changes during the exchange."""
        if self._stopped or self._draining or self._scale_lock.locked():
            return 0
        generation = self._generation
        brokers = tuple(self._brokers)
        deadline = time.monotonic() + timeout
        part = requested // max(1, len(brokers))
        total = 0
        for broker in brokers:
            left = deadline - time.monotonic()
            if left <= 0 or self._scale_lock.locked():
                return 0
            n = broker.mesh_credit(part, share=share, timeout=left)
            if not 0 < n <= part:
                return 0
            total += n
        if (generation != self._generation or self._stopped or self._draining
                or self._scale_lock.locked() or tuple(self._brokers) != brokers):
            return 0
        return total

    def server_stats(self, *, timeout: float = 5.0) -> Dict[str, Any]:
        """The brokers' counters added up; per-origin rows summed by origin."""
        merged: Dict[str, Any] = {"origins": {}}
        for broker in self._brokers:
            stats = broker.server_stats(timeout=timeout) or {}
            for key, value in stats.items():
                if key == "origins":
                    if isinstance(value, dict):
                        rows = value.items()
                    else:
                        rows = ((row.get("origin", i), row) for i, row in enumerate(value or ()))
                    for origin, row in rows:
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
        merged["brokers"] = len(self._brokers)
        return merged

    def __enter__(self) -> "BrokerGroup":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def _env_on(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


def _env_seconds(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return max(low, min(high, value))


# Brokers ready for the loading screen's burst (OrthoStreamXP gap plan,
# round 3): X-Plane opens the first DSFs about 100 s before its burst of
# near reads (ref1: DSFs from 10 s, the burst at 119 s). The pressure rule
# (more than 64 entries for 2 s) never started a second broker in a short
# run: the stats call of a broker that busy timed out, and that counted as
# calm.
PRESTART_HOLD_S = 180.0


# A scenery reload without a valid position: a new flight's loading screen
# opens its whole area at once (a dozen DSFs or more), a flight in progress
# a row or column of 2 to 4 as it crosses a DSF boundary.
RELOAD_DSF_OPENS = 8
RELOAD_WINDOW_S = 20.0


class LoadingWatch:
    """Whether X-Plane shows its loading screen, for the broker autoscaler.

    The extra brokers start before the loading screen's burst (pre-start),
    never in flight, and once per start. A load begins with:

    * ``first_load``: a DSF open before the first valid position of this
      run of AutoOrtho (X-Plane loads the first flight; its feed sends no
      position until the flight begins);
    * ``reload``: ``reload_opens`` DSF opens within ``reload_window_s``
      while the aircraft has no valid position (a new flight or airport
      loads with the feed silent; in flight a DSF boundary opens 2 to 4).

    A load lasts until the first valid position after it, or
    ``hold_seconds`` after it began. Once a load began, no other begins
    until it is over; a valid position ends the first start for good.
    Ground speed does not matter: a slow helicopter is in flight.

    The feed's ``async_scenery_load_in_progress`` (``dt.scenery_loading``)
    is not a loading-screen signal: X-Plane sets it for the scenery it
    loads in flight, the case that must not pre-start.

    ``dsf_opens()``: the DSF opens counted so far (the mounts' counter).
    ``position_valid()``: True while X-Plane sends a valid position (None,
    or failing, counts as no position). ``reason``: why the current or last
    load began; ``loads``: the loads by reason.
    """

    def __init__(
        self,
        dsf_opens: Callable[[], Any],
        position_valid: Optional[Callable[[], Any]] = None,
        *,
        hold_seconds: float = PRESTART_HOLD_S,
        reload_opens: int = RELOAD_DSF_OPENS,
        reload_window_s: float = RELOAD_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._dsf_opens = dsf_opens
        self._position_valid = position_valid
        self.hold_seconds = float(hold_seconds)
        self.reload_opens = max(1, int(reload_opens))
        self.reload_window_s = float(reload_window_s)
        self._clock = clock
        self._seen: Optional[int] = None
        self._first_start = True
        self._burst: "collections.deque" = collections.deque()
        self._since: Optional[float] = None
        self.reason: Optional[str] = None
        self.loads: Dict[str, int] = {}

    def valid_position(self) -> bool:
        if self._position_valid is None:
            return False
        try:
            return bool(self._position_valid())
        except Exception:
            return False

    def _new_opens(self) -> int:
        try:
            opens = int(self._dsf_opens() or 0)
        except Exception:
            return 0
        seen, self._seen = self._seen, opens
        if seen is None:
            return opens
        if opens < seen:
            return opens  # the counters started again
        return opens - seen

    def _begin(self, reason: str, now: float) -> None:
        self._since = now
        self._first_start = False
        self.reason = reason
        self.loads[reason] = self.loads.get(reason, 0) + 1

    def __call__(self) -> bool:
        now = self._clock()
        opens = self._new_opens()
        if self.valid_position():
            # In flight: the load (if any) is over and the first start too.
            self._first_start = False
            self._since = None
            self._burst.clear()
            return False
        self._burst.extend([now] * min(opens, self.reload_opens))
        while self._burst and now - self._burst[0] > self.reload_window_s:
            self._burst.popleft()
        if self._since is not None and now - self._since > self.hold_seconds:
            self._since = None  # this load is over
            self._burst.clear()
        if self._since is None:
            if opens and self._first_start:
                self._begin("first_load", now)
            elif len(self._burst) >= self.reload_opens:
                self._begin("reload", now)
        return self._since is not None


class BrokerAutoscaler:
    """Starts brokers under load and retires them when it is gone.

    Every ``interval`` seconds each broker is asked for its counters. A
    broker is under pressure when it holds more than ``entries_threshold``
    requests (in flight and queued), its answer takes longer than
    ``late_seconds`` (its event loop runs late), or its stats call times
    out while its process is alive (``AO_BROKER_STATS_TIMEOUT_PRESSURE``,
    on: a broker too busy to answer is the busiest, not a calm one; a
    stopped or dead broker, or any other error, is no pressure). Pressure
    for ``pressure_seconds`` starts another broker; ``calm_seconds``
    without it retires the newest extra one.

    With ``loading`` (a :class:`LoadingWatch`, ``AO_BROKER_PRESTART``, on),
    every broker up to the group's maximum starts while X-Plane shows its
    loading screen, one a round, and loading counts as pressure for the
    calm rule: the extra brokers retire ``calm_seconds`` after the load as
    before. A broker that fails to start ends the pre-start of that load.
    """

    def __init__(
        self,
        group: BrokerGroup,
        *,
        interval: float = 1.0,
        entries_threshold: int = 64,
        late_seconds: float = 0.25,
        pressure_seconds: float = 2.0,
        calm_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        loading: Optional[Callable[[], bool]] = None,
        timeout_is_pressure: Optional[bool] = None,
        metric: Optional[Callable[[str, int], None]] = None,
    ):
        self.group = group
        self.interval = float(interval)
        self.entries_threshold = int(entries_threshold)
        self.late_seconds = float(late_seconds)
        self.pressure_seconds = float(pressure_seconds)
        self.calm_seconds = float(calm_seconds)
        self._clock = clock
        self._loading = loading
        if timeout_is_pressure is None:
            timeout_is_pressure = _env_on("AO_BROKER_STATS_TIMEOUT_PRESSURE", True)
        self.timeout_is_pressure = bool(timeout_is_pressure)
        self._pressure_since: Optional[float] = None
        self._last_pressure = clock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._retiring = False
        self._was_loading = False
        self._prestart_failed = False
        # Counters, also given to ``metric`` (the parent's statistics):
        # broker_prestarted (brokers), broker_prestart_<reason> (loads, by
        # LoadingWatch.reason), broker_prestart_failed, broker_start_failed,
        # broker_stats_timeouts, broker_stats_errors.
        self._metric = metric
        self.prestarted = 0
        self.prestart_failures = 0
        self.stats_timeouts = 0

    def _count(self, name: str, n: int = 1) -> None:
        if self._metric is None:
            return
        try:
            self._metric(name, n)
        except Exception:
            pass

    @staticmethod
    def _alive(broker) -> bool:
        try:
            return bool(getattr(broker, "alive", True))
        except Exception:
            return False

    def pressured(self) -> bool:
        for broker in self.group.brokers:
            if not self._alive(broker):
                continue  # stopped or dead: not load
            started = time.perf_counter()
            try:
                stats = broker.server_stats(timeout=2.0) or {}
            except BrokerShutdownError:
                continue  # stopping or stopped: not load
            except BrokerTimeoutError:
                if not self._alive(broker):
                    continue  # it died while asked
                # No answer in time from a running broker: its loop is too
                # busy to answer, the most loaded of all.
                self.stats_timeouts += 1
                self._count("broker_stats_timeouts")
                if self.timeout_is_pressure:
                    return True
                continue
            except Exception:
                # A broken answer says nothing about the load.
                log.debug("Broker stats call failed", exc_info=True)
                self._count("broker_stats_errors")
                continue
            late = time.perf_counter() - started > self.late_seconds
            if late or int(stats.get("entries", 0) or 0) > self.entries_threshold:
                return True
        return False

    def loading(self) -> bool:
        if self._loading is None:
            return False
        try:
            return bool(self._loading())
        except Exception:
            log.debug("Broker loading check failed", exc_info=True)
            return False

    def tick(self, pressured: Optional[bool] = None, loading: Optional[bool] = None) -> Optional[str]:
        """One decision. Returns "add", "retire" or None."""
        now = self._clock()
        if loading is None:
            loading = self.loading()
        if loading:
            if not self._was_loading:
                reason = getattr(self._loading, "reason", None) or "load"
                self._count(f"broker_prestart_{reason}")
                self._prestart_failed = False
                log.info(
                    "X-Plane is loading (%s): starting the download brokers "
                    "up to %d before its burst", reason, self.group.max_brokers,
                )
            self._was_loading = True
            # Calm counts from the end of the load.
            self._last_pressure = now
            self._pressure_since = None
            if self._prestart_failed or len(self.group.brokers) >= self.group.max_brokers:
                return None
            try:
                started = self.group.add_broker()
            except Exception as exc:
                # Not again every round of this load: the next load tries.
                self._prestart_failed = True
                self.prestart_failures += 1
                self._count("broker_prestart_failed")
                log.warning(
                    "Could not start a download broker for the loading screen "
                    "(no more for this load): %s", exc,
                )
                return None
            if started:
                self.prestarted += 1
                self._count("broker_prestarted")
                return "add"
            return None
        self._was_loading = False
        if pressured is None:
            pressured = self.pressured()
        if pressured:
            self._last_pressure = now
            if self._pressure_since is None:
                self._pressure_since = now
            if now - self._pressure_since >= self.pressure_seconds:
                self._pressure_since = None
                try:
                    started = self.group.add_broker()
                except Exception as exc:
                    self._count("broker_start_failed")
                    log.warning("Could not start a download broker: %s", exc)
                    return None
                if started:
                    return "add"
            return None
        self._pressure_since = None
        if (
            len(self.group.brokers) > 1
            and now - self._last_pressure >= self.calm_seconds
            and not self._retiring
        ):
            self._last_pressure = now
            return "retire"
        return None

    def _retire(self):
        self._retiring = True
        try:
            self.group.retire_broker()
        finally:
            self._retiring = False

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                decision = self.tick()
            except Exception:
                log.debug("Broker autoscaler tick failed", exc_info=True)
                continue
            if decision == "retire":
                # Draining waits for the broker to empty: not on this loop.
                threading.Thread(
                    target=self._retire, name="BrokerRetire", daemon=True
                ).start()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="BrokerAutoscaler", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)


# Bounded-load routing (AO_BROKER_BALANCED_ROUTING): a URL goes to its home
# broker (the hash of the URL) unless that one holds more than this share of
# the mean, and more than ROUTE_SLACK requests.
ROUTE_LOAD_FACTOR = 1.1
ROUTE_SLACK = 8


class MultiBrokerClient:
    """A worker's client for a :class:`BrokerGroup`: one connection per broker.

    Requests are routed by URL. The in-flight budget (``max_pending``) stays
    the configured total; each broker's client allows all of it, so no single
    broker refuses work that the total would admit.

    Routing is consistent hashing with bounded loads
    (``AO_BROKER_BALANCED_ROUTING``, on): each URL has a home broker, the
    hash of the URL, and goes there unless the home holds more than
    ``ROUTE_LOAD_FACTOR`` times the mean of the requests outstanding (and
    more than ``ROUTE_SLACK``); then it goes to the least loaded one. The
    hash alone spreads URLs evenly but not load: with four brokers in a
    loading burst two of them sat at the origin's cap of 90 while the others
    had room (ref1load, 2026-12-14), because the requests of one broker
    waited longer. The home keeps an image's repeat requests on the broker
    that may already hold it (the broker coalesces the same URL) whenever
    the load allows. A draining or stopped broker is never the least loaded
    one: it holds few requests because it takes none.

    A broker leaving the group is marked retiring here: what its client
    cannot finish settles as :class:`BrokerRetiredError`, which callers
    retry at once on another broker, not as :class:`BrokerShutdownError`,
    which makes a worker reset this whole client.
    """

    def __init__(self, clients, *, addresses=None, connector=None, balanced=None):
        self._clients = list(clients)
        if not self._clients:
            raise ValueError("a multi-broker client needs at least one client")
        if balanced is None:
            balanced = _env_on("AO_BROKER_BALANCED_ROUTING", True)
        self.balanced = bool(balanced)
        # Requests sent away from their home broker, and the hook that
        # counts them and the retired brokers' requests (getortho:
        # broker_routed_away, broker_retired_requests).
        self.routed_away = 0
        self._count_lock = threading.Lock()
        self.metric: Optional[Callable[[str, int], None]] = None
        self._draining_clients: set = set()
        self._owners: Dict[str, Any] = {}
        self._owners_lock = threading.Lock()
        # Routing follows the parent's table when the broker group scales:
        # address -> client, and the clients new requests go to.
        self._by_address: Dict[str, Any] = dict(zip(addresses or (), self._clients))
        self._active = list(self._clients)
        self._connector = connector
        self._routing_generation = None
        self._routing_lock = threading.Lock()
        self._watch_stop = threading.Event()
        self._watch_thread: Optional[threading.Thread] = None

    @classmethod
    def connect(cls, addresses, tokens, **kwargs) -> "MultiBrokerClient":
        if len(addresses) != len(tokens):
            raise BrokerProtocolError("each broker address needs its token")
        clients = []
        try:
            for address, token in zip(addresses, tokens):
                clients.append(HTTP2Broker.connect(address, token, **kwargs))
        except Exception:
            for client in clients:
                try:
                    client.stop()
                except Exception:
                    pass
            raise
        return cls(
            clients,
            addresses=list(addresses),
            connector=lambda address, token: HTTP2Broker.connect(address, token, **kwargs),
        )

    @property
    def clients(self):
        return tuple(self._clients)

    def _count(self, name: str, n: int = 1) -> None:
        metric = self.metric
        if metric is None or not n:
            return
        try:
            metric(name, n)
        except Exception:
            pass

    def _usable(self, client) -> bool:
        """Not draining, not stopped: may take a request sent away."""
        if client in self._draining_clients:
            return False
        try:
            return bool(getattr(client, "alive", True))
        except Exception:
            return False

    def _client_for(self, url: str, retry_offset: int = 0):
        active = self._active or self._clients
        count = len(active)
        index = zlib.crc32(url.encode("utf-8", "surrogatepass")) % count
        if retry_offset and count > 1:
            # A retry of the same URL normally hashes to the same connection
            # pool. Rotate only on provider timeouts, keeping load balancing,
            # cancellation and priority changes with the actual owner.
            alternate = (index + retry_offset) % count
            if self._usable(active[alternate]):
                index = alternate
        home = active[index]
        if count == 1 or not self.balanced:
            return home
        try:
            loads = [int(client.pending_count()) for client in active]
        except Exception:
            return home
        bound = max(ROUTE_SLACK, ROUTE_LOAD_FACTOR * (sum(loads) + 1) / count)
        if loads[index] <= bound:
            return home
        others = [i for i in range(count) if i != index and self._usable(active[i])]
        if not others:
            return home
        lightest = min(others, key=loads.__getitem__)
        if loads[lightest] >= loads[index]:
            return home
        with self._count_lock:
            self.routed_away += 1
        self._count("broker_routed_away")
        return active[lightest]

    @staticmethod
    def _mark_retiring(client) -> None:
        mark = getattr(client, "mark_retiring", None)
        if mark is None:
            return
        try:
            mark()
        except Exception:
            log.debug("Could not mark a broker client retiring", exc_info=True)

    def apply_routing(self, table: Optional[Dict[str, Any]]) -> bool:
        """Follow the broker group's routing table. True when it changed.

        New brokers get a connection; draining ones get no new requests
        (those they hold finish); brokers no longer listed are disconnected.
        Draining and removed clients are marked retiring first (class docs),
        so the requests they still hold are retried elsewhere.
        """
        if not table or self._connector is None:
            return False
        generation = table.get("generation")
        if generation is not None and generation == self._routing_generation:
            return False
        addresses = list(table.get("addresses") or ())
        tokens = list(table.get("tokens") or ())
        draining = set(table.get("draining") or ())
        if not addresses or len(addresses) != len(tokens):
            return False
        removed = []
        newly_draining = []
        with self._routing_lock:
            for address, token in zip(addresses, tokens):
                if address in self._by_address:
                    continue
                try:
                    client = self._connector(address, token)
                except Exception as exc:
                    log.warning("Could not connect to broker %s: %s", address, exc)
                    continue
                self._by_address[address] = client
                self._clients.append(client)
            listed = set(addresses)
            for address in list(self._by_address):
                if address not in listed:
                    removed.append(self._by_address.pop(address))
            self._clients = [c for c in self._clients if c not in removed]
            draining_clients = {
                self._by_address[address]
                for address in addresses
                if address in self._by_address and address in draining
            }
            newly_draining = [
                c for c in draining_clients if c not in self._draining_clients
            ]
            self._draining_clients = draining_clients
            self._active = [
                self._by_address[address]
                for address in addresses
                if address in self._by_address and address not in draining
            ]
            self._routing_generation = generation
        for client in newly_draining:
            self._mark_retiring(client)
        for client in removed:
            self._mark_retiring(client)
            try:
                held = int(client.pending_count())
            except Exception:
                held = 0
            try:
                client.stop()
            except Exception:
                log.debug("Failed stopping a retired broker client", exc_info=True)
            self._count("broker_retired_requests", held)
        return True

    def watch_routing(self, reader: Callable[[], Any], interval: float = 1.0) -> None:
        """Poll ``reader()`` for the routing table every ``interval`` seconds."""
        if self._watch_thread is not None and self._watch_thread.is_alive():
            return

        def loop():
            while not self._watch_stop.wait(interval):
                try:
                    self.apply_routing(reader())
                except Exception:
                    log.debug("Broker routing update failed", exc_info=True)

        self._watch_thread = threading.Thread(target=loop, name="BrokerRouting", daemon=True)
        self._watch_thread.start()

    def _remember(self, future, client):
        with self._owners_lock:
            self._owners[future.request_id] = client

        def forget(done):
            with self._owners_lock:
                self._owners.pop(done.request_id, None)

        future.add_done_callback(forget)
        return future

    def submit_alternate(self, primary_id, url, headers=None, **kwargs):
        """Try an independent pool for an outstanding request, without queuing
        behind another burst. The selected broker still enforces its limits.
        """
        owner = self._owner(primary_id)
        if owner is None:
            return None
        for client in self._active:
            if client is not owner and self._usable(client) and client.pending_count() == 0:
                return self._remember(client.submit_async(url, headers, **kwargs), client)
        return None

    def submit_async(self, url: str, headers=None, *, retry_offset=0, **kwargs):
        client = self._client_for(url, retry_offset)
        return self._remember(client.submit_async(url, headers, **kwargs), client)

    def get(self, url: str, headers=None, *, request_id: Optional[str] = None, **kwargs):
        client = self._client_for(url)
        request_id = request_id or uuid.uuid4().hex
        with self._owners_lock:
            self._owners[request_id] = client
        try:
            return client.get(url, headers, request_id=request_id, **kwargs)
        finally:
            with self._owners_lock:
                self._owners.pop(request_id, None)

    def _owner(self, request_id):
        with self._owners_lock:
            return self._owners.get(request_id)

    def cancel(self, request_id: str) -> bool:
        client = self._owner(request_id)
        if client is not None:
            return client.cancel(request_id)
        return any(c.cancel(request_id) for c in self._clients)

    def reprioritize(self, request_id: str, priority: int) -> bool:
        client = self._owner(request_id)
        return bool(client is not None and client.reprioritize(request_id, priority))

    @property
    def max_pending(self) -> int:
        return self._clients[0].max_pending

    @property
    def reserved_live_slots(self) -> int:
        return self._clients[0].reserved_live_slots

    def pending_count(self) -> int:
        return sum(client.pending_count() for client in self._clients)

    def stats(self) -> Dict[str, Any]:
        merged: Dict[str, Any] = {}
        for client in self._clients:
            for key, value in (client.stats() or {}).items():
                if key in ("max_pending", "reserved_live_slots"):
                    merged[key] = value
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    merged[key] = merged.get(key, 0) + value
                else:
                    merged.setdefault(key, value)
        merged["brokers"] = len(self._clients)
        merged["routed_away"] = self.routed_away
        return merged

    def configure(self, **kwargs) -> bool:
        return all(client.configure(**kwargs) for client in self._clients)

    def stop(self, timeout: float = 5.0) -> None:
        self._watch_stop.set()
        for client in self._clients:
            try:
                client.stop(timeout=timeout)
            except Exception:
                log.debug("Failed stopping a broker client", exc_info=True)
