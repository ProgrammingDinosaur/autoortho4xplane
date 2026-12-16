"""R9 diagnostics and disk-backed retirement. No mount or network required."""
import threading
from collections import Counter, deque
from types import SimpleNamespace as NS

import pytest

from autoortho import getortho as go
from autoortho.late_read_trace import LateReadTrace
from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache


def test_late_samples_are_bounded_and_join_the_row_without_touching_the_store():
    clock = [1.0]
    trace = LateReadTrace(lambda: clock[0], limit=2, samples=1)
    counts = Counter()
    logs = []
    log = NS(info=lambda fmt, *args: logs.append(fmt % args))
    for i in range(4):
        chunk = NS(chunk_id=str(i), ready=threading.Event(), data=None,
                   url="secret", row=42, _trace_plan=(7, 50))
        trace.queued(chunk)
        trace.promoted(chunk)
        clock[0] += 1
        trace.attempt(chunk, clock[0] - 0.9, clock[0] - 0.8, "timeout", 1)
    assert len(trace.images) == 2
    grid = NS(col=5, row=42, width=1, peek=lambda col, row: chunk)
    mm = NS(startpos=128, endpos=328, length=200)
    tile = NS(id="42_5_BI_16", max_zoom=17, chunks={17: grid},
              chunks_per_col=2, dds=NS(mipmap_list=[mm]))
    trace.built(tile, 0, 0, "built", NS(lane="ahead", stages={"native": 0.01}))
    chunk.data = b"jpeg"
    chunk.ready.set()
    clock[0] += 1
    trace.attempt(chunk, 5, 5.1, "ok", 0)
    trace.read(tile, 128, 228, "real", 5, 100, counts.update, log)
    assert not logs
    for _ in range(2):
        trace.read(tile, 128, 228, "standin", 5, 120, lambda k: counts.update([k]), log)
    assert len(logs) == 1 and counts["late_distinct_textures"] == 1
    assert "secret" not in logs[0] and "jpeg" not in logs[0]
    assert "timeout" in logs[0] and "ok" in logs[0] and "native" in logs[0]


@pytest.mark.parametrize("case", ["direct", "pending", "busy", "lease", "download",
                                   "hold", "healing", "reopen", "replacement"])
def test_early_drop_requires_same_idle_tile_and_durable_direct_entry(monkeypatch, case):
    tile = NS(refs=0, _build_holds=int(case == "hold"), _dds_persistence_accepted=True,
              _source_lease_count=int(case == "lease"), _dds_needs_healing=case == "healing",
              _has_downloads_under_way=lambda: case == "download", _mipmap_builds={0: None},
              _coordinator_busy=lambda i: case == "busy", row=12, col=23, maptype="BI",
              tilename_zoom=16, max_zoom=17, dds=NS(total_size=500, mipmap_list=[]))
    cacher = go.TileCacher.__new__(go.TileCacher)
    cacher.tc_lock = threading.RLock()
    cacher.tiles = {"key": tile}
    cacher._idle_candidates = deque(["key", "key"])
    closed, pins = [], []
    cacher._close_evicted = lambda batch: closed.extend(batch) or len(batch)

    def open_direct(*args):
        if case == "pending":
            return None
        if case == "replacement":
            cacher.tiles["key"] = NS(refs=0)
        if case == "reopen":
            tile.refs = 1
        pins.append("pinned")
        return {"key": "pinned"}

    monkeypatch.setattr(go, "_release_idle_buffers", True)
    monkeypatch.setattr(go, "dynamic_dds_cache", NS(
        serve_from_disk=True, open_direct=open_direct, unpin=pins.remove))
    assert cacher._drop_disk_backed(recent=True) == int(case == "direct")
    assert bool(closed) == (case == "direct")
    assert not pins and not cacher._idle_candidates
    assert bool(cacher.tiles) == (case != "direct")


def test_snapshot_gauge_tracks_queued_bytes_and_failed_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("AO_LATE_READ_TRACE", "1")
    cache = DynamicDDSCache(cache_dir=str(tmp_path), enabled=True)
    tasks, callbacks = [], []
    try:
        monkeypatch.setattr(cache, "_submit_maintenance", lambda fn: False)
        assert not cache.enqueue_store("x", 16, b"dds", None)
        assert cache.stats["snapshot_bytes"] == 0
        monkeypatch.setattr(cache, "_submit_maintenance", lambda fn: tasks.append(fn) or True)
        monkeypatch.setattr(cache, "store", lambda *a: True)
        assert cache.enqueue_store("x", 16, b"dds", None, on_stored=lambda: callbacks.append(1))
        assert cache.stats["snapshot_bytes"] == 3
        tasks.pop()()
        assert callbacks == [1] and cache.stats["snapshot_bytes"] == 0
    finally:
        cache.close()
