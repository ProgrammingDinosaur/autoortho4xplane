"""Loopback control between the AO parent, the mount sensors and one mesh child."""
from collections import deque
import json
import math
import secrets
import socket
import threading
import time


LOCAL = "127.0.0.1"
MAX_PACKET = 8192
TTL = .4
CHUNK = 16384
MAX_CREDIT = 256 * 1024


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
    """A single converter consumes exclusive, expiring stage permissions.

    Only the converter thread can wait here. The control loop and parent do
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
        self.working = False
        self.reason = "Waiting for AutoOrtho"
        self.transferred = 0
        self.issued = 0

    def apply(self, seq, stamp, blocks, grant):
        with self.lock:
            now = self.clock()
            if (not isinstance(seq, int) or seq <= self.seq or not 0 <= now-stamp < TTL
                    or type(grant) is not int or not 0 <= grant <= MAX_CREDIT):
                return False
            if stamp-self.stamp >= TTL or blocks.get("network"):
                self.credit.clear()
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

    def needed(self):
        with self.lock:
            self._expire(self.clock())
            if not (self.working and self.wants):
                return 0
            return max(0, MAX_CREDIT-sum(n for _, n in self.credit))

    def allow(self, working, reason=""):
        with self.lock:
            self.reason = reason
            if self.working != working:
                if not working:
                    self.credit.clear()
                self.working = working
                self.lock.notify_all()

    def clear(self, *resources):
        with self.lock:
            return (self.working and 0 <= self.clock()-self.stamp < TTL and
                    all(not self.blocks.get(resource) for resource in resources))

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

    def check(self, stop, *resources, amount=None, max_wait=20):
        from .rocktree import Deferred
        deadline = self.clock()+max_wait
        with self.lock:
            self.wants = amount is not None
            try:
                while True:
                    if stop.is_set():
                        raise Deferred("View superseded")
                    if self.clear(*resources) and (amount is None or self._take(amount)):
                        return
                    left = deadline-self.clock()
                    if left <= 0:
                        raise Deferred(self.reason or "Waiting for imagery")
                    self.lock.wait(min(.1, left))
            finally:
                self.wants = False

    def receive(self, n):
        self.transferred += n
