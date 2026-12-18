"""Download counters in getortho: purposes, the ledger hooks, the latency
histogram, broker timeouts per host, and the stats RPC counts (aostats).

Statistics only: nothing here touches the network.
"""

import logging
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aostats  # noqa: E402
import download_ledger  # noqa: E402
import getortho  # noqa: E402


JPEG = b"\xff\xd8\xff" + b"\x00" * 64
TILE_ID = "22880_34320_BI_16"
TROW, TCOL, TZOOM = 22880, 34320, 16
BING = "t.ssl.ak.tiles.virtualearth.net"


class FakeResponse:
    def __init__(self, status_code=200, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {"content-type": "image/jpeg"}

    def close(self):
        pass


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """A fresh ledger, counters collected, no completion tracker."""
    counts = {}

    def bump_many(items):
        for key, n in items.items():
            counts[key] = counts.get(key, 0) + n

    def bump(key, n=1):
        counts[key] = counts.get(key, 0) + n

    monkeypatch.setattr(getortho, "bump_many", bump_many)
    monkeypatch.setattr(getortho, "bump", bump)
    sent_directly = []
    monkeypatch.setattr(
        getortho, "inc_many",
        lambda items: (sent_directly.append(dict(items)), bump_many(items)),
    )
    counts["_sent_directly"] = sent_directly
    monkeypatch.setattr(getortho, "dl_ledger", download_ledger.DownloadLedger())
    # Sent at once, not every 5 s (test_counts_are_summed_until_due covers that).
    monkeypatch.setattr(getortho, "_dl_counts", download_ledger.CounterBuffer(every_s=0))
    monkeypatch.setattr(getortho, "tile_completion_tracker", None, raising=False)
    monkeypatch.setattr(getortho, "_initial_load", lambda: True)
    monkeypatch.setattr(download_ledger, "ENABLED", True)
    # Every attempt goes to the (fake) network, even after a download saved
    # the same image.
    monkeypatch.setattr(getortho.Chunk, "get_cache", lambda self: False)
    getortho.ChunkGetter._queued_chunk_ids.clear()
    getortho.ChunkGetter._queued_chunk_objs.clear()
    getortho.ChunkGetter._queued_chunk_waiters.clear()
    yield counts
    getortho.ChunkGetter._queued_chunk_ids.clear()
    getortho.ChunkGetter._queued_chunk_objs.clear()
    getortho.ChunkGetter._queued_chunk_waiters.clear()
    getortho.unanswered_chunks.clear()


def _chunk(tmp_path, col=TCOL, row=TROW, zoom=16, tile_id=TILE_ID, top_zoom=16, **kw):
    chunk = getortho.Chunk(
        col, row, "BI", zoom, cache_dir=str(tmp_path), tile_id=tile_id,
        skip_cache_check=True, **kw,
    )
    chunk.top_zoom = top_zoom
    return chunk


def _download(chunk, content=JPEG):
    request = chunk.begin_network_attempt()
    assert isinstance(request, getortho._NetworkRequest)
    return chunk.finish_network_attempt(request, FakeResponse(200, content))


def _with_prefix(counts, prefix):
    return {k: v for k, v in counts.items() if k.startswith(prefix)}


# ---------------------------------------------------------------------------
# top zoom from the grid
# ---------------------------------------------------------------------------

def test_chunk_grid_gives_its_chunks_the_top_zoom(monkeypatch, tmp_path):
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    monkeypatch.setattr(getortho.Chunk, "get_cache", lambda self: False)
    grid = getortho.ChunkGrid(
        col=TCOL >> 2, row=TROW >> 2, width=4, height=4, zoom=14,
        maptype="BI", cache_dir=str(tmp_path), tile_id=TILE_ID, top_zoom=17,
    )
    chunks = grid.ensure_rows(0, 0)
    assert [c.top_zoom for c in chunks] == [17, 17, 17, 17]


def test_chunk_grid_without_top_zoom_leaves_it_unknown(monkeypatch, tmp_path):
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    monkeypatch.setattr(getortho.Chunk, "get_cache", lambda self: False)
    grid = getortho.ChunkGrid(
        col=1, row=2, width=1, height=1, zoom=12,
        maptype="BI", cache_dir=str(tmp_path), tile_id="t",
    )
    assert grid.get(0).top_zoom is None


def test_tile_chunk_grid_passes_the_tiles_max_zoom(tmp_path):
    import threading

    tile = SimpleNamespace(
        _lock=threading.Lock(), chunks={}, maptype="BI",
        cache_dir=str(tmp_path), id=TILE_ID, max_zoom=17,
        _get_quick_zoom=lambda quick_zoom, min_zoom: (
            TCOL << 1, TROW << 1, 32, 32, 17, 0
        ),
    )
    grid = getortho.Tile._get_chunk_grid(tile)
    assert grid.top_zoom == 17


def test_a_new_chunk_has_no_purpose_and_no_top_zoom(tmp_path):
    chunk = getortho.Chunk(1, 2, "BI", 13, cache_dir=str(tmp_path), skip_cache_check=True)
    assert chunk.fetch_purpose is None
    assert chunk.top_zoom is None


# ---------------------------------------------------------------------------
# default purpose in ChunkGetter.submit
# ---------------------------------------------------------------------------

@pytest.fixture
def getter(monkeypatch):
    monkeypatch.setattr(getortho, "_prefetch_allowed_for", lambda obj, **kw: True)
    monkeypatch.setattr(getortho.ChunkGetter, "_create_async_stage", lambda self: None)
    return getortho.ChunkGetter(0)


@pytest.mark.parametrize(
    "prefetch, priority, load_ahead, expected",
    [
        (False, 0, False, "live"),
        (False, getortho.PRIORITY_READ_AHEAD, False, "read_ahead"),
        (True, getortho.PRIORITY_PREFETCH, False, "prefetch"),
        (True, getortho.PRIORITY_CACHE_REPAIR, False, "repair"),
        (True, getortho.PRIORITY_NETWORK_HEALING, False, "healing"),
        (True, getortho.PRIORITY_PREFETCH + 40, True, "ter"),
    ],
)
def test_submit_names_the_purpose_when_the_call_site_did_not(
    getter, tmp_path, prefetch, priority, load_ahead, expected
):
    chunk = _chunk(tmp_path, priority=priority)
    chunk.prefetch = prefetch
    chunk.prefetch_load_ahead = load_ahead
    assert getter.submit(chunk) is True
    assert chunk.fetch_purpose == expected


def test_a_purpose_set_by_the_call_site_wins(getter, tmp_path):
    chunk = _chunk(tmp_path, priority=getortho.PRIORITY_PREFETCH)
    chunk.prefetch = True
    chunk.fetch_purpose = "velocity"
    assert getter.submit(chunk) is True
    assert chunk.fetch_purpose == "velocity"


def test_a_duplicate_waiter_keeps_no_purpose(getter, tmp_path):
    first = _chunk(tmp_path)
    second = _chunk(tmp_path, tile_id="other")
    assert getter.submit(first) is True
    assert getter.submit(second) is True  # joins the queued download
    assert first.fetch_purpose == "live"
    assert second.fetch_purpose is None


def _cancelled(tmp_path, purpose):
    chunk = _chunk(tmp_path)
    chunk.fetch_purpose = purpose
    chunk.cancel()
    assert chunk.ready.is_set() and chunk.cancelled
    return chunk


def test_a_live_request_reviving_a_cancelled_prefetch_relabels_it(getter, tmp_path):
    chunk = _cancelled(tmp_path, "velocity")
    assert getter.submit(chunk) is True
    assert chunk.fetch_purpose == "live"


def test_a_revived_chunk_keeps_a_waiting_purpose(getter, tmp_path):
    chunk = _cancelled(tmp_path, "fallback")
    assert getter.submit(chunk) is True
    assert chunk.fetch_purpose == "fallback"


def test_a_fresh_cycle_restarts_the_latency_clock(getter, tmp_path):
    chunk = _chunk(tmp_path)
    chunk.starttime = 123.0  # an earlier, cancelled cycle
    chunk.attempt = 0
    assert getter.submit(chunk) is True
    assert chunk.starttime == 0


def test_a_retry_keeps_the_latency_clock(getter, tmp_path):
    chunk = _chunk(tmp_path)
    chunk.starttime = 123.0
    chunk.attempt = 2  # resubmitted after a failed attempt of this cycle
    assert getter.submit(chunk) is True
    assert chunk.starttime == 123.0


# ---------------------------------------------------------------------------
# the success path: purpose x zoom, latency, refetch
# ---------------------------------------------------------------------------

def test_a_download_is_counted_by_purpose_zoom_lane_phase_and_host(isolated, tmp_path):
    chunk = _chunk(tmp_path)
    chunk.fetch_purpose = "velocity"
    chunk.prefetch = True
    chunk.priority = getortho.PRIORITY_PREFETCH

    outcome = _download(chunk)

    assert outcome.resolved is True and chunk.data == JPEG
    assert isolated["dl_chunks:velocity:z16"] == 1
    assert isolated["dl_bytes:velocity:z16"] == len(JPEG)
    lat = _with_prefix(isolated, "dl_latency:")
    assert len(lat) == 1
    (key, value), = lat.items()
    assert key.startswith("dl_latency:prefetch:load:z16:") and value == 1
    host = _with_prefix(isolated, "dl_latency_host:")
    assert list(host) == [f"dl_latency_host:{BING}:load:{key.rsplit(':', 1)[1]}"]
    assert "dl_latency_ms:prefetch:load" in isolated
    assert "dl_redownload_chunks" not in isolated
    assert getortho.dl_ledger.pending_chunks() == 1


def test_the_phase_turns_to_flight_after_the_first_connection(isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "_initial_load", lambda: False)
    chunk = _chunk(tmp_path, priority=0)
    _download(chunk)
    assert chunk.fetch_purpose is None
    assert isolated["dl_chunks:unknown:z16"] == 1
    assert any(k.startswith("dl_latency:live:flight:z16:") for k in isolated)
    assert "dl_latency_ms:live:flight" in isolated


def test_the_second_download_of_an_image_is_a_refetch(isolated, tmp_path):
    first = _chunk(tmp_path)
    first.fetch_purpose = "live"
    _download(first)
    again = _chunk(tmp_path)
    again.fetch_purpose = "dsf"
    _download(again)

    assert isolated["dl_redownload_chunks"] == 1
    assert isolated["dl_redownload_bytes"] == len(JPEG)
    assert isolated["dl_redownload_chunks:dsf:z16"] == 1
    assert "dl_redownload_chunks:live:z16" not in isolated


def test_an_invalid_body_is_not_counted_as_a_download(isolated, tmp_path):
    chunk = _chunk(tmp_path)
    _download(chunk, content=b"<html>nope</html>")
    assert not _with_prefix(isolated, "dl_chunks:")
    assert getortho.dl_ledger.pending_chunks() == 0


def test_a_chunk_without_a_texture_is_counted_untracked(isolated, tmp_path):
    chunk = _chunk(tmp_path, tile_id=None)
    chunk.fetch_purpose = "healing"
    _download(chunk)
    assert isolated["dl_chunks:healing:z16"] == 1
    assert isolated["dl_ledger_untracked_chunks"] == 1


def test_a_chunk_outside_its_texture_is_counted(isolated, tmp_path):
    chunk = _chunk(tmp_path, col=TCOL + 100)
    _download(chunk)
    assert isolated["dl_ledger_out_of_grid"] == 1


def test_switched_off_counts_nothing(isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(download_ledger, "ENABLED", False)
    chunk = _chunk(tmp_path)
    assert _download(chunk).resolved is True
    assert not _with_prefix(isolated, "dl_")


def test_accounting_never_breaks_a_download(tmp_path, monkeypatch):
    def broken(_items):
        raise RuntimeError("stats are down")

    monkeypatch.setattr(getortho, "bump_many", broken)
    chunk = _chunk(tmp_path)
    outcome = _download(chunk)
    assert outcome.resolved is True and chunk.ready.is_set()


def test_counts_are_summed_until_due_and_sent_by_the_settle(isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "_dl_counts", download_ledger.CounterBuffer(every_s=3600))
    monkeypatch.setattr(getortho, "set_stat", lambda k, v: None)
    for col in (TCOL, TCOL + 1, TCOL + 2):
        _download(_chunk(tmp_path, col=col))
    # The first download is sent at once; the next ones wait.
    assert isolated["dl_chunks:unknown:z16"] == 1
    getortho._settle_download_ledger(now=1.0)
    assert isolated["dl_chunks:unknown:z16"] == 3
    assert isolated["dl_bytes:unknown:z16"] == 3 * len(JPEG)


def test_fetch_time_is_the_downloads_duration(tmp_path):
    chunk = _chunk(tmp_path)
    _download(chunk)
    assert 0 <= chunk.fetchtime < 60


# ---------------------------------------------------------------------------
# settling: classes and the pending gauge
# ---------------------------------------------------------------------------

def test_settle_publishes_classes_and_the_pending_gauge(isolated, monkeypatch):
    gauges = {}
    monkeypatch.setattr(getortho, "set_stat", lambda k, v: gauges.__setitem__(k, v))
    monkeypatch.setattr(getortho, "_dl_pending_published", None)
    ledger = getortho.dl_ledger
    ledger.note_downloaded((TROW, TCOL, TZOOM), 16, 16, TCOL, TROW, 100, "live", 0.0)
    ledger.note_downloaded((TROW, TCOL, TZOOM), 16, 14, TCOL >> 2, TROW >> 2, 50, "ter", 0.0)
    ledger.note_wanted((TROW, TCOL, TZOOM), 2, 16, 0.0)

    getortho._settle_download_ledger(now=10.0)
    pid_key = f"dl_ledger_pending_chunks:{getortho.os.getpid()}"
    assert gauges[pid_key] == 2
    assert not _with_prefix(isolated, "dl_class_")

    assert isolated["_sent_directly"] == []

    getortho._settle_download_ledger(final=True)
    assert isolated["dl_class_chunks:wanted"] == 1
    assert isolated["dl_class_chunks:wanted:ter"] == 1
    assert isolated["dl_class_chunks:too_fine:live"] == 1
    assert isolated["dl_class_bytes:too_fine"] == 100
    assert gauges[pid_key] == 0
    # The worker's stats batcher is already stopped at shutdown: sent directly.
    assert len(isolated["_sent_directly"]) == 1
    assert isolated["_sent_directly"][0]["dl_class_chunks:wanted"] == 1


def test_settle_skips_the_gauge_when_it_did_not_change(monkeypatch):
    calls = []
    monkeypatch.setattr(getortho, "set_stat", lambda k, v: calls.append((k, v)))
    monkeypatch.setattr(getortho, "_dl_pending_published", None)
    getortho._settle_download_ledger(now=1.0)
    getortho._settle_download_ledger(now=2.0)
    assert len(calls) == 1


def test_settle_never_raises(monkeypatch):
    class Broken:
        def settle(self, *a, **k):
            raise RuntimeError("boom")

    monkeypatch.setattr(getortho, "dl_ledger", Broken())
    getortho._settle_download_ledger(now=1.0)


def test_the_prefetchers_waste_settle_settles_the_ledger(monkeypatch):
    calls = []
    monkeypatch.setattr(getortho, "_settle_download_ledger", lambda now: calls.append(now))
    prefetcher = getortho.SpatialPrefetcher()
    prefetcher._waste_settled_at = -1e9
    prefetcher._settle_waste()
    prefetcher._settle_waste()  # within 10 s: not again
    assert len(calls) == 1


def test_module_shutdown_settles_every_texture(monkeypatch):
    calls = []
    monkeypatch.setattr(
        getortho, "_settle_download_ledger",
        lambda now=None, final=False: calls.append(final),
    )
    for name in ("begin_shutdown", "stop_prefetcher", "stop_predictive_dds",
                 "_close_http2_client", "shutdown_cache_writer",
                 "clear_terrain_indices", "clear_process_memory_stat"):
        monkeypatch.setattr(getortho, name, lambda *a, **k: None)
    monkeypatch.setattr(getortho, "chunk_getter", None)
    monkeypatch.setattr(getortho, "_progressive_executor", None)
    monkeypatch.setattr(getortho, "_read_ahead_executor", None)
    monkeypatch.setattr(getortho, "stats_batcher", None)
    getortho.shutdown()
    assert calls == [True]


def test_a_read_feeds_the_ledger_even_while_parked(monkeypatch):
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    getortho.note_texture_wanted("t", TROW, TCOL, TZOOM, 8192, 2)
    assert getortho.dl_ledger._reads[(TROW, TCOL, TZOOM)] == (0b100, 17)


def test_a_read_without_coordinates_is_ignored(monkeypatch):
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    getortho.note_texture_wanted("t", None, None, None, 4096, 0)
    assert len(getortho.dl_ledger._reads) == 0


# ---------------------------------------------------------------------------
# broker timeouts per host
# ---------------------------------------------------------------------------

def _timeout(chunk, error):
    request = chunk.begin_network_attempt()
    return chunk.finish_network_attempt(request, error=error)


def test_broker_timeouts_are_counted_per_phase_and_host(isolated, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=getortho.log.name)
    chunk = _chunk(tmp_path)
    for _ in range(getortho.MAX_BROKER_TIMEOUT_ATTEMPTS):
        _timeout(chunk, getortho.BrokerTimeoutError("provider request timed out"))

    assert chunk.failure_reason == "broker_timeout"
    assert isolated[f"chunk_broker_timeout:load:{BING}"] == getortho.MAX_BROKER_TIMEOUT_ATTEMPTS
    assert isolated[f"chunk_broker_timeout_exhausted:load:{BING}"] == 1
    logged = [r.getMessage() for r in caplog.records if "Broker timeout" in r.getMessage()]
    assert len(logged) == getortho.MAX_BROKER_TIMEOUT_ATTEMPTS
    assert all(BING in line for line in logged)


def test_a_wrapped_broker_timeout_is_counted(isolated, tmp_path):
    import requests

    chunk = _chunk(tmp_path)
    wrapped = requests.exceptions.Timeout("timed out")
    wrapped.__cause__ = getortho.BrokerTimeoutError("provider request timed out")
    _timeout(chunk, wrapped)
    assert isolated[f"chunk_broker_timeout:load:{BING}"] == 1
    assert not _with_prefix(isolated, "chunk_broker_timeout_exhausted")


def test_queue_timeouts_and_connection_errors_are_not_counted(isolated, tmp_path):
    import requests

    chunk = _chunk(tmp_path)
    _timeout(chunk, getortho.BrokerQueueTimeoutError("expired in the queue"))
    _timeout(chunk, requests.exceptions.ConnectionError("reset"))
    assert not _with_prefix(isolated, "chunk_broker_timeout:")


# ---------------------------------------------------------------------------
# stats RPC counts (aostats)
# ---------------------------------------------------------------------------

class FakeProxy:
    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def inc(self, key, amount=1):
        self.data[key] = self.data.get(key, 0) + amount
        return self.data[key]


def test_rpc_calls_are_counted_by_method():
    aostats.take_rpc_counts()
    store = aostats._SharedConnectionStore(FakeProxy())
    store.get("a", None)
    store.get("b", None)
    store.inc("c", 1)
    assert aostats.take_rpc_counts() == {
        "stats_rpc_calls:get": 2,
        "stats_rpc_calls:inc": 1,
    }
    assert aostats.take_rpc_counts() == {}


def test_rpc_counts_ride_on_the_batchers_next_flush(monkeypatch):
    sent = []
    monkeypatch.setattr(aostats, "inc_many", lambda payload: sent.append(dict(payload)))
    aostats.take_rpc_counts()
    batcher = aostats.StatsBatcher(flush_interval=3600.0)
    try:
        aostats._count_rpc("get")
        batcher.flush()  # nothing buffered: no call made for the counts alone
        assert sent == []
        batcher.add("k", 2)
        batcher.flush()
        assert sent == [{"k": 2, "stats_rpc_calls:get": 1}]
    finally:
        batcher.stop()


# ---------------------------------------------------------------------------
# derivable downloads: the four finer images were at hand (gap plan, item 7)
# ---------------------------------------------------------------------------

ZL14 = (TCOL >> 2, TROW >> 2)


def _finer_grid(tmp_path, monkeypatch, present):
    """The tile's ZL15 grid in memory holding the finer images ``present``
    (of the four under ZL14), each with its bytes."""
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    col, row = ZL14
    grid = getortho.ChunkGrid(
        col=2 * col, row=2 * row, width=2, height=2, zoom=15, maptype="BI",
        cache_dir=str(tmp_path), tile_id=TILE_ID, top_zoom=16,
    )
    for chunk in grid.ensure_all():
        if (chunk.col, chunk.row) in present:
            chunk.data = JPEG
            chunk.ready.set()
    tile = SimpleNamespace(chunks={15: grid})
    monkeypatch.setattr(
        getortho, "spatial_prefetcher",
        SimpleNamespace(_tile_cacher=SimpleNamespace(tiles={TILE_ID: tile})),
    )
    return grid


class _Store:
    def __init__(self, keys=()):
        self.keys = set(keys)
        self.asked = []
        self.threads = []

    def contains_many(self, maptype, zoom, keys):
        keys = list(keys)
        self.asked.append((maptype, zoom, sorted(keys)))
        self.threads.append(threading.get_ident())
        return {k for k in keys if (zoom, k) in self.keys}


def _store(monkeypatch, store):
    """``store`` is the image store the lookups see (on when given); the
    download itself saves nothing. The lookups are answered by
    ``_answer()``, not by their thread."""
    monkeypatch.setattr(getortho.Chunk, "save_cache", lambda self, *a, **k: None)
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: store)
    monkeypatch.setattr(getortho.chunk_store, "enabled", lambda: store is not None)
    monkeypatch.setattr(
        getortho, "_derivable_lookups", getortho._DerivableLookups(threaded=False)
    )


def _answer():
    getortho._derivable_lookups.run_once()


def _zl14(tmp_path, dc=0, dr=0):
    return _chunk(tmp_path, col=ZL14[0] + dc, row=ZL14[1] + dr, zoom=14)


def test_a_download_whose_finer_images_are_in_memory_is_derivable(
    isolated, monkeypatch, tmp_path
):
    finer = download_ledger.finer_keys(*ZL14)
    _finer_grid(tmp_path, monkeypatch, set(finer))
    store = _Store()
    _store(monkeypatch, store)
    _download(_zl14(tmp_path))
    # Counted with the download: memory had them all, no lookup.
    assert isolated["dl_derivable_chunks"] == 1
    assert isolated["dl_derivable_bytes"] == len(JPEG)
    assert _with_prefix(isolated, "dl_derivable_chunks:") == {
        "dl_derivable_chunks:unknown:z14": 1
    }
    assert _with_prefix(isolated, "dl_derivable_bytes:") == {
        "dl_derivable_bytes:unknown:z14": len(JPEG)
    }
    _answer()
    assert store.asked == []
    assert isolated["dl_derivable_chunks"] == 1


def test_the_store_is_asked_only_for_the_images_memory_lacks(isolated, monkeypatch, tmp_path):
    finer = download_ledger.finer_keys(*ZL14)
    _finer_grid(tmp_path, monkeypatch, set(finer[:2]))
    store = _Store((15, k) for k in finer[2:])
    _store(monkeypatch, store)
    _download(_zl14(tmp_path))
    assert store.asked == []  # not on the download thread
    assert not _with_prefix(isolated, "dl_derivable")
    _answer()
    assert store.asked == [("BI", 15, sorted(finer[2:]))]
    assert isolated["dl_derivable_chunks"] == 1
    assert isolated["dl_derivable_chunks:unknown:z14"] == 1
    assert isolated["dl_derivable_bytes:unknown:z14"] == len(JPEG)


@pytest.mark.parametrize("in_store", [0, 1, 2, 3])
def test_three_of_four_finer_images_are_not_enough(isolated, monkeypatch, tmp_path, in_store):
    finer = download_ledger.finer_keys(*ZL14)
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    _store(monkeypatch, _Store((15, k) for k in finer[:in_store]))
    _download(_zl14(tmp_path))
    _answer()
    assert isolated["dl_chunks:unknown:z14"] == 1
    assert not _with_prefix(isolated, "dl_derivable")


def test_lookups_are_answered_in_one_batch(isolated, monkeypatch, tmp_path):
    """Several downloads: one store query for all their finer images."""
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    present = [(0, 0), (1, 0)]  # the first two ZL14 images have their four
    keys = set()
    for dc, dr in present:
        keys.update(download_ledger.finer_keys(ZL14[0] + dc, ZL14[1] + dr))
    store = _Store((15, k) for k in keys)
    _store(monkeypatch, store)
    for dc, dr in [(0, 0), (1, 0), (0, 1)]:
        _download(_zl14(tmp_path, dc, dr))
    _answer()
    assert len(store.asked) == 1 and len(store.asked[0][2]) == 12
    assert isolated["dl_derivable_chunks"] == 2
    assert isolated["dl_derivable_bytes"] == 2 * len(JPEG)


def test_the_lookup_is_asked_when_the_download_starts(isolated, monkeypatch, tmp_path):
    """Answered before the download ends, it still counts at the end; an
    image stored after the answer does not count."""
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    finer = download_ledger.finer_keys(*ZL14)
    store = _Store((15, k) for k in finer)
    _store(monkeypatch, store)
    chunk = _zl14(tmp_path)
    request = chunk.begin_network_attempt()
    _answer()  # the lookup thread runs while the download is under way
    assert len(store.asked) == 1
    assert not _with_prefix(isolated, "dl_derivable")
    chunk.finish_network_attempt(request, FakeResponse(200, JPEG))
    _answer()
    assert isolated["dl_derivable_chunks"] == 1
    assert len(store.asked) == 1  # asked once

    store.keys.clear()
    late = _zl14(tmp_path, 1, 1)
    request = late.begin_network_attempt()
    _answer()
    store.keys.update((15, k) for k in download_ledger.finer_keys(ZL14[0] + 1, ZL14[1] + 1))
    late.finish_network_attempt(request, FakeResponse(200, JPEG))
    _answer()
    assert isolated["dl_derivable_chunks"] == 1


def test_the_lookup_thread_answers_off_the_download_thread(isolated, monkeypatch, tmp_path):
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    finer = download_ledger.finer_keys(*ZL14)
    store = _Store((15, k) for k in finer)
    _store(monkeypatch, store)
    lookups = getortho._DerivableLookups()  # with its thread
    monkeypatch.setattr(getortho, "_derivable_lookups", lookups)
    _download(_zl14(tmp_path))
    deadline = time.monotonic() + 5.0
    while "dl_derivable_chunks" not in isolated and time.monotonic() < deadline:
        time.sleep(0.01)
    assert isolated["dl_derivable_chunks"] == 1
    assert store.threads and threading.get_ident() not in store.threads


def test_the_last_settle_counts_lookups_still_waiting(isolated, monkeypatch, tmp_path):
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    finer = download_ledger.finer_keys(*ZL14)
    _store(monkeypatch, _Store((15, k) for k in finer))
    _download(_zl14(tmp_path))
    assert not _with_prefix(isolated, "dl_derivable")
    getortho._settle_download_ledger(final=True)
    assert isolated["dl_derivable_chunks"] == 1


def test_queued_lookups_are_capped(isolated, monkeypatch, tmp_path):
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    _store(monkeypatch, _Store())
    monkeypatch.setattr(getortho._derivable_lookups, "MAX_QUEUED", 1)
    _download(_zl14(tmp_path))
    _download(_zl14(tmp_path, 1, 0))
    assert isolated["dl_derivable_lookups_dropped"] == 1


def test_the_finest_zoom_is_never_derivable(isolated, monkeypatch, tmp_path):
    store = _Store((17, k) for k in download_ledger.finer_keys(TCOL, TROW))
    _store(monkeypatch, store)
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    _download(_chunk(tmp_path))  # ZL16 of a 4096 px texture
    _answer()
    assert not _with_prefix(isolated, "dl_derivable")
    assert store.asked == []


def test_no_lookup_with_the_ledger_off(isolated, monkeypatch, tmp_path):
    monkeypatch.setattr(download_ledger, "ENABLED", False)
    store = _Store((15, k) for k in download_ledger.finer_keys(*ZL14))
    _store(monkeypatch, store)
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    _download(_zl14(tmp_path))
    _answer()
    assert store.asked == []
    assert not _with_prefix(isolated, "dl_derivable")


def test_no_lookup_without_the_image_store(isolated, monkeypatch, tmp_path):
    _store(monkeypatch, None)
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    _download(_zl14(tmp_path))
    _answer()
    assert not getortho._derivable_lookups._asked
    assert not _with_prefix(isolated, "dl_derivable")


def test_a_failing_lookup_counts_nothing(isolated, monkeypatch, tmp_path):
    def broken(cache_dir):
        raise OSError("no store")

    _store(monkeypatch, _Store())
    monkeypatch.setattr(getortho.chunk_store, "store_for", broken)
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    _download(_zl14(tmp_path))
    _answer()
    assert isolated["dl_chunks:unknown:z14"] == 1
    assert not _with_prefix(isolated, "dl_derivable")


def test_the_ledger_gets_the_textures_own_base_level(isolated, monkeypatch, tmp_path):
    """A ZL12 image of a 4096 px texture is below its base level (3, the
    four ZL13 images) when X-Plane read level 3."""
    monkeypatch.setattr(getortho, "spatial_prefetcher", None)
    _store(monkeypatch, None)
    _download(_chunk(tmp_path, col=TCOL >> 4, row=TROW >> 4, zoom=12))
    key = (TROW, TCOL, TZOOM)
    assert getortho.dl_ledger._entries[key].base == 3
    getortho.dl_ledger.note_wanted(key, 3, 16, time.monotonic())
    out = getortho.dl_ledger.settle(time.monotonic() + 3600.0)
    assert out["dl_class_chunks:below_base"] == 1


# ---------------------------------------------------------------------------
# finer images on their way (item 10a: level 1 with level 0 safely queued)
# ---------------------------------------------------------------------------


def _on_their_way(grid, keys, how="in_queue"):
    for chunk in grid.materialized():
        if (chunk.col, chunk.row) in keys:
            setattr(chunk, how, True)


@pytest.mark.parametrize("how", ["in_queue", "in_flight"])
def test_a_download_whose_finer_images_are_on_their_way_is_counted(
    isolated, monkeypatch, tmp_path, how
):
    finer = download_ledger.finer_keys(*ZL14)
    grid = _finer_grid(tmp_path, monkeypatch, set(finer[:2]))
    _on_their_way(grid, set(finer[2:]), how)
    _store(monkeypatch, _Store())
    _download(_zl14(tmp_path))
    assert isolated["dl_finer_queued_chunks"] == 1
    assert isolated["dl_finer_queued_bytes"] == len(JPEG)
    assert isolated["dl_finer_queued_chunks:unknown:z14"] == 1
    assert isolated["dl_finer_queued_bytes:unknown:z14"] == len(JPEG)
    _answer()
    assert not _with_prefix(isolated, "dl_derivable")


def test_finer_images_all_here_are_derivable_not_queued(isolated, monkeypatch, tmp_path):
    finer = download_ledger.finer_keys(*ZL14)
    _finer_grid(tmp_path, monkeypatch, set(finer))
    _store(monkeypatch, _Store())
    _download(_zl14(tmp_path))
    assert isolated["dl_derivable_chunks"] == 1
    assert not _with_prefix(isolated, "dl_finer_queued")


@pytest.mark.parametrize("gap", ["absent", "cancelled"])
def test_one_finer_image_not_on_its_way_is_not_queued(isolated, monkeypatch, tmp_path, gap):
    finer = download_ledger.finer_keys(*ZL14)
    grid = _finer_grid(tmp_path, monkeypatch, set(finer[:2]))
    _on_their_way(grid, {finer[2]})
    if gap == "cancelled":
        _on_their_way(grid, {finer[3]})
        _on_their_way(grid, {finer[3]}, "cancelled")
    _store(monkeypatch, _Store())
    _download(_zl14(tmp_path))
    assert isolated["dl_chunks:unknown:z14"] == 1
    assert not _with_prefix(isolated, "dl_finer_queued")


def test_an_earlier_downloads_answer_is_not_kept(isolated, monkeypatch, tmp_path):
    finer = download_ledger.finer_keys(*ZL14)
    grid = _finer_grid(tmp_path, monkeypatch, set(finer[:2]))
    _on_their_way(grid, set(finer[2:]))
    _store(monkeypatch, _Store())
    chunk = _zl14(tmp_path)
    _download(chunk)
    assert isolated["dl_finer_queued_chunks"] == 1
    # The same image again, its finer images no longer on their way.
    for found in grid.materialized():
        found.in_queue = False
    chunk.starttime = 0
    chunk.ready.clear()
    _download(chunk)
    assert isolated["dl_finer_queued_chunks"] == 1
