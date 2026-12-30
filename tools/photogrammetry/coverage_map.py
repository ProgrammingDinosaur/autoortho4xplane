"""Build Google 3D surface hints from an authorized export or saved viewer data.

Maintainer only. --world, --check-viewer and --project can contact the provider.
Read map tile coordinates and matching geometry. Never save raw HTTP data.
"""
import argparse
import base64
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

import numpy as np
import shapely as sh

from autoortho.photogrammetry.rocktree import fields, varint
from autoortho.photogrammetry.surface_index import BASE_NAME, SOURCE, SurfaceIndex
from . import coverage_native, google_surface, map_capture
from .google_surface import VIEWER_DATASET as DATASET
from .surface_index import build

# Viewer geometry uses a fixed tile extent with a margin for clipped edges.
# A changed layer or schema needs a fresh visual and cross-zoom comparison.
EXTENT = 8192
PAD = 64
TILE = re.compile(r"!1m4!1m3!1i(\d{1,2})!2i(\d{1,8})!3i(\d{1,8})!2m2!1e2!2s(ml:xs:c:[^!]{1,512})!")
MIME = "application/vnd.google.octet-stream-compressible"
MAX_HAR = map_capture.MAX_FILE
MAX_TILE = 4 << 20
MAX_DATA = 128 << 20
MAX_TRIANGLES = 2_000_000
# The viewer uses the standard VTile byte representation. Geometry conventions
# are documented at historical-satellite.iconem.com/docs/dev/coverage-footprints/.
WIRE = bytes(i ^ 0x9b for i in range(256))


def _body(content):
    """Firefox can label x-user-defined byte text as base64 inside a HAR."""
    value = content["text"]
    if not isinstance(value, str) or len(value) > MAX_TILE*2:
        raise ValueError("Invalid map response size")
    if re.search(r"[\uf780-\uf7ff]", value):
        if not re.fullmatch(r"[\x00-\x7f\uf780-\uf7ff]+", value):
            raise ValueError("Damaged byte text in map response")
        data = bytes(ord(c) & 255 for c in value)
    elif content.get("encoding") == "base64":
        data = base64.b64decode(value, validate=True)
    else:
        raise ValueError("Missing binary map response")
    if not 0 < len(data) <= MAX_TILE:
        raise ValueError("Oversized map response")
    return data.translate(WIRE)


def _records(path, missing):
    if isinstance(path, bytes):
        # The foreground handoff has already checked the file type and size.
        doc = json.loads(path)
        panel = True
    else:
        with path.open("rb") as stream:
            if path.stat().st_size > MAX_HAR:
                raise ValueError("Use separate map exports under 128 MiB each")
            doc = json.load(stream)
        panel = path.suffix.lower() == ".aomap"
    if panel or "format" in doc:
        yield from map_capture.records(doc, missing, DATASET, MAX_TILE)
        return
    for entry in doc["log"]["entries"]:
        req = entry.get("request", {})
        if req.get("method") != "GET":
            continue
        url = req.get("url", "")
        if not url.startswith("https://maps.googleapis.com/maps/vt/"):
            continue
        p = urlsplit(url)
        if not p.path.startswith("/maps/vt/pb="):
            continue
        match = TILE.match(unquote(p.path[12:]))
        if not match:
            continue
        z, x, y = map(int, match.group(1, 2, 3))
        if not (0 <= z <= 23 and 0 <= x < 1 << z and 0 <= y < 1 << z):
            raise ValueError("Invalid tile coordinates")
        res = entry.get("response", {})
        content = res.get("content", {})
        if res.get("status") != 200 or not content.get("text"):
            missing.add((z, x, y))
            continue
        if content.get("mimeType", "").split(";")[0].lower() != MIME:
            raise ValueError("Unknown coverage response format")
        when = datetime.fromisoformat(entry["startedDateTime"])
        if when.tzinfo is None:
            raise ValueError("Map export needs an explicit time zone")
        # Empty tiles have no dataset attribute. Only accept them within the
        # same capture and layer as a verified polygon. Keep no request data.
        group = hashlib.sha256(match[4].encode()).digest()
        yield (z, x, y), group, int(when.timestamp()), _body(content)


def _single(message, tag, *, optional=False):
    items = [value for key, value in fields(message) if key == tag]
    if not items and optional:
        return b""
    if len(items) != 1 or not isinstance(items[0], memoryview):
        raise ValueError("Expected one binary field")
    return items[0]


def _numbers(data):
    pos = 0
    while pos < len(data):
        value, pos = varint(data, pos)
        if value > 0xffff:
            raise ValueError("Invalid packed geometry value")
        yield value


def _polygons(tile, blob):
    if tuple(fields(_single(blob, 1))) != tuple(enumerate(tile, 1)):
        raise ValueError("Tile address disagrees with its body")
    for kind, layer in fields(blob):
        if kind not in (7, 8):
            continue
        for key, feature in fields(layer):
            if key != 1:
                raise ValueError("Unexpected map feature type")
            attribute = _single(feature, 343593479 if kind == 8 else 376862676)
            if _single(_single(attribute, 1), 2) != DATASET.encode("ascii"):
                raise ValueError("Wrong coverage dataset")
            if kind == 8:
                yield _single(feature, 1)  # Filled polygons only, never lines or symbols.


def _geometry(mesh):
    return bytes(_single(mesh, 1)), bytes(_single(mesh, 2, optional=True))


def _shape(mesh, counts):
    vertices, faces = mesh
    deltas = coverage_native.unpack(vertices, 131072, _numbers)
    indices = coverage_native.unpack(faces, 400000, _numbers)
    if not indices.size:
        counts["no_fill"] += 1
        return None
    if (not 6 <= deltas.size <= 131072 or deltas.size % 2 or indices.size % 3
            or indices.max() >= deltas.size//2):
        raise ValueError("Invalid triangle list")
    counts["triangles"] += indices.size//3
    if counts["triangles"] > MAX_TRIANGLES or indices.size > 400_000:
        raise ValueError("Too many triangles in map capture")
    # Signed deltas use the entire even value or minus (odd value + 1).
    # Keep the overshoot until after reconstructing the face.
    points = np.where(deltas & 1, -deltas-1, deltas).reshape(-1, 2).cumsum(axis=0)
    if points.min() < -PAD or points.max() > EXTENT+PAD:
        raise ValueError("Polygon exceeds the tile margin")
    triangles = sh.polygons(points[indices.reshape(-1, 3)])
    # Union actual filled areas. This avoids guessing winding, joining separate
    # islands or filling holes. Collinear triangles contribute no surface.
    area = sh.area(triangles)
    filled = triangles[area > 0]
    if not len(filled):
        return None
    return sh.union_all(filled)


def _polygonal(shape):
    if shape.geom_type in ("Polygon", "MultiPolygon"):
        return shape
    if shape.geom_type == "GeometryCollection":
        return sh.union_all([_polygonal(g) for g in shape.geoms])
    return sh.Polygon()


def _box(tile):
    z, x, y = tile
    width = 1 << z
    return sh.box(x/width, y/width, (x+1)/width, (y+1)/width)


def _tile(tile, meshes, counts):
    z, x, y = tile
    counts["polygons"] += len(meshes)
    faces = [_shape(m, counts) for m in meshes]
    layer = sh.union_all(faces)
    if layer.is_empty and meshes:
        return None
    clipped = _polygonal(layer.intersection(sh.box(0, 0, EXTENT, EXTENT)))
    return sh.transform(clipped, lambda xy: (xy/EXTENT+[x, y])/(1 << z))


def _capture(paths, min_zoom, counts):
    """One Google update window. Overlapping observations must agree."""
    observed = {}
    missing = set()
    trusted = set()
    total = 0
    start = end = None
    for number, path in enumerate(paths):
        for tile, group, when, data in _records(path, missing):
            if tile[0] < min_zoom:
                continue
            start = when if start is None else min(start, when)
            end = when if end is None else max(end, when)
            if (start-11*3600)//86400 != (end-11*3600)//86400:
                raise ValueError("Use captures from the same daily map update window")
            layer = number, group
            # The panel strips everything except the two packed number
            # lists. A saved browser archive also has a full body to check.
            if isinstance(data, bytes):
                digest = hashlib.sha256(data).digest()
                meshes = tuple(_geometry(m) for m in _polygons(tile, data))
                size = len(data)
            else:
                digest, meshes = None, data
                size = sum(len(v)+len(f) for v, f in meshes)
            if tile in observed:
                old, shapes, groups = observed[tile]
                if meshes != shapes or (old and digest and old != digest):
                    raise ValueError("Conflicting tile versions")
                groups.add(layer)
                observed[tile] = old or digest, shapes, groups
                counts["duplicates"] += 1
            else:
                total += size
                if total > MAX_DATA or len(observed) >= map_capture.MAX_RECORDS:
                    raise ValueError("Coverage input budget exceeded")
                observed[tile] = digest, meshes, {layer}
            if meshes:
                trusted.add(layer)
    if not trusted:
        raise ValueError("No matching Google 3D surface polygons")
    result = {}
    for tile, (_, meshes, groups) in sorted(observed.items()):
        if trusted.isdisjoint(groups):
            continue
        surface = _tile(tile, meshes, counts)
        if surface is not None:
            result[tile] = surface
    missing_at = Counter(t[0] for t in missing if t[0] >= min_zoom and t not in result)
    counts["missing_tiles"] = sum(missing_at.values())
    return result, end, dict(sorted(missing_at.items()))


def _area_km2(shape):
    """Approximate equal-area measurement for comparing source detail."""
    def equal_area(xy):
        return np.column_stack(((xy[:, 0]-.5)*2*np.pi, np.tanh((1-2*xy[:, 1])*np.pi)))
    return sh.transform(shape, equal_area).area * 6371**2


def _mosaic(tiles):
    """A finer observed footprint replaces the whole coarser one, including holes."""
    finer = sh.Polygon()
    levels = {}
    pieces = []
    for z in sorted({t[0] for t in tiles}, reverse=True):
        keys = sorted(t for t in tiles if t[0] == z)
        layer = sh.union_all([tiles[t] for t in keys])
        used = _polygonal(layer.difference(finer))
        pieces.append(used)
        levels[z] = dict(tiles=len(keys), filled=sum(not tiles[t].is_empty for t in keys),
                         used=not used.is_empty, surface_km2=round(_area_km2(used), 3))
        finer = finer.union(sh.union_all([_box(t) for t in keys]))
    area = sh.union_all(pieces)
    if area.is_empty or not area.is_valid:
        raise ValueError("No valid surface in this export")
    return area, levels


def _degrees(points):
    lat = np.degrees(np.arctan(np.sinh((1-2*points[:, 1])*np.pi)))
    return np.column_stack((points[:, 0]*360-180, lat))


def extract(paths, *, min_zoom=0, require_zoom=None):
    """Return only WGS84 positives and aggregate diagnostics. Never assert outside."""
    counts = Counter()
    tiles, captured, missing_at = _capture(paths, min_zoom, counts)
    area, levels = _mosaic(tiles)
    lowest = min(z for z, level in levels.items() if level["used"])
    if require_zoom is not None and (min_zoom or lowest < require_zoom):
        raise InsufficientDetail("Observed surfaces still rely on a lower zoom")
    report = dict(input="viewer", tiles=len(tiles), levels=levels, missing_by_zoom=missing_at,
                  highest_verified_zoom=max(levels),
                  highest_used_zoom=max(z for z, level in levels.items() if level["used"]),
                  lowest_used_zoom=lowest, counts=dict(counts))
    return _document(area, captured, report)


def _document(area, captured, report):
    """Keep viewer-derived geometry and hint-only provenance together."""
    geometry = sh.transform(area, _degrees)
    if not geometry.is_valid or geometry.is_empty:
        raise ValueError("Coverage topology changed during projection")
    parts = sh.get_parts(geometry)
    holes = int(sh.get_num_interior_rings(parts).sum())
    feature = dict(type="Feature", properties={}, geometry=json.loads(sh.to_geojson(geometry)))
    result = dict(type="FeatureCollection", source=SOURCE, layer="3d-surface", as_of=captured,
                  viewer_dataset=DATASET, features=[feature])
    report.update(as_of=captured, dataset=DATASET, surface_km2=round(_area_km2(area), 3),
                  islands=len(parts), holes=holes)
    return result, report


class InsufficientDetail(ValueError):
    """A requested quality floor was not met."""


def original(project, source, *, as_of=None):
    """Obtain one ungeneralized export, never a series of viewer requests."""
    if project:
        raw = google_surface.download(f"projects/{project}/datasets/{DATASET}")
        as_of = int(datetime.now(timezone.utc).timestamp())
    else:
        if not as_of or not 0 < source.stat().st_size <= google_surface.LIMIT:
            raise ValueError("Expected export date and bounded input")
        raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    spec = dict(source=SOURCE, layer="3d-surface", sha256=digest, as_of=as_of, expires=None)
    doc = google_surface.normalize(raw, spec, original=True)
    # A base contains only the shapes, never provider metadata or attributes.
    features = []
    for item in doc["features"]:
        geo = item["geometry"]
        features.append(dict(type="Feature", properties={},
                             geometry=dict(type=geo["type"], coordinates=geo["coordinates"])))
    doc = dict(type="FeatureCollection", source=SOURCE, layer="3d-surface",
               as_of=as_of, features=features)
    report = dict(input="dataset" if project else "local-export", as_of=as_of,
                  source_sha256=digest, features=len(features))
    if project:
        report["dataset"] = DATASET
    return doc, report


def compile_map(doc, report, output):
    raw = json.dumps(doc, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()
    packed = build(doc, baseline=True)
    SurfaceIndex(packed, baseline=True)
    report.update(geometry_sha256=hashlib.sha256(raw).hexdigest(),
                  hints_sha256=hashlib.sha256(packed).hexdigest(), hints_bytes=len(packed))
    output.mkdir(parents=True, exist_ok=False)
    (output/"surface.geojson").write_bytes(raw)
    (output/BASE_NAME).write_bytes(packed)
    (output/"report.json").write_text(json.dumps(report, indent=2)+"\n", encoding="utf-8")
    return report


def add_arguments(parser):
    from . import world_coverage
    world_coverage.add_arguments(parser)
    parser.add_argument("captures", nargs="*", type=Path, help="Saved Firefox .aomap or HAR files")
    parser.add_argument("--live", nargs="?", const=Path.home()/"Downloads", type=Path, metavar="FOLDER",
                        help="Wait for one new map saved by the Firefox panel (default Downloads)")
    parser.add_argument("--output", type=Path,
                        help="New output folder. With --live, defaults to a dated folder under build")
    parser.add_argument("--check-viewer", action="store_true",
                        help="Check the published layer ID against Google's public viewer")
    parser.add_argument("--project", help="Owning project ID with authorized Maps Datasets export")
    parser.add_argument("--export", type=Path, help="Original Google coverage GeoJSON or KML")
    parser.add_argument("--as-of", type=int, help="UTC edition time in Unix seconds for --export")
    quality = parser.add_mutually_exclusive_group()
    quality.add_argument("--min-zoom", type=int, choices=range(24), metavar="N", default=0,
                         help="Keep only local views at or above this zoom")
    quality.add_argument("--require-zoom", type=int, choices=range(24), metavar="N",
                         help="Fail if any observed blue surface relies on a coarser tile")


def run(parser, args):
    from . import world_coverage
    if world_coverage.selected(args):
        return world_coverage.run(parser, args)
    if sum(map(bool, (args.project, args.export, args.captures, args.live))) != 1:
        parser.error("Choose one source from saved files, --live, --world, --export or --project")
    if bool(args.export) != (args.as_of is not None):
        parser.error("Supply --as-of with --export only")
    if not (args.captures or args.live) and (args.min_zoom or args.require_zoom is not None):
        parser.error("Zoom controls apply only to local captures")
    if not args.output:
        if not args.live:
            parser.error("Supply --output with a new directory")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
        args.output = Path("build/photo-index-plan")/("map-"+stamp)
    if args.output.exists():
        parser.error("Choose a new output directory")
    captures = args.captures
    if args.live:
        try:
            captures = [map_capture.wait_for_map(args.live)]
            print("Map received. Compiling the coverage index...", file=sys.stderr, flush=True)
        except KeyboardInterrupt:
            parser.exit(130, "Map build cancelled.\n")
        except TimeoutError:
            parser.error("No new map in 30 minutes. Pass a saved .aomap directly to build later.")
        except (OSError, ValueError):
            parser.error("Choose a readable folder or supply one saved .aomap directly.")
    try:
        if args.check_viewer:
            google_surface.verify_viewer()
        if captures:
            doc, report = extract(captures, min_zoom=args.min_zoom, require_zoom=args.require_zoom)
            if args.live:
                report["input"] = "firefox-panel"
        else:
            doc, report = original(args.project, args.export, as_of=args.as_of)
        if args.check_viewer:
            report["viewer_checked"] = True
        report = compile_map(doc, report, args.output)
    except InsufficientDetail:
        parser.error("A recorded area still relies on lower detail. No output written.")
    except google_surface.ExportUnavailable as error:
        parser.error(str(error))
    except FileExistsError:
        parser.error("Choose a new output directory")
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError,
            RecursionError, sh.errors.GEOSException):
        # Input can contain personal information. Never echo a raw exception.
        parser.error("Cannot build a consistent Google 3D surface from this export")
    print(json.dumps(report, indent=2))
    if args.live:
        print(f"Saved local coverage files in {args.output.resolve()}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    run(parser, parser.parse_args())


if __name__ == "__main__":
    main()
