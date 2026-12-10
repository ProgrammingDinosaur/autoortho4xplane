import os
import sys
import time
import threading
import types
import collections
import ctypes
from collections.abc import MutableMapping
from multiprocessing.managers import BaseManager
import psutil

try:
    from autoortho.diagnostics import profile_gauge
except ImportError:
    from diagnostics import profile_gauge

# Handle imports for both frozen (PyInstaller) and direct Python execution
try:
    from autoortho.aoconfig import CFG
except ImportError:
    from aoconfig import CFG
import logging
log = logging.getLogger(__name__)


STATS = {}
_local_lock = threading.RLock()
_local_stats = {}

_manager = None
_store = None
_REMOTE_UNAVAILABLE = object()

# A mount worker reaches the parent's store through a manager proxy, one
# connection per thread. One failed call (a thread's connection refused or
# reset while X-Plane starts loading and dozens of threads connect at once)
# used to switch the whole worker to local statistics for good: it then never
# saw the parent's flight state again (no position, no prefetch, no partial
# cache entries; flights of 2026-11-25). Now a failure costs that call and
# that thread's connection; the store counts as down only after failures
# with no success between them for a while, and is reconnected while down.
_REMOTE_DOWN_FAILURES = 3
_REMOTE_DOWN_SECONDS = 2.0
_RECONNECT_SECONDS = 10.0
_remote_failures = 0  # failed calls since the last success
_remote_first_failure = 0.0
_next_reconnect = 0.0


def _remote_from_env():
    return bool(os.getenv("AO_STATS_ADDR") and os.getenv("AO_STATS_AUTH"))


def _forget_thread_connection(store):
    """Drop the calling thread's connection of a manager proxy, so its next
    call connects again instead of reusing a broken one."""
    tls = getattr(store, "_tls", None)
    if tls is not None:
        try:
            del tls.connection
        except AttributeError:
            pass


def _active_store():
    """The shared store, reconnected (every _RECONNECT_SECONDS at most) while
    it is down. None without one."""
    global _store, _manager, _next_reconnect
    store = _store
    if store is not None or not _remote_from_env():
        return store
    now = time.monotonic()
    with _local_lock:
        if _store is not None:
            return _store
        if now < _next_reconnect:
            return None
        _next_reconnect = now + _RECONNECT_SECONDS
    try:
        manager, store = _connect_manager_from_env()
    except Exception as exc:
        log.debug(f"Shared stats reconnect failed: {type(exc).__name__}: {exc}")
        return None
    if store is None:
        return None
    with _local_lock:
        _manager, _store = manager, store
        STATS._remote = store
    log.warning("Shared stats connection restored")
    return store


def _remote_call(store, method, *args):
    """Telemetry must not kill filesystem/prefetch threads if its manager dies."""
    global _store, _manager, _remote_failures, _remote_first_failure, _next_reconnect
    if store is None:
        store = _active_store()
        if store is None:
            return _REMOTE_UNAVAILABLE
    try:
        result = getattr(store, method)(*args)
    except (EOFError, OSError) as exc:
        _forget_thread_connection(store)
        now = time.monotonic()
        with _local_lock:
            if _remote_failures == 0:
                _remote_first_failure = now
                log.debug(f"Shared stats call failed ({type(exc).__name__}: {exc}); retrying")
            _remote_failures += 1
            down = (
                _remote_failures >= _REMOTE_DOWN_FAILURES
                and now - _remote_first_failure >= _REMOTE_DOWN_SECONDS
            )
            if down and _store is store:
                _store = None
                _manager = None
                _next_reconnect = now + _RECONNECT_SECONDS
                log.warning(
                    "Shared stats connection lost (%s: %s); using local statistics "
                    "and reconnecting every %.0f s",
                    type(exc).__name__, exc, _RECONNECT_SECONDS,
                )
            if down and getattr(STATS, "_remote", None) is store:
                STATS._remote = None
        return _REMOTE_UNAVAILABLE
    if _remote_failures:
        with _local_lock:
            _remote_failures = 0
    return result


class _SharedConnectionStore:
    """A manager proxy whose calls all use one connection, one at a time.

    A ``BaseProxy`` opens a connection per thread. A mount worker's threads
    come and go, and every new one that read or wrote a statistic opened
    another connection to the same server port; on Windows the closed ones
    linger in TIME_WAIT, and connecting then failed with WinError 10048
    ("only one usage of each socket address"), every second at times during
    a flight on 2026-11-25. Statistics calls are small and few, so one
    connection behind a lock costs nothing that matters.
    """

    def __init__(self, proxy):
        self._proxy = proxy
        self._lock = threading.Lock()
        # Shared by every thread instead of thread-local: _callmethod
        # connects into it once and reuses it.
        self._tls = types.SimpleNamespace()
        proxy._tls = self._tls

    def _drop_connection(self):
        conn = getattr(self._tls, "connection", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            try:
                del self._tls.connection
            except AttributeError:
                pass

    def __getattr__(self, name):
        method = getattr(self._proxy, name)

        def call(*args):
            _count_rpc(name)
            with self._lock:
                try:
                    return method(*args)
                except (EOFError, OSError):
                    # A request without its reply leaves the stream out of
                    # step: the next call connects again.
                    self._drop_connection()
                    raise
        return call


# Calls this process made to the shared store, by method (``inc_many``, ``get``,
# ``set``, ...): the parent serves each one. Counted here and handed to the
# parent in the next batch StatsBatcher sends anyway, as
# ``stats_rpc_calls:<method>``, so counting costs no call of its own.
_rpc_calls = {}
_rpc_lock = threading.Lock()


def _count_rpc(method):
    try:
        with _rpc_lock:
            _rpc_calls[method] = _rpc_calls.get(method, 0) + 1
    except Exception:  # statistics only
        pass


def take_rpc_counts():
    """The calls counted since the last take, as ``stats_rpc_calls:<method>``."""
    global _rpc_calls
    with _rpc_lock:
        counts, _rpc_calls = _rpc_calls, {}
    return {f"stats_rpc_calls:{method}": n for method, n in counts.items()}


def _connect_manager_from_env():
    addr = os.getenv("AO_STATS_ADDR")
    auth = os.getenv("AO_STATS_AUTH")
    if not addr or not auth:
        return None, None
    host, port = addr.split(":")

    class _StatsManager(BaseManager):
        pass
    _StatsManager.register(
        'get_store',
        exposed=['inc', 'inc_many', 'set', 'get', 'delete', 'keys', 'snapshot']
    )
    m = _StatsManager(address=(host, int(port)), authkey=auth.encode('utf-8'))
    m.connect()
    return m, _SharedConnectionStore(m.get_store())


def bind_local_store(store):
    """
    In the parent process, bind the module to an already-created StatsStore
    instance (not a proxy). All helpers (get/set/inc) and STATS[...] will
    use this store from now on.
    """
    global _store
    _store = store
    # Keep imported STATS references valid across stop/start cycles.
    STATS._remote = store
    log.info("aostats: bound to shared StatsStore")


try:
    _manager, _store = _connect_manager_from_env()
except Exception as e:
    _manager, _store = None, None
    log.debug(f"aostats: manager connect failed: {e}")


class _StatsMapping(MutableMapping):
    """The shared store when there is one, else this process's statistics.

    A call the store cannot answer falls back to the local dict for that
    call only; _remote_call decides when the store is down and reconnects.
    """

    def __init__(self, remote_store=None):
        self._remote = remote_store

    def _remote_store(self):
        return self._remote if self._remote is not None else _active_store()

    def __getitem__(self, key):
        remote = self._remote_store()
        if remote is not None:
            val = _remote_call(remote, "get", key, None)
            if val is not _REMOTE_UNAVAILABLE:
                if val is None: raise KeyError(key)
                return val
        with _local_lock:
            return _local_stats[key]

    def __setitem__(self, key, value):
        remote = self._remote_store()
        if remote is not None:
            if _remote_call(remote, "set", key, value) is not _REMOTE_UNAVAILABLE:
                return
        with _local_lock:
            _local_stats[key] = value

    def __delitem__(self, key):
        remote = self._remote_store()
        if remote is not None:
            if _remote_call(remote, "delete", key) is not _REMOTE_UNAVAILABLE:
                return
        with _local_lock:
            del _local_stats[key]

    def __iter__(self):
        remote = self._remote_store()
        if remote is not None:
            # Remote has no native iter; snapshot for iteration
            snap = _remote_call(remote, "snapshot")
            if snap is not _REMOTE_UNAVAILABLE:
                return iter(snap)
        with _local_lock:
            return iter(dict(_local_stats).keys())

    def __len__(self):
        remote = self._remote_store()
        if remote is not None:
            keys = _remote_call(remote, "keys")
            if keys is not _REMOTE_UNAVAILABLE:
                return len(keys)
        with _local_lock:
            return len(_local_stats)

    # Provide dict-like helpers
    def get(self, key, default=None):
        remote = self._remote_store()
        if remote is not None:
            val = _remote_call(remote, "get", key, None)
            if val is not _REMOTE_UNAVAILABLE:
                return default if val is None else val
        with _local_lock:
            return _local_stats.get(key, default)

    def items(self):
        remote = self._remote_store()
        if remote is not None:
            snap = _remote_call(remote, "snapshot")
            if snap is not _REMOTE_UNAVAILABLE:
                return snap.items()
        with _local_lock:
            return dict(_local_stats).items()


STATS = _StatsMapping(_store)


def set_stat(stat, value):
    STATS[stat] = value


def get_stat(stat):
    return STATS.get(stat, 0)


def inc_stat(stat, amount=1):
    store = _active_store()
    if store:
        result = _remote_call(store, "inc", stat, amount)
        if result is not _REMOTE_UNAVAILABLE:
            return result
    with _local_lock:
        _local_stats[stat] = _local_stats.get(stat, 0) + amount
        return _local_stats[stat]


def inc_many(items: dict):
    """Batch increment for workers; falls back to local dict when no manager."""
    store = _active_store()
    if store and hasattr(store, "inc_many"):
        if _remote_call(store, "inc_many", items) is not _REMOTE_UNAVAILABLE:
            return
    with _local_lock:
        for k, v in items.items():
            _local_stats[k] = _local_stats.get(k, 0) + int(v)


def delete_stat(stat: str):
    """Delete a stat from the shared store or local fallback."""
    store = _active_store()
    if store:
        if _remote_call(store, "delete", stat) is not _REMOTE_UNAVAILABLE:
            return
    with _local_lock:
        _local_stats.pop(stat, None)


# ---------------------------------------------------------------------------
# macOS phys_footprint via task_info (cached lib handle, zero-cost on other OS)
# ---------------------------------------------------------------------------
_macos_lib = None
_macos_phys_footprint_ok = None  # None = untested, True/False = cached result


_win_memory_info = None


def _get_windows_private_working_set():
    """Return the current process's private working set in bytes (Windows only).

    This is the same figure as psutil's USS, read in microseconds from
    ``GetProcessMemoryInfo`` (``PROCESS_MEMORY_COUNTERS_EX2``, Windows 10 1809
    and later) instead of walking the whole working set, which takes several
    milliseconds per call for a process of a few GB. Returns 0 when unavailable.
    """
    global _win_memory_info
    if sys.platform != 'win32':
        return 0
    try:
        if _win_memory_info is None:
            from ctypes import wintypes

            class _Counters(ctypes.Structure):
                _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD)] + [
                    (name, ctypes.c_size_t) for name in (
                        'PeakWorkingSetSize', 'WorkingSetSize',
                        'QuotaPeakPagedPoolUsage', 'QuotaPagedPoolUsage',
                        'QuotaPeakNonPagedPoolUsage', 'QuotaNonPagedPoolUsage',
                        'PagefileUsage', 'PeakPagefileUsage', 'PrivateUsage',
                        'PrivateWorkingSetSize', 'SharedCommitUsage',
                    )
                ]

            kernel32 = ctypes.WinDLL('kernel32')
            psapi = ctypes.WinDLL('psapi')
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            _win_memory_info = (_Counters, kernel32.GetCurrentProcess, psapi.GetProcessMemoryInfo)
        counters_type, current_process, get_memory_info = _win_memory_info
        counters = counters_type()
        counters.cb = ctypes.sizeof(counters)
        if not get_memory_info(current_process(), ctypes.byref(counters), counters.cb):
            return 0
        return int(counters.PrivateWorkingSetSize)
    except Exception:
        return 0


# A thread count on Windows lists every process on the system (about 1.5 ms), so
# the published count is refreshed at most this often.
_THREAD_COUNT_SECONDS = 10.0
_thread_count = (0.0, 0)


def _cached_thread_count(proc):
    global _thread_count
    taken, count = _thread_count
    now = time.monotonic()
    if not taken or now - taken >= _THREAD_COUNT_SECONDS:
        count = proc.num_threads()
        _thread_count = (now, count)
    return count


def _get_macos_phys_footprint():
    """Return the current process physical footprint in bytes (macOS only).

    Uses ``task_info(TASK_VM_INFO)`` to read ``phys_footprint``, which
    includes resident + compressed + swapped pages and matches Activity
    Monitor's "Memory" column.  Returns 0 on non-macOS or on any failure.
    """
    global _macos_lib, _macos_phys_footprint_ok

    if sys.platform != 'darwin':
        return 0
    if _macos_phys_footprint_ok is False:
        return 0

    try:
        if _macos_lib is None:
            _macos_lib = ctypes.CDLL("libSystem.B.dylib")
            _macos_lib.mach_task_self.restype = ctypes.c_uint32
            _macos_lib.mach_task_self.argtypes = []
            _macos_lib.task_info.argtypes = [
                ctypes.c_uint32,                       # task
                ctypes.c_int,                          # flavor
                ctypes.c_void_p,                       # task_info_out
                ctypes.POINTER(ctypes.c_uint32),       # count in/out
            ]
            _macos_lib.task_info.restype = ctypes.c_int

        # task_vm_info_data_t layout through phys_footprint (XNU REV1).
        # 20 fields, 152 bytes total.  The three purgeable_volatile fields
        # (pmap / resident / virtual) must all be present so that
        # phys_footprint lands at its correct offset (byte 144).
        class _TaskVMInfo(ctypes.Structure):
            _fields_ = [
                ("virtual_size",                  ctypes.c_uint64),   # 0
                ("region_count",                  ctypes.c_int32),    # 8
                ("page_size",                     ctypes.c_int32),    # 12
                ("resident_size",                 ctypes.c_uint64),   # 16
                ("resident_size_peak",            ctypes.c_uint64),   # 24
                ("device",                        ctypes.c_uint64),   # 32
                ("device_peak",                   ctypes.c_uint64),   # 40
                ("internal",                      ctypes.c_uint64),   # 48
                ("internal_peak",                 ctypes.c_uint64),   # 56
                ("external",                      ctypes.c_uint64),   # 64
                ("external_peak",                 ctypes.c_uint64),   # 72
                ("reusable",                      ctypes.c_uint64),   # 80
                ("reusable_peak",                 ctypes.c_uint64),   # 88
                ("purgeable_volatile_pmap",       ctypes.c_uint64),   # 96
                ("purgeable_volatile_resident",   ctypes.c_uint64),   # 104
                ("purgeable_volatile_virtual",    ctypes.c_uint64),   # 112
                ("compressed",                    ctypes.c_uint64),   # 120
                ("compressed_peak",               ctypes.c_uint64),   # 128
                ("compressed_lifetime",           ctypes.c_uint64),   # 136
                ("phys_footprint",                ctypes.c_uint64),   # 144
            ]

        TASK_VM_INFO = 22
        buf = _TaskVMInfo()
        # count is in units of natural_t (4 bytes on arm64/x86_64)
        count = ctypes.c_uint32(ctypes.sizeof(_TaskVMInfo) // 4)
        kr = _macos_lib.task_info(
            _macos_lib.mach_task_self(),
            TASK_VM_INFO,
            ctypes.byref(buf),
            ctypes.byref(count),
        )
        if kr != 0:
            return 0

        _macos_phys_footprint_ok = True
        return int(buf.phys_footprint)

    except Exception:
        _macos_phys_footprint_ok = False
        return 0


def update_process_memory_stat():
    """Update this process's memory and heartbeat in the shared stats store.

    On macOS, Activity Monitor shows ``phys_footprint`` which includes
    compressed and swapped pages.  ``psutil`` only exposes RSS/USS which the
    kernel can silently compress, leading to massive under-reporting.

    Priority order for the memory metric:
      1. ``phys_footprint`` via ctypes (macOS only -- matches Activity Monitor)
      2. VmRSS + VmSwap from ``/proc/<pid>/status`` (Linux)
      3. Private working set via ``GetProcessMemoryInfo`` (Windows -- equal to USS)
      4. ``psutil.memory_full_info().uss`` (cross-platform best-effort)
      5. ``psutil.memory_info().rss`` (universal fallback)

    Returns:
        int: memory value in bytes that was published, or 0 on error.

    Writes keys:
      - proc_mem_effective_bytes:<pid> = best available memory metric in bytes
      - proc_alive_ts:<pid>     = unix timestamp of last heartbeat
      - proc_mem_mb:<pid>       = human-readable MB value for debugging
      - proc_threads:<pid>      = thread count (diagnostic)
    """
    try:
        pid = os.getpid()
        proc = psutil.Process(pid)
        now_ts = int(time.time())

        # --- choose the best available memory metric ---
        mem_bytes = 0

        # 1) macOS phys_footprint (includes compressed/swapped pages)
        if sys.platform == 'darwin':
            mem_bytes = _get_macos_phys_footprint()

        # 2) Linux: VmRSS + VmSwap. Swap MUST be counted — otherwise once the
        #    kernel swaps out cold pages, the reported memory drops and the
        #    eviction loop (which consumes this aggregate via cur_mem_mb) stops
        #    firing while the real footprint balloons into swap. /proc status
        #    is a fast fixed-size read, unlike smaps-based USS.
        if mem_bytes <= 0 and sys.platform == 'linux':
            try:
                rss = 0
                swap = 0
                with open(f"/proc/{pid}/status", "rb") as fh:
                    for line in fh:
                        if line.startswith(b"VmRSS:"):
                            rss = int(line.split()[1]) * 1024
                        elif line.startswith(b"VmSwap:"):
                            swap = int(line.split()[1]) * 1024
                            break
                if rss:
                    mem_bytes = rss + swap
            except Exception:
                pass

        # 3) Windows: the private working set, i.e. USS without the
        #    working-set walk that memory_full_info() does.
        if mem_bytes <= 0 and sys.platform == 'win32':
            mem_bytes = _get_windows_private_working_set()

        # 4) USS via psutil (unique set size, excludes shared libs)
        if mem_bytes <= 0:
            try:
                full_info = proc.memory_full_info()
                if hasattr(full_info, 'uss') and full_info.uss > 0:
                    mem_bytes = full_info.uss
            except (AttributeError, psutil.AccessDenied,
                    NotImplementedError, psutil.NoSuchProcess):
                pass

        # 5) RSS fallback
        if mem_bytes <= 0:
            mem_bytes = proc.memory_info().rss

        set_stat(f"proc_mem_effective_bytes:{pid}", int(mem_bytes))
        set_stat(f"proc_alive_ts:{pid}", now_ts)
        set_stat(f"proc_mem_mb:{pid}", int(mem_bytes // (1024 * 1024)))
        threads = _cached_thread_count(proc)
        set_stat(f"proc_threads:{pid}", threads)
        profile_gauge("process.memory_bytes", mem_bytes)
        profile_gauge("process.threads", threads)

        return int(mem_bytes)

    except Exception as _err:
        log.debug(f"update_process_memory_stat: {_err}")
        return 0


def clear_process_memory_stat():
    """Remove this process's memory/heartbeat keys from the stats store."""
    pid = os.getpid()
    delete_stat(f"proc_mem_effective_bytes:{pid}")
    # Remove legacy keys left by earlier builds.
    delete_stat(f"proc_mem_rss_bytes:{pid}")
    delete_stat(f"proc_alive_ts:{pid}")
    delete_stat(f"proc_mem_mb:{pid}")
    delete_stat(f"proc_threads:{pid}")


def update_decode_pool_stats():
    """
    Publish decode pool statistics to the stats store.
    
    This is called periodically from stats loops to track native
    JPEG decode buffer pool usage, which is critical for diagnosing
    memory issues.
    
    Published stats:
    - decode_pool_fixed: Number of fixed pool buffers
    - decode_pool_available: Available fixed buffers
    - decode_pool_acquired: Buffers currently in use from fixed pool
    - decode_pool_overflow: Overflow buffers allocated via malloc
    - decode_pool_overflow_mb: Overflow memory in MB
    - decode_pool_limit_mb: Memory limit in MB
    """
    try:
        # Import here to avoid circular imports
        try:
            from autoortho.aopipeline import AoDDS
        except ImportError:
            from aopipeline import AoDDS
        
        stats = AoDDS.get_decode_pool_stats()
        if stats:
            overflow_mb = stats['overflow_bytes'] // (1024 * 1024)
            set_stat('decode_pool_overflow', stats['overflow_count'])
            set_stat('decode_pool_overflow_mb', overflow_mb)
            for name in (
                'fixed_count',
                'available',
                'acquired',
                'overflow_count',
                'overflow_bytes',
                'memory_limit',
                'over_limit_total',
            ):
                if name in stats:
                    profile_gauge(f"decode_pool.{name}", stats[name])
            if stats['overflow_count'] > 0:
                log.debug(f"Decode pool overflow: {stats['overflow_count']} "
                          f"buffers, {overflow_mb} MB")
        return stats
    except Exception as e:
        # Best-effort; ignore failures
        log.debug(f"update_decode_pool_stats: {e}")
        return None


class AOStats(object):
    def __init__(self):
        self.running = False
        self._t = threading.Thread(daemon=True, target=self.show)

    def start(self):
        self.running = True
        self._t.start()

    def stop(self):
        self.running = False
        self._t.join()

    def show(self):
        while self.running:
            time.sleep(10)
            try:
                snap = _store.snapshot() if _store else dict(STATS.items())
                log.info(f"STATS: {filter_stats_snapshot(snap)}")
                        
            except Exception as e:
                log.debug(f"aostats.show error: {e}")


def filter_stats_snapshot(snap: dict) -> dict:
    """Filter noisy internal keys from a stats snapshot before logging."""
    def _is_internal(k):
        return (
            isinstance(k, str)
            and (
                k.startswith('proc_mem_effective_bytes')
                or k.startswith('proc_mem_rss_bytes')
                or k.startswith('proc_alive_ts')
                or k.startswith('proc_threads')
                or k.startswith('last_tile_access_ts')
                or k.startswith('mm_count:')
                or k.startswith('mm_time_total_ms:')
                or k.startswith('partial_mm_count:')
                or k.startswith('partial_mm_time_total_ms:')
                or k.startswith('lock:')
            )
        ) or k in ('proc_count', 'cur_mem_mb_ts')

    filtered = {}
    active_tile_counts = {}
    for k, v in snap.items():
        if isinstance(k, str) and k.startswith('active_tiles_'):
            pid = k.split('_', 2)[2]
            try:
                active_tile_counts[pid] = len(v) if isinstance(v, dict) else 0
            except Exception:
                active_tile_counts[pid] = 0
            continue
        if _is_internal(k):
            continue
        filtered[k] = v

    for pid, count in active_tile_counts.items():
        filtered[f'active_tiles_count:{pid}'] = count

    return filtered


class StatTracker(object):

    def __init__(self, start=None, end=None, default=-1, maxlen=None):
        self.fetch_times = {}
        self.averages = {}
        self.counts = {}
        self.maxlen = 25

        if maxlen:
            self.maxlen = maxlen

        if start is not None and end is not None:
            if end < start:
                inc = -1
            else:
                inc = 1

            for i in range(start, end, inc):
                self.averages[i] = default
                self.counts[i] = default

    def set(self, key, value):
        self.counts[key] = self.counts.get(key, 0) + 1
        self.fetch_times.setdefault(key, collections.deque(maxlen=self.maxlen)).append(value)
        self.averages[key] = round(sum(self.fetch_times.get(key))/len(self.fetch_times.get(key)), 3)


class StatsStore:
    def __init__(self):
        self._lock = threading.RLock()
        self._data = {}  # dict[str, any]

    # Atomic increment
    def inc(self, key, amount=1):
        with self._lock:
            self._data[key] = self._data.get(key, 0) + amount
            return self._data[key]

    def inc_many(self, items):
        # items: dict[str, int]
        with self._lock:
            for k, a in items.items():
                self._data[k] = self._data.get(k, 0) + a

    def set(self, key, value):
        with self._lock:
            self._data[key] = value

    def get(self, key, default=0):
        with self._lock:
            return self._data.get(key, default)

    def delete(self, key):
        with self._lock:
            self._data.pop(key, None)

    def keys(self):
        with self._lock:
            return list(self._data.keys())

    def snapshot(self):
        with self._lock:
            return dict(self._data)


class StatsBatcher:
    def __init__(self, flush_interval=1.0, max_items=200):
        self._buf = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._flush_interval = flush_interval
        self._max_items = max_items
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def add(self, key: str, amount: int = 1):
        with self._lock:
            self._buf[key] = self._buf.get(key, 0) + int(amount)
            if len(self._buf) >= self._max_items:
                self._flush_unlocked()

    def add_many(self, items: dict):
        with self._lock:
            for k, v in items.items():
                self._buf[k] = self._buf.get(k, 0) + int(v)
            if len(self._buf) >= self._max_items:
                self._flush_unlocked()

    def flush(self):
        with self._lock:
            self._flush_unlocked()

    def stop(self):
        # Flush BEFORE setting stop flag, otherwise _flush_unlocked() will
        # detect the stop flag and discard the buffer instead of flushing
        self.flush()
        self._stop.set()
        if self._t is not threading.current_thread():
            self._t.join(timeout=1.0)

    def _flush_unlocked(self):
        if not self._buf:
            return
        # If stopping, don't bother flushing - manager may already be gone
        if self._stop.is_set():
            self._buf = {}
            return
        payload, self._buf = self._buf, {}
        try:
            for key, n in take_rpc_counts().items():
                payload[key] = payload.get(key, 0) + n
        except Exception:  # statistics only
            pass
        try:
            inc_many(payload)
        except (ConnectionResetError, BrokenPipeError, EOFError, OSError):
            # Manager already shut down - discard stats silently
            pass
        except Exception:
            # As a safety net, fall back to single increments.
            # But check if we're stopping to avoid cascade errors
            if self._stop.is_set():
                return
            for k, v in payload.items():
                try:
                    inc_stat(k, v)
                except (ConnectionResetError, BrokenPipeError, EOFError, OSError):
                    # Manager shut down mid-fallback - stop trying
                    break

    def _loop(self):
        while not self._stop.wait(self._flush_interval):
            try:
                self.flush()
            except (ConnectionResetError, BrokenPipeError, EOFError, OSError):
                # Manager shut down - exit loop silently
                break
