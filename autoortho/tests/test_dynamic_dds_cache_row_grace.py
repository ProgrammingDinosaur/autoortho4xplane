"""OrthoStreamXP gap plan, A1: rows wait for their texture's complete store.

An exact mipmap-0 row waits ``ROW_PERSIST_GRACE_S`` in the persistence queue;
when the complete texture lands meanwhile, the row is dropped (the file holds
it) instead of being appended to ``.ddm.rows`` and written a second time.
"""

import os
import sys
import threading
import time
import types
from io import BytesIO

import pytest

from autoortho.aopipeline import dynamic_dds_cache as ddc
from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
from autoortho.dds_manifest import MipmapSource, RowBuildManifest

TARGET = int(MipmapSource.TARGET_PROVIDER)
FALLBACK = int(MipmapSource.LOWER_ZL_CACHE)


# ---------------------------------------------------------------- doubles

class _DDS:
    """pydds.DDS's layout: levels to 1x1, BC1."""

    def __init__(self, width, height):
        self.width, self.height = width, height
        self.mipmap_list = []
        position, w, h, idx = 128, width, height, 0
        while w >= 1 and h >= 1:
            length = max(1, (w * h) >> 4) * 8
            self.mipmap_list.append(types.SimpleNamespace(
                idx=idx, startpos=position, length=length,
                endpos=position + length, retrieved=False))
            position += length
            w, h, idx = w >> 1, h >> 1, idx + 1
        self.mipMapCount = idx
        self.total_size = position
        self.header = BytesIO(b"DDS " + b"\x00" * 124)


class _Tile:
    def __init__(self, row=21728, col=34432, size=1024):
        self.row, self.col, self.maptype = row, col, "BI"
        self.tilename_zoom, self.max_zoom = 12, 16
        self.id = f"{row}_{col}_BI_12"
        self.dds = _DDS(size, size)
        self.chunks_per_row = size // 256


class _CFG:
    class pydds:
        format = "BC1"
        compressor = "ISPC"
        dds_compression = "none"
        dds_compression_level = 3
        serve_from_disk = False


@pytest.fixture(autouse=True)
def cfg(monkeypatch):
    module = types.ModuleType("autoortho.aoconfig")
    module.CFG = _CFG()
    monkeypatch.setitem(sys.modules, "autoortho.aoconfig", module)
    return module.CFG


@pytest.fixture
def counted(monkeypatch):
    counts = {}

    def bump(name, n=1):
        counts[name] = counts.get(name, 0) + n

    monkeypatch.setattr(ddc, "bump_stat", bump)
    return counts


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def make_cache(tmp_path):
    caches = []

    def make(**kwargs):
        kwargs.setdefault("partial_row_grace_s", 60.0)
        cache = DynamicDDSCache(str(tmp_path), max_size_mb=100, **kwargs)
        cache._partial_row_clock = _Clock()
        caches.append(cache)
        return cache

    yield make
    for cache in caches:
        cache.close()


def _advance(cache, seconds):
    cache._partial_row_clock.now += seconds
    with cache._partial_row_condition:
        cache._partial_row_condition.notify_all()


def _row_bytes(tile):
    return tile.dds.mipmap_list[0].length // (tile.dds.height // 256)


def _row(tile, index, fill, generation=1, sources=None):
    data = bytes([fill]) * _row_bytes(tile)
    manifest = RowBuildManifest.create(
        tile_id=tile.id, target_zoom=tile.max_zoom, mipmap=0, row_index=index,
        build_generation=generation,
        sources=sources or bytes([TARGET] * tile.chunks_per_row),
        compressed_data=data,
    )
    return data, manifest


def _whole(tile, fallback_rows=()):
    """A complete texture and its row manifests."""
    data = bytearray(tile.dds.total_size)
    data[:4] = b"DDS "
    for mm in tile.dds.mipmap_list:
        data[mm.startpos:mm.endpos] = bytes([0x40 + mm.idx]) * mm.length
    data = bytes(data)
    rows = tile.dds.height // 256
    mm0 = tile.dds.mipmap_list[0]
    manifests = {}
    for index in range(rows):
        start = mm0.startpos + index * _row_bytes(tile)
        source = FALLBACK if index in fallback_rows else TARGET
        manifests[index] = RowBuildManifest.create(
            tile_id=tile.id, target_zoom=tile.max_zoom, mipmap=0,
            row_index=index, build_generation=1,
            sources=bytes([source] * tile.chunks_per_row),
            compressed_data=data[start:start + _row_bytes(tile)],
        )
    return data, manifests


class _Callbacks:
    def __init__(self, expected):
        self.results = []
        self.expected = expected
        self.done = threading.Event()
        self._lock = threading.Lock()

    def __call__(self, success, row):
        with self._lock:
            self.results.append((row, success))
            if len(self.results) >= self.expected:
                self.done.set()


def _enqueue(cache, tile, index, fill, callback=None, generation=1):
    data, manifest = _row(tile, index, fill, generation)
    return cache.enqueue_partial_row(
        tile.id, tile.max_zoom, tile, index, data, tile.dds.height // 256,
        manifest=manifest, completion_callback=callback)


def _rows_path(cache, tile):
    _dds, ddm = cache._paths_for(tile.row, tile.col, tile.maptype,
                                 tile.tilename_zoom, tile.max_zoom)
    return cache._row_records_path(ddm)


def _settle():
    """Long enough for the worker to act if it were going to."""
    time.sleep(0.15)


# ---------------------------------------------------------------- defaults

def test_defaults_are_the_decided_ones(tmp_path, monkeypatch):
    monkeypatch.delenv("AO_ROW_PERSIST_GRACE_S", raising=False)
    assert ddc._env_seconds("AO_ROW_PERSIST_GRACE_S", 60.0) == 60.0
    assert ddc.ROW_PERSIST_GRACE_S == 60.0
    cache = DynamicDDSCache(str(tmp_path), max_size_mb=10)
    try:
        assert cache._partial_row_grace == 60.0
        assert cache._partial_row_queue_limit == 512 * 1024 * 1024
        assert cache._partial_row_queue_soft == 256 * 1024 * 1024
    finally:
        cache.close()


def test_grace_switch_reads_the_environment(monkeypatch):
    monkeypatch.setenv("AO_ROW_PERSIST_GRACE_S", "0")
    assert ddc._env_seconds("AO_ROW_PERSIST_GRACE_S", 60.0) == 0.0
    monkeypatch.setenv("AO_ROW_PERSIST_GRACE_S", "junk")
    assert ddc._env_seconds("AO_ROW_PERSIST_GRACE_S", 60.0) == 60.0


# ---------------------------------------------------------------- the grace

def test_rows_dropped_when_the_complete_texture_lands(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(2)
    assert _enqueue(cache, tile, 0, 1, callbacks)
    assert _enqueue(cache, tile, 1, 2, callbacks)
    _settle()
    assert callbacks.results == []  # still waiting for their grace
    assert cache.stats["partial_row_queue_bytes"] == 2 * _row_bytes(tile)

    data, manifests = _whole(tile)
    assert cache.store(tile.id, tile.max_zoom, data, tile, mm0_manifest=manifests)

    assert callbacks.done.wait(2)
    assert sorted(callbacks.results) == [(0, True), (1, True)]
    assert not os.path.exists(_rows_path(cache, tile))
    assert "cache_write_bytes_rows" not in counted
    assert counted["partial_rows_superseded"] == 2
    assert counted["partial_rows_superseded_bytes"] == 2 * _row_bytes(tile)
    assert cache.stats["partial_row_queue_bytes"] == 0
    assert cache.stats["partial_row_superseded"] == 2
    assert cache.flush_partial_rows(2)


def test_rows_are_written_after_the_grace(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(2)
    assert _enqueue(cache, tile, 0, 1, callbacks)
    _advance(cache, 30)
    assert _enqueue(cache, tile, 2, 3, callbacks)
    _settle()
    assert callbacks.results == []
    assert not os.path.exists(_rows_path(cache, tile))

    # The texture's grace runs from its first row.
    _advance(cache, 31)
    assert callbacks.done.wait(5)
    assert sorted(callbacks.results) == [(0, True), (2, True)]
    assert os.path.exists(_rows_path(cache, tile))
    assert counted["partial_rows_persisted_after_grace"] == 2
    assert counted["cache_write_bytes_rows"] > 2 * _row_bytes(tile)
    assert set(cache.load_partial_rows(tile.id, tile.max_zoom, tile)) == {0, 2}


def test_flush_writes_at_once(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 1, 9, callbacks)
    assert cache.flush_partial_rows(2)
    assert callbacks.results == [(1, True)]
    assert counted["partial_rows_persisted_on_flush"] == 1
    assert cache._partial_row_flushers == 0


def test_close_writes_what_waits(tmp_path):
    cache = DynamicDDSCache(str(tmp_path), max_size_mb=100, partial_row_grace_s=60.0)
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 3, 4, callbacks)
    cache.close()
    assert callbacks.results == [(3, True)]
    assert os.path.exists(_rows_path(cache, tile))


def test_over_the_soft_limit_the_oldest_texture_goes_early(make_cache, counted):
    first, second = _Tile(row=21728), _Tile(row=21744)
    row = _row_bytes(first)
    cache = make_cache(partial_row_queue_bytes=8 * row,
                       partial_row_queue_soft_bytes=2 * row)
    early = _Callbacks(1)
    late = _Callbacks(1)
    assert _enqueue(cache, first, 0, 1, early)
    _settle()
    assert early.results == []  # under the soft limit: it waits
    assert _enqueue(cache, second, 0, 2, late)

    assert early.done.wait(5)
    assert early.results == [(0, True)]
    assert counted["partial_rows_persisted_early_pressure"] == 1
    _settle()
    # One texture's rows are under the soft limit again: the newer waits.
    assert late.results == []
    assert not os.path.exists(_rows_path(cache, second))
    assert cache.stats["partial_row_queue_bytes"] == row
    assert cache.stats["partial_row_queue_peak_bytes"] == 2 * row


def test_past_the_hard_limit_a_row_is_refused(make_cache, counted):
    tile = _Tile()
    row = _row_bytes(tile)
    cache = make_cache(partial_row_queue_bytes=row + 1,
                       partial_row_queue_soft_bytes=10 * row)
    assert _enqueue(cache, tile, 0, 1)
    assert not _enqueue(cache, tile, 1, 2)
    assert counted["partial_rows_dropped_full"] == 1
    assert cache.stats["partial_row_dropped"] == 1
    # A newer revision of a queued row replaces it.
    assert _enqueue(cache, tile, 0, 3, generation=2)
    assert cache.stats["partial_row_coalesced"] == 1


def test_queued_rows_are_loaded(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    data0, manifest0 = _row(tile, 0, 5)
    total = tile.dds.height // 256
    assert cache.append_partial_row(tile.id, tile.max_zoom, tile, 0, data0, total,
                                    manifest=manifest0)
    assert _enqueue(cache, tile, 1, 6)

    manifests = {}
    loaded = cache.load_partial_rows(tile.id, tile.max_zoom, tile,
                                     manifests_out=manifests)
    assert loaded == {0: data0, 1: bytes([6]) * _row_bytes(tile)}
    assert set(manifests) == {1}
    assert manifests[1].validate_data(loaded[1])
    assert counted["partial_rows_loaded_from_queue"] == 1

    # Only the rows asked for.
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile, rows={1}) == {
        1: bytes([6]) * _row_bytes(tile)}
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile, rows={0}) == {0: data0}


def test_a_newer_file_row_wins_over_an_older_queued_one(make_cache):
    cache = make_cache()
    tile = _Tile()
    total = tile.dds.height // 256
    newer, newer_manifest = _row(tile, 0, 7, generation=5)
    assert cache.append_partial_row(tile.id, tile.max_zoom, tile, 0, newer, total,
                                    manifest=newer_manifest)
    assert _enqueue(cache, tile, 0, 8, generation=2)
    manifests = {}
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile,
                                   manifests_out=manifests) == {0: newer}
    assert manifests == {}


def test_rows_queued_after_the_complete_store_are_dropped(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    data, manifests = _whole(tile)
    assert cache.store(tile.id, tile.max_zoom, data, tile, mm0_manifest=manifests)
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 2, 1, callbacks)
    assert callbacks.results == [(2, True)]
    assert cache.stats["partial_row_queue_rows"] == 0
    assert counted["partial_rows_superseded"] == 1
    assert "cache_write_bytes_rows" not in counted
    assert not os.path.exists(_rows_path(cache, tile))


def test_an_evicted_entry_takes_rows_again(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    data, manifests = _whole(tile)
    assert cache.store(tile.id, tile.max_zoom, data, tile, mm0_manifest=manifests)
    assert cache.evict_lru(1) > 0
    assert counted["dds_cache_evicted_bytes"] > 0
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 2, 1, callbacks)
    assert cache.stats["partial_row_queue_rows"] == 1
    assert cache.flush_partial_rows(2)
    assert callbacks.results == [(2, True)]
    assert os.path.exists(_rows_path(cache, tile))


def test_a_rejected_store_leaves_the_rows_to_their_grace(make_cache, counted):
    cache = make_cache()
    cache.real_only = True
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks)
    data, manifests = _whole(tile, fallback_rows={3})
    assert not cache.store(tile.id, tile.max_zoom, data, tile, mm0_manifest=manifests)
    assert counted["dds_cache_store_rejected_not_real"] == 1
    _settle()
    assert callbacks.results == []
    _advance(cache, 61)
    assert callbacks.done.wait(5)
    assert callbacks.results == [(0, True)]
    assert counted["partial_rows_persisted_after_grace"] == 1


def test_a_complete_store_with_fallback_rows_drops_rows_as_not_persisted(
        make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks)
    data, manifests = _whole(tile, fallback_rows={3})
    assert cache.store(tile.id, tile.max_zoom, data, tile, mm0_manifest=manifests)
    # As before: a row record is never added to a complete entry.
    assert callbacks.results == [(0, False)]
    assert counted["partial_rows_dropped_complete_not_exact"] == 1
    assert "partial_rows_superseded" not in counted
    # Not remembered as complete: the next row is queued as usual.
    assert _enqueue(cache, tile, 1, 2)
    assert cache.stats["partial_row_queue_rows"] == 1


def test_a_tile_closed_while_its_rows_wait_still_sizes_their_file(make_cache):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks)
    width, height = tile.dds.width, tile.dds.height
    tile.dds = None  # Tile.close() drops it
    assert cache.flush_partial_rows(2)
    assert callbacks.results == [(0, True)]
    probe = _Tile()
    meta = cache.load_metadata(probe.id, probe.max_zoom, probe)
    assert meta is not None
    assert (meta["w"], meta["h"]) == (width, height)
    assert set(cache.load_partial_rows(probe.id, probe.max_zoom, probe)) == {0}


def test_store_from_file_drops_queued_rows_too(make_cache, counted, tmp_path):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 1, 1, callbacks)
    data, manifests = _whole(tile)
    staging = cache.get_staging_path(tile.id, tile.max_zoom, tile)
    with open(staging, "wb") as f:
        f.write(data)
    assert cache.store_from_file(tile.id, tile.max_zoom, staging, tile,
                                 mm0_manifest=manifests)
    assert callbacks.done.wait(2)
    assert callbacks.results == [(1, True)]
    assert counted["partial_rows_superseded"] == 1


def test_grace_zero_writes_at_once(make_cache, counted):
    cache = make_cache(partial_row_grace_s=0.0)
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks)
    assert callbacks.done.wait(5)
    assert counted["partial_rows_persisted_after_grace"] == 1
