"""Local and shared placement indexes never grant building removals."""
from dataclasses import replace
import os
import struct

import numpy as np
import pytest

from autoortho.photogrammetry import building_dsf as dsf, building_pack as pack
from autoortho.photogrammetry import building_regions as regions
from autoortho.photogrammetry import placement_index as pi, index_cache as cache
from autoortho.photogrammetry.install import SetupError
from autoortho.tests.test_photogrammetry_exclusions import (
    CELL, TILE, layer, lots, make_dsf, native, xp,
)

AT = CELL.lat, CELL.lon
BOUNDS = (-99.2, 19.4, -99., 19.5)
LAYER = pi.Layer(TILE, "xworld", b"a"*32)


def check():
    pass


def profile(root):
    return pack.Plan("", (TILE,), tuple((TILE, p, role, pack._stamp(p)) for p, role in
                                         ((layer(root), "xworld"), (native(root), "native"))), ())


def scan(root, index=None, **kw):
    return regions.inventory(profile(root), AT, (CELL,), 4800, check, index=index, **kw)


def instant(root):
    db = cache.InventoryCache(root)
    db.enqueue = lambda job: job.save(db.private, check)
    return db


def test_lossless_mixed_rows_and_veto_vertices():
    rows = [*lots(), dsf.Placement("", ((-99.15, 19.41), (-99.3, 19.51))),
            dsf.Placement("fac", ((-99.1, 19.44), (-99.1, 19.42), (-99.09, 19.44))),
            dsf.Placement("", ((-99.14, 19.42),), (0, 0), 117.5)]
    data = pi.encode(LAYER, BOUNDS, rows)
    assert data == pi.encode(LAYER, BOUNDS, rows)
    assert pi.decode(LAYER, BOUNDS, data, check) == rows
    assert pi.decode(LAYER, (-99.16, 19.4, -99.15, 19.41), data, check) == [rows[-3]]
    assert pi.decode(LAYER, BOUNDS, pi.encode(LAYER, BOUNDS, []), check) == []


def test_cache_inventory_and_terrain_match_current_scan_byte_for_byte(xp, tmp_path, monkeypatch):
    db = instant(tmp_path)
    first = scan(xp)
    cold = scan(xp, db)
    assert db.decoded == 2 and db.reused == 0
    monkeypatch.setattr(dsf, "placements", lambda *a, **kw: pytest.fail("unexpected cold scan"))
    warm = scan(xp, db)
    assert db.reused == 2 and db.decoded == 0
    assert first.rows == cold.rows == warm.rows and first.by_cell == cold.by_cell == warm.by_cell
    assert np.array_equal(first.grids[TILE][0], warm.grids[TILE][0])
    assert regions.terrain(CELL, warm.grids) == regions.terrain(CELL, first.grids)
    def output(inventory):
        return dsf.overlay(TILE, regions.regions(inventory.rows, range(len(first.rows)), AT, check))
    assert output(first) == output(warm) != dsf.overlay(TILE, ())


def test_same_size_and_time_is_not_proof_of_content(xp, tmp_path):
    db = instant(tmp_path)
    first = scan(xp, db)
    path = layer(xp)
    s = path.stat()
    path.write_bytes(make_dsf(lots(.12)))
    os.utime(path, ns=(s.st_atime_ns, s.st_mtime_ns))
    assert path.stat().st_size == s.st_size
    second = scan(xp, db)
    assert db.reused == 1 and db.decoded == 1
    assert first.rows != second.rows and second.rows == scan(xp).rows


def test_damaged_file_is_a_miss_and_an_unsupported_source_is_still_a_veto(xp, tmp_path):
    db = instant(tmp_path)
    first = scan(xp, db)
    for entry in db.private.path.iterdir():
        entry.write_bytes(b"bad")
    assert scan(xp, db).rows == first.rows
    assert db.reused == 0
    layer(xp).write_bytes(make_dsf(lots(), commands=b"\xff"))
    with pytest.raises(ValueError):
        scan(xp, db)


def test_disk_pressure_never_prevents_the_uncached_check(xp, tmp_path, monkeypatch):
    db = instant(tmp_path)
    monkeypatch.setattr(cache, "FLOOR", 1 << 60)
    assert scan(xp, db).rows == scan(xp).rows
    assert db.decoded == 2 and not list(db.private.path.glob("*.bin"))


def test_remote_tables_cannot_override_elevation_or_unknown_layers(xp, tmp_path):
    remote_hits = []
    def remote(key, bounds):
        remote_hits.append(key.role)
        p = layer(xp) if key.role == "xworld" else native(xp)
        rows = dsf.placements(p, TILE, key.role, bounds)
        encoded = pi.encode(key, bounds, rows)
        return encoded, pi.templates(encoded, rows)
    db = cache.InventoryCache(tmp_path, remote=remote)
    classic = scan(xp)
    current = scan(xp, db)
    assert current.rows == classic.rows
    assert current.grids[TILE][0][0, 0] == 15
    assert db.shared == db.decoded == db.templates == 1
    parked = scan(xp, db, terrain_needed=False)
    assert db.shared == 2 and parked.rows == classic.rows and not parked.grids
    assert regions.regions(parked.rows, range(len(parked.rows)), AT, check) == regions.regions(
        classic.rows, range(len(classic.rows)), AT, check)
    assert remote_hits == ["xworld", "native"]*2


def test_templates_never_authorize_a_conflict_or_hide_unsupported_buildings():
    rows = lots()[:5]
    raw = pi.encode(LAYER, BOUNDS, rows)
    required = pi.templates(raw, rows)
    packed = pi.decode(LAYER, BOUNDS, raw, check, required)
    assert packed == rows and all(p.template == 1 for p in packed)
    assert not regions.regions(packed, (0, 1), AT, check)
    other = [dsf.Placement("", p.points) for p in packed[:3]]
    assert not regions.regions(packed+other, range(5), AT, check)
    raw2 = pi.encode(LAYER, BOUNDS, rows+other)
    mask = pi.templates(raw2, rows+other)
    limited = pi.decode(LAYER, BOUNDS, raw2, check, mask)
    assert all(p.template == 0 for p in limited[:3])
    with pytest.raises(ValueError):
        pi.decode(LAYER, BOUNDS, raw, check, mask)


def test_bad_extent_role_hash_corner_and_record_kinds_fail_closed():
    raw = pi.encode(LAYER, BOUNDS, lots()[:3])
    for key in (replace(LAYER, tile=(19, -99)), replace(LAYER, role="native"),
                replace(LAYER, digest=b"b"*32)):
        with pytest.raises(ValueError):
            pi.decode(key, BOUNDS, raw, check)
    with pytest.raises(ValueError):
        pi.decode(LAYER, (-99.2, 19., -99., 19.5), raw, check)
    start = pi.IDENTITY.size + pi.WINDOW.size
    for bad in (b"x", raw[:-1], raw+b"x", raw[:start]+b"\xff"+raw[start+1:]):
        with pytest.raises(ValueError):
            pi.decode(LAYER, BOUNDS, bad, check)
    with pytest.raises(ValueError):
        pi.decode(LAYER, BOUNDS, raw, check, pi.templates(raw, lots()[:3])[:-4]+struct.pack("<I", 2))


def test_cancellation_and_layer_edits_propagate(xp, tmp_path):
    plan = profile(xp)
    layer(xp).write_bytes(b"changed")
    with pytest.raises(SetupError):
        regions.inventory(plan, AT, (CELL,), 4800, check, index=instant(tmp_path))
    def cancel():
        raise InterruptedError
    with pytest.raises(InterruptedError):
        pi.encode(LAYER, BOUNDS, lots()[:1], cancel)


def test_capacity_prunes_only_cache_members(tmp_path):
    files = cache.Blocks(tmp_path/"blocks", 8)
    files.put("a"*64, b"a"*8, check)
    mine = files.path/"readme.txt"
    mine.write_bytes(b"keep")
    files.put("b"*64, b"b"*4, check)
    assert files.get("a"*64, 10) is None
    assert files.get("b"*64, 10) == b"b"*4
    assert mine.read_bytes() == b"keep"
    with pytest.raises(ValueError):
        files.get("../secret", 20)
