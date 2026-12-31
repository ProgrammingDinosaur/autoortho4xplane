"""Level rows built ahead of X-Plane's reads (OrthoStreamXP gap plan,
second round, item 3): the row scheduler, the reads it serves, the trimmed
row range, the one-row read-ahead's fixed traps, the row build timers, the
row scheduler's OpenMP teams and the Windows timer settings.
"""

import collections
import threading
import time
import types

import pytest

from autoortho import getortho


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def counts(monkeypatch):
    seen = collections.Counter()
    lock = threading.Lock()

    def bump(key, n=1):
        with lock:
            seen[key] += n

    def bump_many(values):
        with lock:
            for key, n in values.items():
                seen[key] += n

    monkeypatch.setattr(getortho, "bump", bump)
    monkeypatch.setattr(getortho, "bump_many", bump_many)
    # Fresh local sums: getortho.flush_local_counters() hands them over.
    monkeypatch.setattr(getortho, "_row_build_counters", getortho._LocalCounters())
    monkeypatch.setattr(getortho, "_gil_probe_counters", getortho._LocalCounters())
    return seen


@pytest.fixture
def native_present(monkeypatch):
    monkeypatch.setattr(
        getortho,
        "_get_native_dds",
        lambda: types.SimpleNamespace(build_partial_mipmap=object()),
    )


@pytest.fixture
def scheduler(native_present):
    getortho.clear_shutdown_request()
    instance = getortho.RowAheadScheduler(workers=3)
    yield instance
    instance.stop()


def _until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class FakeChunk:
    def __init__(self, row, col):
        self.row = row
        self.col = col
        self.ready = getortho._ChunkReadyEvent()
        self.permanent_failure = False
        self.in_queue = False
        self.in_flight = False
        self.data = None


class FakeGrid:
    def __init__(self, zoom, width, height):
        self.zoom = zoom
        self.width = width
        self.height = height
        self.closed = False
        self.chunks = {
            (row, col): FakeChunk(row, col)
            for row in range(height)
            for col in range(width)
        }

    def ensure_rows(self, start, end):
        end = min(self.height - 1, end)
        return [
            self.chunks[(row, col)]
            for row in range(start, end + 1)
            for col in range(self.width)
        ]

    def settle_row(self, row):
        for col in range(self.width):
            chunk = self.chunks[(row, col)]
            chunk.data = b"jpeg"
            chunk.ready.set()


class FakeTile:
    """What the scheduler uses of a Tile."""

    def __init__(self, rows=8, width=2, auto_settle=True, build_seconds=0.005):
        self.id = f"fake-{id(self)}"
        self.max_zoom = 16
        self.refs = 1
        self._closed = False
        self._lock = threading.RLock()
        self._read_ahead_zooms = set()
        self._row_ahead_jobs = {}
        self.dds = types.SimpleNamespace(mipmap_list=[
            types.SimpleNamespace(retrieved=False, length=rows * 100),
            types.SimpleNamespace(retrieved=False, length=100),
        ])
        self.coordinator = getortho.MipmapBuildCoordinator(rows)
        self.grid = FakeGrid(16, width, rows)
        self.auto_settle = auto_settle
        self.build_seconds = build_seconds
        self.started = []
        self.built = []
        self.requested = []
        self.queued_rest = []
        self.active = 0
        self.peak = 0
        self.gate = None
        self.queue_error = False
        self.guard = threading.Lock()

    def _get_mipmap_build_coordinator(self, mipmap):
        return self.coordinator

    def _get_chunk_grid(self, zoom):
        return self.grid

    def _request_row_images(self, chunks, priority, purpose="read_ahead"):
        rows = sorted({chunk.row for chunk in chunks})
        with self.guard:
            self.requested.append((rows, priority))
        if self.auto_settle:
            for row in rows:
                self.grid.settle_row(row)
        return len(chunks)

    def _queue_level_rows(self, grid, first_row, priority=getortho.PRIORITY_READ_AHEAD):
        with self.guard:
            self.queued_rest.append((first_row, priority))
        if self.queue_error:
            raise RuntimeError("queue failed")
        return 0

    def _level_unit_chunks(self, job):
        # A coarser level's images: row 0 of the fake grid stands for them.
        return self.grid.ensure_rows(0, 0)

    def _build_level_unit(self, job, row):
        with self.guard:
            self.started.append((job.mipmap, row))
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.gate is not None:
                self.gate.wait(5.0)
            time.sleep(self.build_seconds)
            if job.mipmap == 0:
                _action, revision = self.coordinator.begin_partial(
                    row, row, time.monotonic() + 1.0
                )
                self.coordinator.finish_partial(row, row, revision, True)
            with self.guard:
                self.built.append((job.mipmap, row))
            return "built"
        finally:
            with self.guard:
                self.active -= 1


def _built_rows(tile):
    with tile.guard:
        return [row for mipmap, row in tile.built if mipmap == 0]


# ---------------------------------------------------------------------------
# Read sequences and trimmed row ranges
# ---------------------------------------------------------------------------

def test_overlapping_reads_count_as_a_sequence():
    now = time.monotonic()
    # X-Plane's 1 MB reads overlap one row: rows 0-1, then 1-2.
    state = {"start": 0, "end": 1, "direction": 0, "sequential": 1, "timestamp": now}
    assert getortho._read_sequence_step(state, 1, 2, now) == (1, 2)
    state.update(start=1, end=2, direction=1, sequential=2)
    assert getortho._read_sequence_step(state, 2, 3, now) == (1, 3)
    # The row after the end still counts.
    assert getortho._read_sequence_step(state, 3, 3, now) == (1, 3)
    # A piece inside the last read keeps the count.
    assert getortho._read_sequence_step(state, 2, 2, now) == (1, 2)
    # Backward, a jump, a stale state, none.
    assert getortho._read_sequence_step(state, 0, 1, now) == (-1, 2)
    assert getortho._read_sequence_step(state, 6, 7, now) == (0, 1)
    assert getortho._read_sequence_step(state, 2, 3, now + 3.0) == (0, 1)
    assert getortho._read_sequence_step(None, 2, 3, now) == (0, 1)


def test_uncovered_span_drops_built_rows_at_either_end():
    coordinator = getortho.MipmapBuildCoordinator(8)
    coordinator.restore_coverage([1, 2, 5])
    assert coordinator.uncovered_span(1, 3) == (3, 3)
    assert coordinator.uncovered_span(0, 2) == (0, 0)
    assert coordinator.uncovered_span(1, 2) is None
    # A built row inside the range stays: the range is one build.
    assert coordinator.uncovered_span(4, 6) == (4, 6)
    assert coordinator.covered_snapshot() == frozenset({1, 2, 5})


# ---------------------------------------------------------------------------
# The scheduler
# ---------------------------------------------------------------------------

def test_level_job_builds_every_row_in_order_with_bounded_depth(scheduler, counts):
    tile = FakeTile(rows=12, build_seconds=0.02)
    job = scheduler.start(tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, depth=2)
    assert job is not None
    assert job.wait(10.0)
    assert job.end_reason == "finished"
    assert job.result() == {"built": 12}
    assert sorted(_built_rows(tile)) == list(range(12))
    # Dispatched in read order, never more than ``depth`` at once.
    assert [row for _m, row in tile.started] == list(range(12))
    assert tile.peak <= 2
    assert tile._row_ahead_jobs == {}
    assert scheduler.active_jobs() == 0
    # The rest of the level was queued once, behind the window.
    assert len(tile.queued_rest) == 1
    assert tile.queued_rest[0][1] == getortho.PRIORITY_READ_AHEAD
    assert counts["row_ahead_jobs_started"] == 1
    assert counts["row_ahead_jobs_started_level"] == 1
    assert counts["row_ahead_rows_scheduled"] == 12
    assert counts["row_ahead_rows_built"] == 12
    assert counts["row_ahead_jobs_finished"] == 1
    assert 16 in tile._read_ahead_zooms
    assert counts["row_ahead_rest_left_to_reads"] == 0


@pytest.fixture
def idle_scheduler(native_present):
    """A scheduler whose threads never start: jobs stay as they are."""
    getortho.clear_shutdown_request()
    instance = getortho.RowAheadScheduler(workers=1)
    instance._ensure_workers_locked = lambda: None
    yield instance
    instance.stop()


@pytest.mark.parametrize("how", ["cancel", "timeout"])
def test_job_ending_before_its_first_request_leaves_the_rest_to_the_reads(
    idle_scheduler, counts, how
):
    tile = FakeTile(rows=6)
    job = idle_scheduler.start(
        tile, 0, priority=1, timeout_seconds=0.01 if how == "timeout" else None,
    )
    assert 16 in tile._read_ahead_zooms  # the reads leave the rest to the job
    if how == "cancel":
        job.cancel()
    else:
        time.sleep(0.05)
        with idle_scheduler._cond:
            assert idle_scheduler._pick_locked(time.monotonic(), counts) is None
    assert job.wait(1.0)
    assert tile.requested == [] and tile.queued_rest == []
    # The job never queued it: the next read does (_read_ahead_level).
    assert 16 not in tile._read_ahead_zooms
    assert counts["row_ahead_rest_left_to_reads"] == 1


def test_job_whose_rest_queue_failed_leaves_it_to_the_reads(scheduler, counts):
    tile = FakeTile(rows=6)
    tile.queue_error = True
    job = scheduler.start(tile, 0, priority=1)
    assert job.wait(5.0)
    assert tile.queued_rest  # tried
    assert 16 not in tile._read_ahead_zooms
    assert counts["row_ahead_request_errors"] == 1


def test_mark_of_the_reads_is_never_taken_back(idle_scheduler):
    tile = FakeTile(rows=6)
    tile._read_ahead_zooms.add(16)  # a read queued the rest already
    job = idle_scheduler.start(tile, 0, priority=1)
    job.cancel()
    assert job.wait(1.0)
    assert 16 in tile._read_ahead_zooms


def test_rows_are_counted_scheduled_once(scheduler, counts):
    tile = FakeTile(rows=8, auto_settle=False)
    first = scheduler.start(tile, 0, priority=1, first_row=2)
    first.cancel()
    assert first.wait(2.0)
    second = scheduler.start(tile, 0, priority=1)
    second.cancel()
    assert second.wait(2.0)
    assert counts["row_ahead_jobs_started"] == 2
    # Rows 2-7, then only 0 and 1 are new.
    assert counts["row_ahead_rows_scheduled"] == 8
    assert counts["partial_rows_extra_scheduled"] == 8
    level = scheduler.start(tile, 1, priority=1)
    level.cancel()
    level.wait(2.0)
    again = scheduler.start(tile, 1, priority=1)
    again.cancel()
    again.wait(2.0)
    assert counts["row_ahead_levels_scheduled"] == 1


def test_rows_build_as_their_images_settle(scheduler):
    tile = FakeTile(rows=6, auto_settle=False)
    job = scheduler.start(
        tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, depth=2, window=3,
        chunk_priority=7,
    )
    assert _until(lambda: tile.requested)
    time.sleep(0.1)
    assert tile.requested == [([0], 7), ([1], 7), ([2], 7)]
    assert _built_rows(tile) == []
    # Images come out of order: the row whose images are here goes first.
    tile.grid.settle_row(2)
    assert _until(lambda: _built_rows(tile) == [2])
    tile.grid.settle_row(0)
    tile.grid.settle_row(1)
    assert _until(lambda: sorted(_built_rows(tile)) == [0, 1, 2])
    # The window moved on: rows 3-5 are asked for now.
    assert _until(lambda: any(3 in rows for rows, _p in tile.requested))
    for row in range(3, 6):
        tile.grid.settle_row(row)
    assert job.wait(5.0)
    assert sorted(_built_rows(tile)) == list(range(6))


def test_sweep_finds_images_whose_events_cannot_call_back(scheduler):
    tile = FakeTile(rows=2, width=1, auto_settle=False)
    for row in range(2):
        tile.grid.chunks[(row, 0)].ready = threading.Event()
    job = scheduler.start(tile, 0, priority=getortho.PRIORITY_ROW_AHEAD)
    assert _until(lambda: len(tile.requested) == 2)
    time.sleep(0.1)
    assert _built_rows(tile) == []
    for row in range(2):
        tile.grid.chunks[(row, 0)].ready.set()
    assert job.wait(3.0)
    assert sorted(_built_rows(tile)) == [0, 1]


def test_read_job_stays_within_its_lead_of_the_reads(scheduler):
    tile = FakeTile(rows=20)
    job = scheduler.start(
        tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, first_row=1,
        max_lead=3, follow_reads=True, reason="read", read_front=0,
    )
    assert _until(lambda: all(job.outcome.get(row) == "built" for row in (1, 2, 3)))
    time.sleep(0.3)
    assert sorted(_built_rows(tile)) == [1, 2, 3]
    assert scheduler.note_read(tile, 0, 2, 3) == "ready"
    assert _until(lambda: max(_built_rows(tile)) == 6)
    time.sleep(0.2)
    assert max(_built_rows(tile)) == 6
    job.cancel()
    assert job.wait(2.0)


def test_reads_find_rows_ready_waited_or_unbuilt(scheduler, counts):
    tile = FakeTile(rows=6)
    tile.gate = threading.Event()
    job = scheduler.start(
        tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, depth=1, window=2,
    )
    assert _until(lambda: job.state.get(0) == job.BUILDING)
    assert not job.urgent_event(0).is_set()
    assert scheduler.note_read(tile, 0, 0, 0) == "waited"
    # The build a read waits for takes a build slot as a live read.
    assert job.urgent_event(0).is_set()
    # Row 1 is not being built: the read builds it and the job leaves it.
    assert scheduler.note_read(tile, 0, 1, 1) == "unbuilt"
    assert job.outcome[1] == "read"
    tile.gate.set()
    assert _until(lambda: job.outcome.get(2) == "built")
    assert scheduler.note_read(tile, 0, 2, 2) == "ready"
    # Rows read already are not counted again.
    assert scheduler.note_read(tile, 0, 2, 2) == ""
    assert job.wait(5.0)
    assert 1 not in _built_rows(tile)
    assert counts["row_ahead_rows_read_waited"] == 1
    assert counts["row_ahead_rows_read_unbuilt"] == 1
    assert counts["row_ahead_rows_read_ready"] == 1
    assert counts["partial_read_ahead_rows_consumed"] == 1
    assert counts["row_ahead_lead_samples"] == 3
    # No job: None.
    assert scheduler.note_read(tile, 0, 3, 3) is None


def test_cancel_drops_rows_not_started_and_lets_builds_finish(scheduler, counts):
    tile = FakeTile(rows=6)
    tile.gate = threading.Event()
    job = scheduler.start(tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, depth=1)
    assert _until(lambda: job.state.get(0) == job.BUILDING)
    job.cancel()
    assert job.end_reason == "cancelled"
    assert job.active  # its build is under way
    tile.gate.set()
    assert job.wait(3.0)
    time.sleep(0.1)
    assert _built_rows(tile) == [0]
    assert job.result() == {"built": 1, "cancelled": 5}
    assert tile._row_ahead_jobs == {}
    assert counts["row_ahead_jobs_ended_cancelled"] == 1
    assert counts["row_ahead_rows_cancelled"] == 5
    assert counts["row_ahead_jobs_cancelled"] == 1


@pytest.mark.parametrize("how", ["released", "closed", "cancel_tile", "level_done"])
def test_job_ends_with_its_texture(scheduler, counts, how):
    tile = FakeTile(rows=4, auto_settle=False)
    job = scheduler.start(
        tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, follow_reads=True,
        reason="read", read_front=-1,
    )
    assert _until(lambda: tile.requested)
    if how == "released":
        tile.refs = 0
    elif how == "closed":
        tile._closed = True
    elif how == "level_done":
        tile.dds.mipmap_list[0].retrieved = True
    else:
        scheduler.cancel_tile(tile, "closed")
    scheduler.wake()
    assert job.wait(2.0)
    expected = "closed" if how == "cancel_tile" else how
    assert job.end_reason == expected
    assert counts[f"row_ahead_jobs_ended_{expected}"] == 1
    assert _built_rows(tile) == []
    # Images arriving afterwards build nothing.
    for row in range(4):
        tile.grid.settle_row(row)
    time.sleep(0.1)
    assert _built_rows(tile) == []


def test_timeout_ends_a_job_whose_images_never_come(scheduler):
    tile = FakeTile(rows=3, auto_settle=False)
    job = scheduler.start(
        tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, timeout_seconds=0.3,
    )
    assert job.wait(3.0)
    assert job.end_reason == "timeout"


def test_start_joins_the_job_under_way(scheduler):
    tile = FakeTile(rows=4, auto_settle=False)
    first = scheduler.start(
        tile, 0, priority=5, follow_reads=True, max_lead=2, reason="read",
    )
    second = scheduler.start(tile, 0, priority=1, reason="warm")
    assert second is first
    assert first.priority == 1
    # A whole-level request drops the lead behind the reads.
    assert first.follow_reads is False
    assert first.max_lead is None
    assert scheduler.job_for(tile, 0) is first
    assert scheduler.active_jobs() == 1
    assert scheduler.active_jobs("read") == 1
    assert scheduler.active_jobs("warm") == 0


def test_the_start_warm_on_a_reads_job_keeps_its_lead_and_window(scheduler):
    """The start warm's whole-level request (reason "start") on the job of a
    level X-Plane reads: the job stays the read's, behind the reads with its
    lead and its rows' window priority; only its builds may go sooner."""
    tile = FakeTile(rows=12, auto_settle=False)
    window = getortho.ROW_AHEAD_WINDOW_PRIORITY
    first = scheduler.start(
        tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, follow_reads=True,
        max_lead=8, chunk_priority=window, reason="read",
        rest_priority=getortho.PRIORITY_READ_AHEAD,
    )
    assert first is not None
    second = scheduler.start(
        tile, 0, priority=getortho.PRIORITY_LIVE, chunk_priority=1,
        follow_reads=False, max_lead=None, reason="start", purpose="start",
        rest_priority=getortho.PRIORITY_READ_AHEAD,
    )
    assert second is first
    assert first.reason == "read"
    assert first.follow_reads is True
    assert first.max_lead == 8
    assert first.chunk_priority == window
    assert first.priority == getortho.PRIORITY_LIVE  # its builds: sooner
    # Another whole-level request (not the warm's) still makes it whole.
    third = scheduler.start(tile, 0, priority=1, chunk_priority=1, reason="warm")
    assert third is first
    assert first.follow_reads is False and first.max_lead is None
    assert first.chunk_priority == 1
    first.cancel()
    first.wait(2.0)


def test_the_start_warm_on_its_own_job_is_not_held_to_a_reads_lead(scheduler):
    tile = FakeTile(rows=6, auto_settle=False)
    first = scheduler.start(
        tile, 0, priority=2, chunk_priority=38, reason="start",
        purpose="start", rest_priority=None,
    )
    assert first is not None
    again = scheduler.start(
        tile, 0, priority=2, chunk_priority=36, reason="start",
        purpose="start", rest_priority=None,
    )
    assert again is first
    # Its planned rank offsets stay its own, inside the warm's band.
    assert first.chunk_priority == 36
    first.cancel()
    first.wait(2.0)


def test_nothing_to_build_returns_none(scheduler, monkeypatch):
    tile = FakeTile(rows=3)
    tile.coordinator.restore_coverage(range(3))
    assert scheduler.start(tile, 0, priority=1) is None
    tile = FakeTile(rows=3)
    tile.dds.mipmap_list[0].retrieved = True
    assert scheduler.start(tile, 0, priority=1) is None
    tile = FakeTile(rows=3)
    tile._closed = True
    assert scheduler.start(tile, 0, priority=1) is None
    monkeypatch.setattr(getortho, "_get_native_dds", lambda: None)
    assert scheduler.start(FakeTile(rows=3), 0, priority=1) is None


def test_build_level_ahead_builds_a_coarser_level_once(scheduler, monkeypatch):
    monkeypatch.setattr(getortho, "row_ahead_scheduler", scheduler)
    tile = FakeTile(rows=4)
    job = getortho.build_level_ahead(
        tile, 1, priority=getortho.PRIORITY_LIVE, wait_seconds=0.5, reason="warm",
    )
    assert job is not None
    assert job.wait(3.0)
    assert tile.built == [(1, 0)]
    assert job.result() == {"built": 1}
    assert job.end_reason == "finished"
    # Its images were asked for first, at the job's priority.
    assert tile.requested == [([0], getortho.PRIORITY_LIVE)]
    assert tile.queued_rest == []


def test_coarser_level_waits_for_its_images(scheduler):
    tile = FakeTile(rows=4, auto_settle=False)
    job = scheduler.start(tile, 1, priority=getortho.PRIORITY_LIVE)
    assert _until(lambda: tile.requested)
    time.sleep(0.1)
    assert tile.built == []
    tile.grid.settle_row(0)
    assert job.wait(3.0)
    assert tile.built == [(1, 0)]


def test_build_level_ahead_of_level_zero(scheduler, monkeypatch):
    monkeypatch.setattr(getortho, "row_ahead_scheduler", scheduler)
    tile = FakeTile(rows=5)
    job = getortho.build_level_ahead(
        tile, 0, priority=getortho.PRIORITY_LIVE, chunk_priority=3, depth=3,
        reason="warm",
    )
    assert job.wait(5.0)
    assert sorted(_built_rows(tile)) == list(range(5))
    assert job.follow_reads is False
    assert all(priority == 3 for _rows, priority in tile.requested)


def test_many_textures_read_while_they_build(scheduler, counts):
    """Thread safety: jobs on several textures, reads on as many threads."""
    tiles = [FakeTile(rows=16, build_seconds=0.002) for _ in range(6)]
    jobs = [
        scheduler.start(tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, depth=3)
        for tile in tiles
    ]
    errors = []
    kinds = collections.Counter()
    kinds_lock = threading.Lock()

    def read(tile):
        try:
            for row in range(16):
                kind = scheduler.note_read(tile, 0, row, row)
                with kinds_lock:
                    kinds[kind] += 1
                time.sleep(0.001)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    readers = [threading.Thread(target=read, args=(tile,)) for tile in tiles]
    for thread in readers:
        thread.start()
    for thread in readers:
        thread.join(10.0)
    assert not errors
    for job in jobs:
        assert job.wait(10.0)
        assert job.end_reason == "finished"
        assert sum(job.result().values()) == 16
    for tile in tiles:
        rows = _built_rows(tile)
        assert len(rows) == len(set(rows))  # no row built twice
        assert tile.peak <= 3
    read_kinds = (
        counts["row_ahead_rows_read_ready"]
        + counts["row_ahead_rows_read_waited"]
        + counts["row_ahead_rows_read_unbuilt"]
    )
    # Every row was read once: while its job ran (counted), or after the
    # job ended (None).
    assert sum(kinds.values()) == 6 * 16
    assert kinds[""] == 0
    assert read_kinds == 6 * 16 - kinds[None]
    assert scheduler.active_jobs() == 0


def test_stop_ends_jobs_and_threads(native_present):
    instance = getortho.RowAheadScheduler(workers=2)
    tile = FakeTile(rows=4, auto_settle=False)
    job = instance.start(tile, 0, priority=1)
    assert _until(lambda: tile.requested)
    instance.stop()
    assert job.wait(2.0)
    assert job.end_reason == "shutdown"
    assert all(not thread.is_alive() for thread in instance._threads)
    assert instance.start(FakeTile(rows=2), 0, priority=1) is None


def test_worker_count(monkeypatch):
    monkeypatch.delenv("AO_ROW_AHEAD_WORKERS", raising=False)
    monkeypatch.setattr(getortho, "_native_cpu_budget", lambda: 32)
    assert getortho.RowAheadScheduler().worker_count() == 4
    monkeypatch.setattr(getortho, "_native_cpu_budget", lambda: 4)
    assert getortho.RowAheadScheduler().worker_count() == 2
    monkeypatch.setenv("AO_ROW_AHEAD_WORKERS", "5")
    assert getortho.RowAheadScheduler().worker_count() == 5


# ---------------------------------------------------------------------------
# Real tiles
# ---------------------------------------------------------------------------

def _tile(tmp_path, refs=1):
    tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    tile.refs = refs
    return tile


@pytest.fixture
def no_dynamic_cache(monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)


@pytest.fixture
def classifier_off(monkeypatch):
    original = getortho.streaming_options.flag
    monkeypatch.setattr(
        getortho.streaming_options,
        "flag",
        lambda name: False if name == "read_classifier" else original(name),
    )


def _fake_row_native(monkeypatch, tile):
    """A native library whose rows carry their row number; returns the
    list of (startrow, endrow, priority) the builds collected."""
    mm = tile.dds.mipmap_list[0]
    row_bytes = mm.length // tile.chunks_per_col
    width = tile.chunks_per_row
    collected = []
    lock = threading.Lock()

    def collect(zoom, start, end, *args, **kwargs):
        with lock:
            collected.append((start, end, kwargs.get("priority")))
        return (
            [bytes([0x40 + row]) * 8 for row in range(start, end + 1) for _ in range(width)],
            width,
            end - start + 1,
        )

    def build(**kwargs):
        jpegs = kwargs["jpeg_datas"]
        height = kwargs["chunks_height"]
        data = b"".join(
            bytes([jpegs[index * width][0]]) * row_bytes for index in range(height)
        )
        return types.SimpleNamespace(
            success=True, data=data, bytes_written=len(data), elapsed_ms=1.0,
            error=None,
        )

    monkeypatch.setattr(tile, "_collect_row_chunk_jpegs", collect)
    monkeypatch.setattr(
        getortho, "_get_native_dds",
        lambda: types.SimpleNamespace(build_partial_mipmap=build),
    )
    monkeypatch.setattr(tile, "_queue_partial_rows", lambda rows: None)
    return collected, row_bytes


def test_rows_built_ahead_answer_the_reads(
    no_dynamic_cache, classifier_off, tmp_path, monkeypatch, counts
):
    tile = _tile(tmp_path)
    collected, row_bytes = _fake_row_native(monkeypatch, tile)
    mm = tile.dds.mipmap_list[0]
    instance = getortho.RowAheadScheduler(workers=2)
    monkeypatch.setattr(getortho, "row_ahead_scheduler", instance)
    monkeypatch.setattr(getortho, "_native_team_kept", 0)
    monkeypatch.setattr(tile, "_row_ahead_should_start", lambda start, end: True)

    def settle(chunks, priority, purpose="read_ahead"):
        for chunk in chunks:
            chunk.data = b"jpeg"
            chunk.ready.set()
        return len(chunks)

    monkeypatch.setattr(tile, "_request_row_images", settle)
    rest = []
    monkeypatch.setattr(
        tile, "_queue_level_rows", lambda grid, first, priority=50: rest.append(first)
    )
    try:
        assert tile.read_dds_bytes(0, 16384)[128:] == b"\x40" * (16384 - 128)
        coordinator = tile._get_mipmap_build_coordinator(0)
        lead = getortho.ROW_AHEAD_MAX_LEAD
        assert _until(
            lambda: set(range(1, lead + 1)) <= coordinator.covered_snapshot()
        )
        time.sleep(0.2)
        # Not past X-Plane's last read by more than the lead.
        assert max(coordinator.covered_snapshot()) == lead
        live_builds = [c for c in collected if c[2] == getortho.PRIORITY_LIVE]
        assert live_builds == [(0, 0, getortho.PRIORITY_LIVE)]
        # The next read finds row 1 built: nothing to build.
        data = tile.read_dds_bytes(mm.startpos + row_bytes, 32768)
        assert data == b"\x41" * 32768
        assert [c for c in collected if c[2] == getortho.PRIORITY_LIVE] == live_builds
        assert counts["row_ahead_rows_read_ready"] >= 1
        getortho.flush_local_counters()
        assert counts["row_build_ahead_n_built"] >= lead
        assert counts["row_build_live_n_built"] == 1
        # The read moved the front: the lead moves with it.
        assert _until(lambda: lead + 1 in coordinator.covered_snapshot())
        job = instance.job_for(tile, 0)
        assert job is not None and job.reason == "read"
        assert rest  # the rest of the level was queued by the job
        tile.refs = 0
        tile.close()
        assert job.wait(3.0)
        assert job.end_reason in ("closed", "released")
    finally:
        instance.stop()


def test_read_spanning_a_built_row_builds_only_the_new_row(
    no_dynamic_cache, classifier_off, tmp_path, monkeypatch, counts
):
    tile = _tile(tmp_path, refs=0)  # no row scheduler
    collected, row_bytes = _fake_row_native(monkeypatch, tile)
    mm = tile.dds.mipmap_list[0]
    tile.read_dds_bytes(0, 16384)
    # 1 MB-style read: the last bytes of row 0 and the start of row 1.
    offset = mm.startpos + row_bytes - 4096
    data = tile.read_dds_bytes(offset, 8192)
    assert data == b"\x40" * 4096 + b"\x41" * 4096
    assert [(s, e) for s, e, _p in collected] == [(0, 0), (1, 1)]
    assert counts["partial_rows_trimmed_covered"] == 1
    # All of it built: answered without a build.
    tile.read_dds_bytes(offset, 8192)
    assert len(collected) == 2
    assert counts["partial_rows_trimmed_covered"] == 3


def test_trim_off_rebuilds_the_spanned_row(
    no_dynamic_cache, classifier_off, tmp_path, monkeypatch
):
    monkeypatch.setattr(getortho, "ROW_TRIM_COVERED", False)
    tile = _tile(tmp_path, refs=0)
    collected, row_bytes = _fake_row_native(monkeypatch, tile)
    mm = tile.dds.mipmap_list[0]
    tile.read_dds_bytes(0, 16384)
    tile.read_dds_bytes(mm.startpos + row_bytes - 4096, 8192)
    assert [(s, e) for s, e, _p in collected] == [(0, 0), (0, 1)]


def test_build_level_unit_outcomes(no_dynamic_cache, tmp_path, monkeypatch):
    tile = _tile(tmp_path)
    collected, row_bytes = _fake_row_native(monkeypatch, tile)
    job = types.SimpleNamespace(
        mipmap=0, bytes_per_row=row_bytes, priority=getortho.PRIORITY_ROW_AHEAD,
        wait_seconds=None, urgent_event=lambda row: None,
    )
    assert tile._build_level_unit(job, 2) == "built"
    assert collected[-1] == (2, 2, getortho.PRIORITY_ROW_AHEAD)
    assert tile._build_level_unit(job, 2) == "covered"
    coordinator = tile._get_mipmap_build_coordinator(0)
    action, revision = coordinator.begin_partial(3, 3, time.monotonic() + 1)
    assert action == "build"
    # A read is building row 3: the job does not wait for it.
    started = time.monotonic()
    assert tile._build_level_unit(job, 3) == "taken"
    assert time.monotonic() - started < 0.5
    coordinator.finish_partial(3, 3, revision, False)
    # A row with an image missing is left to the read.
    width = tile.chunks_per_row
    monkeypatch.setattr(
        tile, "_collect_row_chunk_jpegs",
        lambda zoom, start, end, *a, **kw: ([None] + [b"j"] * (width - 1), width, 1),
    )
    assert tile._build_level_unit(job, 4) == "unbuilt"
    coordinator.close()
    assert tile._build_level_unit(job, 5) == "closed"


class _SlotRecorder:
    """_native_build_context that records the slot priority asked for."""

    priorities = []

    def __init__(self, threads=None, *, priority=getortho.PRIORITY_LIVE, cap=None, urgent=None):
        self.priorities.append(priority)
        self._threads = threads or 1

    def __enter__(self):
        return self._threads

    def __exit__(self, *exc):
        return False


@pytest.fixture
def slot_recorder(monkeypatch):
    _SlotRecorder.priorities = []
    monkeypatch.setattr(getortho, "_native_build_context", _SlotRecorder)
    return _SlotRecorder.priorities


def _live_job(row_bytes):
    return types.SimpleNamespace(
        mipmap=0, bytes_per_row=row_bytes, priority=getortho.PRIORITY_LIVE,
        wait_seconds=None, urgent_event=lambda row: None,
    )


def test_ahead_rows_are_exact_at_live_priority(
    no_dynamic_cache, tmp_path, monkeypatch, slot_recorder, counts
):
    """build_level_ahead at PRIORITY_LIVE (the start warm, or a live request
    merged into a job): the priority is the build slot's only."""
    tile = _tile(tmp_path)
    collected, row_bytes = _fake_row_native(monkeypatch, tile)
    resolved = []
    monkeypatch.setattr(
        tile, "_resolve_partial_sources", lambda *a, **k: resolved.append(a) or None
    )
    job = _live_job(row_bytes)
    assert tile._build_level_unit(job, 2) == "built"
    # A live build slot, but the images asked as speculative work.
    assert slot_recorder == [getortho.PRIORITY_LIVE]
    assert collected[-1] == (2, 2, getortho.PRIORITY_ROW_AHEAD)
    # An image missing at PRIORITY_LIVE: nothing painted, nothing covered.
    width = tile.chunks_per_row
    monkeypatch.setattr(
        tile, "_collect_row_chunk_jpegs",
        lambda zoom, start, end, *a, **kw: ([None] + [b"j"] * (width - 1), width, 1),
    )
    assert tile._build_level_unit(job, 3) == "unbuilt"
    assert resolved == []
    coordinator = tile._get_mipmap_build_coordinator(0)
    assert 3 not in coordinator.covered_snapshot()
    assert coordinator.uncovered_span(3, 3) == (3, 3)  # the read builds it
    assert counts["native_partial_speculative_incomplete_skip"] == 1
    # A live read of the same row still paints what did not come.
    assert tile._try_native_partial_mipmap_build(
        0, 3, 3, row_bytes, getortho.TimeBudget(0.01)
    ) is not None
    assert len(resolved) == 1


def test_ahead_row_with_a_corrupt_image_is_left_to_the_read(
    no_dynamic_cache, tmp_path, monkeypatch, slot_recorder
):
    tile = _tile(tmp_path)
    _collected, row_bytes = _fake_row_native(monkeypatch, tile)
    monkeypatch.setattr(getortho, "painted_missing_chunks", lambda *a, **k: [0])
    monkeypatch.setattr(tile, "_confirm_corrupt_chunks", lambda corrupt, get: corrupt)
    monkeypatch.setattr(tile, "_discard_corrupt_chunks", lambda *a: None)
    native = getortho._get_native_dds()
    builds = []

    def build_v2(**kw):
        # The ABI that takes fallback pixels: a rebuild would paint them.
        builds.append(kw["sources"])
        return native.build_partial_mipmap(
            jpeg_datas=kw["sources"], chunks_width=kw["chunks_width"],
            chunks_height=kw["chunks_height"],
        )

    monkeypatch.setattr(
        getortho, "_get_native_dds",
        lambda: types.SimpleNamespace(
            build_partial_mipmap=native.build_partial_mipmap,
            build_partial_mipmap_v2=build_v2,
        ),
    )
    assert tile._build_level_unit(_live_job(row_bytes), 1) == "unbuilt"
    assert len(builds) == 1  # no second build with fallbacks
    assert 1 not in tile._get_mipmap_build_coordinator(0).covered_snapshot()


def test_live_request_merged_into_a_job_still_builds_exact_rows(
    no_dynamic_cache, tmp_path, monkeypatch, slot_recorder
):
    tile = _tile(tmp_path)
    _collected, row_bytes = _fake_row_native(monkeypatch, tile)
    width = tile.chunks_per_row
    # Row 2's images failed: settled without data.
    monkeypatch.setattr(
        tile, "_collect_row_chunk_jpegs",
        lambda zoom, start, end, *a, **kw: (
            ([None] if start == 2 else [bytes([0x40 + start])]) + [b"j"] * (width - 1),
            width, 1,
        ),
    )

    def settle(chunks, priority, purpose="read_ahead"):
        for chunk in chunks:
            chunk.data = b"jpeg"
            chunk.ready.set()
        return len(chunks)

    monkeypatch.setattr(tile, "_request_row_images", settle)
    monkeypatch.setattr(tile, "_queue_level_rows", lambda *a, **k: 0)
    resolved = []
    monkeypatch.setattr(
        tile, "_resolve_partial_sources", lambda *a, **k: resolved.append(a) or None
    )
    instance = getortho.RowAheadScheduler(workers=2)
    monkeypatch.setattr(getortho, "row_ahead_scheduler", instance)
    monkeypatch.setattr(getortho, "_native_team_kept", 0)
    instance._ensure_workers_locked = lambda: None  # merge before any build
    try:
        job = instance.start(
            tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, first_row=1,
            follow_reads=True, reason="read", read_front=0, max_lead=3,
        )
        merged = getortho.build_level_ahead(tile, 0, priority=getortho.PRIORITY_LIVE)
        assert merged is job and job.priority == getortho.PRIORITY_LIVE
        del instance._ensure_workers_locked
        with instance._cond:
            instance._ensure_workers_locked()
        assert job.wait(5.0)
        assert job.outcome[2] == "unbuilt"
        covered = tile._get_mipmap_build_coordinator(0).covered_snapshot()
        assert 2 not in covered
        assert {1, 3} <= covered
        # Live build slots, but no stand-ins looked for.
        assert slot_recorder and set(slot_recorder) == {getortho.PRIORITY_LIVE}
        assert resolved == []
    finally:
        instance.stop()


def test_coarser_level_is_built_only_from_all_its_images(
    no_dynamic_cache, tmp_path, monkeypatch
):
    tile = _tile(tmp_path)
    built = []

    def get_mipmap(mipmap, time_budget=None):
        built.append(mipmap)
        tile.dds.mipmap_list[mipmap].retrieved = True
        return True

    monkeypatch.setattr(tile, "get_mipmap", get_mipmap)
    job = types.SimpleNamespace(mipmap=1, wait_seconds=0.5, urgent_event=lambda row: None)
    assert tile._level_unit_plan(job) == "images"
    chunks = tile._level_unit_chunks(job)
    assert len(chunks) == (tile.chunks_per_row // 2) * (tile.chunks_per_col // 2)
    for chunk in chunks[1:]:
        chunk.data = b"jpeg"
        chunk.ready.set()
    chunks[0].ready.set()  # settled without an image
    assert tile._build_level_unit(job, 0) == "unbuilt"
    assert built == []
    chunks[0].data = b"jpeg"
    assert tile._build_level_unit(job, 0) == "built"
    assert built == [1]
    assert tile._build_level_unit(job, 0) == "covered"
    assert tile._level_unit_chunks(job) == []


def test_coarser_level_halved_from_a_built_level_needs_no_images(
    no_dynamic_cache, tmp_path, monkeypatch
):
    tile = _tile(tmp_path)
    base = int(tile.base_mipmap)
    assert base + 1 < len(tile.dds.mipmap_list)
    built = []

    def get_mipmap(mipmap, time_budget=None):
        built.append(mipmap)
        tile.dds.mipmap_list[mipmap].retrieved = True
        return True

    monkeypatch.setattr(tile, "get_mipmap", get_mipmap)
    job = types.SimpleNamespace(mipmap=base + 1, wait_seconds=0.5, urgent_event=lambda row: None)
    # Coarser than the base: the base level's images.
    assert tile._level_unit_plan(job) == "images"
    assert len(tile._level_unit_chunks(job)) == len(
        tile._get_chunk_grid(tile.max_zoom - base).ensure_all()
    )
    tile.dds.mipmap_list[base].retrieved = True
    assert tile._level_unit_plan(job) == "base"
    assert tile._level_unit_chunks(job) == []
    assert tile._build_level_unit(job, 0) == "built"
    assert built == [base + 1]
    # An exact mipmap 0 with its images here: derived, no images.
    other = types.SimpleNamespace(mipmap=1, wait_seconds=0.5, urgent_event=lambda row: None)
    monkeypatch.setattr(tile, "_mm0_all_exact", lambda: True)
    monkeypatch.setattr(tile, "_probe_chunk_cache_ratio", lambda zoom: 1.0)
    assert tile._level_unit_plan(other) == "derive"
    assert tile._level_unit_chunks(other) == []


def test_coarser_level_the_cache_file_holds_needs_no_images(tmp_path, monkeypatch):
    tile = _tile(tmp_path)
    installed = []

    def install(level, why="read", held=None):
        installed.append(level)
        tile.dds.mipmap_list[level].retrieved = True
        return True

    monkeypatch.setattr(tile, "_install_file_levels", install)
    job = types.SimpleNamespace(mipmap=2, wait_seconds=None, urgent_event=lambda row: None)
    assert tile._level_unit_chunks(job) == []
    assert installed == [2]
    assert tile._build_level_unit(job, 0) == "covered"


def test_should_start(no_dynamic_cache, tmp_path, monkeypatch, native_present):
    tile = _tile(tmp_path)
    flags = {"read_classifier": True}
    original = getortho.streaming_options.flag
    monkeypatch.setattr(
        getortho.streaming_options, "flag",
        lambda name: flags[name] if name in flags else original(name),
    )
    assert tile._row_ahead_should_start(0, 0)
    last = tile.chunks_per_col - 1
    assert not tile._row_ahead_should_start(last - 1, last)
    flags["read_classifier"] = False
    # Without the classifier: two reads in sequence, as X-Plane's overlap.
    assert not tile._row_ahead_should_start(0, 1)
    assert tile._row_ahead_should_start(1, 2)
    tile.refs = 0
    assert not tile._row_ahead_should_start(2, 3)


def test_chunk_priority_follows_the_band(tmp_path, monkeypatch):
    tile = _tile(tmp_path)
    flags = {"band_priorities": True}
    original = getortho.streaming_options.flag
    monkeypatch.setattr(
        getortho.streaming_options, "flag",
        lambda name: flags[name] if name in flags else original(name),
    )
    window = getortho.ROW_AHEAD_WINDOW_PRIORITY
    assert window == 21
    # After every middle read (10 + mip, mips up to 4, + up to 6.25 for
    # distance and heading), before the far band and the start warm's.
    worst_middle = getortho.wait_bands.chunk_priority(
        getortho.wait_bands.MIDDLE, 4
    ) + (100 * 1.0 + 50 * 0.5) / 20.0
    assert worst_middle < window
    assert window < getortho.wait_bands.chunk_priority(getortho.wait_bands.FAR, 0)
    assert window < min(getortho.start_focus.PRIORITIES)
    assert tile._row_ahead_chunk_priority() == window
    tile._read_band = getortho.wait_bands.MIDDLE
    assert tile._row_ahead_chunk_priority() == window
    tile._read_band = getortho.wait_bands.NEAR
    assert tile._row_ahead_chunk_priority() == window
    # A far texture's rows go after its own band's reads.
    tile._read_band = getortho.wait_bands.FAR
    assert tile._row_ahead_chunk_priority() == 31
    flags["band_priorities"] = False
    assert tile._row_ahead_chunk_priority() == getortho.PRIORITY_LIVE + 1


def test_request_row_images_moves_up_and_queues(tmp_path, monkeypatch):
    tile = _tile(tmp_path)
    promoted, submitted = [], []
    getter = types.SimpleNamespace(
        promote=lambda chunk, priority: promoted.append((chunk, priority)) or True,
        submit=lambda chunk: submitted.append(chunk) or True,
    )
    monkeypatch.setattr(getortho, "chunk_getter", getter)
    ready, queued, fresh, failed = (FakeChunk(0, col) for col in range(4))
    ready.ready.set()
    queued.in_queue = True
    failed.permanent_failure = True
    fresh.fetch_purpose = None
    fresh.priority = 50
    fresh.prefetch = True
    assert tile._request_row_images([ready, queued, fresh, failed], 3) == 2
    assert promoted == [(queued, 3)]
    assert submitted == [fresh]
    assert (fresh.priority, fresh.prefetch, fresh.fetch_purpose) == (3, False, "read_ahead")


def test_tile_close_cancels_its_jobs(tmp_path, monkeypatch):
    tile = _tile(tmp_path, refs=0)
    cancelled = []
    monkeypatch.setattr(
        getortho, "row_ahead_scheduler",
        types.SimpleNamespace(cancel_tile=lambda t, reason: cancelled.append((t, reason))),
    )
    tile._row_ahead_jobs = {0: object()}
    tile.close()
    assert cancelled == [(tile, "closed")]


# ---------------------------------------------------------------------------
# The one-row read-ahead (row scheduler off)
# ---------------------------------------------------------------------------

@pytest.fixture
def one_row_read_ahead(monkeypatch):
    monkeypatch.setattr(getortho, "ROW_AHEAD", False)
    monkeypatch.setattr(getortho, "is_prefetch_runtime_allowed", lambda *a, **k: True)
    submitted = []

    class Executor:
        def submit(self, fn, mipmap, row, row_bytes):
            submitted.append(row)
            getortho._read_ahead_capacity.release()

    monkeypatch.setattr(getortho, "_get_read_ahead_executor", lambda: Executor())
    return submitted


def test_one_row_read_ahead_runs_on_overlapping_reads(
    tmp_path, monkeypatch, one_row_read_ahead, counts
):
    tile = _tile(tmp_path)
    depth = {"live": 3 * tile.chunks_per_row, "prefetch": 0}
    monkeypatch.setattr(
        getortho, "chunk_getter",
        types.SimpleNamespace(queue_depths=lambda: dict(depth)),
    )
    tile._maybe_schedule_read_ahead(0, 0, 1, 1000)
    assert one_row_read_ahead == []
    # Rows 1-2 after 0-1: in sequence; some live work queued is fine.
    tile._maybe_schedule_read_ahead(0, 1, 2, 1000)
    assert one_row_read_ahead == [3]
    assert counts["partial_rows_extra_scheduled"] == 1
    # Counted once, whichever path schedules the row again.
    assert getortho._new_ahead_rows(tile, 0, [2, 3, 4]) == 2
    assert getortho._new_ahead_rows(tile, 0, [3]) == 0
    # A long live queue still holds it back.
    depth["live"] = (getortho._READ_AHEAD_LIVE_QUEUE_ROWS + 1) * tile.chunks_per_row
    tile._maybe_schedule_read_ahead(0, 2, 3, 1000)
    assert one_row_read_ahead == [3]
    assert counts["partial_read_ahead_skipped_live"] == 1


def test_rows_counted_once_across_threads():
    tile = FakeTile(rows=4)
    totals = []

    def work():
        totals.append(sum(
            getortho._new_ahead_rows(tile, 0, [row]) for row in range(100)
        ))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(totals) == 100
    assert getortho._new_ahead_rows(tile, 1, [0]) == 1  # per level


def test_one_row_read_ahead_is_off_with_the_row_scheduler(tmp_path, monkeypatch, one_row_read_ahead):
    monkeypatch.setattr(getortho, "ROW_AHEAD", True)
    tile = _tile(tmp_path)
    tile._maybe_schedule_read_ahead(0, 0, 1, 1000)
    tile._maybe_schedule_read_ahead(0, 1, 2, 1000)
    assert one_row_read_ahead == []


# ---------------------------------------------------------------------------
# Row build timers
# ---------------------------------------------------------------------------

def test_histogram_buckets_tell_17_from_24_ms():
    assert getortho._ms_bucket(0.1) == "lt0_25"
    assert getortho._ms_bucket(1.2) == "lt1_5"
    assert getortho._ms_bucket(17.2) == "lt18"
    assert getortho._ms_bucket(23.9) == "lt24"
    assert getortho._ms_bucket(35.0) == "lt36"
    assert getortho._ms_bucket(2000.0) == "ge1000"


def test_row_build_timer_publishes_sums_counts_and_histograms(counts):
    timer = getortho._RowBuildTimer("live")
    timer.add("join", 0.001)
    timer.add("native", 0.0172)
    timer.add("native", 0.0)
    timer.publish("built")
    # Summed locally: nothing reaches STATS per build.
    assert not counts
    getortho.flush_local_counters()
    assert counts["row_build_live_n"] == 1
    assert counts["row_build_live_n_built"] == 1
    assert counts["row_build_live_us_native"] == 17200
    assert counts["row_build_live_n_native"] == 1
    assert counts["row_build_live_us_join"] == 1000
    assert counts["row_build_live_hist_native_lt18"] == 1
    assert counts["row_build_live_n_total"] == 1
    assert counts["row_build_live_n_work"] == 1
    assert sum(v for k, v in counts.items() if k.startswith("row_build_live_hist_total_")) == 1
    counts.clear()
    # Builds that never reached the native call: no histogram.
    timer = getortho._RowBuildTimer("ahead")
    timer.publish("covered")
    getortho.flush_local_counters()
    assert counts["row_build_ahead_n_covered"] == 1
    assert not [k for k in counts if "_hist_" in k]


def test_native_row_build_times_its_stages(no_dynamic_cache, tmp_path, monkeypatch, counts):
    tile = _tile(tmp_path, refs=0)
    _collected, row_bytes = _fake_row_native(monkeypatch, tile)
    info = {}
    assert tile._try_native_partial_mipmap_build(0, 0, 0, row_bytes, None, info=info)
    assert info == {"action": "build", "outcome": "built"}
    getortho.flush_local_counters()
    for stage in ("join", "slot", "native", "settle", "check", "commit", "finish", "total", "work"):
        assert counts[f"row_build_live_n_{stage}"] == 1, stage
    assert counts["row_build_live_n_built"] == 1
    assert sum(v for k, v in counts.items() if k.startswith("row_build_live_hist_native_")) == 1
    info = {}
    assert tile._try_native_partial_mipmap_build(0, 0, 0, row_bytes, None, info=info)
    assert info == {"action": "covered", "outcome": "covered"}
    getortho.flush_local_counters()
    assert counts["row_build_live_n_covered"] == 1
    assert tile._try_native_partial_mipmap_build(
        0, 1, 1, row_bytes, None, priority=getortho.PRIORITY_ROW_AHEAD,
        wait=False, lane="ahead",
    )
    getortho.flush_local_counters()
    assert counts["row_build_ahead_n_built"] == 1


def test_collect_rows_times_store_queue_and_wait(tmp_path, monkeypatch):
    tile = _tile(tmp_path, refs=0)
    monkeypatch.setattr(tile, "_read_ahead_level", lambda grid, endrow: None)
    grid = tile._get_chunk_grid(16)
    for chunk in grid.ensure_rows(0, 0):
        chunk.data = b"jpeg"
        chunk.ready.set()
    timer = getortho._RowBuildTimer("live")
    datas, width, height = tile._collect_row_chunk_jpegs(
        16, 0, 0, deadline=time.monotonic() + 0.5, timer=timer,
    )
    assert height == 1 and all(datas)
    assert {"store", "queue", "wait"} <= set(timer.stages)


def test_build_a_read_waits_for_takes_a_slot_as_a_live_read(monkeypatch, counts):
    monkeypatch.setattr(getortho, "_native_build_waiters", getortho.deque())
    monkeypatch.setattr(getortho, "_native_cpu_budget", lambda: 1)
    monkeypatch.setattr(getortho, "_active_native_thread_count", 1)
    monkeypatch.setattr(getortho, "_active_native_builds", 0)
    monkeypatch.setattr(getortho, "_settle_native_team", lambda threads: 0)
    monkeypatch.setattr(getortho, "_count_native_build", lambda *a: None)
    urgent = threading.Event()
    entered = threading.Event()
    leave = threading.Event()

    def ahead_build():
        with getortho._native_build_context(
            threads=1, priority=getortho.PRIORITY_ROW_AHEAD, urgent=urgent
        ):
            entered.set()
            leave.wait(5.0)

    thread = threading.Thread(target=ahead_build)
    thread.start()
    assert _until(lambda: len(getortho._native_build_waiters) == 1)
    # A live read queues behind it; the slot frees: the live read goes first.
    live_ticket = [getortho.PRIORITY_LIVE, object()]
    with getortho._native_build_condition:
        getortho._native_build_waiters.append(live_ticket)
        getortho._active_native_thread_count = 0
        getortho._native_build_condition.notify_all()
    time.sleep(0.3)
    assert not entered.is_set()
    # A read now waits for the ahead build: it goes, ahead of the later read.
    urgent.set()
    with getortho._native_build_condition:
        getortho._native_build_condition.notify_all()
    assert entered.wait(2.0)
    with getortho._native_build_condition:
        getortho._native_build_waiters.remove(live_ticket)
    leave.set()
    thread.join(5.0)
    assert counts["native_build_slot_raised_for_read"] == 1


# ---------------------------------------------------------------------------
# OpenMP teams of the scheduler's threads
# ---------------------------------------------------------------------------

@pytest.fixture
def team_state(monkeypatch):
    released = []
    monkeypatch.setattr(getortho, "_native_team_mine", threading.local())
    monkeypatch.setattr(getortho, "_native_team_kept", 0)
    monkeypatch.setattr(getortho, "_native_cpu_budget", lambda: 8)
    monkeypatch.setattr(
        getortho, "_get_native_dds",
        lambda: types.SimpleNamespace(release_thread_team=lambda: released.append(1) or True),
    )
    return released


def _on_thread(fn):
    result = []
    thread = threading.Thread(target=lambda: result.append(fn()))
    thread.start()
    thread.join(5.0)
    return result[0]


@pytest.mark.parametrize("compact", [False, True])
def test_scheduler_threads_keep_their_teams_and_count_them(team_state, monkeypatch, compact):
    monkeypatch.setattr(getortho, "_compact_native_teams", compact)
    monkeypatch.setattr(getortho, "bump", lambda *a, **k: None)

    def keeper():
        getortho._native_team_mine.always_keep = True
        # Wider than any other thread may keep (budget // 4).
        return [getortho._settle_native_team(6), getortho._settle_native_team(3)]

    assert _on_thread(keeper) == [0, 0]
    assert team_state == []
    assert getortho._native_team_kept == 5
    # Five helpers leave room for one pair with the full budget of
    # eight. With the compact limit of four, both pairs must go.
    assert _on_thread(lambda: getortho._settle_native_team(3)) == (2 if compact else 0)
    assert getortho._native_team_kept == (5 if compact else 7)
    assert _on_thread(lambda: getortho._settle_native_team(3)) == 2
    assert team_state == ([1, 1] if compact else [1])


# ---------------------------------------------------------------------------
# Windows timer tick and GIL switch interval
# ---------------------------------------------------------------------------

def _fake_windows(monkeypatch, platform="win32"):
    calls = []
    probes = []
    dlls = {
        "winmm": types.SimpleNamespace(
            timeBeginPeriod=lambda ms: calls.append(("timeBeginPeriod", ms)) or 0,
            timeEndPeriod=lambda ms: calls.append(("timeEndPeriod", ms)) or 0,
        ),
        "kernel32": types.SimpleNamespace(
            GetCurrentThreadId=lambda: probes.append(1) or 1,
        ),
    }
    switch = [0.005]

    def setswitchinterval(seconds):
        calls.append(("switch", seconds))
        switch[0] = seconds

    fake_sys = types.SimpleNamespace(
        platform=platform,
        setswitchinterval=setswitchinterval,
        getswitchinterval=lambda: switch[0],
    )
    registered = []
    monkeypatch.setattr(getortho, "sys", fake_sys)
    monkeypatch.setattr(getortho, "_win_dll", lambda name: dlls[name])
    monkeypatch.setattr(
        getortho, "_set_timer_throttling",
        lambda keep: calls.append(("throttling", keep)) or True,
    )
    monkeypatch.setattr(getortho, "_windows_timer_state", None)
    monkeypatch.setattr(getortho, "_windows_timer_users", 0)
    monkeypatch.setattr(getortho, "_windows_timer_atexit", False)
    monkeypatch.setattr(getortho, "_gil_probe_thread", None)
    monkeypatch.setattr(getortho, "_gil_probe_stop", None)
    monkeypatch.setattr(
        getortho.atexit, "register", lambda fn, *args: registered.append((fn, args))
    )
    monkeypatch.setattr(getortho, "GIL_PROBE", False)
    monkeypatch.setattr(getortho, "WINDOWS_TIMER_MS", 1)
    monkeypatch.setattr(getortho, "GIL_SWITCH_MS", 2)
    return types.SimpleNamespace(calls=calls, probes=probes, registered=registered)


def test_windows_timer_settings_last_while_a_cache_runs(monkeypatch, counts):
    win = _fake_windows(monkeypatch)
    assert getortho.apply_windows_timer_settings() is True
    assert win.calls == [("throttling", True), ("timeBeginPeriod", 1), ("switch", 0.002)]
    assert counts["windows_timer_raised"] == 1
    assert win.registered == [(getortho.release_windows_timer_settings, (True,))]
    # A second tile cache: nothing more asked, nothing undone when one stops.
    assert getortho.apply_windows_timer_settings() is False
    assert getortho.release_windows_timer_settings() is False
    assert len(win.calls) == 3
    # The last one stops: everything given back.
    assert getortho.release_windows_timer_settings() is True
    assert win.calls[3:] == [("timeEndPeriod", 1), ("throttling", False), ("switch", 0.005)]
    assert getortho.release_windows_timer_settings() is False
    assert len(win.calls) == 6
    # A later run asks again; the exit hook is registered once.
    assert getortho.apply_windows_timer_settings() is True
    assert win.calls[6:] == [("throttling", True), ("timeBeginPeriod", 1), ("switch", 0.002)]
    assert len(win.registered) == 1
    assert getortho.release_windows_timer_settings(force=True) is True


def test_shutdown_undoes_the_timer_settings_and_hands_over_counters(monkeypatch, counts):
    win = _fake_windows(monkeypatch)
    monkeypatch.setattr(
        getortho, "chunk_getter", types.SimpleNamespace(cancel_all_work=lambda reason: None)
    )
    monkeypatch.setattr(
        getortho, "flight_runtime_gate", types.SimpleNamespace(stop=lambda: None)
    )
    getortho.apply_windows_timer_settings()
    getortho.apply_windows_timer_settings()
    getortho._row_build_counters.add({"row_build_live_n": 1})
    assert counts["row_build_live_n"] == 0
    try:
        getortho.begin_shutdown("test")
    finally:
        getortho.clear_shutdown_request()
    assert ("timeEndPeriod", 1) in win.calls
    assert getortho._windows_timer_state is None
    assert getortho._windows_timer_users == 0
    assert counts["row_build_live_n"] == 1


def test_a_cache_stopping_after_a_shutdown_leaves_the_next_run_alone(monkeypatch, counts):
    win = _fake_windows(monkeypatch)
    _raised, old = getortho._apply_windows_timer()
    getortho.release_windows_timer_settings(force=True)  # shutdown
    _raised, new = getortho._apply_windows_timer()  # the next run
    assert new != old
    calls = len(win.calls)
    # The old cache stops late: the next run keeps its settings.
    assert getortho.release_windows_timer_settings(generation=old) is False
    assert len(win.calls) == calls
    assert getortho._windows_timer_users == 1
    assert getortho.release_windows_timer_settings(generation=new) is True
    assert ("timeEndPeriod", 1) in win.calls[calls:]


def test_tile_cacher_holds_the_settings_while_it_runs(monkeypatch, counts):
    win = _fake_windows(monkeypatch)
    cacher = getortho.TileCacher.__new__(getortho.TileCacher)
    cacher._clean_stop = threading.Event()
    cacher.clean_t = threading.current_thread()
    _raised, cacher._windows_timer_held = getortho._apply_windows_timer()
    cacher.stop()
    assert ("timeEndPeriod", 1) in win.calls
    assert cacher._windows_timer_held is None
    calls = len(win.calls)
    cacher.stop()  # twice: nothing more
    assert len(win.calls) == calls


def test_windows_timer_settings_can_be_turned_off(monkeypatch, counts):
    win = _fake_windows(monkeypatch)
    monkeypatch.setattr(getortho, "WINDOWS_TIMER_MS", 0)
    monkeypatch.setattr(getortho, "GIL_SWITCH_MS", 0)
    assert getortho.apply_windows_timer_settings() is False
    assert counts["windows_timer_default"] == 1
    assert getortho.release_windows_timer_settings() is True
    assert win.calls == []


def test_windows_timer_settings_only_on_windows(monkeypatch, counts):
    win = _fake_windows(monkeypatch, platform="linux")
    assert getortho.apply_windows_timer_settings() is False
    assert getortho.release_windows_timer_settings() is False
    assert win.calls == [] and win.registered == []
    assert not counts


def test_gil_probe_stops_with_the_settings_and_starts_again(monkeypatch, counts):
    win = _fake_windows(monkeypatch)
    monkeypatch.setattr(getortho, "GIL_PROBE", True)
    getortho.apply_windows_timer_settings()
    first = getortho._gil_probe_thread
    assert first is not None and first.is_alive()
    assert _until(lambda: win.probes)
    getortho.release_windows_timer_settings()
    first.join(2.0)
    assert not first.is_alive()
    # Its samples were handed over when it stopped.
    assert counts["gil_probe_n"] == len(win.probes) >= 1
    hist = sum(v for k, v in counts.items() if k.startswith("gil_probe_hist_"))
    assert hist == counts["gil_probe_n"]
    seen = len(win.probes)
    getortho.apply_windows_timer_settings()
    second = getortho._gil_probe_thread
    assert second is not first and second.is_alive()
    getortho._start_gil_probe()  # running: not started twice
    assert getortho._gil_probe_thread is second
    assert _until(lambda: len(win.probes) > seen)
    getortho.release_windows_timer_settings(force=True)
    second.join(2.0)
    assert not second.is_alive()
    assert counts["gil_probe_n"] == len(win.probes)


@pytest.mark.skipif(not hasattr(__import__("ctypes"), "windll"), reason="Windows only")
def test_gil_probe_publishes_its_waits(monkeypatch, counts):
    monkeypatch.setattr(getortho, "_gil_probe_thread", None)
    monkeypatch.setattr(getortho, "_gil_probe_stop", None)
    answers = iter([False])
    monkeypatch.setattr(getortho, "is_shutdown_requested", lambda: next(answers, True))
    getortho._start_gil_probe()
    getortho._gil_probe_thread.join(5.0)
    assert counts["gil_probe_n"] == 1
    assert sum(v for k, v in counts.items() if k.startswith("gil_probe_hist_")) == 1


@pytest.mark.skipif(not hasattr(__import__("ctypes"), "windll"), reason="Windows only")
def test_timer_throttling_uses_a_kernel32_handle_of_its_own(monkeypatch):
    import ctypes

    shared = ctypes.windll.kernel32.SetProcessInformation
    before = (shared.argtypes, shared.restype)
    asked = []
    real = getortho._win_dll
    monkeypatch.setattr(getortho, "_win_dll", lambda name: asked.append(name) or real(name))
    getortho._set_timer_throttling(True)
    getortho._set_timer_throttling(False)  # the system's policy again
    assert asked == ["kernel32", "kernel32"]
    shared = ctypes.windll.kernel32.SetProcessInformation
    assert (shared.argtypes, shared.restype) == before
    assert real("kernel32") is not ctypes.windll.kernel32


def test_local_counters_hand_over_every_n_adds_or_when_stale(counts):
    local = getortho._LocalCounters(every=3, seconds=60.0)
    local.add({"a": 1, "b": 2})
    local.add({"a": 1})
    assert not counts
    local.flush(stale_only=True)  # not stale yet
    assert not counts
    local.add({"a": 1})
    assert counts == {"a": 3, "b": 2}
    local.add({"a": 5})
    local.flush()
    assert counts["a"] == 8
    stale = getortho._LocalCounters(every=1000, seconds=0.0)
    stale.add({"c": 1})
    assert counts["c"] == 1


def test_local_counters_lose_nothing_across_threads(counts):
    local = getortho._LocalCounters(every=7, seconds=60.0)

    def work():
        for _ in range(500):
            local.add({"n": 1, "us": 3})

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    local.flush()
    assert counts["n"] == 3000 and counts["us"] == 9000


def test_row_build_timers_reach_stats_in_batches(counts):
    for _ in range(getortho._row_build_counters.every - 1):
        getortho._RowBuildTimer("ahead").publish("built")
    assert not counts
    getortho._RowBuildTimer("ahead").publish("built")
    assert counts["row_build_ahead_n_built"] == getortho._row_build_counters.every


@pytest.mark.parametrize("evict", [False, True])
def test_live_read_or_eviction_during_imminent_build(scheduler, evict):
    tile = FakeTile()
    tile.refs = 0
    tile.grid.settle_row(0)
    tile.grid.settle_row(1)
    tile.gate = threading.Event()
    job = scheduler.start(tile, 0, priority=100, depth=1, window=2,
                          reason="imminent", rest_priority=None)
    try:
        assert _until(lambda: tile.started)
        assert not tile.requested and not tile.queued_rest
        assert not tile._read_ahead_zooms
        if evict:
            scheduler.cancel_tile(tile)
        else:
            tile.refs = 1
            assert scheduler.note_read(tile, 0, 0, 0) is None
            live = scheduler.start(tile, 0, priority=1, first_row=1,
                                   follow_reads=True, reason="read")
            assert live is not job
            assert live.order == list(range(1, 8))
    finally:
        tile.gate.set()
    assert job.wait(3)
    assert job.end_reason == ("closed" if evict else "adopted")
    if not evict:
        assert live.wait(3)
        assert tile.queued_rest
    assert not tile._row_ahead_jobs
