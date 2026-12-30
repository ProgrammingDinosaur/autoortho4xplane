"""Small synthetic lighting-index checks. No network, SDK or installed files."""
from collections import Counter
import json
import math
from types import SimpleNamespace
import zlib

import numpy as np
import pytest

from autoortho.photogrammetry import night_context as nc
from autoortho.photogrammetry.geo import axes, below, Cell, wrap
from tools.photogrammetry import build_night_context as build, night_experiment as lab, night_sources as src


ORIGIN = Cell.at(23., 15.)
SOURCE = b"x"*32


def layer(values, product="test", year=2025):
    return SimpleNamespace(product=product, year=year, sample=lambda c: values.get(c.ident))


def packed(cells=(ORIGIN,), *, layers=None, uses=None, **kwargs):
    if layers is None:
        layers = [layer({ORIGIN.ident: (0, 1)})]
    return build.pack(cells, layers, uses or {}, generation=1, source=SOURCE, **kwargs)


def shape(c=ORIGIN, i=9, h=257):
    return (round(c.lat*1.e7), round(c.lon*1.e7), 320, 160, 1234, h, 3, 230, i)


@pytest.mark.parametrize("curve", nc.CURVES)
def test_transfer_clips_after_valid_zero_and_is_monotone(curve):
    values = [build.normalise(x, curve) for x in (0, .01, 1, 5, 50, 125, 250, 1000)]
    assert values[0] == 0. and values[-2:] == [1., 1.]
    assert sorted(set(values)) == values[:-1]
    for invalid in (-1, math.inf, math.nan):
        with pytest.raises(ValueError):
            build.normalise(invalid, curve)


def test_known_black_missing_split_and_merged_do_not_interchange():
    ix = nc.Index(packed())
    assert ix.lookup(ORIGIN, .85).strength == 0.
    assert ix.lookup(ORIGIN, .85).confidence == 1.
    other = Cell(ORIGIN.row, ORIGIN.col+1)
    assert ix.lookup(other, .85).strength == .85
    assert ix.lookup(other, .85).confidence == 0.
    for child in below(ORIGIN.ident):
        for grandchild in below(child):
            assert ix.lookup(Cell.of(grandchild), .85).strength == 0.
    for level, children in ((15, 4), (14, 16)):
        merged = ix.lookup(ORIGIN.parent(level), .8)
        assert merged.strength == pytest.approx(.8*(children-1)/children)
        assert merged.confidence == 1./children and merged.reason == "aggregate"
        assert not merged.uses


def test_independent_radiance_uses_and_palette():
    ix = nc.Index(packed(uses={ORIGIN.ident: [shape()]}, palette={ORIGIN.ident: -.5}))
    off, a, b, c, d = [lab.sample(ix, arm, ORIGIN, .6) for arm in lab.ARMS]
    assert off == a
    assert a.strength == c.strength == .6 and b.strength == d.strength == 0.
    assert not a.uses and not b.uses and c.uses == d.uses
    assert c.uses[0][2:] == pytest.approx((32, 16, 12.34, 25.7, 3, 230/255, 9))
    assert not any(i.palette for i in (off, a, b, c, d))
    assert ix.lookup(ORIGIN, .6, colour=True).palette == pytest.approx(-.5, abs=.004)
    assert ix.lookup(ORIGIN.parent(15), .6, colour=True).palette == 0.
    with pytest.raises(ValueError):
        lab.sample(ix, "bad", ORIGIN, .6)


@pytest.mark.parametrize("latitude", [-72, -33, 1, 31, 70])
def test_antimeridian_building_halo_is_local_in_both_directions(latitude):
    here = Cell.at(latitude, 179.99999)
    other = Cell.at(latitude, -179.99999)
    a = (round(here.lat*1e7), 1799999900, *shape(here)[2:])
    b = (round(other.lat*1e7), -1799999900, *shape(other, 10)[2:])
    ix = nc.Index(packed((), layers=[], uses={here.ident: [a], other.ident: [b]}))
    for cell in (here, other):
        items = ix.lookup(cell, .5).uses
        assert [r[-1] for r in items] == [9, 10]
        assert max(abs(r[0]) for r in items) < cell.size[0]/2+2


def test_footprint_filter_batches_small_cells_without_copying_a_dense_neighbour():
    west = Cell(ORIGIN.row, ORIGIN.col-1)
    east = Cell(ORIGIN.row, ORIGIN.col+1)
    # Dense but outside the reach of our walls. Only the near eastern
    # building overlaps this cell, with its centre in a different list.
    edge = round((ORIGIN.lon+ORIGIN.width*.5)*1.e7)+1
    uses = {west.ident: [shape(west, i+100) for i in range(nc.GROUP_SIZE+1)],
            ORIGIN.ident: [shape()], east.ident: [(shape(east)[0], edge, *shape(east, 4)[2:])]}
    ix = nc.Index(packed(uses=uses))
    dense, batch = ix._halo(ORIGIN.row, ORIGIN.row, ORIGIN.lon, ORIGIN.width)
    assert np.shares_memory(dense, ix._block(nc.address(west)[0])[2])
    assert len(batch) == 2
    assert [hint[-1] for hint in ix.lookup(ORIGIN, .5).uses] == [4, 9]


def test_candidate_limit_and_conflicting_ids_span_all_neighbour_batches(monkeypatch):
    monkeypatch.setattr(nc, "GROUP_SIZE", 1)
    east = Cell(ORIGIN.row, ORIGIN.col+1)
    edge = round((ORIGIN.lon+ORIGIN.width*.5)*1.e7)+1
    for count, reason in ((1, "ambiguous identity"), (nc.MAX_CANDIDATES, "crowded")):
        uses = {ORIGIN.ident: [shape(i=i+1) for i in range(count)],
                east.ident: [(shape(east)[0], edge, *shape(east, 1)[2:])]}
        result = nc.Index(packed(uses=uses)).lookup(ORIGIN, .5)
        assert not result.uses and result.reason == reason


def test_hints_abstain_in_ambiguous_or_overpopulated_blocks():
    for records, reason in (([shape(), shape()], "ambiguous identity"),
                            ([shape(i=i+1) for i in range(nc.MAX_CANDIDATES+1)], "crowded")):
        hints = nc.Index(packed(uses={ORIGIN.ident: records})).lookup(ORIGIN, .8)
        assert not hints.uses and hints.reason == reason
        assert hints.strength == 0.  # Independent good light data retained.


def test_full_candidate_batch_preserves_storage_units_and_exact_ids():
    from autoortho.photogrammetry import night
    # Distinct dimensions, scores, orientations and large unsorted IDs make
    # a column swap or an early float32 conversion visible to this test.
    lat, lon, *_ = shape()
    records = [(lat+i*15, lon-i*10, 20+i, 2000-i, 17999-i, 11000-i,
                1+i%10, 255-i, 0xffffff-i) for i in range(nc.MAX_CANDIDATES)]
    context = nc.Index(packed(uses={ORIGIN.ident: records})).lookup(ORIGIN, .3)
    east, north = axes(ORIGIN.lat)
    expected = tuple((wrap(x*1.e-7-ORIGIN.lon)*east, (ORIGIN.lat-z*1.e-7)*north,
                      w*.1, d*.1, angle*.01, h*.1, k, score/255., ident)
                     for z, x, w, d, angle, h, k, score, ident in reversed(records))
    assert context.uses == expected
    assert all(type(row[6]) is type(row[8]) is int for row in context.uses)
    assert night._use_rows(context.uses).tobytes() == np.array(expected, dtype="f4").tobytes()


def test_generation_is_deterministic_and_does_not_leak_into_next_one():
    uses = {ORIGIN.ident: [shape(), shape(i=8)]}
    data = packed(uses=uses)
    assert data == packed(uses={ORIGIN.ident: uses[ORIGIN.ident][::-1]})
    old, new = nc.Index(data), nc.Index(packed(layers=[layer({ORIGIN.ident: (250, 1)})]))
    assert old.verify() == 2 and new.verify() == 0
    for _ in range(2):
        assert old.lookup(ORIGIN, .2).strength == 0
        assert new.lookup(ORIGIN, .2).strength == 1


@pytest.mark.parametrize("fault", ["magic", "header", "offset", "short", "extra"])
def test_header_and_directory_damage_refused(fault):
    data = bytearray(packed())
    if fault == "short":
        data.pop()
    elif fault == "extra":
        data.extend(b"x")
    else:
        data[{"magic": 0, "header": 8, "offset": nc.HEADER.size+nc.CHECK.size+4}[fault]] ^= 1
    with pytest.raises(ValueError):
        nc.Index(bytes(data))


def test_bad_payload_fails_publication_but_does_not_invent_lights():
    data = bytearray(packed(uses={ORIGIN.ident: [shape()]}))
    data[-1] ^= 1
    ix = nc.Index(bytes(data))
    with pytest.raises(ValueError, match="Damaged"):
        ix.verify()
    result = ix.lookup(ORIGIN, .41)
    assert result.reason == "corrupt light block"
    assert not result.uses and result.strength == .41
    with pytest.raises(ValueError, match="Misplaced"):
        packed(uses={ORIGIN.ident: [shape(Cell.at(-31, -161))]})


def test_rejects_oversized_or_trailing_deflate_without_expanding_unbounded_data():
    for raw, suffix in ((bytes(nc.MAX_RAW+1), b""), (bytes(nc.PREFIX), b"trailing")):
        blob = zlib.compress(raw)+suffix
        with pytest.raises(ValueError):
            nc._read(blob, (0, len(blob), zlib.crc32(raw)))


def test_transfer_and_product_policy():
    values = {ORIGIN.ident: (125, .6)}
    sheets = [layer(values, product="WorldPop/VNL-FVF")]*2
    assert build._sample(ORIGIN, sheets) == (125., .6)
    for l in (layer(values, year=2024), layer(values, product="other")):
        with pytest.raises(ValueError, match="one product"):
            packed(layers=[layer(values), l])
    with pytest.raises(ValueError):
        packed(layers=[])
    with pytest.raises(ValueError):
        packed(palette={ORIGIN.ident: math.nan})
    with pytest.raises(ValueError):
        packed(uses={ORIGIN.ident: [shape(i=0)]})


def test_csv_models_expand_and_deduplicate(tmp_path):
    p = tmp_path/"cells.csv"
    keys = [ORIGIN.ident, *below(ORIGIN.ident), ORIGIN.parent(14).ident]
    p.write_text("grid\n"+"".join(f"{k:x}\n" for k in keys))
    cells = build.targets([p])
    assert len(cells) == 16 and ORIGIN in cells
    for bad in ("-1", "7ffffffffffff", "50000000000", "80000000", "ff00000000"):
        p.write_text(f"grid\n{bad}\n")
        with pytest.raises(ValueError):
            build.targets([p])


def building(label="office", ident="oa", lon=ORIGIN.lon):
    east, north = axes(ORIGIN.lat)
    ring = [(wrap(lon+x/east), ORIGIN.lat-z/north)
            for x, z in ((-16, -8), (16, -8), (16, 8), (-16, 8), (-16, -8))]
    return {"type": "Feature", "id": ident, "properties": {"class": label, "height": 26},
            "geometry": {"type": "Polygon", "coordinates": [ring]}}


def collection(path, features):
    path.write_text(json.dumps(dict(type="FeatureCollection", features=features)))
    return path


def test_simple_footprints_are_conservative_and_ids_fail_closed(tmp_path):
    pytest.importorskip("shapely")
    good = building()
    courtyard = building()
    courtyard["geometry"]["coordinates"] *= 2
    below_ground = building("hotel")
    below_ground["properties"]["is_underground"] = True
    invalid = building()
    invalid["geometry"]["coordinates"][0].pop()
    for rejected in (courtyard, below_ground, invalid, building("commercial"), building("place_of_worship")):
        assert src.footprint(rejected) is None
    counts = Counter()
    source = collection(tmp_path/"mix.json", [good, good, building("hotel"),
                                               building("hotel", "ob"), invalid, None])
    use = src.buildings([source], counts)
    assert counts["conflicting_ids"] == 1 and counts["features"] == 6
    assert len(use[ORIGIN.ident]) == 1 and use[ORIGIN.ident][0][6] == 4
    assert src.footprint(building(lon=179.99999))[2:4] == (320, 160)


def test_manifest_is_pinned_and_geometry_only_data_works(tmp_path):
    pytest.importorskip("shapely")
    source = collection(tmp_path/"sample.geojson", [building()])
    args = SimpleNamespace(generation=3, raster=[], cells=[], buildings=[source], credit=["Synthetic"],
                           palette=None, bundled_selection=False, curve="log", scale=.7,
                           upper=250, out=tmp_path/"index")
    report = build.build(args)
    assert report["metrics"]["encoded_buildings"] == 1
    assert report["metrics"].get("valid", 0) == 0
    ix, _ = lab.verified(args.out)
    assert ix.lookup(ORIGIN, .49).strength == .49
    assert ix.lookup(ORIGIN, .49).uses[0][-3] == 3
    with pytest.raises(ValueError, match="unused"):
        build.build(args)
    for name, value in (("inputs", []), ("generation", 5), ("sha256", "bogus"), ("scale", 1.4),
                        ("attribution", [""])):
        (args.out/"manifest.json").write_text(json.dumps(dict(report, **{name: value})))
        with pytest.raises(ValueError, match="manifest"):
            lab.verified(args.out)


@pytest.mark.parametrize("lat", [80., -65., .5])
def test_area_overlap_conserves_the_cell_at_a_tile_seam(lat):
    cell = Cell.at(lat, 10.)
    args = (cell.lat+.5, 1/240, 1/240, 240, 240)
    left = src._window(cell, cell.lon-1, *args)[1]
    right = src._window(cell, cell.lon, *args)[1]
    assert left.sum() == pytest.approx(.5)
    assert right.sum() == pytest.approx(.5)
    assert src._window(cell, cell.lon-2, *args) is None


def test_worldpop_missing_and_zero_are_separate(tmp_path):
    rio = pytest.importorskip("rasterio")
    p = tmp_path/"xyz_viirs_fvf_2023_100m_v1.tif"
    dim = 32
    transform = rio.transform.from_origin(ORIGIN.lon-16/1200, ORIGIN.lat+16/1200, 1/1200, 1/1200)
    for value in (-9999, 0, 52):
        with rio.open(p, "w", driver="GTiff", width=dim, height=dim, count=1,
                      dtype="float32", crs="EPSG:4326", nodata=-9999, transform=transform) as f:
            f.write(np.full((1, dim, dim), value, dtype="f4"))
        raster = src.annual(p)
        try:
            result = raster.sample(ORIGIN)
            if value < 0:
                assert result is None
            else:
                assert result == pytest.approx((value, .6))
        finally:
            raster.close()


def test_nasa_collection_two_quality_flags_and_scaling(tmp_path):
    h5 = pytest.importorskip("h5py")
    name = tmp_path/"VNP46A4.A2025001.h19v06.002.2026001000000.h5"
    keys = [src.BlackMarble.MAIN+s for s in ("", "_Quality", "_Num", "_Std")] + ["Land_Water_Mask"]
    # Virtual fill values, no large raster allocation. ORIGIN lies in E10–20, N20–30.
    def write(values, scale=1.):
        with h5.File(name, "w") as f:
            g = f.create_group("HDFEOS/GRIDS/VIIRS_Grid_DNB/Data Fields")
            for key, dtype, val in zip(keys, ("f4", "u1", "u2", "f4", "u1"), values):
                g.create_dataset(key, (2400, 2400), dtype=dtype, fillvalue=val)
            g[keys[0]].attrs["scale_factor"] = scale

    for values in ((0., 0, 40, 0., 1), (18., 0, 40, 0., 0), (30., 1, 40, 0., 1),
                   (30., 0, 3, 0., 1), (30., 0, 40, 0., 2), (-999.9, 0, 40, 0., 1),
                   (30., 0, 65535, 0., 1), (30., 0, 40, -999., 1)):
        write(values)
        tile = src.annual(name)
        try:
            result = tile.sample(ORIGIN)
            if values[0] in (0., 18.):
                assert result == pytest.approx((values[0], 1.))
            else:
                assert result is None
        finally:
            tile.close()
    write(values, .1)
    with pytest.raises(ValueError, match="scaling"):
        src.annual(name)
