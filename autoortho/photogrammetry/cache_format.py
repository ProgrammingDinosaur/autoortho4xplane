"""AOPG v1. Lossless OBJ8 and BC1 with bounded streaming validation.

The only input to X-Plane remains a committed folder of ordinary files.
Untrusted bytes never select a path, allocation size or material name.
"""
from compression import zstd
import ctypes as ct
from functools import lru_cache
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
import os
import re
import struct
import time

from . import bc1
from .cache_index import Entry, area
from .cache_paths import checked_file, plain, read_file
from .cache_policy import policy_for
from .geo import Cell
from .protocol import Row
from .store import FILES, VERSION, _serialize, _alignment

HEADER = struct.Struct("<4sHHIIQQ32s32s")
MEMBER = struct.Struct("<BB6xQQ32s")
RAW, ZSTD = 0, 1
MAX_META = 16384
MAX_FILE = 53 << 20
CHUNK = 256 << 10
ROLES = (FILES[0], FILES[1], bc1.LIT_FILE)
HASHES = ("obj", "dds", "lit")
DOMAIN = b"AutoOrtho AOPG v1\0"
ZERO = bytes(32)


def digest(data):
    return hashlib.sha256(data).digest()


# The model recipe still authenticates all 225 doubles. This small copy
# lets the receiver reconstruct it without opening an object or blocking on SQL.
_GROUND = struct.Struct("<225d29s32s225s16s")


@dataclass(frozen=True, slots=True)
class Ground:
    ident: bytes
    epoch: int
    expires: int
    heights: tuple
    water: int
    airport: str
    lift: bytes
    visit: bytes


def pack_ground(entry, terrain, airport, lift, visit):
    data = _GROUND.pack(*terrain.heights, terrain.water.to_bytes(29, "little"), bytes.fromhex(airport), lift, visit)
    area = entry.cell & 0xffffffff if entry.cell >= 1 << 40 else entry.cell
    return digest(entry.id + struct.pack("<QQ", area, entry.epoch) + data) + data


def read_ground(area, row):
    from .elevation import MAX_CODE
    ident, epoch, _, expires, fit, block = row
    if (len(block) != _GROUND.size+32 or epoch < 0
            or digest(ident + struct.pack("<QQ", area, epoch) + block[32:]) != block[:32]):
        return None
    grid = _GROUND.unpack_from(block, 32)
    heights, (wet, airport, lift, visit) = grid[:-4], grid[-4:]
    if (max(lift) > MAX_CODE or digest(lift) != fit
            or not all(-1000 < h < 10000 for h in heights)):
        return None
    return Ground(ident, epoch, expires, heights, int.from_bytes(wet, "little"), airport.hex(), lift, visit)


def work_fingerprint(work):
    return digest(_serialize([(n.path, n.epoch, n.bulk, n.imagery, n.flags, mask)
                              for n, mask in work])).hex()


@dataclass(frozen=True, slots=True)
class BuildIdentity:
    provider: str
    dataset: str
    generation: int
    epoch: int
    cell: int
    lod: int
    family: int
    product: str
    context: str
    heights: str
    work: str
    nodes: int
    texture: int
    atlas_room: bool
    parent: str
    origin: float

    @property
    def recipe(self):
        return digest(_serialize(asdict(self)))


@dataclass(frozen=True, slots=True)
class BuildReceipt:
    identity: BuildIdentity
    created: int
    expires: int
    lighting: str

    def packed(self):
        return _serialize(asdict(self))


def entry_id(receipt, manifest_hash):
    return digest(DOMAIN + struct.pack("<I", len(receipt)) + receipt + manifest_hash)


def _exact(stream, n):
    block = stream.read(n)
    if len(block) != n:
        raise ValueError("Truncated saved model")
    return block


def _canonical(data):
    value = json.loads(data)
    if not isinstance(value, dict) or _serialize(value) != data:
        raise ValueError("Noncanonical saved model metadata")
    return value


def _header(size):
    levels = [8*max(1, size >> (i+2))**2 for i in range(size.bit_length())]
    data = bytearray(128)
    struct.pack_into("<4s7I", data, 0, b"DDS ", 124, 0x000A1007, size, size, levels[0], 0, len(levels))
    struct.pack_into("<II4sI", data, 76, 32, 4, b"DXT1", 32)
    struct.pack_into("<I", data, 108, 0x00401008)
    return bytes(data)


# No exponents, nonfinite numbers, paths, comments or additional OBJ commands.
_VERTEX = re.compile(rb"VT(?: -?[0-9]{1,7}\.[0-9]{3}){3}(?: -?[01]\.[0-9]{4}){3}"
                     rb"(?: -?[01]\.[0-9]{6}){2}\n")
_IDX10 = re.compile(rb"IDX10(?: [0-9]{1,6}){10}\n")
_IDX = re.compile(rb"IDX [0-9]{1,6}\n")
_COUNT = re.compile(rb"POINT_COUNTS ([0-9]{1,7}) 0 0 ([0-9]{1,6})\n")


def _bind_scanner(path):
    scanner = ct.CDLL(str(path)).ao_cache_obj8_v1
    scanner.argtypes = [ct.c_char_p, ct.c_int, ct.c_int, ct.c_int,
                        ct.POINTER(ct.c_int), ct.POINTER(ct.c_int)]
    scanner.restype = ct.c_int
    return scanner


@lru_cache(maxsize=1)
def _scanner():
    from .night import helper_path
    try:
        return _bind_scanner(helper_path())
    except (OSError, AttributeError):
        return None  # Old helper or a platform using the portable parser.


class ObjectCheck:
    """Incremental grammar for scenery.obj8, bounded to one chunk and one line."""
    def __init__(self, triangles, lit):
        self.prefix = b"I\n800\nOBJ\n\nTEXTURE texture.dds\n" + (bc1.LIT_DIRECTIVE if lit else b"")
        self.indices = triangles*3
        self.trailer = f"TRIS 0 {self.indices}\n".encode("ascii")
        self.tail = b""
        self.vertices = self.left = self.seen = 0
        self.done = False
        self.scanner = _scanner()

    def feed(self, block):
        data = self.tail+block
        if self.done:
            raise ValueError("Extra OBJ data")
        pos = 0
        if not self.vertices:
            end = data.find(b"\n", len(self.prefix))
            if end < 0 and len(data) < 128:
                self.tail = data
                return
            header = _COUNT.fullmatch(data, len(self.prefix), end+1)
            if not header or not data.startswith(self.prefix) or int(header[2]) != self.indices:
                raise ValueError("Invalid OBJ8 material or counts")
            self.left = self.vertices = int(header[1])
            if not 0 < self.vertices <= 340_000:
                raise ValueError("Invalid OBJ vertex count")
            pos = end+1
        end = data.rfind(b"\n")+1
        self.tail = data[end:]
        if len(self.tail) > 160:
            raise ValueError("Oversized OBJ8 command")
        if self.scanner and pos < end and end-pos <= CHUNK+160:
            left, seen = ct.c_int(self.left), ct.c_int(self.seen)
            consumed = self.scanner(data[pos:], end-pos, self.vertices, self.indices,
                                    ct.byref(left), ct.byref(seen))
            if consumed < 0:
                raise ValueError("Invalid OBJ8 tables")
            self.left, self.seen = left.value, seen.value
            pos += consumed
        while pos < end:
            if self.left:
                v = _VERTEX.match(data, pos)
                if not v:
                    raise ValueError("Invalid vertex")
                self.left -= 1
                pos = v.end()
            elif self.seen < self.indices:
                group = self.indices-self.seen >= 10
                m = (_IDX10 if group else _IDX).match(data, pos)
                if not m or max(map(int, m[0].split()[1:])) >= self.vertices:
                    raise ValueError("Invalid triangle indices")
                pos = m.end()
                self.seen += 10 if group else 1
            elif not self.tail and data[pos:] == self.trailer:
                self.done = True
                return
            else:
                raise ValueError("Invalid OBJ8 triangle command")

    def finish(self):
        if not self.done or self.tail:
            raise ValueError("Incomplete OBJ8")


@dataclass(frozen=True, slots=True)
class Metadata:
    receipt: BuildReceipt
    manifest: bytes
    info: dict
    row: Row
    sizes: tuple
    hashes: tuple
    entry: Entry

    @property
    def prefix(self):
        return HEADER.size + len(self.sizes)*MEMBER.size + len(self.receipt.packed()) + len(self.manifest)

    @property
    def reserve(self):
        return self.prefix + sum(self.sizes)


def metadata(receipt, manifest, sizes):
    """Check the original manifest against independently obtained build inputs."""
    i = receipt.identity
    policy = policy_for(i.provider, i.dataset)
    if (not 0 < len(manifest) <= MAX_META or not 0 < len(receipt.packed()) <= MAX_META
            or i.generation != policy.generation or not policy.accepts(
                receipt.created, receipt.expires, int(time.time()))):
        raise ValueError("Expired or unsupported revision")
    if len(sizes) not in (2, 3) or receipt.lighting != ("lit" if len(sizes) == 3 else "unlit"):
        raise ValueError("Incomplete night material")
    info = _canonical(manifest)
    manifest_hash = digest(manifest)
    if (set(info) != {"version", "context", "inputs", "row", *HASHES[:len(sizes)]}
            or info["version"] != VERSION or info["context"] != i.context):
        raise ValueError("Wrong manifest schema or terrain context")
    row = Row(asset=manifest_hash[:16], **info["row"])
    for value in (row.key, row.level, row.texture, row.geometry, row.triangles):
        if type(value) is not int or value < 0:
            raise ValueError("Invalid catalog field")
    if row.key >= 1 << 48:
        raise ValueError("Oversized cell ID")
    row.pack()
    cell = Cell.of(row.key)
    inputs = info["inputs"]
    if (cell.ident != row.key or (row.key, row.level) != (i.cell, i.lod)
            or (row.lat, row.lon, row.altitude) != (cell.lat, cell.lon, i.origin)
            or not math.isfinite(row.altitude) or row.geometry != sizes[0]
            or row.texture != sum(sizes[1:]) or inputs.get("grid") != cell.key
            or inputs.get("epoch") != i.epoch or inputs.get("level") != row.level
            or any(k in inputs for k in ("preview", "level19_children", "level20_children",
                                         "level21_children", "level22_children"))):
        raise ValueError("Unusable model identity")
    context = {k: inputs[k] for k in ("terrain", "airport", "water", "provider", "version", "grid", "level")}
    for key in ("fit", "slopes"):
        if key in inputs:
            context[key] = inputs[key]
    if hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest() != i.context:
        raise ValueError("Manifest context mismatch")
    alignment = _alignment(inputs)
    if not alignment:
        raise ValueError("Unverified model alignment")
    lift = digest(alignment["lift"])
    if i.parent and i.parent != lift.hex():
        raise ValueError("Wrong shared parent alignment")
    atlas = bc1.DAY_SIDES.get(sizes[1])
    if (not atlas or atlas != inputs.get("atlas") or atlas > (2048 if i.atlas_room else i.texture)
            or len(sizes) == 3 and sizes[2] not in bc1.LIT_SIZES[sizes[1]]):
        raise ValueError("Unexpected texture layout")
    hashes = tuple(bytes.fromhex(info[name]) for name in HASHES[:len(sizes)])
    if any(len(h) != 32 for h in hashes):
        raise ValueError("Invalid member hash")
    ident = entry_id(receipt.packed(), manifest_hash)
    centre = area(row.lat, row.lon)
    entry = Entry(ident, manifest_hash, i.provider, i.dataset, i.generation, i.epoch, i.cell,
                  i.lod, i.family, i.recipe, bytes.fromhex(i.product), atlas, int(len(sizes)==3),
                  *centre, row.lat-cell.height/2, row.lon-cell.width/2,
                  row.lat+cell.height/2, row.lon+cell.width/2, 0, 0,
                  sum(sizes)+len(manifest), receipt.created, receipt.expires, fit=lift)
    return Metadata(receipt, manifest, info, row, tuple(sizes), hashes, entry)


def from_folder(folder, receipt, record):
    plain(folder)
    with read_file(folder/FILES[2]) as f:
        manifest = f.read(MAX_META+1)
    files = ROLES if record.lit_hash else ROLES[:2]
    result = metadata(receipt, manifest, tuple((folder/name).lstat().st_size for name in files))
    hashes = (record.obj_hash, record.dds_hash, record.lit_hash)
    # The catalog has the size on the graphics card there, not that of the file.
    if result.row != replace(record.row, geometry=result.row.geometry) or any(h.hex() != hashes[i] for i, h in enumerate(result.hashes)):
        raise ValueError("Committed model changed")
    return result


def _encode(path, out, size, expected, check):
    offset = out.tell()
    # Small or incompressible members go in raw. Never exceed the reservation.
    threshold = size - max(4096, (size+49)//50)
    with read_file(path) as f:
        if os.fstat(f.fileno()).st_size != size:
            raise ValueError("Changed member")
        for codec in (ZSTD, RAW):
            if codec == ZSTD:
                if threshold <= 0:
                    continue
                compressor = zstd.ZstdCompressor(options={
                    zstd.CompressionParameter.compression_level: 1,
                    zstd.CompressionParameter.window_log: 20,
                })
            sha = hashlib.sha256()
            remaining = size
            limit = offset + (threshold if codec else size)
            while remaining:
                check()
                block = _exact(f, min(CHUNK, remaining))
                sha.update(block)
                remaining -= len(block)
                if codec:
                    block = compressor.compress(block)
                    if not remaining:
                        block += compressor.flush()
                if out.tell()+len(block) > limit:
                    break
                out.write(block)
            else:
                if sha.digest() != expected or f.read(1):
                    raise ValueError("Invalid committed contents")
                return codec, out.tell()-offset
            f.seek(0)
            out.seek(offset)
            out.truncate()
    raise ValueError("Unencodable member")


def pack(folder, meta, path, check=lambda: None):
    """Write only to the file reserved by Catalog.start."""
    if meta.reserve > MAX_FILE:
        raise ValueError("Oversized saved model")
    plain(path, directory=False)
    with path.open("r+b") as out:
        checked_file(path, out)
        if os.fstat(out.fileno()).st_size:
            raise ValueError("Occupied staging file")
        out.seek(meta.prefix)
        parts = bytearray()
        for role, (n, sha) in enumerate(zip(meta.sizes, meta.hashes)):
            codec, stored = _encode(folder/ROLES[role], out, n, sha, check)
            parts.extend(MEMBER.pack(role+1, codec, stored, n, sha))
        length = out.tell()
        receipt = meta.receipt.packed()
        parts.extend(receipt + meta.manifest)
        fields = (b"AOPG", 1, len(meta.sizes), len(receipt), len(meta.manifest),
                  length, sum(meta.sizes), meta.entry.id)
        header = HEADER.pack(*fields, digest(HEADER.pack(*fields, ZERO) + parts))
        check()
        out.seek(0)
        out.write(header)
        out.write(parts)
        out.flush()
        os.fsync(out.fileno())
        checked_file(path, out)
        entry = replace(meta.entry, stored=length)
        out.seek(0)
        inspect_header(out, entry, meta.receipt.identity)
        return entry


def _read_header(stream, expected_id, stored):
    raw = _exact(stream, HEADER.size)
    magic, version, count, nr, nm, size, total, ident, check = HEADER.unpack(raw)
    if (magic != b"AOPG" or version != 1 or count not in (2, 3) or not 0 < nr <= MAX_META
            or not 0 < nm <= MAX_META or not 0 < size <= MAX_FILE or size != stored
            or os.fstat(stream.fileno()).st_size != size or ident != expected_id):
        raise ValueError("Bad saved model header")
    data = _exact(stream, count*MEMBER.size + nr + nm)
    if digest(raw[:-32]+ZERO+data) != check:
        raise ValueError("Saved model header checksum mismatch")
    return count, nm, size, total, data


def verify_header(stream, ident, stored):
    """Prove ownership without requiring an unexpired or still supported recipe."""
    count, nm, _, _, data = _read_header(stream, ident, stored)
    if entry_id(data[count*MEMBER.size:-nm], digest(data[-nm:])) != ident:
        raise ValueError("Wrong saved model identity")


def inspect_header(stream, entry, identity):
    if not entry.current(int(time.time())) or entry.recipe != identity.recipe:
        raise ValueError("Model no longer matches demand")
    count, nm, size, total, data = _read_header(stream, entry.id, entry.stored)
    receipt = BuildReceipt(identity, entry.created, entry.expires, "lit" if count == 3 else "unlit")
    if data[count*MEMBER.size:-nm] != receipt.packed():
        raise ValueError("Wrong compatibility receipt")
    descriptors = []
    for i in range(count):
        start = i*MEMBER.size
        role, codec, stored, n, sha = MEMBER.unpack_from(data, start)
        if (role != i+1 or codec not in (RAW, ZSTD) or not 0 < stored <= n <= 48 << 20
                or codec == RAW and n != stored or any(data[start+2:start+8])):
            raise ValueError("Bad saved member bounds")
        descriptors.append((codec, stored, n, sha))
    meta = metadata(receipt, data[-nm:], [d[2] for d in descriptors])
    expected = replace(entry, stored=0, allocated=0, stamp="", last_used=0, hits=0, protected=0)
    if (meta.entry != expected or meta.prefix+sum(d[1] for d in descriptors) != size
            or sum(meta.sizes) != total or tuple(d[3] for d in descriptors) != meta.hashes):
        raise ValueError("Saved model catalog mismatch")
    return meta, descriptors


def _decode(stream, descriptor, check):
    codec, remaining, n, expected = descriptor
    sha = hashlib.sha256()
    decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 23}) if codec else None
    while remaining or decoder and not decoder.eof and not decoder.needs_input:
        check()
        block = b""
        if decoder is None or decoder.needs_input:
            block = _exact(stream, min(remaining, CHUNK))
            remaining -= len(block)
        if decoder:
            try:
                chunk = decoder.decompress(block, max_length=min(CHUNK, n+1))
            except (EOFError, zstd.ZstdError) as exc:
                raise ValueError("Invalid Zstandard frame") from exc
            if (decoder.eof and (decoder.unused_data or remaining) or
                    not block and not chunk and not decoder.eof and not decoder.needs_input):
                raise ValueError("Invalid Zstandard frame length")
            block = chunk
        n -= len(block)
        if n < 0:
            raise ValueError("Excess decoded data")
        if block:
            sha.update(block)
            yield block
    if n or sha.digest() != expected or decoder and not decoder.eof:
        raise ValueError("Damaged saved member")


def _validate(blocks, meta, role):
    if role == 0:
        validator = ObjectCheck(meta.row.triangles, meta.entry.lit)
        for block in blocks:
            validator.feed(block)
            yield block
        validator.finish()
    else:
        side = (bc1.LIGHT_SIDES if role == 2 else bc1.DAY_SIDES)[meta.sizes[role]]
        head = bytearray()
        for block in blocks:
            if len(head) < 128:
                head.extend(block[:128-len(head)])
                if len(head) == 128 and head != _header(side):
                    raise ValueError("Bad DDS header or incomplete mip chain")
            yield block
        if len(head) < 128:
            raise ValueError("Missing DDS header")


def members(stream, meta, descriptors, check):
    """Drain these iterators in order directly into Store's staging files."""
    for role, descriptor in enumerate(descriptors):
        yield ROLES[role], _validate(_decode(stream, descriptor, check), meta, role)
    if stream.read(1):
        raise ValueError("Trailing bytes in saved model")
    yield FILES[2], (meta.manifest,)


# read_file pins the open handle. Only the content can identify a copied model.
open_entry = inspect_header


def verify_existing(folder, meta, check):
    """An abandoned folder needs the same grammar checks as an expansion."""
    expected = set(ROLES[:len(meta.sizes)]) | {FILES[2]}
    if {p.name for p in folder.iterdir()} != expected:
        raise ValueError("Unexpected files in workspace model")
    for role, (size, sha) in enumerate(zip(meta.sizes, meta.hashes)):
        with read_file(folder/ROLES[role]) as f:
            for _ in _validate(_decode(f, (RAW, size, size, sha), check), meta, role):
                pass
            if f.read(1):
                raise ValueError("Trailing bytes in workspace model")
