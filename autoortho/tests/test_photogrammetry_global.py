"""Portable, offline checks for flight changes across old assets and new views."""
from contextlib import closing
from dataclasses import replace
import math
from types import SimpleNamespace as NS

import numpy as np
import pytest
import shapely

from autoortho.photogrammetry import builder, building_dsf, building_regions, detail, geo, planner, scenery
from autoortho.photogrammetry.options import MiB, Options
from autoortho.photogrammetry.protocol import State
from autoortho.photogrammetry.store import Store
from autoortho.tests.test_photogrammetry_planner import V
from autoortho.tests.test_photogrammetry_refinement import District, build_one


def test_revision_change_keeps_active_mesh_until_a_verified_replacement(tmp_path, monkeypatch):
    # Generate a real, textured, refined cell under the previous terrain policy.
    # District supplies only generated packets. No transport is required.
    with monkeypatch.context() as m:
        m.setattr(builder, "CONVERSION_VERSION", 7)
        old, hashes = build_one(tmp_path, District())
    key, asset = old.row.key, old.row.asset
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {key: asset}, {}, {}))
        assert store.verify(asset) and store.records[asset].version == 7
        gate = NS(clear=lambda *a, **kw: True)
        with closing(builder.Builder(tmp_path, (), store, gate)) as b:
            b._check = lambda *resources: None
            b._airports = lambda epoch: NS(mask=lambda cell: None)
            cached = replace(old.job, cached=asset, cache_only=True)
            with pytest.raises(builder.CacheMiss):
                b._build(cached, builder.Outcome(cached))
            assert b.transport is None and store.verify(asset)
            assert asset in store.pins() and asset not in store.retired
            b.source = District()
            job = replace(cached, cache_only=False)
            fresh = builder.Outcome(job)
            b._build(job, fresh)
            assert not fresh.reused and fresh.row.asset != asset
            assert fresh.row.key == key and fresh.row.level == old.row.level
            assert fresh.row.triangles == old.row.triangles
            record = store.records[fresh.row.asset]
            assert record.version == builder.CONVERSION_VERSION
            assert (record.obj_hash, record.dds_hash) == hashes  # Unchanged flat terrain.
            assert store.verify(asset) and store.verify(fresh.row.asset)
            assert {asset, fresh.row.asset} <= store.pins()
            again = replace(cached, cached=fresh.row.asset)
            before = b.source.fetched.copy()
            reuse = builder.Outcome(again)
            b._build(again, reuse)
            assert reuse.reused and reuse.row == fresh.row
            assert b.source.fetched == before and b.transport is None


# Synthetic cameras include both hemispheres, high latitudes, the equator
# and both directions over the date line. None require stored city data.
LOCATIONS = ((0.02, 179.99, 270), (-.03, -179.99, 90), (72.2, 27.1, 133),
             (-45.4, 171.6, 9), (52.1, -1.2, 212), (-25.3, -50.1, 303),
             (-1.4, 31.6, 115), (36.7, 127.1, 186))


def sight(lat, lon, bearing, height, *, agl=185., metres=5600.):
    east, north = geo.axes(lat)
    angle = math.radians(bearing)
    y = lat - metres*math.cos(angle)/north
    x = geo.wrap(lon - metres*math.sin(angle)/east)
    return replace(V, lat=y, lon=x, aircraft_lat=y, aircraft_lon=x, agl=agl, altitude=agl,
                   aircraft_agl=agl, aircraft_alt=agl, speed=0., heading=bearing, roll=0.,
                   pitch=-math.degrees(math.atan2(agl-height, metres)), fov=4.4, width=2560, height=1440)


@pytest.mark.parametrize("lat,lon,bearing", LOCATIONS)
@pytest.mark.parametrize("height", (0., 15.))
def test_centered_zoom_selects_the_aimed_area_within_the_same_limit(lat, lon, bearing, height):
    view = sight(lat, lon, bearing, height)
    cell = geo.Cell.at(lat, lon)
    options = Options(enabled=True, quality="custom", max_level=22)
    picks = planner.select(view, options)
    focus = [p for p in picks if p.magnification > 1]
    assert 1 <= len(focus) <= 4
    assert all(options.near_m < p.distance <= options.far_m for p in focus)
    assert any(p.cell == cell and p.level == 18 and p.texture == 2048 for p in focus)
    assert picks == planner.select(view, options)
    assert not any(p.cell == cell for p in planner.select(view, replace(options, far_m=4000)))
    assert all(p.magnification == 1 for p in planner.select(replace(view, speed=35), options))
    assert all(p.level == 16 for p in planner.select(view, replace(options, max_level=16)))
    assert all(p.magnification == 1 for p in planner.select(replace(view, fov=60), options))
    for budget in (0, 64*MiB, 512*MiB):
        plan = detail.split(view, picks, options, {}, {cell.ident}, set(), set(), {}, budget)
        assert plan.bytes <= budget
        if not budget:
            assert not plan.children
        else:
            assert set(plan.children[cell.ident]) == set(geo.below(cell.ident))
            assert plan.sharp and plan.sharp <= plan.parts.keys()


@pytest.mark.parametrize("lat,lon,bearing", LOCATIONS)
def test_global_facade_evidence_is_local_and_never_crosses_a_protected_lot(lat, lon, bearing):
    cell = geo.Cell.at(lat, lon)
    a = math.radians(bearing)
    cs, sn = math.cos(a), math.sin(a)
    shape = np.array([(-18, -13), (-18, 13), (18, 13), (18, -13)])
    xy = shape @ np.array([[cs, sn], [-sn, cs]])
    corners = tuple(cell.offset(x, z)[::-1] for x, z in xy)
    actual = building_dsf.Placement("fac", corners, block=True)
    elsewhere = replace(actual, points=tuple(cell.offset(x+95, z)[::-1] for x, z in xy))
    vertices = np.array([(x, h, z) for h in (13., 0.) for x, z in xy])
    tris = vertices[[[0, 1, 2], [2, 3, 0], [0, 4, 1], [1, 5, 2], [2, 6, 3], [3, 7, 0]]]

    def found(parts, water=0, mask=None):
        ground = scenery.Terrain((1650.,)*225, water)
        candidates = [(0, actual), (1, elsewhere), (2, replace(actual, block=False))]
        return building_regions._blocks(cell, [parts], ground, candidates,
                                        NS(mask=lambda _: mask), lambda: None)

    assert found(tris) == [0]
    assert not found(tris[:2]) and not found(tris[2:])
    assert not found(tris, water=(1 << 225)-1)
    assert not found(tris, mask=shapely.box(-2., -2., 2., 2.))
    assert found(tris, mask=shapely.box(70., -40., 125., 40.)) == [0]
    row = replace(actual, points=tuple(cell.offset(x, z+cell.size[1]/2)[::-1] for x, z in xy))
    owners = building_regions._block_cells(row)
    assert len(owners) == 2
    evidence = {}
    for i, parent in enumerate(sorted(owners, key=lambda c: c.ident)):
        assert not list(building_regions._backing([row], evidence))
        evidence[parent.ident] = bytes([i+1])*16, [0]
    assert set(dict(building_regions._backing([row], evidence))[0]) == set(evidence)


@pytest.mark.parametrize("lat,lon,bearing", LOCATIONS)
def test_zoom_past_a_tall_facade_does_not_evict_prominent_blocks(lat, lon, bearing):
    view = replace(sight(lat, lon, bearing, 60., agl=169., metres=4900.), fov=7.)
    # A shallow ray can place both intersections several cells behind
    # the main building. Reproduce this ranking independent of city data.
    angle = math.radians(bearing)
    slope = math.tan(math.radians(-view.pitch))
    east, north = geo.axes(view.lat)

    def key(h):
        distance = (view.agl-h)/slope
        return geo.Cell.at(view.lat+math.cos(angle)*distance/north,
                           view.lon+math.sin(angle)*distance/east).ident

    keys = [key(h) for h in (90., 72., 55., 37., detail.FACADE_HEIGHT, 0.)]
    assert len(set(keys)) == len(keys)
    ranked = np.arange(len(keys))
    assert list(planner._lens_focus(view, 12000., keys, ranked,
                                    [1., .9, .8, .6, .25, .1])) == [0, 1, 2, 3]
    # At the same angle a close tie can still favour the sightline.
    assert list(planner._lens_focus(view, 12000., keys, ranked,
                                    [1., .9, .8, .6, .57, .56])) == [0, 1, 4, 5]
