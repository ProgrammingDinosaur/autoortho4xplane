"""Pinned, private material inputs for the offline lab. Never imported by the app."""
import hashlib
import json
from pathlib import Path
import struct

from autoortho.photogrammetry import night, night_context


ARMS = ("off", "A", "B", "C", "D")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verified(folder):
    """Validate both the provenance chain and every block before rendering."""
    folder = Path(folder)
    manifest = json.loads((folder/"manifest.json").read_bytes())
    with (folder/"context.nlx").open("rb") as f:
        data = f.read(night_context.MAX_BYTES+1)
    index = night_context.Index(data)
    if (manifest["format"] != night_context.MAGIC.decode()
            or manifest["generation"] != index.generation
            or manifest["bytes"] != len(data) or manifest["sha256"] != digest(data)
            or manifest["source"] != index.source
            or index.source != digest(json.dumps(manifest["inputs"], sort_keys=True).encode())
            or manifest["curve"] != index.curve or not manifest["attribution"]
            or not all(isinstance(s, str) and s.strip() for s in manifest["attribution"])
            or struct.pack("<ff", manifest["scale"], manifest["upper"]) != struct.pack("<ff", index.scale, index.upper)
            or manifest["metrics"].get("encoded_buildings", 0) != index.verify()):
        raise ValueError("Lighting manifest and generation do not match")
    return index, manifest


def bind(folder, *, extended=True):
    """Load a locally compiled helper from an explicit lab build directory."""
    path = Path(folder).resolve(strict=True)/"aophotonight.dll"
    if not path.is_file():
        raise FileNotFoundError(path)
    night.LIBRARY = str(path)
    night._engine.cache_clear()
    engine = night._engine()
    if engine is None or (extended and not hasattr(engine, "with_usage")):
        raise RuntimeError("Build the corresponding lighting helper before this experiment")
    if night._index() is None or not len(night._markers()):
        raise RuntimeError("Missing baseline lighting inputs")
    return digest(path.read_bytes())


def sample(index, arm, cell, baseline):
    if arm not in ARMS:
        raise ValueError("Unknown lighting variant")
    if arm in ("off", "A"):
        return night_context.Context(baseline, reason="disabled")
    return index.lookup(cell, baseline, radiance=arm in ("B", "D"), buildings=arm in ("C", "D"))


def illuminate(index, arm, cell, terrain, altitude, xyz, uv, faces, image, *, rgba=None):
    """Compare the exact geometry. Propagate errors instead of scoring a fallback."""
    base = night.intensity(cell)
    context = sample(index, arm, cell, base)
    counts = dict(matched_walls=0, matched_buildings=0, matched_ids=(), matched_kinds=())
    data = b""
    if arm != "off":
        lit = night.render(cell, terrain, altitude, xyz, uv, faces, image,
                           brightness=context.strength, rgba=rgba, uses=context.uses,
                           palette=context.palette, stats=counts)
        if lit:
            data = night.night_dds(*lit)
    matched = set(counts["matched_ids"])
    scores = [row[7] for row in context.uses if row[8] in matched]
    metrics = dict(prior=base, brightness=context.strength, quality=context.confidence,
                   candidates=len(context.uses), class_confidence=min(scores, default=None),
                   reason=context.reason or ("" if scores else "no supported wall"), **counts)
    return data, metrics
