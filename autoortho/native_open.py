"""The Python half of the native open (ready share plan, step 1c).

X-Plane opens a texture about seven times for each time it reads it. With the
native open (``[streaming] native_open``) ``aopipeline/aofast.c`` answers
``getattr``, ``open`` and ``release`` of the textures in its ready table, and
Python hears of an open only when it reads.

:class:`ReadyTable` decides which paths are in that table. A row promises one
thing, the file's size: the first read of an open checks everything else, as an
open in Python does. So a row may be stale in any other way at no cost, and is

* put when an open in Python was served from the cache file, and when the cache
  stores a texture X-Plane asked for before;
* dropped when the cache entry goes, and when a first read found it could not
  be served;
* cleared, all of them, when a setting changes that a texture's size depends on.

Paths are the ones X-Plane used: a scenery's files keep the name of the map
they were made with, whatever map is chosen, so a path cannot be made from a
cache entry.

A *cold* row (OrthoStreamXP gap plan, opens) is put for a texture before
anything is cached for it: for the texture a ``.ter`` X-Plane opened names,
and for one an open in Python found nothing to serve from. Its size follows
from the name and the settings, and its first read opens a live tile. It
becomes a served row when the cache stores the texture, and a served row whose
entry went becomes cold again. They are bounded below the table's size.

No getortho and no FUSE here: the mount passes in what is needed.
"""
from __future__ import annotations

import os
import threading
from collections import OrderedDict, deque
from typing import Callable, Dict, List, NamedTuple, Optional

ROWS_MAX = 65536  # the native table's size (AOFAST_ROWS)


def _cold_rows_from(environ) -> bool:
    return str(environ.get("AO_NATIVE_COLD_ROWS", "1")).strip() != "0"


# Cold rows ride on the native open. AO_NATIVE_COLD_ROWS=0 turns them off: an
# internal switch, read once.
COLD_ROWS = _cold_rows_from(os.environ)
COLD_TIER = "live"        # a cold row's tier: its first read opens a live tile
COLD_HEADROOM = 4096      # rows cold rows leave free, for served textures
COLD_PER_TICK = 4096      # cold rows the drain puts at most per tick
COLD_PENDING_MAX = 32768  # .ter paths a mount keeps until the drain reads them


def cold_queue() -> "deque[str]":
    """Where a mount keeps the paths of the ``.ter`` files X-Plane opened
    until the drain puts the cold rows of their textures."""
    return deque(maxlen=COLD_PENDING_MAX)


def texture_of_terrain(ter_path: str, name: str) -> Optional[str]:
    """The path of the texture ``name`` beside the ``terrain`` folder of
    ``ter_path`` (``../textures/<name>.dds``, as a ``.ter`` names it), or
    None when the ``.ter`` is not in one."""
    head, sep, _tail = ter_path.rpartition("/terrain/")
    if not sep:
        return None
    return f"{head}/textures/{name}.dds"


class Texture(NamedTuple):
    """One path X-Plane asked for, and the cache entry that would serve it."""

    path: str
    row: int
    col: int
    maptype: str  # as in the cache entry
    zoom: int     # in the file's name
    max_zoom: int
    key: str      # the cache's key of that entry


class Row(NamedTuple):
    texture: Texture
    size: int
    tier: str  # "direct", "partial" or "live" (cold), for the read trace


class ReadyTable:
    def __init__(self, native, probe: Callable[[Texture], Optional[tuple]],
                 known_max: int = ROWS_MAX, rows_max: int = ROWS_MAX,
                 cold_rows: Optional[bool] = None):
        """``probe(texture)`` says whether the cache can serve a texture now:
        ``(size, tier)``, or None. ``cold_rows``: None follows
        :data:`COLD_ROWS`."""
        self._native = native
        self._probe = probe
        self._lock = threading.RLock()
        self._rows: Dict[int, Row] = {}
        self._id_of: Dict[str, int] = {}  # path -> its row's id
        self._next_id = 1
        # Paths X-Plane asked for, by cache key: what a store may make ready.
        self._known: "OrderedDict[str, Texture]" = OrderedDict()
        self._known_max = known_max
        self._stored: "deque[str]" = deque(maxlen=known_max)
        # Rows dropped since the last drain of notes: a note may name them.
        self._retired: List[int] = []
        self._retiring: List[int] = []
        self._signature = None
        self.cold_rows = COLD_ROWS if cold_rows is None else bool(cold_rows)
        self._rows_max = rows_max
        # Cold rows keep the table below this, so served textures find room.
        self._cold_max = (
            rows_max - COLD_HEADROOM if rows_max > 2 * COLD_HEADROOM else rows_max // 2
        )
        # Paths whose row is cold, oldest first: the first dropped for room.
        self._cold: "OrderedDict[str, None]" = OrderedDict()
        # Rows of entries the cache dropped, put back cold by the drain.
        self._gone: "deque[tuple]" = deque(maxlen=known_max)
        self._counts = dict.fromkeys(
            ("cold_puts", "cold_refused", "cold_upgrades", "cold_downgrades", "cold_evicted"), 0
        )

    # -- from the mount's opens --------------------------------------------

    def note_asked(self, texture: Texture) -> None:
        """X-Plane opened this path and it was not ready."""
        with self._lock:
            self._known[texture.key] = texture
            self._known.move_to_end(texture.key)
            while len(self._known) > self._known_max:
                self._known.popitem(last=False)

    def note_served(self, texture: Texture, size: int, tier: str, settings) -> bool:
        """An open in Python was served from the cache file: the next ones
        need not come here. ``settings`` is the signature from before that
        open: with another one in use by now, its size may be out of date."""
        with self._lock:
            if settings != self._signature:
                return False
            self.note_asked(texture)
            return self._put(texture, size, tier)

    def note_unservable(self, path: str) -> None:
        """The first read of an open found its texture not servable."""
        with self._lock:
            self._drop(path)

    def note_cold(self, texture: Texture, size: int, settings) -> bool:
        """Nothing is cached for this texture yet (or nothing an open could
        use): a cold row promises the size its name and ``settings`` give,
        and its first read opens a live tile. True when the path has a row
        now, a served one left as it is."""
        if not self.cold_rows:
            return False
        with self._lock:
            if settings != self._signature:
                self._counts["cold_refused"] += 1
                return False
            self.note_asked(texture)
            if texture.path in self._id_of:
                return True
            while self._cold and len(self._id_of) >= self._cold_max:
                self._drop_oldest_cold()
            if len(self._id_of) < self._cold_max and self._put(texture, size, COLD_TIER):
                self._counts["cold_puts"] += 1
                return True
            self._counts["cold_refused"] += 1
            return False

    def is_cold(self, path: str) -> bool:
        return path in self._cold

    def has_row(self, path: str) -> bool:
        return path in self._id_of

    def cold_count(self) -> int:
        return len(self._cold)

    def counts(self) -> Dict[str, int]:
        """The cold rows' counters, since the start."""
        with self._lock:
            return dict(self._counts)

    # -- from the cache, on any thread -------------------------------------

    def entry_stored(self, key: str) -> None:
        if key in self._known:  # a dict lookup: no lock on the store's thread
            self._stored.append(key)

    def entry_gone(self, key: str) -> None:
        texture = self._known.get(key)
        if texture is not None:
            with self._lock:
                row_id = self._id_of.get(texture.path)
                row = self._rows.get(row_id) if row_id is not None else None
                if row is not None and row.tier == COLD_TIER:
                    return  # it promised only its size, which still holds
                self._drop(texture.path)
                if row is not None and self.cold_rows:
                    # Back as a cold row on the drain (take_gone): no put in
                    # native code on the cache's thread.
                    self._gone.append((row.texture, row.size, self._signature))

    # -- from the drain, ten times a second --------------------------------

    def use_settings(self, signature) -> bool:
        """``signature`` is everything a texture's size depends on. True when
        it changed, and the table is empty."""
        if signature == self._signature:
            return False
        with self._lock:
            self.clear()
            self._signature = signature
        return True

    def take_stored(self, limit: int = 256) -> int:
        """Put textures the cache stored since, over their cold rows too;
        returns how many."""
        put = 0
        for _ in range(limit):
            try:
                key = self._stored.popleft()
            except IndexError:
                break
            texture = self._known.get(key)
            if texture is None:
                continue
            cold = texture.path in self._cold
            if not cold and texture.path in self._id_of:
                continue
            found = self._probe(texture)
            if found is not None and self._put(texture, *found):
                put += 1
                if cold:
                    with self._lock:
                        self._counts["cold_upgrades"] += 1
        return put

    def take_gone(self, limit: int = COLD_PER_TICK) -> int:
        """Put back, cold, the rows of entries the cache dropped since: their
        size still holds, and their first read opens a live tile."""
        put = 0
        for _ in range(limit):
            try:
                texture, size, signature = self._gone.popleft()
            except IndexError:
                break
            with self._lock:
                if texture.path in self._id_of:
                    continue  # stored again, or opened in Python meanwhile
                if self.note_cold(texture, size, signature):
                    self._counts["cold_downgrades"] += 1
                    put += 1
        return put

    def row(self, row_id: int) -> Optional[Row]:
        return self._rows.get(row_id)

    def notes_drained(self) -> None:
        """Every note from before the last call has been handled: rows
        dropped before it are forgotten."""
        with self._lock:
            for row_id in self._retiring:
                self._rows.pop(row_id, None)
            self._retiring, self._retired = self._retired, []

    # -- rows ---------------------------------------------------------------

    def _put(self, texture: Texture, size: int, tier: str) -> bool:
        with self._lock:
            old_id = self._id_of.get(texture.path)
            row = Row(texture, int(size), tier)
            if old_id is not None and self._rows.get(old_id) == row:
                return True
            if (old_id is None and tier != COLD_TIER and self._cold
                    and len(self._id_of) >= self._rows_max):
                self._drop_oldest_cold()  # a served texture before a cold one
            row_id = self._next_id
            self._next_id = row_id % 0xFFFFFFFF + 1  # 32 bits, never 0
            self._rows[row_id] = row
            # Native code changes a path's row in place: no open meanwhile
            # misses it. The old id stays known until its notes are read.
            if not self._native.ready_put(texture.path, row.size, row_id):
                del self._rows[row_id]
                if old_id is not None:
                    self._drop(texture.path)
                return False
            if old_id is not None:
                self._retired.append(old_id)
            self._id_of[texture.path] = row_id
            if tier == COLD_TIER:
                self._cold[texture.path] = None
            else:
                self._cold.pop(texture.path, None)
            return True

    def _drop(self, path: str) -> None:
        row_id = self._id_of.pop(path, None)
        self._cold.pop(path, None)
        if row_id is not None:
            self._native.ready_drop(path)
            self._retired.append(row_id)

    def _drop_oldest_cold(self) -> None:
        self._drop(next(iter(self._cold)))
        self._counts["cold_evicted"] += 1

    def clear(self) -> None:
        with self._lock:
            self._native.ready_clear()
            self._retired.extend(self._id_of.values())
            self._id_of.clear()
            self._known.clear()
            self._stored.clear()
            self._cold.clear()
            self._gone.clear()

    def __len__(self) -> int:
        return len(self._id_of)
