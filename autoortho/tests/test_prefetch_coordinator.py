import os
import queue
import sys
import threading
import time

sys.path.insert(
    0,
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
)

from prefetch import (
    CandidateState,
    ChunkOrder,
    IndexedPriorityQueue,
    PrefetchBatchReason,
    PrefetchCapacitySnapshot,
    PrefetchCoordinator,
    PrefetchSource,
    PrefetchSubmitStatus,
    QualityDeadlinePolicy,
    RetryState,
)


class ReadyEvent(threading.Event):
    def __init__(self):
        super().__init__()
        self.callbacks = []

    def add_callback(self, callback):
        if self.is_set():
            callback(self)
        else:
            self.callbacks.append(callback)

    def set(self):
        was_set = self.is_set()
        super().set()
        if not was_set:
            callbacks, self.callbacks = self.callbacks, []
            for callback in callbacks:
                callback(self)


class FakeChunk:
    def __init__(self, index, cached=False):
        self.chunk_id = f"chunk-{index}"
        self.ready = ReadyEvent()
        self.data = None
        self.priority = 100
        self.prefetch = True
        self.in_queue = False
        self.in_flight = False
        self.cancelled = False
        if cached:
            self.data = b"jpeg"
            self.ready.set()

    def cancel(self):
        self.cancelled = True
        self.ready.set()


class FakeGrid:
    def __init__(self, count, cached=()):
        self.logical_length = count
        self.width = count
        self.height = 1
        self.cached = set(cached)
        self.slots = {}
        self.ranges = []

    def ensure_range(self, start, end):
        self.ranges.append((start, end))
        for index in range(start, end):
            self.slots.setdefault(
                index, FakeChunk(index, cached=index in self.cached)
            )
        return [self.slots[index] for index in range(start, end)]

    def materialized(self):
        return tuple(self.slots[index] for index in sorted(self.slots))


class FakeTile:
    def __init__(self, row, col, maptype, terrain_zoom, target_zoom, count=8):
        self.row = row
        self.col = col
        self.maptype = maptype
        self.tilename_zoom = terrain_zoom
        self.max_zoom = target_zoom
        self.id = f"{row}_{col}_{maptype}_{terrain_zoom}"
        self._closed = False
        self.chunks = {target_zoom: FakeGrid(count)}

    def _get_chunk_grid(self, zoom):
        return self.chunks[zoom]


class FakeCacher:
    def __init__(self, chunk_count=8):
        self.chunk_count = chunk_count
        self.opens = 0
        self.closes = 0
        self.tiles = {}

    def _resolve_maptype(self, row, col, maptype, zoom):
        return "BI" if maptype in {"Default", "Custom Map"} else maptype

    def _open_tile(self, row, col, maptype, terrain_zoom):
        self.opens += 1
        key = (row, col, maptype, terrain_zoom)
        return self.tiles.setdefault(
            key,
            FakeTile(
                row,
                col,
                maptype,
                terrain_zoom,
                terrain_zoom,
                self.chunk_count,
            ),
        )

    def _close_tile(self, row, col, maptype, terrain_zoom):
        self.closes += 1


class FakeGetter:
    def __init__(self, available=8, statuses=()):
        self.available = available
        self.statuses = list(statuses)
        self.submitted = []
        self.cancelled = []
        self.snapshot_calls = 0
        self.reprioritized = 0

    def prefetch_capacity_snapshot(self):
        self.snapshot_calls += 1
        return PrefetchCapacitySnapshot(
            queue_available=self.available,
            stage_available=self.available,
            deferred_available=self.available,
            broker_background_available=self.available,
        )

    def queue_depths(self):
        return {"live": 0, "prefetch": 0}

    def submit_prefetch(self, chunk, **kwargs):
        status = (
            self.statuses.pop(0)
            if self.statuses
            else PrefetchSubmitStatus.ACCEPTED
        )
        if status == PrefetchSubmitStatus.ACCEPTED:
            chunk.in_queue = True
            self.submitted.append(chunk)
        return status

    def submit(self, chunk, **kwargs):
        chunk.in_queue = True
        self.submitted.append(chunk)
        return True

    def reprioritize_queue(self):
        self.reprioritized += 1

    def cancel_prefetch_work(self, reason):
        for chunk in self.submitted:
            if not chunk.ready.is_set():
                chunk.cancel()
        return len(self.submitted)

    def cancel_chunks(self, chunks, reason):
        self.cancelled.extend(chunks)
        for chunk in chunks:
            chunk.cancel()
        return len(chunks)


def make_coordinator(*, count=8, available=8, burst=4, statuses=(), cap=16):
    cacher = FakeCacher(count)
    getter = FakeGetter(available, statuses)
    coordinator = PrefetchCoordinator(
        tile_cacher=cacher,
        chunk_getter=getter,
        scenery_id="test",
        admission_burst=burst,
        max_candidates=cap,
        max_tile_leases=4,
        max_materialized_chunks=burst,
        max_jpeg_bytes=64 * 1024 * 1024,
    )
    return coordinator, cacher, getter


def publish(coordinator, row=1, generation=1, **kwargs):
    key = coordinator.make_key(row, 2, 17, 17, "Default")
    coordinator.publish(
        key,
        source=PrefetchSource.VELOCITY,
        generation=generation,
        distance_meters=kwargs.get("distance_meters", 100),
        eta_seconds=kwargs.get("eta_seconds", 10),
        quality_class=kwargs.get("quality_class", 2),
    )
    return key


def test_indexed_queue_reprioritizes_without_counting_tombstones():
    work = IndexedPriorityQueue(maxsize=2)
    work.put("background", item_key="a", item_priority=100)
    work.put("other", item_key="b", item_priority=50)
    assert work.reprioritize("a", 0)
    assert work.qsize() == 2
    assert work.get_nowait() == "background"
    work.task_done()
    assert work.get_nowait() == "other"
    work.task_done()


def test_indexed_queue_head_is_what_get_returns_next():
    work = IndexedPriorityQueue()
    assert work.peek_head() is None
    assert work.head_priority() is None
    assert work.head_priority(default=-1) == -1
    work.put("late", item_key="a", item_priority=40)
    work.put("first", item_key="b", item_priority=13)
    work.put("tie", item_key="c", item_priority=13)
    assert work.peek_head() == "first"
    assert work.head_priority() == 13
    assert work.qsize() == 3  # a look, not a take
    # Re-keyed: the stale revision of "a" at 40 is skipped.
    assert work.reprioritize("a", 1)
    assert work.peek_head() == "late" and work.head_priority() == 1
    assert work.reprioritize("a", 50)
    assert work.peek_head() == "first"
    # Removed: its record is a tombstone the head skips.
    assert work.remove("b") == "first"
    assert work.peek_head() == "tie"  # ties go by arrival
    assert work.payload("a") == "late"
    assert work.payload("b") is None
    assert work.payload("b", default="gone") == "gone"
    order = []
    while not work.empty():
        head = work.peek_head()
        got = work.get_nowait()
        work.task_done()
        assert got == head
        order.append(got)
    assert order == ["tie", "late"]
    assert work.peek_head() is None


def test_indexed_queue_head_drops_stale_records_once():
    work = IndexedPriorityQueue()
    for n in range(10):
        work.put(n, item_key=n, item_priority=n)
    for n in range(9):
        work.remove(n)
    heap_before = len(work._heap)
    assert work.peek_head() == 9
    # The removed records above the head left the heap, once.
    assert len(work._heap) < heap_before
    assert work.tombstones >= 0
    assert work.peek_head() == 9 and work.head_priority() == 9


def test_candidates_coalesce_sources_and_reprioritize():
    coordinator, _, _ = make_coordinator()
    key = publish(coordinator, distance_meters=1000)
    assert not coordinator.publish(
        key,
        source=PrefetchSource.DSF,
        generation="dsf",
        distance_meters=50,
        quality_class=4,
    )
    candidate = coordinator._candidates[key]
    assert candidate.sources == {
        PrefetchSource.VELOCITY,
        PrefetchSource.DSF,
    }
    assert candidate.distance_meters == 1000
    assert candidate.source_rank == 1


def test_candidate_count_is_hard_bounded():
    coordinator, _, _ = make_coordinator(cap=3)
    for row in range(10):
        publish(coordinator, row=row, distance_meters=row)
    assert coordinator.snapshot()["candidates"] == 3


def test_replacing_generation_stales_absent_candidates():
    coordinator, _, _ = make_coordinator()
    old = publish(coordinator, row=1, generation=1)
    new = coordinator.make_key(2, 2, 17, 17, "BI")
    coordinator.replace_generation(
        PrefetchSource.VELOCITY,
        2,
        [{"key": new, "distance_meters": 10}],
    )
    assert old not in coordinator._candidates
    assert new in coordinator._candidates


def test_replacing_full_generation_frees_capacity_before_publish():
    coordinator, _, _ = make_coordinator(cap=1)
    old = publish(coordinator, row=1, generation=1)
    new = coordinator.make_key(2, 2, 17, 17, "BI")
    coordinator.replace_generation(
        PrefetchSource.VELOCITY,
        2,
        [{"key": new, "distance_meters": 10}],
    )
    assert old not in coordinator._candidates
    assert new in coordinator._candidates


def test_active_stale_candidate_does_not_block_replacement_capacity():
    coordinator, _, getter = make_coordinator(count=1, burst=1, cap=1)
    old = publish(coordinator, row=1, generation=1)
    retired = coordinator._candidates[old]
    coordinator._admit(retired)
    getter.cancel_chunks = lambda chunks, reason: 0
    new = coordinator.make_key(2, 2, 17, 17, "BI")

    coordinator.replace_generation(
        PrefetchSource.VELOCITY,
        2,
        [{"key": new, "distance_meters": 10}],
    )

    assert old not in coordinator._candidates
    assert retired.sequence in coordinator._retired
    assert new in coordinator._candidates


def test_no_capacity_does_not_open_or_materialize_tile():
    coordinator, cacher, _ = make_coordinator(available=0)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    result = coordinator._admit(candidate)
    assert result.reason == PrefetchBatchReason.NO_CAPACITY
    assert result.cursor.next_position == 0
    assert cacher.opens == 0


def test_lazy_admission_never_exceeds_scan_budget_or_uses_lower_zoom():
    coordinator, cacher, getter = make_coordinator(count=20, burst=4)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    result = coordinator._admit(candidate)
    tile = candidate.lease.tile
    assert result.scanned == 4
    assert result.submitted == 4
    assert tile.chunks[17].ranges == [(0, 4)]
    assert set(tile.chunks) == {17}
    assert len(getter.submitted) == 4
    assert cacher.closes == 0


def test_first_authoritative_no_capacity_preserves_cursor_and_drops_idle_lease():
    coordinator, cacher, _ = make_coordinator(
        count=8,
        statuses=(
            PrefetchSubmitStatus.ACCEPTED,
            PrefetchSubmitStatus.NO_CAPACITY,
        ),
    )
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    result = coordinator._admit(candidate)
    assert result.reason == PrefetchBatchReason.NO_CAPACITY
    assert result.cursor.next_position == 1
    assert result.scanned == 2
    assert candidate.lease is not None

    candidate.active_chunks.clear()
    coordinator._defer_candidate(candidate, result.reason)
    assert candidate.cursor.next_position == 0
    assert candidate.lease is None
    assert cacher.closes == 1


def test_exact_completion_queues_build_and_releases_lease():
    coordinator, cacher, getter = make_coordinator(count=2, burst=2)

    class Builder:
        def submit(self, tile, priority, completion_callback):
            completion_callback(True)
            return True

    coordinator.set_builder(Builder())
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    result = coordinator._admit(candidate)
    assert result.reason == PrefetchBatchReason.DOWNLOADING
    for chunk in getter.submitted:
        chunk.data = b"exact"
        chunk.in_queue = False
        chunk.ready.set()
    assert key not in coordinator._candidates
    assert cacher.closes == 1


def test_exact_completion_releases_when_predictive_builds_are_disabled():
    coordinator, cacher, getter = make_coordinator(count=1, burst=1)
    coordinator.set_builder(False)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    result = coordinator._admit(candidate)
    assert result.reason == PrefetchBatchReason.DOWNLOADING
    chunk = getter.submitted[0]
    chunk.data = b"exact"
    chunk.ready.set()
    assert key not in coordinator._candidates
    assert cacher.closes == 1


def test_coordinator_parks_fully_scanned_downloads_without_busy_spin():
    coordinator, _, getter = make_coordinator(count=2, burst=2)
    coordinator.start()
    try:
        publish(coordinator)
        deadline = time.monotonic() + 1.0
        while len(getter.submitted) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(getter.submitted) == 2
        calls_after_admission = getter.snapshot_calls
        time.sleep(0.1)
        assert getter.snapshot_calls == calls_after_admission
    finally:
        coordinator.stop()


def test_live_pressure_defers_distant_candidate_without_opening_tile():
    coordinator, cacher, getter = make_coordinator()
    key = publish(
        coordinator,
        quality_class=5,
        eta_seconds=300,
        distance_meters=100_000,
    )
    getter.prefetch_capacity_snapshot = lambda: PrefetchCapacitySnapshot(
        queue_available=8,
        stage_available=8,
        deferred_available=8,
        live_queued=1,
        broker_background_available=8,
    )
    result = coordinator._admit(coordinator._candidates[key])
    assert result.reason == PrefetchBatchReason.LIVE_PRESSURE
    assert cacher.opens == 0


def test_pressure_waiter_resumes_once_after_hysteresis():
    coordinator, _, getter = make_coordinator()
    key = publish(
        coordinator,
        eta_seconds=300,
        distance_meters=100_000,
        quality_class=5,
    )
    getter.prefetch_capacity_snapshot = lambda: PrefetchCapacitySnapshot(
        queue_available=8,
        stage_available=8,
        deferred_available=8,
        live_queued=1,
        broker_background_available=8,
    )
    candidate = coordinator._candidates[key]
    coordinator._queue.remove(key)
    result = coordinator._admit(candidate)
    coordinator._defer_candidate(candidate, result.reason)
    assert candidate.state == CandidateState.WAITING_FOR_LIVE_CLEAR
    assert coordinator._queue.qsize() == 0

    getter.prefetch_capacity_snapshot = lambda: PrefetchCapacitySnapshot(
        queue_available=8,
        stage_available=8,
        deferred_available=8,
        broker_background_available=8,
    )
    coordinator._resume_pressure_waiters()
    assert coordinator._queue.qsize() == 0
    coordinator._pressure.clear_since -= coordinator._pressure.minimum_pause
    coordinator._pressure.entered_at -= coordinator._pressure.minimum_pause
    coordinator._resume_pressure_waiters()

    assert coordinator._queue.qsize() == 1
    assert candidate.state == CandidateState.WAITING_FOR_CAPACITY


def test_live_promotion_transfers_tile_ownership_and_rekeys_chunks():
    coordinator, cacher, getter = make_coordinator(count=2, burst=2)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    coordinator._admit(candidate)
    tile = candidate.lease.tile

    assert coordinator.promote_tile(tile)

    assert key not in coordinator._candidates
    assert cacher.closes == 1
    assert getter.reprioritized == 1
    assert all(chunk.priority == 0 for chunk in getter.submitted)
    assert all(chunk.prefetch is False for chunk in getter.submitted)
    assert coordinator.is_known(key)
    assert not coordinator.publish(
        key,
        source=PrefetchSource.DSF,
        generation="while-live",
    )
    coordinator.release_live_tile(tile)
    assert not coordinator.is_known(key)
    assert coordinator.publish(
        key,
        source=PrefetchSource.DSF,
        generation="after-close",
    )


def test_live_promotion_resets_hole_backoff_and_retries_immediately():
    coordinator, cacher, getter = make_coordinator(count=1, burst=1)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    coordinator._admit(candidate)
    chunk = getter.submitted[0]
    chunk.in_queue = False
    chunk.data = b""
    chunk.ready.set()
    retry = candidate.missing_indices[0]
    assert retry.next_attempt_at > time.monotonic()

    tile = cacher.tiles[(1, 2, "BI", 17)]
    assert coordinator.promote_tile(tile)

    assert retry.next_attempt_at == 0.0
    assert getter.submitted[-1] is chunk
    assert chunk.prefetch is False
    assert chunk.priority == 0


def test_runtime_disabled_result_is_retryable_and_releases_idle_lease():
    coordinator, cacher, _ = make_coordinator(
        count=2,
        statuses=(PrefetchSubmitStatus.DISABLED,),
    )
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    result = coordinator._admit(candidate)
    assert result.reason == PrefetchBatchReason.DISABLED
    coordinator._defer_candidate(candidate, result.reason)
    assert candidate.state == CandidateState.WAITING_FOR_CAPACITY
    assert candidate.lease is None
    assert cacher.closes == 1


def test_stale_candidate_cannot_be_revived_by_defer():
    coordinator, _, _ = make_coordinator(available=0)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    candidate.state = CandidateState.STALE
    coordinator._queue.remove(key)
    coordinator._defer_candidate(
        candidate, PrefetchBatchReason.NO_CAPACITY
    )
    assert candidate.state == CandidateState.STALE
    assert coordinator._queue.qsize() == 0


def test_stale_generation_cancels_queued_chunks_and_releases_after_settlement():
    coordinator, cacher, getter = make_coordinator(count=2, burst=2)
    key = publish(coordinator, generation=1)
    candidate = coordinator._candidates[key]
    coordinator._admit(candidate)
    assert candidate.state == CandidateState.DOWNLOADING
    replacement = coordinator.make_key(9, 2, 17, 17, "BI")
    coordinator.replace_generation(
        PrefetchSource.VELOCITY,
        2,
        [{"key": replacement}],
    )
    assert getter.cancelled
    assert key not in coordinator._candidates
    assert cacher.closes == 1


def test_failed_candidate_retains_exact_progress_and_retries_only_hole():
    coordinator, cacher, getter = make_coordinator(count=2, burst=2)
    coordinator.set_builder(False)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    coordinator._admit(candidate)
    first, second = getter.submitted

    first.data = b""
    first.in_queue = False
    first.ready.set()
    assert candidate.state == CandidateState.PARTIAL_EXACT
    assert candidate.lease is not None
    assert cacher.closes == 0

    second.data = b"exact"
    second.in_queue = False
    second.ready.set()
    assert candidate.coverage == set()
    assert set(candidate.missing_indices) == {0}
    assert candidate.lease is None
    assert cacher.closes == 1
    candidate.missing_indices[0].next_attempt_at = 0.0
    candidate.next_attempt_at = 0.0

    coordinator._admit(candidate)

    assert [chunk.chunk_id for chunk in getter.submitted] == [
        "chunk-0",
        "chunk-1",
        "chunk-0",
    ]
    first.data = b"exact-retry"
    first.in_queue = False
    first.ready.set()
    coordinator._queue.remove(key)
    result = coordinator._admit(candidate)
    assert result.reason == PrefetchBatchReason.TARGET_COMPLETE
    assert key not in coordinator._candidates
    assert cacher.closes == 2


def test_chunk_order_prefers_projected_corridor_without_duplicates():
    order = ChunkOrder.for_corridor(
        4,
        4,
        start=(-1.0, 1.5),
        end=(5.0, 1.5),
        revision=2,
    )
    assert order.revision == 2
    assert len(order.indices) == len(set(order.indices)) == 16
    assert all(index // 4 in {1, 2} for index in order.indices[:4])


def test_quality_deadline_policy_distinguishes_modes():
    class Budget:
        remaining = 20.0

    assert QualityDeadlinePolicy.wait_seconds(
        "responsive", Budget(), 2.0, 5.0, 60.0, True
    ) == 2.0
    assert QualityDeadlinePolicy.wait_seconds(
        "prefer_target", Budget(), 2.0, 5.0, 60.0, True
    ) == 7.0
    assert QualityDeadlinePolicy.wait_seconds(
        "strict_target", Budget(), 2.0, 5.0, 60.0, True
    ) == 20.0


def test_strict_row_wait_survives_spent_tile_budget():
    class Spent:
        remaining = 0.0

    class Large:
        remaining = 500.0

    # Earlier rows spent the tile budget; this row still waits for exact data.
    assert QualityDeadlinePolicy.wait_seconds(
        "strict_target", Spent(), 2.0, 5.0, 60.0, True
    ) == 7.0
    assert QualityDeadlinePolicy.wait_seconds(
        "strict_target", Large(), 2.0, 5.0, 60.0, True
    ) == 60.0
    # Lower mipmaps keep the responsive bound.
    assert QualityDeadlinePolicy.wait_seconds(
        "strict_target", Spent(), 2.0, 5.0, 60.0, False
    ) == 0.0


def test_permanent_hole_parks_after_bounded_attempts():
    coordinator, _, _ = make_coordinator(count=2, burst=2)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    candidate.cursor = candidate.cursor.__class__(
        candidate.cursor.ordering_revision,
        2,
        candidate.cursor.target_zoom,
    )
    candidate.exact_coverage.add(1)
    chunk = FakeChunk(0)
    chunk.permanent_failure = True
    chunk.failure_reason = "404"
    with coordinator._lock:
        for _ in range(3):
            coordinator._record_failure_locked(candidate, 0, chunk)

    result = coordinator._settle_scanned_candidate(candidate, 2)

    assert result.reason == PrefetchBatchReason.NO_USEFUL_WORK
    assert candidate.missing_indices[0].terminal is True
    assert candidate.next_attempt_at == 0.0
    assert candidate.state == CandidateState.FAILED
    assert key not in coordinator._candidates


def test_permanent_retry_attempts_survive_active_admission():
    coordinator, _, getter = make_coordinator(count=1, burst=1)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    coordinator._admit(candidate)
    chunk = getter.submitted[-1]

    for attempt in range(1, 4):
        chunk.in_queue = False
        chunk.permanent_failure = True
        chunk.failure_reason = "404"
        chunk.data = b""
        chunk.ready.set()
        if attempt == 3:
            break
        assert candidate.missing_indices[0].attempts == attempt
        candidate.missing_indices[0].next_attempt_at = 0.0
        candidate.next_attempt_at = 0.0
        coordinator._admit(candidate)
        chunk = getter.submitted[-1]

    assert candidate.state == CandidateState.FAILED
    assert key not in coordinator._candidates


def test_reordering_resets_cursor_but_preserves_exact_coverage():
    coordinator, _, _ = make_coordinator(count=4, burst=2)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    candidate.cursor = candidate.cursor.__class__(1, 3, 17)
    candidate.exact_coverage = {0, 1}

    coordinator.publish(
        key,
        source=PrefetchSource.VELOCITY,
        generation=2,
        eta_seconds=5,
        distance_meters=10,
        quality_class=1,
        path_start=(0.0, 0.0),
        path_end=(1.0, 1.0),
    )

    assert candidate.cursor.next_position == 0
    assert candidate.exact_coverage == {0, 1}


def test_reordering_never_resubmits_terminal_hole():
    coordinator, _, getter = make_coordinator(count=2, burst=2)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    candidate.missing_indices[0] = RetryState(
        attempts=3,
        last_error_class="404",
        terminal=True,
    )
    candidate.cursor = candidate.cursor.__class__(1, 2, 17)

    coordinator.publish(
        key,
        source=PrefetchSource.VELOCITY,
        generation=2,
        eta_seconds=5,
        path_start=(0.0, 0.0),
        path_end=(1.0, 1.0),
    )
    coordinator._admit(candidate)

    assert all(chunk.chunk_id != "chunk-0" for chunk in getter.submitted)


def test_persisted_exact_row_skips_network_admission():
    coordinator, cacher, getter = make_coordinator(count=4, burst=4)
    coordinator.set_builder(False)
    key = publish(coordinator)
    tile = FakeTile(1, 2, "BI", 17, 17, count=4)
    tile._persisted_exact_rows = {0}
    tile.restore_partial_dds_cache = lambda: True
    cacher.tiles[(1, 2, "BI", 17)] = tile

    result = coordinator._admit(coordinator._candidates[key])

    assert result.reason == PrefetchBatchReason.TARGET_COMPLETE
    assert getter.submitted == []
    assert key not in coordinator._candidates


def test_target_already_in_dds_cache_completes_without_opening_tile():
    coordinator, cacher, getter = make_coordinator(count=8, burst=4)
    asked = []

    def prefetch_target_cached(row, col, maptype, terrain_zoom, target_zoom):
        asked.append((row, col, maptype, terrain_zoom, target_zoom))
        return True

    cacher.prefetch_target_cached = prefetch_target_cached
    key = publish(coordinator)

    result = coordinator._admit(coordinator._candidates[key])

    assert result.reason == PrefetchBatchReason.TARGET_COMPLETE
    assert result.complete
    assert asked == [(1, 2, "BI", 17, 17)]
    assert cacher.opens == 0
    assert getter.submitted == []
    assert key not in coordinator._candidates
    assert not coordinator._retired
    # Finished: the sources publishing it again do not bring it back.
    assert publish(coordinator) == key
    assert key not in coordinator._candidates


def test_dds_cache_check_failure_falls_back_to_normal_admission():
    coordinator, cacher, getter = make_coordinator(count=8, burst=4)

    def prefetch_target_cached(*args):
        raise OSError("cache unreadable")

    cacher.prefetch_target_cached = prefetch_target_cached
    key = publish(coordinator)

    result = coordinator._admit(coordinator._candidates[key])

    assert result.reason == PrefetchBatchReason.PROGRESSED
    assert cacher.opens == 1
    assert len(getter.submitted) == 4


def _disk_cached_tile(cacher, count=8, row_width=2):
    """A tile whose chunks are all on disk: twice the coordinator's budget."""
    tile = FakeTile(1, 2, "BI", 17, 17, count=count)
    tile.chunks[17] = FakeGrid(count, cached=range(count))
    tile.chunks[17].width = row_width
    tile.chunks[17].height = count // row_width
    tile._persisted_exact_rows = set()
    tile.restore_partial_dds_cache = lambda: bool(tile._persisted_exact_rows)
    cacher.tiles[(1, 2, "BI", 17)] = tile
    return tile


def _run_pass(coordinator, candidate):
    """One pass: scan until the chunk budget is spent, then lose the lease."""
    scanned = 0
    while True:
        result = coordinator._admit(candidate)
        scanned += result.scanned
        if result.reason != PrefetchBatchReason.PROGRESSED:
            break
    if result.reason == PrefetchBatchReason.NO_CAPACITY:
        coordinator._defer_candidate(candidate, result.reason)
    return result, scanned


def test_passes_that_save_no_rows_back_off_instead_of_looping():
    """Six 8192 px tiles were reread from disk ~790 times each in a flight.

    Their chunks were all cached, more of them than one pass may hold, and
    no row the passes built reached the DDS cache, so every pass started
    again from nothing a few seconds later, for good.
    """
    coordinator, cacher, _ = make_coordinator(count=8, burst=4)
    coordinator.set_builder(False)
    _disk_cached_tile(cacher)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]

    waits = []
    for _ in range(5):
        result, scanned = _run_pass(coordinator, candidate)
        assert result.reason == PrefetchBatchReason.NO_CAPACITY
        assert scanned == 4
        assert candidate.lease is None
        assert not candidate.exact_coverage
        waits.append(candidate.next_attempt_at - time.monotonic())

    # The first two passes retry as before (a pass's rows may still be on
    # their way to the cache); after that the candidate is held back.
    assert max(waits[:2]) < 6.5
    assert waits[2] >= 15.0 * 0.8 - 1.0
    assert waits[3] >= 60.0 * 0.8 - 1.0
    assert waits[4] >= 240.0 * 0.8 - 1.0
    assert candidate.fruitless_passes == 4
    assert not candidate.terminal


def test_fruitless_backoff_is_capped():
    delays = [PrefetchCoordinator._fruitless_delay(n) for n in range(12)]
    assert delays[:6] == [0.0, 0.0, 15.0, 60.0, 240.0, 600.0]
    assert max(delays) == 600.0


def test_passes_that_save_rows_keep_their_pace_and_finish():
    coordinator, cacher, _ = make_coordinator(count=8, burst=4)
    coordinator.set_builder(False)
    tile = _disk_cached_tile(cacher)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]

    # The first pass covers two rows of two chunks; they are saved before
    # the next one starts, which then only has the other two rows to do.
    result, scanned = _run_pass(coordinator, candidate)
    assert result.reason == PrefetchBatchReason.NO_CAPACITY
    assert scanned == 4
    assert tile.chunks[17].ranges == [(0, 4)]
    tile._persisted_exact_rows.update({0, 1})
    assert candidate.next_attempt_at - time.monotonic() < 6.5

    result, _ = _run_pass(coordinator, candidate)

    assert candidate.fruitless_passes == 0
    assert tile.chunks[17].ranges == [(0, 4), (4, 8)]
    assert result.reason == PrefetchBatchReason.TARGET_COMPLETE
    assert key not in coordinator._candidates


def test_saved_rows_reset_the_fruitless_count():
    coordinator, cacher, _ = make_coordinator(count=8, burst=4)
    coordinator.set_builder(False)
    tile = _disk_cached_tile(cacher)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]

    for _ in range(3):
        _run_pass(coordinator, candidate)
    assert candidate.fruitless_passes == 2

    tile._persisted_exact_rows.add(0)
    _run_pass(coordinator, candidate)

    assert candidate.fruitless_passes == 0
    assert candidate.next_attempt_at - time.monotonic() < 6.5


def test_generation_change_cannot_revive_candidate_during_admission():
    coordinator, cacher, getter = make_coordinator(count=2, burst=2)
    key = publish(coordinator, generation=1)
    candidate = coordinator._candidates[key]
    tile = cacher._open_tile(1, 2, "BI", 17)
    grid = tile.chunks[17]
    started = threading.Event()
    release = threading.Event()
    original_ensure_range = grid.ensure_range

    def blocking_ensure_range(start, end):
        started.set()
        assert release.wait(1.0)
        return original_ensure_range(start, end)

    grid.ensure_range = blocking_ensure_range
    result = {}
    thread = threading.Thread(
        target=lambda: result.setdefault(
            "value", coordinator._admit(candidate)
        )
    )
    thread.start()
    assert started.wait(1.0)

    replacement = coordinator.make_key(9, 2, 17, 17, "BI")
    coordinator.replace_generation(
        PrefetchSource.VELOCITY,
        2,
        [{"key": replacement}],
    )
    release.set()
    thread.join(1.0)

    assert not thread.is_alive()
    assert result["value"].reason == PrefetchBatchReason.STALE
    assert key not in coordinator._candidates
    assert getter.submitted == []
    assert cacher.closes == 1


def test_new_generation_replaces_terminal_candidate_with_active_work():
    coordinator, _, getter = make_coordinator(count=1, burst=1)
    key = publish(coordinator, generation=1)
    retired = coordinator._candidates[key]
    coordinator._admit(retired)
    retired.state = CandidateState.STALE
    coordinator._queue.remove(key)

    assert coordinator.publish(
        key,
        source=PrefetchSource.VELOCITY,
        generation=2,
    )
    replacement = coordinator._candidates[key]
    assert replacement is not retired
    assert replacement.state == CandidateState.DISCOVERED

    chunk = getter.submitted[0]
    chunk.data = b"exact"
    chunk.ready.set()
    assert coordinator._candidates[key] is replacement


def test_generation_index_is_removed_with_completed_candidate():
    coordinator, _, _ = make_coordinator()
    key = coordinator.make_key(1, 2, 17, 17, "BI")
    coordinator.publish(
        key,
        source=PrefetchSource.DSF,
        generation="dsf-path",
    )
    candidate = coordinator._candidates[key]
    coordinator._finish_candidate(candidate, CandidateState.COMPLETE)
    assert coordinator._generation_keys == {}


def test_already_ready_submission_race_records_exact_coverage():
    coordinator, _, getter = make_coordinator(count=1, burst=1)

    def become_ready(chunk, **kwargs):
        chunk.data = b"exact"
        chunk.ready.set()
        return PrefetchSubmitStatus.ALREADY_READY

    getter.submit_prefetch = become_ready
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    result = coordinator._admit(candidate)
    assert result.reason == PrefetchBatchReason.TARGET_COMPLETE
    assert candidate.coverage == {0}
    assert candidate.state == CandidateState.TARGET_READY


def test_builder_exception_clears_pending_ownership():
    coordinator, cacher, _ = make_coordinator()
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    assert coordinator._ensure_lease(candidate) is not None

    class BrokenBuilder:
        @staticmethod
        def submit(*args, **kwargs):
            raise RuntimeError("broken")

    coordinator.set_builder(BrokenBuilder())
    coordinator._queue_build(candidate)
    assert candidate.build_pending is False
    assert key not in coordinator._candidates
    assert cacher.closes == 1


# Performance plan, item 7: a pass keeps its lease while its row builds run.


def _deferred_pass_with_rows(rows_in_flight):
    coordinator, cacher, _ = make_coordinator(
        count=8,
        statuses=(
            PrefetchSubmitStatus.ACCEPTED,
            PrefetchSubmitStatus.NO_CAPACITY,
        ),
    )
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    result = coordinator._admit(candidate)
    assert result.reason == PrefetchBatchReason.NO_CAPACITY
    candidate.active_chunks.clear()
    tile = candidate.lease.tile
    tile.exact_rows_in_flight = lambda: rows_in_flight[0]
    return coordinator, cacher, candidate, result


def test_deferred_pass_keeps_lease_while_rows_build_then_drops_it():
    rows = [2]
    coordinator, cacher, candidate, result = _deferred_pass_with_rows(rows)
    coordinator._defer_candidate(candidate, result.reason)
    assert candidate.lease is not None
    assert cacher.closes == 0

    rows[0] = 0  # the rows were saved
    coordinator._defer_candidate(candidate, result.reason)
    assert candidate.lease is None
    assert cacher.closes == 1
    assert candidate.rows_hold_started_at == 0.0


def test_row_stuck_in_flight_loses_the_lease_at_the_deadline(monkeypatch):
    import prefetch

    rows = [1]
    coordinator, cacher, candidate, result = _deferred_pass_with_rows(rows)
    now = [1000.0]
    monkeypatch.setattr(prefetch.time, "monotonic", lambda: now[0])
    coordinator._defer_candidate(candidate, result.reason)
    assert candidate.lease is not None
    now[0] += prefetch._ROW_BUILD_HOLD_SECONDS + 0.1
    coordinator._defer_candidate(candidate, result.reason)
    assert candidate.lease is None
    assert cacher.closes == 1


def _mark_built(tile, *, healing=False):
    from types import SimpleNamespace

    tile.dds = SimpleNamespace(mipmap_list=[SimpleNamespace(retrieved=True)])
    tile._dds_needs_healing = healing
    tile._dds_missing_indices = [3] if healing else []
    tile._dds_fallback_indices = []


class ClosingGrid(FakeGrid):
    """Grid the tile closes while admission is materializing it."""

    def __init__(self, count, on_close):
        super().__init__(count)
        self.closed = False
        self.on_close = on_close

    def ensure_range(self, start, end):
        chunks = super().ensure_range(start, end)
        self.closed = True
        self.on_close()
        return chunks


def test_grid_closed_by_finished_build_completes_without_submitting():
    coordinator, cacher, getter = make_coordinator(count=8, burst=4)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    tile = cacher._open_tile(1, 2, "BI", 17)
    tile.chunks[17] = ClosingGrid(8, on_close=lambda: _mark_built(tile))
    metrics = {}
    coordinator._metric_cb = lambda name, value: metrics.__setitem__(
        name, metrics.get(name, 0) + value
    )

    result = coordinator._admit(candidate)

    assert result.reason == PrefetchBatchReason.TARGET_COMPLETE
    assert candidate.state == CandidateState.COMPLETE
    assert getter.submitted == []
    assert metrics["prefetch_grid_closed_during_admission"] == 1
    assert metrics["prefetch_candidates_already_built"] == 1
    assert coordinator.is_known(key)


def test_grid_closed_without_finished_build_requeues_candidate():
    coordinator, cacher, getter = make_coordinator(count=8, burst=4)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    tile = cacher._open_tile(1, 2, "BI", 17)
    fresh = FakeGrid(8)

    def replace_grid():
        tile.chunks[17] = fresh

    tile.chunks[17] = ClosingGrid(8, on_close=replace_grid)

    result = coordinator._admit(candidate)

    assert result.reason == PrefetchBatchReason.STALE
    assert not candidate.terminal
    assert getter.submitted == []
    assert coordinator._next_ready_candidate() is candidate

    result = coordinator._admit(candidate)

    assert result.submitted == 4
    assert fresh.ranges == [(0, 4)]


def test_already_built_tile_is_completed_without_materializing():
    coordinator, cacher, getter = make_coordinator(count=8, burst=4)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    tile = cacher._open_tile(1, 2, "BI", 17)
    _mark_built(tile)

    result = coordinator._admit(candidate)

    assert result.reason == PrefetchBatchReason.TARGET_COMPLETE
    assert candidate.state == CandidateState.COMPLETE
    assert tile.chunks[17].ranges == []
    assert getter.submitted == []


def test_built_tile_that_needs_healing_is_still_prefetched():
    coordinator, cacher, getter = make_coordinator(count=8, burst=4)
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    tile = cacher._open_tile(1, 2, "BI", 17)
    _mark_built(tile, healing=True)

    result = coordinator._admit(candidate)

    assert result.submitted == 4
    assert not candidate.terminal


# ------------------------------------------- fewer downloads (gap plan, item 10)


def _with_metrics(count=8):
    cacher = FakeCacher(count)
    getter = FakeGetter(8)
    metrics = {}

    def metric(name, value=1):
        metrics[name] = metrics.get(name, 0) + value

    coordinator = PrefetchCoordinator(
        tile_cacher=cacher,
        chunk_getter=getter,
        scenery_id="test",
        admission_burst=4,
        max_candidates=16,
        max_tile_leases=4,
        max_materialized_chunks=4,
        max_jpeg_bytes=64 * 1024 * 1024,
        metric=metric,
    )
    return coordinator, cacher, getter, metrics


def _leave_the_corridor_part_fetched(coordinator):
    key = publish(coordinator, generation=1)
    candidate = coordinator._candidates[key]
    coordinator._admit(candidate)
    candidate.exact_coverage.add(0)
    coordinator.replace_generation(
        PrefetchSource.VELOCITY,
        2,
        [{"key": coordinator.make_key(9, 2, 17, 17, "BI")}],
    )
    return key, candidate


def test_leaving_the_corridor_part_fetched_keeps_fetching_by_default(monkeypatch):
    monkeypatch.delenv("AO_CORRIDOR_DROP_REST", raising=False)
    coordinator, _, getter, metrics = _with_metrics()
    key, candidate = _leave_the_corridor_part_fetched(coordinator)
    assert coordinator._candidates.get(key) is candidate
    assert candidate.state == CandidateState.PARTIAL_EXACT
    assert candidate.sources == {PrefetchSource.PARTIAL_CACHE_PROMOTION}
    assert metrics["prefetch_candidates_retained_exact_progress"] == 1
    assert not getter.cancelled
    assert "prefetch_candidates_dropped_with_progress" not in metrics


def test_with_the_drop_on_a_candidate_leaving_part_fetched_fetches_no_more(monkeypatch):
    monkeypatch.setenv("AO_CORRIDOR_DROP_REST", "1")
    coordinator, _, getter, metrics = _with_metrics()
    key, candidate = _leave_the_corridor_part_fetched(coordinator)
    assert key not in coordinator._candidates
    assert candidate.state == CandidateState.STALE
    # Its queued images go; the one fetched stays where it is.
    assert len(getter.cancelled) == 4
    assert metrics["prefetch_candidates_dropped_with_progress"] == 1
    assert metrics["prefetch_dropped_rest_images"] == 7
    assert "prefetch_candidates_retained_exact_progress" not in metrics


def test_a_candidate_leaving_with_nothing_fetched_goes_either_way(monkeypatch):
    monkeypatch.setenv("AO_CORRIDOR_DROP_REST", "1")
    coordinator, _, _, metrics = _with_metrics()
    key = publish(coordinator, generation=1)
    coordinator.replace_generation(
        PrefetchSource.VELOCITY, 2, [{"key": coordinator.make_key(9, 2, 17, 17, "BI")}]
    )
    assert key not in coordinator._candidates
    assert "prefetch_candidates_dropped_with_progress" not in metrics
    assert metrics["prefetch_candidates_stale"] == 1


def test_a_dropped_texture_x_plane_reads_later_is_counted_once(monkeypatch):
    monkeypatch.setenv("AO_CORRIDOR_DROP_REST", "1")
    coordinator, _, _, metrics = _with_metrics()
    _key, candidate = _leave_the_corridor_part_fetched(coordinator)
    tile = candidate.lease.tile if candidate.lease is not None else FakeTile(1, 2, "BI", 17, 17)
    assert coordinator.promote_tile(tile) is False
    assert metrics["prefetch_dropped_then_opened"] == 1
    coordinator.promote_tile(tile)
    assert metrics["prefetch_dropped_then_opened"] == 1


def test_a_retained_texture_x_plane_reads_later_is_counted(monkeypatch):
    monkeypatch.delenv("AO_CORRIDOR_DROP_REST", raising=False)
    coordinator, _, _, metrics = _with_metrics()
    _key, candidate = _leave_the_corridor_part_fetched(coordinator)
    assert coordinator.promote_tile(candidate.lease.tile) is True
    assert metrics["prefetch_retained_then_read"] == 1
    assert "prefetch_dropped_then_opened" not in metrics


def test_downloads_level0_of_answers_for_a_leased_tile_only():
    coordinator, _, _ = make_coordinator()
    key = publish(coordinator)
    candidate = coordinator._candidates[key]
    assert not coordinator.downloads_level0_of(FakeTile(1, 2, "BI", 17, 17))
    coordinator._admit(candidate)
    tile = candidate.lease.tile
    assert coordinator.downloads_level0_of(tile)
    # Another zoom of the texture is another level 0.
    assert not coordinator.downloads_level0_of(
        type("Other", (), {"id": tile.id, "max_zoom": 18})()
    )
    coordinator._finish_candidate(candidate, CandidateState.COMPLETE)
    assert not coordinator.downloads_level0_of(tile)


def test_whole_grid_has_one_bounded_reservation_and_one_build():
    coordinator, _, getter = make_coordinator(count=8, burst=4)
    coordinator.whole_tile_chunks = 8
    rows, built = [], []

    class Builder:
        def submit(self, tile, priority, completion_callback, exact_target):
            assert exact_target
            built.append(tile.id)
            completion_callback(True)
            return True

    coordinator.set_builder(Builder())
    one, two = (coordinator._candidates[publish(coordinator, row=row)] for row in (1, 2))
    assert coordinator._admit(one).submitted == 4
    assert coordinator._whole_candidate is one
    one.lease.tile.schedule_exact_prefetch_row = rows.append
    assert coordinator._admit(two).submitted == 4
    assert coordinator._chunk_room(two) == 0
    assert coordinator._chunk_room(one) == 4
    assert coordinator._admit(one).reason == PrefetchBatchReason.DOWNLOADING
    assert len(getter.submitted) == 12
    assert len(one.lease.chunks) == 8
    assert coordinator._materialized_chunks == 12
    for chunk in list(one.lease.chunks.values()):
        chunk.in_queue = False
        chunk.data = b"jpeg"
        chunk.ready.set()
    assert len(built) == 1 and not rows
    assert coordinator._whole_candidate is None
    assert coordinator._materialized_chunks == 4
    coordinator.stop(timeout=0)


def test_whole_pass_stays_within_the_byte_budget_and_releases_on_drop():
    coordinator, _, _ = make_coordinator(count=8, burst=4)
    coordinator.whole_tile_chunks = 8
    coordinator.max_jpeg_bytes = 2 * 256 * 1024
    coordinator.set_builder(object())
    one = coordinator._candidates[publish(coordinator)]
    assert coordinator._admit(one).submitted == 2
    assert coordinator._whole_candidate is one
    coordinator.replace_generation(PrefetchSource.VELOCITY, 2, [])
    assert coordinator._whole_candidate is None
    assert coordinator._materialized_chunks == 0


def test_no_reservation_without_an_exact_builder():
    coordinator, _, _ = make_coordinator(count=8, burst=4)
    coordinator.whole_tile_chunks = 8
    coordinator.set_builder(False)
    one = coordinator._candidates[publish(coordinator)]
    coordinator._admit(one)
    assert not coordinator.whole_tile_enabled and coordinator._whole_candidate is None
    assert coordinator._chunk_room(one) == 0
