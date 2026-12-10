"""The stall cap: before the first flight a read stops waiting for an image
4 s after it was sent to a broker, or after one broker timeout on it
(orthostreamxp-gap-plan.md, "A wait cap on reads before the first flight")."""

import threading
import time
import types

import pytest

from autoortho import getortho
from autoortho.aoimage import AoImage


@pytest.fixture
def bumps(monkeypatch):
    counted = []
    monkeypatch.setattr(getortho, "bump", lambda key, n=1: counted.append(key))
    return counted


@pytest.fixture
def before_flight(monkeypatch):
    monkeypatch.setattr(
        getortho, "flight_runtime_gate", types.SimpleNamespace(is_allowed=lambda: False)
    )


@pytest.fixture
def in_flight(monkeypatch):
    monkeypatch.setattr(
        getortho, "flight_runtime_gate", types.SimpleNamespace(is_allowed=lambda: True)
    )
    monkeypatch.setattr(getortho._flight_start, "starting", False)


def _chunk(tmp_path, col=0, row=0, zoom=13):
    return getortho.Chunk(col, row, "BI", zoom, cache_dir=str(tmp_path), skip_cache_check=True)


def _sent(chunk, seconds_ago, request_id="request", waited=False):
    """``chunk`` out at a broker for ``seconds_ago``; ``waited``: a read has
    waited for it as long."""
    chunk._broker_request_id = request_id
    chunk._sent_stamp = (request_id, time.monotonic() - seconds_ago)
    if waited:
        chunk._read_wait_since = chunk._sent_stamp[1]
    chunk.download_started.set()
    chunk.in_flight = True


def _jpeg(tmp_path, colour=(90, 120, 60)):
    source = tmp_path / "source.jpg"
    AoImage.new("RGBA", (256, 256), colour).write_jpg(str(source), quality=95)
    return source.read_bytes()


# ------------------------------------------------------------ the rules


def test_when_the_cap_is_on(monkeypatch, before_flight):
    assert getortho._stall_cap_active()
    monkeypatch.setattr(getortho, "READ_STALL_S", 0.0)
    assert not getortho._stall_cap_active()


def test_in_flight_only_while_the_flight_starts(monkeypatch, in_flight):
    assert not getortho._stall_cap_active()
    monkeypatch.setattr(getortho._flight_start, "starting", True)
    assert getortho._stall_cap_active()


def test_the_prefetch_switch_does_not_turn_it_on_in_flight(monkeypatch, in_flight):
    """With prefetch off is_flight_runtime_allowed() is always False; the cap
    follows the flight gate itself."""
    monkeypatch.setattr(getortho, "_prefetch_switched_on", lambda: False)
    assert not getortho._stall_cap_active()


def test_which_images_are_stalled(tmp_path):
    now = time.monotonic()
    chunk = _chunk(tmp_path)
    assert not getortho._chunk_stalled(chunk, now)  # never sent
    _sent(chunk, 1.0)
    assert not getortho._chunk_stalled(chunk, now)  # out 1 s
    _sent(chunk, getortho.READ_STALL_S + 0.5)
    assert getortho._chunk_stalled(chunk, now)
    # A read that began waiting just now gives it its own READ_STALL_S.
    chunk._read_wait_since = now - 1.0
    assert not getortho._chunk_stalled(chunk, now)
    chunk._read_wait_since = None
    # The request ended (in backoff, or being sent again): the stamp is old.
    chunk._broker_request_id = None
    assert not getortho._chunk_stalled(chunk, now)
    chunk._broker_request_id = "another request"
    assert not getortho._chunk_stalled(chunk, now)
    # One broker timeout, wherever it is now.
    chunk.broker_timeout_count = 1
    assert getortho._chunk_stalled(chunk, now)
    chunk.data = b"jpeg"
    chunk.ready.set()
    assert not getortho._chunk_stalled(chunk, now)


def test_both_broker_sends_stamp_the_request(tmp_path, monkeypatch):
    seen = []

    class Broker:
        def get(self, url, headers=None, priority=0, timeout=None, request_id=None):
            seen.append((request_id, chunk._broker_request_id, chunk._sent_stamp))
            return types.SimpleNamespace(status_code=200, content=b"x")

        def submit_async(self, url, headers=None, priority=0, timeout=None, request_id=None):
            seen.append((request_id, chunk._broker_request_id, chunk._sent_stamp))
            return types.SimpleNamespace(add_done_callback=lambda fn: None)

        def cancel(self, request_id):
            pass

    monkeypatch.setattr(getortho, "_get_http2_client", lambda: Broker())
    chunk = _chunk(tmp_path)
    getortho._profiled_http_get(None, "http://x.test/a", {}, (5, 10), chunk)
    request_id, current, stamp = seen[-1]
    assert current == request_id == stamp[0]
    assert time.monotonic() - stamp[1] < 1.0
    assert chunk._broker_request_id is None  # done: the stamp no longer counts
    assert not getortho._chunk_stalled(chunk, time.monotonic() + 60)

    getter = types.SimpleNamespace(
        _settle_attempt=lambda *a, **k: None, _abandon_duplicate_waiters=lambda obj: None
    )
    stage = getortho._BrokerDownloadStage(getter, 4, workers=1)
    try:
        request = getortho._NetworkRequest("http://x.test/b", {}, (5, 10), 0.0, "a", 0, None)
        stage._send(getortho._AsyncDownload(chunk, (), {}, 0, request))
        request_id, current, stamp = seen[-1]
        assert current == request_id == stamp[0] == chunk._broker_request_id
    finally:
        stage.stop(timeout=0.5)


# ------------------------------------------------------------ the row wait


@pytest.fixture
def row_tile(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(
        getortho, "chunk_getter",
        types.SimpleNamespace(submit=lambda chunk, **kw: True, promote=lambda chunk, p: False),
    )
    tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    monkeypatch.setattr(tile, "_warm_fallback_mipmap_chunks", lambda: None)
    monkeypatch.setattr(tile, "_read_ahead_level", lambda grid, endrow: None)
    chunks = tile._get_chunk_grid(16).ensure_rows(0, 0)
    for chunk in chunks[:-1]:
        chunk.data = b"jpeg"
        chunk.ready.set()
    yield tile, chunks
    tile.close()


@pytest.mark.parametrize("stall", ["timeout", "waited"])
def test_a_row_read_stops_waiting_for_a_stalled_image(row_tile, before_flight, bumps, stall):
    tile, chunks = row_tile
    late = chunks[-1]
    if stall == "timeout":
        late.broker_timeout_count = 1
    else:
        _sent(late, getortho.READ_STALL_S + 1.0, waited=True)
    start = time.monotonic()
    datas, width, height = tile._collect_row_chunk_jpegs(
        16, 0, 0, deadline=time.monotonic() + 30.0
    )
    assert time.monotonic() - start < 1.0
    assert (width, height) == (16, 1)
    assert datas[:-1] == [b"jpeg"] * 15 and datas[-1] is None
    assert bumps.count("read_stall_fallbacks") == 1 and "read_stall_cut_ms" in bumps
    assert "row_batch_deadline_expired" not in bumps
    assert late._stall_kept and not late.cancelled and not late.ready.is_set()


def test_a_fresh_send_is_waited_for(row_tile, before_flight, bumps):
    tile, chunks = row_tile
    _sent(chunks[-1], 0.0)
    start = time.monotonic()
    tile._collect_row_chunk_jpegs(16, 0, 0, deadline=time.monotonic() + 0.4)
    assert time.monotonic() - start >= 0.35
    assert "row_batch_deadline_expired" in bumps
    assert "read_stall_fallbacks" not in bumps


def test_an_image_that_arrives_is_used(row_tile, before_flight, bumps):
    tile, chunks = row_tile
    late = chunks[-1]
    _sent(late, 0.0)

    def arrive():
        late.data = b"late"
        late.ready.set()

    threading.Timer(0.1, arrive).start()
    datas, _w, _h = tile._collect_row_chunk_jpegs(16, 0, 0, deadline=time.monotonic() + 30.0)
    assert datas[-1] == b"late"
    assert "read_stall_fallbacks" not in bumps


def test_an_image_sent_long_ago_gets_its_time_from_the_read(row_tile, before_flight, bumps,
                                                            monkeypatch):
    """A prefetch request out for a while that a read now waits for (and
    promotes) is not dropped at once."""
    monkeypatch.setattr(getortho, "READ_STALL_S", 0.3)
    tile, chunks = row_tile
    _sent(chunks[-1], 10.0)
    start = time.monotonic()
    tile._collect_row_chunk_jpegs(16, 0, 0, deadline=time.monotonic() + 30.0)
    elapsed = time.monotonic() - start
    assert 0.25 <= elapsed < 2.0
    assert bumps.count("read_stall_fallbacks") == 1


def test_in_flight_the_bands_decide(row_tile, in_flight, bumps):
    tile, chunks = row_tile
    chunks[-1].broker_timeout_count = 1
    start = time.monotonic()
    tile._collect_row_chunk_jpegs(16, 0, 0, deadline=time.monotonic() + 0.4)
    assert time.monotonic() - start >= 0.35
    assert "row_batch_deadline_expired" in bumps
    assert "read_stall_fallbacks" not in bumps and "read_stall_cut_ms" not in bumps


# ------------------------------------------------------------ the level wait


def test_a_native_level_build_stops_waiting_without_counting_a_fallback(
    tmp_path, monkeypatch, before_flight, bumps
):
    """The base wait (R18) and every whole-level build wait here; the Python
    pass that follows serves the stand-in and counts it, its cut wait too."""
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    chunks = [_chunk(tmp_path, col=i % 2, row=i // 2, zoom=12) for i in range(1)]
    level = tile.max_mipmap  # the base: one ZL12 image
    _sent(chunks[0], getortho.READ_STALL_S + 1.0, waited=True)
    monkeypatch.setattr(
        getortho, "_get_native_dds",
        lambda: types.SimpleNamespace(build_single_mipmap=lambda *a, **k: pytest.fail("built")),
    )
    monkeypatch.setattr(tile, "_create_chunks", lambda z: types.SimpleNamespace(ensure_all=lambda: chunks))
    monkeypatch.setattr(tile, "_probe_chunk_cache_ratio", lambda z: 1.0)
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    monkeypatch.setattr(tile, "_row_wait_seconds", lambda *a, **k: 60.0)
    monkeypatch.setattr(getortho, "chunk_getter", types.SimpleNamespace(submit=lambda c, **k: True))
    budget = types.SimpleNamespace(exhausted=False, remaining=60.0)
    start = time.monotonic()
    assert tile._try_native_mipmap_build(level, time_budget=budget, maxwait=60.0) is False
    assert time.monotonic() - start < 1.0
    assert "native_mipmap_threshold_miss" in bumps
    assert "read_stall_fallbacks" not in bumps and "read_stall_cut_ms" not in bumps
    assert chunks[0]._stall_kept and not chunks[0].cancelled
    tile.close()


# ------------------------------------------------------------ the Python pass


def test_the_python_pass_serves_a_stand_in_that_is_not_saved(
    tmp_path, monkeypatch, before_flight, bumps
):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "_get_native_dds", lambda: None)
    monkeypatch.setattr(
        getortho, "chunk_getter",
        types.SimpleNamespace(submit=lambda chunk, **kw: True, promote=lambda chunk, p: False),
    )
    tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    monkeypatch.setattr(tile, "get_maxwait", lambda: 30.0)
    monkeypatch.setattr(tile, "get_fallback_level", lambda: 1)  # cache
    jpeg = _jpeg(tmp_path)
    # The parent at ZL12 is in the cache: the stand-in. Written before the
    # chunk store first opens, which takes old loose files in then.
    (tmp_path / "0_0_12_BI.jpg").write_bytes(jpeg)
    # Level 3 (ZL13, 2 x 2 images): three in memory, one stalled at the broker.
    chunks = tile._get_chunk_grid(13).ensure_all()
    assert len(chunks) == 4
    for chunk in chunks[:3]:
        chunk.data = jpeg
        chunk.ready.set()
    late = chunks[3]
    _sent(late, getortho.READ_STALL_S + 1.0, waited=True)

    start = time.monotonic()
    assert tile.get_mipmap(3, time_budget=getortho.TimeBudget(30.0))
    assert time.monotonic() - start < 5.0

    assert bumps.count("read_stall_fallbacks") == 1
    assert 3 in tile._standin_mipmaps and 3 not in tile._green_mipmaps
    # The deadline's release did not cancel the download.
    assert late._stall_kept and not late.cancelled and not late.ready.is_set()
    # R23: the stretched level is left out of the cache file.
    assert 3 in tile._stretched_levels_to_leave_out()
    stored = []
    monkeypatch.setattr(
        getortho, "dynamic_dds_cache",
        types.SimpleNamespace(enqueue_incremental=lambda *args: stored.append(args) or True),
    )
    monkeypatch.setattr(getortho, "_persist_partial_dds", True)
    tile._try_incremental_dds_store(3)
    assert all(3 not in args[-2] for args in stored)
    assert "dds_cache_stretched_level_left_out" in bumps
    tile.close()


def test_a_kept_image_in_backoff_is_not_cancelled_at_the_deadline(tmp_path):
    kept, other = _chunk(tmp_path), _chunk(tmp_path, col=1)
    for chunk in (kept, other):
        chunk.download_started.set()  # tried, now waiting out its backoff
        chunk.broker_timeout_count = 1
    kept._stall_kept = True
    kept.release_after_deadline()
    other.release_after_deadline()
    assert not kept.cancelled and not kept.ready.is_set()
    assert other.cancelled  # as before for an image no stall cut kept
