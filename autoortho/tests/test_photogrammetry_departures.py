"""Actual aircraft placement, late building evidence and the guarded X-Plane reload."""
from dataclasses import replace
import json
import math
import os
import shutil
import time

import pytest

from autoortho.photogrammetry import building_pack as pack, building_dsf as dsf, protocol as wire
from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.options import Options
from autoortho.tests.test_photogrammetry_exclusions import (
    INI, LAYER, ini, logged, lots, make_dsf, managed, xp,
)
from autoortho.tests.test_photogrammetry_plugin import Peer, row
from tools.photogrammetry.host import Host


sdk = pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"),
                         reason="SDK fixture required")


def parked(h):
    h.stub.fake_parked(1)
    p = Peer(h)
    p.until(lambda: p.last and p.last.moving)
    p.publish([row(1, 1)])
    p.until(lambda: h.stats["pending"])
    h.finish()
    p.until(lambda: p.last.parking == wire.PARKED and p.last.active and not p.last.pending)
    return p


def request(p, *, view=None, token=None, at=None, models=None):
    return wire.refresh(token or p.token, view or p.last, at or (40.7484, -73.9857),
                        models if models is not None else {1: row(1, 1).asset})


@sdk
def test_refresh_only_for_the_actual_airport_and_displayed_replacements(tmp_path):
    with Host(tmp_path) as h:
        p = parked(h)
        visit = p.last.airport
        original = request(p)
        with pytest.raises(ValueError):
            request(p, models={})
        with pytest.raises(ValueError):
            request(p, models={n: row(n, 1).asset for n in range(wire.MAX_REPLACEMENTS+1)})
        for bad in (request(p, view=replace(p.last, airport=visit+1)),
                    request(p, view=replace(p.last, epoch=p.last.epoch+1)),
                    request(p, view=replace(p.last, seq=p.last.seq-1)),
                    request(p, token=os.urandom(16)), request(p, at=(37.62, -122.38)),
                    request(p, models={1: row(1, 2).asset}),
                    request(p, models={1: row(1, 1).asset, 2: row(2, 1).asset}),
                    original[:-1], original+b"x"):
            p.sock.sendto(bad, p.target)
            p.tick()
        assert not h.stub.fake_refreshes()
        p.sock.sendto(request(p), p.target)
        p.until(lambda: p.last.parking == wire.REFRESHED)
        assert h.stub.fake_refreshes() == 1
        p.sock.sendto(original, p.target)
        h.plugin.XPluginReceiveMessage(0, 104, None)
        p.until(lambda: p.last.epoch != 0 and p.last.applied == 0)
        assert p.last.airport == visit and p.last.parking == wire.REFRESHED
        # A redundant message at the same coordinates must not rearm a reload.
        h.plugin.XPluginReceiveMessage(0, 103, None)
        p.until(lambda: p.last.airport != visit and p.last.parking == wire.REFRESHED)
        h.camera(37.62, -122.38)
        p.wait(.3)
        assert p.last.parking in (wire.REFRESHED, wire.DEPARTED)
        h.plugin.XPluginReceiveMessage(0, 103, None)
        p.until(lambda: p.last.parking == wire.PARKED)
        assert p.last.aircraft_lat == pytest.approx(37.62) and h.stub.fake_refreshes() == 1


@sdk
@pytest.mark.parametrize("condition", ["taxi", "airborne", "paused", "replay", "loading"])
def test_movement_or_loading_between_view_and_command_blocks_refresh(tmp_path, condition):
    with Host(tmp_path) as h:
        p = parked(h)
        if condition == "taxi":
            h.camera(speed=3.)
        if condition == "airborne":
            h.stub.fake_parked(0)
        if condition in ("paused", "replay"):
            h.camera(flags=1 if condition == "paused" else 2)
        if condition == "loading":
            h.stub.fake_scenery_state(1)
        p.sock.sendto(request(p), p.target)
        p.tick()
        assert not h.stub.fake_refreshes()
        if condition in ("taxi", "airborne"):
            h.camera()
            h.stub.fake_parked(1)
            p.until(lambda: p.last.parking == wire.DEPARTED)
            h.plugin.XPluginReceiveMessage(0, 104, None)
            p.wait(.35)
            assert p.last.parking == wire.DEPARTED and not h.stub.fake_refreshes()


SFO = Cell.at(37.619, -122.375)
JFK = Cell.at(40.641, -73.778)


def airport_scenery(root, cell):
    tile = math.floor(cell.lat), math.floor(cell.lon)
    path = root/"Custom Scenery"/LAYER/dsf.relative(tile)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The packet fixture uses half of a 1/16 grid square per building.
    # Longitude shrinks with latitude. JFK has 14.6 x 19 m roofs, not 18 x 18.
    size = tuple(int(m/32) for m in cell.size)
    path.write_bytes(make_dsf(lots(cell=cell, size=size), tile=tile))
    return managed(root)/dsf.relative(tile)


def fly_until(h, parent, until):
    seen = []
    deadline = time.monotonic()+16
    while time.monotonic() < deadline:
        h.step(1/30)
        while h.stats["pending"]:
            h.finish()
        state = parent.poll()
        note = state.get("building_status")
        if note and (not seen or seen[-1] != note):
            seen.append(note)
        if until(state):
            return state
        time.sleep(.015)
    raise AssertionError((h.stats, state.get("message"), state.get("nearby_levels"),
                          seen, (h.root.parent/"worker.log").read_text()[-900:]))


def _install_index(root):
    """SFO has a positive synthetic surface. JFK deliberately contradicts the map."""
    from autoortho.photogrammetry import index_channel
    from autoortho.tests.test_photogrammetry_index_channel import KEY, TRUST, register
    from tools.photogrammetry import index_release as publisher

    path = register(root/"generated", 1)
    spec = json.loads(path.read_bytes())
    directory = path.parent
    layer = spec["layers"].pop()
    for tag, c in (("sfo", SFO), ("jfk", JFK)):
        tile = math.floor(c.lat), math.floor(c.lon)
        data = (root/"Custom Scenery"/LAYER/dsf.relative(tile)).read_bytes()
        file = tag+".dsf"
        (directory/file).write_bytes(data)
        bounds = [c.lon-.1, c.lat-.1, c.lon+.1, c.lat+.1]
        spec["layers"].append(dict(layer, file=file, tile=tile, bounds=bounds, sha256=publisher.digest(data)))
    shape = directory/"area.geojson"
    geo = json.loads(shape.read_bytes())
    w, s, e, n = spec["layers"][0]["bounds"]
    geo["features"][0]["geometry"]["coordinates"] = [[[w, s], [e, s], [e, n], [w, n], [w, s]]]
    shape.write_text(json.dumps(geo))
    spec["surface"]["sha256"] = publisher.file_digest(shape)
    path.write_text(json.dumps(spec))
    out = directory/"out"
    publisher.build(path, out, KEY)
    verified = publisher.verify(out, TRUST)
    index = root/"index-fixture"
    index.mkdir()
    cache = index_channel.Channel(index, None, keys=TRUST)
    cache.live.write_bytes(index_channel.assemble(
        *((out/name).read_bytes() for name in ("channel.json", "catalog.bin.gz", "coverage.bin.gz"))))
    for asset in publisher.assets(verified):
        if asset.total:
            raw = (out/asset.name).read_bytes()
            cache.assets.put(asset.digest, raw[asset.offset:asset.offset+asset.size], lambda: None)
    return TRUST[0].hex()


@sdk
@pytest.mark.skipif(not shutil.which("openssl"), reason="Loopback SDK host requires OpenSSL")
@pytest.mark.parametrize("indexed", [False, True])
def test_airport_selection_flight_and_next_vfr_start(xp, indexed):
    """Saved in Mexico, select SFO, fly to JFK, then use JFK as the next start."""
    from tools.photogrammetry.simulator.control import Parent, Pressure
    sfo = airport_scenery(xp, SFO)
    jfk = airport_scenery(xp, JFK)
    at = pack.arm(xp, True, follow=True)
    raw = ini(xp).read_bytes()
    assert at != (SFO.lat, SFO.lon) and not sfo.exists() and not jfk.exists()
    # An old read of the same tile is not evidence that the refresh worked.
    journal = xp/"Log.txt"
    journal.write_bytes(logged(pack.ENTRY, (37, -123)))
    (xp/"local.json").write_text(json.dumps(dict(
        centre=[SFO.lat, SFO.lon], arrival=[JFK.lat, JFK.lon],
        index_key=_install_index(xp) if indexed else None,
        msl=15, latency_ms=3, refuse=0, blocks=True)))
    with Host(xp, menu=True) as h, Parent(xp, xp, "packets", Options(enabled=True), Pressure()) as parent:
        parent.building_focus = at
        if indexed:  # The survey does not wait for this optional file.
            fly_until(h, parent, lambda state: (state.get("photo_index") or {}).get("revision"))
        h.stub.fake_parked(1)
        h.camera(SFO.lat, SFO.lon, agl=3)
        h.terrain(SFO, [15.]*225)
        h.plugin.XPluginReceiveMessage(0, 103, None)
        first = fly_until(h, parent, lambda state: state.get("building_refreshes") == 1)
        assert SFO.key in first["nearby_levels"] and h.stub.fake_refreshes() == 1
        if indexed:
            assert first["photo_index"]["area"] == "interior"
            assert first["photo_index"]["shared"] == first["photo_index"]["templates"] == 1
            assert first["photo_index"]["bytes"] == 0
        assert sfo.read_bytes().count(b"sim/exclude_obj") == first["building_exclusions"] > 0
        assert not jfk.exists()
        h.plugin.XPluginReceiveMessage(0, 104, None)
        with journal.open("ab") as output:
            output.write(logged(pack.ENTRY, (37, -123)))
        fly_until(h, parent, lambda state: "1 of 1" in state.get("building_status", ""))
        assert h.stub.fake_refreshes() == 1
        h.camera(SFO.lat, SFO.lon, agl=3, speed=5)
        for _ in range(5):
            h.step()
        # A scenery event, an airborne camera and an ordinary landing do not
        # constitute a new airport selection, even with 3D data at both ends.
        h.stub.fake_parked(0)
        h.camera(JFK.lat, JFK.lon, agl=350, speed=85)
        h.terrain(JFK, [15.]*225)
        h.plugin.XPluginReceiveMessage(0, 104, None)
        fly_until(h, parent, lambda state: JFK.key in state.get("nearby_levels", {}) and
              "Outside" in state.get("building_status", ""))
        h.camera(JFK.lat, JFK.lon, agl=3)
        h.stub.fake_parked(1)
        until = time.monotonic()+1.3
        fly_until(h, parent, lambda state: time.monotonic() >= until)
        assert h.stub.fake_refreshes() == 1 and not jfk.exists()
        h.plugin.XPluginReceiveMessage(0, 103, None)
        second = fly_until(h, parent, lambda state: state.get("building_refreshes") == 2)
        assert h.stub.fake_refreshes() == 2 and not sfo.exists()
        if indexed:
            assert second["photo_index"]["area"] == "outside"
            assert second["photo_index"]["shared"] == 1
            assert second["photo_index"]["bytes"] == 0
        assert jfk.read_bytes().count(b"sim/exclude_obj") == second["building_exclusions"] > 0
        assert ini(xp).read_bytes() == raw
        parent.mount.cfg.photogrammetry = Options(enabled=True, show_models=False)
        fly_until(h, parent, lambda state: not state.get("building_exclusions") and not state.get("active"))
        assert b"sim/exclude" not in jfk.read_bytes()
        assert not h.stats["errors"]


def test_registration_without_a_prediction_and_reattach_to_running_xplane(xp, monkeypatch):
    from autoortho.photogrammetry import install
    (xp/"Output/preferences/Freeflight.prf").unlink()
    assert pack.arm(xp, True, follow=True) == ()
    assert not list(managed(xp).rglob("*.dsf"))
    before = ini(xp).read_bytes()
    assert before.count(pack.ENTRY.encode()) == 1
    monkeypatch.setattr(install, "_running", lambda: True)
    assert pack.arm(xp, True, follow=True) == ()
    pack.retarget(xp, (SFO.lat, SFO.lon), lambda: None)
    assert pack.inspect(xp).tiles == ((37, -123),)
    assert pack.arm(xp, True, follow=True) == ()
    pack.retarget(xp, (JFK.lat, JFK.lon), lambda: None)
    assert pack.inspect(xp).tiles == ((40, -74),)
    assert ini(xp).read_bytes() == before
    monkeypatch.setattr(install, "_running", lambda: False)
    pack.arm(xp, False)
    assert ini(xp).read_bytes() == INI and not managed(xp).exists()


def test_reattach_never_registers_or_adopts_a_live_or_modified_layer(xp, monkeypatch):
    from autoortho.photogrammetry import install
    monkeypatch.setattr(install, "_running", lambda: True)
    with pytest.raises(install.SetupError, match="before X-Plane"):
        pack.arm(xp, True, follow=True)
    assert ini(xp).read_bytes() == INI and not managed(xp).exists()
    monkeypatch.setattr(install, "_running", lambda: False)
    pack.arm(xp, True, planned=(SFO.lat, SFO.lon))
    plan = pack.inspect(xp)
    pack.publish(xp, (), plan, [dsf.Zone("obj", SFO.lon, SFO.lat)], lambda: None)
    path = managed(xp)/dsf.relative((37, -123))
    active = path.read_bytes()
    monkeypatch.setattr(install, "_running", lambda: True)
    with pytest.raises(install.SetupError):
        pack.arm(xp, True, follow=True)
    with pytest.raises(install.SetupError):
        pack.retarget(xp, (JFK.lat, JFK.lon), lambda: None)
    assert path.read_bytes() == active
    pack.clear(xp)
    path.write_bytes(b"other scenery")
    with pytest.raises(install.SetupError):
        pack.retarget(xp, (JFK.lat, JFK.lon), lambda: None)
    assert path.read_bytes() == b"other scenery"


def test_interrupted_retarget_keeps_the_previous_empty_tree(xp, monkeypatch):
    from pathlib import Path
    pack.arm(xp, True, planned=(SFO.lat, SFO.lon))
    before = ini(xp).read_bytes()
    old = pack.inspect(xp)
    original = Path.rename

    def fault(path, destination):
        if path.name == pack.NAME and path.parent.name.startswith(".ao-visit-"):
            raise OSError("busy")
        return original(path, destination)

    monkeypatch.setattr(Path, "rename", fault)
    with pytest.raises(OSError, match="busy"):
        pack.retarget(xp, (JFK.lat, JFK.lon), lambda: None)
    assert pack.inspect(xp) == old
    assert ini(xp).read_bytes() == before


def test_a_city_name_and_undersized_roofs_are_not_coverage():
    from autoortho.photogrammetry import building_regions as regions, scenery
    from tools.photogrammetry.packet_fixture import city_blocks
    from PIL import Image
    import io

    jpg = io.BytesIO()
    Image.new("RGB", (16, 16), "grey").save(jpg, format="JPEG")
    terrain = scenery.Terrain((15.,)*225)
    parts = regions._packet_mesh(JFK, [city_blocks(JFK, "", jpg.getvalue(), 15)],
                                 terrain, None, lambda: None)
    assert not regions.matches(JFK, parts, terrain, list(enumerate(lots(cell=JFK))), None)
    houses = lots(cell=JFK, size=(14, 19))
    found = regions.matches(JFK, parts, terrain, list(enumerate(houses)), None)
    assert len(found) == 256
    # During a swap, two assets claiming the same lots cannot support a rule.
    one = {JFK.ident: (b"1"*16, found)}
    assert regions.supported_zones(houses, one, (JFK.lat, JFK.lon), lambda: None)[1] == {JFK.ident: b"1"*16}
    one[123] = (b"2"*16, found)
    assert regions.supported_zones(houses, one, (JFK.lat, JFK.lon), lambda: None) == ((), {})


@sdk
@pytest.mark.skipif(not shutil.which("openssl"), reason="Loopback SDK host requires OpenSSL")
@pytest.mark.parametrize("mapped", [False, True])
def test_no_coverage_then_switch_while_parked_with_no_departure_hint(xp, monkeypatch, mapped):
    """An early airport with objects but no mesh cannot prevent a later valid selection."""
    from autoortho.photogrammetry import install
    from tools.photogrammetry.simulator.control import Parent, Pressure
    (xp/"Output/preferences/Freeflight.prf").unlink()
    sfo = airport_scenery(xp, SFO)
    jfk = airport_scenery(xp, JFK)
    assert pack.arm(xp, True, follow=True) == ()
    original = ini(xp).read_bytes()
    # The generated source covers JFK only. X-Plane already has the layer
    # registered and the aircraft was positioned before the worker started.
    index_key = None
    if mapped:
        from autoortho.tests.test_photogrammetry_index_channel import TRUST, packed_hints
        # Both have coverage on the map, but only JFK has a replacement model.
        (xp/"index-fixture").mkdir()
        (xp/"index-fixture"/"hints.bin").write_bytes(packed_hints(SFO, JFK))
        index_key = TRUST[0].hex()
    (xp/"local.json").write_text(json.dumps(dict(
        centre=[JFK.lat, JFK.lon], index_key=index_key, msl=15, latency_ms=3, refuse=0, blocks=True)))
    with Host(xp, menu=True) as h:
        monkeypatch.setattr(install, "_running", lambda: True)
        h.stub.fake_parked(1)
        h.camera(SFO.lat, SFO.lon, agl=3)
        h.terrain(SFO, [15.]*225)
        h.plugin.XPluginReceiveMessage(0, 103, None)
        with Parent(xp, xp, "packets", Options(enabled=True, quality="low"), Pressure()) as parent:
            parent.building_focus = pack.arm(xp, True, follow=True)
            assert parent.building_focus == ()
            status = fly_until(h, parent, lambda state: state.get("requests", 0) and
                               "Waiting for visible" in state.get("building_status", ""))
            if mapped:
                assert status["photo_index"]["built_in"] and status["photo_index"]["bytes"] == 0
            assert status["active"] == status["building_exclusions"] == h.stub.fake_refreshes() == 0
            assert not sfo.exists() and not jfk.exists()
            h.camera(JFK.lat, JFK.lon, agl=3)
            h.terrain(JFK, [15.]*225)
            h.plugin.XPluginReceiveMessage(0, 103, None)
            status = fly_until(h, parent, lambda state: state.get("building_refreshes") == 1)
            if mapped:
                assert status["photo_index"]["built_in"] and status["photo_index"]["bytes"] == 0
            assert h.stub.fake_refreshes() == 1 and not sfo.exists()
            assert jfk.read_bytes().count(b"sim/exclude_obj") == status["building_exclusions"] > 0
            assert ini(xp).read_bytes() == original
            # Jump straight back to the uncovered airport. No takeoff,
            # fresh application, previous-flight capture or new plan.
            h.camera(SFO.lat, SFO.lon, agl=3)
            h.terrain(SFO, [15.]*225)
            h.plugin.XPluginReceiveMessage(0, 103, None)
            status = fly_until(h, parent, lambda state: state.get("building_exclusions") == 0 and
                               state.get("active") == 0 and
                               "Waiting for visible" in state.get("building_status", ""))
            assert status["building_refreshes"] == h.stub.fake_refreshes() == 1
            assert ini(xp).read_bytes() == original
            assert not any(b"sim/exclude" in f.read_bytes() for f in managed(xp).rglob("*.dsf"))
    assert not any(b"sim/exclude" in f.read_bytes() for f in managed(xp).rglob("*.dsf"))


def test_only_order_changes_need_a_backup_across_repeated_airport_selections(xp):
    pack.arm(xp, True, follow=True)
    before = ini(xp).read_bytes()
    backups = xp/"Output"/pack.BACKUPS
    backup, = backups.iterdir()
    for cell in (SFO, JFK, SFO):
        point = cell.lat, cell.lon
        assert pack.arm(xp, True, planned=point, follow=True) == point
        assert pack.inspect(xp).tiles == pack.tiles_near(point)
    (xp/"Output/preferences/Freeflight.prf").unlink()
    assert pack.arm(xp, True, follow=True) == ()
    assert not pack.inspect(xp).tiles
    assert list(backups.iterdir()) == [backup]
    assert ini(xp).read_bytes() == before
    assert not list((xp/"Output").glob(".ao-visit-*"))


def test_retarget_leaves_both_trees_intact_if_another_tool_takes_the_path(xp, monkeypatch):
    from pathlib import Path
    pack.arm(xp, True, planned=(SFO.lat, SFO.lon))
    original = Path.rename
    before = ini(xp).read_bytes()

    def collision(path, destination):
        if path.name == pack.NAME and path.parent.name.startswith(".ao-visit-"):
            # A third party reclaims the location between the two renames.
            destination.mkdir()
            (destination/"foreign.txt").write_bytes(b"other scenery")
            (path.parent/"previous"/"added.txt").write_bytes(b"preserve")
            raise OSError("conflict")
        return original(path, destination)

    monkeypatch.setattr(Path, "rename", collision)
    with pytest.raises(OSError, match="conflict"):
        pack.retarget(xp, (JFK.lat, JFK.lon), lambda: None)
    assert (managed(xp)/"foreign.txt").read_bytes() == b"other scenery"
    previous, = (xp/"Output").glob(".ao-visit-*/previous")
    assert (previous/"added.txt").read_bytes() == b"preserve"
    assert (previous/dsf.relative((37, -123))).exists()
    assert ini(xp).read_bytes() == before


def test_hidden_models_remain_pinned_but_never_substantiate_building_rules(tmp_path):
    import zlib
    token, path = os.urandom(16), tmp_path/"state.bin"
    asset, other = b"a"*16, b"b"*16

    def read(*items):
        body = b"".join(wire.STATE.pack(*i) for i in items)
        path.write_bytes(wire.HEADER.pack(b"APS1", token, 1, 2, 3, len(items), zlib.crc32(body))+body)
        return wire.State.read(path, token)

    hidden = (SFO.ident, asset, wire.WAITING)
    state = read(hidden, (JFK.ident, other, wire.ACTIVE))
    assert state.pinned == {asset, other}
    assert state.active == {SFO.ident: asset, JFK.ident: other}
    assert state.waiting == {SFO.ident} and not state.displayed(SFO.ident, asset)
    assert state.displayed(JFK.ident, other) and not state.displayed(JFK.ident, asset)
    state = read((SFO.ident, asset, wire.ACTIVE))
    assert state.displayed(SFO.ident, asset) and not state.waiting
    with pytest.raises(ValueError, match="reference"):
        read(hidden, (SFO.ident, other, wire.ACTIVE))
    with pytest.raises(ValueError, match="reference"):
        read(hidden, hidden)


@pytest.mark.parametrize("first", ["expired", "isolated"])
def test_an_early_bad_group_does_not_consume_the_parked_visit(monkeypatch, first):
    """The next visible asset must pass by itself, even if its key is unchanged."""
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import departures, building_regions as regions

    a, b = b"a"*16, b"b"*16
    key = SFO.ident
    now = [100.]
    state = wire.State(1, 2, 3, {key: a}, {}, {})
    record = NS(row=NS(texture=40, geometry=80))
    s = NS(options=Options(enabled=True), state=state, demand=NS(validated={key}),
           terrain={key: object()}, store=NS(records={a: record, b: record}))
    local = NS(rows=[], by_cell={SFO: [(1, object())]})
    read, groups = [], []

    def wait(dt):
        now[0] += dt
        if now[0] > 103.:
            s.state = wire.State(3, 2, 5, {key: b}, {}, {})

    def displayed(store, db, epoch, cell, asset, *args):
        read.append(asset)
        if asset == a and first == "expired":
            # The simulator switched models while this file was being checked.
            s.state = wire.State(2, 2, 4, {key: b}, {}, {})
        return [1, 2, 3]

    def group(rows, current, at, check):
        groups.append(current[key][0])
        return (("zone",), {key: b}) if groups[-1] == b else ((), {})

    monkeypatch.setattr(departures, "time", NS(monotonic=lambda: now[0]))
    monkeypatch.setattr(regions, "displayed", displayed)
    monkeypatch.setattr(regions, "supported_zones", group)
    visit = departures.Visit(NS(session=s, stop=NS(wait=wait)), 1, (SFO.lat, SFO.lon))
    visit.check = lambda: None
    assert visit.collect(None, local, 0) == (("zone",), {key: b})
    assert read == [a, b] and visit.bytes == 240
    assert groups == ([b] if first == "expired" else [a, b])


def test_switching_airport_or_leaving_the_gate_cancels_final_verification(monkeypatch):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import buildings, departures

    active = b"a"*16
    opts = Options(enabled=True)
    s = NS(options=opts, last_view=time.monotonic(), token=b"x"*16, guard=False,
           gate=NS(clear=lambda *rules: True), builder=NS(source=NS(epoch=7, expires=math.inf)),
           state=wire.State(1, 2, 3, {SFO.ident: active}, {}, {}),
           view=NS(aircraft_lat=SFO.lat, aircraft_lon=SFO.lon, airport=1, parking=wire.PARKED,
                   epoch=2, snapshot=3, flags=8, moving=True),
           demand=NS(validated={SFO.ident}))
    monkeypatch.setattr(buildings, "phase", lambda token, root: buildings.STARTING)
    visit = departures.Visit(NS(session=s, root=None, _off=lambda: False), 1, (SFO.lat, SFO.lon))
    visit.epoch = 7
    visit.required = {SFO.ident: active}
    visit.check(final=True)
    s.state.waiting = {SFO.ident}
    with pytest.raises(departures.Changed):
        visit.check(final=True)
    s.state.waiting = frozenset()
    for changes in (dict(airport=2), dict(aircraft_lat=SFO.lat+.001), dict(parking=wire.DEPARTED)):
        original = s.view
        s.view = NS(**(vars(original) | changes))
        with pytest.raises(buildings.Closed):
            visit.check(final=True)
        s.view = original
    s.builder.source.epoch = 8
    with pytest.raises(buildings.Closed):
        visit.check(final=True)


def test_only_new_log_entries_confirm_a_layer_read_and_missing_entries_never_retry(xp):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import buildings
    from autoortho.tests.test_photogrammetry_exclusions import TILE

    path = xp/"Log.txt"
    path.write_bytes(logged(pack.ENTRY))
    cursor = buildings._log_cursor(xp)
    service = buildings.Service.__new__(buildings.Service)
    service.session = NS(last_view=time.monotonic(), gate=NS(clear=lambda *_: True))
    service.root, service.tiles, service.count = xp, {TILE}, 3
    service.commands = service.refreshed = 1
    service.pending = None
    for attempt in range(3):
        service.observation = cursor, 0., attempt
        service._observe_reload()
    assert service.observation is None and "unconfirmed" in service.message
    with path.open("ab") as f:
        f.write(logged("Custom Scenery/Farm/")+logged(pack.ENTRY, (18, -99)))
    assert not buildings._logged_tiles(xp, {TILE}, managed=True, since=cursor)
    with path.open("ab") as f:
        f.write(logged(pack.ENTRY))
    service.observation = cursor, 0., 0
    service._observe_reload()
    assert service.observation is None and "1 of 1" in service.message
    assert "removals are unknown" in service.message
    assert service.commands == service.refreshed == 1 and service.pending is None
    path.rename(xp/"prior.txt")
    path.write_bytes(logged(pack.ENTRY)*3)
    assert not buildings._logged_tiles(xp, {TILE}, managed=True, since=cursor)


def test_map_only_reorders_eligible_visible_models_in_the_same_distance_band():
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry.departures import Visit
    from autoortho.photogrammetry.geo import below

    near = SFO
    next_ = Cell(SFO.row, SFO.col+1)
    distant = Cell(SFO.row, SFO.col+4)
    waiting = Cell(SFO.row, SFO.col-1)
    active = {cell.ident: bytes([i])*16 for i, cell in enumerate((near, distant, waiting))}
    quarter = below(next_.ident)[0]
    active[quarter] = b"q"*16
    state = NS(active=active, pending=set(), waiting={waiting.ident})
    cells = (near, next_, distant, waiting)
    local = NS(by_cell={c: [object()] for c in cells})
    s = NS(options=Options(enabled=True), state=state, demand=NS(validated=set(active)),
           terrain={c.ident: object() for c in cells})
    visit = Visit(NS(session=s), 1, (SFO.lat, SFO.lon))
    initial = [p[1] for p in visit.candidates(local)]
    assert initial == [near.ident, quarter, distant.ident]
    s.photo_index = NS(ranking=lambda: lambda cell: int(cell == near))
    assert [p[1] for p in visit.candidates(local)] == [quarter, near.ident, distant.ident]
    state.pending.add(quarter)
    s.demand.validated.remove(distant.ident)
    assert [p[1] for p in visit.candidates(local)] == [near.ident]
