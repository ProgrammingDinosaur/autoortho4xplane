"""Data-only GitHub refresh. Never open a connection on the simulator or control thread."""
from contextlib import contextmanager
import http.client
import json
import shutil
import struct
from urllib.parse import urljoin, urlsplit

from . import index_cache as disk
from . import index_catalog as cat

DAY = 86400
RETRY = 900
CHUNK = 16384
HOSTS = {"raw.githubusercontent.com", "github.com", "release-assets.githubusercontent.com",
         "objects.githubusercontent.com", "github-releases.githubusercontent.com"}


class Paused(Exception):
    """Background traffic yielded to actual scenery work."""


def _etag(value):
    if (isinstance(value, str) and 0 < len(value) <= 256
            and all(32 <= ord(char) < 127 for char in value)):
        return value
    return ""


class Transport:
    """No credentials, map headers, environment proxies or unbounded redirects."""

    def __init__(self, grant, connect=http.client.HTTPSConnection):
        self.grant = grant
        self.connect = connect
        self.received = 0

    @contextmanager
    def _open(self, parts, headers, limit):
        conn = self.connect(parts.netloc, timeout=5)
        try:
            conn.request("GET", parts.path+("?"+parts.query if parts.query else ""), headers=headers)
            response = conn.getresponse()
            yield response.status, response.getheader, lambda size: self._chunks(response, size)
        finally:
            conn.close()

    def _chunks(self, response, limit):
        while limit:
            amount = min(CHUNK, limit)
            self.grant(amount)
            chunk = response.read(amount)
            if not chunk:
                break
            limit -= len(chunk)
            yield chunk

    def get(self, asset=None, *, etag=""):
        url = asset.url if asset else cat.CHANNEL
        headers = {"User-Agent": "AutoOrtho/PhotoIndex-v1", "Accept-Encoding": "identity"}
        limit = asset.size if asset else cat.MAX_POINTER
        if not asset and _etag(etag):
            headers["If-None-Match"] = etag
        if asset and asset.total:
            span = f"{asset.offset}-{asset.offset+asset.size-1}"
            headers["Range"] = "bytes="+span
        for _ in range(4):
            parts = urlsplit(url)
            if (parts.scheme != "https" or parts.netloc not in HOSTS
                    or len(url) > 8192 or parts.fragment):
                raise ValueError("Untrusted index redirect")
            self.grant(0)
            with self._open(parts, headers, limit) as (status, getheader, chunks):
                if status in (301, 302, 303, 307, 308):
                    dest = getheader("Location")
                    if not dest:
                        raise ValueError("Missing index redirect")
                    url = urljoin(url, dest)
                    continue
                if status == 304 and not asset and "If-None-Match" in headers:
                    return None, etag
                if asset and asset.total:
                    expected = f"bytes {span}/{asset.total}"
                    if status != 206 or getheader("Content-Range") != expected:
                        raise ValueError("Incomplete index range")
                elif status != 200:
                    raise OSError("Photo index unavailable")
                if getheader("Content-Encoding", "identity") != "identity":
                    raise ValueError("Unexpected index encoding")
                length = getheader("Content-Length")
                if length is not None:
                    length = int(length)
                    if not 0 < length <= limit or asset and length != limit:
                        raise ValueError("Unexpected index length")
                data = bytearray()
                for chunk in chunks(length or limit+1):
                    self.received += len(chunk)
                    data.extend(chunk)
                    if len(data) > limit:
                        raise ValueError("Oversized index response")
                if length is not None and len(data) != length:
                    raise ValueError("Truncated index response")
                payload = bytes(data)
                if asset:
                    return asset.verify(payload)
                return payload, _etag(getheader("ETag"))
        raise ValueError("Too many index redirects")


def assemble(pointer, catalog, surface):
    return struct.pack("<I", len(pointer)) + pointer + catalog + surface


def _header(blob):
    if len(blob) < 4:
        raise ValueError("Missing index header")
    size = struct.unpack_from("<I", blob)[0]
    if not 0 < size <= cat.MAX_POINTER or len(blob) < size+4:
        raise ValueError("Invalid index header")
    return blob[4:4+size]


class Channel:
    """The signed pointer, catalog and coverage grid switch in one filesystem operation."""

    def __init__(self, root, remote, *, keys=None):
        self.root = root
        self.remote = remote
        self.keys = keys
        self.live = root/"active.bin"
        self.state = root/"refresh.json"
        self.assets = disk.Blocks(root/"regional", 128 << 20)
        self.etag = ""
        self.next_check = 0
        self.floor = None

    def _decode(self, blob, now):
        pointer = _header(blob)
        head = cat.Head.parse(pointer, now, keys=self.keys, expired=True)
        head.follows(self.floor)
        self.floor = head
        if now >= head.expires:
            raise ValueError("Expired index revision")
        start = 4+len(pointer)
        end = start+head.catalog.size
        catalog = cat.Catalog(head, blob[start:end])
        return cat.Revision.open(catalog, blob[end:])

    def local(self, now):
        current = None
        self.etag = ""
        self.next_check = 0
        try:
            current = self._decode(disk.read(self.live, cat.MAX_BUNDLE), now)
        except disk.BAD_DATA:
            pass
        try:
            state = json.loads(disk.read(self.state, 1024))
            if isinstance(state, dict):
                valid = current is not None and state.get("sequence") == current.head.sequence
                if valid:
                    self.etag = _etag(state.get("etag"))
                # An offline first start also needs backoff across restarts.
                # Never send an ETag or wait a day for missing or invalid data.
                when = state.get("next")
                if (type(when) is int and 0 <= when <= now+(DAY if valid else RETRY)
                        and (valid or state.get("retry") is True)):
                    self.next_check = when
        except (*disk.BAD_DATA, RecursionError):
            pass
        return current

    def _retry(self, now, seconds):
        self.next_check = int(now+seconds)
        state = dict(next=self.next_check, etag=self.etag, retry=seconds < DAY,
                     sequence=self.floor.sequence if self.floor else 0)
        try:
            disk.write(self.state, cat.canonical(state))
        except disk.BAD_DATA:
            pass

    def refresh(self, now, check):
        """Stage only complete revisions. A returned revision is for a future session."""
        if now < self.next_check:
            return None
        if self.floor and now >= self.floor.expires:
            self.etag = ""
        self._retry(now, RETRY)
        pointer, etag = self.remote.get(etag=self.etag)
        check()
        if pointer is None:
            if not self.floor or self.floor.expires <= now:
                raise ValueError("Invalid not-modified reply")
            self._retry(now, DAY)
            return None
        head = cat.Head.parse(pointer, now, keys=self.keys)
        head.follows(self.floor)
        packed = self.remote.get(head.catalog)
        check()
        catalog = cat.Catalog(head, packed)
        surface = self.remote.get(catalog.surface) if catalog.surface else b""
        check()
        revision = cat.Revision.open(catalog, surface)
        bundle = assemble(pointer, packed, surface)
        if shutil.disk_usage(self.root).free < disk.FLOOR + len(bundle):
            raise OSError("Not enough disk space for optional index")
        # Check for an intervening update before promotion.
        if disk.plain(self.live, directory=False, optional=True):
            with self.live.open("rb") as stream:
                old = stream.read(cat.MAX_POINTER+4)
            try:
                other = cat.Head.parse(_header(old), now, keys=self.keys, expired=True)
            except ValueError:
                other = None
            head.follows(other)
        check()
        disk.write(self.live, bundle)
        self.floor, self.etag = head, etag
        self._retry(now, DAY)
        return revision

    def member(self, asset):
        try:
            data = self.assets.get(asset.digest, asset.size)
            if data is not None:
                return asset.unpack(data)
        except disk.BAD_DATA:
            pass

    def fetch(self, asset, check):
        """Verify the compressed member before inflating it. Never extract ZIP paths."""
        if self.member(asset) is not None:
            return
        data = self.remote.get(asset)
        asset.unpack(data)
        check()
        self.assets.put(asset.digest, data, check)
