"""Levels built ahead of the aircraft (prediction plan, P3; roadmap step 6).

The prefetch paths download the imagery of a texture's level and of the
coarser ones, and until 3.5.0 they stopped there: the level was built when
X-Plane read it. A :class:`LevelBuildQueue` builds it once its last image has
arrived, so that X-Plane's open finds the level in the texture's cache file.

* :meth:`LevelBuildQueue.register` takes a level whose downloads are queued.
  The chunks' ready callbacks count down; nothing polls.
* When the last chunk settles the job is queued, ordered by when X-Plane is
  due to read the level. The queue is bounded: the job due last is dropped.
* A worker thread hands each job to the ``build`` function it was given. That
  function returns ``BUILT`` or the reason it did not build (``DROP_REASONS``).

The module is pure: no getortho import, the clock can be passed in, and the
build is a callable, so tests run without a tile cacher.
"""

from __future__ import annotations

import heapq
import itertools
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Dict, Hashable, Optional, Tuple

log = logging.getLogger(__name__)

BUILT = "built"
# Why a job ended without a build.
DROP_REASONS = (
    "queue_full",       # more jobs than the queue holds: the one due last goes
    "expired",          # its imagery did not arrive in time
    "held",             # X-Plane or the full-detail builder holds the texture
    "in_file",          # the cache file already holds the level
    "in_memory",        # the tile already holds the level
    "missing_imagery",  # an image of these levels has no data
    "zoom_changed",     # the texture is built to another zoom now
    "live_build",       # a read of X-Plane is building the level
    "build_failed",
    "not_saved",        # built, but the cache did not take it
    "disabled",
    "stopped",
    "error",
)

# How long an outcome keeps the same level from being registered again.
REMEMBER_S = {
    BUILT: 600.0,
    "in_file": 600.0,
    "in_memory": 120.0,
    "missing_imagery": 60.0,
}
REMEMBER_DEFAULT_S = 15.0
# Work without a deadline (``math.inf``) is due this long from now.
NO_DEADLINE_S = 3600.0

Key = Tuple[int, int, str, int]


@dataclass
class LevelJob:
    key: Key                 # (row, col, maptype, zoom) of the texture
    level: int               # the finest level to build; coarser ones come with it
    target_zoom: int         # the zoom the texture was built to when queued
    due_at: float            # when X-Plane is expected to read it (the clock's time)
    registered_at: float
    pending: int = 0         # chunks that have not settled yet
    arrived_at: Optional[float] = None
    state: str = "waiting"   # waiting, queued, running or ended

    @property
    def ident(self) -> Tuple[Key, int]:
        return (self.key, self.level)


class LevelBuildQueue:
    """Jobs for levels 1 and coarser, built when their imagery is in."""

    MAX_QUEUED = 256
    MAX_WAITING = 2048
    # A job whose imagery has not arrived this long after it was due, and
    # this long after it was registered, is forgotten.
    WAIT_PAST_DUE_S = 120.0
    MAX_REMEMBERED = 4096

    def __init__(
        self,
        build: Callable[[LevelJob], str],
        *,
        workers: int = 1,
        max_queued: Optional[int] = None,
        clock: Callable[[], float] = time.monotonic,
        count: Optional[Callable[[str, int], None]] = None,
        on_arrived: Optional[Callable[[LevelJob], None]] = None,
        on_ended: Optional[Callable[[LevelJob, str], None]] = None,
    ):
        self._build = build
        self._workers = max(1, int(workers))
        self.max_queued = int(max_queued or self.MAX_QUEUED)
        self._clock = clock
        self._count = count
        self._on_arrived = on_arrived
        self._on_ended = on_ended
        self._cond = threading.Condition()
        self._jobs: "OrderedDict[Hashable, LevelJob]" = OrderedDict()
        self._per_key: Dict[Key, int] = {}
        self._heap = []
        self._seq = itertools.count()
        self._remembered: "OrderedDict[Hashable, float]" = OrderedDict()
        self._threads = []
        self._stopping = False
        self.counters: Dict[str, int] = {}

    # -- counting ---------------------------------------------------------

    def _bump(self, name, n=1):
        with self._cond:
            self.counters[name] = self.counters.get(name, 0) + n
        if self._count is not None:
            try:
                self._count(name, n)
            except Exception:  # statistics only
                log.debug("Level job counter %s failed", name, exc_info=True)

    def stats(self) -> Dict[str, int]:
        with self._cond:
            out = dict(self.counters)
            out["level_jobs_waiting"] = sum(
                1 for job in self._jobs.values() if job.state == "waiting"
            )
            out["level_jobs_queued_now"] = len(self._heap)
        return out

    # -- registering ------------------------------------------------------

    def register(self, key, level, target_zoom, due_at, chunks) -> bool:
        """A level whose imagery is queued or at hand. True when taken.

        ``chunks``: every chunk of the level and of the coarser ones. Each
        needs ``ready`` with ``is_set`` and ``add_callback``.
        """
        level = int(level)
        if level <= 0:
            return False
        now = self._clock()
        due_at = min(float(due_at), now + NO_DEADLINE_S)
        job = LevelJob(tuple(key), level, int(target_zoom), due_at, now)
        ident = job.ident
        pending = [c for c in chunks if c is not None and not c.ready.is_set()]
        if any(getattr(c.ready, "add_callback", None) is None for c in pending):
            return False
        with self._cond:
            if self._stopping:
                return False
            known = self._jobs.get(ident)
            if known is not None:
                known.due_at = min(known.due_at, due_at)
                return False
            until = self._remembered.get(ident)
            if until is not None:
                if now < until:
                    return False
                del self._remembered[ident]
            expired = self._expire_locked(now)
            job.pending = len(pending)
            self._jobs[ident] = job
            self._per_key[job.key] = self._per_key.get(job.key, 0) + 1
        self._count_expired(expired)
        self._bump("level_jobs_registered")
        if not pending:
            self._arrived(job)
            return True

        def settled(_event=None, job=job):
            with self._cond:
                job.pending -= 1
                last = job.pending <= 0
            if last:
                self._arrived(job)

        for chunk in pending:
            chunk.ready.add_callback(settled)
        return True

    def _arrived(self, job):
        """The job's last chunk settled. Runs on the thread that settled it."""
        dropped = None
        with self._cond:
            if job.state != "waiting":
                return
            job.arrived_at = self._clock()
            job.state = "queued"
            heapq.heappush(self._heap, (job.due_at, next(self._seq), job))
            if len(self._heap) > self.max_queued:
                entry = max(self._heap)
                self._heap.remove(entry)
                heapq.heapify(self._heap)
                dropped = entry[2]
            self._cond.notify()
        self._bump("level_jobs_arrived")
        if self._on_arrived is not None:
            try:
                self._on_arrived(job)
            except Exception:
                log.debug("Level job arrival note failed", exc_info=True)
        if dropped is not None:
            self._end(dropped, "queue_full")

    # -- ending -----------------------------------------------------------

    def _forget_locked(self, job):
        if self._jobs.get(job.ident) is job:
            del self._jobs[job.ident]
            left = self._per_key.get(job.key, 1) - 1
            if left > 0:
                self._per_key[job.key] = left
            else:
                self._per_key.pop(job.key, None)
        job.state = "ended"

    def _end(self, job, outcome, seconds=0.0):
        now = self._clock()
        with self._cond:
            self._forget_locked(job)
            self._remembered.pop(job.ident, None)
            self._remembered[job.ident] = now + REMEMBER_S.get(
                outcome, REMEMBER_DEFAULT_S
            )
            while len(self._remembered) > self.MAX_REMEMBERED:
                self._remembered.popitem(last=False)
        if outcome == BUILT:
            self._bump("level_jobs_built")
            self._bump("level_build_ms", int(seconds * 1000.0))
        else:
            self._bump(f"level_jobs_dropped_{outcome}")
        if self._on_ended is not None:
            try:
                self._on_ended(job, outcome)
            except Exception:
                log.debug("Level job end note failed", exc_info=True)

    def _expire_locked(self, now):
        """Forget waiting jobs whose imagery never arrived. Returns them."""
        waiting = [job for job in self._jobs.values() if job.state == "waiting"]
        expired = [
            job for job in waiting
            if now > max(job.due_at, job.registered_at) + self.WAIT_PAST_DUE_S
        ]
        over = len(waiting) - len(expired) - self.MAX_WAITING
        if over > 0:
            gone = set(map(id, expired))
            # The oldest first: _jobs keeps the order of registration.
            for job in waiting:
                if over <= 0:
                    break
                if id(job) not in gone:
                    expired.append(job)
                    over -= 1
        for job in expired:
            self._forget_locked(job)
        return expired

    def _count_expired(self, expired):
        if expired:
            self._bump("level_jobs_dropped_expired", len(expired))

    def has_other_jobs(self, job) -> bool:
        """Another job of the same texture is waiting, queued or running."""
        with self._cond:
            return self._per_key.get(job.key, 0) > 1

    def has_jobs_for(self, key) -> bool:
        """A job of this texture is waiting, queued or running."""
        with self._cond:
            return self._per_key.get(tuple(key), 0) > 0

    # -- the worker -------------------------------------------------------

    def start(self):
        with self._cond:
            if self._threads:
                return
            self._stopping = False
            for index in range(self._workers):
                thread = threading.Thread(
                    target=self._run, daemon=True, name=f"level-builder-{index}"
                )
                self._threads.append(thread)
        for thread in self._threads:
            thread.start()

    def stop(self, timeout=5.0):
        with self._cond:
            self._stopping = True
            threads, self._threads = self._threads, []
            left = [job for job in self._jobs.values() if job.state != "running"]
            self._heap.clear()
            self._cond.notify_all()
        for job in left:
            self._end(job, "stopped")
        for thread in threads:
            thread.join(timeout)

    def run_one(self) -> Optional[str]:
        """Run the job due first on this thread (tests). None: none queued."""
        with self._cond:
            if not self._heap:
                return None
            job = heapq.heappop(self._heap)[2]
            job.state = "running"
        return self._run_job(job)

    def _run_job(self, job):
        outcome = "error"
        started = self._clock()
        try:
            outcome = self._build(job) or "error"
        except Exception:
            log.exception("Level job failed for %s level %s", job.key, job.level)
        if outcome != BUILT and outcome not in DROP_REASONS:
            outcome = "error"
        self._end(job, outcome, self._clock() - started)
        return outcome

    def _run(self):
        while True:
            expired = []
            with self._cond:
                while not self._heap and not self._stopping:
                    self._cond.wait(1.0)
                    expired += self._expire_locked(self._clock())
                if self._stopping:
                    return
                job = heapq.heappop(self._heap)[2]
                job.state = "running"
            self._count_expired(expired)
            self._run_job(job)
