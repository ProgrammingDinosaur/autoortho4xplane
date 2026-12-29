"""
disk_budget_manager.py - Unified disk space management for AutoOrtho

Provides centralized disk accounting and eviction across cache types:
- DDS cache (.dds + .ddm + .ddm.rows) - compiled textures
- JPEGs (.jpg) - source tile images

Budget enforcement is soft: writes are never blocked. Instead, when a
category exceeds its allocation, background eviction reclaims space by
deleting the least-recently-accessed entries.
"""

import logging
import os
import threading
import time
from typing import Optional

from .disk_usage import allocated_size

log = logging.getLogger(__name__)


def _count_jpeg_eviction(freed: int) -> None:
    """STATS ``jpeg_evictions`` and ``jpeg_evicted_bytes`` (OrthoStreamXP gap
    plan: images evicted by the budget, beside those a saved texture used).
    Through the DDS cache's counter, which getortho batches; never raises."""
    if not freed:
        return
    try:
        from .dynamic_dds_cache import DynamicDDSCache
        DynamicDDSCache._bump("jpeg_evictions")
        DynamicDDSCache._bump("jpeg_evicted_bytes", int(freed))
    except Exception:
        pass


def _iter_file_entries(root: str, skip_dirs_containing: Optional[str] = None):
    """Yield an ``os.DirEntry`` for every file under ``root``.

    Used in place of ``os.walk`` plus a stat per file: on Windows a
    ``DirEntry`` already carries the size and time from the directory
    listing, so reading them costs no further system call.

    Linked directories are not entered, junctions included. ``os.walk``
    follows a junction, so a scan counted, and an eviction deleted, files
    outside the cache folder through one. A directory whose path contains
    ``skip_dirs_containing`` is skipped with everything below it.
    Directories that cannot be read are skipped.
    """
    stack = [root]
    while stack:
        dirpath = stack.pop()
        if skip_dirs_containing is not None and skip_dirs_containing in dirpath:
            continue
        try:
            listing = os.scandir(dirpath)
        except OSError:
            continue
        with listing:
            while True:
                try:
                    entry = next(listing)
                except StopIteration:
                    break
                except OSError:
                    break
                try:
                    is_dir = entry.is_dir()
                except OSError:
                    is_dir = False
                if not is_dir:
                    yield entry
                    continue
                try:
                    linked = entry.is_symlink() or entry.is_junction()
                except OSError:
                    linked = True  # cannot tell: stay out of it
                # A saved model has its own catalog and writer lease. Never
                # walk that namespace for a legacy JPEG scan or eviction.
                if not linked and not (dirpath == root and entry.name.casefold() == "photogrammetry"):
                    stack.append(entry.path)


class DiskUsageReport:
    """Snapshot of disk usage across all cache categories."""
    __slots__ = ("dds_bytes", "jpeg_bytes",
                 "total_bytes", "budget_bytes", "scan_time_ms")

    def __init__(self):
        self.dds_bytes = 0
        self.jpeg_bytes = 0
        self.total_bytes = 0
        self.budget_bytes = 0
        self.scan_time_ms = 0.0

    def __repr__(self):
        return (f"DiskUsage(dds={self.dds_bytes/(1024**2):.0f}MB, "
                f"jpeg={self.jpeg_bytes/(1024**2):.0f}MB, "
                f"total={self.total_bytes/(1024**2):.0f}MB / "
                f"{self.budget_bytes/(1024**2):.0f}MB)")


class DiskBudgetManager:
    """
    Unified disk space management for AutoOrtho caches.
    
    Tracks disk usage across DDS cache and JPEG files.
    Enforces per-category budgets through LRU eviction.
    
    Budget allocation (configurable, % of ``total_budget_mb``):
    - DDS cache: 80% (primary persistent storage)
    - JPEGs: 20% (source images retained until DDS is complete)
    
    Thread Safety:
        All public methods are thread-safe. Eviction runs in background
        threads to avoid blocking callers.
    """

    def __init__(self, cache_dir: str, total_budget_mb: int,
                 dds_budget_pct: int = 80,
                 jpeg_budget_pct: Optional[int] = None,
                 dds_cache=None):
        """
        Args:
            cache_dir: Base cache directory.
            total_budget_mb: Total disk budget in MB across all categories.
            dds_budget_pct: Percentage allocated to DDS cache (10-90).
            jpeg_budget_pct: Deprecated compatibility value. DDS allocation is
                authoritative and JPEGs receive the remaining percentage.
            dds_cache: Optional DynamicDDSCache instance for DDS eviction.
        """
        self._cache_dir = cache_dir
        self._total_budget = total_budget_mb * 1024 * 1024  # bytes

        # dds_budget_pct is a literal percentage of the total cache. Older
        # versions normalized it against a fixed 20% JPEG weight, so 40 meant
        # 66.7% DDS rather than the documented 40%.
        dds_budget_pct = max(10, min(90, dds_budget_pct))
        expected_jpeg_pct = 100 - dds_budget_pct
        if (
            jpeg_budget_pct is not None
            and int(jpeg_budget_pct) != expected_jpeg_pct
        ):
            log.warning(
                "Ignoring jpeg_budget_pct=%s; dds_budget_pct=%s is an "
                "absolute percentage and JPEGs receive the remaining %s%%",
                jpeg_budget_pct,
                dds_budget_pct,
                expected_jpeg_pct,
            )
        # The caller already reserved the persistent 3D share once.
        self._dds_budget = int(self._total_budget * dds_budget_pct // 100)
        self._jpeg_budget = self._total_budget - self._dds_budget

        # Current usage tracking (updated by scan and accounting calls)
        self._dds_usage = 0
        self._jpeg_usage = 0

        self._dds_cache = dds_cache  # Reference to DynamicDDSCache for eviction
        # Predicate on a JPEG file name: True for files kept for good (the
        # low-zoom base). They are neither counted nor evicted.
        self.protect_jpeg = None

        self._lock = threading.Lock()
        self._scan_complete = threading.Event()
        self._last_scan_time = 0.0
        self._eviction_in_progress = False

        log.info(f"DiskBudgetManager initialized: total={total_budget_mb}MB "
                 f"(DDS={self._dds_budget/(1024**2):.0f}MB, "
                 f"JPEGs={self._jpeg_budget/(1024**2):.0f}MB)")

    # ------------------------------------------------------------------
    # Accounting (called after writes)
    # ------------------------------------------------------------------

    def account_dds(self, size_bytes: int) -> None:
        """Account for a DDS cache write.
        
        Args:
            size_bytes: Size of the DDS file written (positive for add,
                        negative for removal).
        """
        with self._lock:
            self._dds_usage += size_bytes
            self._dds_usage = max(0, self._dds_usage)

        if self._dds_usage > self._dds_budget:
            self._schedule_eviction("dds")

    def account_jpeg(self, size_bytes: int) -> None:
        """Account for a JPEG cache write or deletion."""
        with self._lock:
            self._jpeg_usage += size_bytes
            self._jpeg_usage = max(0, self._jpeg_usage)
        if self._jpeg_usage > self._jpeg_budget:
            self._schedule_eviction("jpeg")

    # ------------------------------------------------------------------
    # Eviction
    # ------------------------------------------------------------------

    def check_and_evict(self) -> None:
        """
        Check all categories and evict if over budget.
        
        Called periodically (e.g., from TileCacher.clean loop) and
        after accounting calls when a budget is exceeded.
        """
        # DDS eviction
        if self._dds_usage > self._dds_budget and self._dds_cache is not None:
            excess = self._dds_usage - int(self._dds_budget * 0.9)
            if excess > 0:
                freed = self._dds_cache.evict_lru(excess)
                if freed == 0:
                    log.warning(
                        "DDS cache is over budget but no tracked entries "
                        "were available for eviction"
                    )

        if self._jpeg_usage > self._jpeg_budget:
            excess = self._jpeg_usage - int(self._jpeg_budget * 0.9)
            if excess > 0:
                freed = self._evict_oldest_jpegs(excess)
                with self._lock:
                    self._jpeg_usage = max(0, self._jpeg_usage - freed)

    def _schedule_eviction(self, category: str) -> None:
        """Schedule a background eviction check for the given category."""
        with self._lock:
            if self._eviction_in_progress:
                return
            self._eviction_in_progress = True

        def _run():
            try:
                self.check_and_evict()
            finally:
                with self._lock:
                    self._eviction_in_progress = False

        t = threading.Thread(target=_run, daemon=True, name=f"disk_evict_{category}")
        t.start()

    # ------------------------------------------------------------------
    # Disk scanning
    # ------------------------------------------------------------------

    def scan_disk_usage(self) -> DiskUsageReport:
        """
        Scan the cache directory tree and compute actual disk usage.
        
        This is I/O intensive and should be called from a background thread.
        
        Returns:
            DiskUsageReport with per-category byte counts.
        """
        report = DiskUsageReport()
        report.budget_bytes = self._total_budget
        start = time.monotonic()

        try:
            # Include compiled DDS data, metadata, and partial-row sidecars.
            dds_dir = os.path.join(self._cache_dir, "dds_cache")
            if os.path.isdir(dds_dir):
                report.dds_bytes = self._scan_dir_size(
                    dds_dir,
                    (".dds", ".ddm", ".ddm.rows"),
                )

            # Scan JPEG files
            report.jpeg_bytes = self._scan_jpegs_size()

        except Exception as e:
            log.warning(f"Disk usage scan error: {e}")

        report.total_bytes = report.dds_bytes + report.jpeg_bytes
        report.scan_time_ms = (time.monotonic() - start) * 1000

        # Update tracked usage
        with self._lock:
            self._dds_usage = report.dds_bytes
            self._jpeg_usage = report.jpeg_bytes
            self._last_scan_time = time.time()

        self._scan_complete.set()

        log.info(f"Disk scan complete in {report.scan_time_ms:.0f}ms: {report}")
        return report

    def initial_scan(self) -> None:
        """
        Run initial disk scan and cleanup. Intended for background thread at startup.
        
        Performs:
        1. Full disk usage scan
        2. Budget enforcement (eviction if needed)
        """
        try:
            self.scan_disk_usage()
            self.check_and_evict()
        except Exception as e:
            log.warning(f"Initial disk scan error: {e}")
        finally:
            self._scan_complete.set()

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def usage_report(self) -> dict:
        """Return current usage statistics."""
        with self._lock:
            return {
                "dds_usage_mb": self._dds_usage / (1024 ** 2),
                "dds_budget_mb": self._dds_budget / (1024 ** 2),
                "jpeg_usage_mb": self._jpeg_usage / (1024 ** 2),
                "jpeg_budget_mb": self._jpeg_budget / (1024 ** 2),
                "total_usage_mb": (self._dds_usage + self._jpeg_usage) / (1024 ** 2),
                "total_budget_mb": self._total_budget / (1024 ** 2),
                "last_scan": self._last_scan_time,
            }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _scan_dir_size(root: str, extensions) -> int:
        """Disk space used by the files under ``root`` with these extensions.

        What is allocated, not the files' sizes, so a sparse partial texture
        counts as what was written to it (see disk_usage.py). The same
        measure as ``DynamicDDSCache._entry_disk_size``: the two counts of
        the DDS cache must agree.
        """
        if isinstance(extensions, str):
            extensions = (extensions,)
        else:
            extensions = tuple(extensions)
        total = 0
        try:
            for entry in _iter_file_entries(root):
                if entry.name.endswith(extensions):
                    try:
                        total += allocated_size(entry.path, entry.stat())
                    except OSError:
                        pass
        except OSError:
            pass
        return total

    def _chunk_store(self):
        try:
            try:
                from autoortho import chunk_store
            except ImportError:
                import chunk_store
        except ImportError:
            return None
        return chunk_store.store_for(self._cache_dir)

    def _protect_chunk(self, col: int, row: int, zoom: int, maptype: str) -> bool:
        if self.protect_jpeg is None:
            return False
        return bool(self.protect_jpeg(f"{col}_{row}_{zoom}_{maptype}.jpg"))

    def _scan_jpegs_size(self) -> int:
        """Size of the imagery chunks the JPEG budget counts.

        With the packed chunk store, its exact total of rows not kept (an
        O(1) read), plus files of the old layout while they remain.
        """
        store = self._chunk_store()
        if store is not None:
            total = store.evictable_bytes()
            if store.legacy_pending():
                total += self._scan_jpeg_files_size()
            return total
        return self._scan_jpeg_files_size()

    def _scan_jpeg_files_size(self) -> int:
        """Estimate total size of JPEG files in the cache."""
        total = 0
        try:
            for entry in _iter_file_entries(self._cache_dir, "dds_cache"):
                fname = entry.name
                if fname.endswith((".jpg", ".jpeg")):
                    if self.protect_jpeg is not None and self.protect_jpeg(fname):
                        continue
                    try:
                        total += entry.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return total

    def _evict_oldest_jpegs(self, bytes_to_free: int) -> int:
        store = self._chunk_store()
        if store is None:
            freed = self._evict_oldest_jpeg_files(bytes_to_free)
            _count_jpeg_eviction(freed)
            return freed
        freed = 0
        if store.legacy_pending():
            # Old files first: they are the oldest imagery there is.
            freed += self._evict_oldest_jpeg_files(bytes_to_free)
        if freed < bytes_to_free:
            freed += store.evict_oldest(
                bytes_to_free - freed,
                protect=self._protect_chunk if self.protect_jpeg is not None else None,
            )
        _count_jpeg_eviction(freed)
        return freed

    def _evict_oldest_jpeg_files(self, bytes_to_free: int) -> int:
        candidates = []
        try:
            for entry in _iter_file_entries(self._cache_dir, "dds_cache"):
                filename = entry.name
                if not filename.lower().endswith((".jpg", ".jpeg")):
                    continue
                if self.protect_jpeg is not None and self.protect_jpeg(filename):
                    continue
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                candidates.append((stat.st_mtime, entry.path, stat.st_size))
        except OSError as exc:
            log.warning("JPEG cache eviction scan failed: %s", exc)
            return 0

        freed = 0
        for _mtime, path, size in sorted(candidates):
            if freed >= bytes_to_free:
                break
            try:
                os.remove(path)
                freed += size
            except OSError:
                continue
        return freed

    @staticmethod
    def _safe_remove(path: str) -> None:
        """Remove a file, ignoring errors."""
        try:
            os.remove(path)
        except OSError:
            pass
