"""Strict reader for the OBJ8 and mipmapped BC1 subset the production exporter emits."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import struct
import time

import numpy as np

from autoortho.photogrammetry import store
from autoortho.photogrammetry.obj8 import _HEADER, obj8
from autoortho.photogrammetry.bc1 import DAY_SIDES, LIT_DIRECTIVE, LIT_FILE, LIGHT_SIDES


_PATH = re.compile(r"Output/AutoOrthoPhoto/tiles/(pg-[0-9a-f]{32})/mesh\.obj")


@dataclass
class Model:
    vertices: np.ndarray
    indices: np.ndarray
    dds: bytes
    levels: list
    meta: dict
    lit: bytes = b""


def mips(blob, *, emissive=False, joined=False):
    """Width, height, offset and bytes of each level. Only joined models may be wide."""
    side = (LIGHT_SIDES if emissive else DAY_SIDES).get(len(blob))
    height, width = (side, side) if side and not joined else struct.unpack_from("<II", blob, 12)
    if (not (side or joined) or blob[:4] != b"DDS " or blob[84:88] != b"DXT1"
            or struct.unpack_from("<I", blob, 4)[0] != 124
            or struct.unpack_from("<II", blob, 12) != (height, width)
            or not 0 < width <= 4096 or height not in (width, width//2)
            or struct.unpack_from("<I", blob, 28)[0] != width.bit_length()):
        raise ValueError("Expected a complete BC1 mip chain")
    levels = []
    offset = 128
    for level in range(width.bit_length()):
        w, h = max(1, width >> level), max(1, height >> level)
        n = 8*((w+3)//4)*((h+3)//4)
        levels.append((w, h, offset, n))
        offset += n
    if offset != len(blob):
        raise ValueError("Unexpected DDS size")
    return levels


def detail_starts(values, count, indices, refined, deep):
    """Old mixed models have only a model-level maximum. Keep them explicit."""
    if values is None:
        return None
    if (not refined or not isinstance(values, list) or len(values) not in (2, 3, 4)
            or not all(type(i) is int and 0 <= i <= count for i in values)
            or sorted(values) != values or values[0] == count
            or (len(values) > 2 and values[-1] == count)
            or (values[1] < count) != deep):
        raise ValueError("Invalid detail boundaries")
    faces = indices.reshape(-1, 3)
    for boundary in values:
        if 0 < boundary < count and np.any((faces.min(axis=1) < boundary) & (faces.max(axis=1) >= boundary)):
            raise ValueError("Mixed triangle crosses a detail boundary")
    return values


def base_starts(values, stop, indices):
    if values is None:
        return None
    if (not isinstance(values, list) or len(values) != 2
            or not all(type(i) is int for i in values) or not 0 <= values[0] <= values[1] <= stop):
        raise ValueError("Invalid base boundaries")
    faces = indices.reshape(-1, 3)
    for start in values:
        if start and np.any((faces.min(axis=1) < start) & (faces.max(axis=1) >= start)):
            raise ValueError("Triangle crosses a base boundary")
    return values


def asset_id(path):
    name = _PATH.fullmatch(path)
    if not name:
        raise ValueError("Plugin requested an unexpected asset path")
    return name[1][3:]


def reader(stub):
    """obj8() in compiled code, like X-Plane's own."""
    def read(blob, triangles):
        head = _HEADER.match(blob)
        points, count = map(int, head.groups()) if head else (0, 0)
        if not 0 < points <= 1_000_000 or count != 3*triangles:
            raise ValueError("Invalid OBJ8 counts")
        vertices, indices = np.empty((points, 8), "f4"), np.empty(count, "i4")
        text = np.frombuffer(blob, "u1")[head.end():]
        if not stub.fake_obj8(text.ctypes.data, len(text), points, count, vertices.ctypes.data, indices.ctypes.data):
            raise ValueError("Invalid OBJ8 buffers")
        return vertices, indices
    return read


def load(root, path, read=obj8):
    began = time.perf_counter()
    ident = asset_id(path)
    return read_asset(Path(root)/"Output/AutoOrthoPhoto/tiles", ident, began, read)


def displayed_level(rec):
    # Historic worker checkouts can still be paired with the current lab.
    if hasattr(rec, "displayed_level"):
        return rec.displayed_level
    return 20 if rec.deep else 19 if rec.refined else rec.row.level


def read_asset(tiles, ident, began=None, read=obj8):
    if not re.fullmatch(r"[0-9a-f]{32}", ident):
        raise ValueError("Invalid asset ID")
    if began is None:
        began = time.perf_counter()
    folder = tiles/("pg-"+ident)
    key = bytes.fromhex(ident)
    rec = store._read(folder, key)
    obj = (folder/"mesh.obj").read_bytes()
    dds = (folder/"texture.dds").read_bytes()
    if hashlib.sha256(obj).hexdigest() != rec.obj_hash or hashlib.sha256(dds).hexdigest() != rec.dds_hash:
        raise ValueError("Scenery does not match the flight manifest")
    vertices, indices = read(obj, rec.row.triangles)
    details = json.loads((folder/"manifest.json").read_bytes())["inputs"]
    joined = len(details.get("joined", ()))
    levels = mips(dds, joined=bool(joined))
    lit = (folder/LIT_FILE).read_bytes() if rec.lit_hash else b""
    if bool(lit) != (LIT_DIRECTIVE in obj[:128]) or (lit and hashlib.sha256(lit).hexdigest() != rec.lit_hash):
        raise ValueError("Invalid night material")
    if lit:
        mips(lit, emissive=True, joined=bool(joined))
    starts = detail_starts(details.get("detail_starts"), len(vertices), indices, rec.refined, rec.deep)
    fine = getattr(rec, "fine", 0)
    if (fine or (starts and len(starts) > 2)) and (not starts or len(starts)+18 != fine):
        raise ValueError("Missing close-up boundary")
    base = base_starts(details.get("base_starts"), starts[0] if starts else len(vertices), indices)
    meta = dict(asset=key.hex(), joined=joined, detail_starts=starts, base_starts=base, grid=f"{rec.row.key & 0x7fffffff | rec.row.key >> 32 << 32:08x}",
                base=max(16, rec.row.level), level=max(16, displayed_level(rec)),
                atlas=levels[0][0], triangles=rec.row.triangles,
                gpu_bytes=vertices.nbytes+indices.nbytes+len(dds)-128+max(0, len(lit)-128), geometry=rec.row.geometry,
                texture=rec.row.texture, night_bytes=len(lit), latitude=rec.row.lat, longitude=rec.row.lon, altitude=rec.row.altitude,
                parse_ms=round((time.perf_counter()-began)*1000, 3))
    return Model(vertices, indices, dds, levels, meta, lit)
