"""Automatic region detection and reversible building-layer integration, offline."""
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time

import numpy as np
from PIL import Image
import pytest
import shapely

from autoortho.photogrammetry import buildings, protocol as wire, install, store
from autoortho.photogrammetry import building_dsf as dsf, building_pack as pack, building_regions as regions
from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.options import Options
from tools.photogrammetry.packet_fixture import city_blocks


def wait_for(root, token, expected):
    until = time.monotonic()+3
    while buildings.phase(token, root) != expected:
        assert time.monotonic() < until, f"Never reached plugin phase {expected}"
        time.sleep(.02)


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"),
                    reason="SDK fixture required")
def test_plugin_gives_only_one_early_window_isolated_from_late_or_foreign_workers(tmp_path):
    from tools.photogrammetry.host import Host
    token = os.urandom(16)
    assert buildings.phase(token, tmp_path) == buildings.OFF
    with Host(tmp_path, menu=True) as host:
        endpoint = host.base/"endpoint.bin"
        wire.atomic(endpoint, wire.ENDPOINT.pack(wire.ENDPOINT_MAGIC, token, 27000, os.getpid()))
        wait_for(tmp_path, token, buildings.STARTING)
        assert buildings.phase(os.urandom(16), tmp_path) == buildings.OFF
        host.plugin.XPluginReceiveMessage(0, 102, None)
        wait_for(tmp_path, token, buildings.LOCKED)
        host.plugin.XPluginDisable()
        wait_for(tmp_path, token, buildings.OFF)
        assert host.plugin.XPluginEnable()
        wait_for(tmp_path, token, buildings.LOCKED)
        other = os.urandom(16)
        wire.atomic(endpoint, wire.ENDPOINT.pack(wire.ENDPOINT_MAGIC, other, 27000, os.getpid()))
        wait_for(tmp_path, other, buildings.LOCKED)
        assert buildings.phase(token, tmp_path) == buildings.OFF
    assert buildings.phase(other, tmp_path) == buildings.OFF


CELL = Cell.at(19.435, -99.085)
TILE = (19, -100)
LAYER = "simHeaven_X-WORLD-Pro_America-08-footprints"
INI = (b"\xef\xbb\xbfI\r\n1000 Version\r\nSCENERY\r\n\r\n# preserve this line\n"
       b"SCENERY_PACK_DISABLED Custom Scenery/Other/\r\n"
       b"SCENERY_PACK *GLOBAL_AIRPORTS*\r\n" +
       f"SCENERY_PACK Custom Scenery/{LAYER}/\r\n".encode() +
       b"SCENERY_PACK Custom Scenery/z_ao_stream_xp12/")
TOOL = Path(__file__).resolve().parents[1]/"lib"/{
    "win32": "windows/DSFTool.exe", "darwin": "macos/DSFTool", "linux": "linux/DSFTool",
}[sys.platform]


def lots(shift=0, cell=CELL, size=(18, 18)):
    return [dsf.Placement("obj", (cell.offset((x-7.5+shift)*cell.size[0]/16,
                                              (z-7.5)*cell.size[1]/16)[::-1],), size)
            for x in range(16) for z in range(16)]


def make_dsf(placements=(), elevation=None, commands=None, *, tile=TILE):
    """Tiny local DSF with ordinary house objects or post-centred ground."""
    props = dsf.overlay(tile, ())
    header = props[:12+struct.unpack_from("<I", props, 16)[0]]
    atom = dsf._atom
    objects = b""
    if placements:
        width, depth = placements[0].size
        objects = f"simheaven/houses/house_{width}x{depth}.obj\0".encode()
    names = b"elevation\0" if elevation is not None else b""
    defs = atom(b"DEFN", atom(b"TERT")+atom(b"OBJT", objects)+atom(b"POLY")+atom(b"NETW")+atom(b"DEMN", names))
    geo = cmd = dem = b""
    if placements:
        coords = np.array([(*p.points[0], p.heading) for p in placements])
        lat, lon = tile
        coords = np.rint((coords-[lon, lat, 0])*[65535, 65535, 65535/360]).astype("<u2")
        pool = struct.pack("<IB", len(coords), 3)+b"".join(b"\0"+v.tobytes() for v in coords.T)
        geo = atom(b"POOL", pool)+atom(b"SCAL", struct.pack("<6f", 1., lon, 1., lat, 360., 0.))
        cmd = struct.pack("<BHBBBHH", 1, 0, 3, 0, 8, 0, len(coords))
    if elevation is not None:
        info = struct.pack("<BBHIIff", 1, 2, 5, 601, 601, 1., 0.)
        grid = np.full((601, 601), elevation, "<i2").tobytes()
        dem = atom(b"DEMS", atom(b"DEMI", info)+atom(b"DEMD", grid))
    body = header+defs+atom(b"GEOD", geo)+dem+atom(b"CMDS", cmd if commands is None else commands)
    return body+dsf._footer(body)


def ini(root):
    return root/"Custom Scenery"/"scenery_packs.ini"


def managed(root):
    return root/"Custom Scenery"/pack.NAME


def target(root):
    return managed(root)/dsf.relative(TILE)


def native(root):
    return root/"Global Scenery"/"X-Plane 12 Global Scenery"/dsf.relative(TILE)


def layer(root):
    return root/"Custom Scenery"/LAYER/dsf.relative(TILE)


@pytest.fixture
def xp(tmp_path, monkeypatch):
    root = tmp_path/"Test X-Plane"
    (root/"Resources"/"plugins").mkdir(parents=True)
    (root/install.EXECUTABLE).parent.mkdir(parents=True, exist_ok=True)
    (root/install.EXECUTABLE).touch()
    layer(root).parent.mkdir(parents=True)
    layer(root).write_bytes(make_dsf(lots()))
    ini(root).write_bytes(INI)
    apt = root/"Global Scenery"/"Global Airports"/"Earth nav data"/"apt.dat"
    apt.parent.mkdir(parents=True)
    apt.write_bytes(b"I\n1200 Airport\n1 0 0 0 TEST Far\n130 Boundary\n"
                    b"111 47.1 2.1\n111 47.11 2.1\n113 47.1 2.11\n99\n")
    native(root).parent.mkdir(parents=True)
    native(root).write_bytes(make_dsf(elevation=15))
    pref = root/"Output"/"preferences"/"Freeflight.prf"
    pref.parent.mkdir(parents=True)
    pref.write_text("_time "+json.dumps(dict(local_time=dict(latitude=CELL.lat, longitude=CELL.lon))))
    monkeypatch.setattr(install, "_running", lambda: False)
    return root


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN")
                    or not shutil.which("openssl"), reason="Loopback SDK host and OpenSSL required")
@pytest.mark.parametrize("end", ["disable", "flight-and-hide"])
def test_first_visit_plugin_worker_and_loopback_packets(xp, end):
    """A real worker and plugin. No saved model, prior flight, camera or external server."""
    from tools.photogrammetry.host import Host
    from tools.photogrammetry.simulator.control import Parent, Pressure
    at = pack.arm(xp, True)
    (xp/"local.json").write_text(json.dumps(dict(centre=at, msl=15, latency_ms=3, refuse=0, blocks=True)))
    blank = target(xp).read_bytes()
    assert blank == dsf.overlay(TILE, ())
    assert not (xp/"Output"/install.NAME/"tiles").exists()
    with Host(xp, menu=True) as host, Parent(xp, xp, "packets", Options(enabled=True), Pressure()) as parent:
        parent.building_focus = at
        # The menu need not be delivering any flight-loop callbacks.
        deadline = time.monotonic()+12
        while time.monotonic() < deadline:
            status = parent.poll()
            if status.get("building_exclusions"):
                break
            time.sleep(.05)
        assert status.get("building_exclusions") == 256, (
            status.get("building_status"), status.get("prepare_error"), status.get("requests"),
            (xp.parent/"worker.log").read_text()[-850:])
        assert target(xp).read_bytes().count(b"sim/exclude_obj") == 256
        assert not host.stats["loads"] and not host.stats["probes"]
        published = target(xp).read_bytes()
        host.plugin.XPluginReceiveMessage(0, 104, None)
        time.sleep(.3)
        assert target(xp).read_bytes() == published
        if end == "flight-and-hide":
            # Verify the regular camera pipeline still consumes prepared
            # packets, draws instances and clears on live hide.
            (xp/"Log.txt").write_bytes(logged(pack.ENTRY))
            host.camera(*at, agl=350, speed=0)
            host.terrain(CELL, [15.]*225)

            def drive(until):
                deadline = time.monotonic()+12
                while time.monotonic() < deadline:
                    host.step(1/30)
                    while host.stats["pending"]:
                        host.finish()
                    state = parent.poll()
                    if until(state):
                        return state
                    time.sleep(.015)
                raise AssertionError((host.stats, state.get("message"), state.get("building_status")))

            active = drive(lambda state: state.get("active") and "logged the layer" in
                           state.get("building_status", ""))
            assert host.stats["instances"] and active["ahead_hits"] and not host.stats["errors"]
            assert active["building_exclusions"] == 256 and target(xp).read_bytes() == published
            parent.mount.cfg.photogrammetry = Options(enabled=True, show_models=False)
            drive(lambda state: not state["active"] and not state["building_exclusions"])
            assert not host.stats["instances"]
        else:
            host.plugin.XPluginDisable()
        deadline = time.monotonic()+3
        while target(xp).read_bytes() != blank:
            assert time.monotonic() < deadline
            time.sleep(.05)
    assert target(xp).read_bytes() == blank


def nothing():
    pass


@pytest.fixture
def city():
    data = io.BytesIO()
    Image.new("RGB", (16, 16), "grey").save(data, format="JPEG")
    raw = city_blocks(CELL, "", data.getvalue(), 15)
    grid = regions.terrain(CELL, {TILE: (np.full((601, 601), 15, "<i2"), 1., 0.)})
    return regions._packet_mesh(CELL, [raw], grid, None, nothing), grid, raw


def test_buildings_match_only_the_supported_geometry(city):
    parts, ground, _ = city
    found = regions.matches(CELL, parts, ground, list(enumerate(lots())), None)
    assert len(found) == 256
    assert not regions.matches(CELL, parts, ground, list(enumerate(lots(.5))), None)
    assert not regions.matches(CELL, parts, ground, list(enumerate(lots())), shapely.box(-500, -500, 500, 500))


def test_skip_slopes_low_surfaces_roofs_without_walls_and_walls_without_roofs(city):
    parts, ground, _ = city
    triangles = np.concatenate(parts)
    flat = np.ptp(triangles[:, :, 1], axis=1) < 1.
    candidates = list(enumerate(lots()))
    for surface in (triangles[flat], triangles[~flat], triangles * np.array([1., .1, 1.])):
        assert not regions.matches(CELL, [surface], ground, candidates, None)
    slope = triangles.copy()
    slope[:, :, 1] = slope[:, :, 0]*.02+12
    assert not regions.matches(CELL, [slope], ground, candidates, None)


def test_partial_airport_mask_rejects_whole_intersecting_lots(city):
    parts, ground, _ = city
    mask = shapely.box(-400, -400, 0, 400)
    found = regions.matches(CELL, parts, ground, list(enumerate(lots())), mask)
    assert len(found) == 128 and min(found) == 128


def test_grouped_corner_adjacent_object_and_isolated_matches_are_vetoes():
    ps = lots()[:12]
    at = CELL.lat, CELL.lon
    near = ps[3].points[0]
    corner = dsf.Placement("", (near, (-99., 19.)))
    assert not regions.regions(ps, [1, 2], at, nothing)
    assert len(regions.regions(ps, range(12), at, nothing)) == 12
    z = regions.regions(ps+[corner], range(12), at, nothing)
    assert len(z) == 11 and all((e.lon, e.lat) != near for e in z)
    assert not regions.regions(ps, [0, 1, 8, 9], at, nothing)


def test_facade_corners_and_unknown_polygons(city):
    parts, ground, _ = city
    p = lots()[67]
    x, y = p.points[0]
    outline = tuple((x+a*7/CELL.size[0]*CELL.width, y+b*7/CELL.size[1]*CELL.height)
                    for a, b in [(-1, -1), (1, -1), (1, 1), (-1, 1)])
    fac = dsf.Placement("fac", outline)
    assert regions.matches(CELL, parts, ground, [(0, fac)], None) == [0]
    ps = [fac, *lots()[68:72]]
    assert any(z.kind == "fac" for z in regions.regions(ps, range(len(ps)), (CELL.lat, CELL.lon), nothing))
    veto = dsf.Placement("", outline)
    zones = regions.regions(ps+[veto], range(len(ps)), (CELL.lat, CELL.lon), nothing)
    assert not any(z.kind == "fac" for z in zones)


@pytest.mark.parametrize("height", [-32000, 0, 8000])
def test_unresolved_terrain_is_never_used(height):
    with pytest.raises(ValueError):
        regions.terrain(CELL, {TILE: (np.full((601, 601), height, "<i2"), 1., 0.)})


def test_dsf_ground_is_read_south_to_north_and_bounded():
    y = np.arange(601)
    posts = np.repeat(y[:, None], 601, axis=1)
    grid = regions.terrain(CELL, {TILE: (posts, 1., 0.)})
    assert grid.heights[0] > grid.heights[-1]
    assert grid.centre == pytest.approx((CELL.lat-19)*600)
    with pytest.raises(ValueError):
        regions.terrain(Cell.at(19.001, -99.4), {TILE: (posts, 1., 0.)})


def test_cold_survey_requires_complete_packets_and_never_writes_mesh_files(xp, city):
    from autoortho.photogrammetry import airports
    at = pack.arm(xp, True)
    plan = pack.inspect(xp)
    with store.Store(xp, 16 << 20, free_space=0) as files:
        db = airports.Airports([p for p, _ in plan.airports], files.index)
        assert not regions.survey(plan, db, files, at, 1, {}, nothing).zones
        assert not regions.survey(plan, db, files, at, 1, {CELL: [b""]}, nothing).zones
        result = regions.survey(plan, db, files, at, 1, {CELL: [city[2]]}, nothing)
        assert len(result.zones) == result.tested == result.confirmed == 256
        assert not list(files.tiles.iterdir())
        assert files.used == store.CONTROL


def test_reader_matches_known_placements(xp):
    positions = dsf.placements(layer(xp), TILE, "xworld", (-100., 19., -99., 20.))
    assert len(positions) == 256
    assert all(row.kind == "obj" and row.size == (18, 18) for row in positions)
    np.testing.assert_allclose([r.points for r in positions], [r.points for r in lots()], atol=1/65535, rtol=0)
    assert not dsf.placements(layer(xp), TILE, "xworld", (-105., 17., -104., 18.))
    assert not any(r.kind for r in dsf.placements(layer(xp), TILE, "", (-100., 19., -99., 20.)))


@pytest.mark.parametrize("mode", [0, 1, 2, 3])
def test_pool_encodings(mode):
    # Exercise wrapped deltas and both literal and repeat runs.
    body = struct.pack("<4H", 65535, 2, 2, 2)
    if mode >= 2:
        body = b"\x01"+body[:2]+b"\x83"+body[2:4]
    values, size = dsf._plane(bytes([mode])+body, 0, 4)
    assert values.tolist() == ([65535, 1, 3, 5] if mode % 2 else [65535, 2, 2, 2])
    assert size == 1+len(body)


@pytest.mark.parametrize("bad", [b"\x04", b"\x02\x00", b"\x03\x85\0\0"])
def test_corrupt_pool_is_not_a_clearance(bad):
    with pytest.raises(ValueError):
        dsf._plane(bad, 0, 4)


def test_bad_commands_and_footer_block_the_whole_layer(xp):
    file = layer(xp)
    for data in (file.read_bytes()[:-1]+b"!", make_dsf(lots(), commands=b"\xff")):
        file.write_bytes(data)
        with pytest.raises(ValueError):
            dsf.placements(file, TILE, "xworld", (-100., 19., -99., 20.))


@pytest.mark.skipif(not TOOL.is_file(), reason="Bundled DSFTool required")
@pytest.mark.parametrize("empty", [False, True])
def test_overlay_is_accepted_by_dsftool_and_has_no_geometry(tmp_path, empty):
    zones = [] if empty else [dsf.Zone("obj", -99.5, 19.5), dsf.Zone("fac", -99.4, 19.4)]
    tile = -12, -78
    assert dsf.relative(tile).as_posix() == "Earth nav data/-20-080/-12-078.dsf"
    path = tmp_path/"out.dsf"
    path.write_bytes(dsf.overlay(TILE, zones))
    tool = TOOL
    if os.name == "posix" and not os.access(tool, os.X_OK):
        tool = Path(shutil.copyfile(tool, tmp_path/tool.name))
        tool.chmod(0o700)
    result = subprocess.run([tool, "--dsf2text", "out.dsf", "check.txt"], cwd=tmp_path,
                            capture_output=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0
    lines = (tmp_path/"check.txt").read_text().splitlines()
    assert lines[-1] == "# Result code: 0"
    assert [line for line in lines if line.startswith("PROPERTY sim/exclude_")] == [
        f"PROPERTY sim/exclude_{z.kind} {z.value()}" for z in sorted(zones)]
    assert not any(line.startswith(("BEGIN_", "OBJECT ", "NETWORK_", "PATCH_", "RASTER_")) for line in lines)


def zones():
    return [dsf.Zone("obj", *row.points[0]) for row in lots()[:3]]


def test_arm_is_idempotent_and_removal_preserves_later_edits(xp):
    assert pack.arm(xp, False) is None
    assert not managed(xp).exists()
    assert pack.arm(xp, True) == (CELL.lat, CELL.lon)
    before = ini(xp).read_bytes()
    listing = list(pack.entries(before))
    assert listing[1][2] == "*GLOBAL_AIRPORTS*"
    assert listing[2][1:] == (True, pack.ENTRY.rstrip("/"))
    assert listing[3][2] == "Custom Scenery/"+LAYER
    assert target(xp).read_bytes() == dsf.overlay(TILE, ())
    assert pack.arm(xp, True) == (CELL.lat, CELL.lon)
    assert ini(xp).read_bytes() == before
    backups = list((xp/"Output"/pack.BACKUPS).iterdir())
    assert len(backups) == 1 and (backups[0]/"scenery_packs.ini").read_bytes() == INI
    later = b"\r\nSCENERY_PACK_DISABLED Custom Scenery/Future/\r\n"
    ini(xp).write_bytes(before+later)
    pack.arm(xp, False)
    assert ini(xp).read_bytes() == INI+later
    assert not managed(xp).exists()


def test_simbrief_is_only_used_when_an_already_loaded_route_is_enabled(monkeypatch, xp):
    from types import SimpleNamespace
    stats = dict(simbrief_route_enabled=False, simbrief_route_snapshot={
        "origin": {"icao_code": "EDDF", "pos_lat": "50.0333", "pos_long": "8.5706"}})
    monkeypatch.setitem(sys.modules, "autoortho.aostats", SimpleNamespace(get_stat=stats.get))
    assert pack.departure() is None
    stats["simbrief_route_enabled"] = True
    assert pack.departure() == (50.0333, 8.5706)
    assert pack.arm(xp, True, planned=pack.departure()) == (50.0333, 8.5706)
    assert not target(xp).exists()
    assert len(list(managed(xp).rglob("*.dsf"))) == 2
    stats["simbrief_route_snapshot"]["origin"]["pos_lat"] = "NaN"
    assert pack.departure() is None
    pack.arm(xp, True)
    assert target(xp).exists()
    assert ini(xp).read_bytes().count(pack.ENTRY.encode()) == 1


@pytest.mark.parametrize("contents", [
    b"", b"not preferences", b"_airport MMMX", b"_time {", b"_time []",
    pytest.param(b"_time "+b" "*300_000, id="oversized"), b'_time {"local_time":{"latitude":0,"longitude":0}}',
    b'_time {"local_time":{"latitude":99,"longitude":8}}',
    b'_time {"local_time":{"latitude":true,"longitude":4}}',
    b'_time {"local_time":{"latitude":1,"longitude":NaN}}'])
def test_invalid_or_missing_focus_does_not_register_a_layer(xp, contents):
    prefs = xp/"Output"/"preferences"/"Freeflight.prf"
    prefs.write_bytes(contents)
    assert pack.arm(xp, True) is None
    assert ini(xp).read_bytes() == INI and not managed(xp).exists()


def test_no_registration_while_running_or_while_another_worker_owns_the_workspace(xp, monkeypatch):
    with store.Store(xp, 16 << 20) as _:
        with pytest.raises(install.SetupError, match="owns"):
            pack.arm(xp, True)
    monkeypatch.setattr(install, "_running", lambda: True)
    with pytest.raises(install.SetupError, match="Close X-Plane"):
        pack.arm(xp, True)
    assert ini(xp).read_bytes() == INI and not managed(xp).exists()


def test_runtime_publication_never_edits_order_and_retires_to_an_empty_overlay(xp, monkeypatch):
    pack.arm(xp, True)
    raw = ini(xp).read_bytes()
    blank = target(xp).read_bytes()
    plan = pack.inspect(xp)
    monkeypatch.setattr(install, "_running", lambda: True)
    pack.publish(xp, (), plan, zones(), nothing)
    assert ini(xp).read_bytes() == raw
    assert target(xp).read_bytes() == dsf.overlay(TILE, zones())
    pack.clear(xp)
    assert target(xp).read_bytes() == blank
    assert pack.inspect(xp) == plan
    assert ini(xp).read_bytes() == raw


def test_parent_cleanup_takes_the_workspace_lease(xp):
    pack.arm(xp, True)
    pack.publish(xp, (), pack.inspect(xp), zones(), nothing)
    with store.Store(xp, 16 << 20):
        with pytest.raises(install.SetupError):
            pack.after_worker(xp)
        assert b"sim/exclude_" in target(xp).read_bytes()
    pack.after_worker(xp)
    assert target(xp).read_bytes() == dsf.overlay(TILE, ())


def test_disabled_user_layer_stays_disabled(xp):
    pack.arm(xp, True)
    raw = ini(xp).read_bytes().replace(b"SCENERY_PACK "+pack.ENTRY.encode(),
                                      b"SCENERY_PACK_DISABLED "+pack.ENTRY.encode())
    ini(xp).write_bytes(raw)
    with pytest.raises(install.SetupError, match="disabled"):
        pack.arm(xp, True)
    assert ini(xp).read_bytes() == raw


@pytest.mark.parametrize("change", ["ini", "airport", "tile", "disabled", "extra", "marker", "foreign"])
def test_modified_priority_input_or_target_aborts_activation(xp, change):
    pack.arm(xp, True)
    plan = pack.inspect(xp)
    if change == "ini":
        ini(xp).write_bytes(ini(xp).read_bytes()+b"\nSCENERY_PACK Custom Scenery/New/\n")
    elif change == "disabled":
        ini(xp).write_bytes(ini(xp).read_bytes().replace(b"SCENERY_PACK "+pack.ENTRY.encode(),
                                                         b"SCENERY_PACK_DISABLED "+pack.ENTRY.encode()))
    elif change == "tile":
        layer(xp).write_bytes(make_dsf(lots()[:4]))
    elif change == "airport":
        plan.airports[0][0].write_bytes(b"updated")
    elif change == "extra":
        (managed(xp)/"private.txt").write_text("keep")
    elif change == "marker":
        (managed(xp)/pack.MARKER).write_text("{}")
    elif change == "foreign":
        target(xp).write_bytes(b"private DSF")
    before = target(xp).read_bytes(), ini(xp).read_bytes()
    with pytest.raises(install.SetupError):
        pack.publish(xp, (), plan, zones(), nothing)
    assert (target(xp).read_bytes(), ini(xp).read_bytes()) == before


def test_partly_written_pack_order_recovers_with_backup_proof_only(xp):
    raw = pack._ordered(INI)
    ini(xp).write_bytes(raw)
    with pytest.raises(install.SetupError):
        pack.arm(xp, True)
    backup = pack._backup(xp, INI, "install")
    (backup/"installed.sha256").write_bytes(pack._digest(raw).encode())
    pack.arm(xp, True)
    assert ini(xp).read_bytes() == raw
    assert target(xp).read_bytes() == dsf.overlay(TILE, ())


def test_failure_between_order_edit_and_pack_publication_rolls_back(xp, monkeypatch):
    rename = Path.rename

    def fail(path, dest):
        if dest == managed(xp):
            raise OSError("injected")
        return rename(path, dest)

    monkeypatch.setattr(Path, "rename", fail)
    with pytest.raises(OSError, match="injected"):
        pack.arm(xp, True)
    assert ini(xp).read_bytes() == INI and not managed(xp).exists()


def test_aborted_menu_and_failed_writes_leave_empty_overlays(xp, monkeypatch):
    pack.arm(xp, True)
    plan = pack.inspect(xp)
    calls = []

    def check():
        calls.append(1)
        if len(calls) >= 3:
            raise buildings.Closed

    with pytest.raises(buildings.Closed):
        pack.publish(xp, (), plan, zones(), check)
    assert not pack._owned(managed(xp))[1]
    write = pack.atomic

    def fail(path, data, durable=False):
        if path == target(xp):
            raise OSError("injected")
        return write(path, data, durable)

    monkeypatch.setattr(pack, "atomic", fail)
    with pytest.raises(OSError, match="injected"):
        pack.publish(xp, (), plan, zones(), nothing)
    assert target(xp).read_bytes() == dsf.overlay(TILE, ())


def test_linked_pack_file_is_not_modified(xp):
    pack.arm(xp, True)
    link = xp/"other.dsf"
    os.link(target(xp), link)
    before = link.read_bytes()
    with pytest.raises(install.SetupError):
        pack.arm(xp, False)
    assert link.read_bytes() == before == target(xp).read_bytes()
    assert pack.ENTRY.encode() in ini(xp).read_bytes()


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"),
                    reason="SDK fixture required")
@pytest.mark.parametrize("initial", [-1, 0, 1], ids=["unavailable", "first-load", "already-loading"])
def test_async_scenery_load_permanently_locks_the_layer(tmp_path, initial):
    from tools.photogrammetry.host import Host
    token = os.urandom(16)
    with Host(tmp_path, menu=True, scenery_loading=initial) as host:
        wire.atomic(host.base/"endpoint.bin", wire.ENDPOINT.pack(wire.ENDPOINT_MAGIC, token, 27000, os.getpid()))
        if not initial:
            wait_for(tmp_path, token, buildings.STARTING)
            host.plugin.XPluginReceiveMessage(77, 104, None)  # Foreign message.
            host.plugin.XPluginReceiveMessage(0, 102, 1)  # AI aircraft.
            host.step()
            assert buildings.phase(token, tmp_path) == buildings.STARTING
            host.stub.fake_scenery_state(1)
            for _ in range(100):
                host.step()
        wait_for(tmp_path, token, buildings.LOCKED)
        host.stub.fake_scenery_state(0)
        host.step()
        assert buildings.phase(token, tmp_path) == buildings.LOCKED
    assert buildings.phase(token, tmp_path) == buildings.OFF


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN")
                    or not shutil.which("openssl"), reason="Loopback SDK host and OpenSSL required")
@pytest.mark.parametrize("case", ["denied", "late", "disabled", "no-plugin", "no-buildings", "already-read"])
def test_aborted_or_ineligible_starts_do_not_publish_or_retry(xp, case):
    from tools.photogrammetry.host import Host
    from tools.photogrammetry.simulator.control import Parent, Pressure
    at = pack.arm(xp, True)
    if case == "no-buildings":
        layer(xp).write_bytes(make_dsf(lots()[:2]))
    if case == "already-read":
        (xp/"Log.txt").write_bytes(logged("Global Scenery/Global Airports/"))
    # Local fake upstream only. A denial at request 1 must stop the entire session.
    (xp/"local.json").write_text(json.dumps(dict(centre=at, msl=15, latency_ms=3, refuse=1, blocks=True)))
    options = Options(enabled=True, auto_buildings=case != "disabled")
    blank = target(xp).read_bytes()
    with Host(xp, menu=case != "late") as host, Parent(xp, xp, "packets", options, Pressure()) as parent:
        if case == "no-plugin":
            host.plugin.XPluginDisable()
        parent.building_focus = at
        parent.settle_endpoint()
        deadline = time.monotonic()+8
        while True:
            status = parent.poll()
            if case == "no-buildings":
                if "No supported building group" in status.get("building_status", ""):
                    break
            elif case == "already-read":
                if "already started" in status.get("building_status", ""):
                    break
            elif case != "denied" or status.get("provider_stop"):
                break
            assert time.monotonic() < deadline, status.get("building_status")
            time.sleep(.05)
        time.sleep(.25)
        status = parent.poll()
        if case == "denied":
            assert status["provider_stop"]["code"] == 403
            assert status["requests"] == 1
        else:
            assert not status["requests"] and not status.get("provider_stop")
        assert not status["building_exclusions"] and not status["building_request"]
        assert not host.stats["loads"] and not host.stats["probes"]
        assert target(xp).read_bytes() == blank


def test_detailed_evidence_needs_a_current_roof_in_the_same_cell(xp, city, monkeypatch):
    from autoortho.photogrammetry import airports
    at = pack.arm(xp, True)
    plan = pack.inspect(xp)
    raw = city[2]
    parts, ground = city[:2]
    triangles = np.concatenate(parts)
    flat = np.ptp(triangles[:, :, 1], axis=1) < 1.
    db = airports.Airports([p for p, _ in plan.airports], xp/"index")
    monkeypatch.setattr(regions, "existing", lambda *args: {CELL: object()})
    monkeypatch.setattr(regions, "_cached_mesh", lambda *args: (parts, ground))
    result = lambda **kw: regions.survey(plan, db, None, at, 7, {CELL: [raw]}, nothing, **kw)
    # The coarse version may have lost the walls, but it still has to show a roof.
    monkeypatch.setattr(regions, "_packet_mesh", lambda *args: [triangles[flat]])
    assert len(result().zones) == 256
    assert not result(max_level=16).zones
    assert not result(far_m=100).zones
    monkeypatch.setattr(regions, "_packet_mesh", lambda *args: [triangles[~flat]])
    assert not result().zones
    assert not regions.survey(plan, db, None, at, 7, {Cell.at(19.44, -99.06): [raw]}, nothing).zones
    assert not regions.survey(plan, db, None, at, 7, {}, nothing).zones


def test_worker_never_uses_incomplete_stale_or_partial_coverage():
    from types import SimpleNamespace as NS
    staged = NS(staged={CELL}, epoch=9, ahead={})
    node = NS(path="0"*16, resource=lambda: "part")
    staged.plan = lambda *args, **kw: [(node, 0)]
    assert not regions.prepared(staged, [CELL])
    staged.ahead["part"] = (b"bytes", CELL)
    assert regions.prepared(staged, [CELL]) == {CELL: (b"bytes",)}
    staged.ahead["part"] = (b"bytes", CELL.parent(15))
    assert not regions.prepared(staged, [CELL])
    staged.ahead["part"] = (b"bytes", CELL)
    staged.plan = lambda *args, **kw: [(node, 3)]
    assert not regions.prepared(staged, [CELL])
    assert not regions.prepared(staged, [CELL.parent(15)])


def test_weighted_roof_samples_do_not_flatten_a_pitched_roof(city):
    parts, ground, _ = city
    candidates = list(enumerate(lots()))
    xyz = np.concatenate(parts)
    flat = np.ptp(xyz[:, :, 1], axis=1) < 1.
    # A large triangle can have a high average while crossing the height
    # threshold through the centre of a lot.
    roofs = xyz[flat].copy()
    x = np.mean(roofs[0, :, 0])
    roofs[:, :, 1] = 4.6+.4*(roofs[:, :, 0]-x)
    assert not regions.matches(CELL, [roofs], ground, candidates, None, roof_only=True)


@pytest.mark.parametrize("change", ["different-departure", "range", "level", "epoch", "free-camera"])
def test_an_active_layer_is_bound_to_the_start_and_conditions_that_justified_it(xp, monkeypatch, change):
    from dataclasses import replace
    from types import SimpleNamespace as NS
    token = os.urandom(16)
    opts = Options(enabled=True).effective()
    at = pack.arm(xp, True)
    source = NS(epoch=1)
    view = NS(moving=True, flags=9, airport=0, aircraft_lat=at[0], aircraft_lon=at[1], lat=20., lon=-95.)
    s = NS(token=token, options=opts, stopping=False, denied=False, provider_stop=None, start=0.,
           builder=NS(xplane=xp, source=source, preparation=None), start_hint=None, gate=NS(blocks={}),
           store=NS(root=xp/"Output"/install.NAME), view=view)
    monkeypatch.setattr(buildings, "phase", lambda token, root: buildings.STARTING)

    def prepared(service):
        pack.publish(xp, (), pack.inspect(xp), zones(), nothing)
        service.count = 3
        service.tiles = {TILE}
        service.epoch, service.published_options = 1, opts
        if change == "range":
            s.options = replace(opts, far_m=5000)
        if change == "level":
            s.options = replace(opts, max_level=16)
        if change == "epoch":
            source.epoch = 2
        if change == "different-departure":
            view.aircraft_lat += .2

    monkeypatch.setattr(buildings.Service, "_survey", prepared)
    service = buildings.Service(s, at)
    try:
        deadline = time.monotonic()+3
        while not (service.count if change == "free-camera" else service.withdrawal and not service.count):
            assert time.monotonic() < deadline, service.message
            time.sleep(.01)
        assert service.thread.is_alive()  # Another airport may still be selected.
        if change == "free-camera":
            assert service.thread.is_alive() and service.count == 3 and not service.withdrawal
            assert target(xp).read_bytes() == dsf.overlay(TILE, zones())
        else:
            assert service.withdrawal
            assert service.count == 0
            assert target(xp).read_bytes() == dsf.overlay(TILE, ())
    finally:
        service.close()
    assert target(xp).read_bytes() == dsf.overlay(TILE, ())


@pytest.mark.parametrize("pool,definition", [(7, 0), (0, 1)])
def test_unresolved_placement_instructions_are_vetoes(xp, pool, definition):
    path = layer(xp)
    path.write_bytes(make_dsf(lots()[:1], commands=struct.pack("<BHBBBH", 1, pool, 3, definition, 7, 0)))
    with pytest.raises(ValueError, match="Missing placement"):
        dsf.placements(path, TILE, "xworld", (-100., 19., -99., 20.))


def test_priority_above_installed_legacy_overlays_and_no_other_packs():
    raw = INI.replace(LAYER.encode("ascii"), b"yAutoOrtho_Overlays")
    installed = pack._ordered(raw)
    assert installed.index(pack.ENTRY.encode()) < installed.index(b"yAutoOrtho_Overlays")
    assert pack._source("yAutoOrtho_Overlays") == "extracted"
    assert not pack._source("yAO_stream_xp11_overlays")
    assert pack._strip(installed, pack._line(installed)[0]) == raw
    no_overlay = INI.replace(LAYER.encode("ascii"), b"Unrelated")
    installed = pack._ordered(no_overlay)
    assert installed.index(pack.ENTRY.encode()) > installed.index(b"Unrelated")
    assert pack._strip(installed, pack._line(installed)[0]) == no_overlay


def test_a_lower_streamed_overlay_is_never_opened_even_to_check_if_it_exists(xp, monkeypatch):
    path = "Custom Scenery/yAO_stream_xp11_overlays"
    ini(xp).write_bytes(INI+f"\r\nSCENERY_PACK {path}/".encode())
    pack.arm(xp, True)
    plain = pack.plain

    def inspect_path(p, *args, **kw):
        assert xp/path not in (p, *p.parents)
        return plain(p, *args, **kw)

    monkeypatch.setattr(pack, "plain", inspect_path)
    with pytest.raises(install.SetupError, match="streamed overlay"):
        pack.inspect(xp, (xp/path,))


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"),
                    reason="Requires a plugin build")
def test_supervisor_only_registers_when_the_matching_plugin_and_setting_are_ready(xp):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import supervisor
    from autoortho.photogrammetry.surface_index import SurfaceIndex
    if SurfaceIndex.bundled() is None:
        pytest.skip("Needs the coverage map")
    cfg = NS(photogrammetry=Options(enabled=True), paths=NS(xplane_path=str(xp)))
    mount = NS(cfg=cfg, mount_workers=())
    assert supervisor.prepare(mount) is None
    assert ini(xp).read_bytes() == INI and not managed(xp).exists()
    install.change(xp)
    instance = supervisor.prepare(mount)
    try:
        # The map-wide layer has replaced the check of single buildings.
        assert instance.building_focus is None and instance.layer.active
        assert target(xp).read_bytes().count(b"sim/exclude_fac") > 1
    finally:
        instance.stop()
    cfg.photogrammetry = Options(enabled=True, auto_buildings=False)
    instance = supervisor.prepare(mount)
    try:
        assert instance.layer is None and ini(xp).read_bytes() == INI and not managed(xp).exists()
    finally:
        instance.stop()
    pack.arm(xp, True)
    install.change(xp, remove=True)
    assert not managed(xp).exists() and ini(xp).read_bytes() == INI


@pytest.mark.parametrize("dormant,requested,fresh,ready", [
    (True, True, True, True), (True, True, False, False),
    (False, True, True, False), (True, False, True, False)])
def test_startup_exception_is_limited_to_dormant_mounts_and_preserves_all_other_vetoes(
        xp, dormant, requested, fresh, ready):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import supervisor, coordination, admission
    mount = NS(cfg=NS(paths=NS(xplane_path=str(xp))), mount_workers=())
    instance = supervisor.Supervisor(mount)
    seen = []
    try:
        instance.observer = NS(observe=lambda _, sample: seen.append(sample))
        instance.senders = {1: 1}
        instance.slots = {1: 1}
        now = time.monotonic()
        instance.last = now if fresh else now-5
        instance.latest = {"building_request": requested}
        instance.building_focus = (CELL.lat, CELL.lon)
        values = dict.fromkeys(admission.VETOES, 0)
        values.update(startup=1, warm_images=1, live_network=1, row_writing=1)
        data = coordination.packet(instance.key, "sample", pid=1, dormant=dormant, sample=dict(
            at=now, recorded=now, sequence=1, generation=1, values=values))
        instance.sock.sendto(data, instance.sock.getsockname())
        deadline = now+1
        while not seen:
            assert time.monotonic() < deadline
            instance._receive()
        assert seen[0].values == dict(values, startup=0 if ready else 1)
    finally:
        instance.sock.close()


def test_disabling_after_interrupted_registration_requires_exact_backup(xp):
    raw = pack._ordered(INI)
    ini(xp).write_bytes(raw)
    pack.arm(xp, False)
    assert ini(xp).read_bytes() == raw
    backup = pack._backup(xp, INI, "install")
    (backup/"installed.sha256").write_bytes(pack._digest(raw).encode())
    pack.arm(xp, False)
    assert ini(xp).read_bytes() == INI
    pack.arm(xp, False)
    assert ini(xp).read_bytes() == INI and not managed(xp).exists()


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"),
                    reason="Requires a plugin build")
@pytest.mark.parametrize("case", ["modified-plugin", "off", "hidden", "modified-layer"])
def test_recover_from_previous_active_layer_without_trusting_foreign_files(xp, case):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import supervisor
    install.change(xp)
    pack.arm(xp, True)
    pack.publish(xp, (), pack.inspect(xp), zones(), nothing)
    plugin = xp/"Resources"/"plugins"/install.NAME/install.LIB
    if case == "modified-plugin":
        plugin.write_bytes(b"replaced plugin")
    if case == "modified-layer":
        target(xp).write_bytes(b"unrecognized layer")
    enabled = case not in ("off", "modified-layer")
    cfg = NS(photogrammetry=Options(enabled=enabled, show_models=case != "hidden"),
             paths=NS(xplane_path=str(xp)))
    instance = supervisor.prepare(NS(cfg=cfg, mount_workers=()))
    if instance:
        instance.stop()
    if case == "modified-layer":
        assert target(xp).read_bytes() == b"unrecognized layer"
        assert supervisor.status().get("building_status")
    else:
        assert ini(xp).read_bytes() == INI and not managed(xp).exists()
    if case == "modified-plugin":
        assert plugin.read_bytes() == b"replaced plugin"


def test_installed_stock_facades_are_individual_and_towers_and_blocks_are_vetoes():
    coords = np.array([[*p.points[0], 0.] for p in lots()[:4]])
    pool = (coords, np.ones(4, bool), 3)
    cmd = struct.pack("<BHBBBHHH", 1, 0, 3, 0, 13, 0, 0, 4)
    names = [
        (b"lib/g10/autogen/point_building_30x30_40.fac", "fac"),
        (b"lib/g10/autogen/urban_high_ireg_120.fac", "fac"),
        (b"lib/g10/autogen/point_radio_tower_30x30_200.fac", ""),
        (b"lib/g10/autogen/unknown_mixed.agb", ""),
        (b"lib/g10/autogen/other.ags", ""),
    ]
    for name, expected in names:
        for source in ("native", "extracted", ""):
            result, = dsf._commands(cmd, [pool], [], [name], source, nothing)
            assert result.kind == (expected if source else "")
            assert len(result.points) == 4
    with pytest.raises(ValueError, match="placement pool"):
        dsf._commands(cmd, [False], [], [names[0][0]], "native", nothing)


def test_separate_chains_never_validate_each_other_and_the_cap_keeps_complete_groups(monkeypatch):
    def house(x, z):
        return dsf.Placement("obj", (CELL.offset(x, z)[::-1],), (10, 10))
    at = CELL.lat, CELL.lon
    chains = [house(x, z) for z in (-210, 0, 210) for x in (-110, 0, 110)]
    assert regions.regions(chains, range(9), at, nothing) == []
    crowded = [house(x, z) for z in (-210, 0, 210) for x in (-20, 0, 8)]
    assert regions.regions(crowded, range(9), at, nothing) == []
    blocks = [house(x, z) for z in (-210, 0, 210) for x in (-25, 0, 25)]
    monkeypatch.setattr(dsf, "MAX_ZONES", 5)
    assert len(regions.regions(blocks, range(9), at, nothing)) == 3


def logged(prefix, tile=TILE):
    path = prefix+dsf.relative(tile).as_posix()
    return f"0:00:26.061 I/SCN: DSF load time: 120 for file {path} (0 tris, 0 skipped)\r\n".encode()


def test_log_is_an_optional_tile_specific_veto_not_permission(xp):
    tiles = [TILE, (18, -100)]
    assert not buildings._logged_tiles(xp, tiles)
    log = xp/"Log.txt"
    log.write_bytes(logged(pack.ENTRY, (18, -100)) + b"x"*(1 << 20)+b"\n"+
                    logged("Custom Scenery/Farm/") + logged(pack.ENTRY, (18, -99)) +
                    logged(pack.ENTRY, (18, -100)).replace(b"I/SCN:", b"I/XYZ:"))
    assert buildings._logged_tiles(xp, tiles) == {TILE}
    assert not buildings._logged_tiles(xp, tiles, managed=True)
    with log.open("ab") as stream:
        stream.write(logged("X:/Simulator/"+pack.ENTRY).replace(b"/Earth", b"\\Earth"))
    assert buildings._logged_tiles(xp, tiles, managed=True) == {TILE}


def test_layer_checks_replacement_capacity_without_reserving_or_deleting(xp, monkeypatch):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry.builder import COARSE_RESERVATION
    from autoortho.photogrammetry.options import MiB
    with store.Store(xp, 512*MiB) as files:
        before = files.used, files.reserved, files.trimmed
        service = buildings.Service.__new__(buildings.Service)
        s = NS(options=Options(enabled=True), store=files, graphics=256)
        service.session = s
        disk = NS(free=files.free_space+50*COARSE_RESERVATION)
        monkeypatch.setattr(buildings.shutil, "disk_usage", lambda root: disk)
        assert service._room(12)
        s.graphics = 16
        assert not service._room(12)
        s.graphics = 256
        files.limit = files.used+COARSE_RESERVATION
        assert service._room(1) and not service._room(2)
        disk.free = files.free_space+COARSE_RESERVATION-1
        assert not service._room(1)
        assert before == (files.used, files.reserved, files.trimmed)
        assert not files.reconciled
