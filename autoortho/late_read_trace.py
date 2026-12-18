"""Opt-in diagnostics for the image to row path. All times are monotonic.

Only numbers and short outcome names are retained. A recent failure for the
same image can be relevant after the original tile was closed, but it is not
evidence of ownership. Keep the owner sequence on every attempt.
"""

import itertools
import threading
import time
from collections import OrderedDict, deque


class LateReadTrace:
    def __init__(self, clock=time.monotonic, limit=4096, samples=256):
        self.clock = clock
        self.limit = limit
        self.samples = {False: samples, True: min(32, samples)}
        self.lock = threading.Lock()
        self.sequence = itertools.count(1)
        self.images = OrderedDict()
        self.rows = OrderedDict()
        self.affected = set()

    def _put(self, table, key, value):
        table[key] = value
        table.move_to_end(key)
        if len(table) > self.limit:
            table.popitem(last=False)

    def queued(self, chunk):
        # One owner across retries and coalesced requests.
        if not hasattr(chunk, "_trace_owner"):
            chunk._trace_owner = next(self.sequence)
        chunk._trace_queue = self.clock()

    def promoted(self, chunk):
        chunk._trace_promotion = self.clock()

    def attempt(self, chunk, sent, started, outcome, delay):
        now = self.clock()
        # Keep slow or unsuccessful attempts beyond the chunk's lifetime.
        queued = getattr(chunk, "_trace_queue", sent)
        record = (
            getattr(chunk, "_trace_owner", None), getattr(chunk, "_trace_plan", None),
            queued, sent, started, now, getattr(chunk, "_trace_promotion", None),
            outcome, delay, bool(chunk.ready.is_set() and chunk.data),
        )
        if outcome == "ok" and now - queued < 0.25:
            return
        chunk._trace_last = record
        with self.lock:
            history = self.images.get(chunk.chunk_id, deque(maxlen=3))
            history.append(record)
            self._put(self.images, chunk.chunk_id, history)

    def built(self, tile, first, last, outcome, timer):
        record = (self.clock(), outcome, timer.lane,
                  {k: round(v * 1e6) for k, v in timer.stages.items()})
        with self.lock:
            for row in range(first, last + 1):
                self._put(self.rows, (getattr(tile, "_trace_instance", tile.id), tile.max_zoom, row), record)

    def read(self, tile, start, end, served, began, elapsed_us, bump, log, starting=False):
        affected = served in ("standin", "flat")
        if not affected and elapsed_us < 100_000:
            return
        with self.lock:
            key = (tile.id, tile.max_zoom)
            if affected and key not in self.affected and len(self.affected) < self.limit:
                self.affected.add(key)
                bump("late_distinct_textures")
            if self.samples[bool(starting)] <= 0:
                return
            self.samples[bool(starting)] -= 1
        mm = tile.dds.mipmap_list[0]
        width = max(1, mm.length // tile.chunks_per_col)
        lo, hi = max(start, mm.startpos), min(end, mm.endpos)
        rows = range((lo - mm.startpos) // width, (hi - mm.startpos + width - 1) // width)
        grid = tile.chunks.get(tile.max_zoom)
        details = []
        for row in rows:
            with self.lock:
                built = self.rows.get((getattr(tile, "_trace_instance", tile.id), tile.max_zoom, row))
            missing = ready = 0
            samples = []
            if grid is not None:
                for col in range(grid.col, grid.col + grid.width):
                    chunk = grid.peek(col, grid.row + row)
                    if chunk is None:
                        continue
                    present = bool(chunk.ready.is_set() and chunk.data)
                    ready += int(present)
                    missing += int(not present)
                    with self.lock:
                        attempts = tuple(self.images.get(chunk.chunk_id, ()))
                    last = getattr(chunk, "_trace_last", None)
                    if last and last not in attempts:
                        attempts += (last,)
                    if attempts or not present:
                        samples.append((present, col, chunk.row,
                                        getattr(chunk, "_trace_owner", None),
                                        getattr(chunk, "_trace_queue", None),
                                        getattr(chunk, "_trace_sent", None),
                                        getattr(chunk, "_trace_promotion", None), attempts))
            # Missing first, then the latest completion. Never materialize
            # a chunk or open a cache file just to explain a read.
            samples.sort(key=lambda s: (s[0], -s[-1][-1][5] if s[-1] else 0))
            details.append((row, built, ready, missing, samples[:3]))
            if len(details) >= 4:
                break
        log.info("Late read tile=%s target=%s offset=%s end=%s kind=%s "
                 "began=%s us=%s rows=%s", tile.id, tile.max_zoom, start,
                 end, served, began, elapsed_us, details)
