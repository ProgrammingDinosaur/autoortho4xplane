"""Write-once rows, part 1 (OrthoStreamXP gap plan, item 8): rows wait while
level 0 is on its way.

A texture's exact mipmap-0 rows wait ``ROW_PERSIST_GRACE_S`` in the queue for
the complete store (A1). On ref1 (R3) 605 rows still went to row files after
their grace, nearly all of textures stored whole later, which wrote level 0
again. Now, when the grace ends while the tile says level 0 is on its way to
the complete store (``hold_while``), the rows wait one more grace, up to
``ROW_PERSIST_HOLD_MAX_S`` after the first row was queued. Flushes, the
shutdown and the queue's soft limit write them as before.
"""

import os
import threading
import time
from types import SimpleNamespace

import pytest

# Imported here, before the row-grace tests' autouse fixture puts a stub
# autoortho.aoconfig in sys.modules: getortho imported first inside a test
# would see the stub and fail (it did on Linux, run on its own).
from autoortho import getortho  # noqa: F401
from autoortho.aopipeline import dynamic_dds_cache as ddc
from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
from autoortho.tests.test_dynamic_dds_cache_row_grace import (  # noqa: F401 (fixtures)
    _Callbacks,
    _Tile,
    _advance,
    _row,
    _row_bytes,
    _rows_path,
    _settle,
    _whole,
    cfg,
    counted,
    make_cache,
)


def _enqueue(cache, tile, index, fill, callback=None, generation=1, hold=None):
    data, manifest = _row(tile, index, fill, generation)
    return cache.enqueue_partial_row(
        tile.id, tile.max_zoom, tile, index, data, tile.dds.height // 256,
        manifest=manifest, completion_callback=callback, hold_while=hold)


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _held(counted, times=1):
    _wait_for(lambda: counted.get("partial_rows_held_level0_queued", 0) >= times)


# ---------------------------------------------------------------- defaults

def test_defaults_are_on_with_a_five_minute_cap(tmp_path, monkeypatch):
    monkeypatch.delenv("AO_ROW_HOLD_WHILE_LEVEL0_QUEUED", raising=False)
    monkeypatch.delenv("AO_ROW_PERSIST_HOLD_MAX_S", raising=False)
    assert ddc._env_flag("AO_ROW_HOLD_WHILE_LEVEL0_QUEUED", True) is True
    assert ddc.ROW_HOLD_WHILE_LEVEL0_QUEUED is True
    assert ddc.ROW_PERSIST_HOLD_MAX_S == 300.0
    assert DynamicDDSCache.row_holds is True
    cache = DynamicDDSCache(str(tmp_path), max_size_mb=10)
    try:
        assert cache._partial_row_hold_max == 300.0
        assert cache.stats["partial_row_held"] == 0
    finally:
        cache.close()


def test_the_switch_reads_the_environment(monkeypatch):
    monkeypatch.setenv("AO_ROW_HOLD_WHILE_LEVEL0_QUEUED", "0")
    assert ddc._env_flag("AO_ROW_HOLD_WHILE_LEVEL0_QUEUED", True) is False
    monkeypatch.setenv("AO_ROW_PERSIST_HOLD_MAX_S", "120")
    assert ddc._env_seconds("AO_ROW_PERSIST_HOLD_MAX_S", 300.0) == 120.0


# ---------------------------------------------------------------- the hold

def test_rows_wait_past_their_grace_and_the_complete_store_takes_them(
        make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(2)
    assert _enqueue(cache, tile, 0, 1, callbacks, hold=lambda: True)
    assert _enqueue(cache, tile, 1, 2, callbacks, hold=lambda: True)

    _advance(cache, 61)
    _held(counted)
    _settle()
    assert callbacks.results == []
    assert not os.path.exists(_rows_path(cache, tile))
    assert counted["partial_rows_held_level0_queued_rows"] == 2
    assert counted["partial_rows_held_level0_queued_bytes"] == 2 * _row_bytes(tile)
    assert cache.stats["partial_row_held"] == 1
    assert cache.stats["partial_row_queue_rows"] == 2
    # Still served from the queue meanwhile.
    assert set(cache.load_partial_rows(tile.id, tile.max_zoom, tile)) == {0, 1}

    data, manifests = _whole(tile)
    assert cache.store(tile.id, tile.max_zoom, data, tile, mm0_manifest=manifests)
    assert callbacks.done.wait(2)
    assert sorted(callbacks.results) == [(0, True), (1, True)]
    assert "cache_write_bytes_rows" not in counted
    assert counted["partial_rows_superseded"] == 2
    assert not os.path.exists(_rows_path(cache, tile))


def test_rows_go_once_level0_is_no_longer_on_its_way(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    on_its_way = [True]
    assert _enqueue(cache, tile, 0, 1, callbacks, hold=lambda: on_its_way[0])
    _advance(cache, 61)
    _held(counted)
    # Held for one more grace: another 59 s are not enough.
    _advance(cache, 59)
    _settle()
    assert callbacks.results == []

    on_its_way[0] = False  # the tile closed, say
    _advance(cache, 2)
    assert callbacks.done.wait(5)
    assert callbacks.results == [(0, True)]
    assert counted["partial_rows_persisted_after_hold"] == 1
    assert counted["row_file_count_after_hold"] == 1
    assert "partial_rows_persisted_after_grace" not in counted
    # A row servable from the queue all along is not counted as made servable.
    assert "row_servable_count" not in counted
    assert os.path.exists(_rows_path(cache, tile))
    assert set(cache.load_partial_rows(tile.id, tile.max_zoom, tile)) == {0}


def test_the_hold_ends_at_its_cap(make_cache, counted):
    cache = make_cache(partial_row_hold_max_s=100.0)
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks, hold=lambda: True)
    _advance(cache, 61)
    _held(counted)
    _settle()
    assert callbacks.results == []
    # 122 s after the first row: past the cap, written though still on its way.
    _advance(cache, 61)
    assert callbacks.done.wait(5)
    assert callbacks.results == [(0, True)]
    assert counted["partial_rows_held_level0_queued"] == 1
    assert counted["partial_rows_hold_cap_reached"] == 1
    assert counted["partial_rows_persisted_after_hold"] == 1


def test_a_flush_writes_held_rows_at_once(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 2, 3, callbacks, hold=lambda: True)
    _advance(cache, 61)
    _held(counted)
    assert cache.flush_partial_rows(2)
    assert callbacks.results == [(2, True)]
    assert counted["partial_rows_persisted_on_flush"] == 1


def test_close_writes_held_rows(tmp_path):
    cache = DynamicDDSCache(str(tmp_path), max_size_mb=100, partial_row_grace_s=60.0)
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 3, 4, callbacks, hold=lambda: True)
    cache.close()
    assert callbacks.results == [(3, True)]
    assert os.path.exists(_rows_path(cache, tile))


def test_the_soft_limit_writes_a_held_texture(make_cache, counted):
    first, second = _Tile(row=21728), _Tile(row=21744)
    row = _row_bytes(first)
    cache = make_cache(partial_row_queue_bytes=8 * row,
                       partial_row_queue_soft_bytes=2 * row)
    early = _Callbacks(1)
    assert _enqueue(cache, first, 0, 1, early, hold=lambda: True)
    _advance(cache, 61)
    _held(counted)
    _settle()
    assert early.results == []
    # Two rows queued: the soft limit. The oldest goes, held or not.
    assert _enqueue(cache, second, 0, 2, hold=lambda: True)
    assert early.done.wait(5)
    assert early.results == [(0, True)]
    assert counted["partial_rows_persisted_early_pressure"] == 1


def test_with_the_switch_off_rows_go_after_their_grace(make_cache, counted, monkeypatch):
    monkeypatch.setattr(ddc, "ROW_HOLD_WHILE_LEVEL0_QUEUED", False)
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    asked = []
    assert _enqueue(cache, tile, 0, 1, callbacks, hold=lambda: asked.append(1) or True)
    _advance(cache, 61)
    assert callbacks.done.wait(5)
    assert counted["partial_rows_persisted_after_grace"] == 1
    assert "partial_rows_held_level0_queued" not in counted
    assert asked == []


def test_a_failing_answer_writes_the_rows(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)

    def broken():
        raise RuntimeError("tile gone")

    assert _enqueue(cache, tile, 0, 1, callbacks, hold=broken)
    _advance(cache, 61)
    assert callbacks.done.wait(5)
    assert counted["partial_rows_persisted_after_grace"] == 1
    assert "partial_rows_held_level0_queued" not in counted


def test_no_grace_means_no_hold(make_cache, counted):
    cache = make_cache(partial_row_grace_s=0.0)
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks, hold=lambda: True)
    assert callbacks.done.wait(5)
    assert counted["partial_rows_persisted_after_grace"] == 1


def test_the_latest_rows_answer_counts(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(2)
    assert _enqueue(cache, tile, 0, 1, callbacks, hold=lambda: False)
    assert _enqueue(cache, tile, 1, 2, callbacks, hold=lambda: True)
    _advance(cache, 61)
    _held(counted)
    _settle()
    assert callbacks.results == []


def test_rows_without_an_answer_go_after_their_grace(make_cache, counted):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks)
    _advance(cache, 61)
    assert callbacks.done.wait(5)
    assert counted["partial_rows_persisted_after_grace"] == 1


def test_a_held_texture_does_not_hold_up_the_next(make_cache, counted):
    first, second = _Tile(row=21728), _Tile(row=21744)
    cache = make_cache()
    held = _Callbacks(1)
    written = _Callbacks(1)
    assert _enqueue(cache, first, 0, 1, held, hold=lambda: True)
    _advance(cache, 10)
    assert _enqueue(cache, second, 0, 2, written, hold=lambda: False)
    _advance(cache, 51)
    _held(counted)
    # 61 s after the first, the second texture's grace ends 10 s later.
    _advance(cache, 11)
    assert written.done.wait(5)
    assert written.results == [(0, True)]
    _settle()
    assert held.results == []


# ---------------------------------------------------------------- the tile


def _tile_state(**overrides):
    mm0 = SimpleNamespace(retrieved=False)
    state = dict(
        _closed=False, _dds_persisted=False, _dds_persistence_accepted=False,
        _dds_needs_healing=False, dds=SimpleNamespace(mipmap_list=[mm0]),
        refs=1, _row_ahead_jobs={},
    )
    state.update(overrides)
    return SimpleNamespace(**state)


def _on_its_way(state):
    from autoortho import getortho
    return getortho.Tile._level0_on_its_way(state)


def test_the_tile_says_level0_is_on_its_way():
    job = SimpleNamespace(end_reason=None)
    whole = SimpleNamespace(mipmap_list=[SimpleNamespace(retrieved=True)])
    # The complete store is queued.
    assert _on_its_way(_tile_state(_dds_persistence_accepted=True))
    # A job builds the rest of level 0.
    assert _on_its_way(_tile_state(_row_ahead_jobs={0: job}))
    # Level 0 is whole and X-Plane has the texture open.
    assert _on_its_way(_tile_state(dds=whole))


def test_the_tile_says_level0_is_not_on_its_way():
    whole = SimpleNamespace(mipmap_list=[SimpleNamespace(retrieved=True)])
    ended = SimpleNamespace(end_reason="finished")
    assert not _on_its_way(_tile_state())
    assert not _on_its_way(_tile_state(_closed=True, _dds_persistence_accepted=True))
    assert not _on_its_way(_tile_state(dds=None, _dds_persistence_accepted=True))
    assert not _on_its_way(_tile_state(_dds_persisted=True, dds=whole))
    assert not _on_its_way(_tile_state(_dds_needs_healing=True, dds=whole))
    assert not _on_its_way(_tile_state(_row_ahead_jobs={0: ended}))
    assert not _on_its_way(_tile_state(_row_ahead_jobs={1: SimpleNamespace(end_reason=None)}))
    # Whole, but X-Plane closed it: nothing asks for the coarser levels.
    assert not _on_its_way(_tile_state(dds=whole, refs=0))
    # Never raises.
    assert not _on_its_way(SimpleNamespace())


def test_queued_rows_carry_the_tiles_answer(monkeypatch):
    from autoortho import getortho
    from autoortho.dds_manifest import MipmapSource, RowBuildManifest

    calls = []

    class _Cache:
        row_holds = True

        def enqueue_partial_row(self, *args, **kwargs):
            calls.append(kwargs)
            return True

    class _OldCache:
        def enqueue_partial_row(self, *args, **kwargs):
            calls.append(kwargs)
            return True

    data = b"\x01" * 64
    manifest = RowBuildManifest.create(
        tile_id="1_2_BI_16", target_zoom=16, mipmap=0, row_index=0,
        build_generation=1, sources=bytes([int(MipmapSource.TARGET_PROVIDER)]),
        compressed_data=data,
    )
    answer = object()
    tile = SimpleNamespace(
        id="1_2_BI_16", max_zoom=16,
        _get_mipmap_build_coordinator=lambda level: SimpleNamespace(total_rows=4),
        _exact_row_enqueue_failed=set(),
        _on_partial_row_persisted=lambda *a: None,
        _level0_on_its_way=answer,
    )
    monkeypatch.setattr(getortho, "_get_bool_config", lambda section, name, default: True)
    monkeypatch.setattr(getortho, "bump", lambda *a, **k: None)
    result = SimpleNamespace(manifest=manifest, data=data)

    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Cache())
    getortho.Tile._queue_partial_rows(tile, [result])
    assert calls[-1]["hold_while"] is answer

    # A cache without holds is not handed one.
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _OldCache())
    getortho.Tile._queue_partial_rows(tile, [result])
    assert "hold_while" not in calls[-1]


def test_a_slow_answer_only_delays_an_enqueue(make_cache, counted):
    """The answer runs under the queue's lock: a slow one delays, no more."""
    cache = make_cache()
    tile = _Tile()
    entered = threading.Event()
    release = threading.Event()

    def slow():
        entered.set()
        release.wait(2)
        return True

    assert _enqueue(cache, tile, 0, 1, hold=slow)
    _advance(cache, 61)
    assert entered.wait(5)
    done = []
    other = _Tile(row=21744)
    worker = threading.Thread(target=lambda: done.append(_enqueue(cache, other, 0, 2)))
    worker.start()
    release.set()
    worker.join(5)
    assert done == [True]
    _held(counted)


@pytest.mark.parametrize("value", ["1", "yes"])
def test_the_switch_stays_on_for_true_values(monkeypatch, value):
    monkeypatch.setenv("AO_ROW_HOLD_WHILE_LEVEL0_QUEUED", value)
    assert ddc._env_flag("AO_ROW_HOLD_WHILE_LEVEL0_QUEUED", True) is True


# ------------------------------------------------ memory and shutdown (review)

def test_no_hold_above_half_the_soft_limit(make_cache, counted):
    tile = _Tile()
    row = _row_bytes(tile)
    cache = make_cache(partial_row_queue_bytes=8 * row,
                       partial_row_queue_soft_bytes=4 * row)
    assert cache._partial_row_hold_bytes == 2 * row
    callbacks = _Callbacks(3)
    for index in range(3):
        assert _enqueue(cache, tile, index, index + 1, callbacks, hold=lambda: True)
    # Three rows queued: under the soft limit, above half of it.
    _advance(cache, 61)
    assert callbacks.done.wait(5)
    assert counted["partial_rows_hold_refused_queue"] == 1
    assert counted["partial_rows_persisted_after_grace"] == 3
    assert "partial_rows_held_level0_queued" not in counted
    assert "partial_rows_persisted_early_pressure" not in counted


def test_the_hold_limit_can_be_set(make_cache):
    cache = make_cache(partial_row_queue_bytes=800, partial_row_queue_soft_bytes=400,
                       partial_row_hold_queue_bytes=100)
    assert cache._partial_row_hold_bytes == 100
    assert make_cache(partial_row_queue_bytes=800)._partial_row_hold_bytes == 200


def test_no_hold_while_the_ram_brake_is_on(make_cache, counted, monkeypatch):
    monkeypatch.setattr(ddc, "memory_tight", lambda: True)
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks, hold=lambda: True)
    _advance(cache, 61)
    assert callbacks.done.wait(5)
    assert counted["partial_rows_hold_refused_memory"] == 1
    assert counted["partial_rows_persisted_after_grace"] == 1
    assert "partial_rows_held_level0_queued" not in counted


def test_memory_tight_is_off_by_default():
    assert ddc._memory_tight_default() is False


def test_a_failed_complete_store_writes_the_held_rows_at_once(make_cache, counted, monkeypatch):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks, hold=lambda: True)
    _advance(cache, 61)
    _held(counted)
    _settle()
    assert callbacks.results == []
    # The disk brake refuses the complete store: the rows go now, not at the
    # end of the five minutes.
    monkeypatch.setattr(ddc, "writes_allowed", lambda: False)
    data, manifests = _whole(tile)
    assert not cache.store(tile.id, tile.max_zoom, data, tile, mm0_manifest=manifests)
    assert callbacks.done.wait(5)
    assert callbacks.results == [(0, True)]
    assert counted["partial_rows_hold_released"] == 1
    assert counted["partial_rows_persisted_hold_released"] == 1
    assert "row_servable_count" not in counted
    # Not held again in this session: the tile still says level 0 is on its
    # way, but its store failed.
    more = _Callbacks(1)
    assert _enqueue(cache, tile, 1, 2, more, hold=lambda: True)
    _advance(cache, 61)
    assert more.done.wait(5)
    assert counted["partial_rows_hold_refused_store_failed"] == 1
    assert counted["partial_rows_persisted_after_grace"] == 1
    # A store that lands allows holds again.
    monkeypatch.setattr(ddc, "writes_allowed", lambda: True)
    assert cache.store(tile.id, tile.max_zoom, data, tile, mm0_manifest=manifests)
    assert not cache._partial_row_no_hold


def test_a_failed_store_from_a_file_releases_the_rows_too(make_cache, counted, monkeypatch):
    cache = make_cache()
    tile = _Tile()
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks, hold=lambda: True)
    _advance(cache, 61)
    _held(counted)
    monkeypatch.setattr(cache, "_store_from_file_whole", lambda *args: False)
    assert not cache.store_from_file(tile.id, tile.max_zoom, "staged.dds", tile)
    assert callbacks.done.wait(5)
    assert counted["partial_rows_persisted_hold_released"] == 1


def test_a_failed_store_without_held_rows_only_stops_later_holds(make_cache, counted, monkeypatch):
    cache = make_cache()
    tile = _Tile()
    monkeypatch.setattr(ddc, "writes_allowed", lambda: False)
    data, manifests = _whole(tile)
    assert not cache.store(tile.id, tile.max_zoom, data, tile, mm0_manifest=manifests)
    assert "partial_rows_hold_released" not in counted
    callbacks = _Callbacks(1)
    assert _enqueue(cache, tile, 0, 1, callbacks, hold=lambda: True)
    _advance(cache, 61)
    assert callbacks.done.wait(5)
    assert counted["partial_rows_hold_refused_store_failed"] == 1


def test_a_shutdown_writes_held_rows_before_the_others(make_cache, counted):
    held_tile, other_tile = _Tile(row=21728), _Tile(row=21744)
    cache = make_cache()
    order = _Callbacks(2)
    assert _enqueue(cache, held_tile, 0, 1, order, hold=lambda: True)
    _advance(cache, 10)
    assert _enqueue(cache, other_tile, 1, 2, order)
    _advance(cache, 51)
    _held(counted)
    _settle()
    # The held texture went to the end of the queue; the other's grace has
    # not ended. The shutdown writes the held rows first.
    assert order.results == []
    cache.close()
    assert order.results == [(0, True), (1, True)]
