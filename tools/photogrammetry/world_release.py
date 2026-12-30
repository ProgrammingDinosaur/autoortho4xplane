"""Verify a completed scanner edition for the maintainer's signed data release.

The register pins the original geometry and the report. The report binds
the positive hints to that geometry. Never parse a world polygon in memory.
"""
import hashlib
import json

from autoortho.photogrammetry.index_cache import read
from autoortho.photogrammetry.surface_index import BASE_NAME, LIMIT, SOURCE
from . import google_surface, surface_index

FORMAT = "world-scan-v1"
REPORT_LIMIT = 128 << 10


def _require(condition):
    if not condition:
        raise ValueError("Incomplete or inconsistent world coverage scan")


def _count(value):
    _require(type(value) is int and value >= 0)
    return value


def _completed(report, issued):
    """Accept the scanner's complete adaptive traversal, never a partial snapshot."""
    _require(report.get("input") == "world" and report.get("positive_hints_only") is True
             and report.get("dataset") == google_surface.VIEWER_DATASET
             and report.get("strategy") in ("edges", "positive", "exhaustive")
             and report.get("complete_bounds") is None)
    seed = _count(report.get("seed_zoom"))
    target = _count(report.get("target_zoom"))
    _require(seed <= _count(report.get("interior_zoom")) <= target <= 23
             and target == report.get("completed_zoom") == report.get("highest_verified_zoom"))
    start, stop = _count(report.get("first_at")), _count(report.get("last_at"))
    _require(0 < start <= stop <= issued and report.get("as_of") == start)
    levels = report.get("levels")
    _require(isinstance(levels, list) and len(levels) == target-seed+1)
    need, tiles, size = 4**seed, 0, 0
    retained = {}
    for z, level in enumerate(levels, seed):
        _require(isinstance(level, dict) and level.get("z") == z and need > 0
                 and _count(level.get("done")) == _count(level.get("total")) == need
                 and start <= _count(level.get("first_at")) <= _count(level.get("last_at")) <= stop)
        leaves = _count(level.get("leaves"))
        branches = _count(level.get("branches"))
        filled = _count(level.get("filled"))
        _require(leaves <= filled <= leaves+branches <= need)
        if leaves:
            retained[str(z)] = leaves
        tiles += need
        size += _count(level.get("bytes"))
        need = 4*branches
    _require(need == 0 and tiles == report.get("tiles") and size == report.get("bytes")
             and levels[0]["first_at"] == start and levels[-1]["last_at"] == stop
             and retained and retained == report.get("retained_by_zoom")
             and int(next(iter(retained))) == report.get("lowest_used_zoom")
             and int(next(reversed(retained))) == report.get("highest_used_zoom"))


def compile_world(path, spec, issued):
    """The caller checks the source permission and regular-file policy first."""
    _require(spec.get("source") == SOURCE and spec.get("layer") == "3d-surface"
             and path.name == "surface.geojson" and spec.get("complete_bounds") is None)
    raw = read(path.with_name("report.json"), REPORT_LIMIT)
    _require(hashlib.sha256(raw).hexdigest() == spec.get("report_sha256"))
    report = json.loads(raw)
    _require(isinstance(report, dict))
    _completed(report, issued)
    _require(report["as_of"] == spec.get("as_of")
             and report.get("geometry_sha256") == spec.get("sha256"))
    hints = read(path.with_name(BASE_NAME), LIMIT)
    _require(len(hints) == report.get("hints_bytes")
             and hashlib.sha256(hints).hexdigest() == report.get("hints_sha256"))
    data = surface_index.date_hints(hints, spec["as_of"], spec.get("expires"))
    with path.open("rb") as stream:
        # The scanner uses sorted, compact JSON. Confirm the identity on
        # disk as well as the two registered hashes, without loading coordinates.
        beginning = ('{"as_of":%d,"features":[' % report["as_of"]).encode()
        ending = (',"layer":"3d-surface","source":"%s","type":"FeatureCollection",'
                  '"viewer_dataset":"%s"}' % (SOURCE, google_surface.VIEWER_DATASET)).encode()
        _require(stream.read(len(beginning)) == beginning)
        _require(stream.seek(0, 2) > len(beginning)+len(ending))
        stream.seek(-len(ending), 2)
        _require(stream.read(len(ending)) == ending)
        stream.seek(0)
        _require(hashlib.file_digest(stream, "sha256").hexdigest() == spec["sha256"])
    return data
