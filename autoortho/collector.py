"""Python's own full garbage collections in the mount worker, made rare.

The worker keeps up to a few thousand tiles of thousands of objects each.
Python collects its oldest generation after every 10 collections of the
middle one (once that generation grew by a quarter), and such a collection
walks every live object while it holds the interpreter lock: nothing reads
a texture meanwhile. In a 21 minute replay there were 13 of them, from
0.06 s at the start to 0.38 s once the tile cache was full (ready share
plan, R19).

They found almost nothing (1,055 objects in those 13): a tile is freed by
its reference count when it is closed. So they are made rare here, not
removed. The oldest generation is collected after ``FULL_EVERY`` middle
collections instead of 10, and what the worker loaded before it mounts
(modules, settings) is frozen out of every collection.

``AO_GC_FULL_EVERY`` sets the number for a replay; 0 keeps Python's own
setting, so a run before and after can be compared. The full collections
are counted either way: ``gc_full_collections``, ``gc_full_ms`` and
``gc_full_over_100ms`` / ``gc_full_over_300ms``.
"""

import gc
import os
import threading
import time

FULL_EVERY = 100
FLUSH_S = 10.0

# Written by the collection callback only. It must take no lock: the
# collection runs on whichever thread allocated, which may hold any lock,
# the counters' own included. The flush thread hands the totals on.
_totals = [0, 0.0, 0, 0]  # collections, ms, over 100 ms, over 300 ms
_started = [None]
_flusher = None


def full_every_from(env) -> int:
    """The middle collections between two full ones (0: Python's own)."""
    raw = str(env.get("AO_GC_FULL_EVERY", "")).strip()
    if not raw:
        return FULL_EVERY
    try:
        return max(0, int(raw))
    except ValueError:
        return FULL_EVERY


def _on_collection(phase, info):
    if info.get("generation") != 2:
        return
    if phase == "start":
        _started[0] = time.perf_counter()
        return
    started, _started[0] = _started[0], None
    if started is None:
        return
    ms = (time.perf_counter() - started) * 1000.0
    _totals[0] += 1
    _totals[1] += ms
    if ms >= 100.0:
        _totals[2] += 1
    if ms >= 300.0:
        _totals[3] += 1


def flush(count, sent):
    """Hand what was counted since ``sent`` to ``count(key, n)``."""
    now = list(_totals)
    keys = ("gc_full_collections", "gc_full_ms", "gc_full_over_100ms", "gc_full_over_300ms")
    for i, key in enumerate(keys):
        delta = int(now[i]) - int(sent[i])
        if delta > 0:
            count(key, delta)
            sent[i] += delta
    return sent


def _flush_loop(count, stop):
    sent = [0, 0, 0, 0]
    while not stop.wait(FLUSH_S):
        try:
            flush(count, sent)
        except Exception:
            pass


def tune_for_worker(count=None, env=None):
    """Make the full collections rare and, with ``count``, count them.

    Called once the worker has loaded its modules, before it mounts.
    Returns the thresholds in effect.
    """
    global _flusher
    env = os.environ if env is None else env
    every = full_every_from(env)
    if every:
        young, middle, old = gc.get_threshold()
        gc.set_threshold(young, middle, max(old, every))
        # What is alive now lives as long as the worker: never walk it again.
        gc.freeze()
    if count is not None and _flusher is None:
        if _on_collection not in gc.callbacks:
            gc.callbacks.append(_on_collection)
        stop = threading.Event()
        thread = threading.Thread(
            target=_flush_loop, args=(count, stop), name="gc-counters", daemon=True,
        )
        thread.start()
        _flusher = (thread, stop)
    return gc.get_threshold()


def untune():
    """Undo ``tune_for_worker`` (tests)."""
    global _flusher
    if _on_collection in gc.callbacks:
        gc.callbacks.remove(_on_collection)
    if _flusher is not None:
        _flusher[1].set()
        _flusher = None
    gc.unfreeze()
