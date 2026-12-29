"""
dynamic_dds_cache.py - Persistent DDS cache for AutoOrtho

Stores pre-built DDS textures on disk across sessions so that subsequent
loads skip the expensive JPEG-decode + DXT-compress pipeline entirely.

The DDS cache stores fully-built textures derived from JPEG tiles.

Key features:
- Persistent across sessions with configurable disk-budget enforcement
- Staleness detection via DDM metadata sidecar files
- ZL upgrade support with mipmap shifting (reuses existing mipmaps)
- LRU eviction when disk budget is exceeded
- Atomic file writes (temp + os.replace) for crash safety
- Thread-safe with minimal lock contention
"""

import json
import functools
import hashlib
import logging
import os
import re
import struct
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Dict, List, NamedTuple, Optional, Tuple

try:
    from autoortho.dds_manifest import (
        MipmapSource,
        RowBuildManifest,
        manifests_from_dict,
        manifests_to_dict,
    )
except ImportError:
    from dds_manifest import (
        MipmapSource,
        RowBuildManifest,
        manifests_from_dict,
        manifests_to_dict,
    )

try:
    from autoortho.diagnostics import profiled_stage
except ImportError:
    from diagnostics import profiled_stage

try:
    from autoortho import cache_files, chunk_store
except ImportError:
    import cache_files, chunk_store

from .disk_usage import allocated_size


_recent_dds = os.environ.get("AO_RECENT_DDS_MB") in ("16", "32")


def _forget_tail(file):
    """Invalidate before an in-place write, including a repair of missing imagery."""
    from . import AoFast
    native = AoFast.load()
    if native is not None:
        native.forget_tail(file)


def _remember_tail(path, writer, data, offsets, total_size, count):
    """Only contiguous, newly written level 4 through the end, under the store lock."""
    try:
        if writer is None or memory_tight() or set(data) != set(range(4, count)):
            return
        start = pos = offsets[4][0]
        parts = []
        for i in range(4, count):
            part = data[i]
            if not isinstance(part, bytes) or offsets[i][0] != pos or len(part) != offsets[i][1]:
                return
            parts.append(part)
            pos += len(part)
        if pos != total_size:
            return
        from . import AoFast
        native = AoFast.load()
        if native is None or not native.recent_enabled:
            return
        # Windows stamps the final write time on close. Check the identity
        # against the actual writer before sampling the closed generation.
        with open(path, "rb") as f:
            saved = os.fstat(f.fileno())
            if saved.st_size == total_size and saved.st_ino and os.path.samestat(writer, saved):
                native.remember_tail(f, start, parts)
    except Exception:
        logging.getLogger(__name__).debug("Recent DDS admission skipped", exc_info=True)


try:
    import zstandard
    _HAS_ZSTD = True
except ImportError:
    _HAS_ZSTD = False

log = logging.getLogger(__name__)

DDS_HEADER_BYTES = 128


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _k32.DeviceIoControl.restype = wintypes.BOOL
    _k32.SetFilePointerEx.argtypes = [
        wintypes.HANDLE, ctypes.c_longlong,
        ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD,
    ]
    _k32.SetFilePointerEx.restype = wintypes.BOOL
    _k32.SetEndOfFile.argtypes = [wintypes.HANDLE]
    _k32.SetEndOfFile.restype = wintypes.BOOL
    _FSCTL_SET_SPARSE = 0x000900C4
    _FILE_BEGIN = 0


def _extend_sparse(f, size: int) -> None:
    """Grow an open file to ``size`` without writing the gap.

    ``truncate()`` is sparse on ext4 and APFS but not on Windows: the C
    runtime extends a file by writing zeros, so every 8192 px skeleton wrote
    about 45 MB and took tens of milliseconds. On Windows the file is marked
    sparse first (where the volume supports it) and its end moved with
    ``SetEndOfFile``, so unwritten rows cost no disk space and later writes
    deep in the file do not zero-fill everything before them.
    """
    if os.name != "nt":
        f.truncate(size)
        return
    f.flush()
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(f.fileno()))
    returned = wintypes.DWORD()
    # FAT32 and exFAT have no sparse files; the end still moves without
    # writing, they just zero-fill when a later write lands past it.
    _k32.DeviceIoControl(handle, _FSCTL_SET_SPARSE, None, 0, None, 0,
                         ctypes.byref(returned), None)
    position = ctypes.c_longlong()
    if (not _k32.SetFilePointerEx(handle, size, ctypes.byref(position), _FILE_BEGIN)
            or not _k32.SetEndOfFile(handle)):
        raise ctypes.WinError(ctypes.get_last_error())


class _SizeShim:
    """The two tile fields ``_is_stale`` reads, for checks without a Tile."""

    class _DDS:
        def __init__(self, total_size):
            self.total_size = total_size

    def __init__(self, max_zoom, total_size):
        self.max_zoom = max_zoom
        self.dds = self._DDS(total_size)


class _QueuedRowTile:
    """What persisting a queued row needs of its tile, taken when the row is
    queued. Rows now wait up to ``ROW_PERSIST_GRACE_S``, and a tile closed
    meanwhile has dropped its DDS (``Tile.close``), from which a new row
    file's metadata takes the texture's size."""

    class _DDS:
        def __init__(self, dds):
            self.width = dds.width
            self.height = dds.height
            self.mipMapCount = dds.mipMapCount

    def __init__(self, tile):
        self.id = getattr(tile, "id", None)
        self.row = tile.row
        self.col = tile.col
        self.maptype = tile.maptype
        self.tilename_zoom = tile.tilename_zoom
        self.max_zoom = getattr(tile, "max_zoom", None)
        self.dds = self._DDS(tile.dds)

    @classmethod
    def of(cls, tile):
        try:
            return cls(tile)
        except AttributeError:
            return tile


class _DirectInfo(NamedTuple):
    """The parts of an entry's .ddm a direct open needs (see open_direct)."""

    sig: tuple  # (.ddm size, .ddm mtime_ns, .dds size, .dds mtime_ns)
    max_zl: object
    fmt: object
    comp: object
    disk_compression: object
    width: int
    height: int
    full: bool  # every level populated, mipmap 0 servable
    finest_run: Optional[int]
    needs_healing: bool
    dds_size: int
    dds_mtime_ns: int
    no_imagery_chunks: int  # lower-zoom chunks where the provider has none
    # The levels the entry says it holds (populated_mipmaps), and how many
    # it has; for live tiles reading levels from the file (held_levels).
    populated: frozenset = frozenset()
    mm_count: int = 0


def mm0_row_layout(width: int, height: int, fmt) -> Tuple[int, int, int]:
    """(start, row_bytes, rows) of mipmap 0's 256-pixel rows in a DDS file."""
    block = 16 if str(fmt).upper() in ("BC3", "DXT5") else 8
    length = max(1, (width * height) >> 4) * block
    rows = max(1, (height + 255) // 256)
    return DDS_HEADER_BYTES, length // rows, rows


def level_layout(width: int, height: int, fmt) -> List[Tuple[int, int]]:
    """(start, length) of every level of a DDS file, as pydds lays them out."""
    block = 16 if str(fmt).upper() in ("BC3", "DXT5") else 8
    out = []
    start = DDS_HEADER_BYTES
    while width >= 1 and height >= 1:
        length = max(1, (width * height) >> 4) * block
        out.append((start, length))
        start += length
        width >>= 1
        height >>= 1
    return out


def _rows_match(raw: bytes, manifests, width: int, height: int, fmt) -> bool:
    """Every mipmap-0 row of ``raw`` matches its row manifest."""
    start, row_bytes, rows = mm0_row_layout(width, height, fmt)
    if set(manifests) != set(range(rows)):
        return False
    for row in range(rows):
        begin = start + row * row_bytes
        if not manifests[row].validate_data(raw[begin:begin + row_bytes]):
            return False
    return True


def _writes_allowed_default() -> bool:
    return True


# Replaced by getortho with the disk brake's check: new DDS entries are
# skipped while the cache drive is nearly full.
writes_allowed = _writes_allowed_default


def _memory_tight_default() -> bool:
    return False


# Replaced by getortho with the RAM brake's last state (no new sample): no
# rows are held in memory past their grace while it is on. Called under the
# row queue's lock: it must take no lock of the cache's.
memory_tight = _memory_tight_default

# Current DDM schema version. Bump when the metadata format changes
# in a backwards-incompatible way.
# v2 -> v3: added "populated_mipmaps" for incremental DDS persistence
# v3 -> v4: adds crash-safe, row-addressable partial mipmap-0 persistence.
# v4 -> v5: makes immutable, checksummed mipmap-zero row manifests mandatory.
DDM_VERSION = 5

# The start scan leaves a texture file without metadata alone while it is
# younger than this: a store writes the texture first, its metadata after.
ORPHAN_MIN_AGE_S = 60.0

# Level stores waiting on the maintenance pool hold their levels' bytes; past
# this many, a level store runs on the caller's thread instead.
INCREMENTAL_PENDING_LIMIT = 256 * 1024 * 1024

# Windows refuses to replace a file that anything has open, and X-Plane often
# has the older one open when a texture is finished (ready share plan, R21).
# A store tries again this often, for this long.
REPLACE_RETRY_S = 0.05
REPLACE_WAIT_S = 2.0

# Metadata is open only while someone reads it, and is written under the
# texture's lock: fewer, shorter tries.
DDM_REPLACE_RETRY_S = 0.01
DDM_REPLACE_TRIES = 5


def _env_seconds(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return float(default)


def _env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


# OrthoStreamXP gap plan, A1: an exact mipmap-0 row waits this long in the
# queue before it is appended to the texture's .ddm.rows file, and is dropped
# when the whole texture is stored meanwhile (its file holds the row). On ref1
# 96 % of complete stores landed within 60 s of the texture's first level-0
# read, the median 1.2 s, so writing every row at once wrote level 0 twice
# (9.2 GB). A crash loses at most this much of rows; they are built again from
# their images. Internal switch AO_ROW_PERSIST_GRACE_S (0: write at once).
ROW_PERSIST_GRACE_S = _env_seconds("AO_ROW_PERSIST_GRACE_S", 60.0)
# Write-once rows (OrthoStreamXP gap plan, item 8). When a texture's grace
# ends while its level 0 is still on its way to the complete store (a job
# builds the rest of the level, the complete store is queued, or level 0 is
# whole in a tile X-Plane has open), its rows wait one more grace instead of
# going to the row file, up to ROW_PERSIST_HOLD_MAX_S after its first row was
# queued. On ref1 (R3) 605 rows (0.59 GiB) went to row files after their
# grace and all but 0.07 GiB of them belonged to textures stored whole later,
# which wrote level 0 a second time. The tile answers (``hold_while``: no
# locks, it runs under the queue's); a flush, the shutdown and the queue's
# soft limit write them as before. A crash loses at most this much of rows,
# built again from their images. Internal switches
# AO_ROW_HOLD_WHILE_LEVEL0_QUEUED (0: off) and AO_ROW_PERSIST_HOLD_MAX_S.
ROW_HOLD_WHILE_LEVEL0_QUEUED = _env_flag("AO_ROW_HOLD_WHILE_LEVEL0_QUEUED", True)
ROW_PERSIST_HOLD_MAX_S = _env_seconds("AO_ROW_PERSIST_HOLD_MAX_S", 300.0)
# The row queue's memory. Past the soft limit (half of the hard one) the
# oldest texture's rows are written before their grace ends; past the hard
# limit a row is not queued (the tile counts it as not persisted).
PARTIAL_ROW_QUEUE_HARD_BYTES = 512 * 1024 * 1024
# Textures stored complete in this session: a row queued for one later is
# dropped at once. Forgotten when the entry goes.
_COMPLETE_KEYS_MAX = 4096
# A3: a complete store over a partial uncompressed entry writes only the
# levels the file lacks, in place. Internal switch AO_DDS_COMPLETE_IN_PLACE.
COMPLETE_IN_PLACE = _env_flag("AO_DDS_COMPLETE_IN_PLACE", True)
# Write-once rows, part 2 (OrthoStreamXP gap plan, item 8): a row of an
# entry whose file the in-place complete store may write into (A3: plain,
# full size, this zoom, format and compressor, some levels but not level 0)
# is written at its place in that file instead of a row record, synced, and
# only then named in the metadata (``partial_mipmaps["0"]["in_file"]``). The
# complete store later reads such rows back and keeps those equal to its
# own instead of writing level 0 again. Every row read from the file is
# checked against its manifest, as row records are. Internal switch
# AO_DDS_ROWS_IN_PLACE.
ROWS_IN_PLACE = _env_flag("AO_DDS_ROWS_IN_PLACE", True)
_SUPPORTED_DDM_VERSIONS = frozenset((DDM_VERSION,))

# A row record is deliberately endian-explicit and contains no native-sized
# values, so caches can be moved between Windows and POSIX installations.
_ROW_RECORD_MAGIC = b"DDRR"
_ROW_RECORD_SCHEMA = 1
_ROW_RECORD_HEADER = struct.Struct(">4sBIQI32s")
_MAX_ROW_RECORD_SIZE = 128 * 1024 * 1024


# Predicate on a chunk JPEG file name: True for files kept for good (the
# low-zoom base, imagery of tiles downloaded on the map). Set by getortho.
protect_jpeg = None
# Predicate on a DDS path: True for built textures of tiles whose imagery
# is kept (kept_imagery.dds_protector). LRU eviction skips them.
protect_dds = None
# ``bump_stat(name, n)``: getortho's batched counter. Without it every count
# is a round trip to the parent's statistics store, one at a time over the
# worker's single connection, and open_direct counts on every texture open
# (ready share plan, R13).
bump_stat = None

# Eviction deletes entries smaller than this only when deleting every
# larger one was not enough. A partial entry is a sparse file that uses
# about 0.1 MB (its coarse levels): deleting it frees nothing and loses a
# texture X-Plane reads at those levels on every pass over the route, while
# one complete 8,192 px texture is 44.7 MB (ready share plan, R10).
_EVICT_SMALL_BYTES = 1024 * 1024

# NTFS says what a sparse file uses only once its data has left the system's
# write cache: 0 right after the write, the real figure seconds later (6 s
# and more measured; at once after a flush, which the store path does not
# pay for). An entry is measured again for this long after each store
# (``remeasure_recent``, called from the tile cacher's housekeeping loop).
_REMEASURE_SECONDS = 60.0

# A cache entry's metadata file: <row>_<col>_z<target zoom>.ddm
# (utils/cache_paths.get_dds_cache_path).
_ENTRY_FILE = re.compile(r"^(\d+)_(\d+)_z(\d+)\.ddm$")
# The finest zoom a tile is named at, with room to spare.
_MAX_TILE_ZOOM = 24


def cleanup_source_jpegs(cache_dir: str, col: int, row: int,
                         tilename_zoom: int, max_zoom: int, min_zoom: int,
                         width: int, height: int, maptype: str,
                         budget_manager=None) -> int:
    """Delete source JPEG chunks after a complete DDS is stored.

    Enumerates chunk files at every zoom level used by the tile's mipmaps
    (max_zoom down to min_zoom) and deletes them.  Coordinate scaling
    mirrors ``_get_quick_zoom()``.

    Returns the number of files successfully deleted.
    """
    deleted = 0
    bytes_freed = 0
    store = chunk_store.store_for(cache_dir)
    legacy_files = store is None or store.legacy_pending()
    if legacy_files:
        cache_dir = store.cache_dir if store is not None else cache_files.resolve_root(cache_dir)
    for zoom in range(max_zoom, min_zoom - 1, -1):
        zoom_diff = tilename_zoom - zoom
        if zoom_diff >= 0:
            scaled_col = col >> zoom_diff
            scaled_row = row >> zoom_diff
            scaled_width = max(1, width >> zoom_diff)
            scaled_height = max(1, height >> zoom_diff)
        else:
            shift = -zoom_diff
            scaled_col = col << shift
            scaled_row = row << shift
            scaled_width = width << shift
            scaled_height = height << shift

        if store is not None:
            keys = [
                (c, r)
                for r in range(scaled_row, scaled_row + scaled_height)
                for c in range(scaled_col, scaled_col + scaled_width)
                if protect_jpeg is None
                or not protect_jpeg(f"{c}_{r}_{zoom}_{maptype}.jpg")
            ]
            if keys:
                count, freed = store.delete_many(
                    maptype, zoom, keys, return_bytes=True
                )
                deleted += count
                bytes_freed += freed
            if not legacy_files:
                continue
        for r in range(scaled_row, scaled_row + scaled_height):
            for c in range(scaled_col, scaled_col + scaled_width):
                jpeg_name = f"{c}_{r}_{zoom}_{maptype}.jpg"
                if protect_jpeg is not None and protect_jpeg(jpeg_name):
                    continue  # the low-zoom base is kept for good
                jpeg_path = os.path.join(cache_dir, jpeg_name)
                info = cache_files.legacy_stat(cache_dir, jpeg_path)
                if info is None:
                    continue
                for attempt in range(3):
                    try:
                        if not cache_files.remove_legacy(cache_dir, jpeg_path, info):
                            break
                        deleted += 1
                        bytes_freed += info.st_size
                        break
                    except FileNotFoundError:
                        break
                    except PermissionError:
                        if attempt < 2:
                            time.sleep(0.01)
                    except OSError:
                        break

    if deleted > 0:
        log.debug(f"Cleaned up {deleted} source JPEGs for "
                  f"{col}_{row}_{maptype} z{max_zoom}")
        if budget_manager is not None and bytes_freed > 0:
            try:
                budget_manager.account_jpeg(-bytes_freed)
            except Exception:
                pass
    return deleted


class DynamicDDSCache:
    """
    Persistent disk cache for pre-built DDS textures.
    
    Sits between the FUSE layer and the build pipeline as a compiled-output
    cache. On a warm start, tiles are served from disk (~1-2ms) instead of
    being rebuilt from JPEGs (~390ms per tile).
    
    Thread Safety:
        A single ``threading.Lock`` protects the LRU metadata dict. File I/O
        is performed outside the lock when possible. Atomic writes (temp file
        + ``os.replace``) prevent corruption from concurrent access or crashes.
    """

    def __init__(
        self,
        cache_dir: str,
        max_size_mb: int = 4096,
        enabled: bool = True,
        *,
        cleanup_source_jpegs_after_store: bool = False,
        maintenance_workers: int = 2,
        partial_row_queue_bytes: int = PARTIAL_ROW_QUEUE_HARD_BYTES,
        partial_row_shutdown_timeout: float = 2.0,
        partial_row_queue_soft_bytes: Optional[int] = None,
        partial_row_grace_s: Optional[float] = None,
        partial_row_hold_max_s: Optional[float] = None,
        partial_row_hold_queue_bytes: Optional[int] = None,
    ):
        """
        Args:
            cache_dir: Base cache directory (same as CFG.paths.cache_dir).
            max_size_mb: Maximum combined disk usage in MB for DDS data,
                         DDM metadata, and partial-row sidecars.
                         Set to 0 for unlimited cache size.
            enabled: Master enable flag. When False, all methods are no-ops.
            partial_row_queue_bytes: Rows queued for persistence past this
                         many bytes are refused (the hard limit).
            partial_row_queue_soft_bytes: Past this many queued bytes rows
                         are written before their grace ends (default: half
                         the hard limit).
            partial_row_grace_s: How long a queued row waits for its
                         texture's complete store (``ROW_PERSIST_GRACE_S``).
            partial_row_hold_max_s: How long after a texture's first queued
                         row its rows may still be held while its level 0
                         is on its way (``ROW_PERSIST_HOLD_MAX_S``).
            partial_row_hold_queue_bytes: Above this many queued bytes no
                         rows are held past their grace (default: half the
                         soft limit).
        """
        self._cache_dir = cache_dir
        self._dds_root = cache_files.dds_root(cache_dir)
        self._max_size = max_size_mb * 1024 * 1024 if max_size_mb > 0 else 0  # 0 = unlimited
        self._enabled = enabled
        self._current_size = 0
        self._cleanup_source_jpegs_after_store = bool(
            cleanup_source_jpegs_after_store
        )
        # Persist mipmap 0 only when every row is real target imagery
        # (set from [streaming] real_from_index by getortho).
        self.real_only = False
        self._maintenance = ThreadPoolExecutor(
            max_workers=max(1, min(8, int(maintenance_workers))),
            thread_name_prefix="dds-cache",
        )
        self._maintenance_lock = threading.Lock()
        self._incremental_pending_lock = threading.Lock()
        self._incremental_pending_bytes = 0
        self._snapshot_bytes = 0
        self._trace_snapshots = os.environ.get("AO_LATE_READ_TRACE", "").strip().lower() in (
            "1", "true", "yes", "on",
        )
        self._closed = False
        self._scan_complete = threading.Event()
        self._partial_row_queue_limit = max(0, int(partial_row_queue_bytes))
        self._partial_row_queue_soft = (
            self._partial_row_queue_limit // 2
            if partial_row_queue_soft_bytes is None
            else max(0, int(partial_row_queue_soft_bytes))
        )
        self._partial_row_grace = max(0.0, float(
            ROW_PERSIST_GRACE_S if partial_row_grace_s is None
            else partial_row_grace_s
        ))
        self._partial_row_hold_max = max(0.0, float(
            ROW_PERSIST_HOLD_MAX_S if partial_row_hold_max_s is None
            else partial_row_hold_max_s
        ))
        self._partial_row_hold_bytes = (
            self._partial_row_queue_soft // 2
            if partial_row_hold_queue_bytes is None
            else max(0, int(partial_row_hold_queue_bytes))
        )
        # Graces a texture's rows were held for (write-once rows), and the
        # counters of those holds waiting for the worker to send them.
        self._partial_row_held = 0
        self._partial_row_hold_counts: Dict[str, int] = {}
        # Queue keys whose complete store failed or was refused in this
        # session: never held again (their tile still says level 0 is on
        # its way), and those whose held rows are written next.
        self._partial_row_no_hold: OrderedDict = OrderedDict()
        self._partial_row_released: OrderedDict = OrderedDict()
        # The grace's clock (tests replace it).
        self._partial_row_clock = time.monotonic
        # Callers of flush_partial_rows waiting: the worker skips the grace.
        self._partial_row_flushers = 0
        self._partial_row_queue_peak = 0
        self._partial_row_superseded = 0
        # Keys (as _tile_key) of textures stored complete in this session.
        self._complete_keys: OrderedDict = OrderedDict()
        self._partial_row_shutdown_timeout = max(0.0, partial_row_shutdown_timeout)
        # key -> {"tile", "rows", "since"}; keys in the order they were first
        # queued, so the first is the one whose grace ends first.
        self._partial_row_queue = {}
        self._partial_row_queue_bytes = 0
        self._partial_row_condition = threading.Condition()
        self._partial_row_stop = False
        self._partial_row_active = False
        self._partial_row_worker = None
        self._partial_row_coalesced = 0
        self._partial_row_dropped = 0
        self._partial_row_persisted = 0
        # Rows the cache did not take. Most are ordinary (the tile was
        # completed or superseded meanwhile); worker exceptions are not.
        self._partial_row_not_persisted = 0
        self._partial_row_worker_exceptions = 0
        self._tile_locks = {}
        self._tile_locks_guard = threading.Lock()

        # LRU tracking: tile_key -> (dds_path, ddm_path, size, last_access)
        # Ordered from oldest to newest access.
        self._entries: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

        # In-flight healing guard (prevents duplicate patch work)
        self._healing_in_progress: set = set()

        # Told of entries stored (entry_stored(key)) and deleted
        # (entry_gone(key)), on whatever thread does it: the native open's
        # table of ready textures (native_open.py).
        self.entry_listener = None

        # Optional DiskBudgetManager reference, set by getortho after startup.
        self._budget_manager = None

        # Network healing callback: set by getortho.py to dispatch network
        # downloads for chunks that can't be healed from disk cache alone.
        # Signature: callback(tile, indices_to_heal: List[int]) -> None
        self._network_heal_callback = None

        # Guard to prevent duplicate network healing dispatches.
        # Protected by self._lock for thread safety.
        self._network_healing_in_progress: set = set()

        # key -> when it was last stored, for remeasure_recent. Under _lock.
        self._recent_stores: Dict[object, float] = {}

        # Statistics
        self._hits = 0
        self._misses = 0
        self._stores = 0
        self._evictions = 0
        self._upgrades = 0

        # Disk compression settings (read once from config)
        self._compression, self._compression_level = self._get_compression_settings()
        if self._compression == "zstd" and not _HAS_ZSTD:
            log.warning("zstandard not installed - DDS cache compression disabled")
            self._compression = "none"
        # Direct reads (see open_direct): finished textures are served from
        # their cache file, which must be stored uncompressed.
        self.serve_from_disk = self._serve_from_disk_setting()
        if self.serve_from_disk:
            self._compression = "none"
        # Entries open for direct reads: key -> number of open handles.
        # Eviction skips them (guarded by self._lock).
        self._pins: Dict[str, int] = {}
        self._promoting: set = set()
        # What a direct open needs from each entry's .ddm, parsed once and
        # kept while the .ddm and the .dds keep their size and time
        # (see _direct_info). Without it every open read and parsed the
        # sidecar: half a millisecond of Python per open.
        self._direct_memo: OrderedDict = OrderedDict()
        self._direct_memo_lock = threading.Lock()
        # dds path -> {(size, mtime_ns) after a level-0 row written into the
        # file: the (size, mtime_ns) before the row writes that led to it}.
        # read_levels takes such a write for no change to levels 1 and up
        # (they are outside level 0's range). Guarded by _direct_memo_lock.
        self._row_write_sigs: OrderedDict = OrderedDict()

        if self._enabled:
            os.makedirs(self._dds_root, exist_ok=True)
            self._partial_row_worker = threading.Thread(
                target=self._partial_row_worker_main,
                name="dds-partial-rows",
                daemon=True,
            )
            self._partial_row_worker.start()
            log.info(f"DynamicDDSCache initialized: {self._dds_root} "
                     f"(max={max_size_mb}MB, compression={self._compression})")

    @staticmethod
    def _safe_file_size(path: str) -> int:
        """Disk space ``path`` uses, 0 when it is not there."""
        try:
            return allocated_size(path)
        except OSError:
            return 0

    @classmethod
    def _entry_disk_size(cls, dds_path: str, ddm_path: str) -> int:
        """Disk space one entry uses: its texture, metadata and row records.

        What is allocated, not the files' sizes: a partial entry's texture
        is a sparse file as large as the whole texture with only its coarse
        levels written (see disk_usage.py). It grows as levels and rows are
        added, so every store measures it again (``_record_store``).
        """
        return sum(
            cls._safe_file_size(path)
            for path in (
                dds_path,
                ddm_path,
                cls._row_records_path(ddm_path),
            )
        )

    def _record_store(
        self,
        key,
        dds_path: str,
        ddm_path: str,
        *,
        count_store: bool = True,
    ) -> None:
        size = self._entry_disk_size(dds_path, ddm_path)
        old_size = 0
        with self._lock:
            if key in self._entries:
                old_size = self._entries[key][2]
                self._current_size -= old_size
            self._entries[key] = (dds_path, ddm_path, size, time.time())
            self._entries.move_to_end(key)
            self._current_size += size
            # What was just written may not be counted yet.
            self._recent_stores[key] = time.monotonic()
            if count_store:
                self._stores += 1
            over_limit = (
                self._max_size > 0 and self._current_size > self._max_size
            )
        if self._budget_manager is not None:
            self._budget_manager.account_dds(size - old_size)
        self._tell("entry_stored", key)
        if over_limit:
            self._evict_lru_async()

    def _tell(self, event: str, key) -> None:
        listener = self.entry_listener
        if listener is None:
            return
        try:
            getattr(listener, event)(key)
        except Exception as exc:
            log.debug(f"DDS cache listener failed on {event}: {exc}")

    def touch(self, keys) -> None:
        """Count these entries as used now, as an open of them does: the
        native open serves opens the cache does not see."""
        now = time.time()
        with self._lock:
            for key in keys:
                entry = self._entries.get(key)
                if entry is not None:
                    self._entries[key] = (*entry[:3], now)
                    self._entries.move_to_end(key)

    def remeasure_recent(self) -> int:
        """Measure again the entries stored in the last minute.

        The size taken at the store can be too small (``_REMEASURE_SECONDS``).
        Cheap: a few file queries per recent entry, nothing for the rest.
        Returns the bytes the count changed by.
        """
        now = time.monotonic()
        with self._lock:
            recent = list(self._recent_stores.items())
        changed = 0
        for key, stored_at in recent:
            with self._lock:
                entry = self._entries.get(key)
            size = (
                self._entry_disk_size(entry[0], entry[1])
                if entry is not None else 0
            )
            delta = 0
            with self._lock:
                current = self._entries.get(key)
                # Stored again meanwhile: that store's size is newer than
                # this one, and the entry stays on the list.
                unchanged = self._recent_stores.get(key) == stored_at
                if (
                    unchanged and entry is not None and current is not None
                    and current[:2] == entry[:2]
                ):
                    delta = size - current[2]
                    if delta:
                        # Assigning to a key that exists keeps its place in
                        # the eviction order.
                        self._entries[key] = current[:2] + (size, current[3])
                        self._current_size = max(0, self._current_size + delta)
                if unchanged and (
                    current is None or now - stored_at >= _REMEASURE_SECONDS
                ):
                    del self._recent_stores[key]
            if delta:
                changed += delta
                if self._budget_manager is not None:
                    self._budget_manager.account_dds(delta)
        with self._lock:
            over_limit = (
                self._max_size > 0 and self._current_size > self._max_size
            )
        if over_limit:
            self._evict_lru_async()
        return changed

    def _remove_entry_files(
        self,
        key,
        dds_path: str,
        ddm_path: str,
    ) -> int:
        """Delete one entry and keep both accounting layers synchronized."""
        self._tell("entry_gone", key)
        self._forget_complete_key(key)
        with self._lock:
            tracked = self._entries.pop(key, None)
            if tracked is not None:
                self._current_size = max(
                    0,
                    self._current_size - tracked[2],
                )

        before = self._entry_disk_size(dds_path, ddm_path)
        with self._tile_file_lock(ddm_path):
            self._delete_pair(dds_path, ddm_path)
        remaining = self._entry_disk_size(dds_path, ddm_path)
        freed = max(0, before - remaining)

        if remaining:
            with self._lock:
                self._entries[key] = (
                    dds_path,
                    ddm_path,
                    remaining,
                    time.time(),
                )
                self._entries.move_to_end(key, last=False)
                self._current_size += remaining

        if freed and self._budget_manager is not None:
            self._budget_manager.account_dds(-freed)
        return freed

    def wait_for_scan(self, timeout: Optional[float] = None) -> bool:
        return self._scan_complete.wait(timeout)

    def close(self) -> None:
        with self._maintenance_lock:
            if self._closed:
                return
            self._closed = True
        self.flush_partial_rows(self._partial_row_shutdown_timeout)
        with self._partial_row_condition:
            self._partial_row_stop = True
            self._partial_row_condition.notify_all()
        if self._partial_row_worker is not None:
            self._partial_row_worker.join(self._partial_row_shutdown_timeout)
        self._maintenance.shutdown(wait=True, cancel_futures=False)

    def _submit_maintenance(self, fn, *args, **kwargs) -> bool:
        with self._maintenance_lock:
            if self._closed:
                return False
            try:
                self._maintenance.submit(fn, *args, **kwargs)
            except RuntimeError:
                return False
        return True

    def enqueue_store(
        self,
        tile_id: str,
        max_zoom: int,
        dds_bytes: bytes,
        tile,
        mm0_missing_indices=None,
        mm0_fallback_indices=None,
        mm0_manifest=None,
        on_stored=None,
    ) -> bool:
        """Transfer a DDS snapshot to the maintenance pool without blocking.

        ``on_stored()`` runs on the pool once the store has landed, never
        after a failed one (see ``stored_callbacks``)."""
        try:
            snapshot = bytes(dds_bytes)
        except (TypeError, ValueError):
            return False
        args = (
            tile_id,
            max_zoom,
            snapshot,
            tile,
            mm0_missing_indices,
            mm0_fallback_indices,
            mm0_manifest,
        )
        if self._trace_snapshots:
            size = len(snapshot)

            def release():
                with self._incremental_pending_lock:
                    self._snapshot_bytes -= size

            def measured_store():
                try:
                    if self.store(*args) and on_stored is not None:
                        self._run_stored_callback(on_stored, tile_id)
                finally:
                    release()

            with self._incremental_pending_lock:
                self._snapshot_bytes += size
            if self._submit_maintenance(measured_store):
                return True
            release()
            return False

        if on_stored is None:
            return self._submit_maintenance(self.store, *args)

        def run():
            if self.store(*args):
                self._run_stored_callback(on_stored, tile_id)

        return self._submit_maintenance(run)

    # The stores below take ``on_stored``: callers may pass it.
    stored_callbacks = True
    # enqueue_partial_row takes ``hold_while`` (write-once rows).
    row_holds = True

    @staticmethod
    def _run_stored_callback(on_stored, tile_id) -> None:
        try:
            on_stored()
        except Exception as exc:
            log.debug(f"DDS cache store callback for {tile_id} failed: {exc}")

    def enqueue_incremental(self, tile_id: str, max_zoom: int,
                            row: int, col: int, maptype: str,
                            tilename_zoom: int,
                            header_bytes: bytes, total_size: int,
                            width: int, height: int, mm_count: int,
                            mipmap_data: dict,
                            mipmap_offsets: dict,
                            on_stored=None) -> bool:
        """``store_incremental`` on the maintenance pool.

        ``on_stored()`` runs once the levels have landed (or were saved
        already), never after a failed store.

        The level store reads, merges and compresses the whole texture
        file; on the read that completed the level that was time X-Plane
        waited for (ready share plan, R15). The levels are copied here, so
        the tile may close meanwhile. When more than
        ``INCREMENTAL_PENDING_LIMIT`` bytes already wait, or the pool is
        shut, the store runs here instead: a level is kept rather than
        dropped, and memory stays bounded.
        """
        try:
            data = {idx: bytes(buf) for idx, buf in mipmap_data.items()}
        except (TypeError, ValueError):
            return False
        size = sum(len(buf) for buf in data.values())
        args = (tile_id, max_zoom, row, col, maptype, tilename_zoom,
                bytes(header_bytes), total_size, width, height, mm_count,
                data, dict(mipmap_offsets))
        with self._incremental_pending_lock:
            queued = self._incremental_pending_bytes + size <= INCREMENTAL_PENDING_LIMIT
            if queued:
                self._incremental_pending_bytes += size

        if queued:
            def run():
                try:
                    stored = self.store_incremental(*args)
                finally:
                    with self._incremental_pending_lock:
                        self._incremental_pending_bytes -= size
                if stored and on_stored is not None:
                    self._run_stored_callback(on_stored, tile_id)

            if self._submit_maintenance(run):
                self._bump("dds_cache_incremental_queued")
                return True
            with self._incremental_pending_lock:
                self._incremental_pending_bytes -= size
        self._bump("dds_cache_incremental_inline")
        stored = self.store_incremental(*args)
        if stored and on_stored is not None:
            self._run_stored_callback(on_stored, tile_id)
        return stored

    # ------------------------------------------------------------------
    # Path helpers
    # ------------------------------------------------------------------

    def _tile_key(self, tile_id: str, max_zoom: int) -> str:
        """Unique key for LRU tracking."""
        return f"{tile_id}_z{max_zoom}"

    def _paths_for(self, row: int, col: int, maptype: str,
                   tilename_zoom: int, max_zoom: int) -> Tuple[str, str]:
        """Return (dds_path, ddm_path) for a tile.
        
        Uses the same DSF-based directory hierarchy as cache_paths.py.
        """
        try:
            from autoortho.utils.cache_paths import get_dds_cache_path
        except ImportError:
            from utils.cache_paths import get_dds_cache_path

        base = get_dds_cache_path(
            self._cache_dir, row, col, maptype, tilename_zoom, max_zoom, dds_root=self._dds_root
        )
        return base + ".dds", base + ".ddm"

    @staticmethod
    def _row_records_path(ddm_path: str) -> str:
        """Return the append-only row-record path associated with a DDM."""
        return ddm_path + ".rows"

    @contextmanager
    def _tile_file_lock(self, ddm_path: str):
        """Serialize row data and metadata updates across processes."""
        lock_path = ddm_path + ".lock"
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        with self._tile_locks_guard:
            thread_lock = self._tile_locks.setdefault(lock_path, threading.Lock())
        with thread_lock:
            with open(lock_path, "a+b") as lock_file:
                try:
                    if os.name == "nt":
                        import msvcrt
                        lock_file.seek(0)
                        if os.path.getsize(lock_path) == 0:
                            lock_file.write(b"\0")
                            lock_file.flush()
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                    yield
                finally:
                    try:
                        if os.name == "nt":
                            import msvcrt
                            lock_file.seek(0)
                            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass

    @contextmanager
    def _put_in_place(self, tmp_dds: str, dds_path: str, ddm_path: str):
        """Move a finished file over the texture's older one.

        The body runs under the texture's lock, with the file in place, to
        write its metadata. While Windows refuses the move (the older file is
        open) it is tried again for ``REPLACE_WAIT_S``, with the lock free in
        between. Not for a thread X-Plane waits on.
        """
        give_up = time.monotonic() + REPLACE_WAIT_S
        refused = False
        while True:
            with self._tile_file_lock(ddm_path):
                try:
                    os.replace(tmp_dds, dds_path)
                except PermissionError:
                    if time.monotonic() >= give_up:
                        self._bump("dds_cache_replace_refused")
                        raise
                    refused = True
                else:
                    if refused:
                        self._bump("dds_cache_replace_retried")
                    yield
                    return
            time.sleep(REPLACE_RETRY_S)

    # ------------------------------------------------------------------
    # DDM metadata helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_ddm(meta: object) -> bool:
        """Validate the DDM portion needed to safely consume a cache entry."""
        if not isinstance(meta, dict):
            return False
        version = meta.get("v")
        if not isinstance(version, int) or version not in _SUPPORTED_DDM_VERSIONS:
            return False

        populated = meta.get("populated_mipmaps", [])
        partial = meta.get("partial_mipmaps", {})
        if not isinstance(populated, list) or not isinstance(partial, dict):
            return False
        if any(not isinstance(mipmap, int) or mipmap < 0 for mipmap in populated):
            return False
        for mipmap, entry in partial.items():
            if (not isinstance(mipmap, str) or not mipmap.isdigit() or
                    not isinstance(entry, dict)):
                return False
            if entry.get("unit") != "chunk_row":
                return False
            total = entry.get("total")
            covered = entry.get("covered")
            if (not isinstance(total, int) or total <= 0 or
                    not isinstance(covered, list) or
                    any(not isinstance(row, int) or row < 0 or row >= total
                        for row in covered) or
                    len(set(covered)) != len(covered) or
                    not isinstance(entry.get("degraded"), list) or
                    any(
                        not isinstance(row, int)
                        or row < 0
                        or row >= total
                        for row in entry.get("degraded", [])
                    ) or
                    not isinstance(entry.get("revision"), int) or
                    entry["revision"] < 0):
                return False
            revisions = entry.get("row_revisions", {})
            if not isinstance(revisions, dict):
                return False
            if set(revisions) != {str(row) for row in covered}:
                return False
            if any(not isinstance(revision, int) or revision < 0
                   for revision in revisions.values()):
                return False
            # Rows written into the entry's file (ROWS_IN_PLACE): covered
            # rows, each named once.
            in_file = entry.get("in_file", [])
            if (not isinstance(in_file, list)
                    or any(not isinstance(row, int) for row in in_file)
                    or len(set(in_file)) != len(in_file)
                    or not set(in_file) <= set(covered)):
                return False
            if int(mipmap) in populated:
                return False
        try:
            tile_id = (
                f"{int(meta['tile_row'])}_{int(meta['tile_col'])}_"
                f"{meta['map']}_{int(meta['zl'])}"
            )
            manifests = manifests_from_dict(
                meta["mm0_manifest"],
                tile_id=tile_id,
            )
        except (KeyError, TypeError, ValueError):
            return False
        target_zoom = meta["mm0_manifest"].get("target_zoom")
        if target_zoom != meta.get("max_zl"):
            return False
        total_rows = max(1, (int(meta.get("h", 0)) + 255) // 256)
        if any(
            row < 0
            or row >= total_rows
            or len(manifest.sources) != max(
                1,
                (int(meta.get("w", 0)) + 255) // 256,
            )
            for row, manifest in manifests.items()
        ):
            return False
        if 0 in populated and set(manifests) != set(range(total_rows)):
            return False
        partial_mm0 = partial.get("0")
        if partial_mm0 is not None and set(manifests) != set(
            partial_mm0.get("covered", [])
        ):
            return False
        return True

    @staticmethod
    def _build_ddm(tile, max_zoom: int,
                   dds_format: str, compressor: str,
                   mm0_manifest,
                   disk_compression: str = "none") -> dict:
        """Build DDM metadata exclusively from immutable row manifests."""
        dds_ref = tile.dds
        width = dds_ref.width if dds_ref else 0
        height = dds_ref.height if dds_ref else 0
        mm_count = dds_ref.mipMapCount if dds_ref else 0
        manifests = dict(mm0_manifest or {})
        expected_rows = max(1, (height + 255) // 256)
        if set(manifests) != set(range(expected_rows)):
            raise ValueError("complete DDS requires every mipmap-zero row manifest")
        chunks_per_row = max(1, (width + 255) // 256)
        if any(
            manifest.tile_id != tile.id
            or manifest.target_zoom != max_zoom
            or manifest.mipmap != 0
            or len(manifest.sources) != chunks_per_row
            for manifest in manifests.values()
        ):
            raise ValueError("mipmap-zero manifest does not match the DDS")
        missing = []
        fallback = []
        for row_index, manifest in manifests.items():
            base = row_index * chunks_per_row
            missing.extend(base + index for index in manifest.missing_indices)
            fallback.extend(base + index for index in manifest.fallback_indices)
        total_chunks = chunks_per_row * expected_rows

        mipmaps = []
        for i in range(mm_count):
            mm_entry = {"zl": max_zoom - i if i < (max_zoom - 11) else 12, "complete": True}
            if i == 0 and total_chunks > 0:
                mm_entry["total"] = total_chunks
                mm_entry["valid"] = total_chunks - len(missing)
                mm_entry["complete"] = len(missing) == 0 and len(fallback) == 0
            mipmaps.append(mm_entry)

        return {
            "v": DDM_VERSION,
            "w": width,
            "h": height,
            "mm": mm_count,
            "zl": tile.tilename_zoom,
            "max_zl": max_zoom,
            "fmt": dds_format,
            "comp": compressor,
            "map": tile.maptype,
            "built": time.time(),
            "tile_row": tile.row,
            "tile_col": tile.col,
            "mipmaps": mipmaps,
            "populated_mipmaps": list(range(mm_count)),
            "partial_mipmaps": {},
            "needs_healing": len(missing) > 0 or len(fallback) > 0,
            "healing_chunks": len(missing) + len(fallback),
            "missing_indices": missing,
            "fallback_indices": fallback,
            "disk_compression": disk_compression,
            "mm0_manifest": manifests_to_dict(
                manifests,
                target_zoom=max_zoom,
            ),
        }

    @staticmethod
    def _build_ddm_incremental(row: int, col: int, maptype: str,
                               tilename_zoom: int, max_zoom: int,
                               width: int, height: int, mm_count: int,
                               dds_format: str, compressor: str,
                               populated_mipmaps: List[int],
                               disk_compression: str = "none",
                               partial_mipmaps: Optional[dict] = None,
                               mm0_manifest: Optional[dict] = None) -> dict:
        """Build a lightweight DDM v4 dict for incremental saves.

        Unlike ``_build_ddm``, this does not require the tile DDS object,
        making it safe to call outside the tile lock with captured values.
        """
        mipmaps = []
        for i in range(mm_count):
            mm_entry = {"zl": max_zoom - i if i < (max_zoom - 11) else 12,
                        "complete": i in populated_mipmaps}
            mipmaps.append(mm_entry)

        return {
            "v": DDM_VERSION,
            "w": width,
            "h": height,
            "mm": mm_count,
            "zl": tilename_zoom,
            "max_zl": max_zoom,
            "fmt": dds_format,
            "comp": compressor,
            "map": maptype,
            "built": time.time(),
            "tile_row": row,
            "tile_col": col,
            "mipmaps": mipmaps,
            "populated_mipmaps": sorted(populated_mipmaps),
            "partial_mipmaps": partial_mipmaps or {},
            "needs_healing": False,
            "healing_chunks": 0,
            "missing_indices": [],
            "fallback_indices": [],
            "disk_compression": disk_compression,
            "mm0_manifest": mm0_manifest or {
                "target_zoom": max_zoom,
                "rows": {},
            },
        }

    @staticmethod
    def _mm0_cache_complete(meta: dict) -> bool:
        """Return True only when cached mipmap 0 is safe to serve live."""
        if not meta:
            return False

        populated = meta.get("populated_mipmaps")
        if populated is not None and 0 not in populated:
            return False

        if meta.get("needs_healing"):
            return False
        if meta.get("missing_indices") or meta.get("fallback_indices"):
            return False

        try:
            tile_id = (
                f"{int(meta['tile_row'])}_{int(meta['tile_col'])}_"
                f"{meta['map']}_{int(meta['zl'])}"
            )
            manifests = manifests_from_dict(
                meta["mm0_manifest"],
                tile_id=tile_id,
            )
        except (KeyError, TypeError, ValueError):
            return False
        if not manifests or not all(
            manifest.is_exact for manifest in manifests.values()
        ):
            return False

        mipmaps = meta.get("mipmaps") or []
        if mipmaps:
            mm0 = mipmaps[0]
            if mm0.get("complete") is False:
                return False
            total = mm0.get("total", 0)
            valid = mm0.get("valid", total)
            if total > 0 and valid < total:
                return False

        return True

    @staticmethod
    def _validate_mm0_manifest_bytes(
        tile,
        max_zoom: int,
        dds_bytes: bytes,
        manifests,
    ) -> bool:
        try:
            manifest_map = dict(manifests or {})
            mm0 = tile.dds.mipmap_list[0]
            row_count = max(1, (tile.dds.height + 255) // 256)
            row_bytes = mm0.length // row_count
            if set(manifest_map) != set(range(row_count)):
                return False
            for row, manifest in manifest_map.items():
                if (
                    manifest.tile_id != tile.id
                    or manifest.target_zoom != max_zoom
                    or manifest.mipmap != 0
                    or manifest.row_index != row
                ):
                    return False
                start = mm0.startpos + row * row_bytes
                if not manifest.validate_data(
                    dds_bytes[start:start + row_bytes]
                ):
                    return False
            return True
        except (AttributeError, TypeError, ValueError):
            return False

    @staticmethod
    def _write_ddm(ddm_path: str, meta: dict) -> None:
        """Write DDM metadata atomically."""
        tmp = ddm_path + f".tmp.{os.getpid()}"
        try:
            text = json.dumps(meta, separators=(",", ":"))
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            for left in reversed(range(DDM_REPLACE_TRIES)):
                try:
                    os.replace(tmp, ddm_path)
                    break
                except PermissionError:
                    if not left:
                        raise
                    time.sleep(DDM_REPLACE_RETRY_S)
            DynamicDDSCache._count_write("sidecar", len(text), fsyncs=1)
        except Exception:
            # Clean up temp file on failure
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def _read_ddm(ddm_path: str) -> Optional[dict]:
        """Read and parse DDM metadata. Returns None on any error."""
        try:
            with open(ddm_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            return meta if DynamicDDSCache._validate_ddm(meta) else None
        except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, ValueError):
            return None

    # ------------------------------------------------------------------
    # Staleness detection
    # ------------------------------------------------------------------

    def _is_stale(self, meta: dict, tile, dds_path: str) -> bool:
        """Check if a cached DDS entry is stale and needs rebuilding.
        
        NOTE: Does NOT check ZL mismatch. ZL upgrades are handled separately
        in load() via find_upgrade_candidate() to enable mipmap shifting.
        
        Staleness rules:
        1. fmt != current DXT format -> config changed
        2. comp != current compressor -> config changed
        3. File size mismatch vs expected -> corruption
        """
        try:
            from autoortho.aoconfig import CFG
        except ImportError:
            from aoconfig import CFG  # type: ignore[no-redef]

        # Rule 1: DXT format changed
        current_fmt = CFG.pydds.format.upper()
        if current_fmt in ("DXT1",):
            current_fmt = "BC1"
        elif current_fmt in ("DXT5",):
            current_fmt = "BC3"
        if meta.get("fmt") != current_fmt:
            log.debug(f"DDS stale: format changed ({meta.get('fmt')} -> {current_fmt})")
            return True

        # Rule 2: Compressor changed
        current_comp = CFG.pydds.compressor.upper()
        if meta.get("comp") != current_comp:
            log.debug(f"DDS stale: compressor changed ({meta.get('comp')} -> {current_comp})")
            return True

        # Rule 3: File size validation (uncompressed files only)
        # Compressed files have variable on-disk sizes; corruption is caught
        # by zstd decompression failure in load() instead.
        if meta.get("disk_compression", "none") == "none":
            if meta.get("max_zl") == tile.max_zoom and tile.dds is not None:
                expected_size = tile.dds.total_size
                try:
                    actual_size = os.path.getsize(dds_path)
                    if actual_size != expected_size:
                        log.debug(f"DDS stale: size mismatch ({actual_size} vs {expected_size})")
                        return True
                except OSError:
                    return True

        return False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @profiled_stage("cache.dds_load", tile_arg=1)
    def load(self, tile_id: str, max_zoom: int, tile) -> Optional[bytes]:
        """
        Load a cached DDS from disk.
        
        Returns the complete DDS bytes (including 128-byte header) if the
        cache has a valid, non-stale entry. Returns None on miss or staleness.
        
        When a ZL mismatch is detected, this method sets hints on the tile:
        - ``tile._dds_upgrade_available``: cached ZL is one step lower (e.g., ZL16 -> ZL17)
        - ``tile._dds_downgrade_available``: cached ZL is one step higher (e.g., ZL17 -> ZL16)
        
        Args:
            tile_id: Tile identifier (e.g., "21728_34432_BI_12")
            max_zoom: Effective maximum zoom level
            tile: Tile object (used for staleness checks and path computation)
        
        Returns:
            DDS bytes on cache hit, None on miss
        """
        if not self._enabled:
            return None

        try:
            dds_path, ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, max_zoom
            )
            key = self._tile_key(tile_id, max_zoom)

            # Check if DDM exists for the requested ZL
            meta = self._read_ddm(ddm_path)
            if meta is None:
                if os.path.exists(ddm_path):
                    self._remove_entry_files(key, dds_path, ddm_path)
                # No entry at requested ZL. Check for adjacent-ZL candidates.
                self._check_upgrade_candidate(tile_id, max_zoom, tile)
                self._check_downgrade_candidate(tile_id, max_zoom, tile)
                self._misses += 1
                return None

            # Staleness checks (excludes ZL mismatch, handled separately)
            if self._is_stale(meta, tile, dds_path):
                self._remove_entry_files(key, dds_path, ddm_path)
                self._misses += 1
                return None

            # Check ZL match
            cached_zl = meta.get("max_zl")
            if cached_zl != max_zoom:
                if cached_zl is not None and max_zoom - cached_zl == 1:
                    # Single-step upgrade available
                    tile._dds_upgrade_available = (dds_path, meta)
                    log.debug(f"DDS cache: ZL upgrade available {tile_id} "
                              f"z{cached_zl} -> z{max_zoom}")
                elif cached_zl is not None and cached_zl - max_zoom == 1:
                    # Single-step downgrade available
                    tile._dds_downgrade_available = (dds_path, meta)
                    log.debug(f"DDS cache: ZL downgrade available {tile_id} "
                              f"z{cached_zl} -> z{max_zoom}")
                else:
                    self._remove_entry_files(key, dds_path, ddm_path)
                self._misses += 1
                return None

            # Strict quality gate: do not serve prebuilt DDS files that still
            # contain missing-color or lower-ZL fallback chunks.  Returning None
            # lets the live path build a fresh tile instead of showing degraded
            # predictive-cache output for the rest of the flight.
            missing_indices = meta.get("missing_indices", []) or []
            fallback_indices = meta.get("fallback_indices", []) or []
            if not self._mm0_cache_complete(meta):
                tile._dds_needs_healing = True
                tile._dds_missing_indices = missing_indices
                tile._dds_fallback_indices = fallback_indices
                log.debug(f"DDS cache: strict miss for incomplete tile {tile_id} "
                          f"({len(missing_indices)} missing, "
                          f"{len(fallback_indices)} fallback chunks)")

                self._dispatch_healing_for_incomplete(tile_id, max_zoom, tile)
                self._misses += 1
                return None

            # Read the DDS file (possibly compressed on disk)
            try:
                with open(dds_path, "rb") as f:
                    raw_bytes = f.read()
            except (FileNotFoundError, OSError):
                self._remove_entry_files(key, dds_path, ddm_path)
                self._misses += 1
                return None

            # Decompress if the file was stored compressed
            try:
                dds_bytes = self._decompress_dds(raw_bytes, meta)
            except Exception:
                log.debug(f"DDS cache: decompression failed for {tile_id}, removing")
                self._remove_entry_files(key, dds_path, ddm_path)
                self._misses += 1
                return None

            # Validate size (against uncompressed DDS dimensions)
            if tile.dds is not None and len(dds_bytes) != tile.dds.total_size:
                log.debug(f"DDS cache: size mismatch for {tile_id} "
                          f"({len(dds_bytes)} vs {tile.dds.total_size})")
                self._remove_entry_files(key, dds_path, ddm_path)
                self._misses += 1
                return None

            try:
                manifests = manifests_from_dict(
                    meta["mm0_manifest"],
                    tile_id=tile_id,
                )
                mm0 = tile.dds.mipmap_list[0]
                row_count = max(1, (tile.dds.height + 255) // 256)
                row_bytes = mm0.length // row_count
                for row in range(row_count):
                    manifest = manifests[row]
                    start = mm0.startpos + row * row_bytes
                    row_data = dds_bytes[start:start + row_bytes]
                    if not manifest.validate_data(row_data):
                        raise ValueError("cached mipmap-zero row checksum mismatch")
            except (KeyError, TypeError, ValueError):
                log.debug(
                    "DDS cache: invalid mipmap-zero manifest for %s",
                    tile_id,
                )
                self._remove_entry_files(key, dds_path, ddm_path)
                self._misses += 1
                return None

            tile._dds_needs_healing = False
            tile._dds_missing_indices = []
            tile._dds_fallback_indices = []
            tile._loaded_mm0_manifests = manifests

            # DDM v3/v4: partial DDS awareness -- tell the tile which mipmaps
            # actually contain data so _populate_dds_from_prebuilt() can
            # skip unpopulated slots (avoids allocating zero-filled buffers).
            populated = meta.get("populated_mipmaps")
            if populated is not None:
                tile._dds_populated_mipmaps = set(populated)
            else:
                tile._dds_populated_mipmaps = None  # v2 compat: all populated

            # Update LRU tracking
            with self._lock:
                size = self._entry_disk_size(dds_path, ddm_path)
                if key in self._entries:
                    self._entries.move_to_end(key)
                    # Update access time
                    old = self._entries[key]
                    self._entries[key] = (dds_path, ddm_path, old[2], time.time())
                else:
                    # Entry loaded from disk but not yet tracked (startup)
                    self._entries[key] = (dds_path, ddm_path, size, time.time())
                    self._current_size += size
                self._hits += 1

            log.debug(f"DDS cache HIT: {tile_id} z{max_zoom} ({len(dds_bytes)} bytes)")
            return dds_bytes

        except Exception as e:
            log.debug(f"DDS cache load error for {tile_id}: {e}")
            self._misses += 1
            return None

    def metadata_signature(self, tile_id: str, max_zoom: int, tile):
        """(mtime_ns, size) of the tile's DDM file, or None when there is none.

        Lets a reader skip parsing the metadata again while the file has not
        changed: parsing it, with its row manifests, cost about 1.3 ms per
        read of a texture being built.
        """
        if not self._enabled:
            return None
        try:
            _, ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype, tile.tilename_zoom, max_zoom)
            st = os.stat(ddm_path)
        except (OSError, ValueError, TypeError, AttributeError):
            return None
        return (st.st_mtime_ns, st.st_size)

    @profiled_stage("cache.dds_metadata", tile_arg=1)
    def load_metadata(self, tile_id: str, max_zoom: int, tile) -> Optional[dict]:
        """Read DDM metadata without loading the DDS file.

        Returns the parsed DDM dict or None if no entry exists.
        Useful for checking ``needs_healing`` without the ~11 MB file read.
        """
        if not self._enabled:
            return None
        try:
            dds_path, ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, max_zoom)
            meta = self._read_ddm(ddm_path)
            if meta is None and os.path.exists(ddm_path):
                self._remove_entry_files(
                    self._tile_key(tile_id, max_zoom),
                    dds_path,
                    ddm_path,
                )
            return meta
        except Exception:
            return None

    @staticmethod
    def _read_row_records(records_path: str, wanted=None) -> dict:
        """Read valid records, retaining only the newest revision for each row.

        With ``wanted`` (a set of rows), the records of other rows are
        skipped by their header: neither read nor hashed (OrthoStreamXP gap
        plan, A2). STATS ``partial_rows_read_calls``, ``partial_rows_read_bytes``
        (headers and data read) and ``partial_rows_read_skipped_bytes``.
        """
        rows = {}
        read = skipped = 0
        try:
            with open(records_path, "rb") as records:
                while True:
                    header = records.read(_ROW_RECORD_HEADER.size)
                    if not header:
                        break
                    read += len(header)
                    if len(header) != _ROW_RECORD_HEADER.size:
                        break
                    magic, schema, row, revision, length, checksum = (
                        _ROW_RECORD_HEADER.unpack(header))
                    if (magic != _ROW_RECORD_MAGIC or schema != _ROW_RECORD_SCHEMA or
                            length > _MAX_ROW_RECORD_SIZE):
                        break
                    if wanted is not None and row not in wanted:
                        records.seek(length, os.SEEK_CUR)
                        skipped += length
                        continue
                    data = records.read(length)
                    read += len(data)
                    if len(data) != length:
                        break
                    if hashlib.sha256(data).digest() != checksum:
                        continue
                    previous = rows.get(row)
                    if previous is None or revision >= previous[0]:
                        rows[row] = (revision, data)
        except (FileNotFoundError, OSError):
            pass
        DynamicDDSCache._bump("partial_rows_read_calls")
        if read:
            DynamicDDSCache._bump("partial_rows_read_bytes", read)
        if skipped:
            DynamicDDSCache._bump("partial_rows_read_skipped_bytes", skipped)
        return rows

    @staticmethod
    def _append_row_record(records_path: str, row: int, revision: int,
                           data: bytes) -> None:
        checksum = hashlib.sha256(data).digest()
        header = _ROW_RECORD_HEADER.pack(
            _ROW_RECORD_MAGIC, _ROW_RECORD_SCHEMA, row, revision,
            len(data), checksum)
        with open(records_path, "ab") as records:
            records.write(header)
            records.write(data)
            # Data must reach disk before the DDM starts referencing it.
            records.flush()
            os.fsync(records.fileno())
        DynamicDDSCache._count_write("rows", len(header) + len(data), fsyncs=1)

    @staticmethod
    def _rows_in_file(meta) -> set:
        """Rows of mipmap 0 the metadata names in the entry's own file."""
        try:
            entry = (meta.get("partial_mipmaps") or {}).get("0") or {}
            return {int(row) for row in entry.get("in_file") or ()}
        except (AttributeError, TypeError, ValueError):
            return set()

    @staticmethod
    def _mm0_rows_in_file_layout(meta):
        """(start, row bytes, rows, file size) of mipmap 0's rows in the
        entry's file, from its metadata; None when it cannot be told."""
        try:
            width, height = int(meta["w"]), int(meta["h"])
            count, fmt = int(meta["mm"]), meta["fmt"]
        except (KeyError, TypeError, ValueError):
            return None
        levels = level_layout(width, height, fmt)
        if not 0 < count <= len(levels):
            return None
        start, row_bytes, rows = mm0_row_layout(width, height, fmt)
        if row_bytes <= 0 or row_bytes * rows != levels[0][1] or start != levels[0][0]:
            return None
        return start, row_bytes, rows, levels[count - 1][0] + levels[count - 1][1]

    def _row_in_place_offset(self, meta, max_zoom, dds_path, row_index,
                             row_len, total) -> Optional[int]:
        """Where a row goes in the entry's file instead of a row record
        (``ROWS_IN_PLACE``), or None: the entry is one the in-place complete
        store writes into (``_in_place_eligible``: plain, of this zoom,
        format and compressor, full size, some levels and not level 0, not
        being healed), and the row is one of its rows."""
        if not ROWS_IN_PLACE or not COMPLETE_IN_PLACE or self._compression != "none":
            return None
        if (not meta or meta.get("v") != DDM_VERSION
                or meta.get("max_zl") != max_zoom
                or meta.get("disk_compression", "none") != "none"
                or meta.get("needs_healing")):
            return None
        populated = meta.get("populated_mipmaps") or []
        if not populated or 0 in populated:
            return None
        dds_format, compressor = self._get_format_and_compressor()
        if meta.get("fmt") != dds_format or meta.get("comp") != compressor:
            return None
        layout = self._mm0_rows_in_file_layout(meta)
        if layout is None:
            return None
        start, row_bytes, rows, size = layout
        if rows != total or row_len != row_bytes:
            return None
        try:
            if os.path.getsize(dds_path) != size:
                return None
        except OSError:
            return None
        return start + row_index * row_bytes

    @staticmethod
    def _write_row_in_file(dds_path: str, offset: int, data: bytes):
        """A row written at its place in the entry's file (``ROWS_IN_PLACE``).

        Synced before the caller's metadata names it, the order of A3 and
        of row records: until then the metadata names no row there, or an
        older revision whose checksum the new bytes do not match, so a crash
        midway leaves a row that is refused and built again.

        Returns the file's ``(size, mtime_ns)`` before and after the write,
        for ``_note_row_write``."""
        with open(dds_path, "r+b") as f:
            before = os.fstat(f.fileno())
            f.seek(offset)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            after = os.fstat(f.fileno())
        # Counted with the row records (scorecard's texture writes).
        DynamicDDSCache._count_write("rows", len(data), fsyncs=1)
        DynamicDDSCache._bump("partial_rows_written_in_place")
        DynamicDDSCache._bump("partial_rows_written_in_place_bytes", len(data))
        return ((before.st_size, before.st_mtime_ns),
                (after.st_size, after.st_mtime_ns))

    # Signatures kept per file, and files, for read_levels (_row_write_sigs).
    _ROW_WRITE_SIGS_PER_FILE = 64
    _ROW_WRITE_SIGS_FILES = 4096

    def _note_row_write(self, dds_path: str, sigs) -> None:
        """Remember that the file's change from ``sigs[0]`` to ``sigs[1]``
        was a level-0 row written in place, under the texture's lock; a run
        of them leads back to the signature before the first."""
        try:
            before, after = sigs
        except (TypeError, ValueError):
            return
        if before[0] != after[0]:
            return  # the size changed: not a row write alone
        with self._direct_memo_lock:
            known = self._row_write_sigs.get(dds_path)
            if known is None:
                known = self._row_write_sigs[dds_path] = {}
            else:
                self._row_write_sigs.move_to_end(dds_path)
            base = known.get(before, before)
            known.pop(after, None)
            known[after] = base
            while len(known) > self._ROW_WRITE_SIGS_PER_FILE:
                del known[next(iter(known))]
            while len(self._row_write_sigs) > self._ROW_WRITE_SIGS_FILES:
                self._row_write_sigs.popitem(last=False)

    def _levels_sig(self, dds_path: str, sig):
        """``sig`` ((size, mtime_ns) of the file) with the level-0 row writes
        since the last other change taken out (``_note_row_write``)."""
        with self._direct_memo_lock:
            known = self._row_write_sigs.get(dds_path)
            return known.get(sig, sig) if known else sig

    def _levels_changed(self, dds_path: str, was, now) -> bool:
        """Whether the file's levels above 0 may have changed from ``was``
        to ``now`` (each (size, mtime_ns)): any change but level-0 rows
        written in place by this process."""
        if was == now:
            return False
        if self._levels_sig(dds_path, was) == self._levels_sig(dds_path, now):
            self._bump("dds_file_level_row_writes_passed")
            return False
        return True

    @staticmethod
    def _read_rows_in_file(dds_path: str, rows, start: int, row_bytes: int) -> dict:
        """The bytes at the places of ``rows`` in the entry's file, unchecked.
        STATS ``partial_rows_in_file_read_calls`` and ``_bytes``."""
        out = {}
        read = 0
        try:
            with open(dds_path, "rb") as f:
                for row in sorted(rows):
                    f.seek(start + row * row_bytes)
                    data = f.read(row_bytes)
                    read += len(data)
                    if len(data) == row_bytes:
                        out[row] = data
        except OSError:
            pass
        DynamicDDSCache._bump("partial_rows_in_file_read_calls")
        if read:
            DynamicDDSCache._bump("partial_rows_in_file_read_bytes", read)
        return out

    @staticmethod
    def _drop_rows_in_file(meta) -> int:
        """Forget the rows ``meta`` names in the entry's file: the file no
        longer holds them where they were written (a new file, or one
        stored compressed). They are built again. Returns how many."""
        try:
            partial = meta.get("partial_mipmaps") or {}
            entry = partial.get("0")
            if not isinstance(entry, dict):
                return 0
            gone = {int(row) for row in entry.pop("in_file", None) or ()}
        except (AttributeError, TypeError, ValueError):
            return 0
        if not gone:
            return 0
        entry["covered"] = [row for row in entry.get("covered", []) if row not in gone]
        entry["degraded"] = [row for row in entry.get("degraded", []) if row not in gone]
        revisions = entry.get("row_revisions") or {}
        manifest_rows = (meta.get("mm0_manifest") or {}).get("rows") or {}
        for row in gone:
            revisions.pop(str(row), None)
            manifest_rows.pop(str(row), None)
        if not entry["covered"]:
            del partial["0"]
        DynamicDDSCache._bump("partial_rows_in_file_dropped", len(gone))
        return len(gone)

    def _new_partial_ddm(self, tile, max_zoom: int) -> dict:
        dds_format, compressor = self._get_format_and_compressor()
        dds_ref = getattr(tile, "dds", None)
        return self._build_ddm_incremental(
            tile.row, tile.col, tile.maptype, tile.tilename_zoom, max_zoom,
            getattr(dds_ref, "width", 0), getattr(dds_ref, "height", 0),
            getattr(dds_ref, "mipMapCount", 0), dds_format, compressor, [])

    def append_partial_row(self, tile_id: str, max_zoom: int, tile,
                           row_index: int, data: bytes, total: int,
                           *, manifest: Optional[RowBuildManifest] = None,
                           degraded: bool = False,
                           revision: Optional[int] = None,
                           provenance: Optional[bytes] = None,
                           fill_missing_only: bool = False) -> bool:
        """Append one exact mipmap-zero row and atomically expose its manifest.

        ``total`` is the number of chunk rows in mipmap 0.  A row becomes
        visible only after its record has been flushed; mipmap 0 is added to
        ``populated_mipmaps`` only once all rows are covered.
        """
        if (not self._enabled or not isinstance(row_index, int) or
                not isinstance(total, int) or total <= 0 or
                row_index < 0 or row_index >= total):
            return False
        try:
            row_data = bytes(data)
        except (TypeError, ValueError):
            return False
        if (
            len(row_data) > _MAX_ROW_RECORD_SIZE
            or manifest is None
            or not manifest.is_exact
            or manifest.tile_id != tile_id
            or manifest.target_zoom != max_zoom
            or manifest.mipmap != 0
            or manifest.row_index != row_index
            or not manifest.validate_data(row_data)
        ):
            return False

        try:
            dds_path, ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype, tile.tilename_zoom, max_zoom)
            records_path = self._row_records_path(ddm_path)
            os.makedirs(os.path.dirname(ddm_path), exist_ok=True)
            with self._tile_file_lock(ddm_path):
                meta = self._read_ddm(ddm_path)
                if fill_missing_only:
                    # A delayed probe has no live tile lease. Under the same
                    # lock as the write, require the original layout and a
                    # still empty row. Never recreate an evicted entry.
                    partial = (meta or {}).get("partial_mipmaps", {}).get("0")
                    mm0 = (meta or {}).get("mm0_manifest", {})
                    if (not partial or partial.get("total") != total
                            or row_index in partial.get("covered", ())
                            or str(row_index) in mm0.get("rows", {})
                            or mm0.get("target_zoom") != max_zoom
                            or meta.get("map") != tile.maptype
                            or meta.get("tile_col") != tile.col or meta.get("tile_row") != tile.row
                            or meta.get("zl") != tile.tilename_zoom
                            or self._row_in_place_offset(
                                meta, max_zoom, dds_path, row_index, len(row_data), total,
                            ) is None):
                        return False
                if meta is None:
                    meta = self._new_partial_ddm(tile, max_zoom)
                elif meta.get("v") != DDM_VERSION or 0 in meta.get(
                        "populated_mipmaps", []):
                    return False
                # Metadata naming levels, or rows in the file, describes the
                # texture's file (a rows-only entry has none by design).
                needs_file = bool(meta.get("populated_mipmaps")) or bool(
                    self._rows_in_file(meta))

                partial = meta.setdefault("partial_mipmaps", {})
                entry = partial.get("0")
                if entry is None:
                    entry = {
                        "unit": "chunk_row",
                        "total": total,
                        "covered": [],
                        "degraded": [],
                        "revision": 0,
                        "row_revisions": {},
                    }
                    partial["0"] = entry
                if entry.get("total") != total:
                    return False

                current_revision = max(
                    [entry.get("revision", 0)] +
                    list(entry.get("row_revisions", {}).values()))
                row_revision = manifest.build_generation
                if not isinstance(row_revision, int) or row_revision < 0:
                    return False
                if row_revision < entry["row_revisions"].get(str(row_index), -1):
                    return True

                # Into the entry's file where the complete store will write
                # it anyway (ROWS_IN_PLACE), else a row record.
                offset = self._row_in_place_offset(
                    meta, max_zoom, dds_path, row_index, len(row_data), total)
                in_file = self._rows_in_file(meta)
                if offset is not None:
                    self._note_row_write(
                        dds_path, self._write_row_in_file(dds_path, offset, row_data))
                    in_file.add(row_index)
                else:
                    self._append_row_record(
                        records_path, row_index, row_revision, row_data)
                    in_file.discard(row_index)
                if in_file:
                    entry["in_file"] = sorted(in_file)
                else:
                    entry.pop("in_file", None)
                covered = set(entry["covered"])
                covered.add(row_index)
                entry["covered"] = sorted(covered)
                entry["degraded"] = []
                entry["revision"] = max(entry["revision"], row_revision)
                entry["row_revisions"][str(row_index)] = row_revision
                mm0_manifest = meta.setdefault(
                    "mm0_manifest",
                    {"target_zoom": max_zoom, "rows": {}},
                )
                if mm0_manifest.get("target_zoom") != max_zoom:
                    return False
                mm0_manifest.setdefault("rows", {})[
                    str(row_index)
                ] = manifest.to_dict()

                # Row records are not a normal DDS file. Keep mipmap 0 out of
                # populated_mipmaps until the live tile promotes and stores a
                # complete DDS, so older readers can never advertise partial
                # row storage as a complete texture.
                meta["populated_mipmaps"] = sorted(
                    mipmap for mipmap in meta.get("populated_mipmaps", [])
                    if mipmap != 0)
                if meta.get("mipmaps"):
                    meta["mipmaps"][0]["complete"] = False
                self._write_ddm(ddm_path, meta)
                if needs_file and self._entry_gone_under_write(dds_path, ddm_path):
                    self._bump("partial_rows_entry_gone_while_written")
                    return False
            key = self._tile_key(tile_id, max_zoom)
            self._record_store(
                key,
                dds_path,
                ddm_path,
                count_store=False,
            )
            return True
        except (OSError, ValueError, struct.error) as exc:
            log.debug("DDS partial-row append failed for %s: %s", tile_id, exc)
            return False

    def load_partial_rows(self, tile_id: str, max_zoom: int, tile,
                          rows=None, manifests_out: Optional[dict] = None) -> dict:
        """Return DDM-referenced mipmap-0 partial rows keyed by chunk-row.

        ``rows``, when given, are the rows the caller lacks: only their
        records are read (A2). Rows still waiting in the persistence queue
        (A1) are returned too, newest revision first; their manifests, which
        the file's metadata does not hold yet, go into ``manifests_out``.
        """
        if not self._enabled:
            return {}
        wanted = None if rows is None else {int(row) for row in rows}
        loaded = {}
        revisions = {}
        try:
            dds_path, ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype, tile.tilename_zoom, max_zoom)
            meta = self._read_ddm(ddm_path)
            entry = None
            if meta is not None and meta.get("v") == DDM_VERSION:
                entry = meta.get("partial_mipmaps", {}).get("0")
            if entry is not None:
                # Rows written into the entry's file (ROWS_IN_PLACE) are read
                # from it, the others from the row records.
                in_file = self._rows_in_file(meta)
                if wanted is not None:
                    in_file &= wanted
                from_file = {}
                if in_file:
                    layout = self._mm0_rows_in_file_layout(meta)
                    if (layout is not None
                            and meta.get("disk_compression", "none") == "none"):
                        from_file = self._read_rows_in_file(
                            dds_path, in_file, layout[0], layout[1])
                    # The covered rows not in the file are in the records.
                    covered = {int(row) for row in entry.get("covered") or ()}
                    record_rows = (
                        covered if wanted is None else covered & wanted
                    ) - in_file
                else:
                    record_rows = wanted
                records = {}
                if record_rows is None or record_rows:
                    records = self._read_row_records(
                        self._row_records_path(ddm_path), record_rows)
                referenced = entry["row_revisions"]
                for row, data in from_file.items():
                    if str(row) in referenced:
                        records[row] = (referenced[str(row)], data)
                manifests = manifests_from_dict(
                    meta["mm0_manifest"],
                    tile_id=tile_id,
                )
                for row, record in records.items():
                    manifest = manifests.get(row)
                    if (
                        str(row) in referenced
                        and referenced[str(row)] == record[0]
                        and manifest is not None
                        and manifest.is_exact
                        and manifest.validate_data(record[1])
                    ):
                        loaded[row] = record[1]
                        revisions[row] = record[0]
                if from_file:
                    good = sum(1 for row in from_file if row in loaded)
                    if good:
                        self._bump("partial_rows_loaded_in_file", good)
                    if good < len(from_file):
                        # Torn by a crash, or the file was written since:
                        # built again.
                        self._bump("partial_rows_in_file_refused", len(from_file) - good)
        except (OSError, ValueError, TypeError):
            loaded, revisions = {}, {}
        try:
            self._merge_queued_rows(
                tile_id, max_zoom, tile, wanted, loaded, revisions, manifests_out)
        except Exception as exc:
            log.debug("Queued partial rows not merged for %s: %s", tile_id, exc)
        return loaded

    def _merge_queued_rows(self, tile_id, max_zoom, tile, wanted, loaded,
                           revisions, manifests_out) -> None:
        """Add the rows of this texture still in the persistence queue."""
        key = (tile_id, max_zoom, tile.row, tile.col, tile.maptype,
               tile.tilename_zoom)
        with self._partial_row_condition:
            pending = self._partial_row_queue.get(key)
            items = list(pending["rows"].items()) if pending else ()
        merged = 0
        for row, item in items:
            if wanted is not None and row not in wanted:
                continue
            manifest = item["manifest"]
            if manifest.build_generation < revisions.get(row, -1):
                continue
            loaded[row] = item["data"]
            if manifests_out is not None:
                manifests_out[row] = manifest
            merged += 1
        if merged:
            self._bump("partial_rows_loaded_from_queue", merged)

    def enqueue_partial_row(self, tile_id: str, max_zoom: int, tile,
                            row_index: int, data: bytes, total: int,
                            *, manifest: Optional[RowBuildManifest] = None,
                            degraded: bool = False,
                            revision: Optional[int] = None,
                            provenance: Optional[bytes] = None,
                            completion_callback=None,
                            hold_while=None) -> bool:
        """Queue a row for non-blocking, coalesced background persistence.

        ``hold_while()``: whether the texture's level 0 is still on its way
        to the complete store; while it says so, the texture's rows wait
        beyond their grace (``ROW_HOLD_WHILE_LEVEL0_QUEUED``). It is called
        under the queue's lock and must take none of its own. The latest
        row's answers for the whole texture.
        """
        if not self._enabled or self._partial_row_queue_limit <= 0:
            return False
        try:
            row_data = bytes(data)
        except (TypeError, ValueError):
            return False
        if (not isinstance(row_index, int) or not isinstance(total, int) or
                total <= 0 or row_index < 0 or row_index >= total or
                len(row_data) > _MAX_ROW_RECORD_SIZE or manifest is None or
                not manifest.is_exact or
                manifest.tile_id != tile_id or
                manifest.target_zoom != max_zoom or
                manifest.row_index != row_index or
                not manifest.validate_data(row_data)):
            return False
        key = (tile_id, max_zoom, tile.row, tile.col, tile.maptype,
               tile.tilename_zoom)
        complete_key = self._tile_key(tile_id, max_zoom)
        full = False
        with self._partial_row_condition:
            if self._partial_row_stop or self._closed:
                return False
            superseded = complete_key in self._complete_keys
            if superseded:
                self._partial_row_superseded += 1
            else:
                pending = self._partial_row_queue.get(key)
                old = pending["rows"].get(row_index) if pending else None
                queued_bytes = self._partial_row_queue_bytes - (
                    len(old["data"]) if old is not None else 0)
                full = queued_bytes + len(row_data) > self._partial_row_queue_limit
                if full:
                    self._partial_row_dropped += 1
                else:
                    if pending is None:
                        # Keys are added in the order their grace ends.
                        since = self._partial_row_clock()
                        pending = self._partial_row_queue[key] = {
                            "tile": _QueuedRowTile.of(tile), "rows": {},
                            "since": since,
                            # When its first row was queued: a hold ends
                            # ROW_PERSIST_HOLD_MAX_S after it.
                            "first": since,
                            "hold": None,
                            "held": 0,
                        }
                    if hold_while is not None:
                        pending["hold"] = hold_while
                    if old is not None:
                        self._partial_row_coalesced += 1
                    pending["rows"][row_index] = {
                        "data": row_data, "total": total, "manifest": manifest,
                        "completion_callback": completion_callback,
                        # When the row was first built: until it is persisted, no
                        # file can serve it (a newer revision keeps the first time).
                        "queued": old["queued"] if old is not None else time.monotonic(),
                    }
                    self._partial_row_queue_bytes = queued_bytes + len(row_data)
                    self._partial_row_queue_peak = max(
                        self._partial_row_queue_peak, self._partial_row_queue_bytes)
                    # notify_all: flush_partial_rows waits on this condition too.
                    self._partial_row_condition.notify_all()
        if superseded:
            # Stored complete in this session: its file holds the row.
            self._bump("partial_rows_superseded")
            self._bump("partial_rows_superseded_bytes", len(row_data))
            self._call_row_callback(completion_callback, True, row_index)
            return True
        if full:
            self._bump("partial_rows_dropped_full")
            return False
        return True

    @staticmethod
    def _call_row_callback(callback, success: bool, row_index: int) -> None:
        if callback is None:
            return
        try:
            callback(success, row_index)
        except Exception:
            log.exception("Partial-row completion callback failed")

    def _take_due_rows_locked(self):
        """``(key, pending, reason)`` of the texture whose rows are written
        now, or None. The caller holds the queue's condition.

        The first key is the oldest: keys are added in the order their grace
        ends, and a key held for another grace goes to the end. Its rows go
        when a flush or shutdown waits (``on_flush``), when their grace has
        ended (``after_grace``; ``after_hold`` when they were held for one
        more grace at least once), or when the queue holds its soft limit or
        more (``early_pressure``). A texture whose grace ended while its
        level 0 is on its way is held instead (``_hold_rows_locked``). Held
        rows whose complete store failed go first (``hold_released``), and
        on a flush or shutdown the held rows go before the others.
        """
        queue = self._partial_row_queue
        released = self._partial_row_released
        while released:
            # Held rows whose complete store failed: written now.
            key, _ = released.popitem(last=False)
            pending = queue.pop(key, None)
            if pending is not None:
                self._partial_row_queue_bytes -= sum(
                    len(item["data"]) for item in pending["rows"].values())
                return key, pending, "hold_released"
        looked = 0
        while queue and looked <= len(queue):
            looked += 1
            key = next(iter(queue))
            pending = queue[key]
            if self._partial_row_stop or self._partial_row_flushers:
                # Held rows first: they have waited longest, and a shutdown
                # may end before the queue is empty.
                for queued_key, queued in queue.items():
                    if queued.get("held"):
                        key, pending = queued_key, queued
                        break
                reason = "on_flush"
            elif self._partial_row_clock() >= pending["since"] + self._partial_row_grace:
                if self._hold_rows_locked(key, pending):
                    # One more grace, at the end of the queue.
                    del queue[key]
                    pending["since"] = self._partial_row_clock()
                    queue[key] = pending
                    continue
                reason = "after_hold" if pending.get("held") else "after_grace"
            elif self._partial_row_queue_bytes >= self._partial_row_queue_soft:
                reason = "early_pressure"
            else:
                return None
            del queue[key]
            self._partial_row_queue_bytes -= sum(
                len(item["data"]) for item in pending["rows"].values())
            return key, pending, reason
        return None

    def _hold_rows_locked(self, key, pending) -> bool:
        """Whether a texture whose grace ended keeps its rows queued for one
        more grace: its level 0 is on its way to the complete store, which
        will hold them (write-once rows, ``ROW_HOLD_WHILE_LEVEL0_QUEUED``).

        Not with the switch off or no grace, without the tile's answer
        (``hold_while``), at the queue's soft limit, nor past
        ``ROW_PERSIST_HOLD_MAX_S`` after the texture's first row. Nor, when
        the tile says to hold (counted as ``partial_rows_hold_refused_*``):
        above half the soft limit (``_partial_row_hold_bytes``), while the
        RAM brake is on (``memory_tight``), or once the texture's complete
        store failed or was refused (``_release_held_rows``). The caller
        holds the queue's condition; the counters wait in
        ``_partial_row_hold_counts`` for the worker.
        """
        hold = pending.get("hold")
        if (
            hold is None
            or not ROW_HOLD_WHILE_LEVEL0_QUEUED
            or self._partial_row_grace <= 0
            or self._partial_row_queue_bytes >= self._partial_row_queue_soft
        ):
            return False
        counts = self._partial_row_hold_counts
        first = pending.get("first", pending["since"])
        if self._partial_row_clock() - first >= self._partial_row_hold_max:
            if pending.get("held"):
                counts["partial_rows_hold_cap_reached"] = (
                    counts.get("partial_rows_hold_cap_reached", 0) + 1)
            return False
        try:
            wait = bool(hold())
        except Exception:
            wait = False
        if not wait:
            return False
        refused = None
        if key in self._partial_row_no_hold:
            refused = "store_failed"
        elif self._partial_row_queue_bytes > self._partial_row_hold_bytes:
            refused = "queue"
        else:
            try:
                if memory_tight():
                    refused = "memory"
            except Exception:
                refused = "memory"
        if refused is not None:
            name = f"partial_rows_hold_refused_{refused}"
            counts[name] = counts.get(name, 0) + 1
            return False
        pending["held"] = pending.get("held", 0) + 1
        self._partial_row_held += 1
        rows = len(pending["rows"])
        counts["partial_rows_held_level0_queued"] = (
            counts.get("partial_rows_held_level0_queued", 0) + 1)
        counts["partial_rows_held_level0_queued_rows"] = (
            counts.get("partial_rows_held_level0_queued_rows", 0) + rows)
        counts["partial_rows_held_level0_queued_bytes"] = (
            counts.get("partial_rows_held_level0_queued_bytes", 0)
            + sum(len(item["data"]) for item in pending["rows"].values()))
        return True

    def _grace_left_locked(self) -> Optional[float]:
        """Seconds until the oldest queued texture's grace ends, None when
        nothing is queued. At most a few seconds, so a clock replaced in a
        test (or one that jumps) is looked at again."""
        queue = self._partial_row_queue
        if not queue:
            return None
        since = queue[next(iter(queue))]["since"]
        left = since + self._partial_row_grace - self._partial_row_clock()
        return min(5.0, max(0.001, left))

    def _send_hold_counts(self) -> None:
        """The counters of the holds since the last call (write-once rows)."""
        with self._partial_row_condition:
            counts, self._partial_row_hold_counts = self._partial_row_hold_counts, {}
        for name, n in counts.items():
            self._bump(name, n)

    def _partial_row_worker_main(self) -> None:
        while True:
            taken = None
            stop = False
            with self._partial_row_condition:
                while True:
                    if self._partial_row_stop and not self._partial_row_queue:
                        stop = True
                        break
                    taken = self._take_due_rows_locked()
                    if taken is not None or self._partial_row_hold_counts:
                        break
                    self._partial_row_condition.wait(self._grace_left_locked())
                held = bool(self._partial_row_hold_counts)
                if taken is not None:
                    self._partial_row_active = True
            if held:
                self._send_hold_counts()
            if stop:
                return
            if taken is None:
                continue  # holds only: look at the queue again
            _key, pending, reason = taken
            try:
                complete_key = self._tile_key(_key[0], _key[1])
                for row_index, item in pending["rows"].items():
                    if complete_key in self._complete_keys:
                        # Stored complete while this batch was being written.
                        with self._partial_row_condition:
                            self._partial_row_superseded += 1
                        self._bump("partial_rows_superseded")
                        self._bump("partial_rows_superseded_bytes", len(item["data"]))
                        self._call_row_callback(
                            item.get("completion_callback"), True, row_index)
                        continue
                    success = self._persist_queued_row(
                        _key, pending["tile"], row_index, item)
                    with self._partial_row_condition:
                        if success:
                            self._partial_row_persisted += 1
                        else:
                            self._partial_row_not_persisted += 1
                    if success:
                        self._bump(f"partial_rows_persisted_{reason}")
                    if success and item.get("queued") is not None:
                        waited_ms = int((time.monotonic() - item["queued"]) * 1000)
                        # Queue to file, by why the row was written.
                        self._bump(f"row_file_ms_total_{reason}", waited_ms)
                        self._bump(f"row_file_count_{reason}")
                        if reason not in ("after_grace", "after_hold", "hold_released"):
                            # Row built to servable from the file (prediction
                            # plan, "P0 in detail"). A row held for its grace
                            # (or longer) was servable from the queue all
                            # along, so its wait is not counted here.
                            self._bump("row_servable_ms_total", waited_ms)
                            self._bump("row_servable_count")
                            if waited_ms > 1000:
                                self._bump("row_servable_over_1s")
                    self._call_row_callback(
                        item.get("completion_callback"), success, row_index)
            finally:
                # Left set, flush_partial_rows() and close() would wait on a
                # batch that is no longer running.
                with self._partial_row_condition:
                    self._partial_row_active = False
                    self._partial_row_condition.notify_all()

    def _supersede_queued_rows(self, tile_id: str, max_zoom: int, tile,
                               exact: bool = True) -> int:
        """Drop the queued rows of a texture whose complete file just landed.

        With ``exact`` (every mipmap-0 row of the file is real imagery) the
        file holds every row, so they are reported persisted without being
        written (A1), and rows queued for it later in this session are
        dropped the same way until the entry goes. Otherwise they are
        dropped as not persisted: a row record is never added to a complete
        entry (``append_partial_row``). Returns the rows dropped.
        """
        try:
            key = (tile_id, max_zoom, tile.row, tile.col, tile.maptype,
                   tile.tilename_zoom)
        except AttributeError:
            return 0
        complete_key = self._tile_key(tile_id, max_zoom)
        with self._partial_row_condition:
            if exact:
                self._complete_keys[complete_key] = True
                self._complete_keys.move_to_end(complete_key)
                while len(self._complete_keys) > _COMPLETE_KEYS_MAX:
                    self._complete_keys.popitem(last=False)
            pending = self._partial_row_queue.pop(key, None)
            items = list(pending["rows"].items()) if pending else []
            if items:
                self._partial_row_queue_bytes -= sum(
                    len(item["data"]) for _row, item in items)
                if exact:
                    self._partial_row_superseded += len(items)
                else:
                    self._partial_row_not_persisted += len(items)
                # flush_partial_rows may be waiting for the queue to empty.
                self._partial_row_condition.notify_all()
        if not items:
            return 0
        if exact:
            self._bump("partial_rows_superseded", len(items))
            self._bump("partial_rows_superseded_bytes",
                       sum(len(item["data"]) for _row, item in items))
        else:
            self._bump("partial_rows_dropped_complete_not_exact", len(items))
        for row_index, item in items:
            self._call_row_callback(item.get("completion_callback"), exact, row_index)
        return len(items)

    def _release_held_rows(self, tile_id: str, max_zoom: int, tile) -> None:
        """A complete store of the texture failed or was refused (the disk
        brake, ``real_only``, an error): its rows are not held again in this
        session, and those held now are written at once rather than at the
        end of their cap. STATS ``partial_rows_hold_released``."""
        try:
            key = (tile_id, max_zoom, tile.row, tile.col, tile.maptype,
                   tile.tilename_zoom)
        except AttributeError:
            return
        released = False
        with self._partial_row_condition:
            self._partial_row_no_hold[key] = True
            self._partial_row_no_hold.move_to_end(key)
            while len(self._partial_row_no_hold) > _COMPLETE_KEYS_MAX:
                self._partial_row_no_hold.popitem(last=False)
            pending = self._partial_row_queue.get(key)
            if pending is not None and pending.get("held"):
                self._partial_row_released[key] = True
                released = True
                self._partial_row_condition.notify_all()
        if released:
            self._bump("partial_rows_hold_released")

    def _allow_row_holds(self, tile_id: str, max_zoom: int, tile) -> None:
        """A complete store of the texture landed: holds are allowed again."""
        try:
            key = (tile_id, max_zoom, tile.row, tile.col, tile.maptype,
                   tile.tilename_zoom)
        except AttributeError:
            return
        with self._partial_row_condition:
            self._partial_row_no_hold.pop(key, None)

    def _forget_complete_key(self, key) -> None:
        """The entry is gone: rows queued for it are written again."""
        with self._partial_row_condition:
            self._complete_keys.pop(key, None)

    @profiled_stage("cache.dds_store_row", tile_arg=1)
    def _persist_queued_row(self, key, tile, row_index: int, item: dict) -> bool:
        """Persist one queued row; an unexpected error fails only that row.

        ``append_partial_row()`` handles I/O errors itself. Anything else
        (a .ddm with missing or mistyped fields, say) used to end the worker
        thread: every later row then sat in the queue until it was dropped
        and no completion callback ran again for the rest of the session.
        """
        try:
            return bool(self.append_partial_row(
                key[0], key[1], tile, row_index,
                item["data"], item["total"],
                manifest=item["manifest"]))
        except Exception:
            with self._partial_row_condition:
                self._partial_row_worker_exceptions += 1
                failures = self._partial_row_worker_exceptions
            # The first one and every hundredth: a tile whose metadata is
            # broken fails once per row.
            if failures == 1 or failures % 100 == 0:
                log.exception(
                    "DDS partial-row persistence failed unexpectedly "
                    "(%d so far)", failures)
            return False

    def flush_partial_rows(self, timeout: Optional[float] = None) -> bool:
        """Wait for queued rows to persist, stopping after ``timeout`` seconds."""
        deadline = None if timeout is None else time.monotonic() + max(0, timeout)
        with self._partial_row_condition:
            # Queued rows are written now, without waiting for their grace.
            self._partial_row_flushers += 1
            self._partial_row_condition.notify_all()
            try:
                while self._partial_row_queue or getattr(self, "_partial_row_active", False):
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        return False
                    self._partial_row_condition.wait(remaining)
            finally:
                self._partial_row_flushers -= 1
        return True

    # ------------------------------------------------------------------
    # Direct reads: finished textures served from their cache file
    # ------------------------------------------------------------------

    @staticmethod
    def _serve_from_disk_setting() -> bool:
        try:
            from autoortho.aoconfig import CFG
        except ImportError:
            from aoconfig import CFG  # type: ignore[no-redef]
        value = getattr(getattr(CFG, "pydds", None), "serve_from_disk", True)
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes", "on")
        return bool(value)

    @staticmethod
    def _finest_populated_run(meta: dict, mm_count: int) -> Optional[int]:
        """The finest level from which every level to the last is populated.

        None when the entry does not say (a v2 entry) or holds no level.
        """
        populated = meta.get("populated_mipmaps")
        if populated is None or mm_count <= 0:
            return None
        levels = set(int(level) for level in populated)
        finest = None
        for level in range(mm_count - 1, -1, -1):
            if level not in levels:
                break
            finest = level
        return finest

    def open_direct(self, row: int, col: int, maptype: str,
                    tilename_zoom: int, max_zoom: int,
                    expected_size: int,
                    min_level: Optional[int] = None,
                    any_level: bool = False) -> Optional[dict]:
        """The cache entry of a texture that can be served as a plain file.

        Returns ``None`` unless the entry is at ``max_zoom``, not stale,
        uncompressed, exactly ``expected_size`` bytes, and either

        * complete and exact in mipmap 0 and populated at every level
          (``finest_level`` 0), or
        * when ``min_level`` is given (the level the paging model says
          X-Plane wants now), populated from some level ``k <= min_level``
          to the last (``finest_level`` k). A far texture is read at 512 px:
          its mipmap 0 is never downloaded, but the coarse levels
          ``store_incremental`` wrote into the sparse file are enough
          (performance plan, item 4). A read finer than ``finest_level``
          falls back to a live tile.
        * when ``any_level`` is set and ``min_level`` is None, populated
          from any level to the last (ready share plan, K3 and K4): what
          the mount asks for, on the loading screen and in flight.

        A compressed entry that is otherwise servable is rewritten
        uncompressed in the background, so a later open can be direct.

        The returned entry is pinned (skipped by eviction) until
        :meth:`unpin` is called with its ``key``.
        """
        if not (self._enabled and self.serve_from_disk):
            return None
        tile_id = f"{row}_{col}_{maptype}_{tilename_zoom}"
        try:
            dds_path, ddm_path = self._paths_for(
                row, col, maptype, tilename_zoom, max_zoom
            )
            info = self._direct_info(tile_id, dds_path, ddm_path)
            # Why an open is not direct, counted per reason (STATS): what a
            # flight's ready share is made of.
            if info is None:
                self._bump("dds_direct_skip_no_entry")
                return None
            if info.max_zl != max_zoom:
                self._bump("dds_direct_skip_zoom")
                return None
            if self._direct_info_stale(info, expected_size):
                self._bump("dds_direct_skip_stale")
                return None
            full = info.full
            finest_level = 0
            if not full:
                if info.needs_healing:
                    self._bump("dds_direct_skip_healing")
                    return None
                finest = info.finest_run
                if min_level is None and any_level:
                    # Served from whatever the entry holds; a read of a
                    # finer level moves that open to a live tile.
                    if finest is None:
                        self._bump("dds_direct_skip_partial_coarse")
                        return None
                elif min_level is None or min_level <= 0:
                    # Partial entry, and the paging model has no level for
                    # it or wants mipmap 0.
                    self._bump("dds_direct_skip_partial_no_level")
                    return None
                elif finest is None or finest > int(min_level):
                    self._bump("dds_direct_skip_partial_coarse")
                    return None
                # Mipmap 0 without its exact row manifest is never served
                # from the file: level 1 is the finest a partial entry gives.
                finest_level = max(1, finest)
                if min_level is not None and finest_level > int(min_level):
                    return None
            if info.disk_compression != "none":
                self._schedule_promote(tile_id, max_zoom, dds_path, ddm_path,
                                       expected_size)
                self._bump("dds_direct_compressed_skip")
                return None
            if info.dds_size != expected_size:
                self._bump("dds_direct_skip_size")
                return None
            # Loaded only if a read needs a row checked: rows found good stay
            # good for the life of the file (disk_texture._verified).
            manifests = (
                functools.partial(
                    self._direct_manifests, tile_id, ddm_path, info.sig
                )
                if full else {}
            )
        except (OSError, KeyError, TypeError, ValueError):
            return None
        except Exception as exc:
            log.debug(f"DDS direct open failed for {tile_id}: {exc}")
            return None

        key = self._tile_key(tile_id, max_zoom)
        with self._lock:
            self._pins[key] = self._pins.get(key, 0) + 1
            if key in self._entries:
                old = self._entries[key]
                self._entries[key] = (dds_path, ddm_path, old[2], time.time())
                self._entries.move_to_end(key)
            else:
                size = self._entry_disk_size(dds_path, ddm_path)
                self._entries[key] = (dds_path, ddm_path, size, time.time())
                self._current_size += size
            self._hits += 1
        return {
            "key": key,
            "tile_id": tile_id,
            "max_zoom": max_zoom,
            "dds_path": dds_path,
            "size": expected_size,
            "mtime_ns": info.dds_mtime_ns,
            "width": info.width,
            "height": info.height,
            "fmt": info.fmt,
            "manifests": manifests,
            "finest_level": finest_level,
            "no_imagery_chunks": info.no_imagery_chunks,
        }

    _DIRECT_MEMO_MAX = 8192

    @staticmethod
    def _remember_rows_checked(dds_path: str, manifests, size: int) -> None:
        """Tell direct reads that this file's mipmap-0 rows were checked."""
        try:
            if __package__ and __package__.startswith("autoortho"):
                from autoortho import disk_texture
            else:
                import disk_texture  # type: ignore[no-redef]
            disk_texture.remember_verified(dds_path, list(dict(manifests)), size)
        except Exception as exc:
            log.debug(f"Could not remember checked rows of {dds_path}: {exc}")

    def _direct_info(self, tile_id: str, dds_path: str,
                     ddm_path: str) -> Optional["_DirectInfo"]:
        """What :meth:`open_direct` needs from an entry, or None.

        Parsed from the .ddm once and kept while both files keep their size
        and modification time: any rewrite (a rebuild, healing, a promotion,
        another process storing the texture) changes one of them. Two
        ``stat`` calls instead of reading and parsing the sidecar.
        """
        try:
            ddm_stat = os.stat(ddm_path)
            dds_stat = os.stat(dds_path)
        except OSError:
            self._forget_direct_info(ddm_path)
            return None
        sig = (ddm_stat.st_size, ddm_stat.st_mtime_ns,
               dds_stat.st_size, dds_stat.st_mtime_ns)
        with self._direct_memo_lock:
            info = self._direct_memo.get(ddm_path)
            if info is not None and info.sig == sig:
                self._direct_memo.move_to_end(ddm_path)
                return info
        meta = self._read_ddm(ddm_path)
        if meta is None:
            self._forget_direct_info(ddm_path)
            return None
        info = self._parse_direct_info(tile_id, meta, sig, dds_stat)
        with self._direct_memo_lock:
            self._direct_memo[ddm_path] = info
            self._direct_memo.move_to_end(ddm_path)
            while len(self._direct_memo) > self._DIRECT_MEMO_MAX:
                self._direct_memo.popitem(last=False)
        return info

    def _forget_direct_info(self, ddm_path: str) -> None:
        with self._direct_memo_lock:
            self._direct_memo.pop(ddm_path, None)

    def _parse_direct_info(self, tile_id, meta, sig, dds_stat) -> "_DirectInfo":
        mm_count = int(meta.get("mm", 0) or 0)
        populated = meta.get("populated_mipmaps")
        all_levels = populated is None or set(range(mm_count)) <= set(populated)
        full = all_levels and self._mm0_cache_complete(meta)
        no_imagery = 0
        if all_levels and not full:
            holes = self._no_imagery_holes(meta)
            if holes:
                full = True
                no_imagery = holes
                self._bump("dds_direct_no_imagery_entries")
        return _DirectInfo(
            sig=sig,
            max_zl=meta.get("max_zl"),
            fmt=meta.get("fmt"),
            comp=meta.get("comp"),
            disk_compression=meta.get("disk_compression", "none"),
            width=int(meta.get("w", 0) or 0),
            height=int(meta.get("h", 0) or 0),
            full=bool(full),
            finest_run=self._finest_populated_run(meta, mm_count),
            needs_healing=bool(meta.get("needs_healing")),
            dds_size=dds_stat.st_size,
            dds_mtime_ns=dds_stat.st_mtime_ns,
            no_imagery_chunks=no_imagery,
            populated=frozenset(
                range(mm_count) if populated is None
                else (int(level) for level in populated)
            ),
            mm_count=mm_count,
        )

    @staticmethod
    def _direct_info_stale(info: "_DirectInfo", expected_size: int) -> bool:
        """:meth:`_is_stale` on a parsed entry, without touching the disk."""
        try:
            from autoortho.aoconfig import CFG
        except ImportError:
            from aoconfig import CFG  # type: ignore[no-redef]
        current_fmt = CFG.pydds.format.upper()
        if current_fmt in ("DXT1",):
            current_fmt = "BC1"
        elif current_fmt in ("DXT5",):
            current_fmt = "BC3"
        if info.fmt != current_fmt:
            return True
        if info.comp != CFG.pydds.compressor.upper():
            return True
        if info.disk_compression == "none" and info.dds_size != expected_size:
            return True
        return False

    def _direct_manifests(self, tile_id: str, ddm_path: str, sig: tuple) -> dict:
        """The row manifests of an entry opened for direct reads.

        Raises :class:`disk_texture.DiskTextureStale` when the .ddm was
        rewritten since the open: its manifests may describe other bytes.
        """
        try:
            from autoortho.disk_texture import DiskTextureStale
        except ImportError:
            from disk_texture import DiskTextureStale  # type: ignore[no-redef]
        try:
            st = os.stat(ddm_path)
        except OSError as exc:
            raise DiskTextureStale(f"{tile_id}: {exc}") from exc
        if (st.st_size, st.st_mtime_ns) != sig[:2]:
            raise DiskTextureStale(f"{tile_id}: entry rewritten since open")
        meta = self._read_ddm(ddm_path)
        if meta is None:
            raise DiskTextureStale(f"{tile_id}: entry unreadable")
        return manifests_from_dict(meta["mm0_manifest"], tile_id=tile_id)

    def _no_imagery_holes(self, meta: dict) -> int:
        """How many mipmap-0 chunks of an entry are filled from a lower zoom
        because the provider has no imagery there; 0 when any is not (or
        none are). See :meth:`_no_imagery_holes_for`."""
        if meta.get("missing_indices"):
            return 0
        fallback = meta.get("fallback_indices") or []
        if not fallback:
            return 0
        try:
            tile_id = (
                f"{int(meta['tile_row'])}_{int(meta['tile_col'])}_"
                f"{meta['map']}_{int(meta['zl'])}"
            )
            manifests = manifests_from_dict(meta["mm0_manifest"], tile_id=tile_id)
            holes = self._no_imagery_holes_for(
                manifests, int(meta["tile_row"]), int(meta["tile_col"]),
                int(meta["zl"]), int(meta["max_zl"]), str(meta["map"]),
                int(meta["w"]), int(meta["h"]),
            )
            recorded = set(int(i) for i in fallback)
        except (KeyError, TypeError, ValueError):
            return 0
        if not holes or holes != recorded:
            return 0
        return len(holes)

    def _no_imagery_holes_for(self, manifests, tile_row: int, tile_col: int,
                              zoom: int, max_zoom: int, maptype: str,
                              width: int, height: int) -> set:
        """The mipmap-0 chunk indices filled from a lower zoom because the
        provider has no imagery there, or an empty set when any non-target
        chunk is not that (or there is none).

        Such a texture is as good as it can get: the live path would build
        the same fallbacks again at every open. A chunk counts only if the
        chunk store remembers the provider answering "no imagery" for it; a
        download that failed or timed out is never recorded so, and leaves
        the texture live until it is healed. Missing-colour chunks (no
        fallback either) keep it live too.
        """
        manifests = dict(manifests or {})
        chunks_per_row = max(1, int(width) // 256)
        rows = max(1, (int(height) + 255) // 256)
        if set(manifests) != set(range(rows)):
            return set()
        target = int(MipmapSource.TARGET_PROVIDER)
        non_target = set()
        for row_index, manifest in manifests.items():
            if len(manifest.sources) != chunks_per_row or manifest.missing_indices:
                return set()
            fallback_columns = set(manifest.fallback_indices)
            base = row_index * chunks_per_row
            for index, value in enumerate(manifest.sources):
                if value == target:
                    continue
                if index not in fallback_columns:
                    return set()  # unknown or unrated source
                non_target.add(base + index)
        if not non_target:
            return set()
        diff = int(zoom) - int(max_zoom)
        col0 = tile_col >> diff if diff >= 0 else tile_col << (-diff)
        row0 = tile_row >> diff if diff >= 0 else tile_row << (-diff)
        paths = [
            os.path.join(
                self._cache_dir,
                f"{col0 + idx % chunks_per_row}_{row0 + idx // chunks_per_row}"
                f"_{max_zoom}_{maptype}.jpg",
            )
            for idx in sorted(non_target)
        ]
        try:
            nothing_there = chunk_store.no_imagery_paths(paths)
        except Exception as exc:
            log.debug(f"No-imagery lookup failed: {exc}")
            return set()
        return non_target if len(nothing_there) == len(paths) else set()

    def unpin(self, key: str) -> None:
        """Release one direct-read pin taken by :meth:`open_direct`."""
        with self._lock:
            count = self._pins.get(key, 0) - 1
            if count > 0:
                self._pins[key] = count
            else:
                self._pins.pop(key, None)

    def is_pinned(self, key: str) -> bool:
        with self._lock:
            return key in self._pins

    def _schedule_promote(self, tile_id, max_zoom, dds_path, ddm_path,
                          expected_size) -> None:
        key = self._tile_key(tile_id, max_zoom)
        with self._lock:
            if key in self._promoting:
                return
            self._promoting.add(key)
        if not self._submit_maintenance(
            self._promote_uncompressed, key, dds_path, ddm_path, expected_size
        ):
            with self._lock:
                self._promoting.discard(key)

    def _promote_uncompressed(self, key, dds_path, ddm_path,
                              expected_size) -> bool:
        """Rewrite a zstd entry uncompressed so it can be read directly."""
        try:
            if not writes_allowed():
                return False
            with self._tile_file_lock(ddm_path):
                meta = self._read_ddm(ddm_path)
                if meta is None or meta.get("disk_compression") != "zstd":
                    return False
                with open(dds_path, "rb") as f:
                    raw = self._decompress_dds(f.read(), meta)
                if len(raw) != expected_size:
                    return False
                tile_id = (
                    f"{int(meta['tile_row'])}_{int(meta['tile_col'])}_"
                    f"{meta['map']}_{int(meta['zl'])}"
                )
                manifests = manifests_from_dict(meta["mm0_manifest"],
                                                tile_id=tile_id)
                if not _rows_match(raw, manifests, int(meta.get("w", 0)),
                                   int(meta.get("h", 0)), meta.get("fmt")):
                    return False
                tmp = dds_path + f".tmp.{os.getpid()}.{threading.get_ident()}"
                with open(tmp, "wb") as f:
                    f.write(raw)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, dds_path)
                self._count_write("promote", len(raw), fsyncs=1)
                self._remember_rows_checked(dds_path, manifests, len(raw))
                meta["disk_compression"] = "none"
                self._write_ddm(ddm_path, meta)
            self._record_store(key, dds_path, ddm_path, count_store=False)
            self._bump("dds_direct_promoted")
            return True
        except Exception as exc:
            log.debug(f"DDS cache promote failed for {key}: {exc}")
            try:
                os.remove(dds_path + f".tmp.{os.getpid()}.{threading.get_ident()}")
            except OSError:
                pass
            return False
        finally:
            with self._lock:
                self._promoting.discard(key)

    def contains(self, tile_id: str, max_zoom: int, tile) -> bool:
        """Check if a COMPLETE tile exists in the cache.

        Returns False for partial DDS entries (from store_incremental) where
        mipmap 0 is not populated.  This allows BackgroundDDSBuilder to build
        the complete DDS instead of skipping tiles that only have mm4-12.
        Without this check, store_incremental() creates partial entries that
        permanently block the builder, causing the 2.1.0 pixelation regression.
        """
        if not self._enabled:
            return False
        try:
            dds_path, ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, max_zoom)
            if not os.path.exists(dds_path):
                return False

            # Read DDM sidecar to check if mm0 is populated and fully native.
            # If no DDM exists, assume complete (v2 compat / pre-DDM entries).
            meta = self._read_ddm(ddm_path)
            if meta is None:
                return not os.path.exists(ddm_path)
            return self._mm0_cache_complete(meta)
        except Exception:
            return False

    def finest_level(self, row: int, col: int, maptype: str,
                     tilename_zoom: int, max_zoom: int) -> Optional[int]:
        """The finest level an open could be served from the entry's file.

        0 for a complete entry, k for one that holds level k and every
        coarser one, None for nothing servable at this zoom and format. For
        prefetch: two ``stat`` calls, and the entry is not touched.
        """
        if not self._enabled:
            return None
        try:
            dds_path, ddm_path = self._paths_for(
                row, col, maptype, tilename_zoom, max_zoom
            )
            tile_id = f"{row}_{col}_{maptype}_{tilename_zoom}"
            info = self._direct_info(tile_id, dds_path, ddm_path)
            if info is None or info.max_zl != max_zoom:
                return None
            if self._direct_info_stale(info, info.dds_size):
                return None
            if info.full:
                return 0
            if info.needs_healing or info.finest_run is None:
                return None
            return max(1, info.finest_run)
        except Exception as exc:
            log.debug(f"DDS cache level lookup failed: {exc}")
            return None

    # ------------------------------------------------------------------
    # Levels read from the file by live tiles (round 2, item 4)
    # ------------------------------------------------------------------

    def _level_read_info(self, tile_id, dds_path, ddm_path, max_zoom,
                         expected_size):
        """``(info, None)`` when a live tile may read the entry's levels,
        else ``(None, reason)``: what :meth:`open_direct` asks of a partial
        entry, without asking for any level."""
        info = self._direct_info(tile_id, dds_path, ddm_path)
        if info is None:
            return None, "no_entry"
        if info.max_zl != max_zoom:
            return None, "zoom"
        size = info.dds_size if expected_size is None else int(expected_size)
        if self._direct_info_stale(info, size):
            return None, "stale"
        if info.disk_compression != "none":
            return None, "compressed"
        if info.dds_size != size:
            return None, "size"
        if info.needs_healing:
            # Level 0 holds fallbacks, and coarser levels built down from it
            # hold them too: not exact. Healing rebuilds the texture from its
            # images (finest_level gives no level either).
            return None, "healing"
        return info, None

    def held_levels(self, row: int, col: int, maptype: str,
                    tilename_zoom: int, max_zoom: int,
                    expected_size: Optional[int] = None):
        """The levels above 0 a live tile may read from this texture's file.

        Returns ``(levels, first)``: the levels the entry holds (a cache file
        holds real levels only, never painted ones: ready share plan, R23),
        and the first level of the run that goes on to the last one (None
        without such a run), as :meth:`finest_level` gives it. Nothing for an
        entry being healed, compressed, stale, or of another size than
        ``expected_size`` (when given). Two ``stat`` calls; never raises.
        """
        empty = (frozenset(), None)
        if not self._enabled:
            return empty
        tile_id = f"{row}_{col}_{maptype}_{tilename_zoom}"
        try:
            dds_path, ddm_path = self._paths_for(
                row, col, maptype, tilename_zoom, max_zoom
            )
            info, _reason = self._level_read_info(
                tile_id, dds_path, ddm_path, max_zoom, expected_size
            )
            if info is None:
                return empty
            levels = frozenset(
                level for level in info.populated if 1 <= level < info.mm_count
            )
            run = 0 if info.full else info.finest_run
            return levels, (None if run is None else max(1, run))
        except Exception as exc:
            log.debug(f"DDS cache held levels of {tile_id} unknown: {exc}")
            return empty

    def read_levels(self, row: int, col: int, maptype: str,
                    tilename_zoom: int, max_zoom: int, expected_size: int,
                    wanted) -> Dict[int, bytes]:
        """Bytes of levels this texture's file holds, exactly as they are there.

        ``wanted`` maps a level (1 and coarser) to None for the whole level,
        or to ``(offset, length)`` inside it for a part (the block rows a
        lower-zoom fallback paints from). Only levels :meth:`held_levels`
        names are read, and a part must lie inside its level. Returns
        ``{level: bytes}`` for what was read; nothing when the file changed
        while it was read (a rewrite, healing, another store). Never raises.
        """
        if not self._enabled or not wanted:
            return {}
        tile_id = f"{row}_{col}_{maptype}_{tilename_zoom}"
        try:
            dds_path, ddm_path = self._paths_for(
                row, col, maptype, tilename_zoom, max_zoom
            )
            for attempt in (0, 1):
                info, reason = self._level_read_info(
                    tile_id, dds_path, ddm_path, max_zoom, expected_size
                )
                if info is None:
                    self._bump(f"dds_file_level_skip_{reason}")
                    return {}
                layout = level_layout(info.width, info.height, info.fmt)
                plan = []
                for level, part in sorted(dict(wanted).items()):
                    level = int(level)
                    if level < 1 or level >= len(layout) or level not in info.populated:
                        continue
                    start, length = layout[level]
                    if part is not None:
                        offset, size = int(part[0]), int(part[1])
                        if offset < 0 or size <= 0 or offset + size > length:
                            continue
                        start, length = start + offset, size
                    plan.append((level, start, length))
                if not plan:
                    return {}
                out = {}
                with open(dds_path, "rb") as f:
                    before = os.fstat(f.fileno())
                    # Level-0 rows written into the file meanwhile change its
                    # time but no level read here (_levels_changed).
                    if self._levels_changed(
                        dds_path, (info.dds_size, info.dds_mtime_ns),
                        (before.st_size, before.st_mtime_ns),
                    ):
                        # Written since it was last looked at: look again.
                        self._forget_direct_info(ddm_path)
                        if attempt == 0:
                            continue
                        self._bump("dds_file_level_changed_while_read")
                        return {}
                    for level, start, length in plan:
                        f.seek(start)
                        data = f.read(length)
                        if len(data) != length:
                            self._bump("dds_file_level_short_read")
                            return {}
                        out[level] = data
                    after = os.fstat(f.fileno())
                if self._levels_changed(
                    dds_path, (before.st_size, before.st_mtime_ns),
                    (after.st_size, after.st_mtime_ns),
                ):
                    self._bump("dds_file_level_changed_while_read")
                    return {}
                self._bump("dds_file_level_reads", len(out))
                self._bump(
                    "dds_file_level_read_bytes", sum(len(d) for d in out.values())
                )
                return out
        except OSError as exc:
            log.debug(f"Levels of {tile_id} not read from its file: {exc}")
            self._bump("dds_file_level_read_failed")
        except Exception as exc:
            log.debug(f"Levels of {tile_id} not read from its file: {exc}")
            self._bump("dds_file_level_read_failed")
        return {}

    def get_staging_path(self, tile_id: str, max_zoom: int, tile) -> Optional[str]:
        """Get a temp file path for native direct-to-disk writes.

        After the native C code writes to this path, call
        ``store_from_file()`` to atomically move it into the cache.
        """
        if not self._enabled:
            return None
        dds_path, _ = self._paths_for(
            tile.row, tile.col, tile.maptype,
            tile.tilename_zoom, max_zoom)
        os.makedirs(os.path.dirname(dds_path), exist_ok=True)
        return dds_path + f".tmp.{os.getpid()}"

    def _check_upgrade_candidate(self, tile_id: str, max_zoom: int, tile) -> None:
        """Check if a lower-ZL DDS exists that can be upgraded via mipmap shift.
        
        Sets tile._dds_upgrade_available if a single-step upgrade candidate is found.
        """
        old_zoom = max_zoom - 1
        if old_zoom < 12:  # No point checking below ZL12
            return

        try:
            old_dds_path, old_ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, old_zoom
            )
            old_meta = self._read_ddm(old_ddm_path)
            if old_meta is not None and old_meta.get("max_zl") == old_zoom:
                tile._dds_upgrade_available = (old_dds_path, old_meta)
                log.debug(f"DDS cache: ZL upgrade candidate found {tile_id} "
                          f"z{old_zoom} -> z{max_zoom}")
        except Exception:
            pass

    def _check_downgrade_candidate(self, tile_id: str, max_zoom: int, tile) -> None:
        """Check if a higher-ZL DDS exists that can be downgraded via mipmap strip.
        
        Sets tile._dds_downgrade_available if a single-step downgrade candidate is found.
        """
        old_zoom = max_zoom + 1
        try:
            old_dds_path, old_ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, old_zoom
            )
            old_meta = self._read_ddm(old_ddm_path)
            if old_meta is not None and old_meta.get("max_zl") == old_zoom:
                tile._dds_downgrade_available = (old_dds_path, old_meta)
                log.debug(f"DDS cache: ZL downgrade candidate found {tile_id} "
                          f"z{old_zoom} -> z{max_zoom}")
        except Exception:
            pass

    def _get_format_and_compressor(self):
        """Return (dds_format, compressor) from current config."""
        try:
            from autoortho.aoconfig import CFG
        except ImportError:
            from aoconfig import CFG  # type: ignore[no-redef]

        dds_format = CFG.pydds.format.upper()
        if dds_format in ("DXT1",):
            dds_format = "BC1"
        elif dds_format in ("DXT5",):
            dds_format = "BC3"
        compressor = CFG.pydds.compressor.upper()
        return dds_format, compressor

    @staticmethod
    def _get_compression_settings():
        """Return (compression_type, level) from config."""
        try:
            from autoortho.aoconfig import CFG
        except ImportError:
            from aoconfig import CFG  # type: ignore[no-redef]
        comp = getattr(CFG.pydds, 'dds_compression', 'zstd').lower()
        if comp not in ('none', 'zstd'):
            comp = 'zstd'
        level = int(getattr(CFG.pydds, 'dds_compression_level', 3))
        level = max(1, min(19, level))
        return comp, level

    def _compress_dds(self, data: bytes) -> bytes:
        """Compress raw DDS bytes with zstd. Returns original data if compression disabled."""
        if self._compression != "zstd" or not _HAS_ZSTD:
            return data
        cctx = zstandard.ZstdCompressor(level=self._compression_level)
        return cctx.compress(data)

    def _decompress_dds(self, data: bytes, meta: dict) -> bytes:
        """Decompress DDS bytes based on DDM metadata. Returns data unchanged if uncompressed."""
        disk_comp = meta.get("disk_compression", "none")
        if disk_comp != "zstd":
            return data
        if not _HAS_ZSTD:
            raise RuntimeError("Compressed DDS but zstandard not installed")
        dctx = zstandard.ZstdDecompressor()
        return dctx.decompress(data)

    def _create_dds_skeleton(self, dds_path: str, header_bytes: bytes,
                             total_size: int) -> bool:
        """Create an empty DDS file with the correct header and total size.

        The file is extended to ``total_size`` without writing the unwritten
        region (see ``_extend_sparse``).

        Returns True on success.
        """
        tmp = dds_path + f".tmp.{os.getpid()}"
        try:
            with open(tmp, "wb") as f:
                f.write(header_bytes)
                _extend_sparse(f, total_size)
            os.replace(tmp, dds_path)
            self._count_write("level", len(header_bytes))
            return True
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def _filter_healable_missing(missing_indices, tile, max_zoom):
        """Drop permanently unavailable chunks from the healing-needed list."""
        if not missing_indices:
            return missing_indices
        chunks = getattr(tile, 'chunks', {}).get(max_zoom, [])
        if not chunks:
            return missing_indices
        return [
            i for i in missing_indices
            if i >= len(chunks) or not getattr(chunks[i], 'permanent_failure', False)
        ]

    def _store_no_imagery_holes(self, tile, max_zoom, mm0_manifest) -> bool:
        """Whether a mipmap 0 that is not all target imagery may be stored
        all the same: its only holes are lower-zoom fallbacks for chunks the
        provider has no imagery for (hybrid read path plan, N4). Built again
        it would come out the same."""
        try:
            dds = tile.dds
            holes = self._no_imagery_holes_for(
                mm0_manifest, int(tile.row), int(tile.col),
                int(tile.tilename_zoom), int(max_zoom), str(tile.maptype),
                int(dds.width), int(dds.height),
            )
        except Exception:
            return False
        if holes:
            self._bump("dds_cache_store_no_imagery")
            return True
        return False

    @profiled_stage("cache.dds_store", tile_arg=1)
    def store(self, tile_id: str, max_zoom: int, dds_bytes: bytes,
              tile,
              mm0_missing_indices: Optional[List[int]] = None,
              mm0_fallback_indices: Optional[List[int]] = None,
              mm0_manifest=None) -> bool:
        """``_store_whole``; a failed or refused store lets the texture's
        held rows go (``_release_held_rows``)."""
        stored = self._store_whole(
            tile_id, max_zoom, dds_bytes, tile, mm0_missing_indices,
            mm0_fallback_indices, mm0_manifest)
        if self._enabled:
            if stored:
                self._allow_row_holds(tile_id, max_zoom, tile)
            else:
                self._release_held_rows(tile_id, max_zoom, tile)
        return stored

    def _store_whole(self, tile_id: str, max_zoom: int, dds_bytes: bytes,
                     tile,
                     mm0_missing_indices: Optional[List[int]] = None,
                     mm0_fallback_indices: Optional[List[int]] = None,
                     mm0_manifest=None) -> bool:
        """
        Store a DDS build result in the persistent cache.
        
        Writes the DDS file and its DDM metadata sidecar atomically.
        
        Args:
            tile_id: Tile identifier
            max_zoom: Effective maximum zoom level
            dds_bytes: Complete DDS file bytes (header + mipmaps)
            tile: Tile object
            mm0_missing_indices: Flat chunk indices missing at build time.
                None means "assume complete".
            mm0_fallback_indices: Flat chunk indices that used low-res fallback
                imagery instead of native-resolution data.
                None means "no fallbacks used".
        
        Returns:
            True on success, False on failure
        """
        if not self._enabled:
            return False
        if not writes_allowed():
            # The cache drive is nearly full (see ram_brake.DiskBrake).
            return False

        if not dds_bytes or len(dds_bytes) < 128:
            return False
        if not mm0_manifest:
            log.debug("DDS cache store rejected without a mipmap-zero manifest")
            return False
        if not self._validate_mm0_manifest_bytes(
            tile,
            max_zoom,
            dds_bytes,
            mm0_manifest,
        ):
            log.debug("DDS cache store rejected a mismatched row manifest")
            return False
        if self.real_only and not all(
            getattr(manifest, "is_exact", False)
            for manifest in dict(mm0_manifest).values()
        ) and not self._store_no_imagery_holes(tile, max_zoom, mm0_manifest):
            # Only real imagery is persisted: mipmap 0 with fallback or
            # missing rows is rebuilt next time instead of cached and healed.
            # Its coarser levels are real and are kept.
            self._bump("dds_cache_store_rejected_not_real")
            self._store_coarser_levels(tile, max_zoom, dds_bytes)
            return False

        tmp_dds = None
        try:
            dds_path, ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, max_zoom
            )

            # Ensure directory exists
            os.makedirs(os.path.dirname(dds_path), exist_ok=True)

            dds_format, compressor = self._get_format_and_compressor()

            # Compress DDS data for disk storage
            disk_bytes = self._compress_dds(dds_bytes)
            disk_compression = self._compression if len(disk_bytes) < len(dds_bytes) else "none"
            if disk_compression == "none":
                disk_bytes = dds_bytes

            meta = self._build_ddm(tile, max_zoom,
                                   dds_format, compressor,
                                   mm0_manifest=mm0_manifest,
                                   disk_compression=disk_compression)
            # Over a partial uncompressed entry only the levels the file
            # lacks are written, in place (A3); otherwise the whole file.
            in_place = disk_compression == "none" and self._store_complete_in_place(
                tile_id, tile, max_zoom, dds_bytes, meta, mm0_manifest,
                dds_path, ddm_path,
            )
            # The file and its metadata change in one step under the
            # texture's lock: a level store of the same texture between the
            # two (store_incremental) could otherwise replace this file with
            # its own copy and leave metadata naming levels the file lacks.
            # The temp name is per thread: two threads storing one texture
            # wrote the same temp file.
            if not in_place:
                tmp_dds = dds_path + f".tmp.{os.getpid()}.{threading.get_ident()}"
                with open(tmp_dds, "wb") as f:
                    f.write(disk_bytes)
                    f.flush()
                    os.fsync(f.fileno())
                with self._put_in_place(tmp_dds, dds_path, ddm_path):
                    tmp_dds = None
                    self._count_write("complete", len(disk_bytes), fsyncs=1)
                    if disk_compression == "none":
                        # The bytes were checked against their row manifests above.
                        self._remember_rows_checked(dds_path, mm0_manifest, len(dds_bytes))
                    self._write_ddm(ddm_path, meta)
                    self._remove_row_records(ddm_path, tile_id)
            # Rows still queued for this texture are in the file now (A1).
            self._supersede_queued_rows(
                tile_id, max_zoom, tile, exact=self._mm0_cache_complete(meta))

            # Update LRU tracking using the DDS, metadata, and row sidecar.
            key = self._tile_key(tile_id, max_zoom)
            self._record_store(key, dds_path, ddm_path)

            log.debug(
                "DDS cache STORE: %s z%s (%d bytes)",
                tile_id,
                max_zoom,
                self._entry_disk_size(dds_path, ddm_path),
            )

            if self._mm0_cache_complete(meta):
                try:
                    self._cleanup_jpegs_async(tile)
                except Exception as e:
                    log.debug(f"DDS cache JPEG cleanup dispatch failed for {tile_id}: {e}")

            return True

        except Exception as e:
            log.debug(f"DDS cache store error for {tile_id}: {e}")
            # Clean up this store's own temp file (not the per-process
            # staging file a native build may be writing).
            if tmp_dds is not None:
                try:
                    os.remove(tmp_dds)
                except OSError:
                    pass
            return False

    def _remove_row_records(self, ddm_path: str, tile_id: str) -> None:
        """Delete a texture's row records: its complete file holds the rows."""
        try:
            os.remove(self._row_records_path(ddm_path))
        except FileNotFoundError:
            pass
        except OSError:
            log.debug("Could not remove promoted partial rows for %s", tile_id)

    def _store_complete_in_place(self, tile_id, tile, max_zoom, dds_bytes, meta,
                                 mm0_manifest, dds_path, ddm_path) -> bool:
        """Write only the levels a partial entry's file lacks, in place (A3).

        Level stores (``store_incremental``) leave a sparse file holding some
        levels. The complete store wrote the whole texture again to a temp
        file and moved it over that one: levels the file held were written
        twice (2.6 GB on ref1), and the move waited while the old file was
        open (R21). Here the levels the file holds are kept (both are real
        imagery from the same images). The header, when it differs, and the
        levels the file lacks are written into it and synced, and only then
        is the metadata naming them written, as ``store_incremental`` orders
        it, all under the texture's lock. Native readers hold the file open
        with share-write (aofast.c) and read only levels the old metadata
        names, which are not touched. If anything fails midway the old
        metadata still names only levels the file holds, and the caller
        stores the whole file instead.

        Only for an uncompressed entry at this zoom, of this size, format
        and compressor, without level 0. True when the texture was stored.
        """
        if not COMPLETE_IN_PLACE or self._compression != "none":
            return False
        try:
            dds = tile.dds
            mipmaps = list(dds.mipmap_list)
            if (not mipmaps or len(dds_bytes) != dds.total_size
                    or mipmaps[-1].endpos > len(dds_bytes)):
                return False
        except (AttributeError, TypeError):
            return False
        with self._tile_file_lock(ddm_path):
            existing = self._read_ddm(ddm_path)
            if not self._in_place_eligible(existing, tile, max_zoom, dds_path,
                                           len(dds_bytes)):
                return False
            have = {int(level) for level in existing.get("populated_mipmaps", [])}
            in_file = self._rows_in_file(existing)
            layout = self._mm0_rows_in_file_layout(existing) if in_file else None
            written = kept = 0
            rows_kept = [0, 0, 0]  # rows kept, bytes read back, rows that differed
            view = memoryview(dds_bytes)
            try:
                with open(dds_path, "r+b") as f:
                    if _recent_dds:
                        _forget_tail(f)
                    header = bytes(view[:DDS_HEADER_BYTES])
                    if f.read(DDS_HEADER_BYTES) != header:
                        f.seek(0)
                        f.write(header)
                        written += len(header)
                    for mm in mipmaps:
                        if mm.idx in have:
                            kept += mm.length
                            continue
                        if (mm.idx == 0 and layout is not None
                                and layout[0] == mm.startpos
                                and layout[1] * layout[2] == mm.length):
                            w, k = self._write_level0_around_rows(
                                f, view, layout[0], layout[1], layout[2],
                                in_file, rows_kept)
                            written += w
                            kept += k
                            continue
                        f.seek(mm.startpos)
                        f.write(view[mm.startpos:mm.endpos])
                        written += mm.length
                    # On disk before the metadata names them. This also makes
                    # the rows kept above durable, whatever of them was only
                    # in the system's cache.
                    f.flush()
                    os.fsync(f.fileno())
                self._count_write("complete", written, fsyncs=1)
                # The bytes were checked against their row manifests.
                self._remember_rows_checked(dds_path, mm0_manifest, len(dds_bytes))
                self._write_ddm(ddm_path, meta)
            except Exception as exc:
                log.debug(f"DDS cache in-place store failed for {tile_id}: {exc}")
                self._bump("dds_cache_complete_in_place_failed")
                return False
            self._remove_row_records(ddm_path, tile_id)
        self._bump("dds_cache_complete_in_place")
        if kept:
            self._bump("cache_write_bytes_complete_kept", kept)
        if rows_kept[0]:
            self._bump("dds_cache_complete_rows_in_file_kept", rows_kept[0])
        if rows_kept[1]:
            self._bump("dds_cache_complete_rows_in_file_read_bytes", rows_kept[1])
        if rows_kept[2]:
            self._bump("dds_cache_complete_rows_in_file_differed", rows_kept[2])
        return True

    @staticmethod
    def _write_level0_around_rows(f, view, start, row_bytes, rows, in_file,
                                  counts) -> Tuple[int, int]:
        """Write mipmap 0 into the entry's file but for the rows already
        there (``ROWS_IN_PLACE``): each row the metadata names in the file
        is read back and kept only when its bytes equal the new ones, so the
        decision rests on the file's bytes, never on the metadata alone (a
        crash while a row was written leaves bytes that differ, and they are
        written). Runs of other rows are written in one go.

        Returns (bytes written, bytes kept); ``counts`` gets the rows kept,
        the bytes read back and the rows that differed.
        """
        written = kept = 0
        run = None  # first row of the run to write

        def flush(upto):
            nonlocal written
            if run is None:
                return
            begin, end = start + run * row_bytes, start + upto * row_bytes
            f.seek(begin)
            f.write(view[begin:end])
            written += end - begin

        for row in range(rows):
            if row in in_file:
                begin = start + row * row_bytes
                f.seek(begin)
                old = f.read(row_bytes)
                counts[1] += len(old)
                if old == view[begin:begin + row_bytes]:
                    flush(row)
                    run = None
                    kept += row_bytes
                    counts[0] += 1
                    continue
                counts[2] += 1
            if run is None:
                run = row
        flush(rows)
        return written, kept

    def _in_place_eligible(self, existing, tile, max_zoom, dds_path, size) -> bool:
        """Whether a complete store may write into the entry's file (A3)."""
        if not existing or existing.get("v") != DDM_VERSION:
            return False
        if (existing.get("max_zl") != max_zoom
                or existing.get("disk_compression", "none") != "none"):
            return False
        populated = existing.get("populated_mipmaps") or []
        if not populated or 0 in populated:
            return False
        try:
            dds = tile.dds
            if (existing.get("w"), existing.get("h"), existing.get("mm")) != (
                    dds.width, dds.height, dds.mipMapCount):
                return False
            if os.path.getsize(dds_path) != size:
                return False
            return not self._is_stale(existing, tile, dds_path)
        except (AttributeError, TypeError, OSError):
            # The tile closed meanwhile, or the file went: the whole-file
            # path stores it instead.
            return False

    @profiled_stage("cache.dds_store_coarser", tile_arg=1)
    def _store_coarser_levels(self, tile, max_zoom, dds_bytes):
        """Persist mipmaps 1+ of a build whose mipmap 0 is not all real."""
        try:
            dds = tile.dds
            green = set(getattr(tile, "_green_mipmaps", ()) or ())
            data, offsets = {}, {}
            for mm in dds.mipmap_list[1:]:
                if mm.idx in green or mm.endpos > len(dds_bytes):
                    continue
                data[mm.idx] = bytes(dds_bytes[mm.startpos:mm.endpos])
                offsets[mm.idx] = (mm.startpos, mm.length)
            if not data:
                return False
            return self.store_incremental(
                tile.id, max_zoom, tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, bytes(dds_bytes[:128]), dds.total_size,
                dds.width, dds.height, dds.mipMapCount, data, offsets,
            )
        except Exception as exc:
            log.debug(f"Could not keep the coarser levels of {getattr(tile, 'id', '?')}: {exc}")
            return False

    @staticmethod
    def _bump(name, n=1):
        """Count ``name`` in STATS; never fails the caller.

        Through ``bump_stat`` when getortho has set it: its counts are
        batched. Without it each count is a call to the parent's statistics
        store, and ``open_direct`` counts on every open X-Plane makes.
        """
        hook = bump_stat
        if hook is not None:
            try:
                hook(name, n)
            except Exception:
                pass
            return
        try:
            from autoortho.aostats import inc_stat
        except ImportError:
            try:
                from aostats import inc_stat
            except ImportError:
                return
        try:
            inc_stat(name, n)
        except Exception:
            pass

    @staticmethod
    def _count_write(kind, nbytes, fsyncs=0):
        """Bytes this cache wrote to disk, by kind, counted where each write
        is decided (in-place texture plan, gate W; prediction plan, "P0 in
        detail"). STATS ``cache_write_bytes_<kind>`` and
        ``cache_writes_<kind>``, and ``cache_fsyncs``. Kinds: ``complete``
        (a whole texture put in place), ``staging`` (a built file written
        once more on its way in: copied or compressed), ``level`` (single
        levels, ``store_incremental``), ``rows`` (row records), ``sidecar``
        (``.ddm`` metadata), ``promote`` (a compressed entry rewritten
        plain), ``recompress`` (an entry compressed in the background) and
        ``heal`` (chunks patched into an entry)."""
        if nbytes:
            DynamicDDSCache._bump(f"cache_write_bytes_{kind}", int(nbytes))
        DynamicDDSCache._bump(f"cache_writes_{kind}")
        if fsyncs:
            DynamicDDSCache._bump("cache_fsyncs", int(fsyncs))

    # The store paths timed (prediction plan, "P0 in detail"). Until
    # 2026-12-02 "cache.dds_store_incremental" sat on _store_coarser_levels,
    # which almost never runs, so level stores were never timed.
    @profiled_stage("cache.dds_store_incremental", tile_arg=1)
    def store_incremental(self, tile_id: str, max_zoom: int,
                          row: int, col: int, maptype: str,
                          tilename_zoom: int,
                          header_bytes: bytes, total_size: int,
                          width: int, height: int, mm_count: int,
                          mipmap_data: dict,
                          mipmap_offsets: dict) -> bool:
        """Persist one or more mipmap data buffers to the DDS cache file.

        Creates the DDS skeleton on first call, then seeks and writes each
        mipmap at its correct offset.  The DDM sidecar is updated *after*
        all data writes succeed (crash-safe ordering).

        Args:
            tile_id:        Tile identifier
            max_zoom:       Effective maximum zoom level
            row, col:       Tile grid coordinates
            maptype:        Map type string
            tilename_zoom:  Tile-name zoom level
            header_bytes:   DDS header (128 bytes)
            total_size:     Full DDS file size (header + all mipmaps)
            width, height:  Texture dimensions
            mm_count:       Total mipmap count
            mipmap_data:    ``{mipmap_idx: bytes}`` -- raw DXT data per mipmap
            mipmap_offsets: ``{mipmap_idx: (startpos, length)}`` -- file offsets

        Returns:
            True on success, False on failure
        """
        if not self._enabled:
            return False

        if not mipmap_data:
            return False
        if 0 in mipmap_data:
            log.debug(
                "Incremental DDS store rejected mipmap zero without manifests"
            )
            return False

        try:
            dds_path, ddm_path = self._paths_for(
                row, col, maptype, tilename_zoom, max_zoom
            )
            os.makedirs(os.path.dirname(dds_path), exist_ok=True)

            # The whole read-merge-write runs under the texture's lock. Done
            # outside it, two stores of one texture (two levels completed by
            # reads, or a whole-texture store) each merged into a copy of the
            # old file and the last replace won, while the metadata, written
            # under the lock, could name levels the file no longer held.
            with self._tile_file_lock(ddm_path):
                stored = self._store_incremental_locked(
                    tile_id, max_zoom, row, col, maptype, tilename_zoom,
                    header_bytes, total_size, width, height, mm_count,
                    mipmap_data, mipmap_offsets, dds_path, ddm_path,
                )
            if stored is None:
                return True  # every level was already saved
            new_levels, merged_populated, disk_size, disk_compression = stored

            # LRU tracking includes DDS metadata and partial-row records.
            key = self._tile_key(tile_id, max_zoom)
            self._record_store(key, dds_path, ddm_path)

            log.debug(f"DDS cache STORE_INCR: {tile_id} z{max_zoom} "
                      f"mipmaps={new_levels} "
                      f"populated={merged_populated} "
                      f"disk={disk_size} compression={disk_compression}")

            return True

        except Exception as e:
            log.debug(f"DDS cache incremental store error for {tile_id}: {e}")
            return False

    def _store_incremental_locked(self, tile_id, max_zoom, row, col, maptype,
                                  tilename_zoom, header_bytes, total_size,
                                  width, height, mm_count, mipmap_data,
                                  mipmap_offsets, dds_path, ddm_path):
        """``store_incremental``'s work; the caller holds the texture's lock.

        Returns ``None`` when every level was already saved, else
        ``(new levels, populated levels, bytes on disk, compression)``.
        """
        tmp = None
        try:
            # 1. Read existing DDM to find already-populated mipmaps. They
            # are in the texture's file only while it is there: a file
            # deleted under its metadata (evicted while a row was written,
            # removed by hand) leaves metadata naming levels no file holds,
            # and a new skeleton holds zeros there. The new file holds the
            # new levels only.
            existing_meta = self._read_ddm(ddm_path)
            already_populated = set()
            file_there = os.path.isfile(dds_path)
            if existing_meta is not None:
                named = set(existing_meta.get("populated_mipmaps", []))
                if file_there:
                    already_populated = named
                elif named:
                    self._bump("dds_cache_store_levels_without_file")

            # 2. Filter out mipmaps that are already saved, and any whose
            # length does not match its place: those were skipped below but
            # still named populated, so their zeros were served as real.
            new_mipmaps = {}
            for idx, data in mipmap_data.items():
                if idx in already_populated:
                    continue
                if len(data) != mipmap_offsets[idx][1]:
                    log.debug(f"Incremental save: mipmap {idx} size mismatch "
                              f"({len(data)} vs {mipmap_offsets[idx][1]}), skipping")
                    continue
                new_mipmaps[idx] = data
            if not new_mipmaps:
                return None

            # 3. Build the DDS content with new mipmaps, then compress
            use_compression = self._compression == "zstd" and _HAS_ZSTD
            merged_populated = sorted(already_populated | set(new_mipmaps.keys()))
            # Rows written into the file (ROWS_IN_PLACE) stay where they are
            # only on the plain path over the same file.
            rows_moved = use_compression
            writer = None

            if use_compression:
                # Compressed path: work in memory, compress, write atomically.
                # Partial DDS files (mostly zeros) compress extremely well
                # (~43 MB skeleton → ~200 KB compressed).
                if file_there:
                    with open(dds_path, "rb") as f:
                        raw = f.read()
                    was_compressed = (existing_meta or {}).get(
                        "disk_compression", "none") == "zstd"
                    if was_compressed:
                        try:
                            dds_data = bytearray(
                                self._decompress_dds(raw, existing_meta))
                        except Exception:
                            dds_data = bytearray(total_size)
                            dds_data[:len(header_bytes)] = header_bytes
                            # The old levels are lost with it.
                            if already_populated:
                                self._bump("dds_cache_store_levels_without_file")
                            already_populated = set()
                            merged_populated = sorted(new_mipmaps)
                    else:
                        dds_data = bytearray(raw)
                        # Pad if file is shorter than expected (truncated)
                        if len(dds_data) < total_size:
                            dds_data.extend(b'\x00' * (total_size - len(dds_data)))
                else:
                    dds_data = bytearray(total_size)
                    dds_data[:len(header_bytes)] = header_bytes

                for idx, data in new_mipmaps.items():
                    startpos, length = mipmap_offsets[idx]
                    dds_data[startpos:startpos + length] = data

                compressed = self._compress_dds(bytes(dds_data))
                if len(compressed) < len(dds_data):
                    disk_compression = self._compression
                    disk_bytes = compressed
                else:
                    disk_compression = "none"
                    disk_bytes = bytes(dds_data)

                tmp = dds_path + f".tmp.{os.getpid()}.{threading.get_ident()}"
                with open(tmp, "wb") as f:
                    f.write(disk_bytes)
                os.replace(tmp, dds_path)
                tmp = None
                disk_size = len(disk_bytes)
                # Compressed: the whole file is written for its new levels.
                self._count_write("level", len(disk_bytes))
            else:
                # Uncompressed path: seek-write in place (original behavior)
                if not os.path.isfile(dds_path):
                    self._create_dds_skeleton(dds_path, header_bytes, total_size)
                    rows_moved = True

                with open(dds_path, "r+b") as f:
                    if _recent_dds and file_there:
                        _forget_tail(f)
                    for idx, data in new_mipmaps.items():
                        startpos, _length = mipmap_offsets[idx]
                        f.seek(startpos)
                        f.write(data)
                    if _recent_dds and 4 in new_mipmaps and not already_populated:
                        try:
                            writer = os.fstat(f.fileno())
                        except OSError:
                            pass
                self._count_write(
                    "level", sum(len(data) for data in new_mipmaps.values())
                )

                disk_compression = "none"
                try:
                    disk_size = os.path.getsize(dds_path)
                except OSError:
                    disk_size = total_size

            # 4. Update DDM *after* data writes (crash-safe ordering). The
            # metadata read in step 1 is the latest: the lock is held.
            dds_format, compressor = self._get_format_and_compressor()
            partial_mipmaps = {}
            mm0_manifest = None
            if (existing_meta is not None and
                    existing_meta.get("v") == DDM_VERSION and
                    0 not in new_mipmaps):
                if rows_moved:
                    # A new or compressed file: its rows are not where the
                    # metadata says; they are built again.
                    self._drop_rows_in_file(existing_meta)
                partial_mipmaps = existing_meta.get("partial_mipmaps", {})
                mm0_manifest = existing_meta.get("mm0_manifest")
            meta = self._build_ddm_incremental(
                row, col, maptype, tilename_zoom, max_zoom,
                width, height, mm_count, dds_format, compressor,
                merged_populated, disk_compression=disk_compression,
                partial_mipmaps=partial_mipmaps,
                mm0_manifest=mm0_manifest,
            )
            self._write_ddm(ddm_path, meta)
            if self._entry_gone_under_write(dds_path, ddm_path):
                raise FileNotFoundError(f"{dds_path} deleted while its levels were stored")
            if 0 in merged_populated:
                try:
                    os.remove(self._row_records_path(ddm_path))
                except FileNotFoundError:
                    pass
                except OSError:
                    log.debug(
                        "Could not remove promoted partial rows for %s",
                        tile_id,
                    )
            if writer is not None and disk_compression == "none":
                _remember_tail(dds_path, writer, new_mipmaps, mipmap_offsets, total_size, mm_count)
            return sorted(new_mipmaps.keys()), merged_populated, disk_size, disk_compression
        finally:
            if tmp is not None:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    @profiled_stage("cache.dds_store_from_file", tile_arg=1)
    def store_from_file(self, tile_id: str, max_zoom: int,
                        source_path: str, tile,
                        mm0_missing_indices: Optional[List[int]] = None,
                        mm0_fallback_indices: Optional[List[int]] = None,
                        mm0_manifest=None) -> bool:
        """Store a staged texture, releasing held rows on failure.

        mm0_manifest can be a row mapping or a synchronous function that
        builds it from the source bytes. Both undergo the same validation.
        """
        stored = self._store_from_file_whole(
            tile_id, max_zoom, source_path, tile, mm0_missing_indices,
            mm0_fallback_indices, mm0_manifest)
        if self._enabled:
            if stored:
                self._allow_row_holds(tile_id, max_zoom, tile)
            else:
                self._release_held_rows(tile_id, max_zoom, tile)
        return stored

    def _store_from_file_whole(self, tile_id: str, max_zoom: int,
                               source_path: str, tile,
                               mm0_missing_indices: Optional[List[int]] = None,
                               mm0_fallback_indices: Optional[List[int]] = None,
                               mm0_manifest=None) -> bool:
        """
        Store a DDS build result from an existing file on disk.
        
        Used by native pipeline paths that write DDS directly to the
        ephemeral cache via ``finalize_to_file()`` or ``build_*_to_file()``.
        
        Attempts a hard-link first (zero-copy, instant) which works when
        both paths reside on the same filesystem.  Falls back to
        ``shutil.copy2()`` if linking fails (cross-filesystem, OS
        restrictions, etc.).
        
        Args:
            tile_id: Tile identifier
            max_zoom: Effective maximum zoom level
            source_path: Path to the DDS file already on disk
            tile: Tile object
            mm0_missing_indices: Flat chunk indices missing at build time.
            mm0_fallback_indices: Flat chunk indices that used low-res fallback.
        
        Returns:
            True on success, False on failure
        """
        if not self._enabled:
            return False
        stored = False
        try:
            stored = self._store_from_file(
                tile_id, max_zoom, source_path, tile,
                mm0_missing_indices, mm0_fallback_indices, mm0_manifest)
            return stored
        finally:
            if not stored and self._is_staging_path(source_path, max_zoom, tile):
                # The staging file is this cache's own temp file: a build
                # that was not stored must not leave it behind.
                try:
                    os.remove(source_path)
                except OSError:
                    pass

    def _is_staging_path(self, source_path: str, max_zoom: int, tile) -> bool:
        """``source_path`` is the file ``get_staging_path()`` hands out."""
        try:
            dds_path, _ = self._paths_for(
                tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, max_zoom)
        except Exception:
            return False
        return self._same_path(source_path, dds_path + f".tmp.{os.getpid()}")

    @staticmethod
    def _same_path(first: str, second: str) -> bool:
        return (
            os.path.normcase(os.path.abspath(first))
            == os.path.normcase(os.path.abspath(second))
        )

    @staticmethod
    def _complete_mip_chain(tile, source_bytes) -> Optional[Tuple[bytes, bytes]]:
        """``(header, tail)`` that finish a native build's file, or None.

        The native builder (aodds.c) stops at the 4x4 level: 11 levels for a
        4096 px texture, its header saying so. The tile, and X-Plane, count
        levels to 1x1, and a live tile serves the levels below 4x4 as copies
        of the 4x4 one (``replace_mipmap_dense`` with the smallest level).
        Stored as it came, such a file is 16 bytes (BC1) short of the size an
        open expects and is never served from disk. Finished with the tile's
        own header and those copies, it holds the bytes the live tile serves.
        """
        dds = getattr(tile, "dds", None)
        mipmaps = getattr(dds, "mipmap_list", None)
        total = getattr(dds, "total_size", None)
        header_io = getattr(dds, "header", None)
        if not mipmaps or not total or header_io is None:
            return None
        size = len(source_bytes)
        if size >= total or size < 128 or bytes(source_bytes[:4]) != b"DDS ":
            return None
        try:
            count = struct.unpack_from("<I", source_bytes, 28)[0]
            header = bytes(header_io.getvalue())
        except Exception:
            return None
        if not 0 < count < len(mipmaps) or len(header) != 128:
            return None
        last = mipmaps[count - 1]
        if size != last.endpos or last.endpos > len(source_bytes):
            return None
        missing = mipmaps[count:]
        if not missing or any(m.length != last.length for m in missing):
            return None
        if missing[-1].endpos != total:
            return None
        block = bytes(source_bytes[last.startpos:last.endpos])
        return header, block * len(missing)

    def _store_from_file(self, tile_id: str, max_zoom: int,
                         source_path: str, tile,
                         mm0_missing_indices: Optional[List[int]] = None,
                         mm0_fallback_indices: Optional[List[int]] = None,
                         mm0_manifest=None) -> bool:
        try:
            source_size = os.path.getsize(source_path)
        except OSError:
            return False

        if source_size < 128:
            return False
        if not mm0_manifest:
            log.debug(
                "DDS cache file store rejected without a mipmap-zero manifest"
            )
            return False
        try:
            with open(source_path, "rb") as source_file:
                original = os.fstat(source_file.fileno())
                source_bytes = source_file.read()
            if len(source_bytes) != source_size:
                return False
            if callable(mm0_manifest):
                mm0_manifest = mm0_manifest(source_bytes)
        except (OSError, ValueError):
            return False
        if not self._validate_mm0_manifest_bytes(
            tile,
            max_zoom,
            source_bytes,
            mm0_manifest,
        ):
            log.debug("DDS cache file store rejected a mismatched row manifest")
            return False
        completed = self._complete_mip_chain(tile, source_bytes)

        try:
            # The builder may have spent time classifying and hashing rows.
            # Never promote a replacement or a modified staging file.
            current = os.stat(source_path)
            if (not os.path.samestat(original, current)
                    or original.st_mtime_ns != current.st_mtime_ns
                    or original.st_size != current.st_size):
                return False
            dds_path, ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, max_zoom
            )

            # Ensure directory exists
            os.makedirs(os.path.dirname(dds_path), exist_ok=True)

            # Atomic placement: create at a temp name, then os.replace().
            tmp_dds = dds_path + f".tmp.{os.getpid()}"
            # get_staging_path() hands out this same temp name, so a build
            # staged there is already in place. Removing it to make room for
            # a link, as for a source elsewhere, deleted the build itself and
            # every uncompressed store failed with "file not found".
            staged_in_place = self._same_path(source_path, tmp_dds)

            linked = False
            if completed is not None:
                header, tail = completed
                if staged_in_place:
                    # The cache's own temp file: finish it where it is.
                    with open(tmp_dds, "r+b") as staged:
                        staged.write(header)
                        staged.seek(0, os.SEEK_END)
                        staged.write(tail)
                source_bytes = header + source_bytes[len(header):] + tail
                source_size = len(source_bytes)
                self._bump("dds_cache_store_mip_chain_completed")
            if self._compression == "zstd" and _HAS_ZSTD:
                # Read source, compress, write compressed version
                raw_bytes = source_bytes
                disk_bytes = self._compress_dds(raw_bytes)
                disk_compression = self._compression if len(disk_bytes) < len(raw_bytes) else "none"
                if disk_compression == "none":
                    disk_bytes = raw_bytes
                with open(tmp_dds, "wb") as f:
                    f.write(disk_bytes)
                    f.flush()
                    os.fsync(f.fileno())
                disk_size = len(disk_bytes)
                # The build wrote the raw file first; this is its second write.
                self._count_write("staging", source_size)
                self._count_write("complete", disk_size, fsyncs=1)
            else:
                disk_compression = "none"
                if completed is not None and not staged_in_place:
                    # A link would share the source's bytes: write the
                    # completed file instead.
                    with open(tmp_dds, "wb") as f:
                        f.write(source_bytes)
                elif not staged_in_place:
                    # Try hard-link first -- zero-copy, instant, works when
                    # source and destination are on the same filesystem.
                    try:
                        try:
                            os.remove(tmp_dds)
                        except OSError:
                            pass
                        os.link(source_path, tmp_dds)
                        linked = True
                    except OSError:
                        pass

                    if not linked:
                        import shutil
                        shutil.copy2(source_path, tmp_dds)
                disk_size = source_size

                # Windows requires a writable handle for fsync/_commit.
                # The compression branch already synced its writable handle.
                with open(tmp_dds, "r+b") as committed_dds:
                    os.fsync(committed_dds.fileno())
                # The build's own write is the texture's; a copy (not a link,
                # not the staged file itself) writes it a second time.
                copied = not staged_in_place and not linked
                if copied:
                    self._count_write("staging", source_size)
                self._count_write("complete", disk_size, fsyncs=1)

            # Write DDM metadata and retire any superseded partial rows. The
            # file is put in place under the same lock as its metadata (see
            # store()).
            dds_format, compressor = self._get_format_and_compressor()
            meta = self._build_ddm(tile, max_zoom,
                                   dds_format, compressor,
                                   mm0_manifest=mm0_manifest,
                                   disk_compression=disk_compression)
            with self._put_in_place(tmp_dds, dds_path, ddm_path):
                if disk_compression == "none" and (staged_in_place or linked):
                    # The same file whose bytes were checked above (a copy is
                    # checked again at its first read).
                    self._remember_rows_checked(dds_path, mm0_manifest, source_size)
                self._write_ddm(ddm_path, meta)
                try:
                    os.remove(self._row_records_path(ddm_path))
                except FileNotFoundError:
                    pass
                except OSError:
                    log.debug(
                        "Could not remove promoted partial rows for %s",
                        tile_id,
                    )
            # Rows still queued for this texture are in the file now (A1).
            self._supersede_queued_rows(
                tile_id, max_zoom, tile, exact=self._mm0_cache_complete(meta))

            # Update LRU tracking using the complete cache-entry footprint.
            key = self._tile_key(tile_id, max_zoom)
            self._record_store(key, dds_path, ddm_path)

            log.debug(f"DDS cache STORE (from file): {tile_id} z{max_zoom} "
                      f"({disk_size} bytes, compression={disk_compression})")

            if not mm0_missing_indices and not mm0_fallback_indices:
                try:
                    self._cleanup_jpegs_async(tile)
                except Exception as e:
                    log.debug(f"DDS cache JPEG cleanup dispatch failed for {tile_id}: {e}")

            return True

        except Exception as e:
            log.debug(f"DDS cache store_from_file error for {tile_id}: {e}")
            try:
                os.remove(dds_path + f".tmp.{os.getpid()}")
            except OSError:
                pass
            return False

    def upgrade_zl(self, tile_id: str, old_max_zoom: int, new_max_zoom: int,
                   new_mm0_bytes: bytes, tile,
                   new_mm0_manifest=None) -> Optional[bytes]:
        """
        Upgrade a cached DDS from one zoom level to the next.
        
        When max_zoom increases by 1 (e.g., ZL16 -> ZL17), the DDS dimensions
        double (e.g., 4096x4096 -> 8192x8192). Old mipmaps are "shifted" into
        the new file: old mm0 becomes new mm1, old mm1 becomes new mm2, etc.
        Only the new mm0 (highest resolution) needs to be built fresh.
        
        Args:
            tile_id: Tile identifier
            old_max_zoom: Previous zoom level of the cached DDS
            new_max_zoom: New (higher) zoom level
            new_mm0_bytes: Compressed mipmap 0 data for the new zoom level
            tile: Tile object (has the NEW dimensions in its DDS)
        
        Returns:
            Complete new DDS bytes on success, None on failure
        """
        if not self._enabled:
            return None

        if new_max_zoom - old_max_zoom != 1:
            log.debug(f"DDS upgrade: only single-step upgrades supported "
                      f"({old_max_zoom} -> {new_max_zoom})")
            return None
        if not new_mm0_manifest:
            log.debug(
                "DDS upgrade rejected without a new mipmap-zero manifest"
            )
            return None

        try:
            # Load old DDS
            old_dds_path, old_ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, old_max_zoom
            )

            # Read metadata first (needed for decompression)
            old_meta = self._read_ddm(old_ddm_path)
            if old_meta is None:
                return None

            try:
                with open(old_dds_path, "rb") as f:
                    old_raw = f.read()
            except (FileNotFoundError, OSError):
                log.debug(f"DDS upgrade: old file not found: {old_dds_path}")
                return None

            try:
                old_dds_bytes = self._decompress_dds(old_raw, old_meta)
            except Exception:
                log.debug(f"DDS upgrade: decompression failed for {old_dds_path}")
                old_key = self._tile_key(tile_id, old_max_zoom)
                self._remove_entry_files(
                    old_key,
                    old_dds_path,
                    old_ddm_path,
                )
                return None

            old_width = old_meta.get("w", 0)
            old_height = old_meta.get("h", 0)
            if old_width == 0 or old_height == 0:
                return None

            # Compute old and new mipmap layouts using pydds
            try:
                from autoortho import pydds
            except ImportError:
                import pydds  # type: ignore[no-redef]

            new_dds_ref = tile.dds
            if new_dds_ref is None:
                return None

            new_width = new_dds_ref.width
            new_height = new_dds_ref.height
            new_total_size = new_dds_ref.total_size
            new_mm_list = new_dds_ref.mipmap_list

            # Create a temporary DDS for computing old mipmap offsets
            dxt_format = old_meta.get("fmt", "BC1")
            old_dds_struct = pydds.DDS(old_width, old_height, dxt_format=dxt_format)
            old_mm_list = old_dds_struct.mipmap_list
            old_mm_count = len(old_mm_list)

            # Allocate new DDS buffer
            new_dds = bytearray(new_total_size)

            # Copy new header from tile's DDS (128 bytes with correct dimensions)
            new_dds_ref.header.seek(0)
            header_bytes = new_dds_ref.header.read()
            new_dds[:128] = header_bytes[:128]

            # Write new mm0 at offset 128
            if len(new_mm_list) > 0:
                mm0 = new_mm_list[0]
                end = min(mm0.startpos + len(new_mm0_bytes), mm0.endpos)
                new_dds[mm0.startpos:end] = new_mm0_bytes[:end - mm0.startpos]

            # Shift old mipmaps: old mm[i] -> new mm[i+1]
            for i, old_mm in enumerate(old_mm_list):
                new_idx = i + 1
                if new_idx >= len(new_mm_list):
                    break

                new_mm = new_mm_list[new_idx]
                # Extract old mipmap data
                old_data = old_dds_bytes[old_mm.startpos:old_mm.endpos]
                # Copy to new position (sizes should match)
                copy_len = min(len(old_data), new_mm.length)
                new_dds[new_mm.startpos:new_mm.startpos + copy_len] = old_data[:copy_len]

            new_dds_bytes = bytes(new_dds)

            # Store the upgraded DDS
            if self.store(
                tile_id,
                new_max_zoom,
                new_dds_bytes,
                tile,
                mm0_manifest=new_mm0_manifest,
            ):
                # Remove old entry
                old_key = self._tile_key(tile_id, old_max_zoom)
                self._remove_entry_files(
                    old_key,
                    old_dds_path,
                    old_ddm_path,
                )
                with self._lock:
                    self._upgrades += 1

                log.info(f"DDS upgrade: {tile_id} z{old_max_zoom} -> z{new_max_zoom} "
                         f"({old_width}x{old_height} -> {new_width}x{new_height})")
                return new_dds_bytes

            return None

        except Exception as e:
            log.debug(f"DDS upgrade error for {tile_id}: {e}")
            return None

    def downgrade_zl(self, tile_id: str, old_max_zoom: int, new_max_zoom: int,
                     tile, new_mm0_manifest=None) -> Optional[bytes]:
        """Downgrade a cached DDS from one zoom level to the next lower one.

        Inverse of ``upgrade_zl()``: strips mm0 and shifts remaining mipmaps
        up one level (old mm1 → new mm0, old mm2 → new mm1, etc.).

        Only single-step downgrades are supported.

        Returns complete new DDS bytes on success, None on failure.
        """
        if not self._enabled:
            return None

        if old_max_zoom - new_max_zoom != 1:
            log.debug(f"DDS downgrade: only single-step downgrades supported "
                      f"({old_max_zoom} -> {new_max_zoom})")
            return None
        if not new_mm0_manifest:
            log.debug(
                "DDS downgrade rejected because the shifted mipmap has no "
                "independently verified source manifest"
            )
            return None

        try:
            try:
                from autoortho import pydds
            except ImportError:
                import pydds  # type: ignore[no-redef]

            old_dds_path, old_ddm_path = self._paths_for(
                tile.row, tile.col, tile.maptype,
                tile.tilename_zoom, old_max_zoom)

            # Read metadata first (needed for decompression)
            old_meta = self._read_ddm(old_ddm_path)
            if old_meta is None:
                return None

            try:
                with open(old_dds_path, "rb") as f:
                    old_raw = f.read()
            except (FileNotFoundError, OSError):
                return None

            try:
                old_dds_bytes = self._decompress_dds(old_raw, old_meta)
            except Exception:
                log.debug(f"DDS downgrade: decompression failed for {old_dds_path}")
                old_key = self._tile_key(tile_id, old_max_zoom)
                self._remove_entry_files(
                    old_key,
                    old_dds_path,
                    old_ddm_path,
                )
                return None

            old_width = old_meta.get("w", 0)
            old_height = old_meta.get("h", 0)
            if old_width == 0 or old_height == 0:
                return None

            dxt_format = old_meta.get("fmt", "BC1")
            old_dds_struct = pydds.DDS(old_width, old_height, dxt_format=dxt_format)
            old_mm_list = old_dds_struct.mipmap_list

            new_width = old_width >> 1
            new_height = old_height >> 1
            if new_width < 4 or new_height < 4:
                return None

            new_dds_struct = pydds.DDS(new_width, new_height, dxt_format=dxt_format)
            new_mm_list = new_dds_struct.mipmap_list
            new_total_size = new_dds_struct.total_size

            new_dds = bytearray(new_total_size)

            # Copy header from new structure (correct dimensions)
            new_dds_struct.header.seek(0)
            header_bytes = new_dds_struct.header.read()
            new_dds[:128] = header_bytes[:128]

            # Shift: old mm[i+1] → new mm[i]  (skip old mm0)
            for i in range(1, len(old_mm_list)):
                new_idx = i - 1
                if new_idx >= len(new_mm_list):
                    break
                new_mm = new_mm_list[new_idx]
                old_data = old_dds_bytes[old_mm_list[i].startpos:old_mm_list[i].endpos]
                copy_len = min(len(old_data), new_mm.length)
                new_dds[new_mm.startpos:new_mm.startpos + copy_len] = old_data[:copy_len]

            new_dds_bytes = bytes(new_dds)

            if self.store(
                tile_id,
                new_max_zoom,
                new_dds_bytes,
                tile,
                mm0_manifest=new_mm0_manifest,
            ):
                old_key = self._tile_key(tile_id, old_max_zoom)
                self._remove_entry_files(
                    old_key,
                    old_dds_path,
                    old_ddm_path,
                )

                log.info(f"DDS downgrade: {tile_id} z{old_max_zoom} -> z{new_max_zoom} "
                         f"({old_width}x{old_height} -> {new_width}x{new_height})")
                return new_dds_bytes

            return None

        except Exception as e:
            log.debug(f"DDS downgrade error for {tile_id}: {e}")
            return None

    def invalidate(self, tile_id: str, max_zoom: int) -> bool:
        """Remove a specific entry from the cache.
        
        Args:
            tile_id: Tile identifier
            max_zoom: Zoom level of the cached entry
        
        Returns:
            True if an entry was removed
        """
        if not self._enabled:
            return False

        key = self._tile_key(tile_id, max_zoom)
        with self._lock:
            entry = self._entries.get(key)
        if entry is None:
            return False
        dds_path, ddm_path = entry[0], entry[1]
        self._remove_entry_files(key, dds_path, ddm_path)
        return self._entry_disk_size(dds_path, ddm_path) == 0

    def evict_lru(self, bytes_to_free: int) -> int:
        """
        Evict oldest entries until ``bytes_to_free`` bytes are reclaimed.

        Entries under ``_EVICT_SMALL_BYTES`` go last: they are evicted only
        when every larger entry that may be evicted is gone and space is
        still short.

        Args:
            bytes_to_free: Number of bytes to free up
        
        Returns:
            Number of bytes actually freed
        """
        freed = 0
        to_delete = []

        with self._lock:
            # Oldest first, in two passes: entries that free something, then,
            # only if that was not enough, the small ones (see
            # _EVICT_SMALL_BYTES). Entries open for direct reads are kept: on
            # Windows their delete would fail and orphan the file, elsewhere
            # it wastes the work. So are textures of tiles whose imagery is
            # kept.
            for small_too in (False, True):
                if freed >= bytes_to_free:
                    break
                for key in list(self._entries):
                    if freed >= bytes_to_free:
                        break
                    dds_path, ddm_path, size, _ = self._entries[key]
                    if not small_too and size < _EVICT_SMALL_BYTES:
                        continue
                    if key in self._pins or (
                        protect_dds is not None and protect_dds(dds_path)
                    ):
                        continue
                    del self._entries[key]
                    self._current_size -= size
                    freed += size
                    self._evictions += 1
                    to_delete.append((key, dds_path, ddm_path))

        # Use one directory listing per batch for the actual spelling on
        # case-insensitive volumes. Avoid scanning a whole cell for one pair.
        folders = {}
        for key, dds_path, ddm_path in to_delete:
            self._tell("entry_gone", key)
            self._forget_complete_key(key)
            folders.setdefault(os.path.dirname(dds_path), []).append((dds_path, ddm_path))
        for folder, pairs in folders.items():
            names = None
            if len(pairs) > 1 and cache_files.texture_directory(self._dds_root, folder):
                names = {entry.name for entry in cache_files.entries_in(folder)}
            for dds_path, ddm_path in pairs:
                self._delete_pair(dds_path, ddm_path, names)

        if freed > 0:
            self._bump("dds_cache_evicted", len(to_delete))
            self._bump("dds_cache_evicted_bytes", freed)
            log.debug(f"DDS cache evicted {len(to_delete)} entries, freed {freed / (1024*1024):.1f}MB")
            if self._budget_manager is not None:
                self._budget_manager.account_dds(-freed)
        return freed

    def get_disk_usage(self) -> int:
        """Return current tracked disk usage in bytes."""
        with self._lock:
            return self._current_size

    @property
    def stats(self) -> dict:
        """Return cache statistics."""
        total = self._hits + self._misses
        hit_rate = (self._hits / total * 100) if total > 0 else 0.0
        with self._lock:
            entries = len(self._entries)
            size = self._current_size
        with self._partial_row_condition:
            partial_queue_bytes = self._partial_row_queue_bytes
            partial_queue_rows = sum(
                len(item["rows"]) for item in self._partial_row_queue.values())
            partial_coalesced = self._partial_row_coalesced
            partial_dropped = self._partial_row_dropped
            partial_persisted = self._partial_row_persisted
            partial_not_persisted = self._partial_row_not_persisted
            partial_worker_exceptions = self._partial_row_worker_exceptions
            partial_queue_peak = self._partial_row_queue_peak
            partial_superseded = self._partial_row_superseded
            partial_held = self._partial_row_held
        return {
            "hits": self._hits,
            "misses": self._misses,
            "stores": self._stores,
            "evictions": self._evictions,
            "upgrades": self._upgrades,
            "entries": entries,
            "disk_usage_mb": size / (1024 * 1024),
            "max_size_mb": self._max_size / (1024 * 1024),
            "hit_rate": hit_rate,
            "partial_row_queue_bytes": partial_queue_bytes,
            "snapshot_bytes": self._snapshot_bytes,
            "partial_row_queue_rows": partial_queue_rows,
            "partial_row_coalesced": partial_coalesced,
            "partial_row_dropped": partial_dropped,
            "partial_row_persisted": partial_persisted,
            "partial_row_not_persisted": partial_not_persisted,
            "partial_row_worker_exceptions": partial_worker_exceptions,
            "partial_row_queue_peak_bytes": partial_queue_peak,
            "partial_row_superseded": partial_superseded,
            "partial_row_held": partial_held,
        }

    # ------------------------------------------------------------------
    # Startup scan
    # ------------------------------------------------------------------

    def scan_existing(self) -> int:
        """
        Scan the DDS cache directory and populate the LRU tracking dict.

        Called once at startup in a background thread. Discovers entries
        written by previous sessions so they can be counted and evicted.

        An entry's key, size and age come from the directory listing and
        its path: the name gives row, column and target zoom, the folder
        the map type and the 1 degree cell, and the cell with the row and
        column gives the zoom of the tile's name. The ``.ddm`` is read only
        for an entry with row records, or whose path does not say enough.
        Reading every ``.ddm`` took 3 ms an entry: a minute for 20,000
        entries, and a cache that counts disk space really used holds
        tens of thousands (ready share plan, R12). A ``.ddm`` that cannot
        be parsed is therefore no longer deleted here; whoever opens the
        entry finds it unusable and stores over it.

        Returns:
            Number of entries discovered
        """
        if not self._enabled:
            self._scan_complete.set()
            return 0

        count = 0
        read_meta = 0
        started = time.monotonic()
        try:
            for dirpath, files in cache_files.dds_directories(self._dds_root):
                for fname, entry in files.items():
                    orphan_of = None
                    if fname.endswith(".dds"):
                        orphan_of = fname[:-4] + ".ddm"
                    elif fname.endswith(".ddm.rows"):
                        orphan_of = fname[:-5]
                    if orphan_of is not None and orphan_of not in files:
                        if self._written_just_now(entry):
                            # A store writes the texture before its
                            # metadata: this one may be on its way. The
                            # scan runs while reads and stores already do.
                            continue
                        try:
                            cache_files.remove_texture(self._dds_root, entry.path, listed=True)
                        except OSError:
                            pass

                maptype = os.path.basename(dirpath)
                cell = os.path.basename(os.path.dirname(dirpath))
                for fname, ddm_entry in files.items():
                    if not fname.endswith(".ddm"):
                        continue

                    ddm_path = ddm_entry.path
                    dds_path = ddm_path[:-4] + ".dds"
                    dds_entry = files.get(fname[:-4] + ".dds")
                    rows_entry = files.get(fname + ".rows")

                    key = None
                    if rows_entry is None:
                        if dds_entry is None:
                            # Metadata with nothing behind it.
                            self._delete_pair(dds_path, ddm_path)
                            continue
                        key = self._key_from_path(fname, maptype, cell)
                    if key is None:
                        read_meta += 1
                        key = self._scan_key_from_meta(
                            dds_path, ddm_path, dds_entry is not None,
                            rows_entry is not None,
                        )
                        if key is None:
                            continue
                        # The row records may have been removed just now.
                        if rows_entry is not None and not os.path.isfile(rows_entry.path):
                            rows_entry = None

                    size = 0
                    mtimes = []
                    for path, listed in ((dds_path, dds_entry), (ddm_path, ddm_entry),
                                         (self._row_records_path(ddm_path), rows_entry)):
                        if listed is None:
                            continue
                        try:
                            st = listed.stat(follow_symlinks=False)
                            size += allocated_size(path, st)
                            mtimes.append(st.st_mtime)
                        except OSError:
                            pass
                    if size <= 0:
                        continue
                    # Use file mtime as access time for initial ordering
                    atime = max(mtimes) if mtimes else time.time()

                    with self._lock:
                        old = self._entries.get(key)
                        if old is None:
                            count += 1
                        else:
                            self._current_size -= old[2]
                        self._entries[key] = (
                            dds_path,
                            ddm_path,
                            size,
                            atime,
                        )
                        self._current_size += size

        except Exception as e:
            log.warning(f"DDS cache scan error: {e}")
        finally:
            self._scan_complete.set()

        if count > 0:
            # Sort by access time (oldest first for LRU)
            with self._lock:
                sorted_items = sorted(self._entries.items(), key=lambda x: x[1][3])
                self._entries.clear()
                for k, v in sorted_items:
                    self._entries[k] = v

            log.info(f"DDS cache scan: found {count} entries "
                     f"({self._current_size / (1024*1024):.1f}MB) in "
                     f"{time.monotonic() - started:.1f} s, "
                     f"{read_meta} metadata files read")

        return count

    @staticmethod
    def _written_just_now(entry, age_s: float = ORPHAN_MIN_AGE_S) -> bool:
        """Whether a listed file changed in the last ``age_s`` seconds (or its
        time cannot be read: then it is left alone too)."""
        try:
            return time.time() - entry.stat(follow_symlinks=False).st_mtime < age_s
        except OSError:
            return True

    def _key_from_path(self, ddm_name: str, maptype: str, cell: str) -> Optional[str]:
        """The tracking key of the entry ``<row>_<col>_z<max zoom>.ddm`` in
        the folder ``<1 degree cell>/<maptype>``, or None when the path does
        not settle it.

        The key needs the zoom of the tile's name, which the path does not
        spell out but does fix: the cell was computed from row, column and
        that zoom (cache_paths.get_dds_cache_dir), and the same row and
        column at any other zoom lie in another cell. None unless exactly
        one zoom fits.
        """
        match = _ENTRY_FILE.match(ddm_name)
        if match is None or not maptype:
            return None
        try:
            from autoortho.utils.cache_paths import format_dsf_name, tile_to_dsf_coords
        except ImportError:
            from utils.cache_paths import format_dsf_name, tile_to_dsf_coords
        row, col, max_zoom = (int(part) for part in match.groups())
        fits = None
        for zoom in range(max(row, col).bit_length(), _MAX_TILE_ZOOM + 1):
            try:
                name = format_dsf_name(*tile_to_dsf_coords(row, col, zoom))
            except (ValueError, OverflowError):
                continue
            if name == cell:
                if fits is not None:
                    return None
                fits = zoom
        if fits is None:
            return None
        return self._tile_key(f"{row}_{col}_{maptype}_{fits}", max_zoom)

    def _scan_key_from_meta(self, dds_path: str, ddm_path: str,
                            has_dds: bool, has_rows: bool) -> Optional[str]:
        """The tracking key of an entry, from its ``.ddm``; None when the
        entry is not to be tracked. Removes what the metadata shows to be
        left over: an entry whose ``.ddm`` cannot be read, row records
        without partial levels, metadata with nothing behind it.
        """
        meta = self._read_ddm(ddm_path)
        if meta is None:
            self._delete_pair(dds_path, ddm_path)
            return None

        rows_path = self._row_records_path(ddm_path)
        if has_rows and not meta.get("partial_mipmaps"):
            try:
                cache_files.remove_texture(self._dds_root, rows_path)
            except OSError:
                pass
            has_rows = False
        if not has_dds and not has_rows:
            self._delete_pair(dds_path, ddm_path)
            return None

        # Reconstruct the tile key from metadata
        row = meta.get("tile_row")
        col = meta.get("tile_col")
        if row is None or col is None:
            return None
        tile_id = f"{row}_{col}_{meta.get('map', '')}_{meta.get('zl', 0)}"
        return self._tile_key(tile_id, meta.get("max_zl", 0))

    def migrate_uncompressed(self) -> int:
        """Re-compress existing uncompressed DDS files in-place.

        Walks the cache directory, reads each uncompressed DDS, compresses it
        with the current zstd settings, and atomically replaces the file.
        Updates DDM metadata and LRU size tracking.

        Designed to run once in a background thread after ``scan_existing()``.

        Returns the number of files migrated.
        """
        if not self._enabled or self._compression != "zstd" or not _HAS_ZSTD:
            return 0

        migrated = 0
        saved_bytes = 0
        start = time.monotonic()

        try:
            for dirpath, filenames in cache_files.dds_directories(self._dds_root):
                for fname in filenames:
                    if not fname.endswith(".ddm"):
                        continue

                    ddm_path = os.path.join(dirpath, fname)
                    meta = self._read_ddm(ddm_path)
                    if meta is None:
                        continue
                    if meta.get("disk_compression", "none") != "none":
                        continue

                    dds_path = ddm_path[:-4] + ".dds"
                    if fname[:-4] + ".dds" not in filenames:
                        continue
                    source = cache_files.texture_stat(self._dds_root, dds_path, listed=True)
                    if source is None:
                        continue

                    try:
                        with open(dds_path, "rb") as f:
                            raw = f.read()
                        original_size = len(raw)

                        compressed = self._compress_dds(raw)
                        if len(compressed) >= original_size:
                            continue
                        if not cache_files.same_file(source, cache_files.texture_stat(self._dds_root, dds_path, listed=True)):
                            continue

                        tmp = dds_path + f".tmp.{os.getpid()}"
                        with open(tmp, "wb") as f:
                            f.write(compressed)
                        os.replace(tmp, dds_path)
                        self._count_write("recompress", len(compressed))

                        meta["disk_compression"] = self._compression
                        # Rows written into the plain file are not at their
                        # places in the compressed one.
                        self._drop_rows_in_file(meta)
                        self._write_ddm(ddm_path, meta)

                        # Update LRU size tracking
                        row = meta.get("tile_row")
                        col = meta.get("tile_col")
                        maptype = meta.get("map", "")
                        zl = meta.get("zl", 0)
                        max_zl = meta.get("max_zl", 0)
                        if row is not None and col is not None:
                            tile_id = f"{row}_{col}_{maptype}_{zl}"
                            key = self._tile_key(tile_id, max_zl)
                            self._record_store(
                                key,
                                dds_path,
                                ddm_path,
                                count_store=False,
                            )

                        saved_bytes += original_size - len(compressed)
                        migrated += 1

                    except Exception as e:
                        log.debug(f"DDS migration error for {dds_path}: {e}")
                        try:
                            os.remove(dds_path + f".tmp.{os.getpid()}")
                        except OSError:
                            pass
                        continue

        except Exception as e:
            log.warning(f"DDS cache migration error: {e}")

        elapsed = (time.monotonic() - start) * 1000
        if migrated > 0:
            log.info(f"DDS cache migration: compressed {migrated} files, "
                     f"saved {saved_bytes / (1024*1024):.1f}MB in {elapsed:.0f}ms")

        return migrated

    def find_upgrade_candidate(self, tile_id: str, max_zoom: int,
                               tile) -> Optional[Tuple[str, dict]]:
        """
        Check if there's a lower-ZL cached DDS that can be upgraded.
        
        Called when load() misses for the requested max_zoom. Looks for
        an entry at (max_zoom - 1) that can be shifted instead of rebuilt.
        
        Args:
            tile_id: Tile identifier
            max_zoom: The NEW (desired) zoom level
            tile: Tile object
        
        Returns:
            Tuple of (old_dds_path, old_metadata) if candidate found, else None
        """
        if not self._enabled:
            return None

        old_zoom = max_zoom - 1
        old_dds_path, old_ddm_path = self._paths_for(
            tile.row, tile.col, tile.maptype,
            tile.tilename_zoom, old_zoom
        )

        meta = self._read_ddm(old_ddm_path)
        if meta is None:
            return None

        if meta.get("max_zl") != old_zoom:
            return None

        return old_dds_path, meta

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def patch_missing_chunks(self, tile_id: str, max_zoom: int, tile,
                             chunk_jpegs: dict, sources: dict = None) -> bool:
        """In-place patch missing chunks into an existing DDS file and
        in-memory buffer.

        ``sources`` maps chunk index to the ``MipmapSource`` of its JPEG;
        chunks not listed are target-zoom provider imagery. Substitutes
        (upscaled lower zoom) stay listed for healing.

        Returns True if all chunks were patched successfully.
        """
        key = self._tile_key(tile_id, max_zoom)
        if key in self._healing_in_progress:
            return False
        self._healing_in_progress.add(key)
        try:
            return self._do_patch(
                tile_id, max_zoom, tile, chunk_jpegs, sources
            )
        finally:
            self._healing_in_progress.discard(key)

    def _do_patch(self, tile_id: str, max_zoom: int, tile,
                  chunk_jpegs: dict, sources: dict = None) -> bool:
        """Core in-place DXT block patching logic.

        For each missing chunk: decode JPEG → resize per mipmap → DXT compress
        → write strided blocks into the on-disk DDS and in-memory BytesIO buffers.
        After all chunks are patched, update the DDM sidecar to clear the
        ``needs_healing`` flag.

        Compressed files are decompressed into memory, patched, then
        recompressed and written back atomically.
        """
        dds_ref = tile.dds
        if dds_ref is None:
            return False

        chunks_per_row = getattr(tile, 'chunks_per_row', 0)
        if chunks_per_row == 0:
            return False

        dds_path, ddm_path = self._paths_for(
            tile.row, tile.col, tile.maptype,
            tile.tilename_zoom, max_zoom)

        blocksize = dds_ref.blocksize
        mm_list = dds_ref.mipmap_list
        patched = 0
        patched_ok = set()

        # Determine if the on-disk file is compressed
        meta = self._read_ddm(ddm_path)
        is_compressed = (meta or {}).get("disk_compression", "none") == "zstd"

        try:
            if is_compressed:
                # Decompress the entire file into a mutable bytearray
                with open(dds_path, "rb") as f:
                    raw = f.read()
                try:
                    dds_data = bytearray(self._decompress_dds(raw, meta))
                except Exception:
                    log.debug(f"Healing: decompression failed for {tile_id}")
                    return False

                for idx, jpeg_data in chunk_jpegs.items():
                    cx = idx % chunks_per_row
                    cy = idx // chunks_per_row

                    levels = self._patch_rgba_levels(jpeg_data)
                    if levels is None:
                        log.debug(f"Healing: JPEG decode failed for chunk {idx}")
                        continue

                    chunk_base_size = 256

                    for mm_idx, mm in enumerate(mm_list):
                        chunk_pixels = chunk_base_size >> mm_idx
                        if chunk_pixels < 4:
                            break

                        blocks_per_side = chunk_pixels // 4
                        mm_width = dds_ref.width >> mm_idx
                        if mm_width < 4:
                            break
                        mm_blocks_x = mm_width // 4
                        row_stride = mm_blocks_x * blocksize

                        block_x = cx * blocks_per_side
                        block_y = cy * blocks_per_side
                        stripe_bytes = blocks_per_side * blocksize

                        if mm_idx >= len(levels):
                            break
                        dxt_data = dds_ref.compress(chunk_pixels, chunk_pixels,
                                                    levels[mm_idx])
                        if dxt_data is None:
                            log.debug(f"Healing: DXT compress failed for chunk {idx} mm{mm_idx}")
                            continue

                        dxt_bytes_chunk = bytes(dxt_data)

                        for s in range(blocks_per_side):
                            file_offset = mm.startpos + (block_y + s) * row_stride + block_x * blocksize
                            stripe = dxt_bytes_chunk[s * stripe_bytes:(s + 1) * stripe_bytes]

                            # Write to in-memory bytearray (will be recompressed below)
                            dds_data[file_offset:file_offset + stripe_bytes] = stripe

                            # Write to in-memory mipmap buffer
                            if mm.buffer is not None:
                                mem_offset = file_offset - mm.startpos
                                mm.write_at(
                                    mem_offset,
                                    stripe,
                                    dds_ref.blocksize,
                                )

                    patched += 1
                    patched_ok.add(idx)

                read_row = lambda start, length: bytes(
                    dds_data[start:start + length]
                )

                # Recompress and write back atomically
                compressed = self._compress_dds(bytes(dds_data))
                tmp = dds_path + f".tmp.{os.getpid()}"
                with open(tmp, "wb") as f:
                    f.write(compressed)
                os.replace(tmp, dds_path)
                self._count_write("heal", len(compressed))

            else:
                # Uncompressed: seek-write in place (original path)
                healed_bytes = 0
                with open(dds_path, "r+b") as f:
                    if _recent_dds:
                        _forget_tail(f)
                    for idx, jpeg_data in chunk_jpegs.items():
                        cx = idx % chunks_per_row
                        cy = idx // chunks_per_row

                        levels = self._patch_rgba_levels(jpeg_data)
                        if levels is None:
                            log.debug(f"Healing: JPEG decode failed for chunk {idx}")
                            continue

                        chunk_base_size = 256

                        for mm_idx, mm in enumerate(mm_list):
                            chunk_pixels = chunk_base_size >> mm_idx
                            if chunk_pixels < 4:
                                break

                            blocks_per_side = chunk_pixels // 4
                            mm_width = dds_ref.width >> mm_idx
                            if mm_width < 4:
                                break
                            mm_blocks_x = mm_width // 4
                            row_stride = mm_blocks_x * blocksize

                            block_x = cx * blocks_per_side
                            block_y = cy * blocks_per_side
                            stripe_bytes = blocks_per_side * blocksize

                            if mm_idx >= len(levels):
                                break
                            dxt_data = dds_ref.compress(chunk_pixels, chunk_pixels,
                                                        levels[mm_idx])
                            if dxt_data is None:
                                log.debug(f"Healing: DXT compress failed for chunk {idx} mm{mm_idx}")
                                continue

                            dxt_bytes_chunk = bytes(dxt_data)

                            for s in range(blocks_per_side):
                                file_offset = mm.startpos + (block_y + s) * row_stride + block_x * blocksize
                                stripe = dxt_bytes_chunk[s * stripe_bytes:(s + 1) * stripe_bytes]

                                f.seek(file_offset)
                                f.write(stripe)
                                healed_bytes += len(stripe)

                                if mm.buffer is not None:
                                    mem_offset = file_offset - mm.startpos
                                    mm.write_at(
                                        mem_offset,
                                        stripe,
                                        dds_ref.blocksize,
                                    )

                        patched += 1
                        patched_ok.add(idx)

                    f.flush()
                    self._count_write("heal", healed_bytes)
                    with open(dds_path, "rb") as patched_file:
                        row_data = {}
                        for start, length in self._patched_row_ranges(
                            tile, patched_ok
                        ):
                            patched_file.seek(start)
                            row_data[start] = patched_file.read(length)
                    read_row = lambda start, length: row_data[start]

        except (FileNotFoundError, OSError) as e:
            log.debug(f"Healing: file I/O error for {tile_id}: {e}")
            return False

        target = int(MipmapSource.TARGET_PROVIDER)
        patched_sources = {
            idx: int((sources or {}).get(idx, target)) for idx in patched_ok
        }
        exact = {idx for idx, src in patched_sources.items() if src == target}
        remaining_missing = [i for i in (getattr(tile, '_dds_missing_indices', []) or [])
                             if i not in patched_ok]
        remaining_fallback = [i for i in (getattr(tile, '_dds_fallback_indices', []) or [])
                              if i not in exact]
        # Substitutes fill the hole but still need the real imagery.
        remaining_fallback.extend(
            sorted(set(patched_ok) - exact - set(remaining_fallback))
        )
        remaining_total = len(remaining_missing) + len(remaining_fallback)

        if patched == len(chunk_jpegs):
            # All requested chunks patched — check if anything remains
            meta = self._read_ddm(ddm_path)
            if meta is not None:
                self._rewrite_patched_manifests(
                    meta, tile, patched_sources, read_row
                )
                meta["needs_healing"] = remaining_total > 0
                meta["healing_chunks"] = remaining_total
                meta["missing_indices"] = remaining_missing
                meta["fallback_indices"] = remaining_fallback
                if meta.get("mipmaps"):
                    mm0 = meta["mipmaps"][0]
                    mm0["valid"] = mm0.get("total", 0) - len(remaining_missing)
                    mm0["complete"] = remaining_total == 0
                self._write_ddm(ddm_path, meta)

            tile._dds_needs_healing = remaining_total > 0
            tile._dds_missing_indices = remaining_missing
            tile._dds_fallback_indices = remaining_fallback
            log.info(f"Healing complete: {tile_id} ({patched} chunks patched)")

            # Clean up source JPEGs now that the DDS is fully healed
            if remaining_total == 0:
                self._cleanup_jpegs_async(tile)

            return True

        # Partial patch — update DDM with remaining indices
        meta = self._read_ddm(ddm_path)
        if meta is not None:
            self._rewrite_patched_manifests(
                meta, tile, patched_sources, read_row
            )
            meta["missing_indices"] = remaining_missing
            meta["fallback_indices"] = remaining_fallback
            meta["healing_chunks"] = remaining_total
            meta["needs_healing"] = remaining_total > 0
            if meta.get("mipmaps"):
                total = meta["mipmaps"][0].get("total", 0)
                meta["mipmaps"][0]["valid"] = total - len(remaining_missing)
                meta["mipmaps"][0]["complete"] = remaining_total == 0
            self._write_ddm(ddm_path, meta)

        tile._dds_missing_indices = remaining_missing
        tile._dds_fallback_indices = remaining_fallback
        tile._dds_needs_healing = remaining_total > 0
        log.info(f"Healing partial: {tile_id} ({patched}/{len(chunk_jpegs)} chunks patched, "
                 f"{remaining_total} remaining)")
        return False

    @staticmethod
    def _patch_rgba_levels(payload):
        """RGBA pixels of one 256 px chunk at every mipmap size down to 4 px.

        ``payload`` is JPEG bytes or raw 256x256 RGBA (healing substitutes
        are already decoded). Uses the bundled AoImage decoder and a 2x2 box
        filter, so healing does not depend on Pillow.
        """
        import numpy as np

        data = bytes(payload)
        if data[:3] == b"\xff\xd8\xff":
            try:
                from autoortho.aoimage import AoImage
            except ImportError:
                from aoimage import AoImage
            try:
                img = AoImage.load_from_memory(data)
            except Exception:
                img = None
            if img is None:
                return None
            try:
                if img.size != (256, 256):
                    return None
                data = img.tobytes()
            finally:
                img.close()
        if len(data) != 256 * 256 * 4:
            return None
        level = np.frombuffer(data, dtype=np.uint8).reshape(256, 256, 4)
        levels = []
        while level.shape[0] >= 4:
            levels.append(level.tobytes())
            half = level.shape[0] // 2
            level = (
                (
                    level.reshape(half, 2, half, 2, 4)
                    .astype(np.uint16)
                    .sum(axis=(1, 3))
                    + 2
                )
                // 4
            ).astype(np.uint8)
        return levels

    @staticmethod
    def _patched_row_ranges(tile, indices):
        """``(file_offset, length)`` of each mipmap-zero chunk row touched."""
        dds_ref = tile.dds
        rows_total = max(1, (dds_ref.height + 255) // 256)
        chunks_per_row = tile.chunks_per_row
        mm0 = dds_ref.mipmap_list[0]
        row_bytes = mm0.length // rows_total
        rows = sorted({idx // chunks_per_row for idx in indices})
        return [(mm0.startpos + row * row_bytes, row_bytes) for row in rows]

    def _rewrite_patched_manifests(self, meta, tile, patched_sources, read_row):
        """Record patched chunks in the mipmap-zero row manifests.

        Serving requires every row manifest to be exact, so without this a
        fully healed DDS would stay a cache miss forever. Checksums are
        recomputed from the patched bytes.
        """
        if not patched_sources:
            return
        try:
            tile_id = (
                f"{int(meta['tile_row'])}_{int(meta['tile_col'])}_"
                f"{meta['map']}_{int(meta['zl'])}"
            )
            manifests = manifests_from_dict(
                meta["mm0_manifest"], tile_id=tile_id
            )
            target_zoom = int(meta["mm0_manifest"]["target_zoom"])
        except (KeyError, TypeError, ValueError):
            return
        chunks_per_row = tile.chunks_per_row
        by_row = {}
        for idx, source in patched_sources.items():
            by_row.setdefault(idx // chunks_per_row, {})[
                idx % chunks_per_row
            ] = source
        ranges = dict(
            zip(
                sorted(by_row),
                self._patched_row_ranges(tile, patched_sources),
            )
        )
        for row, columns in by_row.items():
            old = manifests.get(row)
            if old is None:
                continue
            row_sources = bytearray(old.sources)
            for column, source in columns.items():
                if column < len(row_sources):
                    row_sources[column] = source
            start, length = ranges[row]
            manifests[row] = RowBuildManifest.create(
                tile_id=old.tile_id,
                target_zoom=old.target_zoom,
                mipmap=0,
                row_index=row,
                build_generation=old.build_generation,
                sources=row_sources,
                compressed_data=read_row(start, length),
            )
        meta["mm0_manifest"] = manifests_to_dict(
            manifests, target_zoom=target_zoom
        )

    @staticmethod
    def _chunk_coords(tile, idx: int, chunks_per_row: int):
        """Absolute max_zoom chunk coordinates of a mipmap-zero chunk index.

        ``tile.col``/``tile.row`` are in tile-name zoom units, which differ
        from max_zoom whenever the target zoom is capped or raised.
        """
        coords = getattr(tile, "_max_zoom_chunk_coords", None)
        if coords is not None:
            return coords(idx)
        return tile.col + idx % chunks_per_row, tile.row + idx // chunks_per_row

    @classmethod
    def _jpeg_exists_on_disk(cls, idx: int, tile, cache_dir: str,
                             chunks_per_row: int, max_zoom: int) -> bool:
        """Check whether a full-resolution JPEG exists on disk for a chunk index."""
        col, row = cls._chunk_coords(tile, idx, chunks_per_row)
        jpeg_path = os.path.join(
            cache_dir,
            f"{col}_{row}_{max_zoom}_{tile.maptype}.jpg")
        return chunk_store.chunk_path_exists(jpeg_path)

    def _try_heal_from_disk_cache(self, tile_id: str, max_zoom: int, tile) -> List[int]:
        """Check if healable chunk JPEGs exist on disk and dispatch healing.

        Missing chunks are checked first (all-or-nothing). Fallback chunks
        are checked individually (best-effort) so missing-chunk healing is
        never delayed by unavailable fallback JPEGs.

        Returns list of chunk indices that could NOT be healed from disk
        (candidates for network healing).
        """
        missing = getattr(tile, '_dds_missing_indices', [])
        fallback = getattr(tile, '_dds_fallback_indices', [])
        all_indices = list(missing) + list(fallback)
        if not all_indices:
            return []

        jpeg_cache_dir = getattr(tile, 'cache_dir', None)
        if not jpeg_cache_dir:
            return all_indices

        chunks_per_row = getattr(tile, 'chunks_per_row', 0)
        if not chunks_per_row:
            return all_indices

        healable = []

        # Missing chunks: best-effort (heal whatever JPEGs are available on disk).
        # Previously used all-or-nothing semantics which discarded ALL healable
        # chunks if even one JPEG was missing, causing green patches to persist
        # indefinitely even when most chunks could be healed.
        for idx in missing:
            if self._jpeg_exists_on_disk(idx, tile, jpeg_cache_dir, chunks_per_row, max_zoom):
                healable.append(idx)

        # Fallback chunks: best-effort (patch whichever have JPEGs on disk)
        for idx in fallback:
            if self._jpeg_exists_on_disk(idx, tile, jpeg_cache_dir, chunks_per_row, max_zoom):
                healable.append(idx)

        unhealable = [i for i in all_indices if i not in healable]

        if healable:
            log.debug(f"DDS cache: {len(healable)} healable JPEGs on disk for {tile_id}, "
                      f"dispatching cross-session healing")
            t = threading.Thread(
                target=self._heal_from_disk,
                args=(tile_id, max_zoom, tile, healable),
                daemon=True)
            t.start()

        return unhealable

    def _dispatch_healing_for_incomplete(self, tile_id: str, max_zoom: int, tile) -> None:
        """Start incomplete-DDS healing without delaying the cache miss path."""
        all_indices = list(getattr(tile, '_dds_missing_indices', []) or [])
        all_indices.extend(getattr(tile, '_dds_fallback_indices', []) or [])
        if not all_indices:
            return

        key = self._tile_key(tile_id, max_zoom)
        with self._lock:
            if key in self._network_healing_in_progress:
                return
            self._network_healing_in_progress.add(key)

        t = threading.Thread(
            target=self._heal_incomplete_async,
            args=(tile_id, max_zoom, tile),
            daemon=True,
            name=f"dds_heal_{tile_id}")
        t.start()

    def _heal_incomplete_async(self, tile_id: str, max_zoom: int, tile) -> None:
        """Background healing coordinator for strict cache misses."""
        network_dispatched = False
        try:
            unhealable = self._try_heal_from_disk_cache(tile_id, max_zoom, tile)
            if unhealable and self._network_heal_callback:
                log.debug(f"DDS cache: dispatching network healing for {tile_id} "
                          f"({len(unhealable)} chunks)")
                try:
                    self._network_heal_callback(tile, unhealable)
                    network_dispatched = True
                except Exception as e:
                    log.debug(f"DDS cache: network healing dispatch failed: {e}")
        finally:
            if not network_dispatched:
                key = self._tile_key(tile_id, max_zoom)
                with self._lock:
                    self._network_healing_in_progress.discard(key)

    def _heal_from_disk(self, tile_id: str, max_zoom: int, tile,
                        missing: List[int]) -> None:
        """Read missing JPEGs from disk cache and patch the DDS.

        Full patching logic implemented in Phase 3.
        """
        chunks_per_row = getattr(tile, 'chunks_per_row', 0)
        if not chunks_per_row:
            return
        chunk_jpegs = {}

        for idx in missing:
            col, row = self._chunk_coords(tile, idx, chunks_per_row)
            jpeg_path = os.path.join(
                tile.cache_dir,
                f"{col}_{row}_{max_zoom}_{tile.maptype}.jpg")
            data = chunk_store.read_chunk_path(jpeg_path)
            if not data:
                log.debug(f"Healing: JPEG missing for chunk {idx} of {tile_id}")
                return
            chunk_jpegs[idx] = data

        self.patch_missing_chunks(tile_id, max_zoom, tile, chunk_jpegs)

    def clear_network_healing(self, tile_id: str, max_zoom: int) -> None:
        """Remove a tile from the network healing in-progress set.

        Called by the healing thread in getortho.py when it finishes
        (success or failure) so the tile can be re-healed on next load.
        """
        key = self._tile_key(tile_id, max_zoom)
        with self._lock:
            self._network_healing_in_progress.discard(key)

    def _entry_gone_under_write(self, dds_path: str, ddm_path: str) -> bool:
        """After the texture's metadata was written under its lock: whether
        its file was deleted meanwhile, and then the entry is deleted whole.

        Eviction takes no texture lock (``evict_lru``): it deletes the .dds,
        then the .ddm and the row records. A writer that wrote the .ddm after
        that would leave metadata naming levels (or rows in the file) no file
        holds. Looked at after the write: a .dds still there is deleted before
        the .ddm, so the eviction deletes the metadata just written too. Not
        for a rows-only entry, which has no .dds."""
        if os.path.isfile(dds_path):
            return False
        self._delete_pair(dds_path, ddm_path)
        self._forget_direct_info(ddm_path)
        self._bump("dds_cache_entry_gone_under_write")
        return True

    def _delete_pair(self, dds_path: str, ddm_path: str, names=None) -> None:
        """Delete a DDS entry and its partial-row records, if any."""
        for path in (dds_path, ddm_path,
                     DynamicDDSCache._row_records_path(ddm_path)):
            try:
                if names is None or os.path.basename(path) in names:
                    cache_files.remove_texture(self._dds_root, path, listed=names is not None)
            except OSError:
                pass

    def _cleanup_jpegs_async(self, tile) -> None:
        """Schedule JPEG cleanup for a tile whose DDS is now complete."""
        if not self._cleanup_source_jpegs_after_store:
            return
        jpeg_cache_dir = getattr(tile, 'cache_dir', None)
        if not jpeg_cache_dir:
            return
        self._submit_maintenance(
            cleanup_source_jpegs,
            jpeg_cache_dir,
            tile.col,
            tile.row,
            tile.tilename_zoom,
            tile.max_zoom,
            getattr(tile, 'min_zoom', 12),
            getattr(tile, 'width', 1),
            getattr(tile, 'height', 1),
            tile.maptype,
            budget_manager=self._budget_manager,
        )

    def _evict_lru_async(self) -> None:
        """Schedule LRU eviction in a background thread."""
        # Evict down to 90% of budget (hysteresis)
        target = int(self._max_size * 0.9)
        excess = self._current_size - target
        if excess <= 0:
            return
        self._submit_maintenance(self.evict_lru, excess)
