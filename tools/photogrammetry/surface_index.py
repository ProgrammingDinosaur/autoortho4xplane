"""Offline compiler for the Google 3D surface coverage index.

Input is our normalized local GeoJSON, described in photogrammetry-index.md.
No network, scenery writes, or application startup. A region describes where
to prepare models. It cannot authorize an exclusion.
"""
import argparse
from collections import defaultdict
import gzip
import hashlib
import json
import math
from pathlib import Path

from autoortho.photogrammetry.geo import NROWS, STEP, cell_width

from autoortho.photogrammetry.surface_index import (
    BASE_MAGIC, HEADER, LIMIT, OFFSET, RUN, SOURCE, START, Region, SurfaceIndex, _columns, _magic,
)


def _parts(features):
    """Union adjacent surfaces before testing entire cells, preserving holes."""
    import numpy as np
    import shapely

    shapes = []
    for feature in features:
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            raise ValueError("Expected surface features")
        geom = feature.get("geometry")
        if not isinstance(geom, dict) or geom.get("type") not in ("Polygon", "MultiPolygon"):
            raise ValueError("Expected polygonal surface data")
        try:
            shape = shapely.from_geojson(json.dumps(geom, allow_nan=False))
        except shapely.errors.GEOSException as error:
            raise ValueError("Invalid surface geometry") from error
        if shape.is_empty or not shape.is_valid:
            raise ValueError("Invalid surface geometry")
        for polygon in shapely.get_parts(shape):
            west, south, east, north = polygon.bounds
            if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
                raise ValueError("Surface outside longitude/latitude bounds")
            for ring in shapely.get_rings(polygon):
                if np.any(np.abs(np.diff(shapely.get_coordinates(ring)[:, 0])) > 180):
                    raise ValueError("Split surface rings at the antimeridian")
        shapes.append(shape)
    if not shapes:
        raise ValueError("Empty surface snapshot")
    return shapely.get_parts(shapely.union_all(shapes))


def _raster(features, bounds):
    """Mark positive area intersections only. Never allocate a world bitmap."""
    import numpy as np
    import shapely

    rows = defaultdict(list)
    for part in _parts(features):
        shapely.prepare(part)
        west, south, east, north = part.bounds
        for row in range(math.floor((south+90)/STEP), math.ceil((north+90)/STEP)):
            rows[row].append((west, east, part))

    for row in range(NROWS):
        south = row*STEP - 90
        north = south + STEP
        width = cell_width(row)
        complete = bounds and bounds[1] <= south and north <= bounds[3]
        if complete:
            first = math.ceil((bounds[0]+180)/width)
            stop = math.floor((bounds[2]+180)/width)
        if row not in rows:
            if complete and first < stop:
                yield row, first, stop-1, Region.OUTSIDE.value
            continue
        marks = np.zeros(_columns(row), dtype=np.uint8)
        if complete:
            marks[first:stop] = Region.OUTSIDE.value
        for west, east, part in rows[row]:
            lo = math.floor((west+180)/width)
            hi = math.ceil((east+180)/width)
            x = np.arange(lo, hi)*width - 180
            cells = shapely.box(x, south, x+width, north)
            # A shared side or corner alone is not surface coverage.
            hit = shapely.intersects(part, cells) & ~shapely.touches(part, cells)
            segment = marks[lo:hi]
            segment[hit] = Region.MIXED.value
            segment[shapely.covers(part, cells)] = Region.INTERIOR.value
        changes = np.flatnonzero(marks[1:] != marks[:-1]) + 1
        first = 0
        for stop in [*changes, len(marks)]:
            if marks[first]:
                yield row, first, stop-1, marks[first]
            first = stop


def build(doc, *, fixture=False, baseline=False):
    """Compile an edition. Omitted cells default to unknown, even in a hole."""
    source = "synthetic" if fixture else SOURCE
    if (not isinstance(doc, dict) or doc.get("type") != "FeatureCollection"
            or doc.get("source") != source or doc.get("layer") != "3d-surface"
            or "crs" in doc or not isinstance(doc.get("features"), list)):
        raise ValueError("Expected a normalized 3D surface snapshot from the selected source")
    start, end = doc.get("as_of"), doc.get("expires")
    bounds = doc.get("complete_bounds")
    if "viewer_dataset" in doc and bounds is not None:
        raise ValueError("A viewer export cannot define complete survey bounds")
    if baseline:
        if (fixture or bounds is not None or end is not None
                or type(start) is not int or not 0 < start <= 0xffffffff):
            raise ValueError("Expected dated positive hints without expiry or survey bounds")
        end = 0
    elif type(start) is not int or type(end) is not int or not 0 <= start < end <= 0xffffffff:
        raise ValueError("Invalid UTC validity interval")
    if bounds is not None and not (
            isinstance(bounds, list) and len(bounds) == 4
            and all(type(v) in (int, float) for v in bounds)
            and -180 <= bounds[0] < bounds[2] <= 180
            and -90 <= bounds[1] < bounds[3] <= 90):
        raise ValueError("Invalid complete survey bounds")

    data = bytearray(START)
    next_row = count = 0
    for row, first, last, kind in _raster(doc["features"], bounds):
        while next_row <= row:
            OFFSET.pack_into(data, HEADER.size + next_row*OFFSET.size, count)
            next_row += 1
        if len(data) + RUN.size > LIMIT:
            raise ValueError("Surface snapshot exceeds the prototype budget")
        data.extend(RUN.pack(first, last, kind))
        count += 1
    for row in range(next_row, NROWS+1):
        OFFSET.pack_into(data, HEADER.size + row*OFFSET.size, count)
    HEADER.pack_into(data, 0, BASE_MAGIC if baseline else _magic(fixture), start, end, count)
    return gzip.compress(data, compresslevel=6, mtime=0)


def date_hints(packed, as_of, expires):
    """Reuse validated positive runs without rasterizing a world-sized GeoJSON again."""
    index = SurfaceIndex(packed, baseline=True)
    if (type(as_of) is not int or type(expires) is not int
            or index.as_of != as_of or not as_of < expires <= 0xffffffff):
        raise ValueError("Invalid coverage hint edition or expiry")
    # B3S1 and G3S1 use the same offsets, cell coordinates and classes.
    # Reissue only the header. The app still requires a signed catalog.
    raw = bytearray(index._data)
    count = HEADER.unpack_from(raw)[3]
    HEADER.pack_into(raw, 0, _magic(False), as_of, expires, count)
    return gzip.compress(raw, compresslevel=6, mtime=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fixture", action="store_true", help="Use the synthetic test format")
    mode.add_argument("--baseline", action="store_true", help="Pack positive offline hints only")
    args = parser.parse_args()
    try:
        raw = args.input.read_bytes()
        packed = build(json.loads(raw), fixture=args.fixture, baseline=args.baseline)
        SurfaceIndex(packed, fixture=args.fixture, baseline=args.baseline)
        with args.output.open("xb") as out:
            out.write(packed)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(f"Input SHA-256 {hashlib.sha256(raw).hexdigest()}")
    print(f"Index SHA-256 {hashlib.sha256(packed).hexdigest()} ({len(packed)} bytes)")


if __name__ == "__main__":
    main()
