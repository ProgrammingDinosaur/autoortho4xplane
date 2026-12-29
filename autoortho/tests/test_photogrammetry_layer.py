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


@pytest.fixture
def mount(xp, monkeypatch):
    from autoortho.photogrammetry.options import Options
    monkeypatch.setattr(install, "status", lambda _: "ready")
    monkeypatch.setattr(layer, "coverage", lambda: [grid(block(MMMX))])
    return NS(cfg=NS(photogrammetry=Options(enabled=True), paths=NS(xplane_path=str(xp))),
              mount_workers=(NS(pid=1),), _resource_limits=lambda: None)


@pytest.mark.parametrize("failure", ["channel", "opening", "limits", "thread", "spawn"])
def test_aborted_start_releases_the_layer_and_socket(xp, mount, monkeypatch, failure):
    from unittest.mock import Mock
    from autoortho.photogrammetry import opening, supervisor

    layer.arm(xp, True)  # Previous AutoOrtho was killed.
    channel = Mock()
    monkeypatch.setattr(supervisor, "channel", channel)
    fail = Mock(side_effect=RuntimeError("startup failed"))
    if failure == "channel":
        channel.side_effect = OSError("no endpoint")
    if failure == "opening":
        monkeypatch.setattr(opening, "Opening", fail)
    parent = supervisor.prepare(mount)
    if failure in ("channel", "opening"):
        assert parent is None
    elif failure == "spawn":
        monkeypatch.setattr(parent, "_spawn", fail)
        parent._run()
    else:
        if failure == "thread":
            monkeypatch.setattr(supervisor.threading.Thread, "start", fail)
        else:
            mount._resource_limits = fail
        with pytest.raises(RuntimeError, match="startup failed"):
            parent.start()
        parent.stop()  # The mount also cleans up. Never join an unstarted thread.
    if failure != "channel":
        channel.return_value.close.assert_called_once()
    assert not (folder(xp)/layer.NAV).exists()
    assert not supervisor.status().get("building_exclusions")
    assert "hidden where" not in supervisor.status().get("building_status", "")


@pytest.mark.parametrize("failure", ["map", "write", "order"])
def test_stale_layer_is_off_before_a_failed_refresh(xp, mount, monkeypatch, failure):
    from autoortho.photogrammetry import supervisor

    parent = supervisor.prepare(mount)
    monkeypatch.setattr(install, "_running", lambda: True)
    parent.stop()
    assert (folder(xp)/layer.NAV).is_dir()
    assert "X-Plane" in supervisor.status().get("building_status", "")
    monkeypatch.setattr(install, "_running", lambda: False)
    if failure == "map":
        monkeypatch.setattr(layer, "coverage", lambda: [])
    elif failure == "write":
        monkeypatch.setattr(layer, "coverage", lambda: [grid(block(MMMX, 5))])

        def full(*args, **kwargs):
            raise OSError(28, "disk full")
        monkeypatch.setattr(layer, "atomic", full)  # Staged tiles written, marker cannot be committed.
    else:
        (xp/"Custom Scenery"/"scenery_packs.ini").write_bytes(b"")
    again = supervisor.prepare(mount)
    try:
        assert again.building_notice and not again.layer
        if failure == "write":
            assert "disk" in again.building_notice
        assert (folder(xp)/layer.OFF).is_dir() and not (folder(xp)/layer.NAV).exists()
    finally:
        again.stop()


def test_registration_failing_after_the_rename_still_withdraws(xp, mount, monkeypatch):
    from autoortho.photogrammetry import supervisor

    arm = layer.arm

    def failed(*args, **kwargs):
        assert arm(*args, **kwargs).active
        raise OSError("late close error")

    monkeypatch.setattr(layer, "arm", failed)
    parent = supervisor.prepare(mount)
    try:
        assert parent.layer is None and parent.building_notice
        assert (folder(xp)/layer.OFF).is_dir()
    finally:
        parent.stop()


def test_child_crash_clears_the_last_report_as_well_as_the_layer(xp, mount, monkeypatch):
    from autoortho.photogrammetry import supervisor

    parent = supervisor.prepare(mount)
    monkeypatch.setattr(parent, "_spawn", lambda: None)
    monkeypatch.setattr(parent, "_receive", lambda: None)
    parent.child = NS(poll=lambda: 1)
    parent.last = time.monotonic()
    parent.fault = "worker failed"
    parent._run()
    assert (folder(xp)/layer.OFF).is_dir()
    assert parent.layer is None
    assert supervisor.status()["message"] == "worker failed"
    assert supervisor.status()["building_exclusions"] == 0
    assert parent.sock.fileno() == -1


def test_competing_start_cannot_disarm_the_prepared_parent(xp, mount):
    from autoortho.photogrammetry import supervisor

    parent = supervisor.prepare(mount)
    try:
        assert parent.layer.active
        assert supervisor.prepare(mount) is None
        mount.cfg.photogrammetry = NS(enabled=False)
        assert supervisor.prepare(mount) is None
        assert (folder(xp)/layer.NAV).is_dir()
        with pytest.raises(install.SetupError):
            layer.arm(xp, False)
    finally:
        parent.stop()
    assert (folder(xp)/layer.OFF).is_dir()
    assert supervisor.prepare(mount) is None and not folder(xp).exists()


def test_withdraw_respects_an_independent_workspace_owner(xp, mount):
    from autoortho.photogrammetry import store, supervisor

    layer.arm(xp, True)
    with store.workspace_lock(store.root_for(xp)/".worker.lock"):
        with pytest.raises(install.SetupError, match="owns"):
            layer.withdraw(xp)
        mount.cfg.photogrammetry = NS(enabled=False)
        assert supervisor.prepare(mount) is None
        assert (folder(xp)/layer.NAV).is_dir()
        assert "owns" in supervisor.status()["building_status"]
    assert layer.withdraw(xp)


@pytest.mark.parametrize("enabled", [True, False])
def test_unreadable_layer_reports_unknown_instead_of_zero(xp, mount, monkeypatch, caplog, enabled):
    from autoortho.photogrammetry import supervisor

    layer.arm(xp, True)
    mount.cfg.photogrammetry = NS(enabled=enabled)

    def denied(folder):
        raise PermissionError(13, "Access denied", r"C:\Users\ExamplePilot\Output\secret.dsf")

    monkeypatch.setattr(layer, "_inspect", denied)
    parent = supervisor.prepare(mount)
    try:
        assert (folder(xp)/layer.NAV).is_dir()
        assert supervisor.status()["building_status"]
        assert supervisor.status()["building_exclusions"] is None
        assert "ExamplePilot" not in caplog.text
        assert "secret.dsf" in caplog.text and "13" in caplog.text
    finally:
        if parent:
            parent.stop()


def test_failed_withdrawal_never_claims_originals_are_back(xp, mount, monkeypatch):
    from autoortho.photogrammetry import supervisor

    parent = supervisor.prepare(mount)

    def denied(*args):
        raise PermissionError
    monkeypatch.setattr(layer, "_switch", denied)
    parent.stop()
    assert (folder(xp)/layer.NAV).is_dir()
    notice = supervisor.status()["building_status"]
    assert notice and "Original scenery kept" not in notice
    assert supervisor.status()["building_exclusions"] == 6


@pytest.fixture
def mount_class(xp, monkeypatch):
    monkeypatch.setenv("HOME", str(xp.parent))
    monkeypatch.setenv("USERPROFILE", str(xp.parent))
    from autoortho.autoortho import AOMount
    return AOMount


def test_next_application_start_recovers_even_without_mounts(xp, mount, monkeypatch, mount_class):
    layer.arm(xp, True)
    for name in ("start_stats_manager", "start_reporter", "start_log_server", "_start_chunk_converter"):
        monkeypatch.setattr(mount_class, name, lambda self: None)
    mount_class(mount.cfg)
    assert (folder(xp)/layer.OFF).is_dir()


def test_mount_failure_between_prepare_and_thread_start(xp, mount, mount_class):
    instance = mount_class.__new__(mount_class)
    instance.cfg = mount.cfg
    instance.cfg.scenery_mounts = [dict(root="root", mount="mount")]
    instance.cfg.fuse = NS(threading=True)
    instance.mount_workers, instance._active_mountpoints = [], []
    instance._ensure_parent_services = lambda: None
    instance._launch_scenery_worker = lambda *args: None
    instance._shared_worker_enabled = lambda: False

    def failed():
        assert (folder(xp)/layer.NAV).is_dir()
        raise RuntimeError("service failed")

    instance.start_governor = failed
    with pytest.raises(RuntimeError, match="service failed"):
        instance.mount_sceneries()
    assert instance._photo_supervisor is None
    assert (folder(xp)/layer.OFF).is_dir()


def test_disabled_while_xplane_runs_reports_the_existing_layer(xp, mount, monkeypatch):
    from autoortho.photogrammetry import supervisor

    layer.arm(xp, True)
    mount.cfg.photogrammetry = NS(enabled=False)
    monkeypatch.setattr(install, "_running", lambda: True)
    assert supervisor.prepare(mount) is None
    assert (folder(xp)/layer.NAV).is_dir()
    assert "X-Plane" in supervisor.status()["building_status"]
    assert supervisor.status()["building_exclusions"] == 6


def test_linked_lock_file_cannot_authorize_a_change(xp, mount, tmp_path):
    layer.arm(xp, True)
    lock = xp/"Output"/".autoortho-buildings.lock"
    lock.touch(exist_ok=True)
    try:
        (tmp_path/"another name").hardlink_to(lock)
    except OSError:
        pytest.skip("Cannot create a hard link on this host")
    with pytest.raises(install.SetupError):
        layer.withdraw(xp)
    assert (folder(xp)/layer.NAV).is_dir()


def test_linked_nav_is_never_renamed(xp, mount, tmp_path):
    layer.arm(xp, True)
    nav = folder(xp)/layer.NAV
    saved = tmp_path/"external"
    nav.rename(saved)
    try:
        nav.symlink_to(saved, target_is_directory=True)
    except OSError:
        pytest.skip("Cannot create a link on this host")
    with pytest.raises(install.SetupError):
        layer.withdraw(xp)
    assert nav.is_symlink() and (saved/dsf.relative((19, -100)).relative_to(layer.NAV)).exists()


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


def test_paris_bare_blocks_keep_only_local_objects_and_facades(xp, monkeypatch):
    """Keep the inset district open across cell boundaries, including both original blocks."""
    import shapely
    from autoortho.photogrammetry.landmark_data import BARE_BLOCKS, TILES

    paris = (48, 2)
    grids = [grid({**block(Cell.at(48.86, 2.295), 4, 4), **block(MMMX)})]
    path = folder(xp)/dsf.relative(paris)
    other = folder(xp)/dsf.relative((19, -100))
    with monkeypatch.context() as patch:
        patch.setattr(layer.landmarks, "reservations", lambda root, raw: {})
        layer.arm(xp, True, grids=grids, hide_roads=True)
        original = other.read_bytes()
        whole = boxes(path)
        assert whole == boxes(path, "fac") == boxes(path, "for") == boxes(path, "net")

    # Same map and options. The changed reservations must invalidate the old layer.
    layer.arm(xp, True, grids=grids, hide_roads=True)
    assert other.read_bytes() == original
    assert boxes(path, "for") == boxes(path, "net") == whole
    excluded = boxes(path)
    assert excluded == boxes(path, "fac")
    opening = shapely.box(*whole[0]).difference(shapely.union_all([shapely.box(*r) for r in excluded]))
    assert opening.equals(shapely.union_all([shapely.box(*r) for r in BARE_BLOCKS[paris]]))
    assert opening.covers(shapely.box(2.29760, 48.85952, 2.30068, 48.86033))
    assert opening.covers(shapely.box(2.29893, 48.85887, 2.30068, 48.85952))

    # The stock landmark pack has its own reservations.
    for lat, lon, resource, *_ in TILES[paris][2]:
        assert not opening.covers(shapely.Point(lon, lat)), resource

    # East of the Eiffel Tower, from the quay side to the southern tip.
    for point in ((48.86193, 2.30422), (48.86126, 2.30617), (48.86072, 2.30640),
                  (48.86062, 2.29662), (48.86012, 2.30669), (48.85956, 2.30473),
                  (48.85927, 2.30315), (48.85898, 2.30189), (48.85849, 2.30066),
                  (48.85816, 2.30005)):
        assert inside(point, whole) and not inside(point, excluded)
    # North of the Champs-Elysees, including both sides of the palace.
    for point in ((48.87380, 2.31888), (48.87340, 2.31787), (48.87293, 2.31707),
                  (48.87234, 2.31591), (48.87171, 2.31611), (48.87092, 2.31255),
                  (48.87028, 2.31370), (48.87089, 2.32001), (48.87008, 2.32027),
                  (48.86954, 2.32088)):
        assert inside(point, whole) and not inside(point, excluded)
    # The simHeaven palace, the gardens, Rond-Point and the three built edges.
    for point in ((48.870387, 2.316604), (48.86944, 2.31620), (48.86903, 2.31289),
                  (48.86846, 2.31980), (48.86933, 2.31017), (48.87395, 2.31568),
                  (48.87091, 2.32268), (48.87120, 2.31018)):
        assert inside(point, excluded)
    # Quay road, museum mound, green strip, eastern and southern 3D rows.
    for point in ((48.86259, 2.30363), (48.86158, 2.30002), (48.85833, 2.29846),
                  (48.86161, 2.30691), (48.85819, 2.30167)):
        assert inside(point, excluded)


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


@pytest.mark.parametrize("operation", ["disable", "refresh", "withdraw"])
@pytest.mark.parametrize("edit", ["contents", "path"])
def test_edited_dsf_moves_intact_to_backups(xp, operation, edit):
    grids = [grid(block(MMMX))]
    layer.arm(xp, True, grids=grids)
    tile = 19, -100
    path = folder(xp)/dsf.relative(tile)
    if edit == "contents":
        changed = layer.overlay(tile, [(w+.00001, s, e, n) for w, s, e, n in boxes(path)])
        assert len(changed) == path.stat().st_size and path.read_bytes() != changed
        path.write_bytes(changed)
    else:
        path = path.rename(path.with_name("+19-098.dsf"))
    saved = path.read_bytes()
    if operation == "withdraw":
        assert layer.withdraw(xp)
    elif operation == "refresh":
        assert layer.arm(xp, True, grids=[grid(block(MMMX, 5))]).active
    else:
        assert layer.arm(xp, False) is None and ini(xp) == INI
    backup, = (xp/"Output"/pack.BACKUPS).glob(f"*/{pack.NAME}")
    assert (backup/path.relative_to(folder(xp))).read_bytes() == saved
    assert not path.exists() or path.read_bytes() != saved


def test_legacy_marker_without_digest_still_reuses_and_removes_the_layer(xp):
    grids = [grid(block(MMMX))]
    layer.arm(xp, True, grids=grids)
    marker = folder(xp)/layer.MARKER
    info = json.loads(marker.read_bytes())
    assert info.pop("sha256")
    marker.write_bytes(json.dumps(info).encode())
    assert layer.withdraw(xp)
    assert layer.arm(xp, True, grids=grids).active
    assert layer.arm(xp, False) is None and not folder(xp).exists()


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
        parent.stop()

    photo.show_models = False
    parent = supervisor.prepare(mount)
    try:
        assert parent.layer is None and ini(xp) == INI and not folder(xp).exists()
    finally:
        parent.stop()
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
        parent.stop()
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
        parent.stop()
    monkeypatch.setattr(install, "_running", lambda: False)
    cfg.photogrammetry = Options(enabled=False)
    assert supervisor.prepare(mount) is None
    assert ini(xp) == INI and not folder(xp).exists()


def test_lower_hotel_survives_only_with_every_facade_corner_free(tmp_path, monkeypatch):
    from autoortho.tests.test_photogrammetry_landmarks import (
        HOTEL, HOTEL_CORNER, HOTEL_FAC, VEGAS, context, install_tower, layer_setup, local)
    import shapely

    _, _, _, maps = layer_setup(tmp_path, VEGAS, monkeypatch, lower=True)
    path = folder(tmp_path)/dsf.relative(VEGAS)
    grids = maps(HOTEL)
    layer.arm(tmp_path, True, grids=grids)
    assert inside(HOTEL_CORNER, boxes(path, "fac"))
    model = install_tower(tmp_path, monkeypatch, HOTEL_FAC)
    x, z = local(Cell.at(*HOTEL), HOTEL)
    # Old live exclusions still remove the hotel. Preserve the scan.
    assert not shapely.intersects_xy(context(tmp_path, HOTEL)[2], x, z)
    layer.arm(tmp_path, True, grids=grids)
    rules = boxes(path, "fac")
    for point in (HOTEL_CORNER, (36.13835975, -115.16432679), (36.13876459, -115.16526665)):
        assert not inside(point, rules)
        assert inside(point, boxes(path, "obj"))
    assert inside(HOTEL, rules)
    assert shapely.contains_xy(context(tmp_path, HOTEL)[2], x, z)
    model.unlink()
    layer.arm(tmp_path, True, grids=grids)
    assert inside(HOTEL_CORNER, boxes(path, "fac"))
    assert not shapely.intersects_xy(context(tmp_path, HOTEL)[2], x, z)


def test_one_excluded_corner_vetoes_the_tower_even_on_a_rounded_edge(tmp_path):
    from autoortho.photogrammetry import landmarks

    tile = 36, -116
    path = folder(tmp_path)/dsf.relative(tile)
    path.parent.mkdir(parents=True)
    lon, lat = -115.165, 36.138
    # A measured corner can be 5 cm either side of the stored decimetre.
    path.write_bytes(layer.overlay(tile, [(lon+.0000004, lat, lon+.0001, lat+.0001)]))
    rules = landmarks._live(tmp_path, tile)
    anchors = landmarks._anchors(lat, lon, "tower.fac", (((-25, 0, 0, 0, 0, 25, -25, 25),),))
    assert landmarks._excluded(rules, anchors)
    assert not landmarks._excluded(rules, [dsf.Zone("fac", lon-.00001, lat)])
    assert not landmarks._excluded(rules, [dsf.Zone("obj", lon, lat)])


def test_mixed_landmark_package_keeps_exclusion_kinds_separate(tmp_path, monkeypatch):
    from autoortho.tests.test_photogrammetry_landmarks import (
        ANCHOR, ENTRY as TOP_ENTRY, HOTEL, HOTEL_FAC, RIO, ST_LOUIS, ST_MODEL, ST_TOWER, SYDNEY_OBJ, VEGAS,
        install_pack, install_tower, layer_setup)
    from autoortho.photogrammetry import landmark_data

    _, ini_path, _, _ = layer_setup(tmp_path, ST_LOUIS, monkeypatch)
    sydney = -34, 151
    anchor = -33.859933623, 151.213156615
    for tile in (sydney, RIO, VEGAS):
        install_pack(tmp_path, tile, monkeypatch)
    for model in (ST_MODEL, SYDNEY_OBJ, HOTEL_FAC, "uh_universal01a.fac"):
        install_tower(tmp_path, monkeypatch, model)
    rows = {}
    for at in (ST_TOWER, anchor, ANCHOR, HOTEL):
        c = Cell.at(*at)
        rows.update(block(Cell(c.row-1, c.col-1), 3, 3))
    original = ini_path.read_bytes()
    assert landmark_data.HIGH_RISE_POLICY["Las Vegas"] == "hide"
    monkeypatch.setattr(landmark_data, "HIDE_COMPLEXES", False)
    monkeypatch.setitem(landmark_data.HIGH_RISE_POLICY, "Las Vegas", "cut")
    layer.arm(tmp_path, True, grids=[grid(rows)])
    assert TOP_ENTRY in ini_path.read_bytes()
    top = tmp_path/layer.LANDMARK_ENTRY
    st, sy, rio, lv = [top/dsf.relative(tile) for tile in (ST_LOUIS, sydney, RIO, VEGAS)]
    assert not boxes(st) and not boxes(sy, "fac")
    assert not lv.exists()
    assert inside(anchor, boxes(sy))
    fac = boxes(st, "fac")
    assert inside(ST_TOWER, fac)
    # Both corners of the nearby six-part building must survive.
    assert not inside((38.624673362, -90.189313439), fac)
    assert not inside((38.624858, -90.190111), fac)
    assert len(fac) == 2
    assert inside((38.623539425, -90.188990139), fac)
    assert all(1 < (n-s)*111000 < 2 for w, s, e, n in fac+boxes(sy))
    assert len(boxes(rio)) == 1 and inside(ANCHOR, boxes(rio)) and not boxes(rio, "fac")
    assert [item[2] for item in landmark_data.TILES[RIO][2]] == [
        "objects/Corcovado.obj", "objects/Corcovado_Trees.obj", "objects/Christ_The_Redeemer.obj"]
    monkeypatch.setitem(landmark_data.HIGH_RISE_POLICY, "Las Vegas", "hide")
    layer.arm(tmp_path, True, grids=[grid(rows)])
    assert boxes(lv, "fac") and not boxes(lv)
    assert boxes(st, "fac") == fac
    layer.arm(tmp_path, False)
    assert not top.exists() and ini_path.read_bytes() == original


def test_los_angeles_stacked_facades_stay_together_when_outer_cannot_hide(tmp_path, monkeypatch):
    from autoortho.tests.test_photogrammetry_landmarks import context, install_tower, layer_setup, local
    import shapely

    tile = 34, -119
    outer = 34.050954643, -118.259381437  # No isolated vertex.
    nested = (34.050942245, -118.259366655), (34.050932231, -118.259356641)
    _, _, _, maps = layer_setup(tmp_path, tile, monkeypatch)
    install_tower(tmp_path, monkeypatch, "uh_universal01a.fac")
    layer.arm(tmp_path, True, grids=maps(outer))
    top = tmp_path/layer.LANDMARK_ENTRY/dsf.relative(tile)
    rules = boxes(top, "fac")
    assert rules  # Other nearby towers can hide.
    mask = context(tmp_path, outer)[2]
    for at in (outer, *nested):
        assert not inside(at, rules)
        assert shapely.contains_xy(mask, *local(Cell.at(*outer), at))
