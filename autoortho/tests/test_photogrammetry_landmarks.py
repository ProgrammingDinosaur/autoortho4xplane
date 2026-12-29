"""Stock landmark placements, offline. All DSFs in this file are stand-ins."""
import hashlib
from types import SimpleNamespace as NS

import numpy as np
import pytest
import shapely

from autoortho.photogrammetry import builder, building_dsf, landmark_data, scenery
from autoortho.photogrammetry.geo import Cell, axes

HEAD = b"I\r\n1000 Version\r\nSCENERY\r\n\r\nSCENERY_PACK *GLOBAL_AIRPORTS*\r\n"
LONDON = 51, -1
PARIS = 48, 2
BRIDGE = 51.505496586, -.075345712
EIFFEL = 48.858267529, 2.294475280


def install_pack(root, tile, patch):
    city, _, items = landmark_data.TILES[tile]
    name = "Custom Scenery/X-Plane Landmarks - "+city
    path = root/name/building_dsf.relative(tile)
    path.parent.mkdir(parents=True, exist_ok=True)
    sample = b"fixture"
    path.write_bytes(sample)
    patch.setitem(landmark_data.TILES, tile, (city, hashlib.sha256(sample).hexdigest(), items))
    for _, _, obj, _, _ in items:
        if obj.startswith("objects/"):
            (root/name/obj).parent.mkdir(exist_ok=True)
            (root/name/obj).touch()
    ini = root/"Custom Scenery"/"scenery_packs.ini"
    entry = f"SCENERY_PACK {name}/\r\n".encode()
    if not ini.exists():
        ini.write_bytes(HEAD)
    if entry not in ini.read_bytes():
        ini.write_bytes(ini.read_bytes()+entry)
    return ini, root/name, path


def local(cell, at):
    east, north = axes(cell.lat)
    return (at[1]-cell.lon)*east, (cell.lat-at[0])*north


def context(root, at, airport=None):
    # Exercise the real preparation path without starting conversion workers.
    b = builder.Builder.__new__(builder.Builder)
    b.xplane, b.mounts, b.index_epoch = root, (), 0
    b.converter, b.lanes, b.synthetic = None, (), True
    b.airports = NS(current=lambda paths: True, mask=lambda cell: airport)
    b._check = lambda *args: None
    apt = root/"Global Scenery"/"Global Airports"/"Earth nav data"/"apt.dat"
    apt.parent.mkdir(parents=True, exist_ok=True)
    apt.touch()
    job = NS(pick=NS(cell=Cell.at(*at)), epoch=1, terrain=scenery.Terrain((0.,)*9), level=16, whole=False)
    return b.prepare_context(job)


def test_tower_bridge_removes_the_scan_and_keeps_the_neighbour(tmp_path, monkeypatch):
    ini, _, _ = install_pack(tmp_path, LONDON, monkeypatch)
    cell = Cell.at(*BRIDGE)
    x, z = local(cell, BRIDGE)
    _, revision, mask = context(tmp_path, BRIDGE)
    assert mask is not None and shapely.contains_xy(mask, x, z)
    # Two raised surfaces, one on the bridge and one across the road.
    tri = np.array([[x, 8, z], [x+2, 8, z+2], [x+2, 8, z]])
    xyz = np.vstack((tri, tri+[-80, 0, 0]))
    piece = scenery.Piece(xyz, np.zeros((6, 2)), np.arange(6).reshape(2, 3), b"", level=18)
    parts, _, _, removed, _ = scenery.fit(cell, [piece], scenery.Terrain((0.,)*9), mask, synthetic=True)
    assert removed == 1 and np.allclose(parts[0].xyz, xyz[3:])
    ini.write_bytes(HEAD)
    _, changed, again = context(tmp_path, BRIDGE)
    assert changed != revision and again is None


def test_inventory_includes_every_stock_pack_and_valid_outline():
    from autoortho.photogrammetry.surface_index import SurfaceIndex, Region
    tiles = landmark_data.TILES
    assert len(tiles) == 19 and len({city for city, _, _ in tiles.values()}) == 16
    grid = SurfaceIndex.bundled()
    if grid is None:
        pytest.skip("Needs the coverage map")
    counts = dict.fromkeys(Region, 0)
    objects = set()
    for (south, west), (_, digest, entries) in tiles.items():
        assert len(bytes.fromhex(digest)) == 32
        for a, b, resource, action, parts in entries:
            assert south <= a < south+1 and west <= b < west+1
            assert action in {"cut", "keep", "eiffel"}
            assert resource.startswith(("objects/", "lib/")) and ".." not in resource
            objects.add(resource)
            counts[grid.lookup(Cell.at(a, b), grid.as_of)] += 1
            if action == "cut":
                assert parts
            if "Bridge" in resource or "Hangar" in resource or "hangars/" in resource:
                assert action != "photo"
            for rings in parts:
                local_rings = [np.asarray(r).reshape(-1, 2) for r in rings]
                poly = shapely.Polygon(local_rings[0], local_rings[1:])
                assert poly.is_valid and 0 < poly.area < 310000, resource
    assert len(objects) == 156
    assert (counts[Region.INTERIOR], counts[Region.MIXED], counts[Region.UNKNOWN]) == (860, 15, 4)


@pytest.mark.parametrize("missing", ["disabled", "object", "dsf", "moved", "different", "absent"])
def test_no_cut_for_an_unverified_or_inactive_landmark(tmp_path, monkeypatch, missing):
    ini, pack, path = install_pack(tmp_path, LONDON, monkeypatch)
    raw = ini.read_bytes()
    if missing == "disabled":
        ini.write_bytes(raw.replace(b"SCENERY_PACK Custom", b"SCENERY_PACK_DISABLED Custom"))
    elif missing == "object":
        (pack/"objects"/"Tower Bridge.obj").unlink()
    elif missing == "dsf":
        path.unlink()
    elif missing == "moved":
        pack.rename(pack.with_name(pack.name+" archive"))
    elif missing == "different":
        path.write_bytes(b"changed placements")
    elif missing == "absent":
        ini.write_bytes(HEAD)
    assert context(tmp_path, BRIDGE)[2] is None


def test_paris_defers_both_tower_and_beacon_only(tmp_path, monkeypatch):
    install_pack(tmp_path, PARIS, monkeypatch)
    # The pilot compared both and chose X-Plane's tower.
    assert landmark_data.EIFFEL == "cut"
    monkeypatch.setattr(landmark_data, "EIFFEL", "both")
    _, current, unchanged = context(tmp_path, EIFFEL)
    x, z = local(Cell.at(*EIFFEL), EIFFEL)
    # The Trocadero reaches this cell too. Nothing may touch the tower.
    tower = shapely.box(x-100, z-100, x+100, z+100)
    assert unchanged.disjoint(tower)
    assert context(tmp_path, (48.852995537, 2.349945640))[2] is not None
    monkeypatch.setattr(landmark_data, "EIFFEL", "cut")
    _, other, mask = context(tmp_path, EIFFEL)
    assert other != current and shapely.contains_xy(mask, x, z)
    assert shapely.contains_xy(mask, x+78, z) and not shapely.contains_xy(mask, x+80, z+80)
    monkeypatch.setattr(landmark_data, "EIFFEL", "photo")
    _, scan, mask = context(tmp_path, EIFFEL)
    assert scan == current and mask.equals(unchanged) and mask.disjoint(tower)


def test_masks_follow_model_offsets_and_keep_airport_protection(tmp_path, monkeypatch):
    from autoortho.photogrammetry import landmarks

    _, pack, _ = install_pack(tmp_path, (40, -75), monkeypatch)
    # The statue is over 100 m away from its placement origin. Isolate its own outline.
    (pack/"objects"/"Liberty_Island.obj").unlink()
    index = landmarks.Index(tmp_path)
    at = 40.690043488, -74.045212959
    cell = Cell.at(*at)
    x, z = local(cell, at)
    airport = shapely.box(x-80, z-80, x-65, z-65)
    mask = index.protect(cell, airport)
    assert mask.covers(airport) and not shapely.intersects_xy(mask, x, z)
    assert shapely.contains_xy(mask, x+62, z+94)
    assert index.protect(Cell.at(19.435, -99.085), airport) is airport


def test_long_bridge_is_protected_across_boundaries_without_cutting_the_bay(tmp_path, monkeypatch):
    from autoortho.photogrammetry import landmarks

    install_pack(tmp_path, (37, -123), monkeypatch)
    index = landmarks.Index(tmp_path)
    # The offshore span of Golden Gate runs almost north to south, in several cells.
    a, b = 37.819665541, -122.478547723
    east, north = axes(a)
    cells = set()
    for south in range(-1000, 1001, 25):
        at = a-south/north, b+.094*south/east
        c = Cell.at(*at)
        cells.add(c)
        for cell in (c.parent(14), c.parent(15), c):
            x, z = local(cell, at)
            mask = index.protect(cell, None)
            assert shapely.contains_xy(mask, x, z)
            assert not shapely.intersects_xy(mask, x+150, z)
        # Check the finest split, too.
        for level in range(17, 21):
            side = 1 << (level-16)
            row = int((at[0]+90)/c.height*side)
            col = int((at[1]+180)/c.width*side)
            cell = Cell(row, col, level)
            assert shapely.contains_xy(index.protect(cell, None), *local(cell, at))
    assert len(cells) >= 4


def test_seasonal_castle_requires_the_whole_local_export(tmp_path, monkeypatch):
    _, pack, _ = install_pack(tmp_path, (47, 13), monkeypatch)
    here = 47.795336, 13.048086
    (pack/"objects"/"Hohensalzburg.obj").unlink()
    (pack/"Library.txt").touch()
    (pack/"objects"/"Hohensalzburg_su.obj").touch()
    assert context(tmp_path, here)[2] is None
    (pack/"objects"/"Hohensalzburg_wi.obj").touch()
    assert context(tmp_path, here)[2] is not None


def layer_setup(root, tile, patch, *, lower=False):
    from autoortho.photogrammetry import install, exclusion_layer as layer
    from autoortho.tests.test_photogrammetry_layer import grid, block
    ini, folder, path = install_pack(root, tile, patch)
    (root/"Output").mkdir()
    patch.setattr(install, "_running", lambda: False)
    if lower:
        ini.write_bytes(ini.read_bytes().replace(HEAD, HEAD+b"SCENERY_PACK Custom Scenery/yAutoOrtho_Overlays/\r\n"))

    def maps(at):
        c = Cell.at(*at)
        return [grid(block(Cell(c.row-1, c.col-1), 3, 3))]

    return layer, ini, path, maps


def test_lower_landmark_keeps_its_anchor_but_not_the_whole_city(tmp_path, monkeypatch):
    from autoortho.tests.test_photogrammetry_layer import boxes, folder, inside
    layer, ini, source, maps = layer_setup(tmp_path, LONDON, monkeypatch, lower=True)
    original = ini.read_bytes()
    grids = maps(BRIDGE)
    layer.arm(tmp_path, True, grids=grids)
    path = folder(tmp_path)/building_dsf.relative(LONDON)
    assert not inside(BRIDGE, boxes(path))
    assert inside((BRIDGE[0]+.00004, BRIDGE[1]), boxes(path))
    assert inside(BRIDGE, boxes(path, "for")) and inside(BRIDGE, boxes(path, "fac"))
    assert source.read_bytes() == b"fixture"
    assert context(tmp_path, BRIDGE)[2] is not None
    source.unlink()
    layer.arm(tmp_path, True, grids=grids)
    assert inside(BRIDGE, boxes(path))
    assert context(tmp_path, BRIDGE)[2] is None
    layer.arm(tmp_path, False)
    assert ini.read_bytes() == original


def test_no_double_removal_when_the_running_layer_predates_the_pack(tmp_path, monkeypatch):
    layer, ini, source, maps = layer_setup(tmp_path, LONDON, monkeypatch, lower=True)
    source.unlink()
    layer.arm(tmp_path, True, grids=maps(BRIDGE))
    source.write_bytes(b"fixture")
    # The simulator still has an old exclusion covering this lower object.
    assert context(tmp_path, BRIDGE)[2] is None
    layer.arm(tmp_path, True, grids=maps(BRIDGE))
    assert context(tmp_path, BRIDGE)[2] is not None


def test_lower_hangar_keeps_each_corner_only_for_facades(tmp_path, monkeypatch):
    from autoortho.tests.test_photogrammetry_layer import boxes, folder, inside
    vegas = 36, -116
    layer, ini, _, maps = layer_setup(tmp_path, vegas, monkeypatch, lower=True)
    pt = 36.109626059, -115.174263275
    layer.arm(tmp_path, True, grids=maps(pt))
    path = folder(tmp_path)/building_dsf.relative(vegas)
    rects = boxes(path, "fac")
    for at in (pt, (36.109591726, -115.173410678), (36.110661765, -115.173408770)):
        assert not inside(at, rects)
        assert inside(at, boxes(path, "obj"))
    assert inside((36.1100, -115.1740), rects)
    assert context(tmp_path, pt)[2] is not None
