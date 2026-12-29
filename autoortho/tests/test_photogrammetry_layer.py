"""One property-only overlay for the whole coverage map, and its life cycle."""
import json
import time
from types import SimpleNamespace as NS
import zlib

import pytest

from autoortho.photogrammetry import building_dsf as dsf, building_pack as pack, install
from autoortho.photogrammetry import exclusion_layer as layer
from autoortho.photogrammetry.geo import Cell, NROWS, STEP, cell_width
from autoortho.photogrammetry.surface_index import BASE_MAGIC, HEADER, OFFSET, RUN, Region, SurfaceIndex

MMMX = Cell.at(19.435, -99.085)
HEAD = "I\r\n1000 Version\r\nSCENERY\r\n\r\n"
AMERICA = "simHeaven_X-WORLD-Pro_America-"
INI = (HEAD + "SCENERY_PACK Custom Scenery/My Airport/\r\nSCENERY_PACK *GLOBAL_AIRPORTS*\r\n"
       "SCENERY_PACK Custom Scenery/Some Library/\r\n"
       f"SCENERY_PACK Custom Scenery/{AMERICA}03-vfr/\r\n"
       f"SCENERY_PACK Custom Scenery/{AMERICA}09-scenery/\r\n"
       "SCENERY_PACK Custom Scenery/z_ao_stream_xp12/\r\n").encode()
ENTRY = b"SCENERY_PACK " + pack.ENTRY.encode()


def grid(rows, *, start=1, end=0, magic=BASE_MAGIC):
    """A coverage map from {row: [(first, last, class), ...]}."""
    count, offsets, body = 0, [], b""
    for row in range(NROWS+1):
        offsets.append(OFFSET.pack(count))
        for run in rows.get(row, ()):
            body += RUN.pack(*run)
            count += 1
    packed = zlib.compressobj(wbits=31)
    raw = HEADER.pack(magic, start, end, count)+b"".join(offsets)+body
    return SurfaceIndex(packed.compress(raw)+packed.flush(), baseline=not end, positive_only=True)


def block(cell, w=3, h=2, kind=1):
    return {cell.row+i: [(cell.col, cell.col+w-1, kind)] for i in range(h)}


def props(path):
    data = path.read_bytes()
    assert data[:12] == dsf.HEADER and dsf._footer(data[:-16]) == data[-16:]
    body = memoryview(data)[12:-16]
    raw = [x.decode() for x in dsf._strings(dsf._one(dsf._one(body, b"HEAD"), b"PROP"))]
    assert not len(dsf._one(body, b"CMDS"))
    return list(zip(raw[::2], raw[1::2], strict=True))


def boxes(path, kind="obj"):
    return [tuple(map(float, v.split("/"))) for k, v in props(path) if k == "sim/exclude_"+kind]


def inside(point, rects):
    lat, lon = point
    return any(w < lon < e and s < lat < n for w, s, e, n in rects)


@pytest.fixture
def xp(tmp_path, monkeypatch):
    root = tmp_path/"X-Plane 12"
    for name in ("Custom Scenery", "Output", "Resources/plugins"):
        (root/name).mkdir(parents=True)
    (root/install.EXECUTABLE).parent.mkdir(parents=True, exist_ok=True)
    (root/install.EXECUTABLE).touch()
    (root/"Custom Scenery"/"scenery_packs.ini").write_bytes(INI)
    monkeypatch.setattr(install, "_running", lambda: False)
    return root


def ini(root):
    return (root/"Custom Scenery"/"scenery_packs.ini").read_bytes()


def folder(root):
    return root/"Custom Scenery"/pack.NAME


# Coverage


def test_rectangles_cover_every_mapped_cell_and_nothing_else():
    rows = {**block(MMMX, 7, 4), MMMX.row+1: [(MMMX.col, MMMX.col+6, 1), (MMMX.col+9, MMMX.col+9, 2)]}
    tiles, cells = layer.rectangles([grid(rows)])
    assert cells == 29 and sum(map(len, tiles.values())) <= 6
    rects = sum(tiles.values(), [])
    for r in range(-1, 5):
        for c in range(-1, 12):
            cell = Cell(MMMX.row+r, MMMX.col+c)
            mapped = any(a <= cell.col <= b for a, b, _ in rows.get(cell.row, ()))
            assert inside((cell.lat, cell.lon), rects) == mapped


@pytest.mark.parametrize("place", [(18.9999, -98.0001), (-33.0001, 151.0001), (59.9999, 10.0001), (0.0001, 0.0001)])
def test_areas_across_a_degree_line_stay_in_their_own_tile(place):
    corner = Cell.at(*place)
    start = Cell(corner.row-1, corner.col-1)
    tiles, _ = layer.rectangles([grid(block(start, 3, 3))])
    assert len(tiles) >= 2
    for (lat, lon), rects in tiles.items():
        assert layer.overlay((lat, lon), rects)
        for w, s, e, n in rects:
            assert lon-1e-9 <= w < e <= lon+1+1e-9 and lat-1e-9 <= s < n <= lat+1+1e-9
    area = sum((e-w)*(n-s) for rects in tiles.values() for w, s, e, n in rects)
    assert area == pytest.approx(9*STEP*cell_width(start.row))


def test_current_survey_can_withdraw_a_built_in_hint():
    base = grid(block(MMMX, 5, 1))
    now = int(time.time())
    count = 2
    offsets = b"".join(OFFSET.pack(0 if r <= MMMX.row else count) for r in range(NROWS+1))
    survey = NS(_data=HEADER.pack(b"G3S1", now-9, now+9, count)+offsets
                    + RUN.pack(MMMX.col, MMMX.col+1, Region.OUTSIDE.value)
                    + RUN.pack(MMMX.col+7, MMMX.col+7, Region.INTERIOR.value))
    tiles, cells = layer.rectangles([survey, base])
    assert cells == 4
    rects = sum(tiles.values(), [])
    assert [inside((MMMX.lat, MMMX.lon+k*cell_width(MMMX.row)), rects) for k in range(9)] == [
        False, False, True, True, True, False, False, True, False]


def test_shipped_map_hides_the_buildings_around_the_airport_hotel():
    grid = SurfaceIndex.bundled()
    if grid is None:
        pytest.skip("Needs the coverage map")
    tiles, cells = layer.rectangles([grid])
    assert cells > 6_000_000 and len(tiles) > 1000
    assert inside((19.43544, -99.0853), tiles[19, -100])
    assert not inside((19.6, -99.75), tiles[19, -100])      # rural
    assert max(map(len, tiles.values())) < 500
    text = layer.overlay((19, -100), tiles[19, -100])
    for kind in (b"obj", b"fac", b"for"):
        assert text.count(b"sim/exclude_"+kind) == len(tiles[19, -100])
    assert b"exclude_net" not in text and b"exclude_bch" not in text


# Life cycle


def test_streaming_start_registers_the_layer_below_the_airports(xp):
    grids = [grid(block(MMMX))]
    state = layer.arm(xp, True, grids=grids)
    assert state == layer.Layer(1, 6, True)
    lines = ini(xp).split(b"\r\n")
    at = lines.index(ENTRY)
    assert lines[at-1].endswith(b"Some Library/") and lines[at+1].endswith(b"03-vfr/")
    assert b"\r\n".join(lines[:at]+lines[at+1:]) == INI
    backup, = (xp/"Output"/pack.BACKUPS).iterdir()
    assert (backup/"scenery_packs.ini").read_bytes() == INI
    path = folder(xp)/dsf.relative((19, -100))
    assert inside((MMMX.lat, MMMX.lon), boxes(path))
    assert boxes(path) == boxes(path, "fac") == boxes(path, "for")
    written = path.stat().st_mtime_ns
    # Nothing to do on the next start.
    assert layer.arm(xp, True, grids=grids) == state
    assert path.stat().st_mtime_ns == written
    assert len(list((xp/"Output"/pack.BACKUPS).iterdir())) == 1


def test_roads_follow_the_same_coverage_and_only_change_on_restart(xp, monkeypatch):
    # Two separated strips crossing a tile edge. Never bridge the unmapped gap.
    corner = Cell.at(18.9999, -98.0001)
    rows = {corner.row+i: [(corner.col-2, corner.col+2, 1)] for i in (-1, 0, 2)}
    grids = [grid(rows)]
    layer.arm(xp, True, grids=grids)
    nav = folder(xp)/layer.NAV
    original = {p: p.read_bytes() for p in nav.glob("*/*.dsf")}
    order = ini(xp)
    assert len(original) > 1 and not any(boxes(p, "net") for p in original)

    roads = layer.arm(xp, True, grids=grids, hide_roads=True)
    assert roads.active and ini(xp) == order and set(nav.glob("*/*.dsf")) == set(original)
    assert "roads, street lamps and traffic" in roads.notice
    for path in original:
        assert boxes(path, "net") == boxes(path) == boxes(path, "fac") == boxes(path, "for")
        assert boxes(path, "net")
    gap = Cell(corner.row+1, corner.col)
    assert not any(inside((gap.lat, gap.lon), boxes(p, "net")) for p in original)
    # An edit in flight cannot remove a layer X-Plane has already loaded.
    monkeypatch.setattr(install, "_running", lambda: True)
    assert layer.arm(xp, True, grids=grids) == roads
    assert all(boxes(p, "net") for p in original)
    monkeypatch.setattr(install, "_running", lambda: False)
    layer.arm(xp, True, grids=grids)
    assert ini(xp) == order and all(p.read_bytes() == data for p, data in original.items())


def test_roads_can_be_hidden_while_keeping_original_buildings(xp):
    grids = [grid(block(MMMX))]
    state = layer.arm(xp, True, grids=grids, auto_buildings=False, hide_roads=True)
    assert "roads" in state.notice and "buildings" not in state.notice
    path = folder(xp)/dsf.relative((19, -100))
    assert {k for k, _ in props(path) if k.startswith("sim/exclude_")} == {"sim/exclude_net"}
    assert inside((MMMX.lat, MMMX.lon), boxes(path, "net"))
    assert layer.arm(xp, True, grids=grids, auto_buildings=False) is None
    assert not folder(xp).exists() and ini(xp) == INI
    assert layer.arm(xp, False, grids=grids, hide_roads=True) is None
    assert not folder(xp).exists() and ini(xp) == INI


def test_originals_return_without_streaming_and_in_one_rename(xp, monkeypatch):
    grids = [grid(block(MMMX))]
    layer.arm(xp, True, grids=grids)
    monkeypatch.setattr(install, "_running", lambda: True)
    before = ini(xp)
    assert not layer.withdraw(xp)
    assert (folder(xp)/layer.NAV).is_dir()          # X-Plane has it open
    monkeypatch.setattr(install, "_running", lambda: False)
    assert layer.withdraw(xp) and layer.withdraw(xp)
    assert not (folder(xp)/layer.NAV).exists() and (folder(xp)/layer.OFF).is_dir()
    assert ini(xp) == before
    assert layer.arm(xp, True, grids=grids).active and (folder(xp)/layer.NAV).is_dir()
    # Apply in Settings registers it, but only streaming brings the models.
    assert not layer.arm(xp, True, active=False, grids=grids).active
    assert (folder(xp)/layer.OFF).is_dir()


def test_opting_out_restores_the_exact_order(xp):
    layer.arm(xp, True, grids=[grid(block(MMMX))])
    assert layer.arm(xp, False) is None
    assert ini(xp) == INI and not folder(xp).exists()
    assert layer.arm(xp, False) is None


def test_a_new_map_replaces_the_files(xp):
    layer.arm(xp, True, grids=[grid(block(MMMX))])
    tokyo = Cell.at(35.68, 139.76)
    assert layer.arm(xp, True, grids=[grid(block(tokyo, 4, 4))]) == layer.Layer(1, 16, True)
    assert not (folder(xp)/dsf.relative((19, -100))).exists()
    assert inside((tokyo.lat, tokyo.lon), boxes(folder(xp)/dsf.relative((35, 139))))
    assert not [p for p in (xp/"Output").iterdir() if p.name.startswith(".ao")]


def test_running_simulator_is_never_touched(xp, monkeypatch):
    monkeypatch.setattr(install, "_running", lambda: True)
    with pytest.raises(install.SetupError, match="before X-Plane"):
        layer.arm(xp, True, grids=[grid(block(MMMX))])
    assert ini(xp) == INI and not folder(xp).exists()
    monkeypatch.setattr(install, "_running", lambda: False)
    layer.arm(xp, True, active=False, grids=[grid(block(MMMX))])
    monkeypatch.setattr(install, "_running", lambda: True)
    assert not layer.arm(xp, True, grids=[grid(block(MMMX, 9, 9))]).active
    assert layer.arm(xp, False) is not None and folder(xp).exists()


@pytest.mark.parametrize("change", ["extra", "edited", "missing", "marker", "nested"])
def test_foreign_or_edited_files_are_left_alone(xp, change):
    layer.arm(xp, True, grids=[grid(block(MMMX))])
    path = folder(xp)/dsf.relative((19, -100))
    if change == "extra":
        (path.parent/"+19-098.txt").write_text("mine")
    elif change == "edited":
        path.write_bytes(b"my own exclusions")
    elif change == "missing":
        path.unlink()
    elif change == "marker":
        (folder(xp)/layer.MARKER).write_text("{}")
    else:
        (folder(xp)/"objects").mkdir()
    before = ini(xp), sorted(p.name for p in folder(xp).rglob("*"))
    for enabled in (True, False):
        with pytest.raises(install.SetupError):
            layer.arm(xp, enabled, grids=[grid(block(MMMX, 5, 5))])
    assert (ini(xp), sorted(p.name for p in folder(xp).rglob("*"))) == before


def test_user_disabled_entry_and_missing_airports(xp):
    path = xp/"Custom Scenery"/"scenery_packs.ini"
    path.write_bytes(INI+b"SCENERY_PACK_DISABLED "+pack.ENTRY.encode()+b"\r\n")
    with pytest.raises(install.SetupError, match="disabled"):
        layer.arm(xp, True, grids=[grid(block(MMMX))])
    path.write_bytes(INI.replace(b"SCENERY_PACK *GLOBAL_AIRPORTS*\r\n", b""))
    with pytest.raises(install.SetupError, match="Global Airports"):
        layer.arm(xp, True, grids=[grid(block(MMMX))])
    assert not folder(xp).exists()


@pytest.mark.parametrize("where", ["top", "bottom", "good"])
def test_entry_moves_only_when_the_order_stops_it_from_working(xp, where):
    lines = INI.decode().splitlines(keepends=True)
    entry = ENTRY.decode()+"\r\n"
    # X-Plane lists an unknown pack first. That would reach the airports.
    at = dict(top=4, bottom=len(lines), good=6)[where]
    raw = "".join(lines[:at]+[entry]+lines[at:]).encode()
    new = layer.ordered(raw)
    names = [name for _, _, name in pack.entries(new)]
    i = names.index(pack.ENTRY.rstrip("/"))
    assert names.index("*GLOBAL_AIRPORTS*") < i < names.index(f"Custom Scenery/{AMERICA}03-vfr")
    assert (new == raw) == (where == "good")
    assert layer.ordered(new) == new


def test_airport_in_a_lower_pack_keeps_its_buildings(xp):
    nav = xp/"Custom Scenery"/(AMERICA+"09-scenery")/"Earth nav data"
    nav.mkdir(parents=True)
    (nav/"apt.dat").write_bytes(
        b"I\n1200 Version\n1 0 0 0 TEST Lower\n130 Boundary\n"
        + b"".join(b"%d %.6f %.6f\n" % (tag, MMMX.lat+a, MMMX.lon+b)
                   for tag, a, b in ((111, 0, 0), (111, .001, 0), (113, 0, .001))) + b"99\n")
    grids = [grid(block(Cell(MMMX.row-10, MMMX.col-10), 21, 21))]
    state = layer.arm(xp, True, grids=grids)
    path = folder(xp)/dsf.relative((19, -100))
    rects = boxes(path)
    layer.arm(xp, True, grids=grids, hide_roads=True)
    assert boxes(path, "net") == rects
    assert state.cells < 21*21 and not inside((MMMX.lat, MMMX.lon), rects)
    assert not inside((MMMX.lat, MMMX.lon+4*cell_width(MMMX.row)), rects)
    assert inside((MMMX.lat, MMMX.lon+8*cell_width(MMMX.row)), rects)
    assert inside((MMMX.lat+8*STEP, MMMX.lon), rects)


def test_previous_layer_moves_to_the_backups(xp):
    pack.arm(xp, True, planned=(MMMX.lat, MMMX.lon))
    old = json.loads((folder(xp)/layer.MARKER).read_bytes())
    assert old["version"] == 2
    state = layer.arm(xp, True, grids=[grid(block(MMMX))])
    assert state.active and ini(xp).count(pack.ENTRY.encode()) == 1
    moved, = (xp/"Output"/pack.BACKUPS).glob(f"*/{pack.NAME}")
    assert json.loads((moved/layer.MARKER).read_bytes()) == old
    assert layer.arm(xp, False) is None and ini(xp) == INI


def test_supervisor_reads_the_road_choice_only_for_visible_3d(xp, monkeypatch):
    from autoortho.photogrammetry import supervisor

    monkeypatch.setattr(layer, "coverage", lambda: [grid(block(MMMX))])
    monkeypatch.setattr(install, "status", lambda path: "ready")
    photo = NS(enabled=True, show_models=True, auto_buildings=False, hide_roads="on")
    mount = NS(cfg=NS(photogrammetry=photo, paths=NS(xplane_path=str(xp))), mount_workers=())
    path = folder(xp)/dsf.relative((19, -100))
    parent = supervisor.prepare(mount)
    try:
        assert parent.layer and parent.layer.active
        assert boxes(path, "net") and not boxes(path)
        assert "street lamps" in parent.building_notice and "buildings" not in parent.building_notice
    finally:
        parent.sock.close()

    photo.show_models = False
    parent = supervisor.prepare(mount)
    try:
        assert parent.layer is None and ini(xp) == INI and not folder(xp).exists()
    finally:
        parent.sock.close()
    photo.show_models = True
    monkeypatch.setattr(install, "status", lambda path: "missing")
    assert supervisor.prepare(mount) is None and not folder(xp).exists()


def test_road_edit_does_not_change_the_live_workers_options(xp, monkeypatch):
    from autoortho.photogrammetry import supervisor

    # The planner treats every change in the control options as new demand.
    messages = []
    monkeypatch.setattr(supervisor, "channel", lambda: NS(sendto=lambda data, peer: messages.append(data)))
    photo = NS(enabled=True, hide_roads=False)
    parent = supervisor.Supervisor(NS(cfg=NS(photogrammetry=photo, paths=NS(xplane_path=str(xp)))))
    parent.observer = supervisor.Observer(1)
    parent.boot, parent.peer = bytes(16), ("127.0.0.1", 1)
    parent._control(.1, False)
    photo.hide_roads = True
    parent._control(.2, False)
    before, after = [supervisor.unpack(data, parent.boot)["options"] for data in messages]
    assert before == after and "hide_roads" not in after


def test_supervisor_gives_the_buildings_back_after_streaming(xp, monkeypatch):
    from autoortho.photogrammetry import supervisor
    from autoortho.photogrammetry.options import Options
    monkeypatch.setattr(layer, "coverage", lambda: [grid(block(MMMX))])
    monkeypatch.setattr(install, "status", lambda path: "ready")
    cfg = NS(photogrammetry=Options(enabled=True), paths=NS(xplane_path=str(xp)))
    mount = NS(cfg=cfg, mount_workers=())
    parent = supervisor.prepare(mount)
    try:
        assert parent.layer.active and parent.building_focus is None
        assert "hidden where 3D" in parent.building_notice
        assert (folder(xp)/layer.NAV).is_dir()
        parent._withdraw()
        assert (folder(xp)/layer.OFF).is_dir()
    finally:
        parent.sock.close()
    # Mounting can fail between the preparation and the start.
    parent = supervisor.prepare(mount)
    assert parent.layer.active and (folder(xp)/layer.NAV).is_dir()
    parent.stop()
    assert (folder(xp)/layer.OFF).is_dir()
    monkeypatch.setattr(install, "_running", lambda: True)
    parent = supervisor.prepare(mount)
    try:
        assert not parent.layer.active and "Restart X-Plane" in parent.building_notice
    finally:
        parent.sock.close()
    monkeypatch.setattr(install, "_running", lambda: False)
    cfg.photogrammetry = Options(enabled=False)
    assert supervisor.prepare(mount) is None
    assert ini(xp) == INI and not folder(xp).exists()
