"""World scans use synthetic tiles, an in-memory transport and temporary files."""
import base64
import json
from types import SimpleNamespace

import pytest

sh = pytest.importorskip("shapely", minversion="2.0")
from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.surface_index import Region
from autoortho.tests.test_photogrammetry_coverage_map import PRIVATE, face, field, record
from scripts import build_photo_index as command
from tools.photogrammetry import coverage_map as cm, world_coverage as wc

TEMPLATE = wc.PREFIX+"!1m4!1m3!1i{z}!2i{x}!3i{y}!2m2!1e2!2sml:xs:c:fixture!"+PRIVATE
SMALL = face((100, 200, 102, 202))
FULL = face((-64, -64, 8256, 8256))
STAMP = 1798261179


def tile_bytes(tile, *faces):
    content = record(tile, *faces)["response"]["content"]
    body = base64.b64decode(content["text"]).translate(cm.WIRE)
    envelope = b"".join(field(n, 0) for n in (2, 13, 14, 16, 18, 28, 29))
    return (body+envelope).translate(cm.WIRE)


class Clock:
    def __init__(self):
        self.now = STAMP
        self.delays = []

    def sleep(self, seconds):
        self.delays.append(seconds)
        self.now += seconds

    def time(self):
        return self.now

    monotonic = time


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    import socket
    def denied(*args, **kwargs):
        pytest.fail("Unexpected network or browser transport")
    monkeypatch.delenv(wc.TEMPLATE, raising=False)
    monkeypatch.delenv(wc.TOKEN, raising=False)
    monkeypatch.setattr(wc, "_SharedSession", denied)
    monkeypatch.setattr(cm.google_surface, "_curl", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(wc, "time", Clock())


def scan(db, fetch, limit=None, rolling=False):
    return wc.scan(db, SimpleNamespace(get=fetch), interval=1.5, maximum=limit, rolling=rolling)


def test_plan_has_no_network_or_writes_even_for_one_trillion_addresses(tmp_path, capsys):
    out = tmp_path/"new"
    command.main(["coverage", "--world", "--plan", "--output", str(out)])
    info = json.loads(capsys.readouterr().out)
    assert info["zoom"] == 20 and info["first_pass_requests"] == 1024
    assert info["exhaustive_requests"] == 1_099_511_627_776
    assert not info["grid_enumerated_at_target"] and not list(tmp_path.iterdir())
    plan = wc.Plan.select(20, strategy="exhaustive")
    assert plan.first(0) == (20, 179083, 418777)
    assert plan.first(4**20-1) == (20, 1048575, 1048575)
    assert plan.estimate(1)["worst_case_requests"] == 4**20


@pytest.mark.parametrize("extra", [
    ["--zoom", "24"], ["--zoom", "3", "--seed-zoom", "4"],
    ["--strategy", "positive", "--interior-zoom", "5"],
    ["--strategy", "exhaustive", "--seed-zoom", "0"],
    ["--min-zoom", "1"], ["--check-viewer"], ["--live"], ["--export", "foo"],
    ["--project", "test"], ["--interval", "nan"], ["--interval", "0"],
    ["--max-requests", "0"], ["--snapshot", "here"], ["test.har"],
])
def test_invalid_plan_never_contacts_service(extra):
    with pytest.raises(SystemExit):
        command.main(["coverage", "--world", "--plan", *extra])


def test_new_run_requires_an_explicit_layer(tmp_path):
    with pytest.raises(SystemExit):
        command.main(["coverage", "--world", "--output", str(tmp_path/"new")])
    assert not list(tmp_path.iterdir())
    with pytest.raises(SystemExit):
        command.main(["coverage", "--plan"])


@pytest.mark.parametrize("template", [
    "", TEMPLATE.replace("https", "http"), TEMPLATE.replace(".com", ".com.other"),
    TEMPLATE.replace("maps.googleapis.com", "someone@maps.googleapis.com"),
    TEMPLATE.replace("{x}", "{z}"), TEMPLATE.replace("{y}", "0"),
    TEMPLATE.replace("{z}", "{z!r}"), TEMPLATE+"/../other", TEMPLATE+"#fragment",
    TEMPLATE.replace("!1e2!", "!1e0!"), TEMPLATE+"\r\nHost: example.invalid",
])
def test_url_never_accepts_another_host_layer_or_address_order(template):
    with pytest.raises(wc.ScanError):
        wc.Layer(None, template, PRIVATE)


def test_blank_at_control_is_a_failure_and_does_not_advance(tmp_path):
    plan = wc.Plan.select(1, strategy="exhaustive")
    with wc.checkpoint(tmp_path/"test", plan) as db:
        with pytest.raises(wc.ScanError, match="known positive"):
            scan(db, tile_bytes)
        assert db.pending()[0] == plan.first(0)
        assert wc._progress(db)["done"] == 0
        with pytest.raises(wc.ScanError, match="incomplete"):
            db.finish(snapshot=True)


def test_every_seed_address_occurs_once_and_progress_survives_a_stop(tmp_path):
    plan = wc.Plan.select(3, strategy="exhaustive")
    tiles = []
    def fetch(tile):
        tiles.append(tile)
        return tile_bytes(tile, SMALL) if tile == plan.first(0) else tile_bytes(tile)
    file = tmp_path/"cursor"
    with wc.checkpoint(file, plan) as db:
        assert not scan(db, fetch, 5)
        assert wc.time.delays == [1.5]*4
        assert wc._progress(db)["queued"] == 59
    with pytest.raises(wc.ScanError, match="different scan"):
        with wc.checkpoint(file, wc.Plan.select(4)):
            pass
    with wc.checkpoint(file, plan) as db:
        assert scan(db, fetch)
        assert scan(db, fetch)
        assert len(tiles) == 64 and set(tiles) == {(3, x, y) for y in range(8) for x in range(8)}
        doc, report = db.finish()
    assert doc["viewer_dataset"] == cm.DATASET and "complete_bounds" not in doc
    assert report["grid_enumerated_at_target"] and report["retained_by_zoom"] == {3: 1}


def test_pruning_is_visible_and_exhaustive_recovers_a_hidden_island(tmp_path):
    island = (2, 3, 3)
    reports = {}
    for strategy in ("positive", "edges", "exhaustive"):
        plan = wc.Plan.select(2, None if strategy == "exhaustive" else 1, strategy=strategy)
        def fetch(tile):
            return tile_bytes(tile, SMALL) if tile in ((1, 0, 0), (2, 0, 1), island) else tile_bytes(tile)
        with wc.checkpoint(tmp_path/strategy, plan) as db:
            assert scan(db, fetch)
            _, reports[strategy] = db.finish()
    for strategy in ("positive", "edges"):
        assert reports[strategy]["islands"] == 1 and reports[strategy]["tiles"] == 8
        assert not reports[strategy]["grid_enumerated_at_target"]
    assert reports["exhaustive"]["tiles"] == 16 and reports["exhaustive"]["islands"] == 2


def test_solid_interior_retained_only_with_edge_shortcut_and_partial_pass_ignored(tmp_path):
    def fetch(tile):
        if tile == (2, 0, 1):
            return tile_bytes(tile, FULL)
        if tile in ((2, 1, 0), (3, 2, 0), (3, 0, 2)):
            return tile_bytes(tile, SMALL)
        return tile_bytes(tile)
    for strategy in ("positive", "edges"):
        plan = wc.Plan.select(3, 2, 2 if strategy == "edges" else None, strategy)
        with wc.checkpoint(tmp_path/strategy, plan) as db:
            assert not scan(db, fetch, 17)
            with pytest.raises(wc.ScanError, match="Incomplete"):
                db.finish()
            _, preview = db.finish(snapshot=True)
            assert preview["completed_zoom"] == 2 and preview["tiles"] == 16
            assert preview["retained_by_zoom"] == {2: 2}
            assert scan(db, fetch)
            _, report = db.finish()
        if strategy == "edges":
            assert report["retained_by_zoom"] == {2: 1, 3: 1}
            assert report["tiles"] == 20 and report["lowest_used_zoom"] == 2
        else:
            assert report["retained_by_zoom"] == {3: 2} and report["tiles"] == 24


def test_descendants_replace_whole_area_and_holes_remain_open(tmp_path):
    def fetch(tile):
        if tile[0] == 0:
            return tile_bytes(tile, FULL)
        if tile == (1, 0, 0):
            return tile_bytes(tile, face((0, 0, 8192, 2048)), face((0, 6144, 8192, 8192)),
                              face((0, 2048, 2048, 6144)), face((6144, 2048, 8192, 6144)))
        return tile_bytes(tile)
    with wc.checkpoint(tmp_path/"test", wc.Plan.select(1, 0)) as db:
        assert scan(db, fetch)
        doc, report = db.finish()
    assert report["holes"] == 1 and report["retained_by_zoom"] == {1: 1}
    geom = sh.geometry.shape(doc["features"][0]["geometry"])
    assert geom.bounds[2] <= 0 and not sh.contains_xy(geom, -90, 45)


def test_empty_mesh_truncated_or_other_dataset_never_mean_empty_ground(tmp_path):
    plan = wc.Plan.select(2)
    tile = plan.first(0)
    good = tile_bytes(tile, SMALL)
    for bad in (b"", good[:-1], tile_bytes((1, 1, 1), FULL),
                tile_bytes(tile, face((0, 0, 64, 64), dataset="other")),
                tile_bytes(tile, face((0, 0, 64, 64), indices=())),
                tile_bytes(tile, face((0, 0, 64, 64), indices=(1, 3, 9)))):
        with wc.checkpoint(tmp_path/"test", plan) as db:
            with pytest.raises(wc.ScanError):
                scan(db, lambda _: bad)
            assert wc._progress(db)["done"] == 0


def test_update_window_requires_opt_in_and_oldest_date_is_reported(tmp_path):
    with wc.checkpoint(tmp_path/"test", wc.Plan.select(1)) as db:
        assert not scan(db, lambda t: tile_bytes(t, SMALL), 1)
        wc.time.now += 86400
        with pytest.raises(wc.ScanError, match="Daily"):
            scan(db, lambda t: pytest.fail("Second edition was contacted"))
        assert scan(db, tile_bytes, rolling=True)
        doc, report = db.finish()
        assert report["multiple_updates"] and doc["as_of"] == STAMP
        assert report["last_at"] >= STAMP+86400


def test_transfer_spanning_daily_update_keeps_previous_cursor(tmp_path):
    def change(tile):
        wc.time.now += 86400
        return tile_bytes(tile, SMALL)
    with wc.checkpoint(tmp_path/"test", wc.Plan.select(1)) as db:
        with pytest.raises(wc.ScanError, match="during transfer"):
            scan(db, change)
        assert wc._progress(db)["done"] == 0


class MockSession:
    def __init__(self, fetch):
        self.fetch = fetch
        self.calls = []

    def close(self):
        pass

    def get(self, url, **kw):
        match = cm.TILE.match(url[len(wc.PREFIX):])
        tile = tuple(map(int, match.group(1, 2, 3)))
        self.calls.append(("GET", tile, kw))
        status, mime, raw = self.fetch(tile)
        return SimpleNamespace(status_code=status, headers={"Content-Type": mime}, content=raw)


@pytest.mark.parametrize("status", [204, 301, 400, 401, 403, 404, 429, 500])
def test_http_failure_stops_on_that_tile_without_retries(tmp_path, status):
    plan = wc.Plan.select(2)
    def fetch(t):
        if t == plan.first(0):
            return 200, cm.MIME, tile_bytes(t, SMALL)
        return status, cm.MIME, b"blocked"
    session = MockSession(fetch)
    layer = wc.Layer(session, TEMPLATE, PRIVATE)
    with wc.checkpoint(tmp_path/"test", plan) as db:
        with pytest.raises(wc.ScanError, match=str(status)):
            wc.scan(db, layer, interval=1, maximum=None, rolling=False)
        assert db.pending()[0] == plan.first(1)
    assert len(session.calls) == 2


def test_wrong_content_and_private_transport_errors_do_not_escape():
    def private(tile):
        raise OSError(PRIVATE)
    for f in (private, lambda t: (200, "text/html", b"ok"),
              lambda t: (200, cm.MIME, b"X"*(cm.MAX_TILE+1))):
        with pytest.raises(wc.ScanError) as error:
            wc.Layer(MockSession(f), TEMPLATE, PRIVATE).get((0, 0, 0))
        assert PRIVATE not in str(error.value)


def test_command_two_passes_budget_resume_snapshot_and_real_runtime_lookup(tmp_path, monkeypatch, capsys):
    from curl_cffi import CurlHttpVersion
    def fetch(tile):
        if tile in ((1, 0, 0), (2, 0, 0)):
            raw = tile_bytes(tile, SMALL)
        else:
            raw = tile_bytes(tile)
        return 200, cm.MIME+"; charset=x-user-defined", raw
    session = MockSession(fetch)
    def create(**kw):
        assert kw["trust_env"] is False and kw["impersonate"] == "firefox"
        return session
    monkeypatch.setattr(wc, "_SharedSession", create)
    monkeypatch.setenv(wc.TEMPLATE, TEMPLATE)
    monkeypatch.setenv(wc.TOKEN, PRIVATE)
    dest, preview = tmp_path/"output", tmp_path/"earlier"
    args = ["coverage", "--world", "--zoom", "2", "--seed-zoom", "1", "--output", str(dest)]
    command.main(args+["--max-requests", "5"])
    assert not dest.exists() and len(session.calls) == 5
    journal = tmp_path/"output.scan.sqlite3"
    assert journal.exists() and PRIVATE.encode() not in journal.read_bytes()
    assert PRIVATE not in str(capsys.readouterr())
    monkeypatch.delenv(wc.TEMPLATE)
    command.main(args+["--plan"])
    info = json.loads(capsys.readouterr().out)
    assert info["queued"] == 3 and info["done"] == 5 and not info["complete"]
    command.main(args+["--snapshot", str(preview)])
    assert json.loads((preview/"report.json").read_bytes())["completed_zoom"] == 1
    assert len(session.calls) == 5 and not dest.exists()
    monkeypatch.setenv(wc.TEMPLATE, TEMPLATE)
    command.main(args)
    assert len(session.calls) == len(set(t for _, t, _ in session.calls)) == 8
    for method, tile, kw in session.calls:
        assert method == "GET" and kw["allow_redirects"] is False and kw["discard_cookies"]
        assert not kw["default_headers"]
        assert kw["http_version"] == CurlHttpVersion.V2TLS
        assert kw["accept_encoding"] == "gzip, deflate, br, zstd"
        assert kw["headers"] == {
            **wc.TILE_HEADERS,
            "Authorization": "Bearer "+PRIVATE,
        }
    doc = json.loads((dest/"surface.geojson").read_bytes())
    assert "complete_bounds" not in doc and doc["viewer_dataset"] == cm.DATASET
    local = cm.SurfaceIndex((dest/cm.BASE_NAME).read_bytes(), baseline=True)
    pt = sh.geometry.shape(doc["features"][0]["geometry"]).representative_point()
    assert local.lookup(Cell.at(pt.y, pt.x), STAMP) is Region.MIXED
    assert local.lookup(Cell.at(0, 0), STAMP) is Region.UNKNOWN
    assert all(PRIVATE.encode() not in f.read_bytes() for f in dest.iterdir())
    assert PRIVATE not in str(capsys.readouterr())
    with pytest.raises(SystemExit):
        command.main(args)
    assert len(session.calls) == 8


def test_union_batches_preserve_islands_without_a_global_array():
    result = wc._merge(sh.box(i*2, 0, i*2+1, 1) for i in range(258))
    assert result.area == 258 and len(result.geoms) == 258


def test_control_on_selector_or_date_change_counts_against_budget(tmp_path):
    plan = wc.Plan.select(1)
    def fetch(tile):
        return 200, cm.MIME, tile_bytes(tile, SMALL) if tile == plan.first(0) else tile_bytes(tile)
    session = MockSession(fetch)
    first = wc.Layer(session, TEMPLATE, None)
    second = wc.Layer(session, TEMPLATE.replace("fixture", "changed"), None)
    with wc.checkpoint(tmp_path/"test", plan) as db:
        def one(layer):
            assert not wc.scan(db, layer, interval=1, maximum=1, rolling=True)
        one(first)
        one(second)
        assert db.pending()[0] == plan.first(1)
        assert wc._progress(db)["control_rechecks"] == 1
        one(second)
        assert db.pending()[0] == plan.first(2)
        wc.time.now += 86400
        session.fetch = lambda t: (200, cm.MIME, tile_bytes(t))
        with pytest.raises(wc.ScanError, match="control"):
            one(second)
        assert db.pending()[0] == plan.first(2)
        session.fetch = fetch
        one(second)
        assert wc._progress(db)["control_rechecks"] == 2
        assert wc.scan(db, second, interval=1, maximum=2, rolling=True)
        _, report = db.finish()
        assert report["multiple_updates"] and report["control_rechecks"] == 2
        assert report["tiles"] == 4


def test_failed_export_keeps_checkpoint_and_can_finish_offline(tmp_path, monkeypatch):
    out = tmp_path/"final"
    path = tmp_path/"final.scan.sqlite3"
    plan = wc.Plan.select(1)
    with wc.checkpoint(path, plan) as db:
        assert scan(db, lambda t: tile_bytes(t, SMALL) if t == plan.first(0) else tile_bytes(t))
    def failed(doc, report, folder):
        folder.mkdir()
        (folder/"surface.geojson").write_bytes(b"incomplete")
        raise OSError("Full disk")
    args = ["coverage", "--world", "--zoom", "1", "--output", str(out)]
    with monkeypatch.context() as ctx:
        ctx.setattr(cm, "compile_map", failed)
        with pytest.raises(SystemExit):
            command.main(args)
    assert list(tmp_path.iterdir()) == [path]
    command.main(args)
    assert (out/cm.BASE_NAME).exists()
    body = path.read_bytes()
    command.main(args+["--plan"])
    assert path.read_bytes() == body


def test_missing_saved_shape_prevents_final_output(tmp_path):
    with wc.checkpoint(tmp_path/"test", wc.Plan.select(1)) as db:
        assert scan(db, lambda t: tile_bytes(t, SMALL))
        with db.db:
            db.db.execute("DELETE FROM nodes WHERE x=1 AND y=1")
        with pytest.raises(wc.ScanError, match="geometry missing"):
            db.finish()


def test_interruption_repeats_only_the_interrupted_address(tmp_path):
    file = tmp_path/"test"
    plan = wc.Plan.select(2)
    def fetch(tile):
        if tile == plan.first(3):
            raise KeyboardInterrupt
        return tile_bytes(tile, SMALL)
    with wc.checkpoint(file, plan) as db, pytest.raises(KeyboardInterrupt):
        scan(db, fetch)
    with wc.checkpoint(file, plan) as db:
        assert db.pending()[0] == plan.first(3)
        assert scan(db, tile_bytes)
        _, report = db.finish()
    assert report["tiles"] == 16 and report["retained_by_zoom"] == {2: 3}


def test_local_forecast_changes_no_scan_options_and_is_never_input_to_requests(tmp_path, capsys):
    # A preview where only the NW quadrant is blue gives 4+4+16 tiles at
    # levels 1, 2, 3 in a positive search (tile boundary contacts may add work).
    area = sh.box(.01, .01, .49, .49)
    doc, _ = cm._document(area, STAMP, {})
    path = tmp_path/"surface.geojson"
    path.write_text(json.dumps(doc))
    args = ["coverage", "--world", "--estimate-from", str(path)]
    command.main(args+["--plan", "--seed-zoom", "1", "--zoom", "3", "--strategy", "positive"])
    info = json.loads(capsys.readouterr().out)
    assert info["preview_estimate"]["estimates_by_zoom"] == {"1": 4, "2": 4, "3": 16}
    assert info["preview_estimate"]["estimated_requests"] == 24
    fine = wc.estimate_from(wc.Plan.select(20, 5), path, 1)
    assert fine["estimates_by_zoom"][20] < 4**20
    direct = wc.estimate_from(wc.Plan.select(20, strategy="exhaustive"), path, 1)
    assert direct["estimated_requests"] == 4**20
    with pytest.raises(SystemExit):
        command.main(args+["--output", str(tmp_path/"dest")])
    path.write_text(json.dumps(dict(doc, viewer_dataset="other")))
    with pytest.raises(SystemExit):
        command.main(args+["--plan"])
    assert list(tmp_path.iterdir()) == [path]


def test_full_tile_with_a_tiny_void_still_gets_all_four_children(tmp_path):
    def fetch(tile):
        if tile[0] == 0:
            return tile_bytes(tile, face((0, 0, 8192, 4096)), face((0, 4098, 8192, 8192)),
                              face((0, 4096, 4096, 4098)), face((4098, 4096, 8192, 4098)))
        return tile_bytes(tile, SMALL)
    with wc.checkpoint(tmp_path/"test", wc.Plan.select(1, 0, 0)) as db:
        assert scan(db, fetch)
        _, report = db.finish()
    assert report["tiles"] == 5 and report["retained_by_zoom"] == {1: 4}


def test_unknown_wire_fields_and_an_address_alone_do_not_certify_a_blank():
    tile = (20, 179083, 418777)
    address_only = base64.b64decode(record(tile)["response"]["content"]["text"])
    unknown = tile_bytes(tile)+field(33, 0).translate(cm.WIRE)
    for raw in (address_only, unknown):
        with pytest.raises(wc.ScanError):
            wc._decode(tile, raw)
    exact, detected, _ = wc._decode(tile, tile_bytes(tile, FULL))
    assert detected and exact.equals(cm._box(tile))


def test_complete_search_can_end_before_any_target_tiles_are_needed(tmp_path):
    plan = wc.Plan.select(20, seed=1, interior=1)
    with wc.checkpoint(tmp_path/"test", plan) as db:
        assert scan(db, lambda t: tile_bytes(t, FULL) if t == plan.first(0) else tile_bytes(t))
        _, report = db.finish()
    assert report["completed_zoom"] == 20 and not report["grid_enumerated_at_target"]
    assert report["highest_verified_zoom"] == report["highest_used_zoom"] == 1
    assert report["lowest_used_zoom"] == 1 and report["tiles"] == 4


def test_rolling_run_waits_for_daily_boundary_and_verifies_control(tmp_path):
    plan = wc.Plan.select(1)
    session = MockSession(lambda t: (200, cm.MIME, tile_bytes(t, SMALL)))
    layer = wc.Layer(session, TEMPLATE, None)
    with wc.checkpoint(tmp_path/"test", plan) as db:
        assert not wc.scan(db, layer, interval=1, maximum=1, rolling=True)
        wc.time.now = (wc._window(STAMP)+1)*86400+wc.BOUNDARY-2
        assert wc.scan(db, layer, interval=1, maximum=4, rolling=True)
        _, report = db.finish()
    assert wc.time.delays[0] == pytest.approx(2.1)
    assert session.calls[0][1] == session.calls[1][1] == plan.first(0)
    assert report["control_rechecks"] == 1 and report["multiple_updates"]


def test_slow_first_request_does_not_hold_up_batch_and_gap_survives_failure(tmp_path):
    from threading import Event

    plan = wc.Plan.select(4)
    file = tmp_path/"sparse"
    late = plan.first(1)
    released = Event()
    # With an ordered window the 80th request could never be scheduled.
    def fetch(tile):
        if tile == late:
            assert released.wait(5)
            raise wc.ScanError("slow failure")
        if tile == plan.first(80):
            released.set()
        return tile_bytes(tile, SMALL) if tile == plan.first(0) else tile_bytes(tile)

    with wc.checkpoint(file, plan) as db, pytest.raises(wc.ScanError, match="slow failure"):
        wc.scan(db, SimpleNamespace(get=fetch), interval=0, maximum=None, rolling=False, parallel=4)

    with wc.checkpoint(file, plan) as db:
        done = db.levels()[0]["done"]
        assert done > 64 and 1 in db.gaps and db.pending()[0] == late
        expected = [plan.first(n) for n in sorted(db.gaps)]
        expected.extend(plan.first(n) for n in range(done+len(db.gaps), 256))
        seen = []

        def resume(tile):
            seen.append(tile)
            return tile_bytes(tile)
        assert wc.scan(db, SimpleNamespace(get=resume), interval=0, maximum=None, rolling=False, parallel=1)
        assert seen == expected
        assert not db.gaps and db.levels()[0]["done"] == 256


def test_failed_batch_rolls_back_geometry_counters_and_gaps(tmp_path):
    plan = wc.Plan.select(3, seed=2)
    file = tmp_path/"rollback"
    with wc.checkpoint(file, plan) as db:
        assert not scan(db, lambda tile: tile_bytes(tile, SMALL), limit=1)
        before = db.levels()
        db.db.execute("""CREATE TEMP TRIGGER fail BEFORE UPDATE OF done ON levels
                         BEGIN SELECT RAISE(ABORT,'synthetic error'); END""")
        tile = plan.first(3)
        raw = tile_bytes(tile, SMALL)
        with pytest.raises(wc.sqlite3.IntegrityError, match="synthetic"):
            db.accept_many(before[0].copy(), [(3, tile, wc._decode(tile, raw), len(raw), STAMP)], None)
    with wc.checkpoint(file, plan) as db:
        assert db.levels() == before and not db.gaps
        assert db.db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == 1


def test_native_protobuf_parity_and_invalid_input():
    native = wc.coverage_native
    if native.library() is None:
        pytest.skip("Build the optional C reader first")
    tile = (5, 1, 3)
    for faces in [(), (SMALL,), (FULL, SMALL)]:
        blob = tile_bytes(tile, *faces).translate(cm.WIRE)
        assert native.parse_tile(tile, blob, cm.DATASET) == wc._python_tile(tile, blob)
        for bad in (blob[:-1], blob+b"\x80", blob+field(31, 0), blob+b"\x80"*10):
            with pytest.raises(ValueError):
                native.parse_tile(tile, bad, cm.DATASET)
        with pytest.raises(ValueError):
            native.parse_tile((5, 3, 1), blob, cm.DATASET)
        if faces:
            with pytest.raises(ValueError):
                native.parse_tile(tile, blob, "wrong")


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_transient_retry_respects_request_budget_and_backoff(tmp_path, status):
    plan = wc.Plan.select(2)
    first = plan.first(0)
    seen = []
    def fetch(tile):
        seen.append(tile)
        if len(seen) == 2:
            return status, cm.MIME, b""
        return 200, cm.MIME, tile_bytes(tile, SMALL)
    layer = wc.Layer(MockSession(fetch), TEMPLATE, PRIVATE)
    with wc.checkpoint(tmp_path/"test", plan) as db:
        assert not wc.scan(db, layer, interval=0, maximum=3, parallel=1, rolling=True, retries=2)
        assert seen == [first, plan.first(1), plan.first(1)]
        assert wc.time.delays == [5] and db.performance["retries"] == 1
        assert db.pending()[0] == plan.first(2)


@pytest.mark.parametrize("status", [301, 400, 401, 403, 404, 429, 501])
def test_permanent_status_is_never_retried(tmp_path, status):
    layer = wc.Layer(MockSession(lambda _: (status, cm.MIME, b"")), TEMPLATE, PRIVATE)
    with wc.checkpoint(tmp_path/"test", wc.Plan.select(2)) as db:
        with pytest.raises(wc.ScanError, match=f"HTTP {status}"):
            wc.scan(db, layer, interval=0, maximum=None, parallel=1, rolling=True, retries=3)
        assert len(layer.session.calls) == 1 and not wc.time.delays


def test_retries_do_not_ignore_retry_after_or_repeat_forever(tmp_path):
    reply = SimpleNamespace(status_code=503, headers={"Retry-After": "60"})
    with pytest.raises(wc.ScanError) as error:
        wc.Layer.content((0,0,0), reply)
    assert not isinstance(error.value, wc.TemporaryError)
    layer = wc.Layer(MockSession(lambda _: (500, cm.MIME, b"")), TEMPLATE, PRIVATE)
    with wc.checkpoint(tmp_path/"test", wc.Plan.select(2)) as db:
        with pytest.raises(wc.TemporaryError):
            wc.scan(db, layer, interval=0, maximum=None, parallel=1, rolling=True, retries=2)
        assert len(layer.session.calls) == 3 and wc.time.delays == [5,10]


def test_premerge_survives_resume_and_checks_source_geometry(tmp_path):
    plan = wc.Plan.select(4, strategy="exhaustive")
    def fetch(tile):
        return tile_bytes(tile, SMALL if tile[1] % 3 else FULL)
    with wc.checkpoint(tmp_path/"reference", plan) as db:
        assert scan(db, fetch)
        reference, expected = db.finish()
    path = tmp_path/"cache"
    with wc.checkpoint(path, plan) as db, db.merging():
        assert not scan(db, fetch, limit=130)
    with wc.checkpoint(path, plan) as db, db.merging():
        assert scan(db, fetch)
    with wc.checkpoint(path, plan, read_only=True) as db:
        assert db.db.execute("SELECT SUM(n) FROM unions").fetchone()[0] == 256
        doc, report = db.finish()
        assert report["retained_by_zoom"] == expected["retained_by_zoom"]
        assert sh.geometry.shape(doc["features"][0]["geometry"]).equals(
            sh.geometry.shape(reference["features"][0]["geometry"]))
    with wc.checkpoint(path, plan) as db:
        with db.db:
            db.db.execute("UPDATE nodes SET area=x'01' WHERE x=0 AND y=0")
        with pytest.raises(wc.ScanError, match="Invalid checkpoint geometry"):
            db.finish()


def test_unfinished_union_is_safe_and_branch_never_replaces_children(tmp_path):
    plan = wc.Plan.select(3, seed=2, interior=2)
    split = plan.first(0)
    def fetch(tile):
        if tile == split:
            return tile_bytes(tile, SMALL)
        return tile_bytes(tile, FULL) if tile[0] == 2 else tile_bytes(tile)
    path = tmp_path/"test"
    with wc.checkpoint(path, plan) as db, db.merging():
        assert not scan(db, fetch, limit=17)
        _, report = db.finish(snapshot=True)
        assert report["retained_by_zoom"] == {2: 16}
    with wc.checkpoint(path, plan) as db:
        with db.db:
            db.db.execute("DELETE FROM unions")
        assert scan(db, fetch)
        _, report = db.finish()
        assert report["retained_by_zoom"] == {2: 15}


@pytest.fixture
def world_register(tmp_path):
    """Small real scan, including a refinement, with no browser or connection."""
    from autoortho.tests.test_photogrammetry_index_channel import NOW
    from tools.photogrammetry import index_release as pub, world_release
    out = tmp_path/"world"
    wc.time.now = NOW-200
    def fetch(tile):
        return tile_bytes(tile, SMALL) if tile in ((1, 0, 0), (2, 0, 1)) else tile_bytes(tile)
    with wc.checkpoint(tmp_path/"scan", wc.Plan.select(2, 1)) as db:
        assert scan(db, fetch)
        doc, report = db.finish()
    cm.compile_map(doc, report, out)
    source = dict(file="surface.geojson", source=cm.SOURCE, layer="3d-surface", format=world_release.FORMAT,
                  sha256=report["geometry_sha256"], report_sha256=pub.file_digest(out/"report.json"),
                  as_of=report["as_of"], expires=NOW+3600, permission="Synthetic test only",
                  credit="Generated data", redistribute_index=True)
    spec = dict(tag="photo-v1-20261226.2", sequence=2, issued=NOW, expires=NOW+7200,
                mode="indexed", layers=[], surface=source)
    path = out/"register.json"
    path.write_text(json.dumps(spec))
    return path


def test_world_publication_replaces_stale_hints_without_filtering_discovery(world_register, tmp_path, monkeypatch):
    from autoortho.photogrammetry import photo_index
    from autoortho.tests.test_photogrammetry_index_channel import (
        CELL, KEY, NOW, TRUST, Server, hints_at, nothing, session)
    from tools.photogrammetry import index_release as pub, surface_index
    # Neither GeoJSON reprocessing nor an increased export size limit is needed.
    baseline = hints_at(CELL)
    monkeypatch.setattr(cm.google_surface, "LIMIT", 5)
    monkeypatch.setattr(surface_index, "_raster", lambda *_: pytest.fail("Unexpected rasterization"))
    out = tmp_path/"v2"
    pub.build(world_register, out, KEY)
    server = Server(out)
    catalog = pub.verify(out, TRUST, online=server.transport, active=True)
    assert catalog.world_hints and not catalog.layers
    db = server.channel(tmp_path)
    rev = db.refresh(NOW, nothing)
    assert rev.surface.as_of == NOW-200
    assert not list(out.glob("*.geojson")) and not (out/"report.json").exists()
    data = json.loads((world_register.parent/"surface.geojson").read_bytes())
    p = sh.geometry.shape(data["features"][0]["geometry"]).representative_point()
    current, neutral = Cell.at(p.y, p.x), Cell.at(0, 0)
    assert rev.surface.lookup(current, NOW) in (Region.INTERIOR, Region.MIXED)
    assert rev.surface.lookup(CELL, NOW) is Region.UNKNOWN
    service = photo_index.Service(session(), None, root=db.root, network=server.transport, keys=TRUST)
    service.baseline = baseline
    service.location((CELL.lat, CELL.lon), (CELL,))
    service.revision = service.channel.local(NOW)
    cells = (neutral, CELL, current)
    assert service.prioritize(cells) == (current, neutral, CELL)
    status = service.status()
    assert status["map_source"] == "github" and status["area"] == "unknown" and not status["built_in"]
    # Expiry of the map precedes expiry of the catalog. It restores the bundle.
    monkeypatch.setattr(photo_index, "time", SimpleNamespace(time=lambda: NOW+3600))
    assert service.prioritize(cells) == (CELL, neutral, current)
    assert service.status()["built_in"] and service.status()["map_source"] == "bundled"


@pytest.mark.parametrize("fault", ["partial", "wrong_dataset", "altered_report", "wrong_zoom",
                                   "missing_tiles", "bad_geometry", "bad_hints", "expired", "future",
                                   "misdated", "bounds", "unapproved", "nonpositive", "wrong_layer"])
def test_unverified_world_scan_cannot_be_issued(tmp_path, world_register, fault):
    from autoortho.tests.test_photogrammetry_index_channel import KEY
    from tools.photogrammetry import index_release as pub
    spec = json.loads(world_register.read_bytes())
    source = spec["surface"]
    folder = world_register.parent
    path = folder/"report.json"
    report = json.loads(path.read_bytes())
    if fault == "partial":
        report["completed_zoom"] -= 1
    elif fault == "wrong_dataset":
        report["dataset"] = "other"
    elif fault == "wrong_zoom":
        report["highest_verified_zoom"] -= 1
    elif fault == "missing_tiles":
        report["levels"][0]["done"] -= 1
    elif fault == "bad_geometry":
        (folder/"surface.geojson").write_bytes(b"other")
    elif fault == "bad_hints":
        (folder/cm.BASE_NAME).write_bytes(b"other")
    elif fault == "expired":
        source["expires"] = spec["issued"]
    elif fault == "future":
        spec["issued"] = report["last_at"]-1
    elif fault == "misdated":
        source["as_of"] += 1
    elif fault == "bounds":
        source["complete_bounds"] = [-180, -85, 180, 85]
    elif fault == "unapproved":
        source["redistribute_index"] = False
    elif fault == "nonpositive":
        report["positive_hints_only"] = False
    elif fault == "wrong_layer":
        source["layer"] = "terrain"
    path.write_text(json.dumps(report))
    if fault != "altered_report":
        source["report_sha256"] = pub.file_digest(path)
    world_register.write_text(json.dumps(spec))
    with pytest.raises(ValueError):
        pub.build(world_register, tmp_path/"release", KEY)
    assert not (tmp_path/"release"/"channel.json").exists()
