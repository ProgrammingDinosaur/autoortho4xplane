"""Signed photo data from a simulated publisher. No real account or provider access."""
from dataclasses import replace
import hashlib
import io
import json
import time
from types import SimpleNamespace as NS

import pytest

from autoortho.updater import ed25519
from autoortho.photogrammetry import index_catalog as cat, index_channel as ch, photo_index
from autoortho.photogrammetry import placement_index as pi
from autoortho.photogrammetry.coordination import CHUNK, Gate
from autoortho.photogrammetry.options import Options
from autoortho.photogrammetry.surface_index import Region
from autoortho.tests.test_photogrammetry_exclusions import CELL, TILE, lots, make_dsf
from tools.photogrammetry import index_release as publisher, google_surface

# Test-only signing identity. The production trust root must reject it.
KEY = bytes(range(32))
TRUST = [ed25519.public_key(KEY)]
NOW = int(time.time())-10
BOUNDS = [-99.2, 19.4, -99., 19.5]
AT = (CELL.lat, CELL.lon)


def register(folder, number, *, surface=True, layers=True):
    folder.mkdir(exist_ok=True)
    spec = dict(tag=f"photo-v1-20261226.{number}", sequence=number, issued=NOW,
                expires=NOW+20*ch.DAY, mode="indexed" if surface or layers else "local-only", layers=[])
    if surface:
        w, s, e, n = BOUNDS
        geom = dict(type="Polygon", coordinates=[[[w, s], [e, s], [e, n], [w, n], [w, s]]])
        data = cat.canonical(dict(type="FeatureCollection", features=[dict(type="Feature", geometry=geom)]))
        (folder/"area.geojson").write_bytes(data)
        spec["surface"] = dict(file="area.geojson", source=cat.SOURCE, layer="3d-surface",
                               credit="Generated coverage", permission="Test input",
                               redistribute_index=True, sha256=publisher.digest(data),
                               as_of=NOW, expires=NOW+10*ch.DAY, complete_bounds=[-180, -90, 180, 90])
    if layers:
        raw = make_dsf(lots())
        (folder/"layer.dsf").write_bytes(raw)
        spec["layers"].append(dict(file="layer.dsf", tile=list(TILE), role="xworld", region="test",
                                   credit="Generated placements", permission="Test input",
                                   redistribute_index=True, templates=True, redistribute_templates=True,
                                   sha256=publisher.digest(raw), bounds=BOUNDS))
    path = folder/"register.json"
    path.write_bytes(cat.canonical(spec))
    return path


def release(tmp, number=1, *, previous=None, **kw):
    out = tmp/f"release{number}"
    spec = register(tmp/"private", number, **kw)
    publisher.build(spec, out, KEY, previous=previous)
    return out


class Response(io.BytesIO):
    def __init__(self, data, status=200, **kw):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Length": str(len(data)), **kw}

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


class Server:
    """Fake TLS boundary. Exercise the real range parser, verification and disk promotion."""
    def __init__(self, *folders):
        self.requests = []
        self.charges = []
        self.transport = ch.Transport(self.charges.append, self.connect)
        self.change = lambda url, response: response
        self.files = {}
        for folder in folders:
            self.publish(folder)

    def publish(self, folder):
        self.pointer = (folder/"channel.json").read_bytes()
        head = cat.Head.parse(self.pointer, NOW, keys=TRUST)
        for path in folder.iterdir():
            self.files[f"{cat.RELEASE}/{head.catalog.tag}/{path.name}"] = path.read_bytes()

    def connect(self, host, timeout):
        def request(method, path, headers):
            self.url, self.headers = f"https://{host}{path}", headers
            assert method == "GET" and "Authorization" not in headers
            self.requests.append((self.url, headers))
        return NS(request=request, getresponse=self.respond, close=lambda: None)

    def respond(self):
        if self.url == cat.CHANNEL:
            etag = '"'+publisher.digest(self.pointer)+'"'
            if self.headers.get("If-None-Match") == etag:
                response = Response(b"", 304)
            else:
                response = Response(self.pointer, ETag=etag)
        else:
            blob = self.files[self.url]
            if span := self.headers.get("Range"):
                lo, hi = map(int, span[6:].split("-"))
                response = Response(blob[lo:hi+1], 206, **{
                    "Content-Range": f"bytes {lo}-{hi}/{len(blob)}"})
            else:
                response = Response(blob)
        return self.change(self.url, response)

    def channel(self, tmp):
        root = tmp/"reader"
        root.mkdir(exist_ok=True)
        return ch.Channel(root, self.transport, keys=TRUST)


def nothing():
    pass


def test_build_reuses_members_and_never_packs_a_source_path(tmp_path):
    first = release(tmp_path)
    one = publisher.verify(first, TRUST)
    second = release(tmp_path, 2, previous=first)
    two = publisher.verify(second, TRUST, dependencies=[first])
    assert one.layers == two.layers and one.surface == two.surface
    assert not list(second.glob("*.zip")) and not (second/"coverage.bin.gz").exists()
    assert all(a.tag == one.head.catalog.tag for a in publisher.assets(two))
    report = json.loads((second/"build-report.json").read_bytes())
    assert report["dependencies"] == [one.head.catalog.tag]
    assert b"layer.dsf" not in (second/"build-report.json").read_bytes()
    assert not any(p.suffix in (".dsf", ".geojson") for p in first.iterdir())
    duplicate = tmp_path/"identical"
    publisher.build(register(tmp_path/"private", 1), duplicate, KEY)
    assert {p.name:p.read_bytes() for p in first.iterdir()} == {
        p.name:p.read_bytes() for p in duplicate.iterdir()}
    with pytest.raises(ValueError):
        publisher.verify(first)


@pytest.mark.parametrize("key", ["permission", "redistribute_index", "credit", "redistribute_templates"])
def test_unsigned_or_unapproved_layer_cannot_enter_a_release(tmp_path, key):
    spec = register(tmp_path/"private", 1)
    doc = json.loads(spec.read_bytes())
    doc["layers"][0].pop(key)
    spec.write_bytes(cat.canonical(doc))
    with pytest.raises(ValueError):
        publisher.build(spec, tmp_path/"out", KEY)
    assert not (tmp_path/"out"/"channel.json").exists()


def test_install_conditional_refresh_exact_range_and_restart(tmp_path):
    folder = release(tmp_path)
    server = Server(folder)
    db = server.channel(tmp_path)
    assert db.local(NOW) is None
    rev = db.refresh(NOW, nothing)
    assert rev.surface.lookup(CELL, NOW) is Region.INTERIOR
    assert rev.surface.lookup(CELL, NOW+10*ch.DAY) is Region.UNKNOWN
    assert len(server.requests) == 3
    assert db.refresh(NOW+100, nothing) is None and len(server.requests) == 3
    again = server.channel(tmp_path)
    assert again.local(NOW+100).head == rev.head
    assert again.refresh(NOW+200, nothing) is None and len(server.requests) == 3
    assert again.refresh(NOW+ch.DAY, nothing) is None and len(server.requests) == 4
    assert server.requests[-1][1]["If-None-Match"]
    layer = next(iter(rev.catalog.layers))
    window = rev.catalog.match(layer, BOUNDS)
    assert rev.catalog.match(replace(layer, role="native"), BOUNDS) is None
    assert rev.catalog.match(layer, (-100., 19., -99., 19.6)) is None
    for asset in (window.table, window.rules):
        again.fetch(asset, nothing)
        assert server.requests[-1][1]["Range"] == f"bytes={asset.offset}-{asset.offset+asset.size-1}"
    rows = pi.decode(layer, BOUNDS, again.member(window.table), nothing, again.member(window.rules))
    assert len(rows) == len(lots()) and all(p.template == 1 for p in rows)
    again.fetch(window.table, nothing)
    assert len(server.requests) == 6 and max(server.charges) <= CHUNK
    assert sum(server.charges) == server.transport.received
    publisher.verify(folder, TRUST, online=server.transport)


@pytest.mark.parametrize("failure", ["wrong-signature", "wrong-url", "truncated", "corrupt",
                                     "oversized", "tampered-digest", "incompatible", "stop"])
def test_invalid_successor_cannot_replace_any_part_of_the_active_revision(tmp_path, failure):
    server = Server(release(tmp_path))
    db = server.channel(tmp_path)
    old = db.refresh(NOW, nothing)
    blob = db.live.read_bytes()
    server.publish(release(tmp_path, 2))
    if failure in ("wrong-signature", "incompatible", "tampered-digest"):
        pointer = json.loads(server.pointer)
        body = pointer["signed"]
        if failure == "incompatible":
            body["reader"] += 1
        elif failure == "tampered-digest":
            body["catalog"]["sha256"] = "f"*64
        server.pointer = publisher._signed(body, body["catalog"], KEY) if failure != "wrong-signature" else (
            cat.canonical(dict(signed=body, signature="bogus")))
        if failure == "incompatible":
            pointer["signature"] = publisher.sign_manifest(cat.canonical(body), KEY)
            server.pointer = cat.canonical(pointer)
    def alter(url, r):
        if url.endswith("coverage.bin.gz"):
            if failure == "wrong-url":
                return Response(b"", 302, Location="https://example.invalid/wrong")
            if failure == "truncated":
                return Response(r.read(10))
            if failure == "corrupt":
                data = r.read()
                return Response(data[:-1]+bytes([data[-1]^1]))
            if failure == "oversized":
                return Response(b"", **{"Content-Length": str(1 << 32)})
        return r
    server.change = alter
    ticks = []
    def check():
        ticks.append(1)
        if failure == "stop" and len(ticks) >= 4:
            raise ch.Paused
    with pytest.raises((ValueError, ch.Paused)):
        db.refresh(NOW+ch.DAY, check)
    assert db.live.read_bytes() == blob
    assert server.channel(tmp_path).local(NOW+ch.DAY).head == old.head


def test_release_rollback_requires_new_signed_sequence_and_works_offline(tmp_path):
    first = release(tmp_path)
    second = release(tmp_path, 2, surface=False, layers=False)
    server = Server(first)
    db = server.channel(tmp_path)
    original = db.refresh(NOW, nothing)
    server.publish(second)
    disabled = db.refresh(NOW+ch.DAY, nothing)
    assert disabled.surface is None and disabled.catalog.layers == {}
    assert original.surface.lookup(CELL, NOW) is Region.INTERIOR
    server.publish(first)
    with pytest.raises(ValueError):
        db.refresh(NOW+2*ch.DAY, nothing)
    server.pointer = publisher.rollback(original.catalog, disabled.head, NOW+3*ch.DAY, NOW+15*ch.DAY, KEY)
    selected = db.refresh(NOW+3*ch.DAY, nothing)
    assert selected.head.sequence == 3 and selected.surface.lookup(CELL, NOW+3*ch.DAY) is Region.INTERIOR
    assert server.channel(tmp_path).local(NOW+16*ch.DAY) is None


@pytest.mark.parametrize("fault", ["entire", "shifted", "crc", "corrupt", "dropped"])
def test_bad_regional_member_is_never_installed(tmp_path, fault):
    server = Server(release(tmp_path))
    db = server.channel(tmp_path)
    rev = db.refresh(NOW, nothing)
    asset = next(iter(rev.catalog.layers.values()))[0].table
    def alter(url, response):
        if fault == "entire":
            return Response(server.files[url])
        if fault == "shifted":
            response.headers["Content-Range"] = "bytes 1-2/3"
        if fault == "corrupt":
            response.write(b"X")
            response.seek(0)
        if fault == "dropped":
            raise OSError("Simulated interruption")
        return response
    server.change = alter
    if fault == "crc":
        asset = replace(asset, crc=asset.crc ^ 1)
    with pytest.raises((ValueError, OSError)):
        db.fetch(asset, nothing)
    assert db.member(asset) is None


def test_idle_lane_charges_the_same_expiring_grants_and_yields_to_mesh():
    clock = [0.]
    gate = Gate(clock=lambda: clock[0])
    gate.apply(1, 0., {}, 0)
    gate.allow(True)
    assert not gate.spare(0) and gate.needed() == CHUNK
    gate.apply(2, 0., {}, CHUNK)
    assert gate.spare(0)
    gate.stream(True)
    assert not gate.spare(10)
    gate.stream(False)
    assert gate.spare(15) and gate.spare(CHUNK-15) and not gate.spare(1)
    gate.apply(3, 0., {"network": ["imagery busy"]}, CHUNK)
    assert not gate.spare(0) and not gate.needed()
    gate.apply(4, 0., {}, CHUNK)
    clock[0] = .5
    assert not gate.spare(0) and not gate.needed()


def test_authorized_export_is_bounded_and_never_uses_public_map_credentials(monkeypatch):
    resource = "projects/owned/datasets/exported"
    monkeypatch.delenv("AO_GOOGLE_DATASET_TOKEN", raising=False)
    with pytest.raises(ValueError):
        google_surface.download(resource)
    monkeypatch.setenv("AO_GOOGLE_DATASET_TOKEN", "fixture")
    replies = [403, 200]
    class Reply:
        def __init__(self, *a, **kw):
            assert a[0].endswith(resource+":download?alt=media")
            assert not kw["allow_redirects"] and kw["headers"]["Authorization"] == "Bearer fixture"
            self.status_code = replies.pop(0)
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass
        def iter_content(self, limit):
            yield b"dummy"
    with pytest.raises(ValueError):
        google_surface.download(resource, Reply)
    assert replies == [200]
    assert google_surface.download(resource, Reply) == b"dummy"


def test_kml_excludes_links_and_preserves_polygon_holes():
    kml = b"""<kml xmlns="http://www.opengis.net/kml/2.2"><Placemark><Polygon>
    <outerBoundaryIs><LinearRing><coordinates>0,0,0 1,0,0 1,1,0 0,1,0 0,0,0</coordinates></LinearRing></outerBoundaryIs>
    <innerBoundaryIs><LinearRing><coordinates>.1,.1 .1,.2 .2,.2 .1,.1</coordinates></LinearRing></innerBoundaryIs>
    </Polygon></Placemark></kml>"""
    spec = dict(source=cat.SOURCE, layer="3d-surface", as_of=100, expires=200,
                sha256=hashlib.sha256(kml).hexdigest())
    doc = google_surface.normalize(kml, spec)
    assert len(doc["features"][0]["geometry"]["coordinates"]) == 2
    with pytest.raises(ValueError):
        google_surface._kml("<kml><NetworkLink/></kml>")


def session():
    gate = Gate()
    gate.allow(True)
    return NS(stopping=False, denied=False, provider_stop={}, options=Options(enabled=True),
              gate=gate, builder=NS(current=None), job=None, sides={}, finishing=None, buildings=None)


def wait(s, condition):
    end = time.monotonic()+4
    while not condition():
        assert time.monotonic() < end
        s.gate.apply(s.gate.seq+1, time.monotonic(), {}, 0)
        time.sleep(.03)


def test_worker_warms_only_data_and_never_waits_on_the_departure_thread(tmp_path):
    server = Server(release(tmp_path))
    s = session()
    s.buildings = NS(checking=False)  # Only its survey uses the placement data.
    service = photo_index.Service(s, AT, root=tmp_path/"data", network=server.transport, keys=TRUST)
    s.job = object()
    service.start()
    try:
        wait(s, lambda: service.inventory is not None)
        service.location(AT, (CELL,))
        assert not server.requests
        s.job = None
        service.wake.set()
        wait(s, lambda: service.revision is not None and len(server.requests) >= 5)
        window = next(iter(service.revision.catalog.layers.values()))[0]
        wait(s, lambda: service.channel.member(window.rules) is not None)
        service.location(AT, (CELL,))
        assert service.status()["area"] == "interior"
        elsewhere = type(CELL).at(0, 0)
        assert service.prioritize((elsewhere, CELL)) == (CELL, elsewhere)
        assert len(server.requests) == 5
        service._warm((0., 0.))
        assert not service.pending
        # A shared hit is disk-only, reused with no HTTP, and cannot request a simulator reload.
        assert service._window(window.layer, window.bounds)
        assert len(server.requests) == 5 and vars(s.buildings) == {"checking": False}
        server.publish(release(tmp_path, 2, layers=False, surface=False))
        service.channel.next_check = 0
        service.wake.set()
        wait(s, lambda: service.staged == 2)
        assert service.status()["revision"] == 1
        assert service.channel.local(time.time()).head.sequence == 2
    finally:
        service.close()
    assert not service.thread.is_alive()


def test_no_placement_data_without_a_building_survey(tmp_path):
    server = Server(release(tmp_path))
    s = session()
    service = photo_index.Service(s, AT, root=tmp_path/"data", network=server.transport, keys=TRUST)
    service.start()
    try:
        wait(s, lambda: service.revision is not None)
        service._warm(AT)
        assert not service.pending
        s.buildings = NS(checking=False)
        service._warm(AT)
        assert service.pending
    finally:
        service.close()


def test_offline_or_busy_service_leaves_normal_discovery_available(tmp_path):
    server = Server()
    def offline(url, response):
        raise OSError("offline")
    server.pointer = b"missing"
    server.change = offline
    s = session()
    s.gate.apply(1, time.monotonic(), {"network": ["imagery busy"]}, 0)
    service = photo_index.Service(s, None, root=tmp_path/"data", network=server.transport, keys=TRUST)
    service.start()
    try:
        time.sleep(.1)
        assert not server.requests
        s.gate.apply(2, time.monotonic(), {}, 0)
        service.wake.set()
        wait(s, lambda: service.update == "unavailable")
        assert service.prioritize((CELL,)) == (CELL,)
        assert service.inventory is not None
        assert service.status()["area"] == "unknown"
    finally:
        service.close()


def test_cold_coverage_never_filters_the_set_or_changes_a_normal_arrival(tmp_path, monkeypatch):
    server = Server(release(tmp_path))
    revision = server.channel(tmp_path).refresh(NOW, nothing)
    outside = CELL.at(0, -2)
    grid = revision.surface
    assert grid.region((CELL, outside), NOW) is Region.MIXED
    assert grid.region((outside,), NOW) is Region.OUTSIDE
    assert grid.region((), NOW) is Region.UNKNOWN
    assert grid.prioritize((outside, CELL), NOW+15*ch.DAY) == (outside, CELL)
    assert grid.region((CELL,), NOW+15*ch.DAY) is Region.UNKNOWN
    service = photo_index.Service(session(), None, root=tmp_path, network=server.transport, keys=TRUST)
    service.revision = revision
    service.location(AT, (CELL,))
    assert service.status()["area"] == "interior"
    monkeypatch.setattr(photo_index, "time", NS(time=lambda: grid.expires))
    assert service.status()["area"] == "unknown" and service.status()["revision"] == 1
    assert service.prioritize((outside, CELL)) == (outside, CELL)


def test_initial_offline_backoff_survives_restart_without_an_etag(tmp_path):
    server = Server(release(tmp_path, surface=False, layers=False))
    db = server.channel(tmp_path)
    server.change = lambda url, response: Response(b"offline", 503)
    with pytest.raises(OSError):
        db.refresh(NOW, nothing)
    assert len(server.requests) == 1
    restarted = server.channel(tmp_path)
    assert restarted.local(NOW+1) is None
    assert restarted.refresh(NOW+2, nothing) is None and len(server.requests) == 1
    server.change = lambda url, response: response
    assert restarted.refresh(NOW+ch.RETRY, nothing).head.sequence == 1
    assert "If-None-Match" not in server.requests[1][1]
    restarted.live.write_bytes(b"lost")
    retry = server.channel(tmp_path)
    assert retry.local(NOW+ch.RETRY+1) is None
    assert retry.refresh(NOW+ch.RETRY+1, nothing).head.sequence == 1
    assert "If-None-Match" not in server.requests[-2][1]


def test_hide_pauses_updates_and_show_resumes_with_the_same_pinned_revision(tmp_path):
    server = Server(release(tmp_path, surface=False, layers=False))
    s = session()
    service = photo_index.Service(s, None, root=tmp_path/"data", network=server.transport, keys=TRUST)
    service.start()
    try:
        wait(s, lambda: service.update == "ready")
        assert service.status()["revision"] == 1
        s.options = replace(s.options, show_models=False)
        service.channel.next_check = 0
        service.wake.set()
        # The sleeping worker has observed the hide and yielded all resources.
        wait(s, lambda: not service.wake.is_set() or not service.thread.is_alive())
        assert service.thread.is_alive() and len(server.requests) == 2
        assert not service._idle()
        s.options = replace(s.options, show_models=True)
        service.wake.set()
        wait(s, lambda: len(server.requests) == 3)
        assert service.status()["revision"] == 1 and not service.status()["staged"]
        # A 200 with the same signed head (e.g. CDN changed ETag) is not an update.
        service.channel.next_check = 0
        service.channel.etag = ""
        service.wake.set()
        wait(s, lambda: len(server.requests) == 5 and service.channel.next_check > time.time()+ch.RETRY)
        assert not service.status()["staged"]
    finally:
        service.close()


def test_only_the_real_worker_can_read_the_channel_and_only_with_public_credentials(tmp_path, monkeypatch):
    from autoortho.photogrammetry import supervisor

    mount = NS(cfg=NS(paths=NS(xplane_path=str(tmp_path)), photogrammetry={"enabled": True}),
               _active_mountpoints=[])
    monkeypatch.setattr(supervisor.install, "xplane_root", lambda _: tmp_path)
    monkeypatch.setattr(supervisor, "publish", lambda **record: None)
    seen = []
    def spawn(*args, **kwargs):
        seen.append(kwargs["env"])
        return NS(pid=1234)
    monkeypatch.setattr(supervisor.subprocess, "Popen", spawn)
    for name in ("AO_TEST_PHOTO_LAB", "AO_PHOTO_TEST_SOURCE", "AO_PHOTO_TEST_CELLS", "AO_PHOTO_INDEX_OFF"):
        monkeypatch.delenv(name, raising=False)
    for name in ("AO_PHOTO_DATA_SIGNING_KEY", "AO_GOOGLE_DATASET_TOKEN", "AO_PHOTO_INDEX_ACTIVE"):
        monkeypatch.setenv(name, "private")
    control = supervisor.Supervisor(mount)
    try:
        control._spawn()
        assert seen[-1]["AO_PHOTO_INDEX_ACTIVE"] == "1"
        for switch in ("AO_TEST_PHOTO_LAB", "AO_PHOTO_TEST_SOURCE", "AO_PHOTO_TEST_CELLS", "AO_PHOTO_INDEX_OFF"):
            monkeypatch.setenv(switch, "1")
            control._spawn()
            assert "AO_PHOTO_INDEX_ACTIVE" not in seen[-1]
            monkeypatch.delenv(switch)
        assert all("AO_PHOTO_DATA_SIGNING_KEY" not in env and "AO_GOOGLE_DATASET_TOKEN" not in env
                   for env in seen)
    finally:
        control.sock.close()


def test_operator_checks_live_pointer_and_rejects_unlisted_files_or_bad_credits(tmp_path):
    first = release(tmp_path)
    server = Server(first)
    assert publisher.verify(first, TRUST, online=server.transport, active=True).head.sequence == 1
    server.publish(release(tmp_path, 2, surface=False, layers=False))
    with pytest.raises(ValueError, match="Published pointer"):
        publisher.verify(first, TRUST, online=server.transport, active=True)
    (first/"private.dsf").write_bytes(b"outside the register")
    with pytest.raises(ValueError, match="release files"):
        publisher.verify(first, TRUST)
    local = tmp_path/"release2"
    (local/"NOTICE.txt").write_bytes(b"changed")
    with pytest.raises(ValueError, match="inventory"):
        publisher.verify(local, TRUST)


def test_large_build_flushes_each_region_and_split_before_next_block(tmp_path, monkeypatch):
    spec = register(tmp_path/"private", 1)
    inputs = json.loads(spec.read_bytes())
    sample = inputs["layers"][0]
    inputs["layers"] = [dict(sample, region=region, bounds=[west, *BOUNDS[1:]])
                        for region, west in (("west", -99.4), ("east", -99.3), ("east", -99.2))]
    spec.write_bytes(cat.canonical(inputs))
    monkeypatch.setattr(publisher, "PART", 1)
    folder = tmp_path/"output"
    publisher.build(spec, folder, KEY)
    catalog = publisher.verify(folder, TRUST)
    for kind in ("placements", "rules"):
        assert {a.name for a in publisher.assets(catalog) if a.name.startswith(kind)} == {
            f"{kind}-west-1.zip", f"{kind}-east-1.zip", f"{kind}-east-2.zip"}


def packed_hints(*cells):
    from tools.photogrammetry.surface_index import build
    features = []
    for c in cells:
        w, e = c.lon-c.width/4, c.lon+c.width/4
        s, n = c.lat-c.height/4, c.lat+c.height/4
        points = [[w, s], [w, n], [e, n], [e, s], [w, s]]
        features.append(dict(type="Feature", geometry=dict(type="Polygon", coordinates=[points])))
    raw = build(dict(source=cat.SOURCE, layer="3d-surface", type="FeatureCollection",
                     as_of=NOW, features=features), baseline=True)
    return raw


def hints_at(*cells):
    return photo_index.SurfaceIndex(packed_hints(*cells), baseline=True)


def test_first_departure_keeps_hints_when_cache_is_unwritable(tmp_path, monkeypatch):
    marked = hints_at(CELL)
    monkeypatch.setattr(photo_index.SurfaceIndex, "bundled", lambda: marked)
    other = CELL.at(40.64, -73.78)
    server, s = Server(), session()
    root = tmp_path/"file"
    root.write_bytes(b"do not replace")
    service = photo_index.Service(s, None, root=root, network=server.transport, keys=TRUST)
    service.location(AT, (CELL,))
    assert not service.status()["built_in"]
    service.start()
    try:
        wait(s, lambda: service.update == "unavailable")
        assert service.prioritize((other, CELL)) == (CELL, other)
        assert service.status()["built_in"] and service.status()["area"] == "unknown"
        service.location((other.lat, other.lon), (other,))
        assert not service.status()["built_in"]
        assert not server.requests and root.read_bytes() == b"do not replace"
    finally:
        service.close()


def test_survey_beats_old_map_and_expiry_restores_hints(tmp_path, monkeypatch):
    server = Server(release(tmp_path))
    outside, other = CELL.at(0, -2), CELL.at(1, 1)
    service = photo_index.Service(session(), None, root=tmp_path, network=server.transport, keys=TRUST)
    service.baseline = hints_at(outside)
    service.location((outside.lat, outside.lon), (outside,))
    assert service.status()["built_in"]
    service.revision = server.channel(tmp_path).refresh(NOW, nothing)
    assert service.status()["area"] == "outside" and not service.status()["built_in"]
    assert service.prioritize((other, outside, CELL)) == (CELL, other, outside)
    monkeypatch.setattr(photo_index, "time", NS(time=lambda: NOW+12*ch.DAY))
    assert service.status()["built_in"] and service.status()["revision"]
    assert service.prioritize((other, outside, CELL)) == (outside, other, CELL)


def test_local_only_revision_cannot_erase_packaged_hints(tmp_path):
    server = Server(release(tmp_path, surface=False, layers=False))
    service = photo_index.Service(session(), None, root=tmp_path, network=server.transport, keys=TRUST)
    service.baseline = hints_at(CELL)
    service.revision = server.channel(tmp_path).refresh(NOW, nothing)
    service.location(AT, (CELL,))
    assert service.status()["built_in"] and service.status()["area"] == "unknown"
    assert service.prioritize((CELL.at(0, 0), CELL))[0] == CELL
    assert not service.pending


@pytest.mark.parametrize("surface,scope", [(False, cat.WORLD_HINTS), (True, "misspelled"), (True, cat.WORLD_HINTS)])
def test_signed_world_scope_needs_a_positive_only_grid(tmp_path, surface, scope):
    """Even an authenticated malformed edition cannot add negatives to a world map."""
    import gzip
    folder = release(tmp_path, surface=surface, layers=False)
    server = Server(folder)
    head = cat.Head.parse(server.pointer, NOW, keys=TRUST)
    doc = json.loads(gzip.decompress(server.files[head.catalog.url]))
    doc["surface_scope"] = scope
    packed = gzip.compress(cat.canonical(doc), mtime=0)
    server.files[head.catalog.url] = packed
    message = json.loads(head.body)
    message["catalog"].update(sha256=publisher.digest(packed), size=len(packed))
    server.pointer = publisher._signed(message, message["catalog"], KEY)
    db = server.channel(tmp_path)
    with pytest.raises(ValueError):
        db.refresh(NOW, nothing)
    assert not db.live.exists()
