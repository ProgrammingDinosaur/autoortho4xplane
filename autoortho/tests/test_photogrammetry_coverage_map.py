"""Synthetic public-viewer responses only. No browser, network or credentials."""
import base64
import hashlib
import json
import sys

import pytest

from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.surface_index import Region
from tools.photogrammetry import google_surface, surface_index

sh = pytest.importorskip("shapely", minversion="2.0")
from tools.photogrammetry import coverage_map as cm

AT = "2026-12-25T21:29:28-06:00"
PARENT = (8, 57, 113)
CHILD = (9, 114, 226)
PRIVATE = "private-test-marker"


def varint(n):
    data = bytearray()
    while n > 127:
        data.append(128 | n & 127)
        n >>= 7
    data.append(n)
    return bytes(data)


def field(k, v):
    if isinstance(v, int):
        return varint(k*8)+varint(v)
    return varint(k*8+2)+varint(len(v))+v


def face(bounds, *, dataset=cm.DATASET, points=None, indices=(1, 3, 0, 3, 1, 2)):
    w, s, e, n = bounds
    vertices = points or (w, s, e-w, 0, 0, n-s, w-e, 0)
    xy = b"".join(varint(a if a >= 0 else -a-1) for a in vertices)
    mesh = field(1, xy)+field(2, b"".join(map(varint, indices)))
    meta = field(1, field(2, dataset.encode()))
    return field(1, field(1, mesh)+field(343593479, meta))


def record(tile, *shapes, firefox=False, group="sample", body_tile=None, date=AT):
    z, x, y = tile
    ident = b"".join(field(i, n) for i, n in enumerate(body_tile or tile, 1))
    blob = field(1, ident)
    if shapes:
        blob += field(8, b"".join(shapes))
    wire = bytes(n ^ 155 for n in blob)
    if firefox:
        text = "".join(chr(n+0xf700 if n >= 128 else n) for n in wire)
    else:
        text = base64.b64encode(wire).decode()
    url = ("https://maps.googleapis.com/maps/vt/pb="
           f"!1m4!1m3!1i{z}!2i{x}!3i{y}!2m2!1e2!2sml:xs:c:{group}!{PRIVATE}")
    return dict(request=dict(method="GET", url=url, headers=[{"value": PRIVATE}]),
                response=dict(status=200, content=dict(mimeType=cm.MIME, encoding="base64", text=text)),
                startedDateTime=date)


def archive(path, *records):
    path.write_text(json.dumps(dict(log=dict(entries=records))), encoding="utf-8")
    return path


def test_import_byte_text_and_base64_matches_known_tile_edges(tmp_path):
    square = face((-64, -64, 8192+64, 8192+64))
    first = record(PARENT, square)
    second = record(PARENT, square, firefox=True)
    doc, report = cm.extract([archive(tmp_path/"local.har", first, second)])
    assert report["counts"]["duplicates"] == 1 and report["counts"]["triangles"] == 2
    assert report["tiles"] == 1 and report["as_of"] == 1798255768
    assert report["lowest_used_zoom"] == 8
    # This tile contains central Mexico City. Its width is exactly 360/256.
    geom = sh.geometry.shape(doc["features"][0]["geometry"])
    assert geom.bounds[0] == pytest.approx(-99.84375)
    assert geom.bounds[2] == pytest.approx(-98.4375)
    assert sh.contains_xy(geom, -99.13, 19.43)
    assert not sh.intersects_xy(geom, -100, 19.43)
    assert report["holes"] == 0


def test_higher_detail_replaces_coarse_geometry_and_preserves_holes(tmp_path):
    large = record(PARENT, face((0, 0, 8192, 8192)))
    ring = record(CHILD, face((0, 0, 8192, 2048)), face((0, 6144, 8192, 8192)),
                  face((0, 2048, 2048, 6144)), face((6144, 2048, 8192, 6144)))
    a = archive(tmp_path/"a.har", large, ring)
    b = archive(tmp_path/"b.har", ring, large)
    doc, report = cm.extract([a])
    assert cm.extract([b]) == (doc, report)
    assert report["holes"] == 1
    assert set(report["levels"]) == {8, 9}
    with pytest.raises(cm.InsufficientDetail):
        cm.extract([a], require_zoom=9)
    fine, checks = cm.extract([a], min_zoom=9)
    assert checks["holes"] == 1 and checks["lowest_used_zoom"] == 9
    assert checks["surface_km2"] < report["surface_km2"]
    assert "complete_bounds" not in fine


def test_empty_tile_needs_matching_layer_and_a_missing_response_never_erases(tmp_path):
    large = record(PARENT, face((0, 0, 8192, 8192)))
    empty = record(CHILD)
    path = tmp_path/"map.har"
    _, full = cm.extract([archive(path, large)])
    _, smaller = cm.extract([archive(path, large, empty)])
    assert smaller["surface_km2"] < full["surface_km2"]
    _, unrelated = cm.extract([archive(path, large, record(CHILD, group="other"))])
    assert unrelated["surface_km2"] == full["surface_km2"]
    empty["response"]["content"].pop("text")
    _, absent = cm.extract([archive(path, large, empty, empty)])
    assert absent["surface_km2"] == full["surface_km2"]
    assert absent["counts"]["missing_tiles"] == 1
    assert absent["missing_by_zoom"] == {9: 1}
    assert absent["highest_verified_zoom"] == absent["highest_used_zoom"] == 8


@pytest.mark.parametrize("bad", [
    record(CHILD, face((0, 0, 16, 16), dataset="other")),
    record(CHILD, face((0, 0, 16, 16)), body_tile=PARENT),
    record(CHILD, face((0, 0, 16, 16), indices=(1, 3, 4))),
    record(CHILD, face((0, 0, 16, 16), indices=(0, 1))),
    record(CHILD, face((0, 0, 16, 16), points=(0, 0, 2, 0, 0, 6, 2))),
    record(CHILD, face((-66, 0, 16, 16))),
    record(PARENT, face((0, 0, 16, 16))),
    record(CHILD, face((0, 0, 16, 16)), date="2026-12-26T11:00:01Z"),
])
def test_reject_wrong_layers_conflicting_editions_and_malformed_geometry(tmp_path, bad):
    good = record(PARENT, face((0, 0, 64, 64)))
    with pytest.raises(ValueError):
        cm.extract([archive(tmp_path/"map.har", good, bad)])


def test_private_data_never_enters_packed_map_or_cli_output(tmp_path, monkeypatch, capsys):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a: pytest.fail("Unexpected network access"))
    other = record(PARENT, face((0, 0, 64, 64), dataset="wrong"))
    other["request"]["url"] = "https://example.invalid/"+PRIVATE
    item = record(CHILD, face((3000, 3000, 3900, 3900)), firefox=True)
    path = archive(tmp_path/(PRIVATE+".har"), other, item)
    output = tmp_path/"new"
    monkeypatch.setattr(sys, "argv", ["coverage_map", str(path), "--output", str(output)])
    cm.main()
    assert PRIVATE not in str(capsys.readouterr())
    assert {p.name for p in output.iterdir()} == {"report.json", "surface.geojson", cm.BASE_NAME}
    for p in output.iterdir():
        assert PRIVATE.encode() not in p.read_bytes()
    packed = (output/cm.BASE_NAME).read_bytes()
    grid = cm.SurfaceIndex(packed, baseline=True)
    assert grid.lookup(Cell.at(0, 0), 1800000000) is Region.UNKNOWN
    with pytest.raises(SystemExit):
        cm.main()
    assert (output/cm.BASE_NAME).read_bytes() == packed
    assert PRIVATE not in str(capsys.readouterr())


def test_no_geometry_from_other_maps_empty_responses_or_changed_format(tmp_path):
    item = record(PARENT, face((0, 0, 10, 10)))
    path = tmp_path/"capture.har"
    with pytest.raises(ValueError):
        cm.extract([archive(path, record(PARENT))])
    item["response"]["content"]["text"] = "invalid\uf780\ufffd"
    with pytest.raises(ValueError):
        cm.extract([archive(path, item)])
    item["request"]["url"] = item["request"]["url"].replace("!1e2!2s", "!1e0!2s")
    with pytest.raises(ValueError):
        cm.extract([archive(path, item)])


def test_viewer_geometry_cannot_be_advertised_as_a_complete_survey(tmp_path):
    doc, _ = cm.extract([archive(tmp_path/"local.har", record(PARENT, face((0, 0, 128, 128))))])
    raw = json.dumps(doc).encode()
    spec = dict(source=cm.SOURCE, layer="3d-surface", sha256=hashlib.sha256(raw).hexdigest(),
                as_of=doc["as_of"], expires=doc["as_of"]+86400)
    assert google_surface.normalize(raw, spec)["complete_bounds"] is None
    changes = dict(complete_bounds=[-180, -90, 180, 90])
    with pytest.raises(ValueError):
        google_surface.normalize(raw, dict(spec, **changes))
    with pytest.raises(ValueError):
        google_surface.normalize(raw, dict(spec, as_of=1))
    with pytest.raises(ValueError):
        surface_index.build(dict(doc, **changes, expires=spec["expires"]))
    with pytest.raises(ValueError):
        google_surface.normalize(raw, spec, original=True)


def test_separate_exports_do_not_share_empty_tile_identity(tmp_path):
    large = record(PARENT, face((0, 0, 8192, 8192)))
    a = archive(tmp_path/"a.har", large)
    b = archive(tmp_path/"b.har", record(CHILD))
    assert cm.extract([a, b]) == cm.extract([a])
    with pytest.raises(ValueError):
        cm.extract([a], min_zoom=9)


def test_uniform_detail_only_when_finer_tiles_cover_all_coarse_positives(tmp_path):
    large = record(PARENT, face((0, 0, 8192, 8192)))
    small = [record((9, x, y), face((0, 0, 8192, 8192)))
             for x in (114, 115) for y in (226, 227)]
    path = tmp_path/"map.har"
    _, report = cm.extract([archive(path, large, *small)], require_zoom=9)
    assert not report["levels"][8]["used"]
    assert report["lowest_used_zoom"] == 9
    with pytest.raises(cm.InsufficientDetail):
        cm.extract([archive(path, large, *small[:-1])], require_zoom=9)


def test_authorized_original_file_strips_non_geometry_fields(tmp_path):
    geometry = dict(type="Polygon", coordinates=[[[0, 0], [.01, 0], [.01, .01], [0, 0]]])
    feature = dict(type="Feature", properties=dict(name=PRIVATE), geometry=geometry)
    raw = json.dumps(dict(type="FeatureCollection", features=[feature])).encode()
    source = tmp_path/"input.geojson"
    source.write_bytes(raw)
    doc, report = cm.original(None, source, as_of=123)
    assert report["source_sha256"] == hashlib.sha256(raw).hexdigest()
    assert PRIVATE not in json.dumps(doc)
    assert doc["features"][0]["geometry"] == geometry
    with pytest.raises(ValueError):
        cm.original(None, source)


def test_official_export_has_one_fixed_dataset_and_stops_on_denial(tmp_path, monkeypatch, capsys):
    calls = []
    def deny(resource):
        calls.append(resource)
        raise google_surface.ExportUnavailable("Dataset export unavailable (HTTP 403)")
    monkeypatch.setattr(google_surface, "download", deny)
    out = tmp_path/"denied"
    monkeypatch.setattr(sys, "argv", ["coverage_map", "--project", "authorized", "--output", str(out)])
    with pytest.raises(SystemExit):
        cm.main()
    assert calls == ["projects/authorized/datasets/"+cm.DATASET]
    assert "403" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize("interrupt", [False, True])
def test_export_command_handles_streamed_bytes_privately(tmp_path, monkeypatch, capsys, interrupt):
    from contextlib import contextmanager
    from curl_cffi import requests
    from scripts import build_photo_index as command

    geometry = dict(type="Polygon", coordinates=[[[0, 0], [.01, 0], [.01, .01], [0, 0]]])
    feature = dict(type="Feature", properties=dict(name=PRIVATE), geometry=geometry)
    raw = json.dumps(dict(type="FeatureCollection", features=[feature])).encode()
    visits = []

    class Body:
        status_code = 200

        def iter_content(self, size):
            yield raw[:20]
            if interrupt:
                raise requests.RequestsError(PRIVATE)
            yield raw[20:]

    @contextmanager
    def stream(self, method, url, **kwargs):
        visits.append(url)
        assert method == "GET" and kwargs["allow_redirects"] is False
        assert kwargs["discard_cookies"]
        assert kwargs["headers"] == {
            "Authorization": "Bearer "+PRIVATE, "X-Goog-User-Project": "fixture"
        }
        yield Body()

    monkeypatch.setattr(requests.Session, "stream", stream)
    monkeypatch.setenv("AO_GOOGLE_DATASET_TOKEN", PRIVATE)
    dest = tmp_path/"local"
    args = ["coverage", "--project", "fixture", "--output", str(dest)]
    if interrupt:
        with pytest.raises(SystemExit) as stopped:
            command.main(args)
        assert stopped.value.code == 2
        assert not dest.exists()
    else:
        command.main(args)
        result = json.loads((dest/"report.json").read_bytes())
        assert result["input"] == "dataset" and result["dataset"] == cm.DATASET
        assert result["source_sha256"] == hashlib.sha256(raw).hexdigest()
        grid = cm.SurfaceIndex((dest/cm.BASE_NAME).read_bytes(), baseline=True)
        assert grid.lookup(Cell.at(.001, .005), grid.as_of) in (Region.MIXED, Region.INTERIOR)
        assert all(PRIVATE.encode() not in f.read_bytes() for f in dest.iterdir())
    assert visits == ["https://mapsplatformdatasets.googleapis.com/download/v1/"
                      "projects/fixture/datasets/"+cm.DATASET+":download?alt=media"]
    assert PRIVATE not in str(capsys.readouterr())


def test_frozen_reader_uses_only_packaged_directory(tmp_path, monkeypatch):
    from autoortho.photogrammetry import surface_index as si
    big = record(PARENT, face((0, 0, 128, 128)))
    doc, report = cm.extract([archive(tmp_path/"fp.har", big)])
    packed = tmp_path/"photogrammetry"
    cm.compile_map(doc, report, packed)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert si.SurfaceIndex.bundled().as_of == report["as_of"]
    (packed/si.BASE_NAME).rename(tmp_path/si.BASE_NAME)
    assert si.SurfaceIndex.bundled() is None


def test_viewer_check_fetches_only_static_public_files(monkeypatch):
    from curl_cffi import requests
    from contextlib import contextmanager

    html = b'<script src="./assets/index-C0de.js"></script>'
    js = ('m.getDatasetFeatureLayer("'+cm.DATASET+'")').encode()
    expected = {google_surface.VIEWER: html, google_surface.VIEWER+"assets/index-C0de.js": js}
    visited = []

    class Session:
        def __init__(self, **kw):
            assert kw["trust_env"] is False
            assert "cookies" not in kw and kw["impersonate"] == "firefox"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        @contextmanager
        def stream(self, method, url, **kw):
            assert method == "GET" and kw["allow_redirects"] is False
            assert kw["discard_cookies"] and not kw["default_headers"]
            assert kw["accept_encoding"] == "gzip, deflate, br, zstd"
            headers = kw["headers"]
            assert headers["User-Agent"].endswith("Firefox/162.0")
            assert not {"If-Modified-Since", "If-None-Match", "Authorization"} & headers.keys()
            if url == google_surface.VIEWER:
                assert headers["Sec-Fetch-Dest"] == "document"
                assert headers["Sec-Fetch-Mode"] == "navigate"
                assert headers["Priority"] == "u=0, i"
                assert "Referer" not in headers
            else:
                assert headers["Sec-Fetch-Dest"] == "script"
                assert headers["Sec-Fetch-Mode"] == "cors"
                assert headers["Referer"] == google_surface.VIEWER
                assert "Priority" not in headers
            visited.append(url)
            yield Response(expected[url])

    monkeypatch.setenv("AO_GOOGLE_DATASET_TOKEN", PRIVATE)
    monkeypatch.setattr(requests, "Session", Session)
    assert google_surface.verify_viewer() == cm.DATASET
    assert visited == list(expected)


class Response:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, size):
        yield self.data


@pytest.mark.parametrize("html,js", [
    (b'<script src="https://other.invalid/index-a.js"></script>', b""),
    (b'<script src="./assets/../redirect.js"></script>', b""),
    (b'<script src="./assets/index-a.js"></script>', b'g.getDatasetFeatureLayer("abcdef")'),
])
def test_unknown_viewer_does_not_fetch_arbitrary_links_or_accept_a_changed_layer(html, js):
    def get(url, **kw):
        if url == google_surface.VIEWER:
            return Response(html)
        assert url == google_surface.VIEWER+"assets/index-a.js"
        return Response(js)

    with pytest.raises(google_surface.ExportUnavailable):
        google_surface.verify_viewer(get)


@pytest.mark.parametrize("status", [301, 401, 403, 429, 503])
def test_unavailable_viewer_stops_immediately(status):
    calls = []
    def get(url, **kw):
        calls.append(url)
        return Response(b"", status)
    with pytest.raises(google_surface.ExportUnavailable, match=str(status)):
        google_surface.verify_viewer(get)
    assert calls == [google_surface.VIEWER]


def test_build_command_needs_no_signing_key_or_network(tmp_path, monkeypatch):
    from scripts import build_photo_index as command
    def unexpected(*args, **kwargs):
        pytest.fail("Unexpected network or private signing key use")
    monkeypatch.setattr(command.index_keys, "signing_key", unexpected)
    monkeypatch.setattr(google_surface, "_curl", unexpected)
    captures = archive(tmp_path/"input.har", record(PARENT, face((0, 0, 128, 128))))
    out = tmp_path/"local"
    command.main(["coverage", str(captures), "--output", str(out)])
    assert (out/cm.BASE_NAME).is_file() and not (out/"channel.json").exists()
    with pytest.raises(SystemExit):
        command.main(["coverage", str(captures), "--output", str(tmp_path/"weak"), "--require-zoom", "9"])
    assert not (tmp_path/"weak").exists()
