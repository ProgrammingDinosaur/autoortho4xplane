"""On-demand Google Earth mesh source. No credentials or HTTP redirects.

All provider work happens in the optional mesh process. The receiver owns one
stream at a time. It must check the shared resource allowance before each read.
"""
from collections import OrderedDict, deque
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import hashlib
import re
import struct
import time

import numpy as np

from .geo import tangent


BASE = "https://kh.google.com/rt/earth/"
MAX_BODY = 8 << 20
MAX_PARTS = 96
MAX_TRIANGLES = 240_000
MAX_VERTICES = 340_000


class Unavailable(Exception):
    """No usable coverage for this request."""


class Missing(Unavailable):
    """Provider reported an absent or retired revision."""


class Denied(Exception):
    """Stop network requests for this session."""


class Retry(Exception):
    """Transient provider failure. The scheduler owns retries."""


class Deferred(Exception):
    """Yield a job to imagery or discard an obsolete view."""


class Transport:
    def __init__(self, before_read, receive, transport=None, clock=time.monotonic):
        import httpx
        self.client = httpx.Client(
            http2=True, follow_redirects=False, trust_env=False, transport=transport,
            timeout=httpx.Timeout(5, read=2.5), headers={"Accept-Encoding": "identity"},
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1,
                                keepalive_expiry=30),
        )
        self.before_read = before_read
        self.receive = receive
        self.denied = False
        self.requests = self.bytes = 0
        self.clock = clock
        self.history = deque(maxlen=2048)
        self.until = self.cooldown = 0.

    def _record(self, failed):
        now = self.clock()
        if self.until:
            # One sequential probe after a pause. A new Retry-After set
            # on that probe can only extend the wait.
            if not failed:
                self.cooldown = self.until = 0.
                self.history.clear()
            elif self.until <= now:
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

    def __call__(self, path):
        if self.denied:
            raise Denied("Google declined this session")
        if self.clock() < self.until:
            raise Deferred("Google requests are cooling down")
        if not re.fullmatch(r"(?:PlanetoidMetadata|(?:BulkMetadata|NodeData)/pb=[!a-z0-9]+)", path):
            raise ValueError("Invalid provider path")
        try:
            body = self._request(path)
        except (Retry, ValueError):
            self._record(True)
            raise
        except Missing:
            # A valid absence is not a server outage.
            self._record(False)
            raise
        self._record(False)
        return body

    def _request(self, path):
        import httpx
        self.before_read(0)
        self.requests += 1
        start = time.monotonic()
        self.client.cookies.clear()
        try:
            with self.client.stream("GET", BASE + path) as response:
                if response.status_code in (401, 403, 429, 451) or response.is_redirect:
                    self.denied = True
                    raise Denied(f"Google HTTP {response.status_code}")
                if response.status_code in (404, 410):
                    raise Missing("Google tile absent")
                if response.status_code != 200:
                    self._retry_after(response.headers.get("retry-after"))
                    raise Retry(f"Google HTTP {response.status_code}")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("Unexpected content encoding")
                length = int(response.headers.get("content-length", "0"))
                if not 0 <= length <= MAX_BODY:
                    raise ValueError("Oversized mesh response")
                result = bytearray()
                stream = response.iter_raw(chunk_size=16384)
                while True:
                    if time.monotonic() - start > 12:
                        raise Retry("Mesh transfer deadline")
                    if not length or len(result) < length:
                        self.before_read(min(16384, length - len(result)) if length else 16384)
                    chunk = next(stream, None)
                    if chunk is None:
                        break
                    self.bytes += len(chunk)
                    self.receive(len(chunk))
                    if len(result) + len(chunk) > (length or MAX_BODY):
                        raise ValueError("Mesh body limit")
                    result.extend(chunk)
                if not result or (length and length != len(result)):
                    raise Retry("Incomplete mesh body")
                return result
        except httpx.HTTPError as exc:
            raise Retry(type(exc).__name__) from exc

    def close(self):
        self.client.close()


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


class Source:
    """Resolve one visible sector at a time, retaining bounded session metadata."""

    def __init__(self, get, clock=time.monotonic):
        self.get, self.clock = get, clock
        self.epoch = self.expires = 0
        self.bulks = OrderedDict()
        self.nodes = OrderedDict()
        self.entries = self.decoded = 0
        self.refreshed = -float("inf")
        self.invalid = OrderedDict()
        self.quarantine = OrderedDict()
        self.suspended = False

    def _read_packet(self, resource, parse):
        if self.suspended:
            raise Denied("Unsupported Google mesh format")
        prior = self.quarantine.get(resource)
        if prior and prior[1] > self.clock() and prior[2] >= 2:
            raise Unavailable("Google response parked after two failed validations")
        data = self.get(resource)
        try:
            result = parse(data)
            self.quarantine.pop(resource, None)
            return result
        except (struct.error, ValueError, TypeError, OverflowError) as exc:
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

    def reset(self):
        self.epoch = self.expires = self.entries = self.decoded = 0
        self.bulks.clear()
        self.nodes.clear()

    def _bulk(self, prefix, epoch):
        key = (prefix, epoch)
        if key in self.bulks:
            self.bulks.move_to_end(key)
            return self.bulks[key]
        tree = self._read_packet(f"BulkMetadata/pb=!1m2!1s{prefix}!2u{epoch}",
                                 lambda packet: parse_bulk(packet, prefix))
        self.bulks[key] = tree
        self.entries += len(tree)
        while len(self.bulks) > 192 or self.entries > 80000:
            self.entries -= len(self.bulks.popitem(last=False)[1])
        return tree

    def plan(self, cell, level):
        if level not in (16, 18):
            raise ValueError("Unsupported detail level")
        if self.clock() >= self.expires:
            epoch = self._read_packet("PlanetoidMetadata", root_epoch)
            if epoch != self.epoch:
                self.reset()
            self.epoch, self.expires = epoch, self.clock() + 900
        horizontal = cell.path()
        work = []
        visited = 0

        def visit(node, tree):
            nonlocal visited
            visited += 1
            if visited > 512:
                raise ValueError("Unbounded octree")
            depth = len(node.path)
            mask = 0
            if depth < level and not node.flags & 4:
                if not depth % 4:
                    tree = self._bulk(node.path, node.bulk)
                if depth < 16:
                    digit = int(horizontal[depth])
                    octants = (digit, digit + 4)
                else:
                    octants = range(8)
                for octant in octants:
                    child = tree.get(node.path + str(octant))
                    if child and visit(child, tree):
                        mask |= 1 << octant
            if depth < 16:
                return False
            if not node.flags & 8 and mask != 255:
                if len(work) >= MAX_PARTS:
                    raise ValueError("Too many mesh pieces")
                work.append((node, mask))
            return mask == 255 or not node.flags & 8

        visit(Node("", self.epoch, self.epoch, 0, 8), None)
        if not work:
            raise Unavailable("No Google mesh at this level")
        if level == 18 and all(len(node.path) <= 16 for node, mask in work):
            raise Unavailable("No finer local coverage")
        return work

    def _decode(self, node, mask, cell, check):
        key = node, mask, cell
        if key in self.nodes:
            self.nodes.move_to_end(key)
            return self.nodes[key][0]
        def read(packet):
            check()
            parts = []
            size = 256
            for piece in decode(packet, mask, cell):
                size += (piece.xyz.nbytes + piece.faces.nbytes + piece.uv.nbytes +
                         len(piece.jpeg) + 1024)
                if size > 32 << 20:
                    raise ValueError("Decoded node too large")
                parts.append(piece)
                check()
            return parts, size
        parts, size = self._read_packet(node.resource(), read)
        self.nodes[key] = parts, size
        self.decoded += size
        while self.decoded > 48 << 20 or len(self.nodes) > 256:
            self.decoded -= self.nodes.popitem(last=False)[1][1]
        return parts

    def pieces(self, cell, level, check=lambda: None):
        # A 404 can mean an epoch changed. Refresh once, never loop over
        # missing coverage or spend the imagery retry budget.
        try:
            return self._pieces(cell, level, check)
        except Missing:
            if self.clock()-self.refreshed < 60:
                raise
            self.refreshed = self.clock()
            self.expires = 0
            check()
            return self._pieces(cell, level, check)

    def _pieces(self, cell, level, check):
        work = self.plan(cell, level)
        result = []
        triangles = vertices = compressed = 0
        for node, mask in work:
            check()
            for piece in self._decode(node, mask, cell, check):
                triangles += len(piece.faces)
                vertices += len(piece.xyz)
                compressed += len(piece.jpeg)
                if (triangles > MAX_TRIANGLES or vertices > MAX_VERTICES or
                        compressed > 32 << 20 or len(result) >= MAX_PARTS):
                    raise ValueError("Cell exceeds geometry budget")
                result.append(piece)
        if not result:
            raise Unavailable("Empty mesh")
        return result


@dataclass(slots=True)
class Piece:
    xyz: np.ndarray
    uv: np.ndarray
    faces: np.ndarray
    jpeg: bytes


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


def _triangles(indices, counts, mask):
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
    if mask:
        octants = np.repeat(np.arange(min(24, len(layers))) % 8, layers[:24])
        valid &= (mask & (1 << octants[:len(faces)])) == 0
    faces[1::2, :2] = faces[1::2, 1::-1]
    return faces[valid]


def decode(packet, mask, cell):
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
    for mesh in meshes:
        record = dict(fields(mesh))
        planes = payload(record, 1)
        n = len(planes) // 3
        if not 3 <= n <= 65536 or len(planes) != n * 3:
            raise ValueError("Invalid vertex count")
        strip = _strip(payload(record, 3), n)
        faces = _triangles(strip, payload(record, 8, b""), mask)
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
        texture = dict(fields(payload(record, 6)))
        jpeg = payload(texture, 1)
        if integer(texture, 2, 1) != 1 or jpeg[:2] != b"\xff\xd8":
            raise ValueError("Unsupported texture")
        yield Piece(xyz, uv.astype(np.float32), faces, bytes(jpeg))
