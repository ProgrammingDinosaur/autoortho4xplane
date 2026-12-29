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
RIO = -23, -44
ANCHOR = -22.951658942, -43.211765660
TOP = "AutoOrtho Photo Landmark Exclusions"
ENTRY = f"SCENERY_PACK Custom Scenery/{TOP}/\r\n".encode()
STOCK = b"SCENERY_PACK Custom Scenery/X-Plane Landmarks - Rio De Janeiro/\r\n"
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
            if (south, west) == RIO:
                assert action == "hide"
            else:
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


def airport_file(root, *pads):
    """Every installation has one. The first pad lies far out at sea."""
    apt = root/"Global Scenery/Global Airports/Earth nav data/apt.dat"
    apt.parent.mkdir(parents=True, exist_ok=True)
    text = "I\n1100 Version\n"
    for i, (lat, lon) in enumerate(((10., -150.), *pads)):
        text += f"\n17 600 0 0 XPAD{i} [H] Pad\n102 H1 {lat:.7f} {lon:.7f} 0.0 15.20 15.20 2 0 0 0.25 0\n"
    apt.write_text(text+"99\n", newline="\n")
    return apt


def layer_setup(root, tile, patch, *, lower=False):
    from autoortho.photogrammetry import install, exclusion_layer as layer
    from autoortho.tests.test_photogrammetry_layer import grid, block
    ini, folder, path = install_pack(root, tile, patch)
    (root/"Output").mkdir()
    patch.setattr(install, "_running", lambda: False)
    airport_file(root)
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


def test_paris_blocks_and_lower_tower_keep_separate_exclusion_kinds(tmp_path, monkeypatch):
    from autoortho.tests.test_photogrammetry_layer import boxes, folder, inside
    layer, _, _, maps = layer_setup(tmp_path, PARIS, monkeypatch, lower=True)
    layer.arm(tmp_path, True, grids=maps(EIFFEL))
    path = folder(tmp_path)/building_dsf.relative(PARIS)
    assert not inside(EIFFEL, boxes(path))
    assert inside(EIFFEL, boxes(path, "fac"))
    for kind in ("obj", "fac"):
        assert not inside((48.8598, 2.2995), boxes(path, kind))
        assert inside((48.8575, 2.2995), boxes(path, kind))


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


def test_rio_excludes_the_shared_anchor_only_while_streaming(tmp_path, monkeypatch):
    from autoortho.tests.test_photogrammetry_layer import boxes, inside, props

    layer, ini, source, maps = layer_setup(tmp_path, RIO, monkeypatch)
    install_pack(tmp_path, PARIS, monkeypatch)
    # Stock packs above Global Airports, plus a comment and an unrelated disabled line.
    original = (b"\xef\xbb\xbf"+ini.read_bytes().replace(HEAD, HEAD.split(b"SCENERY_PACK")[0])
                .replace(STOCK, b"# my order\r\n"+STOCK)
                + b"SCENERY_PACK *GLOBAL_AIRPORTS*\r\nSCENERY_PACK_DISABLED Custom Scenery/Other/\r\n")
    ini.write_bytes(original)
    top = ini.parent/TOP
    path = top/building_dsf.relative(RIO)
    grids = maps(ANCHOR)
    _, before, cut = context(tmp_path, ANCHOR)
    assert cut is not None
    paris = context(tmp_path, EIFFEL)[2]
    assert layer.arm(tmp_path, True, grids=grids).active
    order = ini.read_bytes()
    assert order.count(ENTRY) == 1 and ENTRY+STOCK in order
    assert list(top.rglob("*.dsf")) == [path]
    assert [k for k, _ in props(path) if k.startswith("sim/exclude_")] == ["sim/exclude_obj"]
    (w, s, e, n), = boxes(path)
    x, z = axes(ANCHOR[0])
    assert (e-w)*x == pytest.approx(60, abs=.01) and (n-s)*z == pytest.approx(60, abs=.01)
    assert inside(ANCHOR, boxes(path))
    assert source.read_bytes() == b"fixture"
    _, after, mask = context(tmp_path, ANCHOR)
    assert mask is None and before != after
    assert paris.equals(context(tmp_path, EIFFEL)[2])
    stamp = path.stat().st_mtime_ns, ini.stat().st_mtime_ns
    assert layer.withdraw(tmp_path) and (top/layer.OFF).is_dir()
    assert context(tmp_path, ANCHOR)[1] == before
    assert not layer.arm(tmp_path, True, active=False, grids=grids).active
    assert not path.exists()
    layer.arm(tmp_path, True, grids=grids)
    assert stamp == (path.stat().st_mtime_ns, ini.stat().st_mtime_ns)
    assert ini.read_bytes() == order
    assert layer.arm(tmp_path, False) is None
    assert ini.read_bytes() == original and not top.exists()
    assert context(tmp_path, ANCHOR)[1] == before


@pytest.mark.parametrize("reason", ["disabled", "missing", "changed", "unmapped", "roads"])
def test_rio_removes_stale_exclusions(tmp_path, monkeypatch, reason):
    layer, ini, source, maps = layer_setup(tmp_path, RIO, monkeypatch)
    grids = maps(ANCHOR)
    layer.arm(tmp_path, True, grids=grids)
    assert ENTRY in ini.read_bytes()
    if reason == "disabled":
        ini.write_bytes(ini.read_bytes().replace(STOCK, STOCK.replace(b"PACK ", b"PACK_DISABLED ")))
    elif reason == "missing":
        source.unlink()
    elif reason == "changed":
        source.write_bytes(b"unknown placements")
    elif reason == "unmapped":
        grids = maps(EIFFEL)
    roads = reason == "roads"
    assert layer.arm(tmp_path, True, grids=grids, auto_buildings=not roads, hide_roads=roads).active
    assert ENTRY not in ini.read_bytes() and not (ini.parent/TOP).exists()
    assert (context(tmp_path, ANCHOR)[2] is not None) == (reason in ("roads", "unmapped"))


def test_rio_running_and_foreign_folder_keep_the_original_cut(tmp_path, monkeypatch):
    from autoortho.photogrammetry import install

    layer, ini, _, maps = layer_setup(tmp_path, RIO, monkeypatch)
    original = ini.read_bytes()
    top = ini.parent/TOP
    grids = maps(ANCHOR)
    monkeypatch.setattr(install, "_running", lambda: True)
    with pytest.raises(install.SetupError, match="before X-Plane"):
        layer.arm(tmp_path, True, grids=grids)
    assert not top.exists() and ini.read_bytes() == original
    assert context(tmp_path, ANCHOR)[2] is not None
    monkeypatch.setattr(install, "_running", lambda: False)
    top.mkdir()
    foreign = top/"mine"
    foreign.write_bytes(b"untouched")
    assert layer.arm(tmp_path, True, grids=grids).active
    assert ENTRY not in ini.read_bytes() and list(top.iterdir()) == [foreign]
    assert context(tmp_path, ANCHOR)[2] is not None
    layer.arm(tmp_path, False)
    assert ini.read_bytes() == original and foreign.read_bytes() == b"untouched"
    # An identically named pack and order line alone do not prove ownership.
    (top/layer.NAV).mkdir()
    ini.write_bytes(original+ENTRY)
    layer.arm(tmp_path, True, grids=grids)
    layer.arm(tmp_path, False)
    assert ini.read_bytes() == original+ENTRY and (top/layer.NAV).is_dir()


def test_rio_recovers_and_uninstalls_even_with_only_the_upper_folder(tmp_path, monkeypatch):
    import sys
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    from autoortho.autoortho import AOMount
    from autoortho.photogrammetry import building_pack, install
    from autoortho.tests.test_photogrammetry_platforms import _image

    layer, ini, _, maps = layer_setup(tmp_path, RIO, monkeypatch)
    original = ini.read_bytes()
    (tmp_path/"Resources/plugins").mkdir(parents=True)
    exe = tmp_path/install.EXECUTABLE
    exe.parent.mkdir(exist_ok=True, parents=True)
    exe.touch()
    source = tmp_path/"local.xpl"
    source.write_bytes(_image(sys.platform))
    monkeypatch.setenv("AO_PHOTO_PLUGIN", str(source))
    install.change(tmp_path)
    layer.arm(tmp_path, True, grids=maps(ANCHOR))
    top = ini.parent/TOP
    (ini.parent/building_pack.NAME).rename(tmp_path/"Output"/"saved")
    ini.write_bytes(ini.read_bytes().replace(b"SCENERY_PACK "+building_pack.ENTRY.encode()+b"\r\n", b""))
    assert (top/layer.NAV).is_dir()
    mount = NS(cfg=NS(paths=NS(xplane_path=str(tmp_path))))
    AOMount._prepare_photogrammetry(mount, recover=True)
    assert (top/layer.OFF).is_dir()
    install.change(tmp_path, remove=True)
    assert not top.exists() and ini.read_bytes() == original
    assert install.status(tmp_path) == "missing"


def test_rio_respects_order_and_a_running_simulator(tmp_path, monkeypatch):
    from autoortho.photogrammetry import install

    layer, ini, _, maps = layer_setup(tmp_path, RIO, monkeypatch, lower=True)
    grids = maps(ANCHOR)
    layer.arm(tmp_path, True, grids=grids)
    before = ini.read_bytes()
    assert ENTRY+STOCK in before and context(tmp_path, ANCHOR)[2] is None
    monkeypatch.setattr(install, "_running", lambda: True)
    assert not layer.withdraw(tmp_path)
    assert layer.arm(tmp_path, False).active and ini.read_bytes() == before
    assert (ini.parent/TOP/layer.NAV).is_dir()
    monkeypatch.setattr(install, "_running", lambda: False)
    ini.write_bytes(before.replace(ENTRY+STOCK, STOCK+ENTRY))
    assert context(tmp_path, ANCHOR)[2] is not None
    layer.arm(tmp_path, True, grids=grids)
    assert ini.read_bytes() == before
    disabled = before.replace(ENTRY, ENTRY.replace(b"PACK ", b"PACK_DISABLED "))
    ini.write_bytes(disabled)
    layer.arm(tmp_path, True, grids=grids)
    assert ini.read_bytes() == disabled and (ini.parent/TOP/layer.OFF).is_dir()
    assert context(tmp_path, ANCHOR)[2] is not None


@pytest.mark.parametrize("edit", ["extra", "tile", "marker"])
def test_rio_edited_layer_stays_intact_and_cannot_suppress_the_cut(tmp_path, monkeypatch, edit):
    layer, ini, _, maps = layer_setup(tmp_path, RIO, monkeypatch)
    grids = maps(ANCHOR)
    layer.arm(tmp_path, True, grids=grids)
    top = ini.parent/TOP
    before = ini.read_bytes()
    item = {"extra": top/"mine", "tile": top/building_dsf.relative(RIO), "marker": top/layer.MARKER}[edit]
    data = b"x"*item.stat().st_size if edit == "tile" else b"personal"
    item.write_bytes(data)
    assert context(tmp_path, ANCHOR)[2] is not None
    layer.arm(tmp_path, True, grids=grids)
    assert ini.read_bytes() == before.replace(ENTRY, ENTRY.replace(b"PACK ", b"PACK_DISABLED "))
    assert item.read_bytes() == data and context(tmp_path, ANCHOR)[2] is not None
    layer.arm(tmp_path, False)
    assert item.read_bytes() == data


def test_rio_locked_folder_disables_only_its_own_line(tmp_path, monkeypatch):
    from autoortho.tests.test_photogrammetry_layer import folder

    layer, ini, _, maps = layer_setup(tmp_path, RIO, monkeypatch)
    layer.arm(tmp_path, True, grids=maps(ANCHOR))
    order = ini.read_bytes()
    switch = layer._switch

    def locked(path, nav, active):
        if path.name == TOP:
            raise PermissionError("in use")
        return switch(path, nav, active)

    monkeypatch.setattr(layer, "_switch", locked)
    assert layer.withdraw(tmp_path)
    assert (folder(tmp_path)/layer.OFF).is_dir()
    assert ini.read_bytes() == order.replace(ENTRY, ENTRY.replace(b"PACK ", b"PACK_DISABLED "))
    assert context(tmp_path, ANCHOR)[2] is not None


def test_rio_failed_install_and_failed_refresh_keep_the_cut(tmp_path, monkeypatch):
    from autoortho.photogrammetry import install

    layer, ini, _, maps = layer_setup(tmp_path, RIO, monkeypatch)
    grids = maps(ANCHOR)
    overlay = layer.overlay

    def fail(*args):
        if args[-1] == ("obj",):
            raise OSError("disk full")
        return overlay(*args)

    monkeypatch.setattr(layer, "overlay", fail)
    assert layer.arm(tmp_path, True, grids=grids).active
    assert ENTRY not in ini.read_bytes() and context(tmp_path, ANCHOR)[2] is not None
    monkeypatch.setattr(layer, "overlay", overlay)
    layer.arm(tmp_path, True, grids=grids)
    assert context(tmp_path, ANCHOR)[2] is None
    with pytest.raises(install.SetupError, match="coverage"):
        layer.arm(tmp_path, True, grids=[])
    assert (ini.parent/TOP/layer.OFF).is_dir()
    assert context(tmp_path, ANCHOR)[2] is not None


VEGAS = 36, -116
HOTEL = 36.13848, -115.16498  # Inside the north 85 m wing, outside Circus_Circus.obj.
HOTEL_CORNER = 36.138202392, -115.164429789
HOTEL_FAC = "uh_universal01b.fac"
SYDNEY_OBJ = "over_80m/0600A0225A120A.obj"


def install_tower(root, monkeypatch, model):
    folder = root/"Resources/default scenery/1000 autogen"
    folder.mkdir(parents=True, exist_ok=True)
    library = folder/"library.txt"
    library.write_bytes(b"fixture exports")
    monkeypatch.setattr(landmark_data, "AUTOGEN_SHA256", hashlib.sha256(library.read_bytes()).hexdigest())
    path = folder/"US/urban_high/objects"/model
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def test_hotel_cut_follows_library_and_pack_and_changes_only_local_revisions(tmp_path, monkeypatch):
    ini, _, dsf = install_pack(tmp_path, VEGAS, monkeypatch)
    original = ini.read_bytes()
    nearby = Cell.at(*HOTEL)
    x, z = local(nearby, HOTEL)
    other = (36.081835088, -115.172788396)  # Welcome sign, same DSF but no high-rises.
    hangar = (36.1100, -115.1740)  # Cell also contains new towers.
    _, before, old = context(tmp_path, HOTEL)
    far = context(tmp_path, other)[1]
    shared = context(tmp_path, hangar)[1]
    assert not shapely.intersects_xy(old, x, z)
    model = install_tower(tmp_path, monkeypatch, HOTEL_FAC)
    _, after, mask = context(tmp_path, HOTEL)
    assert shapely.contains_xy(mask, x, z) and after != before
    assert context(tmp_path, other)[1] == far
    assert context(tmp_path, hangar)[1] != shared
    # South of the wing, between towers. No blanket clearance for the resort.
    assert not shapely.intersects_xy(mask, x, z+54)
    model.unlink()
    assert context(tmp_path, HOTEL)[1] == before
    model.touch()
    library = tmp_path/"Resources/default scenery/1000 autogen/library.txt"
    library.write_bytes(b"unknown exports")
    assert context(tmp_path, HOTEL)[1] == before
    library.write_bytes(b"fixture exports")
    ini.write_bytes(original.replace(b"PACK Custom", b"PACK_DISABLED Custom"))
    assert context(tmp_path, HOTEL)[2] is None
    ini.write_bytes(original)
    dsf.write_bytes(b"changed")
    assert context(tmp_path, HOTEL)[2] is None
    dsf.unlink()
    assert context(tmp_path, HOTEL)[2] is None


def test_library_high_rise_respects_heading_and_offset(tmp_path, monkeypatch):
    from autoortho.photogrammetry import landmarks

    install_pack(tmp_path, (-34, 151), monkeypatch)
    at = -33.859933623, 151.213156615
    cell = Cell.at(*at)
    x, z = local(cell, at)
    assert not shapely.intersects_xy(landmarks.Index(tmp_path).protect(cell, None), x-17, z+15)
    install_tower(tmp_path, monkeypatch, SYDNEY_OBJ)
    index = landmarks.Index(tmp_path)
    mask = index.protect(cell, None)
    assert shapely.contains_xy(mask, x-17, z+15)
    assert not shapely.intersects_xy(mask, x+24, z)
    assert index.protect(Cell.at(19.43, -99.09), None) is None


def test_tower_tables_only_cover_compact_stock_high_rises():
    from autoortho.photogrammetry import landmarks
    from autoortho.photogrammetry.surface_index import SurfaceIndex, Region

    grid = SurfaceIndex.bundled()
    assert len(bytes.fromhex(landmark_data.AUTOGEN_SHA256)) == 32
    counts = {"fac": 0, "obj": 0}
    assert not ({PARIS, LONDON, RIO} & landmark_data.HIGH_RISES.keys())
    for tile, groups in landmark_data.HIGH_RISES.items():
        assert tile in landmark_data.TILES
        for resource, towers in groups.items():
            path = landmark_data.AUTOGEN[resource]
            assert path.startswith("US/urban_high/objects/") and ".." not in path
            if resource.endswith(".fac"):
                assert resource.startswith(("lib/buildings/facades/generic/high_", "lib/g10/buildings/generic/high_"))
            else:
                assert resource.startswith("lib/g10/US/urban_high/") and resource.endswith(".obj")
            for a, b, ring, corner in towers:
                shape = shapely.Polygon(np.array(ring).reshape(-1, 2))
                assert shape.is_valid and 150 <= shape.area <= 6000 and shape.area >= 3*shape.length
                if grid:
                    assert grid.lookup(Cell.at(a, b), grid.as_of) == Region.INTERIOR
                zones = list(landmarks._anchors(a, b, resource, ((ring,),)))
                assert len(zones) == (len(ring)//2 if resource.endswith(".fac") else 1)
                assert all(zone.tile == tile and zone.value() for zone in zones)
                assert corner is None or 0 <= corner < len(zones)
                counts[resource[-3:]] += 1
    assert counts == {"fac": 367, "obj": 55}


def test_brown_hotel_behind_circus_requires_its_own_export(tmp_path, monkeypatch):
    install_pack(tmp_path, VEGAS, monkeypatch)
    install_tower(tmp_path, monkeypatch, HOTEL_FAC)
    # Recorded view, 20 degrees heading. The brown tower is ~620 m from the camera.
    at = 36.14087339, -115.16204033
    x, z = local(Cell.at(*at), at)
    assert not shapely.intersects_xy(context(tmp_path, at)[2], x, z)
    model = install_tower(tmp_path, monkeypatch, "uh_universal02a.fac")
    assert shapely.contains_xy(context(tmp_path, at)[2], x, z)
    model.unlink()
    assert not shapely.intersects_xy(context(tmp_path, at)[2], x, z)


ST_LOUIS = 38, -91
ST_TOWER = 38.626661326, -90.192143988
ST_MODEL = "uh_metallic01.fac"


def test_stock_tower_uses_scan_only_under_verified_upper_exclusion(tmp_path, monkeypatch):
    layer, ini, dsf, maps = layer_setup(tmp_path, ST_LOUIS, monkeypatch)
    install_tower(tmp_path, monkeypatch, ST_MODEL)
    original = ini.read_bytes()
    grids = maps(ST_TOWER)
    cell = Cell.at(*ST_TOWER)
    x, z = local(cell, ST_TOWER)
    x, z = x-38, z+3  # Inside the isolated metallic facade.
    _, before, cut = context(tmp_path, ST_TOWER)
    assert shapely.contains_xy(cut, x, z)
    layer.arm(tmp_path, True, grids=grids)
    order = ini.read_bytes()
    _, after, whole = context(tmp_path, ST_TOWER)
    assert not shapely.intersects_xy(whole, x, z)
    assert before != after and ENTRY in order
    # Below the stock pack, or disabled by its owner, it cannot hide this facade.
    ini.write_bytes(order.replace(ENTRY, b"")+ENTRY)
    assert context(tmp_path, ST_TOWER)[1] == before
    ini.write_bytes(order.replace(ENTRY, ENTRY.replace(b"PACK ", b"PACK_DISABLED ")))
    layer.arm(tmp_path, True, grids=grids)
    assert context(tmp_path, ST_TOWER)[1] == before
    ini.write_bytes(order)
    layer.arm(tmp_path, True, grids=grids)
    assert context(tmp_path, ST_TOWER)[1] == after
    assert layer.withdraw(tmp_path)
    assert context(tmp_path, ST_TOWER)[1] == before
    layer.arm(tmp_path, True, grids=maps(EIFFEL))
    assert ENTRY not in ini.read_bytes() and context(tmp_path, ST_TOWER)[1] == before
    layer.arm(tmp_path, True, grids=grids)
    dsf.write_bytes(b"unknown revision")
    layer.arm(tmp_path, True, grids=grids)
    assert ENTRY not in ini.read_bytes() and context(tmp_path, ST_TOWER)[2] is None
    layer.arm(tmp_path, False)
    assert ini.read_bytes() == original


def test_sydney_anchor_changes_saved_key_only_in_its_city(tmp_path, monkeypatch):
    at = -33.859933623, 151.213156615
    layer, ini, _, maps = layer_setup(tmp_path, (-34, 151), monkeypatch)
    install_tower(tmp_path, monkeypatch, SYDNEY_OBJ)
    install_pack(tmp_path, VEGAS, monkeypatch)
    install_tower(tmp_path, monkeypatch, HOTEL_FAC)
    vegas = context(tmp_path, HOTEL)[1]
    _, before, mask = context(tmp_path, at)
    x, z = local(Cell.at(*at), at)
    assert shapely.contains_xy(mask, x-17, z+15)
    grids = maps(at)
    layer.arm(tmp_path, True, grids=grids)
    _, after, mask = context(tmp_path, at)
    assert before != after and not shapely.intersects_xy(mask, x-17, z+15)
    assert context(tmp_path, HOTEL)[1] == vegas
    monkeypatch.setitem(landmark_data.HIGH_RISE_POLICY, "Sydney", "cut")
    # Policy changes take effect only when X-Plane gets a new layer.
    assert context(tmp_path, at)[1] == after
    layer.arm(tmp_path, True, grids=grids)
    assert ENTRY not in ini.read_bytes() and context(tmp_path, at)[1] == before


def test_generator_rejects_corners_shared_even_with_optional_scenery():
    from tools.photogrammetry.build_landmark_towers import safe_corners

    east, north = axes(38.)

    def points(*xy):
        return np.array(xy)/(east, north)+(-90., 38.)

    rows = [
        ("tower.fac", 85, points((0, 0), (30, 0), (30, 30), (0, 30)), True),
        ("statue.obj", 0, points((.2, .2)), False),
        ("fence.fac", 2, points((30, 0), (30, 30)), False),
        ("isolated.obj", 0, points((-20, 0)), True),
    ]
    choose = safe_corners(rows)
    assert choose(0) == 3
    assert choose(1) is None
    assert choose(3) == 0
    rows.append(("parking.fac", 0, points((-10, 30), (0, 30)), False))
    assert safe_corners(rows)(0) is None


def test_tower_exclusions_are_disjoint_from_every_remaining_cut(tmp_path, monkeypatch):
    from collections import Counter
    from autoortho.photogrammetry import landmarks, building_pack, install, exclusion_layer
    from autoortho.tests.test_photogrammetry_layer import grid

    cells = set()
    for tile, groups in landmark_data.HIGH_RISES.items():
        for buildings in groups.values():
            for a, b, _, _ in buildings:
                c = Cell.at(a, b)
                cells.update((c.row+i, c.col+j) for i in (-1, 0, 1) for j in (-1, 0, 1))
        install_pack(tmp_path, tile, monkeypatch)
    for path in set(landmark_data.AUTOGEN.values()):
        install_tower(tmp_path, monkeypatch, path.removeprefix("US/urban_high/objects/"))
    raw = building_pack.read_ini(tmp_path)
    targets = list(landmarks.exclusion_targets(tmp_path, raw, lambda lat, lon: True))
    assert Counter(tile for _, tile, _, _ in targets) == {
        ST_LOUIS: 40, VEGAS: 42, (34, -119): 94, (37, -123): 18, (38, -78): 52,
        (40, -74): 6, (-34, 151): 4, (50, 8): 19, (52, 13): 24,
    }
    assert Counter(pin.kind for _, _, pin, _ in targets) == {"obj": 39, "fac": 260}
    assert len({pin for _, _, pin, _ in targets}) == len(targets)
    assert not list(landmarks.exclusion_targets(tmp_path, raw, lambda lat, lon: False))

    rows = {}
    for row, col in sorted(cells):
        rows.setdefault(row, []).append((col, col, 1))
    monkeypatch.setattr(install, "_running", lambda: False)
    (tmp_path/"Output").mkdir()
    airport_file(tmp_path)
    exclusion_layer.arm(tmp_path, True, grids=[grid(rows)])
    index = landmarks.Index(tmp_path)
    hidden = {pin for _, _, pin, _ in targets}
    accounted = set()
    for tile, groups in landmark_data.TOWER_GROUPS.items():
        towers = [(a, b, resource, ring, corner)
                  for resource, entries in landmark_data.HIGH_RISES[tile].items()
                  for a, b, ring, corner in entries]
        assert sorted(j for g in groups for j in g[0]) == list(range(len(towers)))
        active = set()
        for i, (members, size, veto, required, _, extras) in enumerate(groups):
            pins = set()
            records = [towers[j] for j in members]
            for a, b, corner, offsets in extras:
                ring = (0, 0, *(v/10 for v in offsets))
                records.append((a, b, "part.fac" if offsets else "part.obj", ring, corner))
            for a, b, resource, ring, corner in records:
                anchors = list(landmarks._anchors(a, b, resource, ((ring,),)))
                assert all(p.tile == tile and p.value() for p in anchors)
                if corner is not None:
                    pins.add(anchors[corner])
            if pins & hidden:
                assert not veto and len(pins) == size and pins <= hidden
                assert not accounted & pins
                accounted.update(pins)
                active.add(i)
        assert all(set(groups[i][3]) <= active for i in active)
    assert accounted == hidden
    for _, _, a, b, resource, _, parts, pin in landmarks.installed(tmp_path, raw):
        if resource not in landmark_data.AUTOGEN:
            continue
        cell = Cell.at(a, b)
        mask = index.protect(cell, None)
        xy = np.asarray(parts[0][0]).reshape(-1, 2)
        shape = shapely.Polygon(xy/axes(a)*axes(cell.lat)+local(cell, (a, b)))
        if pin in hidden:
            assert mask is None or mask.disjoint(shape)
        else:
            assert mask is not None and mask.covers(shape)


def test_vegas_prefers_scan_but_keeps_named_circus_and_its_clearance(tmp_path, monkeypatch):
    layer, ini, _, maps = layer_setup(tmp_path, VEGAS, monkeypatch)
    install_tower(tmp_path, monkeypatch, HOTEL_FAC)
    install_tower(tmp_path, monkeypatch, "uh_universal01a.fac")
    single = 36.131970512, -115.172040227
    cell = Cell.at(*HOTEL)
    x, z = local(cell, HOTEL)
    dx, dz = local(cell, (36.137459468, -115.165243286))
    _, before, cut = context(tmp_path, HOTEL)
    assert shapely.contains_xy(cut, x, z)
    single_before = context(tmp_path, single)[1]
    layer.arm(tmp_path, True, grids=maps(single))
    _, single_after, single_mask = context(tmp_path, single)
    assert ENTRY in ini.read_bytes() and single_before != single_after
    assert not shapely.intersects_xy(single_mask, *local(Cell.at(*single), single))
    # The hotel wing belongs to the named Circus Circus complex.
    mask = context(tmp_path, HOTEL)[2]
    assert shapely.contains_xy(mask, x, z)
    # The named dome east of the hotel retains the existing local cut.
    assert shapely.contains_xy(mask, dx+155, dz+55)
    assert layer.withdraw(tmp_path)
    assert context(tmp_path, HOTEL)[1] == before


BONAVENTURE = (
    (34.052727073, -118.255997749), (34.052750439, -118.255927176),
    (34.052423800, -118.255934806), (34.052700370, -118.256359674),
    (34.053072786, -118.256010624), (34.052780003, -118.255581941),
)


def test_bonaventure_keeps_all_six_towers_with_their_cores(tmp_path, monkeypatch):
    from autoortho.photogrammetry import landmarks
    from autoortho.tests.test_photogrammetry_layer import boxes, folder, inside

    tile = 34, -119
    layer, ini, _, maps = layer_setup(tmp_path, tile, monkeypatch, lower=True)
    for path in set(landmark_data.AUTOGEN.values()):
        install_tower(tmp_path, monkeypatch, path.removeprefix("US/urban_high/objects/"))
    raw = ini.read_bytes()
    towers = [pin for _, _, a, b, _, _, _, pin in landmarks.installed(tmp_path, raw)
              if (a, b) in BONAVENTURE]
    assert len(towers) == 6
    hidden = {pin for _, _, pin, _ in landmarks.exclusion_targets(tmp_path, raw, lambda a, b: True)}
    assert hidden and hidden.isdisjoint(towers)
    # Four elevated parapet anchors lie too close to other corners.
    group, = [g for g in landmark_data.TOWER_GROUPS[tile] if 39 in g[0]]
    assert group[1:3] == (60, "shared")
    assert sum(k is None for _, _, k, _ in group[5]) == 4
    at = BONAVENTURE[0]
    layer.arm(tmp_path, True, grids=maps(at))
    assert ENTRY in ini.read_bytes()
    mask = landmarks.Index(tmp_path).protect(Cell.at(*at), None)
    for corner in BONAVENTURE:
        assert shapely.contains_xy(mask, *local(Cell.at(*at), corner))
    # Neither the upper nor the lower layer may take a single nested part.
    for base in (tmp_path/layer.LANDMARK_ENTRY, folder(tmp_path)):
        rules = {k: boxes(base/building_dsf.relative(tile), k) for k in ("obj", "fac")}
        for a, b, _, ring in group[5]:
            east, north = axes(a)
            points = [(a, b)]+[(a-z/10/north, b+x/10/east) for x, z in zip(ring[::2], ring[1::2])]
            assert not any(inside(pt, rules["fac" if ring else "obj"]) for pt in points)


def test_a_missing_export_vetoes_the_stack_and_a_neighbouring_cut(tmp_path, monkeypatch):
    from autoortho.photogrammetry import landmarks

    ini, _, _ = install_pack(tmp_path, ST_LOUIS, monkeypatch)
    install_tower(tmp_path, monkeypatch, ST_MODEL)
    install_tower(tmp_path, monkeypatch, "60x30x90v0.fac")
    raw = ini.read_bytes()

    def targets():
        return {p for _, _, p, _ in landmarks.exclusion_targets(tmp_path, raw, lambda a, b: True)}

    # A two-part group and a three-part group lie within each other's cuts.
    before = targets()
    install_tower(tmp_path, monkeypatch, "uh_universal02a.fac")
    after = targets()
    assert before < after and len(after-before) == 5
    monkeypatch.setattr(landmark_data, "HIDE_COMPLEXES", False)
    assert len(targets()) == 1


def test_a_helipad_on_a_roof_keeps_the_stock_tower(tmp_path, monkeypatch):
    """The 3D model is cut around the pad, so hiding X-Plane's tower too left an empty lot in Los Angeles."""
    from autoortho.tests.test_photogrammetry_layer import boxes

    layer, ini, _, maps = layer_setup(tmp_path, ST_LOUIS, monkeypatch)
    install_tower(tmp_path, monkeypatch, "uh_universal01b.fac")
    at = 38.627996014, -90.187473774
    path = tmp_path/layer.LANDMARK_ENTRY/building_dsf.relative(ST_LOUIS)

    def hidden():
        layer.arm(tmp_path, True, grids=maps(at))
        return [b for b in boxes(path, "fac") if -90.18754 < b[0] < -90.18667 and 38.62777 < b[1] < 38.62817
                ] if path.is_file() else []

    assert len(hidden()) == 5
    airport_file(tmp_path, at)
    assert not hidden()
    # A pad further away than its cut and our margin changes nothing.
    apt = airport_file(tmp_path, (at[0]+.003, at[1]))
    assert len(hidden()) == 5
    # Without airport data every tower stays.
    apt.unlink()
    assert not hidden()


def test_partial_coverage_of_a_podium_keeps_the_whole_building(tmp_path, monkeypatch):
    from autoortho.photogrammetry import landmarks

    ini, _, _ = install_pack(tmp_path, ST_LOUIS, monkeypatch)
    install_tower(tmp_path, monkeypatch, "uh_universal01b.fac")
    raw = ini.read_bytes()
    podium = Cell.at(38.627777142, -90.186755)
    assert podium != Cell.at(38.627996014, -90.187473774)

    def targets(covered):
        return {p for _, _, p, _ in landmarks.exclusion_targets(tmp_path, raw, covered)
                if -90.18754 < p.lon < -90.18667 and 38.62777 < p.lat < 38.62817}

    assert len(targets(lambda a, b: True)) == 5
    assert not targets(lambda a, b: Cell.at(a, b) != podium)


def test_group_builder_follows_a_low_wing_to_a_touching_roof():
    from tools.photogrammetry.build_landmark_groups import connected, source_digest

    assert source_digest() == landmark_data.TOWER_GROUP_SOURCE
    shapes = {0: shapely.box(0, 0, 10, 10), 1: shapely.box(8, 3, 16, 8),
              2: shapely.box(16, 5, 18, 7), 3: shapely.box(20, 0, 30, 10)}
    assert list(connected(shapes, [0, 3])) == [{0, 1, 2}, {3}]
