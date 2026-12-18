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
* :meth:`LevelBuildQueue.state_of` tells a read where the builder stands on
  the level it wants, and a built job counts how long it waited for its
  imagery and then in the queue (OrthoStreamXP gap plan, IN-4).
* :class:`KeptTiles` counts the tiles left in memory after a build, and
  keeps their bytes under a budget (the guard on fix 2).

The module is pure: no getortho import, the clock can be passed in, and the
build is a callable, so tests run without a tile cacher.
"""

from __future__ import annotations

import heapq
import itertools
import logging
import os
import threading
import time
import weakref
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

# Upper bounds, in seconds, of the buckets ``level_job_arrival_b{i}`` and
# ``level_job_queue_b{i}``: how long a built job waited for its imagery after
# it was registered, and then in the queue before a worker took it. X-Plane
# reads a level 0.8 to 5.0 s after the load-ahead asks for it.
TIMING_BOUNDS_S = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, float("inf"))

# What state_of reports, the furthest along first.
_STATE_RANK = {"waiting": 1, "queued": 2, "running": 3}

Key = Tuple[int, int, str, int]


def timing_bucket(seconds) -> int:
    """The index in ``TIMING_BOUNDS_S`` of the first bound at or above it."""
    for index, bound in enumerate(TIMING_BOUNDS_S):
        if seconds <= bound:
            return index
    return len(TIMING_BOUNDS_S) - 1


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
    started_at: Optional[float] = None  # when a worker took it

    @property
    def ident(self) -> Tuple[Key, int]:
        return (self.key, self.level)


class LevelBuildQueue:
    """Jobs for levels 1 and coarser, built when their imagery is in."""

    # 256 dropped 1,248 jobs as queue_full on ref1's loading screen, when the
    # .ter load-ahead queues a texture's load level for every .ter X-Plane
    # opens (OrthoStreamXP gap plan, loading row; 2026-12-09).
    MAX_QUEUED = 1024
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
        before_flight: Optional[Callable[[], bool]] = None,
    ):
        self._build = build
        self._workers = max(1, int(workers))
        self.max_queued = int(max_queued or self.MAX_QUEUED)
        self._clock = clock
        self._count = count
        self._on_arrived = on_arrived
        self._on_ended = on_ended
        # True while X-Plane has not entered the flight: splits the
        # queue_full drops of the loading screen from those in flight.
        self._before_flight = before_flight
        self._cond = threading.Condition()
        self._jobs: "OrderedDict[Hashable, LevelJob]" = OrderedDict()
        self._per_key: Dict[Key, int] = {}
        self._heap = []
        self._seq = itertools.count()
        # ident -> (until, outcome): the outcome keeps the level from being
        # registered again until then.
        self._remembered: "OrderedDict[Hashable, Tuple[float, str]]" = OrderedDict()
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
            remembered = self._remembered.get(ident)
            if remembered is not None:
                if now < remembered[0]:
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
            self._remembered[job.ident] = (
                now + REMEMBER_S.get(outcome, REMEMBER_DEFAULT_S),
                outcome,
            )
            while len(self._remembered) > self.MAX_REMEMBERED:
                self._remembered.popitem(last=False)
        if outcome == BUILT:
            self._bump("level_jobs_built")
            self._bump("level_build_ms", int(seconds * 1000.0))
            self._count_timing(job)
        else:
            self._bump(f"level_jobs_dropped_{outcome}")
            if outcome == "queue_full" and self._is_before_flight():
                self._bump("level_jobs_dropped_queue_full_before_flight")
        if self._on_ended is not None:
            try:
                self._on_ended(job, outcome)
            except Exception:
                log.debug("Level job end note failed", exc_info=True)

    def _is_before_flight(self) -> bool:
        if self._before_flight is None:
            return False
        try:
            return bool(self._before_flight())
        except Exception:  # statistics only
            log.debug("Level job flight check failed", exc_info=True)
            return False

    def _count_timing(self, job):
        """How long a built job waited for its imagery after it was
        registered, and then in the queue (totals in ms, and buckets)."""
        try:
            if job.arrived_at is None:
                return
            arrival = max(0.0, job.arrived_at - job.registered_at)
            self._bump("level_job_arrival_ms_total", int(arrival * 1000.0))
            self._bump(f"level_job_arrival_b{timing_bucket(arrival)}")
            if job.started_at is None:
                return
            queued = max(0.0, job.started_at - job.arrived_at)
            self._bump("level_job_queue_ms_total", int(queued * 1000.0))
            self._bump(f"level_job_queue_b{timing_bucket(queued)}")
        except Exception:  # statistics only
            log.debug("Level job timing failed", exc_info=True)

    def state_of(self, key, level) -> Optional[str]:
        """Where the builder stands on ``level`` of the texture ``key``.

        ``"waiting"`` (its imagery is not all in), ``"queued"``, ``"running"``,
        ``"built_recently"`` (built, and not yet forgotten: ``REMEMBER_S``) or
        None (no job). A job of a finer level builds this one too, so it
        counts; of several, the one furthest along is told. For a read that
        has to build the level: was the builder late, and where (IN-4).
        """
        try:
            key = tuple(key)
            level = int(level)
        except (TypeError, ValueError):
            return None
        now = self._clock()
        best, best_rank = None, 0
        with self._cond:
            for finer in range(1, level + 1):
                ident = (key, finer)
                job = self._jobs.get(ident)
                if job is not None:
                    rank = _STATE_RANK.get(job.state, 0)
                    if rank > best_rank:
                        best, best_rank = job.state, rank
                    continue
                remembered = self._remembered.get(ident)
                if (
                    remembered is not None
                    and remembered[1] == BUILT
                    and now < remembered[0]
                ):
                    return "built_recently"
        return best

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
        job.started_at = started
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


# -- tiles kept in memory after a build ---------------------------------------

# Levels this coarse or coarser are the load levels X-Plane reads first (level
# 3 of 4096 px textures, 4 of 8192 px ones): their tiles are kept first.
KEEP_LEVEL_MIN = 3
# The kept tiles hold at most this many bytes (AO_LEVEL_BUILD_KEPT_MB; MiB).
# Their levels are in the cache file for X-Plane's next open anyway.
KEPT_MB_DEFAULT = 256
_KEPT_ATTR = "_kept_after_build"

# How useful a kept tile is, the least first. A tile the guard refused that
# could not leave yet (its downloads were under way), a tile of a finer
# level, a tile of a load level. Within a rank the tile kept longest ago is
# the least useful: X-Plane opens a texture soon after its build or not at all
# (on ref1, 2026-12-10, 160 of the 169 opens came in the first 14 minutes).
RANK_REFUSED = 0
RANK_FINE = 1
RANK_LOAD = 2
_RANKS = (RANK_REFUSED, RANK_FINE, RANK_LOAD)


def kept_budget_bytes() -> int:
    raw = os.environ.get("AO_LEVEL_BUILD_KEPT_MB")
    try:
        mb = float(raw) if raw else float(KEPT_MB_DEFAULT)
    except ValueError:
        mb = float(KEPT_MB_DEFAULT)
    return int(max(0.0, mb) * 1024 * 1024)


def kept_trim_enabled() -> bool:
    """AO_LEVEL_BUILD_KEPT_TRIM=0 goes back to the first guard: load levels
    kept whatever the budget, nothing sent out to hold it."""
    raw = os.environ.get("AO_LEVEL_BUILD_KEPT_TRIM", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


class KeptTiles:
    """Tiles left in memory after a level build, until opened or evicted.

    X-Plane often opens a texture soon after its level was built ahead, so
    the tile stays in memory after the build (fix 2). The kept tiles have a
    budget (the guard; OrthoStreamXP gap plan, memory row).

    The first guard kept every tile of a load level whatever the budget, and
    held only finer levels to it. On ref1 (2026-12-10) 8,929 of the 10,326
    builds were load levels: their tiles alone held a median of 538 MB, and
    every one of the 1,397 finer builds was refused. Now the budget holds for
    every kept tile. A tile stays when it fits once the less useful tiles have
    left (see the ranks above), so a load level always displaces a finer one
    and a tile kept earlier; the tile cacher then sends the least useful out
    until the bytes are within the budget (``TileCacher._trim_kept_tiles``).

    The tally holds the bytes of each tile when it was kept, refreshed from
    the buffers by the clean thread; the tile carries them in
    ``_kept_after_build`` (None: not kept). Entries hold the tiles weakly.
    """

    def __init__(self, max_bytes=None, keep_level_min=KEEP_LEVEL_MIN, trim=None):
        self.max_bytes = kept_budget_bytes() if max_bytes is None else int(max_bytes)
        self.keep_level_min = int(keep_level_min)
        self.trim = kept_trim_enabled() if trim is None else bool(trim)
        self._lock = threading.Lock()
        self._bytes = 0
        # id(tile) -> [weakref to the tile, bytes], one map per rank, the
        # tile kept longest ago first.
        self._entries = tuple(OrderedDict() for _ in _RANKS)
        self._rank_bytes = [0 for _ in _RANKS]
        self.stale = 0  # entries found for tiles that had gone

    @staticmethod
    def is_kept(tile) -> bool:
        return getattr(tile, _KEPT_ATTR, None) is not None

    def rank_for(self, level) -> int:
        """The rank of a tile kept after a build of ``level``."""
        if level is None or int(level) >= self.keep_level_min:
            return RANK_LOAD
        return RANK_FINE

    def may_keep(self, level, tile, nbytes) -> bool:
        """Whether a tile just built to ``level`` may stay, at ``nbytes``:
        it fits once every kept tile less useful than it has left."""
        if not self.trim:
            if int(level) >= self.keep_level_min:
                return True
            with self._lock:
                already = getattr(tile, _KEPT_ATTR, None) or 0
                return self._bytes - already + int(nbytes) <= self.max_bytes
        rank = self.rank_for(level)
        with self._lock:
            above = sum(self._rank_bytes[rank + 1:])
            found = self._find_locked(tile)
            if found is not None and found[0] > rank:
                above -= found[1][1]
            return above + max(0, int(nbytes)) <= self.max_bytes

    def keep(self, tile, nbytes, rank=RANK_LOAD) -> bool:
        """The tile stays after a build, as the most recent of ``rank``.
        True when it was not kept before."""
        nbytes = max(0, int(nbytes))
        rank = rank if rank in _RANKS else RANK_LOAD
        key = id(tile)
        with self._lock:
            was_kept = getattr(tile, _KEPT_ATTR, None) is not None
            found = self._find_locked(tile)
            if found is not None:
                self._drop_locked(found[0], key)
            for other in _RANKS:
                # A tile that went without a release, whose id came back.
                if key in self._entries[other]:
                    self._drop_locked(other, key)
                    self.stale += 1
            self._entries[rank][key] = [weakref.ref(tile), nbytes]
            self._rank_bytes[rank] += nbytes
            self._bytes += nbytes
            setattr(tile, _KEPT_ATTR, nbytes)
            return not (was_kept and found is not None)

    def release(self, tile) -> bool:
        """The tile was opened or left memory. True when it was kept."""
        if getattr(tile, _KEPT_ATTR, None) is None:
            return False
        with self._lock:
            if getattr(tile, _KEPT_ATTR, None) is None:
                return False
            setattr(tile, _KEPT_ATTR, None)
            found = self._find_locked(tile)
            if found is not None:
                self._drop_locked(found[0], id(tile))
            return True

    def refresh(self, sizes) -> None:
        """The bytes the kept tiles' buffers hold now: ``(tile, bytes)``
        pairs. A kept tile can grow after its build (a prefetch lease)."""
        if not self.trim:
            return
        with self._lock:
            for tile, nbytes in sizes:
                if getattr(tile, _KEPT_ATTR, None) is None:
                    continue
                found = self._find_locked(tile)
                if found is None:
                    continue
                rank, entry = found
                nbytes = max(0, int(nbytes))
                delta = nbytes - entry[1]
                entry[1] = nbytes
                self._rank_bytes[rank] += delta
                self._bytes += delta
                setattr(tile, _KEPT_ATTR, nbytes)

    def excess(self) -> int:
        """Bytes the kept tiles hold over the budget (0 when trimming is off)."""
        if not self.trim:
            return 0
        with self._lock:
            return max(0, self._bytes - self.max_bytes)

    def eviction_order(self, limit=None):
        """``(tile, bytes)`` of the kept tiles, the least useful first, at
        most ``limit`` of them. Entries of tiles that are gone are dropped."""
        out = []
        with self._lock:
            for rank in _RANKS:
                entries = self._entries[rank]
                dead = []
                for key, (ref, nbytes) in entries.items():
                    tile = ref()
                    if tile is None or getattr(tile, _KEPT_ATTR, None) is None:
                        dead.append(key)
                        continue
                    out.append((tile, nbytes))
                    if limit is not None and len(out) >= limit:
                        break
                for key in dead:
                    self._drop_locked(rank, key)
                    self.stale += 1
                if limit is not None and len(out) >= limit:
                    break
        return out

    def take_stale(self) -> int:
        """Entries dropped for tiles that had gone since the last call."""
        with self._lock:
            stale, self.stale = self.stale, 0
            return stale

    def totals(self) -> Tuple[int, int]:
        """(bytes, tiles) kept, the bytes as they were when kept."""
        with self._lock:
            return self._bytes, sum(len(entries) for entries in self._entries)

    def _find_locked(self, tile):
        """(rank, entry) of this tile, or None."""
        key = id(tile)
        for rank in _RANKS:
            entry = self._entries[rank].get(key)
            if entry is not None and entry[0]() is tile:
                return rank, entry
        return None

    def _drop_locked(self, rank, key):
        entry = self._entries[rank].pop(key, None)
        if entry is not None:
            self._rank_bytes[rank] = max(0, self._rank_bytes[rank] - entry[1])
            self._bytes = max(0, self._bytes - entry[1])
