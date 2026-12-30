"""Only browser-reported transfers and aborts count as evidence."""
import json

import pytest

from tools.photogrammetry import earth_har


def entry(resource, status=200, **response):
    return {
        "request": {"method": "GET", "url": f"https://kh.google.com/rt/earth/{resource}?private"},
        "response": {"status": status, **response},
    }


def test_metadata_zero_bytes_alone_proves_neither_abort_nor_cache():
    rows = [entry("PlanetoidMetadata", 403), entry("BulkMetadata/a", 0, _transferSize=0),
            entry("BulkMetadata/b", _transferSize=0),
            entry("BulkMetadata/c", _transferSize=0, _fromDiskCache=True),
            entry("BulkMetadata/d", _transferSize=9020)]
    rows[3]["request"]["headers"] = [{"name": "private", "value": "private"}]
    result = earth_har.summarize({"log": {"entries": rows}})
    assert result == {
        "resources": {
            "PlanetoidMetadata": {"other_http": 1},
            "BulkMetadata": {"unknown": 1, "http_2xx_zero_bytes": 1, "cached": 1, "http_2xx_with_bytes": 1},
        },
        "requested_mesh_depths": {},
    }


def test_requested_depth_and_explicit_cancellation_are_independent(tmp_path):
    coarse = "NodeData/pb=!1m2!1s" + "2"*16 + "!2u1018!2e1"
    fine = ("NodeData/pb=!1m2!1s" + "5"*18 + "!2u1018!2e1").replace("!", "%21")
    rows = [entry(coarse), entry(fine, 0, _error="net::ERR_ABORTED"),
            entry(fine, _error="NS_BINDING_ABORTED"), entry(fine, 0),
            entry("NodeData/other", 0, _error="private"), entry(fine, 0)]
    rows[3]["_canceled"] = True
    rows[5]["request"]["url"] = "https://kh.google.com.example/rt/earth/" + fine
    path = tmp_path / "example.har"
    path.write_text(json.dumps({"log": {"entries": rows}}), encoding="utf-8-sig")
    result = earth_har.read(path)
    assert result["requested_mesh_depths"] == {
        "16": {"http_2xx_size_unknown": 1}, "18": {"aborted": 2, "cancelled": 1},
        "unknown": {"other_error": 1},
    }
    assert result["mesh"]["requested_texture_formats"] == {"1": 4, "unknown": 1}
    assert sum(result["resources"]["NodeData"].values()) == 5
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("data", [b"", b"{}", b'{"log":{"entries":null}}', b"x"*65])
def test_bad_or_oversize_export(tmp_path, monkeypatch, data):
    monkeypatch.setattr(earth_har, "MAX_HAR", 64)
    path = tmp_path / "invalid.har"
    path.write_bytes(data)
    with pytest.raises(ValueError):
        earth_har.read(path)


def test_mesh_totals_preserve_partial_transfers_and_distinct_subtrees():
    coarse = "NodeData/pb=!1m2!1s" + "1"*16
    first = coarse + "11!2u3"
    second = coarse + "22!2u3"
    another = coarse.replace("111", "222") + "33!2u3"
    rows = [entry(first, _error="net::ERR_ABORTED", _transferSize=123),
            entry(first, _transferSize=456), entry(first, _fromCache="memory", _transferSize=0),
            entry(second, _transferSize=124), entry(another, 0, _error="net::ERR_ABORTED")]
    result = earth_har.summarize({"log": {"entries": rows}})
    assert result["mesh"] == {
        "requested_texture_formats": {"unknown": 5}, "entries_with_content": 0,
        "entries": 5, "transfer_bytes": 703, "transfer_bytes_by_depth": {"18": 703},
        "level16_prefixes_by_depth": {"18": 2}, "aborts_with_bytes": 1,
        "aborted_transfer_bytes": 123, "listed_again_after_abort": 1, "size_unknown": 1,
    }
    assert "private" not in json.dumps(result) and "111111" not in json.dumps(result)


@pytest.mark.parametrize("chunk", [1, 7, 127, 4096])
def test_streaming_matches_in_memory_across_boundaries(tmp_path, monkeypatch, chunk):
    monkeypatch.setattr(earth_har, "CHUNK", chunk)
    rows = [entry("NodeData/pb=!1m2!1s1234!2u1", _transferSize=123),
            entry("BulkMetadata/block", 0, _error="net::ERR_ABORTED")]
    rows[0]["response"]["content"] = {"text": 'ñ ]},"entries":[' + "a"*65000}
    har = {"log": {"pages": [], "entries": rows, "comment": "end"}}
    path = tmp_path / "stream.har"
    path.write_text(json.dumps(har, ensure_ascii=False, indent=2), encoding="utf-8-sig")
    assert earth_har.read(path) == earth_har.summarize(har)


@pytest.mark.parametrize("suffix", ["", ",", " {}]}}", ",]}}", "]}", "]}} extra"])
def test_truncated_or_invalid_har_rejects_partial_totals(tmp_path, suffix):
    path = tmp_path / "partial.har"
    path.write_text('{"log":{"entries":[' + json.dumps(entry("PlanetoidMetadata")) + suffix,
                    encoding="utf-8")
    with pytest.raises(ValueError):
        earth_har.read(path)


def test_streaming_bounds_single_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(earth_har, "CHUNK", 64)
    monkeypatch.setattr(earth_har, "MAX_SECTION", 1024)
    path = tmp_path / "response.har"
    record = entry("BulkMetadata/one", content={"text": "x"*4096})
    path.write_text(json.dumps({"log": {"entries": [record]}}), encoding="utf-8")
    with pytest.raises(ValueError, match="oversized|Oversized"):
        earth_har.read(path)


def test_format_requests_and_saved_contents_are_counted_separately():
    stem = "NodeData/pb=!1m2!1s1234!2u1"
    rows = [entry(stem + "!2e6!4b0", _error="net::ERR_ABORTED"),
            entry((stem + "!2e6").replace("!", "%21")),
            entry(stem + "!2e1", content={"text": "private"}),
            entry(stem + "!2e1234567", content={"text": 7}),
            entry(stem, content=None)]
    result = earth_har.summarize({"log": {"entries": rows}})
    assert result["mesh"]["requested_texture_formats"] == {"1": 1, "6": 2, "other": 1, "unknown": 1}
    assert result["mesh"]["entries_with_content"] == 1
    assert "private" not in json.dumps(result) and "1234567" not in json.dumps(result)
