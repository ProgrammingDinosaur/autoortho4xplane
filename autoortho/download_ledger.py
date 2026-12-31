"""What each downloaded image was for, and whether it came down before.

The Downloaded row of the plan for 3.6.0 (docs/developer/
orthostreamxp-gap-plan.md): on ref1 we downloaded 39.8k images more than
OrthoStreamXP, and about 15.6k of them are not explained. getortho counts
every finished download by the path that queued it (its *purpose*) and its
zoom (``dl_chunks:<purpose>:z<zoom>``, ``dl_bytes:<purpose>:z<zoom>``), and
feeds :class:`DownloadLedger`, which answers the rest:

* :meth:`DownloadLedger.note_downloaded` keeps one bit per image of each
  texture and says when an image comes down a second time in the session
  (a refetch, ``dl_redownload_*``);
* getortho counts the downloads of an image whose four images one zoom finer
  were already in memory or in the image store when it started
  (``dl_derivable_chunks``, ``dl_derivable_bytes``, and the same with
  ``:<purpose>:z<zoom>``): it could have been made by halving those
  (:func:`finer_keys`; OrthoStreamXP gap plan, item 10);
* :meth:`DownloadLedger.settle` sorts the downloads of a texture X-Plane has
  left alone for ``idle_s`` (no download, no read) by how X-Plane used their
  level (``dl_class_chunks:<class>``, ``dl_class_bytes:<class>`` and
  ``dl_class_chunks:<class>:<purpose>``):

  - ``wanted``: X-Plane read that level, or it is the texture's base level
    and X-Plane read a coarser one (those are halved from the base);
  - ``skipped``: coarser than the finest level it read, never read itself;
  - ``too_fine``: finer than every level it read;
  - ``unread``: it read no level of the texture;
  - ``below_base``: coarser than the base level and not read (the ZL12 of
    an 8192 px texture: since 3.6.0 the base level is the load level,
    getortho's ``_base_level``, so these are only fetched with
    ``AO_ZL12_BASE=1``);
  - ``no_level``: the zoom of the texture's level 0 was never known.

  A read that only shows the end of the file (Windows reads the last 16
  pages ahead, read_pattern.py) is not placed by the read classifier, and
  X-Plane's own read of a level inside those pages is then answered from
  Windows' cache and never seen: most ZL18 airport textures, read at level
  4, were counted ``unread``. Such a read is noted as a *tail* read of the
  level after the one it starts in (:meth:`DownloadLedger.note_wanted` with
  ``tail``), which stands for the levels read only when the texture has no
  placed read.

  With AO_DL_LEVEL_STATS=1, dl_unused_bytes:<class>:<purpose>:l<level>
  splits non-wanted bytes by dispatch source and texture level at settle.
  These are historical observations, not necessarily avoidable downloads.

  After a settle the counts start again but the bits and the levels read
  stay, so a later refetch of the texture is still seen.

A texture is keyed ``(row, col, file zoom)``, as the prefetch ledger keys it:
its file name's numbers, without the maptype. It spans 16 x 16 images at the
file zoom. Level ``n`` of a texture is the zoom of its level 0 minus ``n``.

Statistics only: nothing here changes what is downloaded. The module is pure
(no getortho import, every method takes the time) so tests need no tile
cacher. ``AO_DOWNLOAD_LEDGER=0`` turns the accounting off (default on).
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from functools import lru_cache
from typing import Dict, Hashable, Optional, Tuple


def _env_flag(name, default):
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


# Internal switch, no user option: AO_DOWNLOAD_LEDGER=0 turns it off.
ENABLED = _env_flag("AO_DOWNLOAD_LEDGER", True)

# Images per side of a texture at its file zoom.
GRID = 16
# The coarsest level X-Plane reads first (paging_model.BASE_LEVEL), and the
# base level of a texture whose download did not say its own.
BASE_LEVEL = 4
# Levels of tail reads are kept in the wanted mask this many bits up.
TAIL_SHIFT = 32
_LEVEL_MASK = (1 << TAIL_SHIFT) - 1
# Textures remembered, each about 200 bytes plus 32 bytes to 2 KB of bits
# per zoom downloaded: a few MB at most.
MAX_KEYS = 20000
# Textures read before any of their images came down.
MAX_READ_KEYS = 20000
# A texture is settled after this long with no download and no read.
IDLE_S = 600.0
# Bitmaps for zooms more than this many above the file zoom are not kept
# (32 KB each from 6 on): such an image is counted as outside the texture.
MAX_ZOOM_ABOVE_FILE = 5

CLASSES = ("wanted", "skipped", "too_fine", "unread", "below_base", "no_level")

# Upper bounds of the chunk latency histogram, in milliseconds.
LATENCY_BOUNDS_MS = (100, 250, 500, 1000, 2000, 4000, 8000, 16000, 32000)
_LATENCY_LABELS = tuple(f"le{bound}" for bound in LATENCY_BOUNDS_MS)
_LATENCY_OVER = f"gt{LATENCY_BOUNDS_MS[-1]}"

Key = Tuple[int, int, int]


@lru_cache(maxsize=8192)
def key_from_tile_id(tile_id) -> Optional[Key]:
    """``(row, col, file zoom)`` of a tile id ``row_col_maptype_zoom``, else None."""
    if not tile_id:
        return None
    parts = str(tile_id).split("_")
    if len(parts) < 3:
        return None
    try:
        return (int(parts[0]), int(parts[1]), int(parts[-1]))
    except ValueError:
        return None


def top_zoom_from_width(tilename_zoom, width) -> int:
    """Zoom of a texture's level 0 from its level-0 width in pixels.

    16 images of 256 px at the file zoom make 4096 px: 8192 px is one zoom
    finer, 2048 px one coarser.
    """
    images = max(1, int(width) // 256)
    return int(tilename_zoom) + (images.bit_length() - 1) - 4


def url_host(url) -> str:
    """The host of ``url``, lower case, without port; ``unknown`` without one."""
    if not url:
        return "unknown"
    text = str(url)
    rest = text.partition("://")[2] or text
    host = rest.partition("/")[0].partition("?")[0].rpartition("@")[2]
    return host.partition(":")[0].lower() or "unknown"


def latency_bucket(ms) -> str:
    """The histogram bucket of a latency in milliseconds: ``le<bound>`` or ``gt32000``."""
    for bound, label in zip(LATENCY_BOUNDS_MS, _LATENCY_LABELS):
        if ms <= bound:
            return label
    return _LATENCY_OVER


def finer_keys(col, row) -> Tuple[Tuple[int, int], ...]:
    """``(col, row)`` of the four images one zoom finer covering an image."""
    col, row = 2 * int(col), 2 * int(row)
    return ((col, row), (col + 1, row), (col, row + 1), (col + 1, row + 1))


def levels_read(mask) -> int:
    """The levels read of a wanted mask: its placed reads, else its tail reads."""
    mask = int(mask)
    return (mask & _LEVEL_MASK) or (mask >> TAIL_SHIFT)


def grid_index(key: Key, zoom, col, row) -> Optional[Tuple[int, int]]:
    """``(bit index, images per side)`` of image ``(col, row)`` at ``zoom`` in
    texture ``key``, or None when it lies outside the texture."""
    trow, tcol, tzoom = key
    shift = int(zoom) - int(tzoom)
    if shift > MAX_ZOOM_ABOVE_FILE:
        return None
    if shift >= 0:
        side = GRID << shift
        ox, oy = tcol << shift, trow << shift
    else:
        side = max(1, GRID >> -shift)
        ox, oy = tcol >> -shift, trow >> -shift
    dx, dy = int(col) - ox, int(row) - oy
    if 0 <= dx < side and 0 <= dy < side:
        return dy * side + dx, side
    return None


def classify(top_zoom, zoom, wanted: int, base_level: int = BASE_LEVEL) -> str:
    """How X-Plane used the level of images at ``zoom`` (see the module doc).

    ``wanted``: a bit mask of the levels X-Plane read (bit n: level n).
    """
    if top_zoom is None:
        return "no_level"
    level = int(top_zoom) - int(zoom)
    read = level >= 0 and bool((wanted >> level) & 1)
    if level > base_level and not read:
        return "below_base"
    if not wanted:
        return "unread"
    if read:
        return "wanted"
    if level == base_level and wanted >> level:
        # A coarser level was read: it is halved from this one.
        return "wanted"
    finest = (wanted & -wanted).bit_length() - 1
    if level > finest:
        return "skipped"
    return "too_fine"


def _add(out: Dict[str, int], name: str, n: int) -> None:
    if n:
        out[name] = out.get(name, 0) + n


class CounterBuffer:
    """Counters summed here and handed out at most every ``every_s``.

    A download bumps half a dozen counters whose names vary with purpose,
    zoom, lane, phase and host. Sent one download at a time they would fill
    the stats batcher's buffer (flushed early at 200 names) faster and cost
    the parent more calls; summed here they cost a dict update each.
    """

    def __init__(self, every_s: float = 5.0):
        self.every_s = float(every_s)
        self._lock = threading.Lock()
        self._counts: Dict[str, int] = {}
        self._drained_at = float("-inf")

    def add(self, items: Dict[str, int], now: float) -> Optional[Dict[str, int]]:
        """Add ``items``. Returns everything summed so far when ``every_s``
        has passed since the last hand-out (which empties the buffer), else
        None."""
        with self._lock:
            counts = self._counts
            for name, n in items.items():
                counts[name] = counts.get(name, 0) + n
            if now - self._drained_at < self.every_s:
                return None
            self._drained_at = now
            self._counts = {}
        return counts

    def drain(self, now: Optional[float] = None) -> Dict[str, int]:
        """Everything summed so far, emptying the buffer."""
        with self._lock:
            counts, self._counts = self._counts, {}
            if now is not None:
                self._drained_at = now
        return counts


class _Entry:
    __slots__ = ("top_zoom", "wanted", "last_seen", "bitmaps", "pending", "base")

    def __init__(self, top_zoom, wanted, now):
        self.top_zoom = top_zoom
        # Bit n set: X-Plane read level n; bit TAIL_SHIFT + n: a tail read
        # stands for level n (see the module doc).
        self.wanted = wanted
        self.last_seen = now            # last download or read
        self.bitmaps = {}               # zoom -> bytearray, a bit per image
        self.pending = {}               # zoom -> counts, purpose counts, optional bytes
        self.base = None                # the texture's base level, if known


class DownloadLedger:
    """A bounded record of the images downloaded per texture, for the session."""

    def __init__(
        self,
        max_keys: int = MAX_KEYS,
        idle_s: float = IDLE_S,
        base_level: int = BASE_LEVEL,
        max_read_keys: int = MAX_READ_KEYS,
        level_stats: Optional[bool] = None,
    ):
        self.level_stats = (_env_flag("AO_DL_LEVEL_STATS", False)
                            if level_stats is None else level_stats)
        self.max_keys = max(1, int(max_keys))
        self.idle_s = float(idle_s)
        self.base_level = int(base_level)
        self.max_read_keys = max(1, int(max_read_keys))
        self._lock = threading.Lock()
        # Oldest activity first: settle stops at the first texture still busy.
        self._entries: "OrderedDict[Hashable, _Entry]" = OrderedDict()
        # Levels read of textures none of whose images came down yet:
        # key -> (wanted mask, top zoom). Taken over by the first download.
        self._reads: "OrderedDict[Hashable, Tuple[int, Optional[int]]]" = OrderedDict()
        # Classes of textures dropped for room before they settled, and the
        # count of those drops, handed out by the next settle.
        self._carry: Dict[str, int] = {}
        self._pending_chunks = 0

    def __len__(self):
        with self._lock:
            return len(self._entries)

    def __contains__(self, key):
        with self._lock:
            return key in self._entries

    def pending_chunks(self) -> int:
        """Downloads not settled yet."""
        return self._pending_chunks

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._reads.clear()
            self._carry = {}
            self._pending_chunks = 0

    # -- notes ------------------------------------------------------------

    def note_downloaded(
        self, key, top_zoom, zoom, col, row, nbytes, purpose, now, base_level=None
    ):
        """Image ``(col, row)`` at ``zoom`` of texture ``key`` came down.

        ``base_level``: the texture's base level (getortho's
        ``_base_level``), else the ledger's.

        True: it had come down before in this session (a refetch). False:
        the first time. None: it lies outside the texture (not counted).
        """
        zoom = int(zoom)
        where = grid_index(key, zoom, col, row)
        if where is None:
            return None
        index, side = where
        purpose = str(purpose or "unknown")
        nbytes = int(nbytes or 0)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = self._new_entry_locked(key, now)
            else:
                self._entries.move_to_end(key)
            if top_zoom is not None:
                entry.top_zoom = int(top_zoom)
            if base_level is not None:
                entry.base = int(base_level)
            entry.last_seen = now
            bitmap = entry.bitmaps.get(zoom)
            if bitmap is None:
                bitmap = entry.bitmaps[zoom] = bytearray((side * side + 7) >> 3)
            byte, bit = index >> 3, 1 << (index & 7)
            seen = bool(bitmap[byte] & bit)
            bitmap[byte] |= bit
            pending = entry.pending.get(zoom)
            if pending is None:
                pending = entry.pending[zoom] = [0, 0, {}]
            pending[0] += 1
            pending[1] += nbytes
            purposes = pending[2]
            purposes[purpose] = purposes.get(purpose, 0) + 1
            if self.level_stats:
                if len(pending) == 3:
                    pending.append({})
                _add(pending[3], purpose, nbytes)
            self._pending_chunks += 1
        return seen

    def note_wanted(self, key, level, top_zoom, now, tail=False) -> None:
        """X-Plane read level ``level`` of texture ``key``. ``tail``: a read
        of the file's end stands for that level (see the module doc)."""
        level = int(level)
        if not 0 <= level < TAIL_SHIFT:
            return
        bit = 1 << (level + (TAIL_SHIFT if tail else 0))
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                entry.wanted |= bit
                if top_zoom is not None:
                    entry.top_zoom = int(top_zoom)
                entry.last_seen = now
                self._entries.move_to_end(key)
                return
            mask, known = self._reads.pop(key, (0, None))
            self._reads[key] = (
                mask | bit,
                known if top_zoom is None else int(top_zoom),
            )
            while len(self._reads) > self.max_read_keys:
                self._reads.popitem(last=False)

    def _new_entry_locked(self, key, now):
        wanted, top_zoom = self._reads.pop(key, (0, None))
        entry = _Entry(top_zoom, wanted, now)
        self._entries[key] = entry
        while len(self._entries) > self.max_keys:
            _old_key, old = self._entries.popitem(last=False)
            if old.pending:
                self._classify_locked(old, self._carry)
            _add(self._carry, "dl_ledger_evicted_keys", 1)
        return entry

    # -- settling ---------------------------------------------------------

    def settle(self, now, idle_s=None, final=False) -> Dict[str, int]:
        """Classify the downloads of textures idle for ``idle_s`` (all of them
        when ``final``). Returns the counter increments."""
        idle_s = self.idle_s if idle_s is None else float(idle_s)
        out: Dict[str, int] = {}
        with self._lock:
            if self._carry:
                out, self._carry = self._carry, {}
            for entry in self._entries.values():  # oldest activity first
                if not final and now - entry.last_seen < idle_s:
                    break
                if entry.pending:
                    self._classify_locked(entry, out)
        return out

    def _classify_locked(self, entry, out):
        base = self.base_level if entry.base is None else entry.base
        wanted = levels_read(entry.wanted)
        for zoom, pending in entry.pending.items():
            chunks, nbytes, purposes = pending[:3]
            cls = classify(entry.top_zoom, zoom, wanted, base)
            _add(out, f"dl_class_chunks:{cls}", chunks)
            _add(out, f"dl_class_bytes:{cls}", nbytes)
            for purpose, n in purposes.items():
                _add(out, f"dl_class_chunks:{cls}:{purpose}", n)
            if self.level_stats and cls != "wanted":
                label = "unknown" if entry.top_zoom is None else f"l{entry.top_zoom - zoom}"
                for purpose, size in pending[3].items():
                    _add(out, f"dl_unused_bytes:{cls}:{purpose}:{label}", size)
            self._pending_chunks -= chunks
        entry.pending = {}
