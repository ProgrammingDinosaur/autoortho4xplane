"""Build a comparison snapshot offline from local, permitted inputs.

The manifest and numerical blocks stay in the private lab. They are not
coverage data, and are never read by X-Plane, the updater or the broker.
Run with --help. A CSV can contain 'grid' (hex model key, including split
or merged cells) or 'latitude,longitude' in decimal degrees.
"""
import argparse
from collections import Counter
from contextlib import ExitStack
import csv
import hashlib
import json
import math
from pathlib import Path
import struct
import zlib

import numpy as np

from autoortho.photogrammetry.geo import Cell, cell_width, NROWS
from autoortho.photogrammetry import night_context as wire
from .night_sources import annual, buildings


def normalise(value, curve="log", scale=1., upper=250.):
    if (not 0 <= value < math.inf or not 0 < scale <= 1.e6 or not 0 < upper <= 1.e6
            or curve not in wire.CURVES):
        raise ValueError("Invalid radiance or transfer curve")
    value = min(upper, value)
    if curve == "log":
        return math.log1p(value/scale)/math.log1p(upper/scale)
    if curve == "sqrt":
        return math.sqrt(value/upper)
    return value/upper


def targets(csv_files):
    selected = set()
    for path in csv_files:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if row.get("grid"):
                    key = int(row["grid"], 16)
                    if not 0 <= key < 1 << 43 or key >> 40 > 4:
                        raise ValueError("Unexpected model key")
                    cell = Cell.of(key)
                    if (not 14 <= cell.level <= 20 or cell.ident != key or
                            not -90 <= cell.lat < 90 or not -180 <= cell.lon < 180):
                        raise ValueError("Invalid model cell")
                else:
                    lat, lon = float(row["latitude"]), float(row["longitude"])
                    if not -180 <= lon <= 180:
                        raise ValueError("Invalid longitude")
                    cell = Cell.at(lat, lon)
                if cell.level >= 16:
                    selected.add(cell.parent(16))
                else:
                    for i in range(cell.span):
                        for j in range(cell.span):
                            selected.add(Cell(cell.row*cell.span+i, cell.col*cell.span+j))
    return sorted(selected, key=lambda c: c.ident)


def positive_cells():
    """Stream the bundled L16 run table. This does not arm any layer."""
    from autoortho.photogrammetry import surface_index as surface
    source = surface.SurfaceIndex.bundled()
    if not source:
        raise ValueError("Missing coverage selection")
    view = memoryview(source._data)
    for row in range(NROWS):
        first, stop = struct.unpack_from("<II", view, surface.HEADER.size+row*4)
        for i in range(first, stop):
            lo, hi, _ = surface.RUN.unpack_from(view, surface.START+i*surface.RUN.size)
            for col in range(lo, hi+1):
                yield Cell(row, col)


def _sample(cell, layers, audit=None):
    # Combine the two sides of a tile boundary. Never add duplicate
    # observations from different products or years to one estimate.
    total = weight = 0.
    for layer in layers:
        value = layer.sample(cell) if audit is None else layer.sample(cell, audit)
        if value is not None:
            total += value[0]*value[1]
            weight += value[1]
    # Resampled national rasters on either side of a border can overlap.
    # Combining them must never increase the maximum confidence of the product.
    if not weight:
        return None
    cap = .60 if layers[0].product == "WorldPop/VNL-FVF" else 1.
    return total/weight, min(weight, cap)


def _diagnostic(cell, parts, sample, strength, scale, upper, candidates):
    values = {}
    if sample:
        data = np.concatenate([v for v, _, _ in parts])
        weights = np.concatenate([w for _, w, _ in parts])
        order = data.argsort()
        cumulative = weights[order].cumsum()
        high = data[order[np.searchsorted(cumulative, cumulative[-1]*.9)]]
        for rule in wire.CURVES:
            u = normalise(sample[0], rule, scale, upper)
            values[rule] = u
            values[rule+"_error"] = abs(u-round(255*u)/255)
        values.update(quality=sample[1], mean=sample[0], p90=float(high), encoded=strength,
                      clipped=int(sample[0] > upper), valid_fraction=min(1., sum(a for _, _, a in parts)))
    return dict(grid=cell.key, lat=cell.lat, lon=cell.lon, candidates=candidates,
                state="unknown" if not sample else "dark" if sample[0] == 0 else "observed",
                **values)


def _block(records):
    out = bytearray(wire.PREFIX)
    count = 0
    for i in range(wire.SIDE**2):
        (light, uses) = records.get(i, ((0, 0, 0, 0), ()))
        wire.LIGHT.pack_into(out, i*wire.LIGHT.size, *light)
        if len(out) + len(uses)*wire.BUILDING.size > wire.MAX_RAW:
            raise ValueError("Oversized lighting block. Split the building study area.")
        for record in sorted(uses):
            out += wire.BUILDING.pack(*record)
            count += 1
        struct.pack_into("<H", out, wire.SAMPLES+2*(i+1), count)
    return bytes(out)


def pack(cells, layers, footprints, *, generation, source, curve="log", scale=1.,
         upper=250., stats=None, palette=None, audit=None):
    """Write cells sorted by geography in strips eight rows tall."""
    normalise(0., curve, scale, upper)
    if not 0 < generation < 1 << 32 or len(source) != 32:
        raise ValueError("Expected a positive generation and a 32-byte input digest")
    if len({(r.product, r.year) for r in layers}) > 1:
        raise ValueError("Use one product and year per experiment")
    stats = Counter() if stats is None else stats
    directory, chunks = [], bytearray()
    palette = palette or {}

    def flush(strip):
        for key in sorted(strip):
            raw = _block(strip[key])
            blob = zlib.compress(raw, 6)
            directory.append((key, len(chunks), len(blob), zlib.crc32(raw)))
            chunks.extend(blob)
            if len(directory) > wire.MAX_BLOCKS or len(chunks) > wire.MAX_BYTES:
                raise ValueError("Split the lighting study into smaller regions")

    # Footprint centroids in adjacent cells are part of the matching halo.
    # A coverage mask never clips a building to a smaller rectangle.
    import heapq
    keys = sorted(set(footprints) | set(palette))
    ordered = heapq.merge((c.ident for c in cells), keys)
    last, band, strip = -1, -1, {}
    for key in ordered:
        if key == last:
            continue
        cell = Cell.of(key)
        if (key < last or cell.level != 16 or key != cell.ident or
                cell.col >= round(360/cell_width(cell.row))):
            raise ValueError("Expected ordered L16 cells")
        last = key
        new_band = cell.row//wire.SIDE
        if new_band != band:
            flush(strip)
            strip, band = {}, new_band
        parts = [] if audit is not None else None
        sample = _sample(cell, layers, parts)
        brightness = confidence = 0
        tint = palette.get(key, 0)
        if not -1. <= tint <= 1.:
            raise ValueError("Invalid relative colour")
        stats["selected_cells"] += 1
        if sample:
            r, q = sample
            brightness = round(normalise(r, curve, scale, upper)*255)
            confidence = 128 | max(1, round(q*127))
            stats["valid"] += 1
            stats["zero"] += int(r == 0)
            stats["saturated"] += int(brightness == 255)
            stats["clipped"] += int(r > upper)
        if audit is not None:
            audit.append(_diagnostic(cell, parts, sample, brightness, scale, upper,
                                     len(footprints.get(key, ()))))
        if not (sample or tint or key in footprints):
            continue
        block, i = wire.address(cell)
        strip.setdefault(block, {})[i] = (
            (brightness, confidence, round(127*tint), 0), footprints.get(key, ()))
    flush(strip)
    if not directory:
        raise ValueError("No valid samples or buildings for the selected cells")
    header = wire.HEADER.pack(wire.MAGIC, 16, wire.SIDE, wire.CURVES.index(curve), 0,
                              generation, scale, upper, len(directory), source)
    offset = wire.HEADER.size + wire.CHECK.size + wire.ENTRY.size*len(directory)
    entries = b"".join(wire.ENTRY.pack(key, offset+start, n, checksum)
                       for key, start, n, checksum in directory)
    packed = header + wire.CHECK.pack(zlib.crc32(entries, zlib.crc32(header))) + entries + chunks
    stats["blocks"] = len(directory)
    stats["encoded_buildings"] = wire.Index(packed).verify()
    return packed


def _sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _colour(path):
    result = {}
    if path:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                lon = float(row["longitude"])
                if not -180 <= lon <= 180:
                    raise ValueError("Invalid longitude")
                cell = Cell.at(float(row["latitude"]), lon)
                if cell.ident in result:
                    raise ValueError("Duplicate palette cell")
                result[cell.ident] = float(row["tint"])
    return result


def build(args):
    out = args.out
    if out.exists():
        raise ValueError("Choose an unused output directory")
    if not args.credit or not all(credit.strip() for credit in args.credit):
        raise ValueError("Record source rights and attribution")
    files = []
    for kind, paths in (("raster", args.raster), ("buildings", args.buildings), ("cells", args.cells),
                        ("palette", [args.palette] if args.palette else [])):
        for p in paths:
            files.append({"role": kind, "file": p.name, "sha256": _sha(p)})
    if args.bundled_selection:
        from autoortho.photogrammetry import surface_index
        p = Path(surface_index.__file__).with_name(surface_index.BASE_NAME)
        files.append({"role": "cell selection", "file": p.name, "sha256": _sha(p)})
    if len({r["sha256"] for r in files}) != len(files):
        raise ValueError("Repeated source")
    sources = sorted(files, key=lambda r: (r["role"], r["sha256"]))
    digest = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).digest()
    stats = Counter()
    footprints = buildings(args.buildings, stats)
    selected = positive_cells() if args.bundled_selection else targets(args.cells)
    palette = _colour(args.palette)
    audit = ([] if not args.bundled_selection and
             len(selected)+len(footprints)+len(palette) <= 20000 else None)
    with ExitStack() as stack:
        layers = []
        for p in sorted(args.raster):
            layer = annual(p)
            stack.callback(layer.close)
            if any(s.grid == layer.grid for s in layers):
                raise ValueError("Duplicate annual tile")
            layers.append(layer)
        payload = pack(selected, layers, footprints, generation=args.generation, source=digest,
                       curve=args.curve, scale=args.scale, upper=args.upper, stats=stats,
                       palette=palette, audit=audit)
        report = {"generation": args.generation, "inputs": sources, "source": digest.hex(),
                  "format": wire.MAGIC.decode(), "bytes": len(payload),
                  "sha256": hashlib.sha256(payload).hexdigest(), "metrics": dict(stats),
                  "curve": args.curve, "scale": args.scale, "upper": args.upper,
                  "annual": [layers[0].product, layers[0].year] if layers else None,
                  "attribution": args.credit, "distribution": "Private experiment only"}
    out.mkdir(parents=True)
    (out/"context.nlx").write_bytes(payload)
    if audit:
        with (out/"samples.csv").open("x", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in audit for k in r)))
            w.writeheader()
            w.writerows(audit)
        report["samples_sha256"] = _sha(out/"samples.csv")
    (out/"manifest.json").write_text(json.dumps(report, indent=2, sort_keys=True)+"\n", encoding="utf8")
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sel = p.add_mutually_exclusive_group()
    sel.add_argument("--cells", type=Path, action="append", default=[])
    sel.add_argument("--bundled-selection", action="store_true", help="Select the entire bundled coverage grid")
    p.add_argument("--raster", type=Path, action="append", default=[], help="VNP46A4.002 H5 or WorldPop FVF TIFF")
    p.add_argument("--buildings", type=Path, action="append", default=[], help="WGS84 GeoJSON building polygons")
    p.add_argument("--palette", type=Path, help="Validated latitude,longitude,tint CSV, signed [-1,1]")
    p.add_argument("--generation", type=int, required=True)
    p.add_argument("--curve", choices=wire.CURVES, default="log")
    p.add_argument("--scale", type=float, default=1.)
    p.add_argument("--upper", type=float, default=250.)
    p.add_argument("--credit", required=True, action="append", help="Attribution, source edition and rights")
    p.add_argument("--out", type=Path, required=True)
    report = build(p.parse_args())
    print(json.dumps(report["metrics"], sort_keys=True))


if __name__ == "__main__":
    main()
