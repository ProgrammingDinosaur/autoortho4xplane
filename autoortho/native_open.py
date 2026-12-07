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

No getortho and no FUSE here: the mount passes in what is needed.
"""
from __future__ import annotations

import threading
from collections import OrderedDict, deque
from typing import Callable, Dict, List, NamedTuple, Optional

ROWS_MAX = 65536  # the native table's size (AOFAST_ROWS)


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
    tier: str  # "direct" or "partial", for the read trace


class ReadyTable:
    def __init__(self, native, probe: Callable[[Texture], Optional[tuple]],
                 known_max: int = ROWS_MAX):
        """``probe(texture)`` says whether the cache can serve a texture now:
        ``(size, tier)``, or None."""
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

    # -- from the cache, on any thread -------------------------------------

    def entry_stored(self, key: str) -> None:
        if key in self._known:  # a dict lookup: no lock on the store's thread
            self._stored.append(key)

    def entry_gone(self, key: str) -> None:
        texture = self._known.get(key)
        if texture is not None:
            with self._lock:
                self._drop(texture.path)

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
        """Put textures the cache stored since; returns how many."""
        put = 0
        for _ in range(limit):
            try:
                key = self._stored.popleft()
            except IndexError:
                break
            texture = self._known.get(key)
            if texture is None or texture.path in self._id_of:
                continue
            found = self._probe(texture)
            if found is not None:
                put += self._put(texture, *found)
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
            row_id = self._id_of.get(texture.path)
            row = Row(texture, int(size), tier)
            if row_id is not None:
                if self._rows.get(row_id) == row:
                    return True
                self._drop(texture.path)
            row_id = self._next_id
            self._next_id = row_id % 0xFFFFFFFF + 1  # 32 bits, never 0
            self._rows[row_id] = row
            if not self._native.ready_put(texture.path, row.size, row_id):
                del self._rows[row_id]
                return False
            self._id_of[texture.path] = row_id
            return True

    def _drop(self, path: str) -> None:
        row_id = self._id_of.pop(path, None)
        if row_id is not None:
            self._native.ready_drop(path)
            self._retired.append(row_id)

    def clear(self) -> None:
        with self._lock:
            self._native.ready_clear()
            self._retired.extend(self._id_of.values())
            self._id_of.clear()
            self._known.clear()
            self._stored.clear()

    def __len__(self) -> int:
        return len(self._id_of)
