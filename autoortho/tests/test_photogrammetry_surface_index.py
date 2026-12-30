"""Synthetic geography only. No provider, X-Plane, scenery or mount needed."""
import gzip
import json
import math
import random
import struct
import sys

import pytest

from autoortho.photogrammetry.geo import Cell, NROWS, STEP, cell_width
from tools.photogrammetry import surface_index as si
from tools.photogrammetry.surface_index import Region

shapely = pytest.importorskip("shapely", minversion="2.0")


def ring(w, s, e, n):
    return [[w, s], [e, s], [e, n], [w, n], [w, s]]


def shape(*rings):
    return {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": list(rings)}}


def snapshot(*features, **changes):
    return dict({"source": "synthetic", "type": "FeatureCollection", "layer": "3d-surface",
                 "as_of": 100, "expires": 200, "features": list(features)}, **changes)


def read(doc):
    return si.SurfaceIndex(si.build(doc, fixture=True), fixture=True)


def test_partial_survey_at_departure_distinguishes_gate_runway_hole_and_unseen():
    t = STEP
    doc = snapshot(shape(ring(0, 0, 6*t, 4*t), ring(t, t, 3.2*t, 2*t)))
    index = read(doc)
    # The runway in a hole and the occupied gate have the same airport code.
    gate, runway = Cell.at(1.5*t, .5*t), Cell.at(1.5*t, 2.5*t)
    assert index.lookup(gate, 100) is Region.INTERIOR
    assert index.lookup(runway, 100) is Region.UNKNOWN
    assert index.lookup(Cell.at(1.5*t, 3.5*t), 100) is Region.MIXED
    assert index.lookup(Cell.at(0, 6*t), 100) is Region.UNKNOWN
    doc["complete_bounds"] = [-1.5*t, 0, 7*t, 4*t]
    index = read(doc)
    assert index.lookup(runway, 150) is Region.OUTSIDE
    assert index.lookup(Cell.at(0, 6*t), 150) is Region.OUTSIDE
    assert index.lookup(Cell.at(0, -2*t), 150) is Region.UNKNOWN
    assert index.lookup(gate, 99) is index.lookup(runway, 200) is Region.UNKNOWN


def test_subcell_sliver_and_hole_do_not_depend_on_a_center_sample():
    t = STEP
    index = read(snapshot(shape(ring(.01*t, 0, .02*t, t)),
                          shape(ring(t, 0, 2*t, t), ring(1.7*t, .1*t, 1.8*t, .2*t))))
    assert index.lookup(Cell.at(0, 0), 123) is Region.MIXED
    assert index.lookup(Cell.at(0, t), 123) is Region.MIXED


def test_shared_edge_and_overlapping_features_produce_deterministic_union():
    a = shape(ring(0, 0, STEP/2, STEP))
    b = shape(ring(STEP/2, 0, STEP, STEP))
    c = shape(ring(2*STEP, 0, 3*STEP, STEP))
    data = si.build(snapshot(a, b, c, a), fixture=True)
    assert data == si.build(snapshot(c, b, a), fixture=True)
    index = si.SurfaceIndex(data, fixture=True)
    assert index.lookup(Cell.at(0, 0), 100) is Region.INTERIOR
    assert index.lookup(Cell.at(0, STEP), 100) is Region.UNKNOWN
    assert index.lookup(Cell.at(0, 2*STEP), 100) is Region.INTERIOR


def test_longitude_wrap_and_both_polar_rows_use_the_grid_width():
    feature = {"type": "Feature", "geometry": {"type": "MultiPolygon", "coordinates": [
        [ring(-180, 0, -180+STEP, STEP)], [ring(180-STEP, 0, 180, STEP)],
        [ring(90, 90-STEP, 180, 90)], [ring(-180, -90, -135, -90+STEP)]]}}
    index = read(snapshot(feature, complete_bounds=[-180, -90, 180, 90]))
    for lon in (-180, 180, 179.9999, -180.0001):
        assert index.lookup(Cell.at(0, lon), 150) is Region.INTERIOR
    assert index.lookup(Cell.at(0, 0), 150) is Region.OUTSIDE
    assert index.lookup(Cell.at(90, 160), 150) is Region.INTERIOR
    assert index.lookup(Cell.at(-90, -179), 150) is Region.MIXED
    for cell in (Cell(-1, 0), Cell(0, 4), Cell(NROWS, 0), Cell(5, 1, 15)):
        with pytest.raises(ValueError):
            index.lookup(cell, 150)


def test_coverage_matches_direct_polygon_clipping_at_every_grid_width():
    rng = random.Random(704705)
    targets = {0, 1, NROWS-1, NROWS-2, NROWS//2}
    for k in range(1, 14):
        for y in (1 << k, NROWS-(1 << k)):
            targets.update([y-1, y])
    shapes = []
    samples = set()
    for row in sorted(targets):
        w = cell_width(row)
        n = round(360/w)
        lo = -90 + row*STEP
        for col in sorted({0, n-1, *(rng.randrange(n) for _ in range(5))}):
            left = col*w - 180
            x0 = max(-180, left-w*.38)
            x1 = min(180, left+1.85*w, x0+175)
            y0 = max(-90, lo-1.4*STEP)
            y1 = min(90, lo+2.3*STEP)
            shapes.append(shapely.Polygon([(x0, y0), (x1, y0), (.7*x0+.3*x1, y1)]))
            for y in range(max(0, row-4), min(NROWS, row+5)):
                m = round(360/cell_width(y))
                center = Cell.at(Cell(y, 0).lat, left+.5*w).col
                samples.update(Cell(y, (center+dx) % m) for dx in range(-5, 6))
    doc = snapshot(*(shape([list(p) for p in poly.exterior.coords]) for poly in shapes),
                   complete_bounds=[-180, -90, 180, 90])
    packed = si.build(doc, fixture=True)
    doc["features"].reverse()
    assert si.build(doc, fixture=True) == packed
    index = si.SurfaceIndex(packed, fixture=True)

    # Independently clip the original triangles first and measure their union.
    tree = shapely.STRtree(shapes)
    assert len({cell.width for cell in samples}) == 15
    for cell in samples:
        w, h = cell.width/2, cell.height/2
        box = shapely.box(cell.lon-w, cell.lat-h, cell.lon+w, cell.lat+h)
        hits = tree.query(box)
        area = shapely.union_all([shapes[i].intersection(box) for i in hits]).area if len(hits) else 0
        expected = Region.MIXED
        if area == 0:
            expected = Region.OUTSIDE
        elif math.isclose(area, box.area, rel_tol=1e-12):
            expected = Region.INTERIOR
        assert index.lookup(cell, 150) is expected, cell


def test_source_identity_is_separate_from_synthetic_fixtures():
    doc = snapshot(shape(ring(0, 0, STEP, STEP)))
    data = si.build(doc, fixture=True)
    with pytest.raises(ValueError):
        si.build(doc)
    with pytest.raises(ValueError):
        si.SurfaceIndex(data)
    for source in ("other", None, si.SOURCE + "?terrain"):
        with pytest.raises(ValueError):
            si.build(dict(doc, source=source))
    with pytest.raises(ValueError):
        si.build(dict(doc, source=si.SOURCE, layer="terrain"))


def test_ordinary_reader_accepts_only_the_source_specific_format():
    # Simulate a normalized edition in memory to exercise the non-fixture path.
    doc = snapshot(shape(ring(0, 0, STEP, STEP)), source=si.SOURCE)
    data = si.build(doc)
    assert si.SurfaceIndex(data).lookup(Cell.at(0, 0), 100) is Region.INTERIOR
    with pytest.raises(ValueError):
        si.SurfaceIndex(data, fixture=True)
    with pytest.raises(ValueError):
        si.build(doc, fixture=True)


@pytest.mark.parametrize("change", [
    {"features": []}, {"layer": "terrain"}, {"crs": "EPSG:3857"}, {"as_of": 200},
    {"expires": True}, {"complete_bounds": [0, 0, -1, 1]},
    {"features": [shape(ring(-179, 0, 179, 1))]},
    {"features": [shape(ring(-180, -91, -179, 1))]},
    {"features": [shape([[0, 0], [0, 1], [1, 0], [1, 1], [0, 0]])]},
    {"features": [shape([[0, 0], [1, 1], [0, 1], [1, 0]])]},
])
def test_invalid_or_ambiguous_input_is_rejected(change):
    doc = snapshot(shape(ring(0, 0, STEP, STEP)), **change)
    with pytest.raises(ValueError):
        si.build(doc, fixture=True)


def test_reject_bad_archives_offsets_runs_and_excess_output(monkeypatch):
    data = si.build(snapshot(shape(ring(-180, -90, -90, -90+STEP)),
                             shape(ring(90, -90, 180, -90+STEP))), fixture=True)
    raw = gzip.decompress(data)
    assert len(raw) == si.START + 2*si.RUN.size
    for bad in (data[:-1], data + data, data + b"x", gzip.compress(raw[:-1]),
                data[:-6] + bytes([data[-6] ^ 1]) + data[-5:]):
        with pytest.raises(ValueError):
            si.SurfaceIndex(bad, fixture=True)
    for offset, fmt, value in [(si.HEADER.size, "<I", 1), (si.HEADER.size+4, "<I", 3),
                               (si.START+2, "<H", 4), (si.START+4, "<B", 0),
                               (si.START+si.RUN.size, "<H", 0)]:
        altered = bytearray(raw)
        struct.pack_into(fmt, altered, offset, value)
        with pytest.raises(ValueError):
            si.SurfaceIndex(gzip.compress(altered), fixture=True)
    from autoortho.photogrammetry import surface_index as reader
    monkeypatch.setattr(reader, "LIMIT", len(raw)-1)
    with pytest.raises(ValueError):
        si.SurfaceIndex(data, fixture=True)


def test_cli_validates_before_writing_and_preserves_prior_output(tmp_path, monkeypatch):
    source = tmp_path / "synthetic.geojson"
    out = tmp_path / "coverage.bin.gz"
    doc = snapshot(shape(ring(0, 0, STEP, STEP)))
    source.write_text(json.dumps(doc))
    monkeypatch.setattr(sys, "argv", ["surface_index", str(source), str(out)])
    with pytest.raises(SystemExit):
        si.main()
    assert not out.exists()
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--fixture"])
    si.main()
    previous = out.read_bytes()
    assert previous == si.build(doc, fixture=True)
    source.write_text(json.dumps(dict(doc, expires=300)))
    with pytest.raises(SystemExit):
        si.main()
    assert out.read_bytes() == previous


def test_packaged_hints_have_no_negative_cells_or_expiry(tmp_path, monkeypatch):
    from autoortho.photogrammetry import surface_index as reader
    t = STEP
    doc = snapshot(shape(ring(t, 0, 6*t, 5*t), ring(2*t, t, 4*t, 3*t)), source=si.SOURCE)
    doc.pop("expires")
    raw = si.build(doc, baseline=True)
    monkeypatch.setattr(reader, "__file__", str(tmp_path/"surface_index.py"))
    file = tmp_path/reader.BASE_NAME
    assert reader.SurfaceIndex.bundled() is None
    file.write_bytes(raw)
    grid = reader.SurfaceIndex.bundled()
    inside, hole = Cell.at(.5*t, 1.5*t), Cell.at(1.5*t, 2.5*t)
    assert grid.lookup(inside, 99) is Region.UNKNOWN
    assert grid.lookup(inside, 10**10) is Region.INTERIOR
    assert grid.lookup(hole, 10**10) is Region.UNKNOWN
    assert grid.lookup(Cell.at(0, -t), 10**10) is Region.UNKNOWN
    with pytest.raises(ValueError):
        reader.SurfaceIndex(raw)
    with pytest.raises(ValueError):
        reader.SurfaceIndex(raw, fixture=True)
    bad = bytearray(gzip.decompress(raw))
    bad[reader.START+4] = Region.OUTSIDE.value
    for damaged in [raw[:-1], raw+raw, gzip.compress(bad),
                    si.build(dict(doc, expires=200)), b""]:
        file.write_bytes(damaged)
        assert reader.SurfaceIndex.bundled() is None


@pytest.mark.parametrize("patch", [
    {"expires": 120}, {"complete_bounds": [-180, -90, 180, 90]},
    {"source": "synthetic"}, {"as_of": 0}, {"layer": "terrain"},
])
def test_baseline_cannot_be_mistaken_for_a_survey(patch):
    doc = snapshot(shape(ring(0, 0, STEP, STEP)), source=si.SOURCE)
    doc.pop("expires")
    with pytest.raises(ValueError):
        si.build(dict(doc, **patch), baseline=True)
