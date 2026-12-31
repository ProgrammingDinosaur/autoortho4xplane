"""Packed chunk store: imagery chunks in SQLite instead of one file each.

Performance plan, item 3. Every downloaded chunk used to be its own file,
``{col}_{row}_{zoom}_{maptype}.jpg``, all in one folder (close to a million on
a well-used PC). Each write cost a temp file and a rename, mostly kernel time,
before the antivirus looked at the new file; each texture read was 16 to 1,024
opens; NTFS rounded every file up to whole clusters; and cache maintenance
walked a folder of a million entries.

Layout
------
``<cache_dir>/chunks/<band>.sqlite``, one database per 10 degree square, the
same bands the DDS cache folders use (``+60-010``). A band keeps each file to a
few gigabytes, lets eviction and a damaged file affect one region, and a flight
touches one to four of them. Each holds::

    chunks(id INTEGER PRIMARY KEY, status INTEGER, data BLOB, fetched INTEGER)
    maptypes(id INTEGER PRIMARY KEY, name TEXT UNIQUE)

``id`` packs the map type's number in the band, the zoom and the Morton code of
the chunk's column and row (``row_id``). A texture's chunks are an aligned
square, so they are one contiguous id range and reading them is one range scan
of the table itself.

The plan proposed ``PRIMARY KEY (maptype, z, m) WITHOUT ROWID`` with 16 KB
pages. Measured on 100,000 real chunks (9 KB on average), that layout spilled
every chunk above about 4 KB into a mostly empty overflow page: 1.46 GB on disk
for 0.9 GB of imagery. A WITHOUT ROWID table is an index b-tree, whose rows may
hold only about a quarter of a page before overflowing. A rowid table with 4 KB
pages packs overflow pages end to end: 1.09 times the imagery (see
``_PAGE_SIZE``).

``status`` holds what the row is (``STATUS_DATA``, ``STATUS_NO_IMAGERY``: the
provider said it has nothing there, kept so the sea is not asked for again)
and ``FLAG_KEEP`` for rows eviction must skip (the low-zoom base, kept
imagery). Triggers keep exact byte totals in ``meta``.

Writes are queued and committed by one writer thread in batches (up to
``batch_rows`` chunks or ``batch_seconds``, whichever comes first). A queued
chunk is readable from the pending map until its batch commits.

With a write policy (``configure_write_policy``, set once at startup), a
downloaded image put with a ``hold`` waits ``delay_s`` in the pending map
before it is written. Once the texture level it belongs to is saved, the
caller ``consume``s it: it is never written, and a row already written is
deleted unless kept. At the end of its window an image nothing consumed is
written (``HOLD_PERSIST``) or dropped (``HOLD_DROP``, unless the policy's
predicate keeps it). A ``HOLD_PERSIST`` image is dropped too when the
policy's ``persist_drop_predicate`` gives a reasoned drop (its level is in
the texture's cache file). Kept rows and "no imagery" marks are written at once.
Over the policy's byte cap the oldest held images are written early; only
past twice the cap is a write refused (orthostreamxp-gap-plan.md, B1 and B2).

The store is safe to share between processes (WAL journal, busy timeout): on
macOS each mount runs its own worker. It is not meant for network shares
(SQLite's WAL needs shared memory), which is why the long-term cache, often on
a NAS, stays one file per chunk.

Path API
--------
Much of AutoOrtho names chunks by their old file path. ``read_chunk_path``,
``read_chunk_paths``, ``chunk_path_exists``, ``write_chunk_path`` and
``remove_chunk_path`` take such a path and use the store when it is enabled
(``configure``), else the file. While a folder still holds files of the old
layout (``LEGACY_MARKER``), a miss reads the old file and moves it into the
store.
"""

from __future__ import annotations

import logging
import math
import os
import queue
import sqlite3
import struct
import threading
import time
from collections import OrderedDict, deque
from functools import lru_cache
from typing import Callable, Iterable, Iterator, Optional

if __package__:
    from . import cache_files
else:
    import cache_files

log = logging.getLogger(__name__)

STATUS_DATA = 1
STATUS_NO_IMAGERY = 2
_STATUS_KIND = 3
FLAG_KEEP = 4

# How a held write ends when its window is up and no saved level consumed
# it: written, or dropped (an image fetched ahead that nothing used).
HOLD_PERSIST = "persist"
HOLD_DROP = "drop"


class _DropVerdict:
    """A keep predicate's "drop", with the reason counted beside it."""

    __slots__ = ("reason",)

    def __init__(self, reason):
        self.reason = reason

    def __bool__(self):
        return False

    def __repr__(self):
        return f"DROP({self.reason})"


# The keep predicate's answer for a HOLD_DROP image whose texture level is
# already in its cache file: dropped, and counted as
# ``writes_dropped_saved_level`` / ``bytes_dropped_saved_level`` too.
DROP_SAVED_LEVEL = _DropVerdict("saved_level")
# The same for an image fetched for a read (HOLD_PERSIST: the policy's
# ``persist_drop_predicate``), and for an image of a level consumed before in
# this session that the file holds again (either kind).
DROP_SAVED_LEVEL_READ = _DropVerdict("saved_level_read")
DROP_SAVED_LEVEL_AGAIN = _DropVerdict("saved_level_again")


def is_drop_verdict(verdict) -> bool:
    """Whether a predicate's answer is a drop with its reason."""
    return isinstance(verdict, _DropVerdict)


STORE_DIRNAME = "chunks"
# Present while ``<cache_dir>`` may still hold chunk files of the old layout.
LEGACY_MARKER = "legacy-files-pending"

# 4 KB pages: measured on 30,000 real chunks (9 KB on average), the files took
# 1.09x the imagery (8 KB: 1.16x, 16 KB: 1.45x, 64 KB: 1.21x; one file per chunk
# on NTFS about 1.4x) and a 256-chunk texture read in 2.5 ms (16 KB: 1.7 ms).
# Rows larger than a page go to overflow pages packed end to end.
_PAGE_SIZE = 4096
_BUSY_TIMEOUT_MS = 10_000
# Rows read again after this long have their ``fetched`` time refreshed, so
# eviction drops what has not been used, not what was downloaded first.
_TOUCH_AFTER_SECONDS = 6 * 3600
# WAL frames each band's database appends and checkpoints into the database
# file (fewer-writes round, item 3): every page a commit writes is written
# twice, once to the WAL and once more when SQLite's automatic checkpoint
# (1000 pages, run inside a commit) copies it back. The store makes no
# checkpoint calls of its own, and adding some would change when and how
# often SQLite checkpoints and syncs, so the counts are read, after each
# write transaction, from the wal-index header SQLite keeps in the
# database's "-shm" file (sqlite.org/walformat.html, "The WAL-Index
# Header": native byte order, two copies of 48 bytes, then nBackfill). STATS
# chunk_store_wal_frames_appended, _wal_bytes_appended, _wal_frames_
# checkpointed and _wal_bytes_checkpointed; chunk_store_wal_index_unread
# counts the looks that found no header. Only the first 100 bytes are read:
# SQLite's locks on Windows are byte ranges from offset 120 on, and are held
# per handle there, so opening and closing the file for each look leaves
# them alone. Not so elsewhere: POSIX (fcntl) locks belong to the process,
# and closing any descriptor of a file drops all of the process's locks on
# it, those of SQLite's connections included. There a band keeps one
# descriptor of its "-shm" and reads it with pread; it is closed only once
# the band's connections are (_Band.close, _set_aside). On by default on
# Windows only, until that is proven elsewhere: AO_CHUNK_STORE_WAL_COUNTERS
# =1 turns it on, =0 off.


def _wal_counters_on(environ=os.environ, windows: bool = os.name == "nt") -> bool:
    value = str(environ.get("AO_CHUNK_STORE_WAL_COUNTERS", "")).strip().lower()
    if not value:
        return bool(windows)
    return value not in ("0", "false", "no", "off")


WAL_COUNTERS = _wal_counters_on()


def _miss_memo_seconds(environ=os.environ) -> float:
    """``AO_CHUNK_MISS_MEMO_S``: how long :func:`lookup_chunk_path` trusts an
    earlier read's answer that a chunk is not stored (30 s; 0: not at all).

    A texture's images are looked up together when it asks for them, then
    each alone right before its download: on a cold loading screen 18,000
    queries that found nothing, 1.2 s of the 9 s the worker's Python code ran
    in the burst (ref1load, 2026-12-15). Short, as another process may store
    the chunk meanwhile; it is downloaded again then, nothing worse."""
    try:
        value = float(environ.get("AO_CHUNK_MISS_MEMO_S", "") or 30.0)
    except ValueError:
        value = 30.0
    return value if 0.0 < value <= 600.0 else 0.0


_MISS_MEMO_MAX = 65536  # chunks remembered as not stored, then all forgotten
_WAL_INDEX_VERSION = 3007000
_WAL_INDEX_BYTES = 100
# One descriptor kept open per band and read with pread (see WAL_COUNTERS).
_WAL_KEEP_DESCRIPTOR = os.name != "nt"


def _wal_index_from(read):
    """``(salt, mxFrame, nBackfill, page size)`` from the wal-index header
    ``read()`` gives (its first 100 bytes), or None: not there, not
    initialised, or changing under three looks in a row (its two copies
    differ)."""
    for _look in range(3):
        raw = read()
        if len(raw) < _WAL_INDEX_BYTES:
            return None
        if raw[:48] != raw[48:96]:
            continue  # a writer is changing it
        (version,) = struct.unpack_from("=I", raw, 0)
        if version != _WAL_INDEX_VERSION or raw[12] != 1:
            return None
        (page,) = struct.unpack_from("=H", raw, 14)
        (frames,) = struct.unpack_from("=I", raw, 16)
        (backfill,) = struct.unpack_from("=I", raw, 96)
        return bytes(raw[32:40]), frames, backfill, (65536 if page == 1 else page)
    return None


def _read_wal_index(shm_path: str, fd: Optional[int] = None):
    """The wal-index header of ``shm_path`` (see ``_wal_index_from``): with
    ``fd``, read from that descriptor with pread, which closes nothing;
    without, the file is opened and closed (Windows only: see
    WAL_COUNTERS)."""
    try:
        if fd is not None:
            return _wal_index_from(lambda: os.pread(fd, _WAL_INDEX_BYTES, 0))
        with open(shm_path, "rb") as f:

            def read():
                f.seek(0)
                return f.read(_WAL_INDEX_BYTES)

            return _wal_index_from(read)
    except OSError:
        return None


# A provider's "no imagery here" is trusted this long, then asked again:
# providers add coverage.
NO_IMAGERY_TTL_SECONDS = 30 * 24 * 3600
_IN_BATCH = 400
_BAND_ZOOM = 12
# Upper edges, in seconds, of the age buckets of reads served from the
# database (since the row was written or last touched): ``hits_db_age_*``.
_HIT_AGE_EDGES_S = (120, 600, 3600)
_HIT_AGE_LABELS = tuple(f"lt{edge}s" for edge in _HIT_AGE_EDGES_S) + (
    f"ge{_HIT_AGE_EDGES_S[-1]}s",
)


def _hit_age_label(age_s: float) -> str:
    for edge, label in zip(_HIT_AGE_EDGES_S, _HIT_AGE_LABELS):
        if age_s < edge:
            return label
    return _HIT_AGE_LABELS[-1]

# Row id layout: | maptype number (10 bits) | zoom (5 bits) | Morton (48 bits) |
_MORTON_BITS = 48
_ZOOM_BITS = 5
_MAPTYPE_BITS = 10
_MORTON_MASK = (1 << _MORTON_BITS) - 1
_ZOOM_MASK = (1 << _ZOOM_BITS) - 1
_MAX_ZOOM = 24

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS chunks ("
    " id INTEGER PRIMARY KEY,"
    " status INTEGER NOT NULL,"
    " data BLOB,"
    " fetched INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS chunks_fetched ON chunks(fetched)",
    "CREATE TABLE IF NOT EXISTS maptypes (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE)",
    # Exact byte totals without reading every row: the disk budget asks for
    # them at start, and a band can hold gigabytes.
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL)",
    "INSERT OR IGNORE INTO meta(key, value) VALUES ('data_bytes', 0), ('kept_bytes', 0)",
    "CREATE TRIGGER IF NOT EXISTS chunks_bytes_insert AFTER INSERT ON chunks BEGIN"
    " UPDATE meta SET value = value + COALESCE(length(new.data), 0) WHERE key = 'data_bytes';"
    " UPDATE meta SET value = value + COALESCE(length(new.data), 0)"
    "  WHERE key = 'kept_bytes' AND (new.status & 4) != 0;"
    " END",
    "CREATE TRIGGER IF NOT EXISTS chunks_bytes_delete AFTER DELETE ON chunks BEGIN"
    " UPDATE meta SET value = value - COALESCE(length(old.data), 0) WHERE key = 'data_bytes';"
    " UPDATE meta SET value = value - COALESCE(length(old.data), 0)"
    "  WHERE key = 'kept_bytes' AND (old.status & 4) != 0;"
    " END",
    "CREATE TRIGGER IF NOT EXISTS chunks_bytes_update AFTER UPDATE OF data, status ON chunks BEGIN"
    " UPDATE meta SET value = value - COALESCE(length(old.data), 0)"
    "  + COALESCE(length(new.data), 0) WHERE key = 'data_bytes';"
    " UPDATE meta SET value = value"
    "  - (CASE WHEN (old.status & 4) != 0 THEN COALESCE(length(old.data), 0) ELSE 0 END)"
    "  + (CASE WHEN (new.status & 4) != 0 THEN COALESCE(length(new.data), 0) ELSE 0 END)"
    "  WHERE key = 'kept_bytes';"
    " END",
)

_UPSERT = (
    "INSERT INTO chunks(id, status, data, fetched) VALUES (?, ?, ?, ?)"
    " ON CONFLICT(id) DO UPDATE SET"
    " status = (excluded.status & 3) | ((chunks.status | excluded.status) & 4),"
    " data = excluded.data,"
    " fetched = excluded.fetched"
)


# ---------------------------------------------------------------- key helpers


def _spread(value: int) -> int:
    """Spread the low 32 bits of ``value`` to the even bits of a 64-bit int."""
    value &= 0xFFFFFFFF
    value = (value | (value << 16)) & 0x0000FFFF0000FFFF
    value = (value | (value << 8)) & 0x00FF00FF00FF00FF
    value = (value | (value << 4)) & 0x0F0F0F0F0F0F0F0F
    value = (value | (value << 2)) & 0x3333333333333333
    value = (value | (value << 1)) & 0x5555555555555555
    return value


def _compact(value: int) -> int:
    value &= 0x5555555555555555
    value = (value | (value >> 1)) & 0x3333333333333333
    value = (value | (value >> 2)) & 0x0F0F0F0F0F0F0F0F
    value = (value | (value >> 4)) & 0x00FF00FF00FF00FF
    value = (value | (value >> 8)) & 0x0000FFFF0000FFFF
    value = (value | (value >> 16)) & 0x00000000FFFFFFFF
    return value


def morton(col: int, row: int) -> int:
    """Morton (Z-order) code of a chunk: column bits even, row bits odd."""
    return _spread(int(col)) | (_spread(int(row)) << 1)


def unmorton(code: int) -> tuple[int, int]:
    return _compact(code), _compact(code >> 1)


def row_id(maptype_number: int, zoom: int, col: int, row: int) -> int:
    return (
        (int(maptype_number) << (_MORTON_BITS + _ZOOM_BITS))
        | ((int(zoom) & _ZOOM_MASK) << _MORTON_BITS)
        | (morton(col, row) & _MORTON_MASK)
    )


def split_row_id(value: int) -> tuple[int, int, int, int]:
    """``row_id`` -> ``(maptype_number, zoom, col, row)``."""
    value = int(value)
    col, row = unmorton(value & _MORTON_MASK)
    return (
        value >> (_MORTON_BITS + _ZOOM_BITS),
        (value >> _MORTON_BITS) & _ZOOM_MASK,
        col,
        row,
    )


@lru_cache(maxsize=65_536)
def _band_of_zl12(col12: int, row12: int, zoom: int) -> str:
    n = 2 ** zoom
    lon = col12 / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row12 / n))))
    lat_band = int(math.floor(lat / 10) * 10)
    lon_band = int(math.floor(lon / 10) * 10)
    return f"{lat_band:+03d}{lon_band:+04d}"


def band_for(col: int, row: int, zoom: int) -> str:
    """The 10 degree band a chunk is stored in.

    Taken from the chunk's ZL12 ancestor, so all the chunks of one texture
    (a ZL12 tile holds whole textures at every usual zoom) share a database.
    """
    zoom = int(zoom)
    if zoom > _BAND_ZOOM:
        shift = zoom - _BAND_ZOOM
        return _band_of_zl12(int(col) >> shift, int(row) >> shift, _BAND_ZOOM)
    return _band_of_zl12(int(col), int(row), zoom)


def chunk_file_name(col: int, row: int, zoom: int, maptype: str) -> str:
    """File name of a chunk in the old one-file-per-chunk layout."""
    return f"{int(col)}_{int(row)}_{int(zoom)}_{maptype}.jpg"


def parse_chunk_name(name: str) -> Optional[tuple[int, int, int, str]]:
    """``"{col}_{row}_{zoom}_{maptype}.jpg"`` -> ``(col, row, zoom, maptype)``."""
    return cache_files.legacy_key(os.path.basename(name))


def is_jpeg(data) -> bool:
    return (
        bool(data)
        and len(data) >= 3
        and data[0] == 0xFF
        and data[1] == 0xD8
        and data[2] == 0xFF
    )


def _is_corruption(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.DatabaseError) and not isinstance(
        exc, sqlite3.OperationalError
    ):
        return True
    text = str(exc).lower()
    return any(
        marker in text
        for marker in ("malformed", "not a database", "file is encrypted", "disk image", "corrupt")
    )


# ------------------------------------------------------------------- the band


class _Band:
    """One band's database: a small pool of connections, opened lazily.

    A damaged file is set aside and recreated once no connection uses it, so
    a corrupt band costs misses, never an error to the caller.
    """

    def __init__(self, store: "ChunkStore", name: str):
        self.store = store
        self.name = name
        self.path = os.path.join(store.directory, f"{name}.sqlite")
        self._lock = threading.Lock()
        self._idle: list[sqlite3.Connection] = []
        self._in_use = 0
        self._broken = False
        self._initialized = False
        self._maptypes: dict[str, int] = {}
        self._maptype_names: dict[int, str] = {}
        self.recreated = 0
        # The wal-index header last seen (salt, frames, backfilled), and on
        # POSIX the descriptor of the "-shm" it is read from, with the file
        # it is of ((device, inode)) and those of earlier "-shm" files, closed
        # with the band's connections: see WAL_COUNTERS.
        self._wal_last = None
        self._wal_lock = threading.Lock()
        self._wal_fd: Optional[int] = None
        self._wal_fd_file = None
        self._wal_stale_fds: list = []

    def _connect(self) -> sqlite3.Connection:
        if (not cache_files.directory(self.store.cache_dir)
                or not cache_files.directory(self.store.directory)):
            raise sqlite3.OperationalError("Unsafe chunk store directory")
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = self.path + suffix
            if os.path.lexists(path) and not cache_files.database(path):
                raise sqlite3.OperationalError("Unsafe chunk store file")
        conn = sqlite3.connect(
            self.path,
            timeout=_BUSY_TIMEOUT_MS / 1000.0,
            check_same_thread=False,
            isolation_level=None,
        )
        try:
            conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            if not self._initialized:
                # Page size and auto-vacuum only take effect on a new file,
                # before the journal is switched to WAL.
                conn.execute(f"PRAGMA page_size={_PAGE_SIZE}")
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("PRAGMA journal_mode=WAL")
                for statement in _SCHEMA:
                    conn.execute(statement)
                self._initialized = True
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
        except BaseException:
            # A connection left open keeps a damaged file from being moved.
            conn.close()
            raise
        if WAL_COUNTERS and self._wal_last is None:
            self.note_wal(first=True)
        return conn

    def note_wal(self, first: bool = False) -> None:
        """Count the WAL frames appended and checkpointed since the last look
        (``WAL_COUNTERS``). Within one WAL the frame count and the backfill
        only grow; when SQLite starts the WAL over (new salt), the last one
        had been checkpointed whole first. ``first``: a baseline, nothing
        counted. Never raises."""
        try:
            with self._wal_lock:
                sample = self._wal_sample_locked()
                if sample is None:
                    if not first:
                        self.store._count({"wal_index_unread": 1})
                    return
                salt, frames, backfill, page = sample
                last, self._wal_last = self._wal_last, (salt, frames, backfill)
            if last is None:
                return
            last_salt, last_frames, last_backfill = last
            if salt == last_salt:
                appended = max(0, frames - last_frames)
                checkpointed = max(0, backfill - last_backfill)
            else:
                appended = frames
                checkpointed = max(0, last_frames - last_backfill) + backfill
            self.store._count({
                "wal_frames_appended": appended,
                "wal_bytes_appended": appended * page,
                "wal_frames_checkpointed": checkpointed,
                "wal_bytes_checkpointed": checkpointed * page,
            })
        except Exception:
            log.debug("Chunk store band %s: WAL not counted", self.name, exc_info=True)

    def _wal_sample_locked(self):
        """The wal-index header now (``_read_wal_index``). On POSIX from the
        band's one descriptor of the "-shm", opened at the first look (opening
        takes no lock away). A "-shm" that is another file by now (SQLite
        removes it when the last connection of every process closes, and
        makes a new one) gets a descriptor of its own and a new baseline;
        the old descriptor waits for the band's connections to close. The
        caller holds ``_wal_lock``."""
        shm = self.path + "-shm"
        if not _WAL_KEEP_DESCRIPTOR:
            return _read_wal_index(shm)
        try:
            st = os.stat(shm)
        except OSError:
            return None
        if self._wal_fd is not None and self._wal_fd_file != (st.st_dev, st.st_ino):
            self._wal_stale_fds.append(self._wal_fd)
            self._wal_fd = None
            self._wal_last = None
        if self._wal_fd is None:
            fd = os.open(shm, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            self._wal_fd = fd
            opened = os.fstat(fd)
            self._wal_fd_file = (opened.st_dev, opened.st_ino)
        return _read_wal_index(shm, self._wal_fd)

    def _close_wal_descriptors(self) -> None:
        """Close the band's "-shm" descriptors and forget the header last
        seen. Only once none of the band's connections is open: on POSIX the
        close drops the process's locks on the file (WAL_COUNTERS)."""
        with self._wal_lock:
            fds = self._wal_stale_fds + ([self._wal_fd] if self._wal_fd is not None else [])
            self._wal_stale_fds = []
            self._wal_fd = None
            self._wal_fd_file = None
            self._wal_last = None
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass

    def checkout(self) -> Optional[sqlite3.Connection]:
        with self._lock:
            if self._broken:
                return None
            self._in_use += 1
            conn = self._idle.pop() if self._idle else None
        if conn is not None:
            return conn
        try:
            return self._connect()
        except sqlite3.Error as exc:
            self.checkin(None, exc)
            return None

    def checkin(self, conn, error: Optional[BaseException] = None) -> None:
        to_close = []
        quarantine = False
        with self._lock:
            self._in_use = max(0, self._in_use - 1)
            if error is not None and _is_corruption(error):
                if not self._broken:
                    log.warning(
                        "Chunk store band %s is damaged (%s); recreating it",
                        self.name,
                        error,
                    )
                self._broken = True
            if conn is not None:
                if self._broken:
                    to_close.append(conn)
                else:
                    self._idle.append(conn)
            if self._broken and self._in_use == 0:
                to_close.extend(self._idle)
                self._idle.clear()
                quarantine = True
        for item in to_close:
            try:
                item.close()
            except sqlite3.Error:
                pass
        if quarantine:
            self._set_aside()

    def _set_aside(self) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        moved = True
        for suffix in ("", "-wal", "-shm"):
            source = self.path + suffix
            if (not cache_files.directory(self.store.cache_dir)
                    or not cache_files.directory(self.store.directory)
                    or not cache_files.database(source)):
                continue
            try:
                if suffix:
                    os.remove(source)
                else:
                    os.replace(source, f"{self.path}.corrupt-{stamp}")
            except OSError as exc:
                moved = False
                log.warning("Could not set aside damaged %s: %s", source, exc)
        # Every connection is closed (checkin): the "-shm" descriptors may go,
        # and the recreated file's WAL starts from a new baseline.
        self._close_wal_descriptors()
        with self._lock:
            if moved:
                self._broken = False
                self._initialized = False
                self._maptypes.clear()
                self._maptype_names.clear()
                self.recreated += 1

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        with self._lock:
            unused = self._in_use == 0
        if unused:
            # After the connections: closing a descriptor of the "-shm" on
            # POSIX would drop their locks (WAL_COUNTERS). A connection still
            # in use keeps it open to the end of the process.
            self._close_wal_descriptors()

    def run(self, function: Callable[[sqlite3.Connection], object], default=None):
        """Run ``function(conn)``; a database error costs ``default``."""
        conn = self.checkout()
        if conn is None:
            return default
        error = None
        try:
            changes = conn.total_changes if WAL_COUNTERS else None
            result = function(conn)
            if changes is not None and conn.total_changes != changes:
                # A write transaction: how far the WAL moved (WAL_COUNTERS).
                self.note_wal()
            return result
        except sqlite3.Error as exc:
            error = exc
            if not _is_corruption(exc):
                log.debug("Chunk store band %s: %s", self.name, exc)
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return default
        finally:
            self.checkin(conn, error)

    # Map types are numbered per band so the row id stays one integer.

    def _load_maptypes(self, conn) -> None:
        for number, name in conn.execute("SELECT id, name FROM maptypes"):
            self._maptypes[str(name)] = int(number)
            self._maptype_names[int(number)] = str(name)

    def maptype_number(self, conn, name: str, create: bool) -> Optional[int]:
        name = str(name)
        number = self._maptypes.get(name)
        if number is not None:
            return number
        self._load_maptypes(conn)
        number = self._maptypes.get(name)
        if number is not None or not create:
            return number
        conn.execute("INSERT OR IGNORE INTO maptypes(name) VALUES (?)", (name,))
        self._load_maptypes(conn)
        number = self._maptypes.get(name)
        if number is not None and number >= (1 << _MAPTYPE_BITS):
            raise sqlite3.DataError("too many map types in one band")
        return number

    def maptype_name(self, conn, number: int) -> Optional[str]:
        name = self._maptype_names.get(int(number))
        if name is None:
            self._load_maptypes(conn)
            name = self._maptype_names.get(int(number))
        return name


# ------------------------------------------------------------------ the store


class _Write:
    __slots__ = (
        "key", "status", "data", "fetched", "on_commit", "touch_only",
        "hold", "owner", "due", "forgotten",
    )

    def __init__(self, key, status, data, fetched, on_commit=None, touch_only=False,
                 hold=None, owner=None):
        self.key = key
        self.status = status
        self.data = data
        self.fetched = fetched
        self.on_commit = on_commit
        self.touch_only = touch_only
        # The write policy's: how a held write ends (HOLD_*), whose it is
        # (for the policy's predicate), and when its window ends (None: not
        # waiting, queued for the writer).
        self.hold = hold
        self.owner = owner
        self.due = None
        # Consumed while queued: the commit that skips it releases its bytes
        # (one that had already begun lands it, and the delete that follows
        # releases them).
        self.forgotten = False


class _Consume:
    """Queued for the writer: delete the stored rows of a saved level."""

    __slots__ = ("maptype", "zoom", "keys", "kind")

    def __init__(self, maptype, zoom, keys, kind=None):
        self.maptype = maptype
        self.zoom = zoom
        self.keys = keys
        self.kind = kind


class ChunkStore:
    """Imagery chunks of one cache folder, packed in per-band SQLite files."""

    def __init__(
        self,
        cache_dir: str,
        *,
        batch_rows: int = 64,
        batch_seconds: float = 0.1,
        max_pending_bytes: int = 256 * 1024 * 1024,
        clock: Callable[[], float] = time.time,
    ):
        self._configured_dir = _normalize(cache_dir)
        self.cache_dir = cache_files.resolve_root(cache_dir)
        self.directory = os.path.join(self.cache_dir, STORE_DIRNAME)
        self.batch_rows = max(1, int(batch_rows))
        self.batch_seconds = max(0.001, float(batch_seconds))
        self.max_pending_bytes = max(1, int(max_pending_bytes))
        self._clock = clock
        self._bands: dict[str, _Band] = {}
        self._bands_lock = threading.Lock()
        # key -> _Write waiting for its batch; reads see it.
        self._pending: dict[tuple, _Write] = {}
        self._pending_bytes = 0
        self._pending_lock = threading.Lock()
        self._queue: "queue.Queue[Optional[_Write]]" = queue.Queue()
        self._writer: Optional[threading.Thread] = None
        self._writer_lock = threading.Lock()
        self._closed = False
        # Recently touched keys, so a hot chunk is not touched on every read.
        self._touched: OrderedDict = OrderedDict()
        self._legacy_state = (0.0, False)
        # Chunks a read found not stored -> when that is no longer trusted
        # (monotonic). Under _pending_lock; a put of the chunk forgets it.
        self._missed: dict[tuple, float] = {}
        self._miss_memo_s = _miss_memo_seconds()
        self.stats = {
            "rows_written": 0,
            "batches": 0,
            "writes_dropped": 0,
            "reads": 0,
            "reads_known_missing": 0,
            "hits": 0,
            "legacy_imported": 0,
            # OrthoStreamXP gap plan: what the store writes, what reads it
            # serves from memory and from disk, and how old those are (they
            # size a write-behind window, B1). Published as chunk_store_*.
            "commits": 0,
            "data_bytes_written": 0,
            "touches_written": 0,
            "hits_pending": 0,
            "hit_pending_bytes": 0,
            "hits_db": 0,
            "hit_db_bytes": 0,
            **{f"hits_db_age_{label}": 0 for label in _HIT_AGE_LABELS},
            "evictions": 0,
            "evicted_rows": 0,
            "evicted_bytes": 0,
        }
        # The write policy (set_write_policy). Delay 0: every write is queued
        # at once, as before it existed.
        self._delay_s = 0.0
        self._policy_cap = 256 * 1024 * 1024
        self._keep_predicate: Optional[Callable[[object], bool]] = None
        self._persist_drop_predicate: Optional[Callable[[object], object]] = None
        self._on_released: Optional[Callable[[int], None]] = None
        self._on_dropped: Optional[Callable[[str, list], None]] = None
        self._counter: Optional[Callable[[str, int], None]] = None
        # Held writes in the order put (all share one delay, so by due time).
        # Entries consumed or replaced stay until they reach the head.
        self._delayed: deque = deque()
        self._delayed_bytes = 0
        # Held by a commit from its check of the pending map to its end, and
        # by a delete: a write deleted meanwhile cannot land after the delete.
        self._commit_lock = threading.RLock()
        if os.path.lexists(self.cache_dir) and not cache_files.directory(self.cache_dir):
            raise OSError("Unsafe cache directory")
        os.makedirs(self.directory, exist_ok=True)
        if not cache_files.directory(self.directory):
            raise OSError("Unsafe chunk store directory")

    # ----------------------------------------------------------- plumbing

    def _band(self, name: str) -> _Band:
        band = self._bands.get(name)
        if band is not None:
            return band
        with self._bands_lock:
            band = self._bands.get(name)
            if band is None:
                band = _Band(self, name)
                self._bands[name] = band
            return band

    def _band_files(self):
        if not cache_files.directory(self.cache_dir) or not cache_files.directory(self.directory):
            return
        try:
            with os.scandir(self.directory) as entries:
                for entry in entries:
                    if cache_files.packed_name(entry.name):
                        info = cache_files.database(entry.path)
                        if info is not None:
                            yield entry.name, info
        except OSError:
            return

    def _existing_bands(self) -> list[_Band]:
        for name, _ in self._band_files():
            if name.endswith(".sqlite"):
                self._band(name[:-len(".sqlite")])
        with self._bands_lock:
            return list(self._bands.values())

    @staticmethod
    def _key(col, row, zoom, maptype) -> tuple:
        zoom = int(zoom)
        if not 0 <= zoom <= _MAX_ZOOM:
            raise ValueError(f"zoom {zoom} outside 0..{_MAX_ZOOM}")
        return (str(maptype), zoom, int(col), int(row))

    def _ensure_writer(self) -> None:
        if self._writer is not None and self._writer.is_alive():
            return
        with self._writer_lock:
            if self._writer is not None and self._writer.is_alive():
                return
            self._writer = threading.Thread(
                target=self._write_loop, name="ChunkStoreWriter", daemon=True
            )
            self._writer.start()

    # -------------------------------------------------------------- reads

    def get(self, col: int, row: int, zoom: int, maptype: str) -> Optional[bytes]:
        """The chunk's bytes, or None (not stored, or stored without data)."""
        return self.get_many(maptype, zoom, [(col, row)]).get((int(col), int(row)))

    def status(self, col: int, row: int, zoom: int, maptype: str) -> int:
        """``STATUS_DATA``, ``STATUS_NO_IMAGERY`` (while trusted) or 0."""
        seen: set = set()
        if self.get_many(maptype, zoom, [(col, row)], no_imagery=seen):
            return STATUS_DATA
        return STATUS_NO_IMAGERY if seen else 0

    def get_many(
        self,
        maptype: str,
        zoom: int,
        keys: Iterable[tuple[int, int]],
        *,
        no_imagery: Optional[set] = None,
        trust_missed: bool = False,
    ) -> dict[tuple[int, int], bytes]:
        """Bytes of the stored chunks among ``keys`` ((col, row) pairs).

        A texture's chunks are one aligned square, so a band's keys usually
        form one id range and are read with a single range scan.
        ``no_imagery``, when given, receives the keys stored as having none
        (within ``NO_IMAGERY_TTL_SECONDS``). ``trust_missed``: a key another
        read found not stored moments ago (``_miss_memo_seconds``) is not
        looked up again.
        """
        maptype = str(maptype)
        zoom = int(zoom)
        wanted = {(int(col), int(row)) for col, row in keys}
        if not wanted:
            return {}
        self.stats["reads"] += len(wanted)
        found: dict[tuple[int, int], bytes] = {}
        with self._pending_lock:
            if self._pending:
                for col, row in list(wanted):
                    pending = self._pending.get((maptype, zoom, col, row))
                    if pending is None or pending.touch_only:
                        continue
                    if pending.status & _STATUS_KIND == STATUS_DATA:
                        found[(col, row)] = pending.data
                    elif no_imagery is not None:
                        no_imagery.add((col, row))
                    wanted.discard((col, row))
            if trust_missed and self._missed:
                fresh = time.monotonic()
                for col, row in list(wanted):
                    if self._missed.get((maptype, zoom, col, row), 0.0) > fresh:
                        wanted.discard((col, row))
                        self.stats["reads_known_missing"] += 1
        if found:
            self.stats["hits_pending"] += len(found)
            self.stats["hit_pending_bytes"] += sum(len(data or b"") for data in found.values())
        db_hits = db_bytes = 0
        db_ages: dict[str, int] = {}
        by_band: dict[str, list[tuple[int, int]]] = {}
        for col, row in wanted:
            by_band.setdefault(band_for(col, row, zoom), []).append((col, row))
        now = int(self._clock())
        stale_before = now - _TOUCH_AFTER_SECONDS
        trusted_since = now - NO_IMAGERY_TTL_SECONDS
        to_touch = []
        for band_name, positions in by_band.items():
            band = self._band(band_name)
            answered = []

            def query(conn, band=band, positions=positions, answered=answered):
                number = band.maptype_number(conn, maptype, create=False)
                if number is None:
                    answered.append(True)
                    return {}, []
                ids = {row_id(number, zoom, c, r): (c, r) for c, r in positions}
                low, high = min(ids), max(ids)
                if high - low + 1 <= 4 * len(ids):
                    rows = conn.execute(
                        "SELECT id, status, data, fetched FROM chunks"
                        " WHERE id BETWEEN ? AND ?",
                        (low, high),
                    ).fetchall()
                else:
                    rows = []
                    ordered = sorted(ids)
                    for start in range(0, len(ordered), _IN_BATCH):
                        part = ordered[start : start + _IN_BATCH]
                        marks = ",".join("?" * len(part))
                        rows.extend(
                            conn.execute(
                                "SELECT id, status, data, fetched FROM chunks"
                                f" WHERE id IN ({marks})",
                                part,
                            ).fetchall()
                        )
                answered.append(True)
                return ids, rows

            ids, rows = band.run(query, ({}, []))
            if answered and self._miss_memo_s:
                self._note_missed(
                    maptype, zoom, positions, {ids.get(entry[0]) for entry in rows}
                )
            for identifier, status, data, fetched in rows:
                position = ids.get(identifier)
                if position is None:
                    continue
                kind = int(status) & _STATUS_KIND
                if kind == STATUS_DATA and data:
                    found[position] = bytes(data)
                    db_hits += 1
                    db_bytes += len(data)
                    label = _hit_age_label(now - int(fetched))
                    db_ages[label] = db_ages.get(label, 0) + 1
                    if int(fetched) < stale_before:
                        to_touch.append(position)
                elif (
                    kind == STATUS_NO_IMAGERY
                    and no_imagery is not None
                    and int(fetched) >= trusted_since
                ):
                    no_imagery.add(position)
        self.stats["hits"] += len(found)
        if db_hits:
            self.stats["hits_db"] += db_hits
            self.stats["hit_db_bytes"] += db_bytes
            for label, count in db_ages.items():
                self.stats[f"hits_db_age_{label}"] += count
        for col, row in to_touch:
            self._touch(col, row, zoom, maptype, now)
        return found

    def _note_missed(self, maptype, zoom, positions, stored) -> None:
        """A query found no row for those of ``positions`` not in ``stored``."""
        until = time.monotonic() + self._miss_memo_s
        with self._pending_lock:
            if len(self._missed) > _MISS_MEMO_MAX:
                self._missed.clear()
            for position in positions:
                if position in stored:
                    continue
                key = (maptype, zoom, *position)
                if key not in self._pending:  # put since the query looked
                    self._missed[key] = until

    def contains_many(
        self, maptype: str, zoom: int, keys: Iterable[tuple[int, int]]
    ) -> set[tuple[int, int]]:
        """The keys among ``keys`` stored with data, without reading the data."""
        maptype = str(maptype)
        zoom = int(zoom)
        wanted = {(int(col), int(row)) for col, row in keys}
        present = set()
        with self._pending_lock:
            for col, row in list(wanted):
                pending = self._pending.get((maptype, zoom, col, row))
                if pending is None or pending.touch_only:
                    continue
                if pending.status & _STATUS_KIND == STATUS_DATA:
                    present.add((col, row))
                wanted.discard((col, row))
        by_band: dict[str, list[tuple[int, int]]] = {}
        for col, row in wanted:
            by_band.setdefault(band_for(col, row, zoom), []).append((col, row))
        for band_name, positions in by_band.items():
            band = self._band(band_name)

            def query(conn, band=band, positions=positions):
                number = band.maptype_number(conn, maptype, create=False)
                if number is None:
                    return {}, []
                ids = {row_id(number, zoom, c, r): (c, r) for c, r in positions}
                return ids, conn.execute(
                    "SELECT id FROM chunks WHERE id BETWEEN ? AND ? AND (status & 3) = 1",
                    (min(ids), max(ids)),
                ).fetchall()

            ids, rows = band.run(query, ({}, []))
            for (identifier,) in rows:
                position = ids.get(identifier)
                if position is not None:
                    present.add(position)
        return present

    def iter_chunks(
        self, maptype: Optional[str] = None, zoom: Optional[int] = None
    ) -> Iterator[tuple[int, int, int, str, int, int, int]]:
        """Yield ``(col, row, zoom, maptype, status, size, fetched)`` for every row."""
        self.flush()
        for band in self._existing_bands():

            def query(conn, band=band):
                rows = conn.execute(
                    "SELECT id, status, length(data), fetched FROM chunks"
                ).fetchall()
                band._load_maptypes(conn)
                return rows

            rows = band.run(query, [])
            names = dict(band._maptype_names)
            for identifier, status, size, fetched in rows:
                number, z, col, row = split_row_id(identifier)
                name = names.get(number)
                if name is None:
                    continue
                if maptype is not None and name != maptype:
                    continue
                if zoom is not None and z != int(zoom):
                    continue
                yield col, row, z, name, int(status), int(size or 0), int(fetched)

    # ------------------------------------------------------------- writes

    def put(
        self,
        col: int,
        row: int,
        zoom: int,
        maptype: str,
        data: bytes,
        *,
        keep: bool = False,
        on_commit: Optional[Callable[[], None]] = None,
        hold: Optional[str] = None,
        owner=None,
    ) -> bool:
        """Queue a chunk for the next batch. False when the queue is full.

        ``hold`` (HOLD_PERSIST or HOLD_DROP): with a write policy, the write
        waits its window first (see the module notes); ``owner`` is handed to
        the policy's predicate then. Kept writes and writes with ``on_commit``
        are never held.
        """
        if not data:
            return False
        status = STATUS_DATA | (FLAG_KEEP if keep else 0)
        return self._enqueue(
            _Write(
                self._key(col, row, zoom, maptype),
                status,
                bytes(data),
                int(self._clock()),
                on_commit,
                hold=hold,
                owner=owner,
            )
        )

    def put_many(self, rows: Iterable[tuple]) -> int:
        """Queue ``(col, row, zoom, maptype, data[, keep])`` rows; returns how many."""
        queued = 0
        for item in rows:
            col, row, zoom, maptype, data = item[:5]
            keep = bool(item[5]) if len(item) > 5 else False
            if self.put(col, row, zoom, maptype, data, keep=keep):
                queued += 1
        return queued

    def mark_no_imagery(self, col: int, row: int, zoom: int, maptype: str) -> bool:
        """Remember that the provider has no imagery for this chunk."""
        return self._enqueue(
            _Write(
                self._key(col, row, zoom, maptype),
                STATUS_NO_IMAGERY,
                None,
                int(self._clock()),
            )
        )

    def _touch(self, col, row, zoom, maptype, now) -> None:
        key = self._key(col, row, zoom, maptype)
        with self._pending_lock:
            if self._closed or key in self._touched or key in self._pending:
                return
            self._touched[key] = True
            while len(self._touched) > 8192:
                self._touched.popitem(last=False)
        self._queue.put(_Write(key, 0, None, now, touch_only=True))
        self._ensure_writer()

    def _enqueue(self, write: _Write) -> bool:
        size = len(write.data or b"")
        to_queue = []
        released = 0
        counts = {}
        with self._pending_lock:
            if self._closed:
                return False
            policy = self._delay_s > 0
            previous = self._pending.get(write.key)
            previous_size = len(previous.data or b"") if previous is not None else 0
            # A held write waits only past a cap of its own; the refusal
            # comes at twice that cap (see the module notes).
            limit = 2 * self._policy_cap if policy else self.max_pending_bytes
            if size and self._pending_bytes - previous_size + size > limit:
                self.stats["writes_dropped"] += 1
                return False
            if previous is not None:
                # The write it replaces will not land (see _commit): its keep
                # mark carries over, as the upsert would have kept it.
                write.status |= previous.status & FLAG_KEEP
                if previous.due is not None:
                    self._delayed_bytes -= previous_size
                    previous.due = None
                    previous.data = None
                if previous.hold is not None:
                    released += previous_size
            self._pending[write.key] = write
            self._missed.pop(write.key, None)
            self._pending_bytes += size - previous_size
            if (
                policy
                and write.hold is not None
                and write.on_commit is None
                and write.status == STATUS_DATA
            ):
                write.due = self._clock() + self._delay_s
                self._delayed.append(write)
                self._delayed_bytes += size
                counts["writes_delayed"] = 1
            else:
                to_queue.append(write)
            if policy and self._delayed_bytes > self._policy_cap:
                # Memory pressure: the oldest held writes go to the writer
                # now instead of being dropped. Held bytes stay within the
                # cap; those on their way to disk leave at its pace, and
                # past twice the cap in all, writes are refused (above).
                while self._delayed_bytes > self._policy_cap and self._delayed:
                    oldest = self._delayed.popleft()
                    if oldest.due is None or self._pending.get(oldest.key) is not oldest:
                        continue
                    oldest_size = len(oldest.data or b"")
                    oldest.due = None
                    self._delayed_bytes -= oldest_size
                    to_queue.append(oldest)
                    counts["pressure_commits"] = counts.get("pressure_commits", 0) + 1
                    counts["bytes_pressure_committed"] = (
                        counts.get("bytes_pressure_committed", 0) + oldest_size
                    )
        for item in to_queue:
            self._queue.put(item)
        self._ensure_writer()
        self._count(counts)
        self._release(released)
        return True

    # ------------------------------------------------------- the write policy

    def set_write_policy(
        self,
        delay_s: float = 0.0,
        max_pending_bytes: int = 256 * 1024 * 1024,
        *,
        keep_predicate: Optional[Callable[[object], bool]] = None,
        on_released: Optional[Callable[[int], None]] = None,
        counter: Optional[Callable[[str, int], None]] = None,
        persist_drop_predicate: Optional[Callable[[object], object]] = None,
        on_dropped: Optional[Callable[[str, list], None]] = None,
    ) -> None:
        """How held writes are treated (see the module notes).

        ``delay_s`` 0 turns holding off. ``max_pending_bytes``: past it the
        oldest held writes are written early; past twice it writes are
        refused. ``keep_predicate(owner)``: whether a HOLD_DROP write is
        written after all at its window's end. ``persist_drop_predicate(
        owner)``: a reasoned drop (``DROP_SAVED_LEVEL_READ``...) for a
        HOLD_PERSIST write that is not to be written after all; anything
        else writes it. ``on_released(bytes)``: bytes of held writes that
        will not reach the disk, and of rows deleted by ``consume`` (for the
        disk budget). ``on_dropped(reason, keys)``: the keys ``(maptype,
        zoom, col, row)`` of held writes dropped with a reason, off the
        store's lock. ``counter(name, n)``: each change of the counters this
        policy adds to ``stats``.
        """
        with self._pending_lock:
            self._delay_s = max(0.0, float(delay_s or 0.0))
            self._policy_cap = max(1, int(max_pending_bytes))
            self._keep_predicate = keep_predicate
            self._persist_drop_predicate = persist_drop_predicate
            self._on_released = on_released
            self._on_dropped = on_dropped
            self._counter = counter

    @property
    def delayed_bytes(self) -> int:
        """Bytes of held writes waiting for their window to end."""
        return self._delayed_bytes

    def _count(self, counts: dict) -> None:
        counter = self._counter
        for name, amount in counts.items():
            if not amount:
                continue
            self.stats[name] = self.stats.get(name, 0) + amount
            if counter is not None:
                try:
                    counter(name, amount)
                except Exception:
                    log.debug("Chunk store counter %s failed", name, exc_info=True)

    def _release(self, nbytes: int) -> None:
        callback = self._on_released
        if nbytes > 0 and callback is not None:
            try:
                callback(int(nbytes))
            except Exception:
                log.debug("Chunk store release callback failed", exc_info=True)

    def consume(self, maptype: str, zoom: int, keys: Iterable[tuple[int, int]],
                kind: Optional[str] = None) -> int:
        """The level these images make up is saved: they are not kept.

        Their pending writes are forgotten (never written; kept writes and
        "no imagery" marks still land), and their stored rows that are not
        kept are deleted by the writer thread, never on the caller's.
        Returns how many pending writes were forgotten. ``kind`` (a word)
        counts them a second time under ``<counter>_<kind>``.
        """
        maptype = str(maptype)
        zoom = int(zoom)
        keys = tuple({(int(col), int(row)) for col, row in keys})
        if not keys:
            return 0
        forgotten = 0
        forgotten_bytes = 0
        released = 0
        with self._pending_lock:
            if self._closed:
                return 0
            for col, row in keys:
                write = self._pending.get((maptype, zoom, col, row))
                if (
                    write is None
                    or write.touch_only
                    or write.on_commit is not None
                    or write.status != STATUS_DATA
                ):
                    continue
                del self._pending[write.key]
                size = len(write.data or b"")
                self._pending_bytes -= size
                forgotten += 1
                forgotten_bytes += size
                if write.due is not None:
                    # Waiting: nothing else holds it.
                    self._delayed_bytes -= size
                    write.due = None
                    write.data = None
                    if write.hold is not None:
                        released += size
                else:
                    # Queued, perhaps in a commit's hands already: that
                    # commit skips it, or lands it before the delete below.
                    write.forgotten = True
        self._queue.put(_Consume(maptype, zoom, keys, kind))
        self._ensure_writer()
        counts = {
            "consumes": 1,
            "writes_forgotten": forgotten,
            "bytes_forgotten": forgotten_bytes,
        }
        if kind:
            counts.update({f"{name}_{kind}": value for name, value in list(counts.items())})
        self._count(counts)
        self._release(released)
        return forgotten

    def release_due(self, everything: bool = False) -> int:
        """End the window of the held writes whose time is up (``everything``:
        all of them). Each is written, or dropped if it is HOLD_DROP and the
        policy's predicate does not keep it. Returns how many were queued to
        be written. Runs on the writer thread; flush and close call it too.
        """
        if not self._delayed:
            return 0
        now = self._clock()
        due = []
        with self._pending_lock:
            while self._delayed:
                write = self._delayed[0]
                if write.due is None or self._pending.get(write.key) is not write:
                    self._delayed.popleft()  # consumed, replaced or written early
                    continue
                if not everything and write.due > now:
                    break
                self._delayed.popleft()
                due.append(write)
        if not due:
            return 0
        verdicts: dict = {}
        persist_verdicts: dict = {}
        persist_predicate = self._persist_drop_predicate
        keep = []
        for write in due:
            if write.hold != HOLD_DROP:
                if write.hold != HOLD_PERSIST or persist_predicate is None:
                    keep.append(True)
                    continue
                # A HOLD_PERSIST write is dropped only with a reason; one
                # verdict per owner and call.
                try:
                    verdict = persist_verdicts.get(write.owner)
                    if verdict is None:
                        verdict = persist_verdicts[write.owner] = self._persist_keeps(
                            write.owner)
                except TypeError:
                    verdict = self._persist_keeps(write.owner)
                keep.append(verdict)
                continue
            # One verdict per owner (texture) and call.
            owner = write.owner
            try:
                verdict = verdicts.get(owner)
                if verdict is None:
                    verdict = verdicts[owner] = self._keeps(owner)
            except TypeError:  # an unhashable owner: asked each time
                verdict = self._keeps(owner)
            keep.append(verdict)
        persisted = []
        counts = {}
        dropped_bytes = 0
        unconsumed_bytes = 0
        dropped_keys: dict = {}
        with self._pending_lock:
            for write, kept in zip(due, keep):
                if write.due is None or self._pending.get(write.key) is not write:
                    continue  # consumed meanwhile: counted there
                size = len(write.data or b"")
                self._delayed_bytes -= size
                write.due = None
                if kept:
                    persisted.append(write)
                    counts["writes_persisted_after_window"] = (
                        counts.get("writes_persisted_after_window", 0) + 1
                    )
                    counts["bytes_persisted_after_window"] = (
                        counts.get("bytes_persisted_after_window", 0) + size
                    )
                else:
                    del self._pending[write.key]
                    self._pending_bytes -= size
                    write.data = None
                    dropped_bytes += size
                    if write.hold == HOLD_DROP:
                        unconsumed_bytes += size
                        counts["writes_dropped_unconsumed"] = (
                            counts.get("writes_dropped_unconsumed", 0) + 1
                        )
                    else:
                        # Fetched for a read, its level in the file.
                        counts["writes_dropped_read_fetched"] = (
                            counts.get("writes_dropped_read_fetched", 0) + 1
                        )
                        counts["bytes_dropped_read_fetched"] = (
                            counts.get("bytes_dropped_read_fetched", 0) + size
                        )
                    if isinstance(kept, _DropVerdict):
                        name = kept.reason
                        counts[f"writes_dropped_{name}"] = (
                            counts.get(f"writes_dropped_{name}", 0) + 1
                        )
                        counts[f"bytes_dropped_{name}"] = (
                            counts.get(f"bytes_dropped_{name}", 0) + size
                        )
                        dropped_keys.setdefault(name, []).append(write.key)
        counts["bytes_dropped_unconsumed"] = unconsumed_bytes
        for write in persisted:
            self._queue.put(write)
        if persisted:
            self._ensure_writer()
        self._count(counts)
        self._release(dropped_bytes)
        on_dropped = self._on_dropped
        if on_dropped is not None:
            for name, keys in dropped_keys.items():
                try:
                    on_dropped(name, keys)
                except Exception:
                    log.debug("Chunk store drop callback failed", exc_info=True)
        return len(persisted)

    def _persist_keeps(self, owner):
        """The policy's verdict on a HOLD_PERSIST write at its window's end:
        True (written) unless the predicate gives a reasoned drop."""
        predicate = self._persist_drop_predicate
        if predicate is None:
            return True
        try:
            verdict = predicate(owner)
        except Exception:
            log.debug("Chunk store persist predicate failed", exc_info=True)
            return True
        return verdict if isinstance(verdict, _DropVerdict) else True

    def _keeps(self, owner) -> bool:
        """The policy's verdict on a HOLD_DROP write at its window's end."""
        predicate = self._keep_predicate
        if predicate is None:
            return False
        try:
            verdict = predicate(owner)
        except Exception:
            log.debug("Chunk store keep predicate failed", exc_info=True)
            return True
        # A drop with its reason (DROP_SAVED_LEVEL) stays as it is.
        return verdict if isinstance(verdict, _DropVerdict) else bool(verdict)

    def _update_rows(self, maptype, zoom, keys, sql_for_ids) -> int:
        """Run ``sql_for_ids(conn, ids)`` per band; returns rows changed."""
        maptype = str(maptype)
        zoom = int(zoom)
        by_band: dict[str, list[tuple[int, int]]] = {}
        for col, row in keys:
            by_band.setdefault(band_for(col, row, zoom), []).append((int(col), int(row)))
        changed = 0
        for band_name, positions in by_band.items():
            band = self._band(band_name)

            def apply(conn, band=band, positions=positions):
                number = band.maptype_number(conn, maptype, create=False)
                if number is None:
                    return 0
                ids = sorted(row_id(number, zoom, c, r) for c, r in positions)
                count = 0
                conn.execute("BEGIN IMMEDIATE")
                for start in range(0, len(ids), _IN_BATCH):
                    count += sql_for_ids(conn, ids[start : start + _IN_BATCH])
                conn.execute("COMMIT")
                return count

            changed += int(band.run(apply, 0) or 0)
        return changed

    def delete_many(
        self,
        maptype: str,
        zoom: int,
        keys: Iterable[tuple[int, int]],
        *,
        return_bytes: bool = False,
    ):
        """Remove stored chunks; returns the number of rows deleted.

        With ``return_bytes``, ``(rows, bytes of imagery freed)``.
        """
        keys = [(int(c), int(r)) for c, r in keys]
        freed = [0]
        released = 0
        # Under the commit lock: a queued write of these keys either landed
        # before (and is deleted below) or is skipped by its commit.
        self._commit_lock.acquire()
        with self._pending_lock:
            for col, row in keys:
                pending = self._pending.pop((str(maptype), int(zoom), col, row), None)
                if pending is not None:
                    size = len(pending.data or b"")
                    self._pending_bytes -= size
                    if pending.due is not None:
                        self._delayed_bytes -= size
                        pending.due = None
                        pending.data = None
                    if pending.hold is not None:
                        released += size

        def remove(conn, ids):
            marks = ",".join("?" * len(ids))
            if return_bytes:
                freed[0] += int(
                    conn.execute(
                        f"SELECT COALESCE(SUM(length(data)), 0) FROM chunks WHERE id IN ({marks})",
                        ids,
                    ).fetchone()[0]
                    or 0
                )
            return conn.execute(f"DELETE FROM chunks WHERE id IN ({marks})", ids).rowcount

        try:
            count = self._update_rows(maptype, zoom, keys, remove)
        finally:
            self._commit_lock.release()
        self._release(released)
        return (count, freed[0]) if return_bytes else count

    def delete(self, col: int, row: int, zoom: int, maptype: str) -> bool:
        return self.delete_many(maptype, zoom, [(col, row)]) > 0

    def set_keep(
        self, maptype: str, zoom: int, keys: Iterable[tuple[int, int]], keep: bool = True
    ) -> int:
        """Mark stored rows as kept (skipped by eviction), or clear the mark."""
        self.flush()
        expression = "status | 4" if keep else "status & ~4"

        def update(conn, ids):
            marks = ",".join("?" * len(ids))
            return conn.execute(
                f"UPDATE chunks SET status = {expression} WHERE id IN ({marks})", ids
            ).rowcount

        return self._update_rows(maptype, zoom, keys, update)

    def clear_keep_where(self, predicate: Callable[[int, int, int, str], bool]) -> int:
        """Clear the keep mark of kept rows for which ``predicate`` is true."""
        groups: dict[tuple[str, int], list[tuple[int, int]]] = {}
        for col, row, z, name, status, _size, _fetched in self.iter_chunks():
            if status & FLAG_KEEP and predicate(col, row, z, name):
                groups.setdefault((name, z), []).append((col, row))
        return sum(
            self.set_keep(name, z, keys, keep=False) for (name, z), keys in groups.items()
        )

    # ----------------------------------------------------------- the writer

    def _write_loop(self) -> None:
        while True:
            try:
                first = self._queue.get(timeout=1.0)
            except queue.Empty:
                self._end_windows()
                with self._pending_lock:
                    if self._closed:
                        return
                continue
            if first is None:
                self._queue.task_done()
                return
            batch = [first]
            deadline = time.monotonic() + self.batch_seconds
            stop = False
            while len(batch) < self.batch_rows:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    item = self._queue.get(timeout=remaining)
                except queue.Empty:
                    break
                if item is None:
                    self._queue.task_done()
                    stop = True
                    break
                batch.append(item)
            try:
                self._commit_batch(batch)
            except Exception:
                log.exception("Chunk store batch commit failed")
            finally:
                for _ in batch:
                    self._queue.task_done()
            self._end_windows()
            if stop:
                return

    def _end_windows(self) -> None:
        """The writer's turn at ``release_due``; a failure costs nothing."""
        if not self._delayed:
            return
        try:
            self.release_due()
        except Exception:
            log.exception("Chunk store held writes failed")

    def _commit_batch(self, batch: list) -> None:
        """Commit ``batch`` in its order: writes, and deletes of saved levels."""
        writes: list[_Write] = []
        consumed: dict[tuple[str, int], set] = {}
        for item in batch:
            if isinstance(item, _Consume):
                if writes:
                    with self._commit_lock:
                        self._commit(writes)
                    writes = []
                consumed.setdefault(
                    (item.maptype, item.zoom, item.kind), set()
                ).update(item.keys)
                continue
            if consumed:
                self._apply_consume(consumed)
                consumed = {}
            writes.append(item)
        if writes:
            with self._commit_lock:
                self._commit(writes)
        if consumed:
            self._apply_consume(consumed)

    def _apply_consume(self, groups: dict) -> None:
        """Delete the stored rows of saved levels that are not kept.

        Only bands whose file exists are opened: a delete must not create
        one. "No imagery" rows stay. ``groups`` is keyed ``(maptype, zoom)``
        or ``(maptype, zoom, kind)`` (see :meth:`consume`): each kind is
        deleted and counted on its own.
        """
        by_kind: dict = {}
        for group, keys in groups.items():
            kind = group[2] if len(group) > 2 else None
            by_kind.setdefault(kind, {}).setdefault(tuple(group[:2]), set()).update(keys)
        for kind, kind_groups in by_kind.items():
            self._delete_consumed(kind_groups, kind)

    def _delete_consumed(self, groups: dict, kind=None) -> None:
        """Delete the rows of ``groups`` (keyed ``(maptype, zoom)``); ``kind``
        counts them a second time under ``<counter>_<kind>``."""
        by_band: dict[str, list] = {}
        for (maptype, zoom), keys in groups.items():
            for col, row in keys:
                by_band.setdefault(band_for(col, row, zoom), []).append(
                    (maptype, zoom, col, row)
                )
        rows = size = 0
        for band_name, positions in by_band.items():
            band = self._band(band_name)
            if not os.path.exists(band.path):
                continue

            def apply(conn, band=band, positions=positions):
                ids = []
                for maptype, zoom, col, row in positions:
                    number = band.maptype_number(conn, maptype, create=False)
                    if number is not None:
                        ids.append(row_id(number, zoom, col, row))
                if not ids:
                    return (0, 0)
                ids.sort()
                found = freed = 0
                conn.execute("BEGIN IMMEDIATE")
                for start in range(0, len(ids), _IN_BATCH):
                    part = ids[start : start + _IN_BATCH]
                    where = (
                        f"id IN ({','.join('?' * len(part))})"
                        f" AND (status & {FLAG_KEEP}) = 0"
                        f" AND (status & {_STATUS_KIND}) = {STATUS_DATA}"
                    )
                    count, nbytes = conn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(length(data)), 0)"
                        f" FROM chunks WHERE {where}",
                        part,
                    ).fetchone()
                    if count:
                        conn.execute(f"DELETE FROM chunks WHERE {where}", part)
                        found += int(count)
                        freed += int(nbytes or 0)
                conn.execute("COMMIT")
                return (found, freed)

            # Counted only once the band's transaction has committed.
            found, freed = band.run(apply, (0, 0)) or (0, 0)
            rows += found
            size += freed
        counts = {
            "rows_deleted_on_consume": rows,
            "bytes_deleted_on_consume": size,
        }
        if kind:
            counts[f"rows_deleted_on_consume_{kind}"] = rows
            counts[f"bytes_deleted_on_consume_{kind}"] = size
        self._count(counts)
        self._release(size)

    def _drain(self) -> None:
        """Commit what is still queued, on this thread (the writer stopped)."""
        batch = []
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                self._queue.task_done()
                continue
            batch.append(item)
        if not batch:
            return
        try:
            self._commit_batch(batch)
        except Exception:
            log.exception("Chunk store final commit failed")
        finally:
            for _ in batch:
                self._queue.task_done()

    def _commit(self, batch: list[_Write]) -> None:
        # A write consumed, deleted or replaced since it was queued does not
        # land: it would undo the delete, or be overwritten at once. The
        # caller holds the commit lock, so no delete slips in between.
        with self._pending_lock:
            stale = [
                write for write in batch
                if not write.touch_only and self._pending.get(write.key) is not write
            ]
            if stale:
                batch = [
                    write for write in batch
                    if write.touch_only or self._pending.get(write.key) is write
                ]
        released = 0
        for write in stale:
            if write.forgotten and write.hold is not None:
                released += len(write.data or b"")
            write.data = None
            if write.on_commit is not None:  # its data is superseded or deleted
                try:
                    write.on_commit()
                except Exception:
                    log.debug("Chunk store commit callback failed", exc_info=True)
        self._release(released)
        if not batch:
            return
        by_band: dict[str, list[_Write]] = {}
        for write in batch:
            _maptype, zoom, col, row = write.key
            by_band.setdefault(band_for(col, row, zoom), []).append(write)
        committed: list[_Write] = []
        for band_name, writes in by_band.items():
            band = self._band(band_name)

            def apply(conn, band=band, writes=writes):
                conn.execute("BEGIN IMMEDIATE")
                rows = []
                touches = []
                for write in writes:
                    maptype, zoom, col, row = write.key
                    number = band.maptype_number(
                        conn, maptype, create=not write.touch_only
                    )
                    if number is None:
                        continue
                    identifier = row_id(number, zoom, col, row)
                    if write.touch_only:
                        touches.append((write.fetched, identifier))
                    else:
                        rows.append(
                            (
                                identifier,
                                write.status,
                                sqlite3.Binary(write.data) if write.data else None,
                                write.fetched,
                            )
                        )
                if rows:
                    conn.executemany(_UPSERT, rows)
                if touches:
                    conn.executemany("UPDATE chunks SET fetched=? WHERE id=?", touches)
                conn.execute("COMMIT")
                return len(rows), sum(len(r[2] or b"") for r in rows), len(touches)

            outcome = band.run(apply, None)
            if outcome is not None:
                written, data_bytes, touched = outcome
                committed.extend(writes)
                self.stats["rows_written"] += written
                self.stats["data_bytes_written"] += data_bytes
                self.stats["touches_written"] += touched
                self.stats["commits"] += 1
        self.stats["batches"] += 1
        # Committed or not (a damaged band), the pending entries go: a write
        # that could not land is a cache miss later, never stale data.
        with self._pending_lock:
            for write in batch:
                if write.touch_only:
                    self._touched.pop(write.key, None)
                    continue
                if self._pending.get(write.key) is write:
                    del self._pending[write.key]
                    self._pending_bytes -= len(write.data or b"")
        for write in committed:
            if write.on_commit is not None:
                try:
                    write.on_commit()
                except Exception:
                    log.debug("Chunk store commit callback failed", exc_info=True)

    def flush(self, timeout: float = 30.0, *, delayed: bool = False) -> bool:
        """Wait until every queued write has been committed.

        Held writes still in their window are not waited for, unless
        ``delayed``: then their windows end now (``release_due``).
        """
        if delayed:
            self.release_due(everything=True)
        if self._writer is None:
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        while self._queue.unfinished_tasks:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
        return True

    @property
    def pending_bytes(self) -> int:
        return self._pending_bytes

    @property
    def closed(self) -> bool:
        return self._closed

    # ----------------------------------------------------------- maintenance

    def size_bytes(self) -> int:
        """Bytes the store's files take on disk."""
        return sum(info.st_size for name, info in self._band_files()
                   if name.endswith((".sqlite", ".sqlite-wal")))

    def _meta_total(self, key: str) -> int:
        total = 0
        for band in self._existing_bands():
            total += int(
                band.run(
                    lambda conn: (
                        conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                        or (0,)
                    )[0],
                    0,
                )
                or 0
            )
        return total

    def data_bytes(self) -> int:
        """Bytes of imagery held, kept rows included."""
        self.flush()
        return self._meta_total("data_bytes")

    def kept_bytes(self) -> int:
        """Bytes of imagery in kept rows (outside the budget)."""
        self.flush()
        return self._meta_total("kept_bytes")

    def evictable_bytes(self) -> int:
        """Bytes of imagery the disk budget counts: everything not kept."""
        self.flush()
        return max(0, self._meta_total("data_bytes") - self._meta_total("kept_bytes"))

    def evict_oldest(
        self,
        nbytes: int,
        *,
        batch: int = 2000,
        protect: Optional[Callable[[int, int, int, str], bool]] = None,
    ) -> int:
        """Drop the least recently used rows until ``nbytes`` of imagery is freed.

        Kept rows (``FLAG_KEEP``) are skipped. ``protect(col, row, zoom,
        maptype)``, when given, names more rows to keep: they are marked kept
        on the way, so the next eviction skips them in SQL. Returns the bytes
        freed.
        """
        self.flush()
        target = max(0, int(nbytes))
        freed = 0
        bands = self._existing_bands()
        while freed < target and bands:
            heads = []
            for band in bands:
                oldest = band.run(
                    lambda conn: conn.execute(
                        "SELECT MIN(fetched) FROM chunks WHERE (status & 4) = 0"
                    ).fetchone()[0],
                    None,
                )
                if oldest is not None:
                    heads.append((int(oldest), band))
            if not heads:
                break
            heads.sort(key=lambda item: item[0])
            band = heads[0][1]

            def evict(conn, band=band):
                rows = conn.execute(
                    "SELECT id, length(data) FROM chunks"
                    " WHERE (status & 4) = 0 ORDER BY fetched LIMIT ?",
                    (batch,),
                ).fetchall()
                if not rows:
                    return 0, 0, 0
                band._load_maptypes(conn)
                gained = 0
                victims = []
                kept = []
                for identifier, size in rows:
                    if protect is not None:
                        number, z, col, row = split_row_id(identifier)
                        name = band._maptype_names.get(number, "")
                        if protect(col, row, z, name):
                            kept.append((identifier,))
                            continue
                    victims.append((identifier,))
                    gained += int(size or 0)
                    if freed + gained >= target:
                        break
                conn.execute("BEGIN IMMEDIATE")
                if kept:
                    conn.executemany("UPDATE chunks SET status = status | 4 WHERE id=?", kept)
                if victims:
                    conn.executemany("DELETE FROM chunks WHERE id=?", victims)
                conn.execute("COMMIT")
                if victims:
                    conn.execute("PRAGMA incremental_vacuum")
                return gained, len(victims) + len(kept), len(victims)

            gained, count, deleted = band.run(evict, (0, 0, 0))
            if not count:
                bands.remove(band)
                continue
            freed += gained
            self.stats["evicted_rows"] += deleted
            self.stats["evicted_bytes"] += gained
        if freed:
            self.stats["evictions"] += 1
        return freed

    def clear(self) -> None:
        """Delete every row (the user cleared the cache)."""
        self.flush()
        with self._pending_lock:
            self._pending.clear()
            self._pending_bytes = 0
            # Held writes go too; the deque's entries are no longer pending.
            self._delayed.clear()
            self._delayed_bytes = 0
        for band in self._existing_bands():

            def wipe(conn):
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM chunks")
                conn.execute("COMMIT")
                conn.execute("PRAGMA incremental_vacuum")
                return True

            band.run(wipe, False)

    def close(self) -> None:
        with self._pending_lock:
            self._closed = True
        # Held writes end their window now: written, or dropped.
        try:
            self.release_due(everything=True)
        except Exception:
            log.exception("Chunk store held writes failed at close")
        writer = self._writer
        if writer is not None and writer.is_alive():
            self._queue.put(None)
            writer.join(timeout=30.0)
        self._drain()
        with self._bands_lock:
            bands = list(self._bands.values())
        for band in bands:
            band.close()

    # ------------------------------------------------------------ migration

    @property
    def legacy_marker_path(self) -> str:
        return os.path.join(self.directory, LEGACY_MARKER)

    def legacy_pending(self, max_age: float = 30.0) -> bool:
        """Whether old-layout files may remain (checked at most every ``max_age`` s)."""
        checked, pending = self._legacy_state
        now = time.monotonic()
        if checked and now - checked < max_age:
            return pending
        pending = cache_files.regular(self.legacy_marker_path) is not None
        self._legacy_state = (now, pending)
        return pending

    def set_legacy_pending(self, pending: bool) -> None:
        path = self.legacy_marker_path
        try:
            if not cache_files.directory(self.cache_dir) or not cache_files.directory(self.directory):
                return
            if pending and not os.path.lexists(path):
                with open(path, "x", encoding="utf-8"):
                    pass
            elif not pending and cache_files.regular(path):
                os.remove(path)
        except OSError as exc:
            log.debug("Could not update %s: %s", path, exc)
        self._legacy_state = (time.monotonic(), bool(pending))

    def legacy_path(self, path):
        folder, name = os.path.split(path)
        if _normalize(folder) == self._configured_dir:
            return os.path.join(self.cache_dir, name)
        # legacy_stat will reject anything outside the resolved root.
        return path

    def import_legacy(
        self, path: str, data: bytes, *, keep: bool = False, source=None
    ) -> bool:
        """Move an old-layout file into the store. Remove only the file read."""
        path = self.legacy_path(path)
        info = cache_files.legacy_stat(self.cache_dir, path)
        if info is None or not is_jpeg(data):
            return False
        if source is not None and not cache_files.same_file(source, info):
            return False
        col, row, zoom, maptype = cache_files.legacy_key(os.path.basename(path))

        def remove_file():
            try:
                cache_files.remove_legacy(self.cache_dir, path, info)
            except OSError:
                pass

        if self.put(col, row, zoom, maptype, data, keep=keep, on_commit=remove_file):
            self.stats["legacy_imported"] += 1
            return True
        return False


# ----------------------------------------------------------- shared instances

_enabled = False
_stores: dict[str, ChunkStore] = {}
_stores_lock = threading.Lock()
_store_kwargs: dict = {}
# Whether imported legacy chunks are kept: set by the worker from the
# low-zoom base and kept-imagery predicates (name -> bool).
_legacy_keep: Optional[Callable[[str], bool]] = None


def configure(enabled: bool, **store_kwargs) -> None:
    """Turn the store on or off for this process (``[cache] chunk_store``)."""
    global _enabled
    _enabled = bool(enabled)
    _store_kwargs.update(store_kwargs)


def enabled() -> bool:
    return _enabled


def configure_from_config(cfg) -> bool:
    """``configure`` from a loaded AutoOrtho config (``[cache] chunk_store``)."""
    value = getattr(getattr(cfg, "cache", None), "chunk_store", True)
    if isinstance(value, str):
        value = value.strip().lower() in ("true", "1", "yes", "on")
    configure(bool(value))
    return bool(value)


def set_legacy_keep(predicate: Optional[Callable[[str], bool]]) -> None:
    global _legacy_keep
    _legacy_keep = predicate


# The write policy of this process's stores (``ChunkStore.set_write_policy``);
# empty: none, every write queued at once.
_write_policy: dict = {}


def configure_write_policy(
    delay_s: float = 180.0,
    max_pending_bytes: int = 256 * 1024 * 1024,
    *,
    keep_predicate: Optional[Callable[[object], bool]] = None,
    on_released: Optional[Callable[[int], None]] = None,
    counter: Optional[Callable[[str, int], None]] = None,
    persist_drop_predicate: Optional[Callable[[object], object]] = None,
    on_dropped: Optional[Callable[[str, list], None]] = None,
) -> None:
    """Hold downloaded images before they are written (see the module notes).

    Set once at startup; applies to the stores open now and to those opened
    later. ``delay_s`` 0 turns it off.
    """
    _write_policy.clear()
    _write_policy.update(
        delay_s=delay_s,
        max_pending_bytes=max_pending_bytes,
        keep_predicate=keep_predicate,
        on_released=on_released,
        counter=counter,
        persist_drop_predicate=persist_drop_predicate,
        on_dropped=on_dropped,
    )
    for store in open_stores():
        store.set_write_policy(**_write_policy)


def write_policy_delay() -> float:
    """The configured hold, in seconds (0: none)."""
    return float(_write_policy.get("delay_s") or 0.0)


def open_stores() -> list:
    """The stores this process has open."""
    with _stores_lock:
        return list(_stores.values())


def _normalize(cache_dir: str) -> str:
    return os.path.normcase(os.path.abspath(str(cache_dir)))


def open_store(cache_dir: str, **kwargs) -> ChunkStore:
    """The process's store for ``cache_dir``, created on first use.

    A store whose folder holds chunk files of the old layout gets the legacy
    marker, so misses read those files through until they are converted. Not
    only a new store: a version without it, or ``chunk_store`` off, writes
    files again beside a folder already converted. The look stops at the
    first such file, and a converted folder has few entries.
    """
    key = _normalize(cache_dir)
    store = _stores.get(key)
    if store is not None:
        return store
    with _stores_lock:
        store = _stores.get(key)
        if store is None:
            options = dict(_store_kwargs)
            options.update(kwargs)
            store = ChunkStore(cache_dir, **options)
            if _write_policy:
                store.set_write_policy(**_write_policy)
            if (not store.legacy_pending(max_age=0.0)
                    and next(cache_files.legacy_files(store.cache_dir), None) is not None):
                store.set_legacy_pending(True)
            _stores[key] = store
        return store


def store_for(cache_dir: Optional[str]) -> Optional[ChunkStore]:
    """The store for ``cache_dir`` when the store is enabled, else None."""
    if not _enabled or not cache_dir:
        return None
    return open_store(cache_dir)


def close_all() -> None:
    with _stores_lock:
        stores = list(_stores.values())
        _stores.clear()
    for store in stores:
        try:
            store.close()
        except Exception:
            log.debug("Closing chunk store failed", exc_info=True)


def flush_all(timeout: float = 30.0) -> None:
    """Commit everything the stores hold, held writes included (their
    windows end now)."""
    for store in list(_stores.values()):
        store.flush(timeout, delayed=True)


def folder_has_legacy_chunks(cache_dir: str) -> bool:
    """True when ``cache_dir`` holds at least one old-layout chunk file."""
    return next(cache_files.legacy_files(cache_files.resolve_root(cache_dir)), None) is not None


# -------------------------------------------------------------- the path API


def _read_file(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    return data if is_jpeg(data) else None


def _store_and_key(path: str):
    parsed = parse_chunk_name(path)
    if parsed is None:
        return None, None
    return store_for(os.path.dirname(str(path))), parsed


def _keep_legacy(path: str) -> bool:
    predicate = _legacy_keep
    if predicate is None:
        return False
    try:
        return bool(predicate(os.path.basename(path)))
    except Exception:
        return False


def _legacy_location(store, path, roots=None):
    if store is not None:
        return store.cache_dir, store.legacy_path(path)
    folder, name = os.path.split(path)
    if roots is None:
        root = cache_files.resolve_root(folder)
    else:
        if folder not in roots:
            roots[folder] = cache_files.resolve_root(folder)
        root = roots[folder]
    return root, os.path.join(root, name)


def _read_legacy(store, path):
    root, path = _legacy_location(store, path)
    info = cache_files.legacy_stat(root, path)
    if info is None:
        return None
    data = _read_file(path)
    if data and store is not None:
        store.import_legacy(path, data, keep=_keep_legacy(path), source=info)
    return data


def read_chunk_path(path: str) -> Optional[bytes]:
    """A chunk's bytes, by its old file path."""
    store, parsed = _store_and_key(path)
    if store is None:
        return _read_legacy(None, path)
    col, row, zoom, maptype = parsed
    data = store.get(col, row, zoom, maptype)
    if data:
        return data
    if store.legacy_pending():
        return _read_legacy(store, path)
    return None


def read_chunk_paths(
    paths: Iterable[str],
    legacy_reader: Optional[Callable[[list], dict]] = None,
    no_imagery_out: Optional[set] = None,
) -> dict:
    """``{path: bytes}`` for the chunks among ``paths`` that are stored.

    Paths of one texture are read with one range scan per band. Misses fall
    back to ``legacy_reader(paths)`` (default: plain reads) while old-layout
    files remain, and what it finds moves into the store. ``no_imagery_out``
    receives the paths the provider is remembered to have nothing for.
    """
    paths = list(paths)
    result: dict = {}
    groups: dict[tuple, list[tuple[str, int, int]]] = {}
    plain: list[str] = []
    for path in paths:
        store, parsed = _store_and_key(path)
        if store is None:
            plain.append(path)
            continue
        col, row, zoom, maptype = parsed
        groups.setdefault((id(store), maptype, zoom), []).append((path, col, row))
    stores = {}
    for path in paths:
        store, _parsed = _store_and_key(path)
        if store is not None:
            stores[id(store)] = store
    legacy_misses = {}
    for (store_id, maptype, zoom), items in groups.items():
        store = stores[store_id]
        seen: set = set()
        found = store.get_many(
            maptype, zoom, [(col, row) for _path, col, row in items], no_imagery=seen
        )
        legacy = store.legacy_pending()
        for path, col, row in items:
            data = found.get((col, row))
            if data:
                result[path] = data
            elif (col, row) in seen:
                if no_imagery_out is not None:
                    no_imagery_out.add(path)
            elif legacy:
                source = store.legacy_path(path)
                info = cache_files.legacy_stat(store.cache_dir, source)
                if info is not None:
                    legacy_misses[source] = (path, store, info)
    reader = legacy_reader or (
        lambda items: {p: d for p in items if (d := _read_file(p)) is not None}
    )
    if plain:
        roots = {}
        for path in plain:
            root, source = _legacy_location(None, path, roots)
            info = cache_files.legacy_stat(root, source)
            if info is not None:
                legacy_misses[source] = (path, None, info)
    if legacy_misses:
        recovered = reader(list(legacy_misses))
        for path, data in recovered.items():
            if path not in legacy_misses:
                continue
            requested, store, info = legacy_misses[path]
            if store is not None:
                store.import_legacy(path, data, keep=_keep_legacy(path), source=info)
            result[requested] = data
    return result


def lookup_chunk_path(path: str) -> tuple[Optional[bytes], bool]:
    """``(bytes or None, provider has no imagery)`` for a chunk, by its old path.

    One query answers both, so a miss costs no second look, and none at all
    moments after the texture's own lookup found the chunk not stored.
    """
    store, parsed = _store_and_key(path)
    if store is None:
        return _read_legacy(None, path), False
    col, row, zoom, maptype = parsed
    seen: set = set()
    data = store.get_many(
        maptype, zoom, [(col, row)], no_imagery=seen, trust_missed=True
    ).get((col, row))
    if data:
        return data, False
    if seen:
        return None, True
    if store.legacy_pending():
        return _read_legacy(store, path), False
    return None, False


def chunk_path_exists(path: str) -> bool:
    store, parsed = _store_and_key(path)
    if store is None:
        return cache_files.legacy_stat(*_legacy_location(None, path)) is not None
    col, row, zoom, maptype = parsed
    if store.contains_many(maptype, zoom, [(col, row)]):
        return True
    return store.legacy_pending() and cache_files.legacy_stat(*_legacy_location(store, path)) is not None


def chunk_paths_present(paths: Iterable[str]) -> set:
    """The paths among ``paths`` whose chunk is stored (or still a file)."""
    paths = list(paths)
    present = set()
    roots = {}
    groups: dict[tuple, list[tuple[str, int, int]]] = {}
    stores = {}
    for path in paths:
        store, parsed = _store_and_key(path)
        if store is None:
            if cache_files.legacy_stat(*_legacy_location(None, path, roots)):
                present.add(path)
            continue
        col, row, zoom, maptype = parsed
        stores[id(store)] = store
        groups.setdefault((id(store), maptype, zoom), []).append((path, col, row))
    for (store_id, maptype, zoom), items in groups.items():
        store = stores[store_id]
        found = store.contains_many(maptype, zoom, [(c, r) for _p, c, r in items])
        legacy = store.legacy_pending()
        for path, col, row in items:
            if (col, row) in found or (legacy and cache_files.legacy_stat(*_legacy_location(store, path))):
                present.add(path)
    return present


def write_chunk_path(
    path: str,
    data: bytes,
    *,
    keep: bool = False,
    file_writer: Optional[Callable[[str, bytes], bool]] = None,
) -> bool:
    """Store a chunk by its old file path (or write the file, store off)."""
    store, parsed = _store_and_key(path)
    if store is None:
        if file_writer is not None:
            return bool(file_writer(path, data))
        directory = os.path.dirname(str(path))
        try:
            os.makedirs(directory, exist_ok=True)
            temp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(temp, "wb") as handle:
                handle.write(data)
            os.replace(temp, path)
            return True
        except OSError:
            return False
    col, row, zoom, maptype = parsed
    return store.put(col, row, zoom, maptype, data, keep=keep)


def remove_chunk_path(path: str) -> None:
    store, parsed = _store_and_key(path)
    if store is not None:
        col, row, zoom, maptype = parsed
        store.delete(col, row, zoom, maptype)
    root, path = _legacy_location(store, path)
    info = cache_files.legacy_stat(root, path)
    if info is None:
        return
    try:
        cache_files.remove_legacy(root, path, info)
    except OSError:
        pass


def mark_no_imagery_path(path: str) -> bool:
    store, parsed = _store_and_key(path)
    if store is None:
        return False
    col, row, zoom, maptype = parsed
    return store.mark_no_imagery(col, row, zoom, maptype)


def no_imagery_paths(paths: Iterable[str]) -> set:
    """The paths among ``paths`` the provider is remembered to have nothing for."""
    found = set()
    groups: dict[tuple, list[tuple[str, int, int]]] = {}
    stores = {}
    for path in paths:
        store, parsed = _store_and_key(path)
        if store is None:
            continue
        col, row, zoom, maptype = parsed
        stores[id(store)] = store
        groups.setdefault((id(store), maptype, zoom), []).append((path, col, row))
    for (store_id, maptype, zoom), items in groups.items():
        seen: set = set()
        stores[store_id].get_many(
            maptype, zoom, [(c, r) for _p, c, r in items], no_imagery=seen
        )
        found.update(path for path, col, row in items if (col, row) in seen)
    return found


def no_imagery_path(path: str) -> bool:
    """Whether the store remembers the provider having nothing for this chunk."""
    store, parsed = _store_and_key(path)
    if store is None:
        return False
    col, row, zoom, maptype = parsed
    seen: set = set()
    store.get_many(maptype, zoom, [(col, row)], no_imagery=seen)
    return bool(seen)


def present_chunk_names(cache_dir: str) -> set:
    """Old-layout names of every chunk held with data under ``cache_dir``."""
    names = set()
    store = store_for(cache_dir)
    if store is not None:
        for col, row, zoom, maptype, status, _size, _fetched in store.iter_chunks():
            if status & _STATUS_KIND == STATUS_DATA:
                names.add(chunk_file_name(col, row, zoom, maptype))
        if not store.legacy_pending():
            return names
    root = store.cache_dir if store is not None else cache_files.resolve_root(cache_dir)
    names.update(entry.name for entry, _ in cache_files.legacy_files(root))
    return names
