"""Loopback control between the AO parent, the mount sensors and one mesh child."""
from collections import deque
import json
import math
import os
import secrets
import socket
import threading
import time


LOCAL = "127.0.0.1"
FAST_FEED = os.environ.get("AO_PHOTO_FEED") != "0"  # Flight comparison only.
MAX_PACKET = 8192
TTL = .4
CHUNK = 16384
MAX_CONNECTIONS = 3
MAX_STREAMS = 96  # Per HTTP/2 connection.
MAX_PARALLEL = MAX_STREAMS * MAX_CONNECTIONS
# Grants come every 50 to 100 ms, and a group needs a round trip of about 90 ms
# before its first bytes arrive. Ask for what the line has shown it can carry.
MAX_CREDIT, FIRST_CREDIT = 24 << 20, 1 << 20  # Match the broker. Still start with a small probe.
LEAD_S = .25  # Traffic to ask for ahead of use. Below TTL, so none of it can pile up.


def address(target):
    port, key = target.split("/")
    dest, raw = (LOCAL, int(port)), bytes.fromhex(key)
    if not 0 < dest[1] <= 65535 or len(raw) != 16:
        raise ValueError("Bad photogrammetry endpoint")
    return dest, raw


def channel():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((LOCAL, 0))
    sock.setblocking(False)
    return sock


def packet(key, kind, **fields):
    payload = b"AOM1" + key + json.dumps(
        dict(kind=kind, **fields), allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    if len(payload) > MAX_PACKET:
        raise ValueError("Oversized local message")
    return payload


def unpack(data, key):
    if (len(data) > MAX_PACKET or data[:4] != b"AOM1" or
            not secrets.compare_digest(data[4:20], key)):
        raise ValueError("Foreign coordinator message")
    msg = json.loads(data[20:])
    if not isinstance(msg, dict):
        raise ValueError("Expected a control message")
    return msg


class Gate:
    """One receiver and one converter consume exclusive, expiring stage permissions.

    Only background workers can wait here. The control loop and parent do
    not acquire this condition during IPC, provider reads or file access.
    """
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Condition()
        self.seq = 0
        self.stamp = -math.inf
        self.blocks = {}
        self.credit = deque()
        self.wants = False
        self.index_until = -math.inf
        self.working = False
        self.reason = "Waiting for AutoOrtho"
        self.transferred = 0
        self.lanes = set()  # Threads that are receiving bodies
        self.opening_until = -math.inf
        self.flow_bytes = 0
        self.flow_start = self.last_body = -math.inf
        self.carried = 0.  # Bytes per second, the best of late.
        self.early_requests = 0
        self.issued = 0
        self.starts_paused = False
        self.held_starts = 0
        self.conversion_wait_s = 0.
        self._waits = threading.local()
        self.wait_s = dict.fromkeys(("guard", "stale", "turn", "network", "cpu", "disk", "credit"), 0.)

    def apply(self, seq, stamp, blocks, grant):
        with self.lock:
            now = self.clock()
            if (not isinstance(seq, int) or seq <= self.seq or not 0 <= now-stamp < TTL
                    or type(grant) is not int or not 0 <= grant <= MAX_CREDIT):
                return False
            if stamp-self.stamp >= TTL or blocks.get("network"):
                self.credit.clear()
            if stamp-self.stamp >= TTL or any(blocks.get(r) for r in ("network", "cpu", "disk")):
                self.opening_until = -math.inf
            self.seq, self.stamp, self.blocks = seq, stamp, blocks
            self._expire(now)
            if grant and not blocks.get("network"):
                self.credit.append((stamp+TTL, grant))
                self.issued += grant
            self.lock.notify_all()
            return True

    def _expire(self, now):
        while self.credit and self.credit[0][0] <= now:
            self.credit.popleft()

    @property
    def streaming(self):
        return bool(self.lanes)

    def stream(self, enabled, lane="receiver"):
        # Receiver scope only. Never keep pre-funding a converter or an
        # abandoned cell. Actual grants still come from the imagery broker.
        with self.lock:
            others = self.lanes - {lane}
            self.lanes = others | {lane} if enabled else others
            if others:
                return  # The same connection keeps its measured rate.
            self.flow_bytes = 0
            self.flow_start = self.clock()
            self.last_body = self.opening_until = -math.inf

    def opening(self, active):
        # Only a group of *admitted misses* can set this hint. Cover a
        # single broker interval while waiting for the first body, then
        # return to observed consumption. Never bypass or bank a grant.
        with self.lock:
            clear = (active and self.streaming and not self.starts_paused
                     and self._ready(("network", "cpu", "disk")))
            self.opening_until = self.clock()+.12 if clear else -math.inf

    def needed(self):
        with self.lock:
            now = self.clock()
            self._expire(now)
            available = sum(n for _, n in self.credit)
            most = min(MAX_CREDIT, max(FIRST_CREDIT, int(2*LEAD_S*self.carried)))
            if self.working and self.wants:
                return max(0, most-available)
            if self.starts_paused or not self._ready(("network", "cpu", "disk")):
                return 0
            if not self.streaming:
                if now < self.index_until:
                    return max(0, CHUNK-available)
                return 0
            if now < self.opening_until and available < most//2:
                self.early_requests += 1
                return most-available
            if now-self.last_body > .12 or self.flow_bytes < 2*CHUNK:
                return 0
            # Grants come at most every 0.1 s and take a round trip. Ask for
            # the traffic of two intervals and refill before the first one is
            # gone. The same expiring credits are consumed before every body
            # chunk, and the supervisor alone decides how many there are.
            target = min(MAX_CREDIT, int(self.flow_bytes*LEAD_S/max(.06, now-self.flow_start)))
            if available >= target*.6:
                return 0
            self.early_requests += 1
            return target-available

    def spare(self, amount):
        """Charge an optional index chunk only while neither mesh lane needs the link."""
        if not 0 <= amount <= CHUNK:
            raise ValueError("Invalid index chunk")
        with self.lock:
            if (self.wants or self.streaming or self.starts_paused
                    or not self._ready(("network", "cpu", "disk"))):
                self.index_until = -math.inf
                return False
            if self._take(amount):
                self.index_until = -math.inf
                return True
            self.index_until = self.clock()+.15
            return False

    def allow(self, working, reason=""):
        with self.lock:
            self.reason = reason
            if self.working != working:
                if not working:
                    self.credit.clear()
                    self.index_until = self.opening_until = -math.inf
                self.working = working
                self.lock.notify_all()

    def cancel(self, stop):
        """Wake a converter waiting for a grant for a superseded view."""
        with self.lock:
            stop.set()
            self.lock.notify_all()

    def pause_starts(self, paused):
        """Withhold new HTTP requests. An open response still needs normal grants."""
        with self.lock:
            if self.starts_paused != paused:
                self.starts_paused = paused
                if paused:
                    self.opening_until = -math.inf
                self.lock.notify_all()

    def _ready(self, resources):
        return (self.working and 0 <= self.clock()-self.stamp < TTL and
                all(not self.blocks.get(resource) for resource in resources))

    def clear(self, *resources, ignore_turn=False):
        # Focus checks may run while a turn still holds the next request.
        # Only check(amount=0) can actually authorize a new transfer.
        with self.lock:
            return ((ignore_turn or not self.starts_paused or "network" not in resources)
                    and self._ready(resources))

    def _take(self, n):
        self._expire(self.clock())
        if sum(size for _, size in self.credit) < (n or CHUNK):
            return False
        while n > 0:
            until, size = self.credit.popleft()
            if size > n:
                self.credit.appendleft((until, size-n))
            n -= min(n, size)
        return True

    @property
    def waited_s(self):
        """Gate sleeps on this thread. Other lanes may be waiting at the same time."""
        return getattr(self._waits, "seconds", 0.)

    def check(self, stop, *resources, amount=None, max_wait=20, conversion=False):
        from .rocktree import Deferred
        deadline = self.clock()+max_wait
        with self.lock:
            counted = False
            try:
                while True:
                    if stop.is_set():
                        raise Deferred("View superseded")
                    # Transport asks for zero before opening a request and
                    # a positive byte count for each read of its response.
                    hold = amount == 0 and self.starts_paused
                    if amount is not None:
                        self.wants = not hold
                    if hold and not counted:
                        self.held_starts += 1
                        counted = True
                    if not hold and self._ready(resources) and (amount is None or self._take(amount)):
                        return
                    left = deadline-self.clock()
                    if left <= 0:
                        raise Deferred(self.reason or "Waiting for imagery")
                    # Charge each sleep once, including cancelled or timed-out
                    # work. Attribute overlapping blocks to the first veto.
                    start = self.clock()
                    if not self.working:
                        reason = "guard"
                    elif not 0 <= start-self.stamp < TTL:
                        reason = "stale"
                    elif hold:
                        reason = "turn"
                    else:
                        reason = next((r for r in resources if self.blocks.get(r)), "credit")
                    self.lock.wait(min(.1, left))
                    elapsed = max(0., self.clock()-start)
                    self.wait_s[reason] += elapsed
                    self._waits.seconds = self.waited_s + elapsed
                    if conversion:
                        self.conversion_wait_s += elapsed
            finally:
                if amount is not None:
                    self.wants = False

    def receive(self, n):
        self.transferred += n
        if self.streaming:
            with self.lock:
                now = self.clock()
                if now-self.flow_start > .2:
                    self.carried = max(.95*self.carried, self.flow_bytes/(now-self.flow_start))
                    self.flow_bytes = 0
                    self.flow_start = now
                self.flow_bytes += n
                self.last_body = now
                self.opening_until = -math.inf
