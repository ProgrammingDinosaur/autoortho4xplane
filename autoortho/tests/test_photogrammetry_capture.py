"""Exercise the real imagery owners without starting a mount or downloader."""
from collections import deque
from concurrent.futures import Future
import json
import threading
import time
from types import SimpleNamespace as NS

import pytest

from autoortho import getortho as g, mount_worker
from autoortho.photogrammetry.capture import ImagerySampler
from tools.bench.pressure_replay import audit


@pytest.fixture
def sampler(monkeypatch):
    monkeypatch.setattr(g, "chunk_getter", g.LazyChunkGetter())
    monkeypatch.setattr(g, "live_pressure_controller", g.LivePressureController(build_threshold=1))
    monkeypatch.setattr(g, "unanswered_chunks", g.UnansweredChunks())
    monkeypatch.setattr(g, "dynamic_dds_cache", None)
    sampler = ImagerySampler(g)
    monkeypatch.setattr(g, "_imagery_observer", sampler)
    return sampler


def test_does_not_drive_owners_or_open_lazy_downloader(sampler, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("a passive sample drove an imagery service")

    for owner, name in (
        (g, "_get_http2_client"), (g, "flight_is_starting"), (g.chunk_getter, "_get"),
        (g.ram_brake, "sample"), (g.disk_brake, "writes_allowed"),
        (g, "native_thread_load_peak_and_reset"),
    ):
        monkeypatch.setattr(owner, name, forbidden)
    values = sampler.sample().values
    assert values["stage_unknown"] and not g.chunk_getter.initialized


def test_first_focus_burst_parked_settlement_and_relocation(sampler, monkeypatch):
    monkeypatch.setattr(g, "datareftracker", NS(connected=True, data_valid=True))
    monkeypatch.setattr(g, "_flight_start", NS(starting=True))
    warm = g.start_warm_state
    monkeypatch.setattr(warm, "settings", NS(on=True))
    monkeypatch.setattr(warm, "armed", True)
    monkeypatch.setattr(warm.estimate, "planned", None)
    monkeypatch.setattr(warm, "_items", {"retained": object()})
    assert sampler.sample().values["startup"]
    warm.estimate.planned = (1, 2)
    monkeypatch.setattr(warm.idle_gap_hook, "_active", [object()])
    monkeypatch.setattr(warm.idle_gap_hook, "_outstanding", 6)
    assert sampler.sample().values["warm_images"] == 6
    warm.idle_gap_hook._active.clear()  # withdrawn, previous count still present
    parked = sampler.sample()
    assert parked.values["starting"] and not parked.values["startup"]
    assert parked.values["warm_jobs"] == parked.values["warm_images"] == 0
    monkeypatch.setattr(warm, "_armed_at", warm._armed_at + 1)
    warm.estimate.planned = None
    moved = sampler.sample()
    assert moved.generation > parked.generation and moved.values["startup"]


def test_short_native_peak_is_independent_of_stats_reset(sampler, monkeypatch):
    monkeypatch.setattr(g, "_native_cpu_budget", lambda: 4)
    monkeypatch.setattr(g, "_peak_native_thread_count", 0)
    monkeypatch.setattr(g, "_settle_native_team", lambda n: 0)
    with g._native_build_context(threads=3):
        pass
    assert g.native_thread_load_peak_and_reset() == (0, 0, 3)
    assert sampler.sample().values["native_peak"] == 3
    assert not sampler.sample().values["native_peak"]
    with g._native_build_context(threads=2):
        assert sampler.sample().values["native_threads"] == 2
    assert g.native_thread_load_peak_and_reset() == (0, 0, 2)


def test_live_pressure_which_rose_and_fell_between_samples(sampler):
    controller = g.live_pressure_controller
    controller.live_read_start()
    controller.update_download_pressure(True)
    controller.update_download_pressure(False)
    controller.live_read_end()
    values = sampler.sample().values
    assert not values["live_reads"] and values["live_build"] and values["live_network"]
    assert not sampler.sample().values["live_build"]


@pytest.mark.parametrize("available", [False, True])
def test_eligible_alternate_is_visible_even_when_broker_declines(sampler, available):
    now = time.monotonic()
    stage = g._BrokerDownloadStage.__new__(g._BrokerDownloadStage)
    stage._lock = threading.Lock()
    stage._stopping = threading.Event()
    stage._rescue = None
    stage._fast_bi_responses = deque([now] * 16, maxlen=16)
    stage._bi_timeouts = deque(maxlen=4)
    stage._live_rescues = deque(maxlen=2)
    stage._outstanding, stage._background_outstanding = 3, 2
    stage._deferred = NS(live_size=lambda: 2)
    stage._active = {"id": NS(obj=NS(cancelled=False), request=NS(url="local", headers={}),
                              primary_future=NS(started_at=now - 1))}
    g.chunk_getter._instance = NS(_async_stage=stage, live_queue=NS(qsize=lambda: 3))
    future = Future()

    def alternate(*args, **kwargs):
        future.request_id = kwargs["request_id"]
        return future if available else None

    stage._try_rescue("id", NS(submit_alternate=alternate), live=True)
    if available:
        future.set_exception(g.BrokerTimeoutError("synthetic"))
    values = sampler.sample().values
    assert values["alternate_eligible"] == 1
    assert values["alternate_active"] == int(available)
    assert (values["live_queued"], values["live_deferred"], values["live_outstanding"]) == (3, 2, 1)
    assert "id" in stage._active and not sampler.sample().values["alternate_eligible"]


def test_probe_deadline_and_repair_do_not_confuse_a_hold_with_work(sampler, monkeypatch, tmp_path):
    registry = g.unanswered_chunks
    monkeypatch.setattr(g, "is_prefetch_runtime_allowed", lambda: True)
    chunk = g.Chunk(1, 2, "BI", 13, cache_dir=str(tmp_path), skip_cache_check=True)
    registry.note(chunk)
    assert not sampler.sample().values["probe_due"]
    registry.PROBE_DELAY_S = 0
    registry.note(chunk)
    assert sampler.sample().values["probe_due"]
    submitted = []

    def submit(probe, **kwargs):
        submitted.append(probe)
        return g.PrefetchSubmitStatus.ACCEPTED

    registry.probe_one(NS(submit_prefetch=submit))
    submitted[0].cancel()
    submitted[0].mark_settled()
    assert sampler.sample().values["probe_active"]
    assert registry.holds(chunk) and not sampler.sample().values["probe_active"]
    registry._deferred_rows.append((time.monotonic() + 1, None, ()))
    assert sampler.sample().values["deferred_repairs"] == 1


def test_exact_row_lifetime_includes_cancellation_and_short_jobs(sampler, monkeypatch):
    future = Future()
    monkeypatch.setattr(g, "_get_exact_row_executor", lambda: NS(submit=lambda *args: future))
    assert g._submit_exact_row(lambda: None) is future
    assert sampler.sample().values["exact_rows"] == 1
    assert future.cancel()
    assert sampler.sample().values["exact_rows"] == 1  # occupied part of the last interval
    assert not sampler.sample().values["exact_rows"]
    future = Future()
    future.set_result(None)
    g._submit_exact_row(lambda: None)
    assert sampler.sample().values["exact_rows"] == 1
    assert not sampler.sample().values["exact_rows"]


def test_diagnostic_error_cannot_change_exact_row_ownership(sampler, monkeypatch):
    future = Future()
    monkeypatch.setattr(g, "_get_exact_row_executor", lambda: NS(submit=lambda *args: future))
    monkeypatch.setattr(sampler, "watch_row", lambda _: 1 / 0)
    assert g._submit_exact_row(lambda: None) is future
    assert not future.done()


def test_build_and_write_pressure_use_the_existing_owners(sampler, monkeypatch):
    gate = g.ResizableGate(1, byte_budget=4096)
    assert gate.acquire(blocking=False, weight=1024)
    gate._queue.append(object())
    monkeypatch.setattr(g, "_live_tile_admission", gate)
    cache = NS(_partial_row_condition=threading.Condition(), _partial_row_queue_bytes=42,
               _partial_row_active=True)
    monkeypatch.setattr(g, "dynamic_dds_cache", cache)
    values = sampler.sample().values
    assert values["admission_waiters"] == values["building_now"] == gate.held == 1
    assert values["build_weight_bytes"] == gate.weight_held == 1024
    assert values["row_queue_bytes"] == 42 and values["row_writing"]


def test_opt_in_worker_lifetime_and_bad_destination(tmp_path, monkeypatch):
    monkeypatch.delenv("AO_PHOTOGRAMMETRY_TRACE", raising=False)
    assert mount_worker._start_pressure_trace() is None
    assert g._imagery_observer is None and not list(tmp_path.iterdir())
    monkeypatch.setenv("AO_MOUNT_WORKER_COUNT", "1")
    monkeypatch.setenv("AO_PHOTOGRAMMETRY_TRACE", str(tmp_path))
    recorder = mount_worker._start_pressure_trace()
    recorder.stop()
    assert not recorder._thread.is_alive() and g._imagery_observer is None
    trace, = tmp_path.glob("pressure-*.jsonl")
    header, first, *_ = trace.read_text(encoding="utf-8").splitlines()
    assert json.loads(header)["workers"] == 1
    assert json.loads(first)["sequence"] == 1
    assert audit(tmp_path)["ticks"] >= 1

    monkeypatch.setenv("AO_PHOTOGRAMMETRY_TRACE", str(trace))  # a file, not a directory
    mount_worker._start_pressure_trace().stop()
    assert g._imagery_observer is None


def test_real_row_grace_and_short_writes(sampler, tmp_path, monkeypatch):
    from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
    from autoortho.tests.test_dynamic_dds_cache_row_grace import _Tile, _row

    cache = DynamicDDSCache(str(tmp_path), max_size_mb=100, partial_row_grace_s=60)
    monkeypatch.setattr(g, "dynamic_dds_cache", cache)
    now = 1000.
    cache._partial_row_clock = lambda: now
    try:
        tile = _Tile()
        data, manifest = _row(tile, 0, 7)
        assert cache.enqueue_partial_row(tile.id, tile.max_zoom, tile, 0, data, 4,
                                         manifest=manifest)
        sample = sampler.sample()
        assert sample.row_queue_in_grace
        assert sample.values["row_queue_bytes"] == len(data)
        now += 57.9
        assert sampler.sample().row_queue_in_grace
        now += .1
        assert not sampler.sample().row_queue_in_grace
        assert cache._partial_row_queue_bytes == len(data)
        # Even a write which finishes entirely between samples must veto.
        cache.flush_partial_rows()
        sample = sampler.sample()
        assert not sample.row_queue_in_grace and not sample.values["row_queue_bytes"]
        assert sample.values["row_writing"] == 1
        assert not sampler.sample().values["row_writing"]
    finally:
        cache.close()


@pytest.mark.parametrize("field,value", [
    ("active", True), ("stop", True), ("flushers", 1), ("released", {1: None}),
    ("queue_soft", 42), ("hold_bytes", 41),
])
def test_row_grace_excludes_urgent_and_high_pressure_queues(sampler, monkeypatch, field, value):
    cache = NS(_partial_row_condition=threading.Condition(), _partial_row_queue_bytes=42,
               _partial_row_active=False, _partial_row_stop=False, _partial_row_flushers=0,
               _partial_row_released={}, _partial_row_queue_soft=128, _partial_row_hold_bytes=64,
               _grace_left_locked=lambda: 5.)
    monkeypatch.setattr(g, "dynamic_dds_cache", cache)
    assert sampler.sample().row_queue_in_grace
    setattr(cache, "_partial_row_" + field, value)
    assert not sampler.sample().row_queue_in_grace
