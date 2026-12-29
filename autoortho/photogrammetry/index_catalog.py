"""Signed photo data channel and bounded GitHub release members.

The trust root is separate from application updates. No server-controlled
URLs, filenames on disk, Python objects or X-Plane scenery files are accepted.
"""
import base64
from dataclasses import dataclass
import hashlib
import json
import re
import zlib

from . import placement_index as pi
from .surface_index import LIMIT, SOURCE, SurfaceIndex

if __package__.startswith("autoortho."):
    from autoortho.updater.signing import verify_manifest
else:
    from updater.signing import verify_manifest

REPOSITORY = "ProgrammingDinosaur/autoortho-scenery-xp12"
CHANNEL_PATH = "photogrammetry/v1/channel.json"
CHANNEL = f"https://raw.githubusercontent.com/{REPOSITORY}/main/{CHANNEL_PATH}"
RELEASE = f"https://github.com/{REPOSITORY}/releases/download"
PUBLIC_KEYS = ("Jg05kkcr+axqossrEl+nFju//GRNgr+1mO3aU4+E9eQ=",)
READER = 1
# Optional v1 catalog field covered by the signed digest. A world edition
# replaces all *hints*. An unlisted cell still has unknown coverage.
WORLD_HINTS = "world-hints-v1"
MAX_POINTER = 8192
MAX_CATALOG = 8 << 20
MAX_CATALOG_RAW = 32 << 20
MAX_WINDOW = pi.MAX_TABLE + 65536
MAX_BUNDLE = LIMIT + MAX_CATALOG + MAX_POINTER + 4
TAG = re.compile(r"photo-v1-[0-9]{8}(?:\.[0-9]{1,6})?")
SHA = re.compile(r"[0-9a-f]{64}")
PACK = re.compile(r"(placements|rules)-[a-z0-9-]{1,48}-[0-9]{1,5}\.zip")


def canonical(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def _require(ok):
    if not ok:
        raise ValueError("Invalid or incompatible photogrammetry data")


def _int(number, start, end):
    _require(type(number) is int and start <= number <= end)
    return number


def _field(obj, name, pattern):
    field = obj.get(name)
    _require(isinstance(field, str) and pattern.fullmatch(field))
    return field


def _object(blob):
    def unique(items):
        obj = dict(items)
        _require(len(obj) == len(items))
        return obj

    try:
        item = json.loads(blob, object_pairs_hook=unique)
    except RecursionError as exc:
        raise ValueError("Invalid catalog nesting") from exc
    _require(isinstance(item, dict))
    return item


@dataclass(frozen=True)
class Asset:
    tag: str
    name: str
    digest: str
    size: int
    offset: int = 0
    total: int = 0
    length: int = 0
    crc: int = 0

    @property
    def url(self):
        return f"{RELEASE}/{self.tag}/{self.name}"

    @classmethod
    def parse(cls, meta, kind):
        _require(isinstance(meta, dict))
        tag = _field(meta, "tag", TAG)
        digest = _field(meta, "sha256", SHA)
        if kind in ("placements", "rules"):
            name = _field(meta, "name", PACK)
            _require(name.startswith(kind+"-"))
            size = _int(meta.get("size"), 1, MAX_WINDOW)
            total = _int(meta.get("total"), size, (2 << 30)-1)
            start = _int(meta.get("offset"), 0, total-size)
            length = _int(meta.get("length"), 1, min(pi.MAX_TABLE, size*2048))
            crc = _int(meta.get("crc"), 0, 0xffffffff)
            return cls(tag, name, digest, size, start, total, length, crc)
        name = kind+".bin.gz"
        _require(meta.get("name") == name)
        size = _int(meta.get("size"), 1, MAX_CATALOG if kind == "catalog" else LIMIT)
        return cls(tag, name, digest, size)

    def verify(self, blob):
        _require(isinstance(blob, bytes) and len(blob) == self.size
                 and hashlib.sha256(blob).hexdigest() == self.digest)
        return blob

    def unpack(self, blob):
        raw = pi.inflate(self.verify(blob), self.length, wbits=-15)
        _require(len(raw) == self.length and zlib.crc32(raw) == self.crc)
        return raw


@dataclass(frozen=True)
class Head:
    sequence: int
    issued: int
    expires: int
    catalog: Asset
    body: bytes

    @classmethod
    def parse(cls, blob, now, *, keys=None, expired=False):
        _require(len(blob) <= MAX_POINTER)
        envelope = _object(blob)
        body = envelope.get("signed")
        _require(isinstance(body, dict))
        trusted = (tuple(base64.b64decode(s, validate=True) for s in PUBLIC_KEYS)
                   if keys is None else keys)
        data = canonical(body)
        _require(trusted and verify_manifest(data, envelope.get("signature"), trusted))
        _require(body.get("channel") == CHANNEL_PATH and body.get("provider") == SOURCE)
        _int(body.get("schema"), 1, 1)
        _int(body.get("reader"), 1, READER)
        issued = _int(body.get("issued"), 1, 0xffffffff)
        end = _int(body.get("expires"), issued+1, 0xffffffff)
        _require(issued <= now+300 and (expired or now < end))
        return cls(_int(body.get("sequence"), 1, 2**53-1), issued, end,
                   Asset.parse(body.get("catalog"), "catalog"), data)

    def follows(self, previous):
        if previous is not None:
            _require(self.sequence > previous.sequence or self.body == previous.body)


@dataclass(frozen=True)
class Window:
    layer: pi.Layer
    bounds: tuple
    table: Asset
    rules: Asset | None

    @classmethod
    def parse(cls, item):
        _require(isinstance(item, dict))
        tile = item.get("tile")
        _require(isinstance(tile, list) and len(tile) == 2)
        layer = pi.Layer((_int(tile[0], -90, 89), _int(tile[1], -180, 179)),
                         item.get("role"), bytes.fromhex(_field(item, "source_sha256", SHA)))
        _require(layer.role in pi.ROLES)
        bounds = item.get("bounds")
        _require(isinstance(bounds, list) and pi.valid_bounds(bounds))
        return cls(layer, tuple(bounds), Asset.parse(item.get("placements"), "placements"),
                   Asset.parse(item["rules"], "rules") if "rules" in item else None)


class Catalog:
    def __init__(self, head, packed):
        doc = _object(pi.inflate(head.catalog.verify(packed), MAX_CATALOG_RAW, wbits=31))
        _int(doc.get("schema"), 1, 1)
        _require(doc.get("provider") == SOURCE)
        self.head = head
        surface = doc.get("surface")
        self.surface = Asset.parse(surface, "coverage") if surface is not None else None
        scope = doc.get("surface_scope", "overlay")
        _require(scope in ("overlay", WORLD_HINTS))
        self.world_hints = scope == WORLD_HINTS
        _require(not self.world_hints or self.surface is not None)
        items = doc.get("windows")
        _require(isinstance(items, list) and len(items) <= 50000)
        self.layers = {}
        self.tiles = {}
        seen = set()
        for item in items:
            window = Window.parse(item)
            pair = window.layer, window.bounds
            _require(pair not in seen)
            seen.add(pair)
            self.layers.setdefault(window.layer, []).append(window)
            self.tiles.setdefault(window.layer.tile, []).append(window)

    def match(self, layer, bounds):
        return next((item for item in self.layers.get(layer, ())
                     if pi.covers(item.bounds, bounds)), None)


@dataclass(frozen=True)
class Revision:
    catalog: Catalog
    surface: SurfaceIndex | None

    @property
    def head(self):
        return self.catalog.head

    @classmethod
    def open(cls, catalog, blob):
        if catalog.surface is None:
            _require(not blob)
            return cls(catalog, None)
        surface = SurfaceIndex(catalog.surface.verify(blob), positive_only=catalog.world_hints)
        _require(surface.as_of <= catalog.head.issued + 300
                 and surface.expires > catalog.head.issued)
        return cls(catalog, surface)
