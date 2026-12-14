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
        return 0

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
    assert tile.requested == []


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
    assert tile._row_ahead_chunk_priority() == getortho.PRIORITY_LIVE + 1
    tile._read_band = getortho.wait_bands.MIDDLE
    assert tile._row_ahead_chunk_priority() == 11
    tile._read_band = getortho.wait_bands.NEAR
    assert tile._row_ahead_chunk_priority() == 1
    flags["band_priorities"] = False
    tile._read_band = getortho.wait_bands.FAR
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
    # A long live queue still holds it back.
    depth["live"] = (getortho._READ_AHEAD_LIVE_QUEUE_ROWS + 1) * tile.chunks_per_row
    tile._maybe_schedule_read_ahead(0, 2, 3, 1000)
    assert one_row_read_ahead == [3]
    assert counts["partial_read_ahead_skipped_live"] == 1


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
    assert counts["row_build_ahead_n_covered"] == 1
    assert not [k for k in counts if "_hist_" in k]


def test_native_row_build_times_its_stages(no_dynamic_cache, tmp_path, monkeypatch, counts):
    tile = _tile(tmp_path, refs=0)
    _collected, row_bytes = _fake_row_native(monkeypatch, tile)
    info = {}
    assert tile._try_native_partial_mipmap_build(0, 0, 0, row_bytes, None, info=info)
    assert info == {"action": "build", "outcome": "built"}
    for stage in ("join", "slot", "native", "settle", "check", "commit", "finish", "total", "work"):
        assert counts[f"row_build_live_n_{stage}"] == 1, stage
    assert counts["row_build_live_n_built"] == 1
    assert sum(v for k, v in counts.items() if k.startswith("row_build_live_hist_native_")) == 1
    info = {}
    assert tile._try_native_partial_mipmap_build(0, 0, 0, row_bytes, None, info=info)
    assert info == {"action": "covered", "outcome": "covered"}
    assert counts["row_build_live_n_covered"] == 1
    assert tile._try_native_partial_mipmap_build(
        0, 1, 1, row_bytes, None, priority=getortho.PRIORITY_ROW_AHEAD,
        wait=False, lane="ahead",
    )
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


def test_scheduler_threads_keep_their_teams_and_count_them(team_state, monkeypatch):
    monkeypatch.setattr(getortho, "bump", lambda *a, **k: None)

    def keeper():
        getortho._native_team_mine.always_keep = True
        # Wider than any other thread may keep (budget // 4).
        return [getortho._settle_native_team(6), getortho._settle_native_team(3)]

    assert _on_thread(keeper) == [0, 0]
    assert team_state == []
    assert getortho._native_team_kept == 5
    # The other threads find less room: 5 kept + 2 fits the budget of 8,
    # 5 + 2 + 2 does not.
    assert _on_thread(lambda: getortho._settle_native_team(3)) == 0
    assert getortho._native_team_kept == 7
    assert _on_thread(lambda: getortho._settle_native_team(3)) == 2
    assert team_state == [1]


# ---------------------------------------------------------------------------
# Windows timer tick and GIL switch interval
# ---------------------------------------------------------------------------

def _fake_windows(monkeypatch, platform="win32"):
    calls = []
    fake_ctypes = types.SimpleNamespace(windll=types.SimpleNamespace(
        winmm=types.SimpleNamespace(
            timeBeginPeriod=lambda ms: calls.append(("timeBeginPeriod", ms)) or 0
        ),
    ))
    fake_sys = types.SimpleNamespace(
        platform=platform,
        setswitchinterval=lambda seconds: calls.append(("switch", seconds)),
        getswitchinterval=lambda: 0.002,
    )
    monkeypatch.setattr(getortho, "ctypes", fake_ctypes)
    monkeypatch.setattr(getortho, "sys", fake_sys)
    monkeypatch.setattr(getortho, "_windows_timer_applied", False)
    monkeypatch.setattr(getortho, "GIL_PROBE", False)
    monkeypatch.setattr(
        getortho, "_keep_timer_resolution_when_throttled",
        lambda: calls.append(("throttling",)) or True,
    )
    return calls


def test_windows_timer_settings_apply_once(monkeypatch, counts):
    calls = _fake_windows(monkeypatch)
    assert getortho.apply_windows_timer_settings() is True
    assert calls == [("throttling",), ("timeBeginPeriod", 1), ("switch", 0.002)]
    assert counts["windows_timer_raised"] == 1
    assert getortho.apply_windows_timer_settings() is False
    assert len(calls) == 3


def test_windows_timer_settings_can_be_turned_off(monkeypatch, counts):
    calls = _fake_windows(monkeypatch)
    monkeypatch.setattr(getortho, "WINDOWS_TIMER_MS", 0)
    monkeypatch.setattr(getortho, "GIL_SWITCH_MS", 0)
    assert getortho.apply_windows_timer_settings() is False
    assert calls == []
    assert counts["windows_timer_default"] == 1


def test_windows_timer_settings_only_on_windows(monkeypatch, counts):
    calls = _fake_windows(monkeypatch, platform="linux")
    assert getortho.apply_windows_timer_settings() is False
    assert calls == []
    assert not counts


@pytest.mark.skipif(not hasattr(__import__("ctypes"), "windll"), reason="Windows only")
def test_gil_probe_publishes_its_waits(monkeypatch, counts):
    monkeypatch.setattr(getortho, "_gil_probe_thread", None)
    answers = iter([False])
    monkeypatch.setattr(getortho, "is_shutdown_requested", lambda: next(answers, True))
    getortho._start_gil_probe()
    getortho._gil_probe_thread.join(5.0)
    assert counts["gil_probe_n"] == 1
    assert sum(v for k, v in counts.items() if k.startswith("gil_probe_hist_")) == 1
