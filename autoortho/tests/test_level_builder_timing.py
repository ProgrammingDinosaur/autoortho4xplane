"""How late the level builder was (OrthoStreamXP gap plan, IN-4), and its
queue on the loading screen.

* A built job counts how long it waited for its imagery after it was
  registered, and then in the queue (totals in ms, and buckets).
* ``state_of`` tells a read that has to build a level where the builder
  stands on it: waiting, queued, running, built recently, or no job.
* The queue holds 1,024 jobs, and the jobs it drops as full before the
  flight are counted apart.
"""

import threading
import time

import pytest

from autoortho import level_builder
from autoortho.level_builder import BUILT, LevelBuildQueue, TIMING_BOUNDS_S, timing_bucket

ROW, COL, ZOOM = 21728, 34432, 16
KEY = (ROW, COL, "BI", ZOOM)


class _Ready:
    def __init__(self, done=False):
        self._set = done
        self._callbacks = []

    def is_set(self):
        return self._set

    def add_callback(self, callback):
        if self._set:
            callback(self)
        else:
            self._callbacks.append(callback)

    def set(self):
        if self._set:
            return
        self._set = True
        callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback(self)


class _Chunk:
    def __init__(self, done=False):
        self.ready = _Ready(done)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return _Clock()


def _queue(clock, outcome=BUILT, **kwargs):
    counted = {}

    def count(name, n):
        counted[name] = counted.get(name, 0) + n

    def build(job):
        return outcome(job) if callable(outcome) else outcome

    queue = LevelBuildQueue(build, clock=clock, count=count, **kwargs)
    queue.counted = counted
    return queue


# ------------------------------------------------------------------ timing


def test_buckets_have_their_bounds():
    assert TIMING_BOUNDS_S == (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, float("inf"))
    assert timing_bucket(0.0) == 0
    assert timing_bucket(0.25) == 0
    assert timing_bucket(0.26) == 1
    assert timing_bucket(1.0) == 2
    assert timing_bucket(3.0) == 4
    assert timing_bucket(16.0) == 6
    assert timing_bucket(16.01) == 7
    assert timing_bucket(1e9) == 7


def test_a_built_job_counts_its_wait_for_imagery_and_in_the_queue(clock):
    queue = _queue(clock)
    chunk = _Chunk()
    queue.register(KEY, 3, ZOOM, clock.now + 5, [chunk])
    clock.now += 0.375
    chunk.ready.set()
    clock.now += 1.25
    started = []
    queue._build = lambda job: started.append(job.started_at) or BUILT

    assert queue.run_one() == BUILT

    assert started == [clock.now]
    for counters in (queue.counters, queue.counted):
        assert counters["level_job_arrival_ms_total"] == 375
        assert counters["level_job_arrival_b1"] == 1
        assert counters["level_job_queue_ms_total"] == 1250
        assert counters["level_job_queue_b3"] == 1


def test_imagery_at_hand_waits_nothing(clock):
    queue = _queue(clock)
    queue.register(KEY, 4, ZOOM, clock.now, [_Chunk(done=True)])
    assert queue.run_one() == BUILT
    assert queue.counters["level_job_arrival_ms_total"] == 0
    assert queue.counters["level_job_arrival_b0"] == 1
    assert queue.counters["level_job_queue_b0"] == 1


def test_timings_sum_over_jobs_and_drops_are_left_out(clock):
    queue = _queue(clock, outcome=lambda job: BUILT if job.level == 3 else "missing_imagery")
    for n, wait in enumerate((0.125, 3.0, 20.0)):
        chunk = _Chunk()
        queue.register((ROW, COL + 16 * n, "BI", ZOOM), 3, ZOOM, clock.now, [chunk])
        clock.now += wait
        chunk.ready.set()
        queue.run_one()
    chunk = _Chunk()
    queue.register(KEY, 2, ZOOM, clock.now, [chunk])
    clock.now += 50.0
    chunk.ready.set()
    assert queue.run_one() == "missing_imagery"
    counters = queue.counters
    assert counters["level_job_arrival_ms_total"] == 125 + 3000 + 20000
    assert [counters.get(f"level_job_arrival_b{i}", 0) for i in range(8)] == [1, 0, 0, 0, 1, 0, 0, 1]
    assert counters["level_job_queue_b0"] == 3


def test_the_worker_thread_stamps_when_it_took_the_job():
    took = []
    done = threading.Event()
    queue = LevelBuildQueue(lambda job: took.append(job.started_at) or done.set() or BUILT)
    queue.start()
    try:
        before = time.monotonic()
        queue.register(KEY, 2, ZOOM, before, [_Chunk(done=True)])
        assert done.wait(5.0)
    finally:
        queue.stop()
    assert took and before <= took[0] <= time.monotonic()


# ---------------------------------------------------------------- state_of


def test_state_of_follows_a_job_from_register_to_built(clock):
    seen = []
    queue = _queue(clock, outcome=lambda job: seen.append(queue.state_of(KEY, 3)) or BUILT)
    assert queue.state_of(KEY, 3) is None
    chunks = [_Chunk(), _Chunk()]
    queue.register(KEY, 3, ZOOM, clock.now + 5, chunks)
    assert queue.state_of(KEY, 3) == "waiting"
    chunks[0].ready.set()
    assert queue.state_of(KEY, 3) == "waiting"
    chunks[1].ready.set()
    assert queue.state_of(KEY, 3) == "queued"
    assert queue.run_one() == BUILT
    assert seen == ["running"]
    assert queue.state_of(KEY, 3) == "built_recently"
    # Forgotten once the builder would take the level again.
    clock.now += level_builder.REMEMBER_S[BUILT] + 1
    assert queue.state_of(KEY, 3) is None


def test_a_finer_job_covers_a_coarser_level(clock):
    queue = _queue(clock)
    queue.register(KEY, 2, ZOOM, clock.now + 5, [_Chunk()])
    assert queue.state_of(KEY, 2) == "waiting"
    assert queue.state_of(KEY, 4) == "waiting"
    assert queue.state_of(KEY, 1) is None          # level 1 is finer than the job
    assert queue.state_of((ROW, COL + 16, "BI", ZOOM), 4) is None


def test_the_job_furthest_along_is_told(clock):
    queue = _queue(clock)
    queue.register(KEY, 2, ZOOM, clock.now + 30, [_Chunk()])   # waiting
    queue.register(KEY, 4, ZOOM, clock.now, [_Chunk(done=True)])  # queued
    assert queue.state_of(KEY, 4) == "queued"
    assert queue.state_of(KEY, 3) == "waiting"
    assert queue.run_one() == BUILT                              # level 4 built
    assert queue.state_of(KEY, 4) == "built_recently"
    assert queue.state_of(KEY, 2) == "waiting"


def test_a_level_dropped_is_not_built_recently(clock):
    queue = _queue(clock, outcome="missing_imagery")
    queue.register(KEY, 3, ZOOM, clock.now, [_Chunk(done=True)])
    assert queue.run_one() == "missing_imagery"
    assert queue.state_of(KEY, 3) is None
    assert queue.state_of(KEY, 4) is None


def test_state_of_takes_odd_questions_quietly(clock):
    queue = _queue(clock)
    queue.register(KEY, 2, ZOOM, clock.now, [_Chunk()])
    assert queue.state_of(KEY, 0) is None
    assert queue.state_of(KEY, None) is None
    assert queue.state_of(None, 2) is None
    assert queue.state_of(list(KEY), 2) == "waiting"


def test_a_remembered_level_is_still_not_registered_again(clock):
    queue = _queue(clock)
    queue.register(KEY, 2, ZOOM, clock.now, [_Chunk(done=True)])
    queue.run_one()
    assert not queue.register(KEY, 2, ZOOM, clock.now, [_Chunk(done=True)])
    clock.now += level_builder.REMEMBER_S[BUILT] + 1
    assert queue.register(KEY, 2, ZOOM, clock.now, [_Chunk(done=True)])


# ------------------------------------------------------- the queue's size


def test_the_queue_holds_1024_jobs(clock):
    assert LevelBuildQueue.MAX_QUEUED == 1024
    queue = _queue(clock)
    assert queue.max_queued == 1024
    for n in range(1025):
        queue.register((ROW, COL + 16 * n, "BI", ZOOM), 3, ZOOM, clock.now + n,
                       [_Chunk(done=True)])
    assert queue.counters["level_jobs_dropped_queue_full"] == 1
    assert queue.stats()["level_jobs_queued_now"] == 1024
    assert _queue(clock, max_queued=8).max_queued == 8


def _fill(queue, clock, jobs=3):
    for n in range(jobs):
        queue.register((ROW, COL + 16 * n, "BI", ZOOM), 3, ZOOM, clock.now + n,
                       [_Chunk(done=True)])


def test_jobs_dropped_before_the_flight_are_counted_apart(clock):
    loading = [True]
    queue = _queue(clock, max_queued=2, before_flight=lambda: loading[0])
    _fill(queue, clock)
    assert queue.counted["level_jobs_dropped_queue_full"] == 1
    assert queue.counted["level_jobs_dropped_queue_full_before_flight"] == 1
    loading[0] = False
    queue.register((ROW, COL + 160, "BI", ZOOM), 3, ZOOM, clock.now, [_Chunk(done=True)])
    assert queue.counted["level_jobs_dropped_queue_full"] == 2
    assert queue.counted["level_jobs_dropped_queue_full_before_flight"] == 1


def test_other_drops_are_not_split_by_the_flight(clock):
    queue = _queue(clock, outcome="missing_imagery", before_flight=lambda: True)
    queue.register(KEY, 3, ZOOM, clock.now, [_Chunk(done=True)])
    queue.run_one()
    assert "level_jobs_dropped_queue_full_before_flight" not in queue.counted


def test_without_a_flight_check_or_with_a_broken_one_nothing_is_split(clock):
    queue = _queue(clock, max_queued=2)
    _fill(queue, clock)
    assert "level_jobs_dropped_queue_full_before_flight" not in queue.counted

    def broken():
        raise RuntimeError("no flight state")

    queue = _queue(clock, max_queued=2, before_flight=broken)
    _fill(queue, clock)
    assert queue.counted["level_jobs_dropped_queue_full"] == 1
    assert "level_jobs_dropped_queue_full_before_flight" not in queue.counted


def test_the_tile_cachers_queue_asks_the_flight_gate(monkeypatch):
    from autoortho import getortho

    monkeypatch.setattr(getortho, "is_flight_runtime_allowed", lambda: False)
    assert getortho._level_jobs_before_flight() is True
    monkeypatch.setattr(getortho, "is_flight_runtime_allowed", lambda: True)
    assert getortho._level_jobs_before_flight() is False
