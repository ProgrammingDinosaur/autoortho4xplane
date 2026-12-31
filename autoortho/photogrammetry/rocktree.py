"""On-demand Google Earth mesh source. No credentials or HTTP redirects.

All provider work happens in the optional mesh process. One receiver owns
the HTTP/2 connections. It checks the shared resource allowance before each read.
"""
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from email.utils import parsedate_to_datetime
import hashlib
import os
import re
import struct
import threading
import time
import zlib

import numpy as np

from .coordination import CHUNK, FAST_FEED, MAX_PARALLEL, MAX_STREAMS
from . import native
from .geo import RADIUS, tangent


BASE = "https://kh.google.com/rt/earth/"
MAX_BODY = 8 << 20
WAVE_BODY = 48 << 20  # Wire bytes of all the responses that are open together.
MAX_METADATA = 8 << 20
GEOMETRY_BUDGET = 48 << 20
PACKET_BUDGET = 8 << 20  # Included in GEOMETRY_BUDGET.
MAX_PACKETS = 128
# Splitting near cells asks for every level in turn. Each quarter needs the
# packets that its parent was built from, to find what they still cover.
SPLIT_BUDGET = 64 << 20
SPLIT_PACKETS = 1024
MAX_OCTANTS = 16384  # One small layer summary per recently decoded split packet.
# About four seconds of packets on a fast line, so that a change of order does
# not push out what comes right after it. Outside GEOMETRY_BUDGET.
AHEAD_BUDGET, MAX_AHEAD = 256 << 20, 4096
DEPARTURE = 128 << 20, 1600  # Of these, for the land around a loading screen.
BUSY = 8  # From this many streams on, a group refills each one as it ends.
# Require a full round above the 100 Mbit/s class before opening another
# connection. Measure useful bytes as well as requests (index pages are tiny).
EXPAND_RATE = 16_000_000  # Bytes per second per full connection.
MAX_WAVE = 3*MAX_PARALLEL  # Three rounds at maximum width.
# A group that is still growing ends after this many packets or seconds. Its
# speed then sets the number of streams of the next one.
MAX_FLIGHT, FLIGHT_S = 8*MAX_WAVE, 4.
HANDOFF = 64 << 20  # Stop refilling if the receiver has not collected this much.
# Packets ahead make room for others. Those of the last models in line go when
# this many places lie between them and the first model that still lacks some.
# What nobody has used for this many seconds goes too, and stays away as long.
SWAP, STUCK_S = 40, 60.
REFILL_S = .02  # The receiver looks this often whether the group runs dry.
# Close packets from the loading screen. Outside GEOMETRY_BUDGET, for a few
# minutes, and each one is released by the model that uses it.
STOCK_BUDGET = 192 << 20
STOCK_SECONDS = 600.
MAX_PARTS = 96
MAX_TRIANGLES = 240_000
MAX_VERTICES = 340_000
MAX_CELL_JPEG = 32 << 20

BROWSER_HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "es-MX,es;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": "https://earth.google.com",
    "Referer": "https://earth.google.com/",
    "Sec-Fetch-Site": "same-site",
}


class Unavailable(Exception):
    """No usable coverage for this request."""


class Nothing(Unavailable):
    """This quarter has no visible surface. Its siblings are complete without it."""


class NoPage(Unavailable):
    """Index pages are not in memory, and the caller did not want to wait for them.

    The first missing page, with all those that the same model needs beside it.
    """

    def __init__(self, prefix, epoch):
        super().__init__("Metadata not resident")
        self.prefix, self.epoch = prefix, epoch
        self.resource = f"BulkMetadata/pb=!1m2!1s{prefix}!2u{epoch}"
        self.pages = (self,)


class NoFiner(Unavailable):
    """The provider has nothing sharper here than the model already built."""


class Missing(Unavailable):
    """Provider reported an absent or retired revision."""


class Denied(Exception):
    """Stop network requests for this session."""


class Retry(Exception):
    """Transient provider failure. The scheduler owns retries."""


class Deferred(Exception):
    """Yield a job to imagery or discard an obsolete view."""


def _check_path(path):
    if not re.fullmatch(r"(NodeData|BulkMetadata)/pb=[!a-z0-9]+", path):
        raise ValueError("Invalid mesh wave")


class Flight:
    """One group on its way while the receiver builds what it already has.

    The receiver lends the transport to this thread. Anything it needs in the
    meantime goes to the front of the group, and what comes after that to the
    end. The line then never falls silent for a round trip between two groups,
    and each packet can be used as soon as it is there.
    """
    def __init__(self, wave, paths, plans, receiving):
        self.lock = threading.Condition()
        self.paths, self.plans = set(paths), dict(plans)  # On their way, and for whom.
        self.waiting = deque(paths)  # Those without a stream yet.
        self.count = len(paths)
        self.until = time.monotonic()+FLIGHT_S
        self.bodies = {}  # Here, but not collected by the receiver.
        self.held = 0
        self.width = MAX_STREAMS
        self.growing = False
        self.receiving = receiving
        self.cancel, self.done = threading.Event(), threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self._run, args=(wave, tuple(paths)),
                                       name="PhotoAhead", daemon=True)

    def _run(self, wave, paths):
        self.receiving(True)
        try:
            wave(paths, self)
        except Exception as exc:  # The receiver decides what it means.
            self.error = exc
        finally:
            self.receiving(False)
            with self.lock:
                self.growing = False
                self.paths.clear()  # Nothing else comes from this group.
                self.waiting.clear()
                self.done.set()
                self.lock.notify_all()

    def extend(self, paths, plans=(), first=False, after=()):
        """Add to the group. False if it takes no more."""
        for path in paths:
            _check_path(path)
        with self.lock:
            if (not self.growing or time.monotonic() >= self.until or self.count+len(paths) > MAX_FLIGHT
                    or not self.paths.isdisjoint(paths)):
                return False
            self.count += len(paths)
            self.paths.update(paths)
            for cell, keys in dict(plans).items():
                self.plans[cell] = (*self.plans.get(cell, ()), *keys)
            if first:
                # Leave the receiver's own requests at the head of the line.
                pos = 0
                if after:
                    for key in self.waiting:
                        if key not in after:
                            break
                        pos += 1
                    self.waiting.rotate(-pos)
                self.waiting.extendleft(reversed(paths))
                if pos:
                    self.waiting.rotate(pos)
            else:
                self.waiting.extend(paths)
            return True

    def absent(self, paths):
        """Those that this group neither has nor will bring."""
        with self.lock:
            return [path for path in paths if path not in self.paths and path not in self.bodies]

    @property
    def short(self):
        """Fewer than two more rounds of packets are waiting for a stream."""
        return (self.growing and len(self.waiting) < 2*self.width and self.count < MAX_FLIGHT-self.width
                and time.monotonic() < self.until)

    def take(self):
        with self.lock:
            return self.waiting.popleft() if self.waiting else None

    def arrive(self, path, body):
        with self.lock:
            self.paths.discard(path)
            self.bodies[path] = body
            self.held += len(body)
            self.lock.notify_all()

    def collect(self, paths=None):
        """Hand over what is here: all of it, or only these."""
        with self.lock:
            if paths is None:
                found, self.bodies = self.bodies, {}
                self.held = 0
                return found
            found = {path: self.bodies.pop(path) for path in paths if path in self.bodies}
            self.held -= sum(map(len, found.values()))
            return found

    def wait(self, paths, timeout=.03):
        """Until one more packet is here, unless none of these is on its way."""
        with self.lock:
            if not self.paths.isdisjoint(paths):
                self.lock.wait(timeout)


class _Feed:
    """An iterator that may have more to give after it had nothing."""
    def __init__(self, take):
        self.take = take

    def __iter__(self):
        return self

    def __next__(self):
        item = self.take()
        if item is None:
            raise StopIteration
        return item


class Transport:
    on_denied = None

    def __init__(self, before_read, receive, transport=None, clock=time.monotonic,
                 *, check_cpu=lambda: None, cancelled=lambda: False):
        # One converter thread owns the handle. Reset per transfer while
        # retaining its connection cache. No asynchronous body queue.
        if transport is None:
            from .curl_lane import CurlLane
            transport = CurlLane()
        self.client = transport
        self.capacity = getattr(transport, "capacity", MAX_STREAMS)
        headers = [f"{key}: {value}".encode("ascii") for key, value in BROWSER_HEADERS.items()]
        extra = getattr(transport, "header_suppressions", ())
        self.headers_gzip = [*headers, b"Accept-Encoding: gzip", *extra]
        self.headers_identity = [*headers, b"Accept-Encoding: identity", *extra]
        self.before_read = before_read
        self.receive = receive
        self.check_cpu = check_cpu
        self.cancelled = cancelled
        self.gzip_responses = self.gzip_wire_bytes = self.gzip_decoded_bytes = 0
        self.denied = False
        self.denial = {}
        self.request_counts = dict(PlanetoidMetadata=0, BulkMetadata=0, NodeData=0)
        self.bytes_by_kind = self.request_counts.copy()
        self.last_request = None
        self.requests = self.bytes = 0
        # The comparison records only totals. Bound even a multi-city run.
        self.seen_nodes = set() if os.environ.get("AO_PHOTO_FEED") in ("0", "1") else None
        self.repeat_bytes = 0
        self.repeat_limit = False
        self.http_open_s = self.http_read_s = 0.
        self._timing = threading.Lock()
        self._background_s = self._awaited_s = 0.
        self.http1_responses = self.http2_responses = 0
        self.flight = None
        self.flights = 0
        self.receiving = lambda active: None
        self.window = 4
        self.peak_streams = self.waves = self.parallel_requests = 0
        self.stream_limit = lambda: 4
        self.pace = 0.  # Bytes per second this session may use, or 0 without a limit.
        self.opening = lambda active: None
        self.more = lambda: False  # Permission to extend a group. Never waits.
        self.h2 = False
        self.clock = clock
        self.history = deque(maxlen=2048)
        self.until = self.cooldown = 0.

    def _record(self, failed, probe=0.):
        now = self.clock()
        if self.until:
            # Only the serial request admitted after this deadline is a
            # probe. A sibling can finish even after the pause has expired.
            if probe != self.until or now < self.until:
                return
            if not failed:
                self.cooldown = self.until = 0.
                self.history.clear()
            else:
                self.cooldown = min(600., max(60., self.cooldown*2))
                self.until = now+self.cooldown
            return
        while self.history and self.history[0][0] < now-60:
            self.history.popleft()
        self.history.append((now, failed))
        if failed and len(self.history) >= 20 and sum(f for _, f in self.history)*2 > len(self.history):
            self.cooldown = 60.
            self.until = now+self.cooldown

    def _retry_after(self, text):
        if not text:
            return
        try:
            delay = int(text) if text.isdecimal() else parsedate_to_datetime(text).timestamp()-time.time()
            if delay > 0:
                self.until = max(self.until, self.clock()+delay)
        except (TypeError, ValueError, OverflowError, OSError):
            pass

    def receiver_time(self):
        """Synchronous HTTP plus only the time this thread waited for background packets."""
        with self._timing:
            return self.http_open_s + self.http_read_s - self._background_s + self._awaited_s

    def wait_for(self, flight, paths):
        start = time.perf_counter()
        flight.wait(paths)
        self._awaited_s += time.perf_counter() - start

    def _join(self, paths):
        """Let the running group bring these next. None if they need one of their own."""
        flight = self.flight
        if flight is None or self.denied or self.until:
            return None
        fresh = flight.absent(paths)
        if fresh and not flight.extend(fresh, first=True):
            return None
        while not flight.paths.isdisjoint(paths):
            if self.cancelled():
                raise Deferred("View superseded")
            self.wait_for(flight, paths)
        # After a failure keep what did come. It is asked for again otherwise.
        return None if flight.absent(paths) else flight.collect(paths)

    def __call__(self, path):
        if self.flight and (found := self._join((path,)) if path != "PlanetoidMetadata" else None):
            return found[path]
        self.settle()
        if self.denied:
            raise Denied("Google declined this session")
        if self.clock() < self.until:
            raise Deferred("Google requests are cooling down")
        if not re.fullmatch(r"(?:PlanetoidMetadata|(?:BulkMetadata|NodeData)/pb=[!a-z0-9]+)", path):
            raise ValueError("Invalid provider path")
        probe = self.until
        try:
            body = self._request(path)
        except (Retry, ValueError):
            self._record(True, probe)
            raise
        except Missing:
            # A valid absence is not a server outage.
            self._record(False, probe)
            raise
        self._record(False, probe)
        return body

    def width(self):
        # Establish HTTP/2 with a normal lookup. Keep metadata, HTTP/1,
        # cooldown probes and pressure recovery strictly sequential.
        if not self.h2 or self.until or not hasattr(self.client, "get_many"):
            return 1
        return max(1, min(self._capacity(), self.window, self.stream_limit()))

    def _capacity(self):
        return MAX_STREAMS if 0 < self.pace <= EXPAND_RATE else self.capacity

    def depth(self):
        """Packets of the next group. At the full rate, streams refill as they end."""
        width = self.width()
        return 3*width if width >= BUSY else width

    def _ceiling(self, width, size, span):
        # Fill one connection first. Small pages or a slow line can carry
        # many requests per second without needing another connection.
        if width < MAX_STREAMS or size < EXPAND_RATE*span:
            return MAX_STREAMS
        if width < 2*MAX_STREAMS or size < 2*EXPAND_RATE*span:
            return min(self.capacity, 2*MAX_STREAMS)
        return self.capacity

    def settle(self):
        """Wait until nothing else uses the connection. Keep the result for land()."""
        flight = self.flight
        if flight and not flight.done.is_set():
            start = time.perf_counter()
            try:
                while not flight.done.wait(.03):
                    if self.cancelled():
                        raise Deferred("View superseded")
            finally:
                self._awaited_s += time.perf_counter() - start

    def launch(self, paths, plans):
        self.settle()
        self.flight = Flight(self._wave, paths, plans, self.receiving)
        self.flights += 1
        self.flight.thread.start()

    def mesh_wave(self, paths):
        """One planned group of independent mesh packets, in plan order."""
        if self.flight:
            if found := self._join(paths):
                return found
            self.settle()
            # The previous round can shrink the window while the receiver
            # prepares this batch. Return a prefix as on an early end.
            if 1 < (depth := self.depth()) < len(paths) <= MAX_WAVE:
                paths = paths[:depth]
        return self._wave(paths)

    def _wave(self, paths, flight=None):
        if self.denied:
            raise Denied("Google declined this session")
        if self.until:  # Even after expiry, the probe must go alone.
            raise Deferred("Google requests are cooling down")
        if (not 2 <= len(paths) <= MAX_WAVE or not self.h2 or
                len(set(paths)) != len(paths)):
            raise ValueError("Invalid mesh wave")
        for path in paths:
            _check_path(path)
        from curl_cffi import CurlError

        for _ in range(min(self._capacity(), len(paths))):
            self.before_read(0)
        # A group that can grow may begin with a few packets and still fill the line.
        width = self.width()
        if not flight or width < BUSY:
            width = min(width, len(paths))
        if len(paths) > self.depth():
            raise Deferred("Mesh concurrency reduced")
        growing = flight is not None and width >= BUSY
        wave = _Wave(self)
        prior = self.request_counts["NodeData"]
        opened = []
        waiting = flight.waiting if flight else deque(paths)
        count = size = suited = 0
        initial, mark, starved = width, None, False

        def steer():
            """Set the streams again after each round of packets, by the rules below.

            A group can run for many seconds. With the streams of its start,
            the line would be half empty for as long after a start or a pause.
            """
            nonlocal width, mark, starved, suited
            state = wave.delivered, time.perf_counter(), wave.blocked, size
            if mark is None or starved:
                # Nothing to measure while there is nothing more to ask for.
                mark, starved = state, False
                return
            done, span, blocked, got = (new-old for new, old in zip(state, mark))
            if done < width:
                return
            mark, suited = state, width
            paced = self.pace and got >= .6*self.pace*span
            if not paced and blocked > max(.04, min(.16, .5*span), .25*span):
                suited = width//2
            elif paced or blocked < max(.02, .05*span):
                suited = min(self._ceiling(width, got, span), 2*width,
                             int(done*(.5+(wave.first_body or 0.))/max(.01, span)))
            # Fewer than BUSY do not refill. That can only come with the next group.
            self.window = max(BUSY, suited)
            width = max(BUSY, min(self.window, self._capacity(), self.stream_limit()))
            flight.width = width
            self.peak_streams = max(self.peak_streams, width)

        def request():
            """Called again whenever a stream ends. An early end is no error."""
            nonlocal count, waiting, starved
            if self.denied or self.until:
                if flight:
                    flight.growing = False
                return None
            if growing and len(wave.responses) >= width:
                return None
            if not waiting:
                starved = True
                if flight and waiting is flight.waiting and wave.emptied is None:
                    wave.emptied = wave.delivered, time.perf_counter()-wave.started
                return None
            if count >= initial:
                if flight and (wave.remaining < WAVE_BODY//2 or flight.held >= HANDOFF):
                    return None  # Until some of the open ones are here.
                if wave.remaining < WAVE_BODY//2 or not self.h2 or not self.more():
                    waiting = ()
                    if flight:
                        flight.growing = False
                    return None
                # A lowered cap need not wait for an entire fast round to
                # complete at the new, slower rate. Drain down to it first.
                if growing and len(wave.responses) >= min(self._capacity(), self.stream_limit()):
                    return None
            path = flight.take() if flight else waiting.popleft()
            count += 1
            now = self.clock()
            kind = path.split("/", 1)[0]
            self.requests += 1
            self.request_counts[kind] += 1
            self.parallel_requests += 1
            gap = round(now - self.last_request, 3) if self.last_request is not None else None
            self.last_request = now
            response = _Response(self, kind, now, gap, wave)
            response.path = path
            wave.responses.append(response)
            if not flight:
                opened.append(path)
            return BASE + path, self.headers_identity if kind == "NodeData" else self.headers_gzip, response

        def deliver(response):
            nonlocal size
            body = response.finish()
            wave.responses.remove(response)
            wave.remaining += response.received
            wave.delivered += 1
            size += len(body)
            self._record(False)
            flight.arrive(response.path, body)
            if growing:
                steer()

        if flight:
            wave.deliver = deliver
            flight.width = width
            flight.growing = growing
        self.waves += 1
        self.peak_streams = max(self.peak_streams, width)
        try:
            try:
                # An HTTP/2 wave can take a full grant interval to open.
                # Use only measured mesh traffic as evidence. Metadata,
                # tiny responses and cold starts do not request extra credit.
                self.opening(prior > 0 and self.bytes_by_kind["NodeData"] >= prior*2*CHUNK)
                self.client.get_many(_Feed(request), self.capacity if growing else width)
                bodies = [r.finish() for r in wave.responses]
            except Exception as exc:
                # Completions need not arrive in issue order. A refusal
                # dominates even a simultaneous cancellation or 404.
                for r in wave.responses:
                    if r.refused:
                        r.check_status()
                if isinstance(exc, CurlError):
                    raise Retry(f"Mesh transport error {int(exc.code)}") from None
                raise
        except (ValueError, Retry):
            self._record(True)
            self.window = 2
            raise
        finally:
            self.opening(False)
            wave.finish()
        for body in bodies:
            self._record(False)
            size += len(body)
        # The provider is faster than the shared cap, so most waits are
        # ordinary pacing. A wave whose bodies arrive near the cap keeps its
        # window, or each one ends with an idle round trip. Shrink for a wait
        # that dominates a fast wave, or for any sustained stall below it,
        # even if the provider's latency is also high.
        first = wave.first_body or 0.
        reading = wave.elapsed - first
        paced = self.pace and size >= .6*self.pace*reading
        if suited:  # Measured on the way.
            if suited < BUSY:
                self.window = max(2, suited)
        elif not paced and wave.blocked > max(.04, min(.16, wave.elapsed * .50), .25*reading if flight else 0.):
            self.window = max(2, self.window // 2)
        elif count >= self.window and (paced or wave.blocked < max(.02, .05*reading if flight else 0.)):
            # No more than this line carries in half a second. On a slow one
            # the packets would only queue up, in front of everybody else's.
            if growing:
                # Only as long as there was always another one to ask for.
                done, span = wave.emptied or (count, wave.elapsed)
                carried = int(done*(.5+first)/max(.01, span-first)) if done >= self.window else self.window
            else:
                carried = int(count*(.5+first)/max(.01, wave.elapsed))
            self.window = min(self._ceiling(width, size, wave.elapsed), self.window*2, max(2, carried))
        return None if flight else dict(zip(opened, bodies, strict=True))

    def _request(self, path):
        from curl_cffi import CurlError

        self.before_read(0)
        if self.denied:
            raise Denied("Google declined this session")
        if self.clock() < self.until:
            raise Deferred("Google requests are cooling down")
        self.requests += 1
        kind = path.split("/", 1)[0]
        self.request_counts[kind] += 1
        now = self.clock()
        gap = round(now - self.last_request, 3) if self.last_request is not None else None
        self.last_request = now
        response = _Response(self, kind, now, gap)
        response.path = path
        self.peak_streams = max(1, self.peak_streams)
        headers = self.headers_identity if kind == "NodeData" else self.headers_gzip
        try:
            self.client.get(BASE + path, headers, response)
        except CurlError as exc:
            # A transport fault after a refusal must not turn it into a retry.
            response.check_status()
            raise Retry(f"Mesh transport error {int(exc.code)}") from None
        finally:
            response.pause()
        return response.finish()

    def close(self):
        """Never take the connection from under the thread that uses it."""
        flight = self.flight
        if flight:
            flight.cancel.set()
            flight.thread.join(timeout=1.)
            if flight.thread.is_alive():
                return  # It holds the handles. The process ends anyway.
        self.client.close()


class _Wave:
    """Charge wall time once, excluding waits in all sibling callbacks."""

    def __init__(self, tx):
        self.tx = tx
        self.responses = []
        self.remaining = WAVE_BODY
        self.started = time.perf_counter()
        self.blocked = 0.
        self.first_body = None
        self.deliver = self.emptied = None
        self.delivered = 0

    def reserve(self, amount):
        start = time.perf_counter()
        try:
            self.tx.before_read(amount)
        finally:
            # One clock for every sibling. A grant wait stops the entire
            # multi loop, including any streams still waiting for headers.
            self.blocked += time.perf_counter() - start

    def finish(self):
        self.elapsed = time.perf_counter() - self.started
        # Break the response -> wave -> response cycle immediately. The
        # next wave must not depend on a cyclic garbage collection to fit.
        self.responses.clear()
        active = max(0., self.elapsed - self.blocked)
        opening = active if self.first_body is None else min(active, self.first_body)
        # Publish a background group's totals together. A job ending during
        # that group has already counted its own waits as they happened.
        with self.tx._timing:
            self.tx.http_open_s += opening
            self.tx.http_read_s += active - opening
            if self.deliver is not None:
                self.tx._background_s += active


class _Response:
    """Bounded curl callbacks for one metadata or mesh response."""

    def __init__(self, tx, kind, start, gap, wave=None):
        self.wave = wave
        self.number = tx.requests
        self.tx, self.kind, self.start, self.gap = tx, kind, start, gap
        self.status = self.header_bytes = self.received = self.credit = 0
        self.headers = {}
        self.reading = False
        self.length = self.decoder = self.stamp = None
        self.result = bytearray()
        self.path = ""

    def complete(self):
        """The stream has ended well. A growing group hands its body over now."""
        if self.wave is not None and self.wave.deliver:
            self.wave.deliver(self)

    def resume(self):
        self.stamp = time.perf_counter() - (self.wave.blocked if self.wave else 0.)

    def pause(self):
        if self.stamp is not None:
            stamp, self.stamp = self.stamp, None
            if self.wave is not None:
                return
            elapsed = time.perf_counter() - stamp
            if self.reading:
                self.tx.http_read_s += elapsed
            else:
                self.tx.http_open_s += elapsed

    def check_cancelled(self):
        if self.tx.cancelled():
            self.check_status()
            raise Deferred("View superseded")

    @property
    def refused(self):
        return self.status in (401, 403, 429, 451) or 300 <= self.status < 400

    def check_status(self):
        tx, code = self.tx, self.status
        if self.refused:
            if not tx.denied:
                tx.denial = dict(code=code, resource=self.kind, request=self.number,
                                 previous_gap_s=self.gap, retry_after=b"retry-after" in self.headers)
                tx.denied = True
                if tx.on_denied:
                    tx.on_denied()
            raise Denied(f"Google HTTP {code}")
        if code in (404, 410) and self.kind != "PlanetoidMetadata":
            raise Missing("Google tile absent")
        if code >= 200 and code != 200:
            tx._retry_after(self.headers.get(b"retry-after", b"").decode("latin1"))
            if code in (404, 410):
                tx.until = max(tx.until, tx.clock() + 60)
                raise Retry("Google root metadata unavailable")
            raise Retry(f"Google HTTP {code}")

    def header(self, line):
        if self.tx.denied:
            raise Denied("Google declined this session")
        # curl delivers complete header lines, including interim responses
        # and trailers. Only the final response can open the body gate.
        self.header_bytes += len(line)
        if self.header_bytes > 65536:
            self.check_status()
            raise ValueError("Mesh response headers too large")
        if self.reading:
            return len(line)
        if line.startswith(b"HTTP/"):
            fields = line.split(None, 2)
            if len(fields) < 2 or len(fields[1]) != 3 or not fields[1].isdigit():
                raise Retry("Invalid mesh response status")
            self.status = int(fields[1])
            if self.status >= 200:
                # If a replacement socket falls back to HTTP/1, a late
                # HTTP/2 response from a sibling must not re-enable waves.
                if fields[0] == b"HTTP/2":
                    self.tx.http2_responses += 1
                elif fields[0].startswith(b"HTTP/1."):
                    self.tx.http1_responses += 1
                self.tx.h2 = fields[0] == b"HTTP/2" and not self.tx.http1_responses
            self.headers.clear()
        elif not line.strip():
            if 100 <= self.status < 200:
                return len(line)
            self.pause()
            self.check_status()
            if self.status != 200:
                raise Retry("Missing mesh response status")
            self._begin()
            self.resume()
        else:
            name, _, value = line.partition(b":")
            key = name.lower()
            if key in (b"content-encoding", b"content-length", b"retry-after"):
                if key in self.headers and self.status == 200:
                    raise ValueError("Ambiguous mesh response headers")
                self.headers[key] = value.strip()
        return len(line)

    def _begin(self):
        encoding = self.headers.get(b"content-encoding", b"identity").lower()
        if encoding == b"gzip" and self.kind != "NodeData":
            self.decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif encoding != b"identity":
            raise ValueError("Unexpected content encoding")
        declared = self.headers.get(b"content-length")
        if declared is not None:
            if len(declared) > 20 or not declared.isdigit():
                raise ValueError("Invalid content length")
            self.length = int(declared)
            if not 0 < self.length <= MAX_BODY:
                raise ValueError("Invalid mesh response size")
        if self.wave is not None and self.wave.first_body is None:
            self.wave.first_body = max(0., time.perf_counter() - self.wave.started - self.wave.blocked)
        self.reading = True
        self._reserve()

    def _deadline(self):
        if self.tx.clock() - self.start > 12:
            raise Retry("Mesh transfer deadline")

    def _reserve(self):
        # Prepay at most the next curl write. Carry unused credit across
        # short chunks. The last known-length grant costs exactly the tail.
        self._deadline()
        target = CHUNK if self.length is None else min(CHUNK, self.length-self.received)
        if target > self.credit:
            if self.wave is None:
                self.tx.before_read(target-self.credit)
            else:
                self.wave.reserve(target-self.credit)
            self.credit = target
            self._deadline()

    def write(self, chunk):
        self.pause()
        if self.tx.denied:
            raise Denied("Google declined this session")
        if not self.reading or len(chunk) > self.credit:
            raise ValueError("Unbudgeted mesh response")
        self.credit -= len(chunk)
        self.received += len(chunk)
        self.tx.bytes += len(chunk)
        self.tx.bytes_by_kind[self.kind] += len(chunk)
        self.tx.receive(len(chunk))
        if self.wave is not None:
            self.wave.remaining -= len(chunk)
            if self.wave.remaining < 0:
                raise ValueError("Concurrent mesh body limit")
        if self.received > MAX_BODY:
            raise ValueError("Mesh body limit")
        if self.decoder is None:
            self.result.extend(chunk)
        else:
            self._inflate(chunk)
        self._reserve()
        self.resume()
        return len(chunk)

    def _inflate(self, chunk):
        while chunk:
            self.tx.check_cpu()
            self._deadline()
            # An extra byte detects overflow at the exact limit without
            # passing zero (unlimited) or needing an unbounded flush.
            limit = min(65536, MAX_METADATA + 1 - len(self.result))
            try:
                block = self.decoder.decompress(chunk, limit)
            except zlib.error as exc:
                raise ValueError("Invalid gzip metadata") from exc
            if self.decoder.unused_data or len(self.result) + len(block) > MAX_METADATA:
                raise ValueError("Trailing or oversized gzip metadata")
            self.result.extend(block)
            chunk = self.decoder.unconsumed_tail

    def finish(self):
        if self.wave is None:
            self._deadline()  # A group checks each of its bodies as it arrives.
        if not self.result or (self.length is not None and self.received != self.length):
            raise Retry("Incomplete mesh body")
        if self.decoder is not None:
            if not self.decoder.eof:
                raise Retry("Incomplete gzip metadata")
            self.tx.gzip_responses += 1
            self.tx.gzip_wire_bytes += self.received
            self.tx.gzip_decoded_bytes += len(self.result)
        if self.kind == "NodeData" and self.tx.seen_nodes is not None:
            seen = self.tx.seen_nodes
            if self.path in seen:
                self.tx.repeat_bytes += self.received
            elif len(seen) < 100_000:
                seen.add(self.path)
            else:
                self.tx.repeat_limit = True
        return self.result


def varint(data, start):
    value = 0
    for offset in range(10):
        if start >= len(data):
            raise ValueError("Truncated varint")
        byte = data[start]
        start += 1
        value |= (byte & 127) << (offset * 7)
        if byte < 128:
            if value > 0xffffffffffffffff:
                break
            return value, start
    raise ValueError("Oversized varint")


def fields(data):
    data = memoryview(data)
    pos = 0
    count = 0
    while pos < len(data):
        key, pos = varint(data, pos)
        field, wire = divmod(key, 8)
        count += 1
        if not field or count > 32768:
            raise ValueError("Invalid message field")
        if wire == 0:
            value, pos = varint(data, pos)
        else:
            if wire == 2:
                size, pos = varint(data, pos)
            elif wire in (1, 5):
                size = 8 if wire == 1 else 4
            else:
                raise ValueError("Unsupported protobuf wire type")
            if pos + size > len(data):
                raise ValueError("Truncated message")
            value = data[pos:pos + size]
            pos += size
        yield field, value


def integer(message, field, default=0):
    value = message.get(field, default)
    if type(value) is not int or not 0 <= value <= 0xffffffff:
        raise ValueError("Expected unsigned field")
    return value


def payload(message, field, default=None):
    value = message.get(field, default)
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise ValueError("Expected binary field")
    return value


def root_epoch(packet):
    node = dict(fields(payload(dict(fields(packet)), 1)))
    epoch = integer(node, 5)
    if not epoch:
        raise ValueError("Missing Google root epoch")
    return epoch


@dataclass(frozen=True, slots=True)
class Node:
    path: str
    epoch: int
    bulk: int
    imagery: int
    flags: int

    def resource(self):
        extra = f"!3u{self.imagery}" if self.flags & 16 else ""
        return f"NodeData/pb=!1m2!1s{self.path}!2u{self.epoch}!2e1{extra}!4b0"


@dataclass(slots=True)
class Refinement:
    """Branch identities and original piece spans, without holding mesh buffers."""
    targets: tuple
    parent: Node | None = None
    children: tuple = ()
    start: int = 0
    stop: int = 0
    rank: int = 16
    work: tuple = ()
    epoch: int = 0
    branches: dict = field(default_factory=dict)
    spans: dict = field(default_factory=dict)
    deeper: dict = field(default_factory=dict)
    allow_deep: bool = False
    alternatives: dict = field(default_factory=dict)
    preview: tuple = ()  # L18 footprints selected over full L17 parent coverage.
    covered: tuple = ()  # Fully inside the current airport protection.

    def resolve_layers(self, parts, weight):
        """Several vertical octants may have the same ground footprint.

        Decode the normal base once, then prefer the layer with actual raised
        surfaces. Metadata order alone can choose an underground layer.
        """
        for code, alternatives in self.alternatives.items():
            current, children = self.branches[code]
            def score(node):
                span = self.spans.get(node)
                return weight(parts[slice(*span)]) if span else -1.
            best = score(current)
            for parent, siblings, leaves in alternatives:
                candidate = score(parent)
                if candidate <= best:
                    continue
                best = candidate
                self.branches[code] = parent, siblings
                for digit in range(8):
                    self.deeper.pop((code, digit), None)
                self.deeper.update(leaves)
                if self.parent == current:
                    self.parent, self.children = parent, siblings
                    self.start, self.stop = self.spans[parent]
                current = parent
        self.alternatives.clear()

    def projected(self, targets):
        """Re-evaluate a displayed base without fetching metadata or geometry."""
        for i, code in enumerate(targets):
            if code not in self.branches:
                continue
            parent, children = self.branches[code]
            if parent in self.spans:
                start, stop = self.spans[parent]
                return replace(self, targets=targets, rank=i, parent=parent,
                               children=children, start=start, stop=stop)
        return None

    def consider(self, node, tree):
        if node.flags & (4 | 8):
            return
        code = (int(node.path[-2]) & 3)*4 + (int(node.path[-1]) & 3)
        children = tuple(child for i in range(8)
                         if (child := tree.get(node.path + str(i))) and not child.flags & 8)
        if not children:
            return
        deeper = {}
        if self.allow_deep:
            # L16's page already includes L20. Never fetch another page here.
            for child in children:
                if not child.flags & 4:
                    leaves = tuple(leaf for j in range(8)
                                   if (leaf := tree.get(child.path + str(j))) and not leaf.flags & 8)
                    if leaves:
                        deeper[code, int(child.path[-1])] = leaves
        if code in self.branches:
            self.alternatives.setdefault(code, []).append((node, children, deeper))
            return
        self.branches[code] = node, children
        self.deeper.update(deeper)
        if code in self.targets and self.targets.index(code) < self.rank:
            self.parent, self.children, self.rank = node, children, self.targets.index(code)


def parse_bulk(packet, prefix):
    messages = []
    defaults = {}
    for field, value in fields(packet):
        if field == 1:
            if len(messages) >= 4680:
                raise ValueError("Oversized metadata tree")
            messages.append(value)
        else:
            defaults[field] = value
    epoch = integer(dict(fields(payload(defaults, 2))), 2)
    imagery = integer(defaults, 5)
    result = {}
    for raw in messages:
        item = dict(fields(raw))
        flags = integer(item, 1)
        length = (flags & 3) + 1
        flags >>= 2
        key = prefix
        for _ in range(length):
            key += str(flags & 7)
            flags >>= 3
        if key in result:
            raise ValueError("Duplicate node")
        result[key] = Node(key, integer(item, 2, epoch), integer(item, 5, epoch),
                           integer(item, 7, imagery), flags)
    return result


@dataclass(frozen=True, slots=True)
class Coverage:
    """Already validated metadata for a read-only coarse coverage check.

    A missing bulk, a different epoch or an unusually complex vertical
    tree must fall through to the regular walk. The planner never opens a
    transfer, updates the receiver's LRU, or assumes an empty child table.
    """
    epoch: int
    expires: float
    trees: dict

    def excludes(self, cell):
        horizontal = cell.path()
        base = len(horizontal)
        visits = 0

        def possible(node, tree):
            nonlocal visits
            visits += 1
            if visits > 64:
                return True
            depth = len(node.path)
            if depth == base:
                return not node.flags & 8
            if node.flags & 4:
                return False
            if depth % 4 == 0:
                tree = self.trees.get((node.path, node.bulk))
                if tree is None:
                    return True
            digit = int(horizontal[depth])
            for octant in (digit, digit+4):
                child = tree.get(node.path+str(octant))
                if child and possible(child, tree):
                    return True
            return False

        return not possible(Node("", self.epoch, self.epoch, 0, 8), None)


class Source:
    """Resolve one visible sector at a time, retaining bounded session metadata."""

    def __init__(self, get, clock=time.monotonic):
        self.get, self.clock = get, clock
        self.persistent = self.completed_work = None
        self.epoch = self.expires = 0
        self.bulks = OrderedDict()
        self.coverage = None
        self.nodes = OrderedDict()
        self.preferred = frozenset()
        # Parsed pieces depend on the replacement mask and tangent frame.
        # Only the validated source packet can be shared between masks.
        self.packets = OrderedDict()
        self.packet_bytes = self.packet_hits = self.packet_reused_bytes = 0
        self.octants = OrderedDict()
        # Unvalidated bodies of the next coarse cells. They came in the
        # spare slots of another wave and are parsed only by their own job.
        self.ahead = OrderedDict()
        self.ahead_bytes = self.ahead_requests = self.ahead_hits = 0
        self.companions = ()
        self.refused_ahead = set()
        self.stock = {}  # The same, for close detail around the parked aircraft.
        self.stock_bytes = self.stock_requests = self.stock_hits = 0
        self.keep_until = 0.
        self.staged = frozenset()
        self.split = False  # Whole models only, no selected branches.
        self.following = ()  # Close models to start on behind the current one.
        self.queued = ()  # Models that the receiver has been asked for already.
        self.urgent = None  # How many of the companions matter more than those.
        self.expected = frozenset()  # Coarse cells the view still wants, in memory or not.
        self.refill_at = 0.
        self.deepest = 0    # The finest level with a mesh that any index page listed.
        self.outlines = {}  # Packets of the models after this one, by cell and level.
        self.oversized = OrderedDict()  # Whole models that cannot fit in this source revision.
        self.supplied = OrderedDict()  # Recently attempted models that older jobs may still predict.
        self.ahead_dropped = self.ahead_dropped_bytes = 0
        self.since, self.shelved, self.roomed = {}, {}, None  # When their last packet came, and what waits.
        self.pages = {}  # Index pages in the group on its way.
        self.overlap = False  # Fetch the next cells while building these.
        self.between = lambda: None
        self.decoded_hits = self.bulk_hits = self.protected_skips = 0
        self.entries = self.decoded = 0
        self.refreshed = -float("inf")
        self.invalid = OrderedDict()
        self.quarantine = OrderedDict()
        self.suspended = False

    def _admit_packet(self, resource):
        if self.suspended:
            raise Denied("Unsupported Google mesh format")
        prior = self.quarantine.get(resource)
        if prior and prior[1] > self.clock() and prior[2] >= 2:
            raise Unavailable("Google response parked after two failed validations")
        return prior

    def _read_packet(self, resource, parse, *, keep_parent=False, body=None):
        prior = self._admit_packet(resource)
        cached = self.packets.get(resource) if keep_parent else None
        data = cached if cached is not None else body if body is not None else self.get(resource)
        try:
            result = parse(data)
        except (struct.error, ValueError, TypeError, OverflowError) as exc:
            self.octants.pop(resource, None)
            if cached is not None:
                self.packet_bytes -= len(self.packets.pop(resource))
            now = self.clock()
            while self.invalid and next(iter(self.invalid.values())) < now-300:
                self.invalid.popitem(last=False)
            key = hashlib.sha256(data).digest()
            self.invalid[key] = now
            self.invalid.move_to_end(key)
            attempts = 1 + int(bool(prior and prior[0] == key and prior[1] > now))
            self.quarantine[resource] = key, now+300, attempts
            self.quarantine.move_to_end(resource)
            while len(self.quarantine) > 256:
                self.quarantine.popitem(last=False)
            if len(self.invalid) >= 10:
                self.suspended = True
                raise Denied("Repeated invalid Google responses") from exc
            raise ValueError("Invalid Google scenery response") from exc
        self.quarantine.pop(resource, None)
        if cached is not None:
            self.packets.move_to_end(resource)
            self.packet_hits += 1
            self.packet_reused_bytes += len(data)
        elif keep_parent and 0 < len(data) <= PACKET_BUDGET:
            # Only successful decodes reach here. A cancelled or malformed
            # response must never become a reusable packet.
            self.packets[resource] = bytes(data)
            self.packet_bytes += len(data)
            budget, count = (SPLIT_BUDGET, SPLIT_PACKETS) if self.split else (PACKET_BUDGET, MAX_PACKETS)
            while self.packet_bytes > budget or len(self.packets) > count:
                self.packet_bytes -= len(self.packets.popitem(last=False)[1])
        return result

    def clear_geometry(self):
        """Release the larger buffers without forcing a new metadata walk."""
        self.decoded = self.packet_bytes = 0
        self.nodes.clear()
        self.packets.clear()
        self.octants.clear()
        if self.clock() >= self.keep_until:
            self.clear_ahead()

    def clear_ahead(self):
        self.ahead_dropped_bytes += self.ahead_bytes
        self.supplied.clear()
        self.ahead.clear()
        self.stock.clear()
        self.ahead_bytes = self.stock_bytes = 0
        self.keep_until = 0.
        self.staged = frozenset()
        self.since, self.shelved, self.roomed = {}, {}, None

    def _held(self, resource):
        """In memory already, so no group has to ask for it."""
        return resource in self.packets or resource in self.ahead or resource in self.stock

    def _take_ahead(self, resource):
        found = self.ahead.pop(resource, None)
        if found is None:
            body = self.stock.pop(resource, None)
            if body is not None:
                self.stock_bytes -= len(body)
                self.stock_hits += 1
            return body
        body, cell = found
        self.ahead_bytes -= len(body)
        self.ahead_hits += 1
        self.staged = self.staged - {cell}
        return body

    def _keep_ahead(self, plans, bodies):
        """Hold them for their cells. A cell is ready once its last packet is here."""
        ready = set(self.staged)
        for cell, resources in plans.items():
            held = [key for key in resources if key in bodies]
            if held:
                self.since[cell] = self.clock()
            for key in held:
                # Several quarters can name the same parent again after it
                # was used and evicted. Only one copy occupies the store.
                if key in self.ahead:
                    previous, owner = self.ahead[key]
                    self.ahead_bytes -= len(previous)
                    ready.discard(owner)
                self.ahead[key] = bodies[key], cell
                self.ahead_bytes += len(bodies[key])
            if held and all(key in self.ahead for key in resources):
                ready.add(cell)
        while self.ahead and (self.ahead_bytes > AHEAD_BUDGET or len(self.ahead) > MAX_AHEAD):
            body, cell = self.ahead.popitem(last=False)[1]
            self.ahead_bytes -= len(body)
            self.ahead_dropped_bytes += len(body)
            ready.discard(cell)
        self.staged = frozenset(ready)

    def _make_room(self, cell, count):
        """Forget cells that nobody waits for, oldest first, until a group fits.

        A departure fetches far more land than its first view shows, and close
        models take the place of much of it. Left in the store, that land
        would keep out the packets of the next models for the whole flight.

        Over Rio the store was full of models that could not be built, and all
        of them were still wanted. For the last seven minutes nothing came
        ahead any more, and the area below the aircraft stayed coarse.
        """
        now = self.clock()
        if self.roomed is None:
            self.roomed = now  # Before a flight begins, everything has to wait.

        def full():
            return self.ahead_bytes >= AHEAD_BUDGET*3//4 or len(self.ahead) > MAX_AHEAD-count

        if not full():
            return
        tasks = tuple(dict.fromkeys((*self.queued, *self.following)))
        place = {}
        for i, (other, _) in enumerate(tasks):
            place.setdefault(other, i)
        keep = {cell, *self.companions, *self.expected, *(other for other, _ in self.queued)}
        owners = {}
        for key, (_, owner) in self.ahead.items():
            owners.setdefault(owner, []).append(key)
        self.since = {owner: self.since.get(owner, now) for owner in owners}
        self.shelved = {owner: until for owner, until in self.shelved.items() if until > now}
        lacking = next((i for i, task in enumerate(tasks) if not self.complete(*task)), len(tasks))
        spare = [owner for owner in owners if owner not in keep and owner not in place]
        spare += sorted((owner for owner in owners if owner not in keep and place.get(owner, 0) >= lacking+SWAP),
                        key=place.get, reverse=True)
        stuck = [owner for owner in owners if owner != cell and now-max(self.since[owner], self.roomed) > STUCK_S]
        gone = set()
        for owner in dict.fromkeys((*spare, *stuck)):
            keys = owners[owner]
            if owner in stuck and (owner in keep or owner in place):
                self.shelved[owner] = now+STUCK_S
            for key in keys:
                size = len(self.ahead.pop(key)[0])
                self.ahead_bytes -= size
                self.ahead_dropped_bytes += size
            self.ahead_dropped += len(keys)
            gone.add(owner)
            if not full():
                break
        if gone:
            self.staged = self.staged - gone

    def _land(self, wait=False):
        """Take over what came in while this thread was building."""
        flight = getattr(self.get, "flight", None)
        if flight is None:
            return
        if wait:
            self.get.settle()
        done = flight.done.is_set()  # Look before collecting, or the last one gets lost.
        bodies = flight.collect()
        if bodies:
            self.ahead_requests += len(bodies)
            self._keep_ahead(flight.plans, bodies)
            for resource in self.pages.keys() & bodies.keys():
                page = self.pages.pop(resource)
                if page.epoch and self.epoch:
                    try:
                        self._page(page, bodies[resource])
                    except ValueError:
                        pass  # Counted. The model that needs it asks again.
        if not done:
            return
        self.get.flight = None
        self.pages = {}
        if isinstance(flight.error, Missing):
            # Leave each of those cells to its own job.
            self.refused_ahead.update(flight.plans.keys()-self.staged)
        elif flight.error and not isinstance(flight.error, (Unavailable, Retry, Deferred, ValueError)):
            raise flight.error  # A refusal, or a fault of our own. Never hide either.

    def _launch(self):
        if not self.overlap or not self.companions or getattr(self.get, "flight", self) is not None:
            return
        self._open_land()
        plans = self._fill({}, self.get.depth())
        paths = tuple(key for keys in plans.values() for key in keys)
        if len(paths) > 1:
            self.get.launch(paths, plans)

    def _open_land(self):
        """Index pages of the next land. One covers many areas, so this is rarely more than a look.

        In a full group of packets they would hold back all of that land. The
        current model is complete without them, so it never fails because of them.
        """
        cells = [(cell, cell.level) for cell in self.companions[:16]
                 if cell not in self.staged and cell not in self.refused_ahead]
        if cells and self.clock() < self.expires and isinstance(self.get, Transport):
            try:
                self._open_pages(cells, lambda: None)
            except (Retry, Deferred):
                pass

    def prepare(self, cells, check):
        """Hold the coarse packets of these cells before a view asks for them.

        Same requests as the regular jobs would send, nearest cell first.
        Nothing is decoded. Stop at the memory limit, never evict a nearer one.
        """
        if self.persistent:
            self.persistent.hint((cell.ident, cell.level) for cell in cells)
        self._open_pages([(cell, cell.level) for cell in cells], check)
        for cell in cells:
            check()
            try:
                self.plan(cell, cell.level)
            except (Unavailable, ValueError):
                continue
        self.companions = cells
        self.keep_until = self.clock()+STOCK_SECONDS
        while self.ahead_bytes < DEPARTURE[0] and len(self.ahead) <= DEPARTURE[1]:
            check()
            width = self.get.width()
            if width < 2:
                raise Deferred("Waiting for imagery")
            plans = self._fill({}, self.get.depth())
            paths = tuple(key for keys in plans.values() for key in keys)
            if len(paths) < 2:
                break
            try:
                bodies = self.get.mesh_wave(paths)
            except Missing:
                self.refused_ahead.update(plans)
                continue
            self.ahead_requests += len(bodies)
            self._keep_ahead(plans, bodies)
            self.between()

    def stock_up(self, areas, check):
        """Hold the packets of these models, in this order, for the first minutes.

        The jobs that build them would send the same requests one after the
        other, once a camera exists. Nothing is decoded here.
        """
        want = OrderedDict()

        def receive(least):
            while len(want) >= least and self.stock_bytes < STOCK_BUDGET:
                check()
                if self.get.width() < 2:
                    raise Deferred("Waiting for imagery")
                paths = tuple(key for key, _ in zip(want, range(self.get.depth())))
                try:
                    bodies = self.get.mesh_wave(paths)
                except Missing:
                    # One of them is absent. Leave them to their own jobs.
                    bodies = {}
                    for key in paths:
                        del want[key]
                for key, body in bodies.items():
                    del want[key]
                    self.stock[key] = body
                    self.stock_bytes += len(body)
                self.stock_requests += len(bodies)
                self.between()

        for i, (cell, level) in enumerate(areas):
            if self.stock_bytes >= STOCK_BUDGET:
                return
            check()
            if not i % 16:
                if self.persistent:
                    self.persistent.hint((c.ident, l) for c, l in areas[i:i+16])
                self._open_pages(areas[i:i+16], check)
            if self.persistent and self.persistent.hold(cell, level):
                continue
            try:
                work = self.plan(cell, level)
                for node, _ in work:
                    if not self._held(key := node.resource()):
                        self._admit_packet(key)
                        want[key] = None
            except (Unavailable, ValueError):
                continue
            receive(max(3*MAX_STREAMS, self.get.depth()))
        receive(2)

    def _open_pages(self, models, check):
        """Index pages for these models, in groups instead of one by one."""
        self.current_epoch()
        for _ in range(4):  # Each page can lead to one four levels deeper.
            want = {}
            for cell, level in models:
                try:
                    self.plan(cell, level, required_epoch=self.epoch, resident=True)
                except NoPage as absent:
                    want.update((page.resource, page) for page in absent.pages
                                if page.resource not in self.quarantine)
                except (Unavailable, ValueError):
                    continue
            width = self.get.depth() if self.get.width() > 1 else 0
            if not width or not want:
                return
            if len(want) == 1:
                # It names the pages below it, and those can share a group.
                try:
                    self._page(*want.values())
                except (Unavailable, ValueError):
                    return
                continue
            order = tuple(want)
            for i in range(0, len(order), width):
                check()
                if len(order[i:i+width]) < 2 or self.get.depth() < width:
                    break
                try:
                    bodies = self.get.mesh_wave(order[i:i+width])
                except Missing:
                    return
                for resource, body in bodies.items():
                    try:
                        self._page(want[resource], body)
                    except ValueError:
                        return

    def _fill(self, need, width, pages=None):
        """Give the free slots of an admitted wave to the next coarse cells.

        Their own job would send exactly the same request a moment later,
        alone. Use resident metadata only. Never wait for a page, refresh the
        root or split a cell between two waves for a companion. Absent index
        pages go into pages, if given, and into the wave. Their cells come
        with the next one.
        """
        plans, ready = {}, []
        room = width - len(need)
        flight = getattr(self.get, "flight", None)
        flying = flight.plans if flight else ()
        for cell in self.companions:
            if room <= 0:
                break
            if cell in self.staged or cell in self.refused_ahead or cell in flying or cell in self.shelved:
                continue
            if self.persistent and self.persistent.hold(cell, cell.level):
                continue
            try:
                work = self.plan(cell, cell.level, required_epoch=self.epoch, resident=True)
                missing = tuple(dict.fromkeys(
                    node.resource() for node, mask in work
                    if (node, mask, cell) not in self.nodes and node.resource() not in self.packets
                    and node.resource() not in self.stock))
                if not missing:
                    ready.append(cell)  # Close models have brought all of it already.
                    continue
                if len(missing) > room or any(key in need or key in self.ahead for key in missing):
                    continue
                for key in missing:
                    self._admit_packet(key)
            except NoPage as absent:
                if pages is not None:
                    room -= self._ask_pages(absent.pages[:room], need, pages)
                continue
            except (Unavailable, ValueError):
                continue
            plans[cell] = missing
            need.update(dict.fromkeys(missing))
            room -= len(missing)
        if ready:
            self.staged = self.staged.union(ready)
        return plans

    def _ask_pages(self, absent, need, pages):
        """Put index pages into a group. The count of those that nothing brings yet."""
        before = len(need)
        for page in absent:
            if (page.resource not in need and page.resource not in self.quarantine
                    and not self._coming(page.resource)):
                pages[page.resource] = page
                need[page.resource] = None
        return len(need)-before

    def reset(self):
        if self.persistent and self.epoch:
            self.persistent.reset()
        self.completed_work = None
        self.epoch = self.expires = self.entries = 0
        self.refused_ahead.clear()
        self.oversized.clear()
        self.coverage = None
        self.bulks.clear()
        self.keep_until = 0.
        self.clear_geometry()

    def _bulk(self, prefix, epoch):
        key = (prefix, epoch)
        if key in self.bulks:
            self.bulk_hits += 1
            self.bulks.move_to_end(key)
            return self.bulks[key]
        return self._page(NoPage(prefix, epoch))

    def _page(self, page, body=None):
        """Read one index page, or take the body that a group brought."""
        key = prefix, epoch = page.prefix, page.epoch
        tree = self._read_packet(page.resource, lambda packet: parse_bulk(packet, prefix), body=body)
        self.entries -= len(self.bulks.pop(key, ()))
        self.bulks[key] = tree
        self.entries += len(tree)
        if len(prefix) >= 16:
            self.deepest = max(self.deepest, max((len(path) for path, node in tree.items()
                                                  if not node.flags & 8), default=0))
        while len(self.bulks) > 384 or self.entries > 130000:
            self.entries -= len(self.bulks.popitem(last=False)[1])
        self._publish_coverage()
        return tree

    def _publish_coverage(self):
        # Publish only a shallow index. The receiver never edits a parsed
        # tree, and the next snapshot promptly forgets all evicted trees.
        self.coverage = Coverage(self.epoch, self.expires,
                                 {k: v for k, v in self.bulks.items() if len(k[0]) < 16})

    def current_epoch(self):
        """Recheck an expired root before reusing a version-specific result."""
        if self.clock() >= self.expires:
            epoch = self._read_packet("PlanetoidMetadata", root_epoch)
            if epoch != self.epoch:
                self.reset()
            self.epoch, self.expires = epoch, self.clock() + 900
            self._publish_coverage()
        return self.epoch

    def _too_large(self, cell, level, reason, *, remember):
        # Older forecasts can outlive both a failed job and its packets.
        # Never apply a whole model's limit to a preview or its quarters.
        if self.split and remember:
            self.outlines.pop((cell, level), None)
            self.oversized[cell, level] = reason
            if len(self.oversized) > 256:
                self.oversized.popitem(last=False)
        return ValueError(reason)

    def plan(self, cell, level, refinement=None, *, required_epoch=None, resident=False):
        if level not in (cell.base, cell.sharpest):
            raise ValueError("Unsupported detail level")
        if required_epoch is None:
            self.current_epoch()
        elif required_epoch != self.epoch or self.clock() >= self.expires:
            raise Unavailable("Source revision no longer current")
        if (self.oversized and self.split and refinement is None and not self.suspended
                and not self.quarantine and not getattr(self.get, "denied", False)):
            reason = self.oversized.get((cell, level))
            if reason:
                raise ValueError(reason)
        horizontal = cell.path()
        base = len(horizontal)
        work = []
        absent = []
        visited = 0
        coarser = False

        def visit(node, tree):
            nonlocal visited, coarser
            visited += 1
            if visited > 512:
                raise ValueError("Unbounded octree")
            depth = len(node.path)
            mask = 0
            if depth < level and not node.flags & 4:
                if not depth % 4:
                    if resident and (node.path, node.bulk) not in self.bulks:
                        absent.append(NoPage(node.path, node.bulk))
                        return True  # Look for the others. There is no plan now.
                    tree = self._bulk(node.path, node.bulk)
                if depth < base:
                    digit = int(horizontal[depth])
                    octants = (digit, digit + 4)
                else:
                    octants = range(8)
                for octant in octants:
                    # The first close pass can leave the less important L17
                    # surfaces in place. Never skip descendants if this node
                    # has no mesh to cover them. Only visited children set bits.
                    child = tree.get(node.path + str(octant))
                    if child and depth == 17 and refinement is not None and not node.flags & 8:
                        code = (int(node.path[-1]) & 3)*4+(octant & 3)
                        if refinement.preview and code not in refinement.preview:
                            continue
                        if code in refinement.covered:
                            # Leave parent bits intact, exactly as in a preview.
                            # Count omitted mesh candidates, not HTTP requests.
                            self.protected_skips += int(not child.flags & 8)
                            continue
                    if child and visit(child, tree):
                        mask |= 1 << octant
            if depth < base:
                if base > 16 and depth >= 16 and not node.flags & 8:
                    left = ~mask & sum(1 << octant for octant in octants) if depth < level and not (
                        node.flags & 4) else 0x11 << int(horizontal[depth])
                    if left and depth == base-1:
                        # The parent still covers part of this quarter.
                        work.append((node, 255 & ~left))
                    elif left == 0x11 << int(horizontal[depth]):
                        coarser = True
                return False
            if not node.flags & 8 and mask != 255:
                if len(work) >= MAX_PARTS:
                    raise self._too_large(cell, level, "Too many mesh pieces",
                                          remember=refinement is None and not absent)
                if refinement is not None and depth == 18:
                    refinement.consider(node, tree)
                work.append((node, mask))
            return mask == 255 or not node.flags & 8

        visit(Node("", self.epoch, self.epoch, 0, 8), None)
        if absent:
            absent[0].pages = tuple(absent)
            raise absent[0]
        if base > 16:
            if coarser and not work:
                raise NoFiner("Only a coarser mesh covers this quarter")
            if work and level == cell.sharpest and all(len(node.path) < level for node, _ in work):
                raise NoFiner("No finer local coverage")
            if not work:
                raise Nothing("No Google mesh in this quarter")
        if not work:
            raise Unavailable("No Google mesh at this level")
        if level == 18 and all(len(node.path) <= 16 for node, mask in work):
            raise Unavailable("No finer local coverage")
        return work

    def _group(self, work, start, cell, width):
        """The next pieces with at most one wave of packets not held yet."""
        need, stop = {}, start
        while stop < len(work) and stop < start+4*width:
            node, _ = work[stop]
            key = node.resource()
            if key not in need and not self._held(key) and not self._coming(key):
                if len(need) == width:
                    break
                self._admit_packet(key)
                need[key] = None
            stop += 1
        return stop, need

    def _coming(self, resource):
        flight = self.get.flight
        return flight is not None and (resource in flight.paths or resource in flight.bodies)

    def land(self):
        """Take over what came in. Called between two models."""
        if self.split and isinstance(self.get, Transport):
            self._land()

    def feed(self):
        """Between two models, keep a group growing and wait a moment for more of it. False without one."""
        flight = self.get.flight if self.split and isinstance(self.get, Transport) else None
        if flight is None or not flight.paths:
            return False
        self._refill((), 0, None, self.get.depth())
        flight.wait(flight.paths)
        return True

    def complete(self, cell, level):
        """Nothing more to wait for: every packet is here, or it fails without one."""
        try:
            return all(map(self._held, self._outline(cell, level)))
        except NoPage:
            return False
        except (Unavailable, ValueError):
            return True

    def _outline(self, cell, level):
        """The packets of a coming model. Walk its index once, not for every group."""
        found = self.outlines.get((cell, level))
        if found is None or found[0] != self.epoch:
            work = self.plan(cell, level, required_epoch=self.epoch, resident=True)
            keys = dict.fromkeys((n.resource(), mask) for n, mask in work)
            found = self.outlines[cell, level] = self.epoch, tuple(keys)
        # A parent may have been decoded since this outline was made.
        return (key for key, mask in found[1] if not mask or not self._replaced(key, mask))

    def _replaced(self, key, mask):
        """All strip runs of this revision are hidden by children in this model."""
        occupied = self.octants.get(key, 255)
        return (occupied != 255 and not occupied & ~mask
                and key not in self.quarantine and not self.suspended)

    def _send_ahead(self, work, start, skip, cell, width, lead=()):
        """Keep the line busy while this thread decodes what is here already.

        Start a group, or fill up the one that is still growing. lead goes
        before everything else, since the receiver waits for it.

        Coarse land that matters more than the next close models gets up to
        half of it, so that detail never stops the land and the land never
        stops detail. Other land gets an eighth: close models follow each other
        without a pause, and it would only come after the last one. Then come
        the rest of this model and the models after it, in their order, until
        the wave is full. An area without its index page gets that page now and
        its packets with the next wave.
        """
        flight = getattr(self.get, "flight", self)
        if flight is self:
            return
        refill = not flight or lead or flight.short
        if not refill and not (self.companions and flight.growing and width >= BUSY):
            return
        if refill:
            self._make_room(cell, width)
        need = dict.fromkeys(lead)
        skip = {**skip, **need}
        first = width//2 if self.urgent is None else min(width//2, max(width//8, self.urgent))
        plans, pages = {}, {}
        landed = False
        if self.companions and width >= BUSY and first:
            plans = self._fill(need, first, pages)
            # Newly visible land need not wait for the long detail queue
            # to run short. Insert it after the current model, before guesses.
            if flight and flight.growing and len(need) > len(lead):
                land = tuple(key for key in need if key not in lead)
                if flight.extend(land, plans, first=True, after=flight.plans.get(cell, ())):
                    self.pages.update(pages)
                    need, plans, pages = dict.fromkeys(lead), {}, {}
                    landed = True
        if not refill:
            return
        coming = len(flight.paths) if flight else 0

        def add(owner, keys):
            more = []
            for key in keys:
                if len(need)+len(more) >= width:
                    break
                if key not in skip and key not in need and not self._held(key) and not self._coming(key):
                    self._admit_packet(key)
                    more.append(key)
            if more:
                plans[owner] = tuple(more)
                need.update(dict.fromkeys(more))

        add(cell, [node.resource() for node, _ in work[start:start+4*width]])
        if lead:
            plans[cell] = (*lead, *plans.get(cell, ()))
        ahead = dict.fromkeys((*self.queued, *self.following))
        self.outlines = {task: self.outlines[task] for task in ahead if task in self.outlines}
        # One refill can add 864 packets. Leave space for those already
        # coming and count each new model before looking another one up.
        # Keep the same reserve for queued jobs and the current model.
        spare = AHEAD_BUDGET*3//4 - self.ahead_bytes
        slots = MAX_AHEAD - width - len(self.ahead) - coming
        average = max(1, self.ahead_bytes // max(1, len(self.ahead)))
        # Do not fill the whole store with a prediction of a moving view.
        # One wave beyond actual jobs is enough to overlap the next turn.
        horizon = max(3*MAX_STREAMS, width) - len(self.ahead) - coming
        forecast = min(slots, spare//average - coming, horizon)
        for other, level in ahead:
            if len(need) >= width or spare <= 0 or slots < 0:
                break
            if (other, level) not in self.queued:
                if len(need) >= forecast:
                    break
                if (other, level) in self.supplied:
                    continue  # Only a real job can request this model again.
            if other == cell or other in plans or other in self.shelved:
                continue
            saved = self.persistent and self.persistent.hold(other, level)
            if saved and (other, level) not in self.queued:
                continue
            try:
                # Queued restores need the live index but never the mesh.
                keys = self._outline(other, level)
                if not saved:
                    add(other, keys)
            except NoPage as absent:
                self._ask_pages(absent.pages[:width-len(need)], need, pages)
            except (Unavailable, ValueError):
                continue
        if self.companions and len(need) < width:
            plans.update(self._fill(need, width, pages))
        lead = tuple(lead)
        early = {cell: plans[cell] for cell, _ in self.queued if cell in plans} if flight else {}
        rush = tuple(key for keys in early.values() for key in keys if key not in lead)
        rest = tuple(key for key in need if key not in pages and key not in lead and key not in rush)
        if flight and lead and not flight.extend(lead, {cell: lead}, first=True):
            self._land(True)  # It takes no more. Begin the next one with these.
            flight = None
        if flight:
            # Repeatedly prepending the next jobs can strand the very packet
            # the receiver is waiting for, for the whole length of a group.
            first = not landed and flight.paths.isdisjoint(flight.plans.get(cell, ()))
            if pages and flight.extend(tuple(pages), first=first):
                self.pages.update(pages)
            if rush:
                flight.extend(rush, early, first=first, after=self.pages)
            if rest:
                rested = set(rest)
                flight.extend(rest, {c: own for c, keys in plans.items()
                                     if (own := tuple(key for key in keys if key in rested))})
        elif len(need) > 1:
            self.pages = pages
            self.get.launch((*lead, *pages, *rest), plans)

    def _stream(self, work, cell, check):
        """Packets of one complete model, with the line busy all the time."""
        if self.octants:
            # Keep the complete source plan for cache identity. Consume any
            # body already on its way or in prefetch in the usual order.
            work = [(node, mask) for node, mask in work
                    if not mask or not self._replaced(key := node.resource(), mask)
                    or key in self.ahead or key in self.stock or self._coming(key)]
        cursor = lost = 0
        while cursor < len(work):
            self._land()
            self.between()
            width = self.get.depth()
            stop, need = self._group(work, cursor, cell, max(1, width))
            bodies, lead = {}, ()
            if need and self.overlap and lost < 2 and width >= 3*BUSY:
                # Next in line. Use each one as it arrives.
                check()
                lead = tuple(need)
                self._send_ahead(work, stop, {}, cell, width, lead)
            elif len(need) > 1:
                check()
                bodies = self.get.mesh_wave(tuple(need))
                width = min(width, self.get.depth())  # The window may have shrunk.
                if len(bodies) < len(need):
                    # It ended early. The rest begins the next group.
                    stop = next(i for i in range(cursor, stop)
                                if (key := work[i][0].resource()) in need and key not in bodies)
                    need = dict.fromkeys(bodies)
            if width > 1 and self.overlap and not lead:
                # These bodies are not in the cache yet. Look past them.
                self._send_ahead(work, stop, need, cell, width)
            if len(need) > 1:
                self.between()
            for i in range(cursor, stop):
                node, mask = work[i]
                key = node.resource()
                body = bodies.pop(key, None)
                if body is None and key not in self.packets:
                    if not self._arrives(key, work, stop, cell, width) and (key in lead or key not in need):
                        # Its group ended without it. Put it in the next one.
                        # After a second failure this model gets one of its
                        # own, which also reports why.
                        lost += key in lead
                        stop = i
                        break
                    body = self._take_ahead(key)
                    if width >= 3*BUSY:
                        self._refill(work, stop, cell, width)
                yield node, mask, body
            cursor = stop

    def _refill(self, work, start, cell, width):
        """Building takes longer than the group needs to run dry. Look in between."""
        now = time.monotonic()
        if self.overlap and now >= self.refill_at:
            self._land()
            self._send_ahead(work, start, {}, cell, width)
            self.refill_at = time.monotonic()+REFILL_S

    def _arrives(self, resource, work, start, cell, width):
        """Wait for a packet on its way, and meanwhile ask for more. False if it never comes."""
        while not self._held(resource):
            flight = self.get.flight
            if flight is None or flight.absent((resource,)):
                return False
            self._refill(work, start, cell, width)
            self.get.wait_for(flight, (resource,))
            if self.get.cancelled():
                raise Deferred("View superseded")
            self._land()
            self.between()
        return True

    def _packets(self, work, cell, check):
        if self.split and isinstance(self.get, Transport):
            yield from self._stream(work, cell, check)
            return
        # Only request a bounded prefix of the current, already admitted
        # cell. Recheck cache hits after every group and decode in plan order.
        cursor = 0
        while cursor < len(work):
            # A coarse cell already held in memory can be built here, between
            # two groups. It never waits for the rest of a long upgrade.
            flight = getattr(self.get, "flight", None)
            self._land(flight and any(node.resource() in flight.paths for node, _ in work[cursor:]))
            self.between()
            width = self.get.width() if isinstance(self.get, Transport) else 1
            first = cursor
            bodies = {}
            need = {}
            # Cache hits don't consume HTTP slots. Limit lookahead to two
            # windows and recheck admission before every group of misses.
            while cursor < min(len(work), first+2*width):
                node, mask = work[cursor]
                cursor += 1
                if width == 1:
                    break
                key = node.resource()
                if (node, mask, cell) not in self.nodes and not self._held(key):
                    self._admit_packet(key)
                    need[key] = None
                    if len(need) == width:
                        break
            group = work[first:cursor]
            own = tuple(need)
            plans = self._fill(need, width) if own and self.companions else {}
            if len(need) > 1:
                check()
                try:
                    bodies = self.get.mesh_wave(tuple(need))
                except Missing:
                    if not plans:
                        raise
                    # One absent companion must not fail this cell. Ask for
                    # its own packets again and leave those cells to a normal job.
                    self.refused_ahead.update(plans)
                    plans = {}
                    check()
                    bodies = self.get.mesh_wave(own) if len(own) > 1 else {}
                if plans:
                    self.ahead_requests += sum(map(len, plans.values()))
                    self._keep_ahead(plans, bodies)
            if cursor >= len(work):
                self._launch()
            for node, mask in group:
                key = node.resource()
                body = bodies.pop(key, None)
                if body is None and (node, mask, cell) not in self.nodes and key not in self.packets:
                    body = self._take_ahead(key)
                yield node, mask, body

    def _evict(self):
        while self.nodes and (self.decoded + self.packet_bytes > GEOMETRY_BUDGET
                              or len(self.nodes) > 256):
            # A parent with every triangle masked out occupies a slot
            # but cannot contribute to cached_base(). Reclaim it before
            # breaking a complete street. The byte limit still applies.
            if len(self.nodes) > 256:
                empty = next((k for k, (parts, _) in self.nodes.items() if k[1] and not parts), None)
                if empty is not None:
                    self.decoded -= self.nodes.pop(empty)[1]
                    continue
            # Prefer only currently nearby bases. This is an eviction order,
            # never a pin. Under pressure even the closest cell can be evicted.
            victim = next(iter(self.nodes))
            if victim[2] in self.preferred:
                victim = next((k for k in self.nodes if k[2] not in self.preferred), victim)
            self.decoded -= self.nodes.pop(victim)[1]

    def _decode(self, node, mask, cell, check, *, retain_octants=False, body=None, preview=False):
        key = node, mask, cell
        if key in self.nodes:
            self.decoded_hits += 1
            self.nodes.move_to_end(key)
            return self.nodes[key][0]
        def read(packet):
            check()
            parts = []
            size = 256
            decoded = (decode(packet, mask, cell, retain_octants=True) if retain_octants
                       else decode(packet, mask, cell))
            for piece in decoded:
                piece.level = len(node.path)
                if piece.octants is not None:
                    size += piece.octants.nbytes
                size += (piece.xyz.nbytes + piece.faces.nbytes + piece.uv.nbytes +
                         len(piece.jpeg) + 1024)
                if size > 32 << 20:
                    raise ValueError("Decoded node too large")
                parts.append(piece)
                check()
            if self.split and FAST_FEED and (resource not in self.packets or resource not in self.octants):
                # Only a complete, validated decode can establish this.
                self.octants[resource] = _occupied(packet)
                if len(self.octants) > MAX_OCTANTS:
                    self.octants.popitem(last=False)
            return parts, size
        # A follow-up walk may apply a different mask to exactly the same
        # L16 or first-pass L17 packet. Do not cache unrelated intermediates.
        parent = self.split or not (node.flags & 4) and (
            len(node.path) == 16 or (len(node.path) == 17 and (preview or node.resource() in self.packets)))
        resource = node.resource()
        parts, size = self._read_packet(resource, read, keep_parent=parent, body=body)
        if self.split:
            return parts
        self.nodes[key] = parts, size
        self.decoded += size
        self._evict()
        return parts

    def pieces(self, cell, level, check=lambda: None, *, refinement=None):
        # A 404 can mean an epoch changed. Refresh once, never loop over
        # missing coverage or spend the imagery retry budget.
        try:
            return self._pieces(cell, level, check, refinement)
        except Missing:
            if self.clock()-self.refreshed < 60:
                raise
            self.refreshed = self.clock()
            self.expires = 0
            check()
            return self._pieces(cell, level, check, refinement)

    def _pieces(self, cell, level, check, refinement=None, *, required_epoch=None):
        if refinement is not None:
            # A root refresh can replace the selected branch.
            refinement.alternatives.clear()
            refinement.branches.clear()
            refinement.spans.clear()
            refinement.deeper.clear()
            refinement.parent = None
            refinement.children = ()
            refinement.rank = 16
            refinement.start = refinement.stop = 0
        if required_epoch is None and isinstance(self.get, Transport):
            # The sharpest levels have one page for each small piece of ground.
            self._open_pages([(cell, level)], check)
        work = self.plan(cell, level, refinement, required_epoch=required_epoch)
        if refinement is not None:
            refinement.epoch = self.epoch
        if self.split and level >= 18:
            # Even a failed transfer ends the forecast. Older jobs must not
            # retry it ahead of the scheduler or refill an evicted success.
            self.supplied[cell, level] = None
            self.supplied.move_to_end((cell, level))
            if len(self.supplied) > SWAP:
                self.supplied.popitem(last=False)
        result = self._assemble(cell, work, check, refinement, level=level)
        # Publish only the plan of a successful attempt, after any 404 retry
        # and after nested side jobs have finished changing the receiver state.
        if self.persistent:
            self.completed_work = (cell, level, self.epoch, tuple(work)) if refinement is None else None
        return result

    def expand(self, cell, previous, refinement, check):
        """Fill in the remaining L18 footprints without refreshing or retrying."""
        if not previous.preview or (refinement.preview and
                                    not set(previous.preview) < set(refinement.preview)):
            raise ValueError("Expected an expanding level-18 footprint")
        return self._pieces(cell, 18, check, refinement, required_epoch=previous.epoch)

    def restore(self, cell, detail, check):
        """Recover only missing pieces of a previously validated L18 base."""
        if self.epoch != detail.epoch or not detail.work or self.clock() >= self.expires:
            raise Unavailable("Base revision no longer current")
        fresh = replace(detail, spans={})
        result = self._assemble(cell, detail.work, check, fresh)
        if fresh.spans != detail.spans:
            raise Unavailable("Restored base spans changed")
        return result

    def _assemble(self, cell, work, check, refinement, *, level=None):
        epoch = self.epoch
        result = []
        triangles = vertices = compressed = 0
        contributing = []
        for node, mask, body in self._packets(work, cell, check):
            check()
            selectable = refinement is not None and len(node.path) == 18
            start = len(result)
            for piece in self._decode(node, mask, cell, check, retain_octants=selectable, body=body,
                                      preview=bool(refinement and refinement.preview)):
                triangles += len(piece.faces)
                vertices += len(piece.xyz)
                compressed += len(piece.jpeg)
                if (triangles > MAX_TRIANGLES or vertices > MAX_VERTICES or
                        compressed > MAX_CELL_JPEG or len(result) >= MAX_PARTS):
                    raise self._too_large(cell, level, "Cell exceeds geometry budget",
                                          remember=refinement is None and self.epoch == epoch)
                result.append(piece)
            if refinement is not None and len(result) > start:
                contributing.append((node, mask))
            if selectable and len(result) > start:
                refinement.spans[node] = start, len(result)
                if node == refinement.parent:
                    refinement.start, refinement.stop = start, len(result)
            del body
        if not result:
            # An empty fine node can still have masked a visible parent strip.
            # Let the plain quarter settle whether the ground is empty.
            if cell.level > 16 and level == cell.sharpest:
                raise NoFiner("Empty mesh")
            raise (Nothing if cell.level > 16 else Unavailable)("Empty mesh")
        if refinement is not None:
            # Masked parents that produced no triangles have no span.
            # Their eviction must not force a cold recovery of this base.
            refinement.work = tuple(contributing)
        return result

    def cached_base(self, cell, detail):
        """Try a deferred upgrade without another metadata walk or base transfer."""
        if self.epoch != detail.epoch or self.clock() >= self.expires:
            return None
        pieces = []
        for node, mask in detail.work:
            cached = self.nodes.get((node, mask, cell))
            if cached is None:
                return None
            pieces.extend(cached[0])
        return pieces or None

    def refine(self, cell, base, detail, check, *, reserved=()):
        """Build the replacement separately so failure cannot cut holes in the parent."""
        groups = self.child_groups(cell, base, detail, check, reserved=reserved)
        retained = uncovered(base[detail.start:detail.stop], groups)
        added = [p for group in groups.values() for p in group]
        return base[:detail.start] + retained + base[detail.stop:] + added, len(added), len(groups)

    def child_groups(self, cell, base, detail, check, *, reserved=()):
        return self.child_batch(cell, base, {0: detail}, check, reserved=reserved)[0]

    def child_batch(self, cell, base, branches, check, *, reserved=()):
        """Share one bounded packet plan across sparse, independent branches."""
        owners = {}
        for code, detail in branches.items():
            parent = base[detail.start:detail.stop]
            if not parent or any(p.octants is None for p in parent):
                raise Unavailable("No parent masks")
            children = matching(parent, detail.children)
            if not children:
                raise Unavailable("No matching octants")
            for child in children:
                if child in owners:
                    raise ValueError("Duplicate child node")
                owners[child] = code
        children = tuple(owners)
        if not 1 <= len(children) <= 8:
            raise Unavailable("Child packet budget")
        count = len(base) + len(reserved)
        if count + len(children) > MAX_PARTS:
            raise Unavailable("Piece budget")

        # Count both versions until the replacement is complete. Never debit
        # removed faces in advance, even for full coverage of the branch.
        all_parts = [*base, *reserved]
        vertices = sum(len(p.xyz) for p in all_parts)
        triangles = sum(len(p.faces) for p in all_parts)
        compressed = sum(len(p.jpeg) for p in all_parts)
        groups = {k: {} for k in branches}
        added = 0
        if (vertices + len(children)*3 > MAX_VERTICES or triangles + len(children) > MAX_TRIANGLES
                or compressed + 2*len(children) > MAX_CELL_JPEG):
            raise Unavailable("Geometry budget")
        work = [(child, 0) for child in children]
        for i, (child, _, body) in enumerate(self._packets(work, cell, check)):
            # Each remaining child must have at least one triangle, three
            # vertices and a JPEG signature. Stop before an impossible fetch.
            remaining = len(children) - i
            if (vertices + 3*remaining > MAX_VERTICES or triangles + remaining > MAX_TRIANGLES
                    or compressed + 2*remaining > MAX_CELL_JPEG
                    or count + added + remaining > MAX_PARTS):
                raise Unavailable("Geometry budget")
            check()
            code = owners[child]
            pieces = self._decode(child, 0, cell, check, body=body,
                                  retain_octants=branches[code].allow_deep and len(child.path) in (19, 20, 21))
            if not pieces:
                raise Unavailable("Empty child")
            for p in pieces:
                vertices += len(p.xyz)
                triangles += len(p.faces)
                compressed += len(p.jpeg)
                if (vertices > MAX_VERTICES or triangles > MAX_TRIANGLES or
                        compressed > MAX_CELL_JPEG or count + added >= MAX_PARTS):
                    raise Unavailable("Geometry budget")
                added += 1
            groups[code][int(child.path[-1])] = pieces
        check()
        return groups


def matching(parent, children):
    """Only spend packet slots on octants with actual replaceable surfaces."""
    present = 0
    for piece in parent:
        if piece.octants is None:
            return ()
        present |= int(np.bitwise_or.reduce(piece.octants, initial=0))
    return tuple(n for n in children if present & (1 << int(n.path[-1])))


def uncovered(parent, groups):
    """Remove precisely the octants with accepted replacements."""
    if not groups:
        return list(parent)
    mask = sum(1 << digit for digit in groups)
    retained = []
    for p in parent:
        faces = p.faces[(p.octants & mask) == 0]
        if len(faces):
            retained.append(Piece(p.xyz, p.uv, faces, p.jpeg, level=p.level))
    return retained


@dataclass(slots=True)
class Piece:
    xyz: np.ndarray
    uv: np.ndarray
    faces: np.ndarray
    jpeg: bytes
    octants: np.ndarray | None = None  # One-hot replacement bit per triangle, only on a candidate.
    level: int = 0


def _strip(data, n):
    count, start = varint(data, 0)
    if not 3 <= count <= MAX_TRIANGLES * 2:
        raise ValueError("Invalid strip length")
    b = np.frombuffer(data, dtype=np.uint8, offset=start)
    if not count <= len(b) <= count*3:
        raise ValueError("Invalid strip byte count")
    ends = np.flatnonzero(b < 128)
    if not len(b) or b[-1] >= 128 or len(ends) != count:
        raise ValueError("Truncated index stream")
    lengths = np.diff(ends, prepend=-1)
    if lengths.max() > 3:
        raise ValueError("Oversized index")
    word = b[ends].astype(np.int32)
    for step in (1, 2):
        take = lengths > step
        word[take] = (word[take] << 7) | (b[ends[take] - step] & 127)
    indices = np.cumsum(word == 0, dtype=np.int32) - (word == 0) - word
    if indices.min() < 0 or indices.max() >= n:
        raise ValueError("Index outside vertex buffer")
    return indices


def _occupied(packet):
    """Conservative octant bits of every mesh, before masking. See _triangles.

    Count even degenerate runs as occupied. Without a layer table a new
    mask must still go through the decoder and its normal validation.
    """
    bits = 0
    for field, mesh in fields(packet):
        if field != 2:
            continue
        counts = payload(dict(fields(mesh)), 8, b"")
        size, pos = varint(counts, 0) if counts else (0, 0)
        if not size:
            return 255
        for layer in range(min(24, size)):
            length, pos = varint(counts, pos)
            if length:
                bits |= 1 << (layer % 8)
    return bits


def _triangles(indices, counts, mask, *, retain_octants=False):
    # This is a counted vector, not a protobuf packed repeated field.
    size, pos = varint(counts, 0) if counts else (0, 0)
    layers = []
    while pos < len(counts):
        value, pos = varint(counts, pos)
        if len(layers) >= 72 or value > len(indices):
            raise ValueError("Invalid layer run")
        layers.append(value)
    if len(layers) != size or (layers and sum(layers) != len(indices)):
        raise ValueError("Incomplete layer table")
    has_table = bool(layers)
    if not layers:
        if mask:
            raise ValueError("Missing replacement mask")
        layers = [len(indices)]
    stop = sum(layers[:24])
    if stop > len(indices):
        raise ValueError("Layer exceeds strip")
    # Use only triangles wholly inside the accepted layer range.
    faces = np.stack((indices[:stop-2], indices[1:stop-1], indices[2:stop]), axis=1) if stop >= 3 else np.empty((0, 3), np.int32)
    valid = ((faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) &
             (faces[:, 0] != faces[:, 2]))
    bits = None
    if mask or (retain_octants and has_table):
        groups = np.arange(min(24, len(layers)), dtype=np.uint8) % 8
        bits = np.repeat(1 << groups, layers[:24])[:len(faces)]
        if mask:
            valid &= (mask & bits) == 0
    faces[1::2, :2] = faces[1::2, 1::-1]
    if retain_octants:
        return faces[valid], bits[valid] if bits is not None else None
    return faces[valid]


def _jpeg(record):
    texture = dict(fields(payload(record, 6)))
    jpeg = payload(texture, 1)
    if integer(texture, 2, 1) != 1 or jpeg[:2] != b"\xff\xd8":
        raise ValueError("Unsupported texture")
    return bytes(jpeg)


def decode(packet, mask, cell, *, retain_octants=False):
    matrix = None
    meshes = []
    for field, value in fields(packet):
        if field == 1:
            if not isinstance(value, memoryview) or len(value) != 128:
                raise ValueError("Invalid world transform")
            matrix = np.frombuffer(value, dtype="<f8").reshape(4, 4).T
        if field == 2:
            meshes.append(value)
    if matrix is None or not np.isfinite(matrix).all() or len(meshes) > MAX_PARTS:
        raise ValueError("Missing or invalid node")
    lib = native.engine()
    if lib is not None:
        origin, raw = native.place(cell, RADIUS), matrix.T.copy()
    for mesh in meshes:
        record = dict(fields(mesh))
        planes = payload(record, 1)
        n = len(planes) // 3
        if not 3 <= n <= 65536 or len(planes) != n * 3:
            raise ValueError("Invalid vertex count")
        if lib is not None:
            data = payload(record, 7)
            if len(data) != 4 + 4*n:
                raise ValueError("Invalid UV planes")
            change = struct.unpack("<4f", payload(record, 10)) if 10 in record else ()
            found = native.mesh(lib, planes, n, payload(record, 3), payload(record, 8, b""), data, change,
                                raw, origin, mask, 2*MAX_TRIANGLES)
            if found:
                xyz, uv, faces, octants = found
                keep = octants if retain_octants and (mask or len(payload(record, 8, b"")) > 1) else None
                yield Piece(xyz, uv, faces, _jpeg(record), keep)
            continue
        strip = _strip(payload(record, 3), n)
        layers = payload(record, 8, b"")
        octants = None
        if retain_octants:
            faces, octants = _triangles(strip, layers, mask, retain_octants=True)
        else:
            faces = _triangles(strip, layers, mask)
        if not len(faces):
            continue
        packed = np.frombuffer(planes, np.uint8).reshape(3, n)
        vertices = np.cumsum(packed, axis=1, dtype=np.uint8).T
        world = vertices @ matrix[:3, :3].T + matrix[:3, 3]
        xyz = tangent(world, cell)
        data = payload(record, 7)
        if len(data) != 4 + 4*n:
            raise ValueError("Invalid UV planes")
        modulus = np.frombuffer(data, "<u2", count=2).astype(np.int64) + 1
        uv_bytes = np.frombuffer(data, np.uint8, offset=4).reshape(4, n).astype(np.int32)
        uv = (uv_bytes[:2] + 256 * uv_bytes[2:]).T.cumsum(axis=0) % modulus
        if 10 in record:
            offset_x, offset_y, scale_x, scale_y = struct.unpack("<4f", payload(record, 10))
            uv = (uv + [offset_x, offset_y]) * [scale_x, scale_y]
        else:
            uv = (uv + 0.5) / modulus
        if not np.isfinite(uv).all() or np.max(np.abs(uv)) > 4:
            raise ValueError("Invalid UV mapping")
        yield Piece(xyz, uv.astype(np.float32), faces, _jpeg(record), octants)
