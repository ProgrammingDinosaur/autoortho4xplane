"""Offline integration checks for the Firefox panel and foreground map handoff."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

import pytest

pytest.importorskip("shapely", minversion="2.0")
from autoortho.tests.test_photogrammetry_coverage_map import (
    CHILD, PARENT, PRIVATE, archive, face, record,
)
from scripts import build_photo_index
from tools.photogrammetry import coverage_map as cm, google_surface, map_capture


def example(tmp_path):
    square = face((0, 0, 1024, 1024))
    item = record(PARENT, square, firefox=True)
    empty = record((9, 115, 227))
    finer = record(CHILD, face((0, 0, 256, 256)))
    unavailable = record((9, 115, 226))
    unavailable["response"]["content"].pop("text")
    return archive(tmp_path/"test.har", item, empty, finer, unavailable, finer)


def test_firefox_to_builder_with_browser_events(tmp_path):
    node = shutil.which("node")
    if not node or int(subprocess.check_output([node, "--version"]).split(b".")[0][1:]) < 18:
        pytest.skip("Node 18+ runs the Firefox API test doubles")
    har = example(tmp_path)
    entries = json.loads(har.read_bytes())["log"]["entries"]
    errors = [
        record(CHILD, face((0, 0, 128, 128), dataset="wrong-layer")),
        record(CHILD, face((0, 0, 128, 128)), body_tile=PARENT),
        record(CHILD, face((0, 0, 128, 128)), date="2026-12-26T11:00:04Z"),
        record(PARENT, face((0, 0, 256, 256))),
    ]
    payload = dict(viewer=google_surface.VIEWER, records=entries, errors=errors)
    script = Path(cm.__file__).with_name("check_map_panel.cjs")
    proc = subprocess.run([node, str(script)], input=json.dumps(payload).encode(), timeout=20,
                          capture_output=True)
    assert not proc.returncode, proc.stderr.decode(errors='replace')
    packed = json.loads(proc.stdout)
    data = packed["content"].encode()
    assert int(map_capture.NAME.fullmatch(packed["name"])[1]) == len(data)
    assert PRIVATE.encode() not in data
    for hidden in (b"googleapis.com", b"headers", b"ml:xs:", b"request", b"sample", b"cookie"):
        assert hidden not in data
    saved = tmp_path/packed["name"]
    saved.write_bytes(data)
    actual, report = cm.extract([saved])
    expected, other = cm.extract([har])
    assert actual == expected
    assert report["counts"]["missing_tiles"] == other["counts"]["missing_tiles"] == 1
    assert report["tiles"] == other["tiles"] == 3
    assert cm.extract([har, saved])[0] == expected
    assert report["levels"] == other["levels"]


def saved_map():
    import base64
    data = cm._body(record(PARENT, face((0, 0, 1024, 1024)))["response"]["content"])
    polygon, = cm._polygons(PARENT, data)
    pair = [base64.b64encode(field).decode() for field in cm._geometry(polygon)]
    return dict(format=map_capture.FORMAT, dataset=cm.DATASET,
                tiles=[[*PARENT, 1798255768, 0, [pair]]])


def test_live_compiles_only_the_new_map_and_leaves_the_original(tmp_path, monkeypatch):
    data = json.dumps(saved_map()).encode()
    old = tmp_path/"autoortho-map-1234567890100-8.aomap"
    old.write_bytes(b"old file")
    expected = tmp_path/f"autoortho-map-1234567890123-{len(data)}.aomap"
    original = map_capture.wait_for_map

    def simulate_download(directory):
        assert directory == tmp_path
        n = 0

        def deliver(_):
            nonlocal n
            n += 1
            if n == 1:
                expected.write_bytes(data[:9])
            elif n == 2:
                expected.write_bytes(data)
            else:
                pytest.fail("Complete file was ignored")
        return original(directory, pause=deliver)

    def unexpected(*args, **kwargs):
        pytest.fail("Unexpected network access")

    monkeypatch.setattr(map_capture, "wait_for_map", simulate_download)
    monkeypatch.setattr(google_surface, "_curl", unexpected)
    output = tmp_path/"out"
    build_photo_index.main(["coverage", "--live", str(tmp_path), "--output", str(output)])
    assert old.read_bytes() == b"old file" and expected.read_bytes() == data
    report = json.loads((output/"report.json").read_bytes())
    packed = (output/cm.BASE_NAME).read_bytes()
    assert report["hints_sha256"] == hashlib.sha256(packed).hexdigest()
    assert report["input"] == "firefox-panel"
    assert report["tiles"] == 1
    assert cm.SurfaceIndex(packed, baseline=True).as_of == report["as_of"]


def test_live_defaults_to_downloads_and_a_new_local_output(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    source = json.dumps(saved_map()).encode()

    def ready(folder):
        assert folder == tmp_path/"Downloads"
        return source

    monkeypatch.setattr(map_capture, "wait_for_map", ready)
    build_photo_index.main(["coverage", "--live"])
    folder, = (tmp_path/"build"/"photo-index-plan").glob("map-*Z")
    assert (folder/cm.BASE_NAME).is_file()
    output = capsys.readouterr()
    assert str(folder) in output.err and json.loads(output.out)["tiles"] == 1


def test_incomplete_or_oversize_download_cannot_start_a_build(tmp_path):
    def publish(_):
        (tmp_path/"autoortho-map-1234567890123-3.aomap").write_bytes(b"four")

    with pytest.raises(ValueError):
        map_capture.wait_for_map(tmp_path, pause=publish)
    with pytest.raises(ValueError):
        cm.extract([json.dumps({"log": {"entries": []}}).encode()])


def test_live_accepts_only_one_complete_download(tmp_path):
    def simultaneous(_):
        for i in (1, 2):
            (tmp_path/f"autoortho-map-123456789012{i}-1.aomap").write_bytes(b"1")
    with pytest.raises(ValueError):
        map_capture.wait_for_map(tmp_path, pause=simultaneous)
    with pytest.raises(TimeoutError):
        map_capture.wait_for_map(tmp_path, timeout=0)
    with pytest.raises(ValueError):
        map_capture.wait_for_map(tmp_path/"missing")


def test_live_is_a_separate_source_and_can_be_cancelled(tmp_path, monkeypatch):
    dest = tmp_path/"out"
    cmd = ["coverage", "--live", str(tmp_path), "--output", str(dest)]

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(map_capture, "wait_for_map", interrupt)
    with pytest.raises(SystemExit) as caught:
        build_photo_index.main(cmd + ["--project", "other"])
    assert caught.value.code == 2
    with pytest.raises(SystemExit) as caught:
        build_photo_index.main(cmd)
    assert caught.value.code == 130 and not dest.exists()


@pytest.mark.parametrize("fault", ["format", "source", "extra", "empty", "coord", "time",
                                   "group", "header", "index", "invalid", "har"])
def test_invalid_export_is_not_accepted(tmp_path, fault):
    doc = saved_map()
    tile = doc["tiles"][0]
    if fault == "format":
        doc["format"] = "future-version"
    elif fault == "source":
        doc["dataset"] = "wrong"
    elif fault == "extra":
        doc["url"] = PRIVATE
    elif fault == "empty":
        tile[-1] = []
    elif fault == "coord":
        tile[1] = 1 << tile[0]
    elif fault == "time":
        tile[3] = -1
    elif fault == "group":
        tile[4] = True
    elif fault == "header":
        tile.append("headers")
    elif fault == "index":
        tile[-1][0][1] = "////"
    elif fault == "invalid":
        tile[-1][0][0] = "?"
    elif fault == "har":
        doc = {"log": {"entries": [record(PARENT, face((0, 0, 512, 512)))]}}
    path = tmp_path/"untrusted.aomap"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError):
        cm.extract([path])
