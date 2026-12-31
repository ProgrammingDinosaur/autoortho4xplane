"""ctypes wrapper of aofast.c: native reads of textures served from disk.

Hybrid read path plan (docs/developer/hybrid-read-path-plan.md), stage S2.
The C code is part of the aopipeline library. A library built before it was
added has no ``aofast_*`` symbols: :func:`load` then returns None and the
mount reads through Python as before.

Typical use, in the mount (see autoortho_fuse.py):

* :meth:`NativeReads.install` swaps the ``read`` callback of a mount's
  ``fuse_operations`` for this mount's native entry point, keeping the
  Python callback it replaced for every read the C code does not answer.
* ``open`` registers a complete texture (:meth:`register`) and gives FUSE the
  tagged handle it returns.
* ``release`` unregisters it, which waits for reads in flight.
* Once a second :meth:`drain` hands over the wanted-level samples the C code
  gathered, for the paging model.

The native open (ready share plan, step 1c; aofast 1.3.0) adds the mount's
``getattr``, ``open`` and ``release`` (:meth:`NativeReads.install_opens`), the
table of ready paths they answer from (:meth:`ready_put`) and the notes of what
they answered (:meth:`notes`). The Python half is ``native_open.py``.
"""
import ctypes
import logging
import os
import sys
import threading
from ctypes import (
    POINTER, Structure, c_char_p, c_int, c_int32, c_int64, c_size_t, c_uint16,
    c_uint32, c_uint64, c_void_p, c_wchar_p,
)
from typing import NamedTuple

log = logging.getLogger(__name__)

TAG = 1 << 62
SLOTS = 4096
MAX_LEVELS = 24
MAX_ROWS = 64
MOUNTS = 32
TABLES = 32
STAT_MAX = 256  # AOFAST_STAT_MAX
FOLDERS = 512  # AOFAST_FOLDERS, per mount
ENV_LIB = "AO_TEST_AOFAST_LIB"


class Sample(Structure):
    _fields_ = [
        ("slot", c_int32),
        ("generation", c_uint32),
        ("level", c_int32),
        ("count", c_int32),
    ]


class Stats(Structure):
    _fields_ = [
        ("reads", c_int64),
        ("bytes", c_int64),
        ("deferred", c_int64),
        ("deferred_rows", c_int64),
        ("deferred_io", c_int64),
        ("deferred_closed", c_int64),
        ("past_end", c_int64),
        ("active_slots", c_int64),
        ("deferred_level", c_int64),
    ]


class _Piece(Structure):
    _fields_ = [("data", c_char_p), ("size", c_size_t)]


class _RecentStats(Structure):
    _fields_ = [(k, c_int64) for k in (
        "puts", "served", "checked", "mismatches", "evictions", "resident", "peak"
    )]


def _handle(file):
    if sys.platform == "win32":
        import msvcrt
        return msvcrt.get_osfhandle(file.fileno())
    return file.fileno()


class Note(Structure):
    """Something the native open answered (``aofast_note``)."""

    _fields_ = [
        ("kind", c_int32),
        ("mount", c_int32),
        ("row_id", c_uint32),
        ("flags", c_int32),
        ("handle", c_uint64),
        ("tid", c_int64),
        ("end_ns", c_int64),
        ("took_ns", c_int64),
    ]


NOTE_OPEN, NOTE_RELEASE, NOTE_UNREAD, NOTE_GETATTR = 1, 2, 3, 4
ENTRY_GETATTR, ENTRY_FGETATTR, ENTRY_OPEN, ENTRY_RELEASE = 0, 1, 2, 3


class OpenStats(Structure):
    _fields_ = [
        ("getattrs", c_int64),
        ("opens", c_int64),
        ("opens_unread", c_int64),
        ("late_opens", c_int64),
        ("releases_queued", c_int64),
        ("notes_dropped", c_int64),
        ("rows", c_int64),
        ("puts_refused", c_int64),
        ("misses_dds", c_int64),
        ("no_slot", c_int64),
    ]


class StatTemplate(NamedTuple):
    """A texture's ``struct stat`` with size and times left to native code."""

    data: bytes
    size_offset: int
    time_offsets: tuple
    time_width: int


# int bind(const char *path, uint64_t handle)
BIND_FN = ctypes.CFUNCTYPE(c_int, c_char_p, c_uint64)
# int read(const char *path, char *buf, size_t size, int64_t offset, void *fi)
READ_FN = ctypes.CFUNCTYPE(c_int, c_char_p, c_void_p, c_size_t, c_int64, c_void_p)


def is_tagged(fh) -> bool:
    try:
        return bool(int(fh) & TAG)
    except (TypeError, ValueError):
        return False


def _path_bytes(path: str) -> bytes:
    """A path as FUSE passes it (mfusepy decodes it the same way)."""
    return path.encode("utf-8", "surrogateescape")


def _library_path():
    override = os.environ.get(ENV_LIB, "").strip()
    if override:
        return override
    if __package__ and __package__.startswith("autoortho."):
        from autoortho.aopipeline import AoDDS
    else:
        from aopipeline import AoDDS  # type: ignore[no-redef]
    return AoDDS._get_lib_path()


class NativeReads:
    """One process's native read table (it is global in the library)."""

    def __init__(self, lib):
        self._lib = lib
        lib.aofast_version.restype = c_char_p
        lib.aofast_set_fh_offset.argtypes = [c_int32]
        lib.aofast_set_fh_offset.restype = None
        lib.aofast_set_enabled.argtypes = [c_int32]
        lib.aofast_set_enabled.restype = None
        lib.aofast_attach.argtypes = [c_void_p]
        lib.aofast_attach.restype = c_int32
        lib.aofast_entry.argtypes = [c_int32]
        lib.aofast_entry.restype = c_void_p
        lib.aofast_detach.argtypes = [c_int32]
        lib.aofast_detach.restype = None
        register_args = [
            c_int64, c_int64, POINTER(c_int64), c_int32, c_int64, c_int64,
            c_int32, c_uint64, c_int32, c_int32, c_int32,
        ]
        if sys.platform == "win32":
            lib.aofast_register_w.argtypes = [c_wchar_p] + register_args
            lib.aofast_register_w.restype = c_uint64
            self._register = lib.aofast_register_w
            self._encode = str
        else:
            lib.aofast_register.argtypes = [c_char_p] + register_args
            lib.aofast_register.restype = c_uint64
            self._register = lib.aofast_register
            self._encode = os.fsencode
        lib.aofast_mark_verified.argtypes = [c_uint64, c_uint64]
        lib.aofast_mark_verified.restype = c_int32
        lib.aofast_disable.argtypes = [c_uint64]
        lib.aofast_disable.restype = c_int32
        lib.aofast_unregister.argtypes = [c_uint64, POINTER(Sample), c_int32]
        lib.aofast_unregister.restype = c_int32
        # aofast 1.2.0: also the reads answered natively per open (the read
        # trace's count, ready share plan R15). Older libraries lack it.
        try:
            counted = lib.aofast_unregister_counted
        except AttributeError:
            counted = None
        if counted is not None:
            counted.argtypes = [c_uint64, POINTER(Sample), c_int32, POINTER(c_int32)]
            counted.restype = c_int32
        self._unregister_counted = counted
        lib.aofast_drain.argtypes = [POINTER(Sample), c_int32]
        lib.aofast_drain.restype = c_int32
        lib.aofast_get_stats.argtypes = [POINTER(Stats)]
        lib.aofast_get_stats.restype = None
        lib.aofast_read_mount.argtypes = [
            c_int32, c_char_p, c_void_p, c_size_t, c_int64, c_void_p,
        ]
        lib.aofast_read_mount.restype = c_int
        lib.aofast_classify.argtypes = [
            POINTER(c_int64), c_int32, POINTER(c_int64), c_int64, c_int64,
            POINTER(c_int32),
        ]
        lib.aofast_classify.restype = None
        lib.aofast_table_set.argtypes = [c_int32, POINTER(c_uint16)]
        lib.aofast_table_set.restype = c_int32
        lib.aofast_recolour.argtypes = [POINTER(c_uint16), c_void_p, c_int64, c_int64, c_int32]
        lib.aofast_recolour.restype = None
        # aofast 1.3.0: the native open. Older libraries lack it.
        self.opens_supported = hasattr(lib, "aofast_open_attach")
        if self.opens_supported:
            self._declare_opens(lib, register_args)
        # Folder getattrs answered natively (aofast 1.4.0).
        self.folders_supported = self.opens_supported and hasattr(lib, "aofast_folder_put")
        if self.folders_supported:
            self._declare_folders(lib)
        # Season tables in the library's entries: id(table) -> [entry, opens
        # using it, the table (kept so its id stays its own)].
        self._tables = {}
        self._table_lock = threading.Lock()
        self.version = lib.aofast_version().decode()
        # The Python callbacks each mount's entry point falls back to: kept
        # alive here, since the struct no longer references them.
        self._keep = {}
        self._lock = threading.Lock()
        self._levels_cache = {}
        self.recent_enabled = False
        self.recent_supported = hasattr(lib, "aofast_recent_setup")
        if self.recent_supported:
            lib.aofast_recent_setup.argtypes = [c_int32, c_int32, c_int32]
            lib.aofast_recent_setup.restype = None
            lib.aofast_recent_put.argtypes = [
                ctypes.c_ssize_t, c_int64, c_int32, POINTER(_Piece)]
            lib.aofast_recent_put.restype = c_int32
            lib.aofast_recent_forget.argtypes = [ctypes.c_ssize_t]
            lib.aofast_recent_forget.restype = None
            lib.aofast_recent_poll.argtypes = [POINTER(_RecentStats), c_int32]
            lib.aofast_recent_poll.restype = None
            mb = os.environ.get("AO_RECENT_DDS_MB", "")
            if mb in ("16", "32"):
                self.configure_recent(int(mb) << 20,
                                      os.environ.get("AO_RECENT_DDS_VERIFY") == "1")

    def configure_recent(self, limit, verify=False, ttl_ms=10000):
        """Process-wide experiment, off by default. A reconfiguration drops all entries."""
        if self.recent_supported:
            limit = limit if 0 < limit <= 32 << 20 else 0
            self._lib.aofast_recent_setup(limit, int(verify), ttl_ms)
            self.recent_enabled = bool(limit)

    def remember_tail(self, file, start, parts):
        if not self.recent_enabled or not parts or len(parts) > MAX_LEVELS:
            return False
        # ctypes keeps the original immutable buffers alive until put returns.
        pieces = (_Piece * len(parts))(*(_Piece(b, len(b)) for b in parts))
        return bool(self._lib.aofast_recent_put(_handle(file), start, len(parts), pieces))

    def forget_tail(self, file):
        if self.recent_enabled:
            self._lib.aofast_recent_forget(_handle(file))

    def recent_stats(self, clear=False):
        if not self.recent_enabled:
            return {}
        out = _RecentStats()
        self._lib.aofast_recent_poll(ctypes.byref(out), int(clear))
        return {name: int(getattr(out, name)) for name, _ in out._fields_}

    def _declare_opens(self, lib, register_args):
        lib.aofast_open_attach.argtypes = [c_int32, c_int32] + [c_void_p] * 4 + [BIND_FN]
        lib.aofast_open_attach.restype = c_int32
        lib.aofast_open_entry.argtypes = [c_int32, c_int32]
        lib.aofast_open_entry.restype = c_void_p
        lib.aofast_open_template.argtypes = [
            c_int32, c_char_p, c_int32, c_int32, POINTER(c_int32), c_int32, c_int32,
        ]
        lib.aofast_open_template.restype = c_int32
        lib.aofast_open_enable.argtypes = [c_int32, c_int32]
        lib.aofast_open_enable.restype = c_int32
        lib.aofast_open_trace.argtypes = [c_int32]
        lib.aofast_open_trace.restype = None
        lib.aofast_ready_put.argtypes = [c_char_p, c_int64, c_uint32]
        lib.aofast_ready_put.restype = c_int32
        lib.aofast_ready_drop.argtypes = [c_char_p]
        lib.aofast_ready_drop.restype = c_int32
        lib.aofast_ready_clear.argtypes = []
        lib.aofast_ready_clear.restype = None
        lib.aofast_ready_find.argtypes = [c_char_p, POINTER(c_int64), POINTER(c_uint32)]
        lib.aofast_ready_find.restype = c_int32
        lib.aofast_slot_size.argtypes = [c_uint64]
        lib.aofast_slot_size.restype = c_int64
        lib.aofast_notes.argtypes = [POINTER(Note), c_int32]
        lib.aofast_notes.restype = c_int32
        lib.aofast_get_open_stats.argtypes = [POINTER(OpenStats)]
        lib.aofast_get_open_stats.restype = None
        lib.aofast_now_ns.argtypes = []
        lib.aofast_now_ns.restype = c_int64
        bind = lib.aofast_bind_w if sys.platform == "win32" else lib.aofast_bind
        bind.argtypes = [c_uint64, c_wchar_p if sys.platform == "win32" else c_char_p] + register_args
        bind.restype = c_int32
        self._bind = bind

    @staticmethod
    def _declare_folders(lib):
        lib.aofast_folder_put.argtypes = [c_int32, c_char_p, c_char_p, c_int32, c_int64]
        lib.aofast_folder_put.restype = c_int32
        lib.aofast_folder_find.argtypes = [c_int32, c_char_p, c_void_p, c_int32]
        lib.aofast_folder_find.restype = c_int32
        lib.aofast_folder_clear.argtypes = [c_int32]
        lib.aofast_folder_clear.restype = None
        lib.aofast_folder_stats.argtypes = [POINTER(c_int64), POINTER(c_int64)]
        lib.aofast_folder_stats.restype = None

    # -- install ----------------------------------------------------------

    def set_fh_offset(self, offset: int) -> None:
        self._lib.aofast_set_fh_offset(int(offset))

    def set_enabled(self, enabled: bool) -> None:
        self._lib.aofast_set_enabled(1 if enabled else 0)

    def install(self, ops) -> int:
        """Swap ``ops.read`` (a ``fuse_operations`` struct) for a native
        entry point. Returns the mount index, or -1 (nothing changed)."""
        original = ops.read
        address = ctypes.cast(original, c_void_p).value
        if not address:
            return -1
        mount = self._lib.aofast_attach(address)
        if mount < 0:
            return -1
        entry = self._lib.aofast_entry(mount)
        with self._lock:
            # The struct's own reference to the Python thunk goes away when
            # the field is replaced: keep the thunk (and its owner) alive.
            self._keep[mount] = (original, getattr(ops, "_objects", None) and dict(ops._objects))
        ops.read = ctypes.cast(c_void_p(entry), type(original))
        return mount

    def uninstall(self, mount: int) -> None:
        """After the mount's FUSE loop returned."""
        if mount is None or mount < 0:
            return
        if self.opens_supported:
            self._lib.aofast_open_enable(int(mount), 0)
        self._lib.aofast_detach(int(mount))
        with self._lock:
            self._keep.pop(mount, None)
            # The struct still points at the native entries, which still
            # point at these: kept for a late callback, one set per mount.
            opens = self._keep.pop((mount, "opens"), None)
            if opens is not None:
                self._keep[(mount, "opens gone")] = opens

    def install_opens(self, mount: int, ops, flags_offset: int, bind) -> bool:
        """Swap ``getattr``, ``open`` and ``release`` of a mount's struct too.

        ``bind(path, handle)`` opens the texture behind a handle the native
        open gave out (:meth:`bind`, or :meth:`disable`). Nothing is answered
        natively before :meth:`enable_opens`. False: nothing changed.
        """
        if not self.opens_supported or mount < 0:
            return False

        def address(field):
            return ctypes.cast(field, c_void_p).value if field else None

        # FUSE 2 has getattr(path, st) and fgetattr(path, st, fi); FUSE 3 has
        # one getattr, with fi.
        fuse2 = hasattr(ops, "fgetattr")
        swaps = {"open": ENTRY_OPEN, "release": ENTRY_RELEASE}
        if fuse2:
            swaps["getattr"] = ENTRY_GETATTR
            if address(ops.fgetattr):
                swaps["fgetattr"] = ENTRY_FGETATTR
        else:
            swaps["getattr"] = ENTRY_FGETATTR
        originals = {name: getattr(ops, name) for name in swaps}
        if not all(address(field) for field in originals.values()):
            return False
        getattr2 = address(originals["getattr"]) if fuse2 else None
        getattr3 = address(originals.get("fgetattr")) if fuse2 else address(originals["getattr"])
        thunk = BIND_FN(bind)
        keep = getattr(ops, "_objects", None)
        if not self._lib.aofast_open_attach(
            mount, int(flags_offset), getattr2, getattr3,
            address(originals["open"]), address(originals["release"]), thunk,
        ):
            return False
        with self._lock:
            self._keep[(mount, "opens")] = (originals, thunk, keep and dict(keep))
        for name, which in swaps.items():
            entry = self._lib.aofast_open_entry(mount, which)
            setattr(ops, name, ctypes.cast(c_void_p(entry), type(originals[name])))
        return True

    def set_open_template(self, mount: int, template: StatTemplate) -> bool:
        offsets = (c_int32 * len(template.time_offsets))(*template.time_offsets)
        return bool(self._lib.aofast_open_template(
            mount, template.data, len(template.data), template.size_offset,
            offsets, len(template.time_offsets), template.time_width,
        ))

    def enable_opens(self, mount: int, enabled: bool) -> bool:
        return bool(self._lib.aofast_open_enable(mount, 1 if enabled else 0))

    def trace_opens(self, enabled: bool) -> None:
        self._lib.aofast_open_trace(1 if enabled else 0)

    def attach_callback(self, callback) -> int:
        """Attach a plain Python read callback (tests): returns the mount."""
        thunk = READ_FN(callback)
        mount = self._lib.aofast_attach(ctypes.cast(thunk, c_void_p).value)
        if mount >= 0:
            with self._lock:
                self._keep[mount] = (thunk, None)
        return mount

    def read_mount(self, mount, path, buf, size, offset, fi) -> int:
        """Call a mount's native read as FUSE would (tests)."""
        return self._lib.aofast_read_mount(mount, path, buf, size, offset, fi)

    # -- per open ---------------------------------------------------------

    def _levels(self, levels):
        key = tuple((lv.startpos, lv.endpos) for lv in levels)
        array = self._levels_cache.get(key)
        if array is None:
            starts = [lv.startpos for lv in levels] + [levels[-1].endpos]
            array = (c_int64 * len(starts))(*starts)
            if len(self._levels_cache) > 64:
                self._levels_cache.clear()
            self._levels_cache[key] = array
        return array

    @staticmethod
    def _table_pointer(table):
        import numpy as np
        array = np.ascontiguousarray(table, dtype=np.uint16)
        if array.shape != (65536,):
            raise ValueError("a colour table has 65,536 entries")
        return array, array.ctypes.data_as(POINTER(c_uint16))

    def acquire_table(self, table) -> int:
        """The library entry holding ``table`` for one more open, or -1.

        Entries are reused once no open uses them. Release with
        :meth:`release_table`.
        """
        if table is None:
            return -1
        key = id(table)
        with self._table_lock:
            known = self._tables.get(key)
            if known is not None:
                known[1] += 1
                return known[0]
            used = {entry for entry, _n, _t in self._tables.values()}
            free = [e for e in range(TABLES) if e not in used]
            if not free:
                idle = [k for k, v in self._tables.items() if v[1] == 0]
                if not idle:
                    return -1
                free = [self._tables.pop(idle[0])[0]]
            entry = free[0]
            try:
                _array, pointer = self._table_pointer(table)
            except Exception:
                return -1
            if not self._lib.aofast_table_set(entry, pointer):
                return -1
            self._tables[key] = [entry, 1, table]
            return entry

    def release_table(self, entry) -> None:
        if entry is None or entry < 0:
            return
        with self._table_lock:
            for value in self._tables.values():
                if value[0] == entry:
                    value[1] = max(0, value[1] - 1)
                    return

    def recolour(self, table, data, offset, block_size) -> bytes:
        """colour_table.apply in C (tests)."""
        _array, pointer = self._table_pointer(table)
        buf = ctypes.create_string_buffer(bytes(data), len(data))
        self._lib.aofast_recolour(pointer, buf, int(offset), len(data), int(block_size))
        return buf.raw

    def register(self, path, size, mtime_ns, levels, row_start, row_bytes,
                 rows, verified_rows=(), finest_level=0, block_size=8,
                 table=None):
        """``(handle, table entry)`` of one open; handle 0 keeps it in Python.

        ``table`` is the season colour table to apply, or None. The entry
        must be given back with :meth:`release_table` after unregister.
        """
        return self._with_file(
            self._register, path, size, mtime_ns, levels, row_start, row_bytes,
            rows, verified_rows, finest_level, block_size, table,
        )

    def bind(self, handle, path, size, mtime_ns, levels, row_start, row_bytes,
             rows, verified_rows=(), finest_level=0, block_size=8, table=None):
        """:meth:`register` for a handle the native open gave out:
        ``(handle, table entry)``, or ``(0, -1)`` (then :meth:`disable` it)."""
        bound, entry = self._with_file(
            lambda *args: self._bind(int(handle), *args),
            path, size, mtime_ns, levels, row_start, row_bytes, rows,
            verified_rows, finest_level, block_size, table,
        )
        return (int(handle), entry) if bound else (0, -1)

    def _with_file(self, call, path, size, mtime_ns, levels, row_start,
                   row_bytes, rows, verified_rows, finest_level, block_size, table):
        if not levels or len(levels) > MAX_LEVELS or rows > MAX_ROWS:
            return 0, -1
        bits = 0
        for row in verified_rows:
            if 0 <= int(row) < MAX_ROWS:
                bits |= 1 << int(row)
        entry = -1
        if table is not None:
            entry = self.acquire_table(table)
            if entry < 0:
                return 0, -1
        handle = int(call(
            self._encode(path), int(size), int(mtime_ns), self._levels(levels),
            len(levels), int(row_start), int(row_bytes), int(rows), bits,
            int(finest_level), int(block_size), int(entry),
        ))
        if not handle:
            self.release_table(entry)
            return 0, -1
        return handle, entry

    def slot_size(self, handle) -> int:
        """The size an open reported, or -1 when it is not open natively."""
        return int(self._lib.aofast_slot_size(int(handle)))

    # -- the ready table and the notes (native_open.py) --------------------

    def ready_put(self, path: str, size: int, row_id: int) -> bool:
        return bool(self._lib.aofast_ready_put(_path_bytes(path), int(size), int(row_id)))

    def ready_drop(self, path: str) -> bool:
        return bool(self._lib.aofast_ready_drop(_path_bytes(path)))

    def ready_clear(self) -> None:
        self._lib.aofast_ready_clear()

    def ready_find(self, path: str):
        """``(size, row id)`` of a path, or None."""
        size, row_id = c_int64(), c_uint32()
        if not self._lib.aofast_ready_find(
            _path_bytes(path), ctypes.byref(size), ctypes.byref(row_id)
        ):
            return None
        return size.value, row_id.value

    def notes(self, cap=4096) -> list:
        """The oldest notes, at most ``cap``."""
        out = (Note * cap)()
        n = self._lib.aofast_notes(out, cap)
        return list(out[:max(0, n)])

    def now_ns(self) -> int:
        """The clock of the notes."""
        return int(self._lib.aofast_now_ns())

    def open_stats(self) -> dict:
        out = OpenStats()
        self._lib.aofast_get_open_stats(ctypes.byref(out))
        stats = {name: int(getattr(out, name)) for name, _t in OpenStats._fields_}
        stats.update(self.folder_stats())
        return stats

    # -- folders (aofast 1.4.0) ----------------------------------------------

    def folder_put(self, mount: int, path: str, st: bytes, keep_s: float) -> bool:
        """Let the mount's getattr answer folder ``path`` with ``st`` (the
        struct stat mfusepy filled from Python's answer) for ``keep_s``."""
        if not self.folders_supported:
            return False
        data = bytes(st)
        return bool(self._lib.aofast_folder_put(
            int(mount), _path_bytes(path), data, len(data), int(keep_s * 1e9)))

    def folder_find(self, mount: int, path: str, size: int = STAT_MAX):
        """The struct stat a getattr of ``path`` gets natively, or None."""
        if not self.folders_supported:
            return None
        buf = ctypes.create_string_buffer(int(size))
        n = self._lib.aofast_folder_find(int(mount), _path_bytes(path), buf, int(size))
        return buf.raw[:n] if n > 0 else None

    def folder_clear(self, mount: int) -> None:
        if self.folders_supported:
            self._lib.aofast_folder_clear(int(mount))

    def folder_stats(self) -> dict:
        """``folder_getattrs`` answered natively, ``folders`` kept now."""
        if not self.folders_supported:
            return {"folder_getattrs": 0, "folders": 0}
        answered, kept = c_int64(), c_int64()
        self._lib.aofast_folder_stats(ctypes.byref(answered), ctypes.byref(kept))
        return {"folder_getattrs": int(answered.value), "folders": int(kept.value)}

    def mark_verified(self, handle, rows) -> bool:
        bits = 0
        for row in rows:
            if 0 <= int(row) < MAX_ROWS:
                bits |= 1 << int(row)
        return bool(self._lib.aofast_mark_verified(int(handle), bits))

    def disable(self, handle) -> bool:
        return bool(self._lib.aofast_disable(int(handle)))

    def unregister(self, handle):
        """Close the slot; returns its pending ``[(level, count)]``."""
        out = (Sample * MAX_LEVELS)()
        n = self._lib.aofast_unregister(int(handle), out, MAX_LEVELS)
        return [(out[i].level, out[i].count) for i in range(max(0, n))]

    def unregister_counted(self, handle):
        """:meth:`unregister`, and how many reads native code answered for
        the open: ``(samples, reads)``. ``reads`` is None with a library
        that does not count them, or when the handle was not registered."""
        if self._unregister_counted is None:
            return self.unregister(handle), None
        out = (Sample * MAX_LEVELS)()
        reads = c_int32(-1)
        n = self._unregister_counted(int(handle), out, MAX_LEVELS, ctypes.byref(reads))
        samples = [(out[i].level, out[i].count) for i in range(max(0, n))]
        return samples, (int(reads.value) if n >= 0 else None)

    def drain(self, cap=1024):
        """Pending samples of every slot: ``[(handle, level, count)]``."""
        out = (Sample * cap)()
        n = self._lib.aofast_drain(out, cap)
        return [
            (TAG | (out[i].generation << 16) | out[i].slot, out[i].level, out[i].count)
            for i in range(max(0, n))
        ]

    def stats(self) -> dict:
        out = Stats()
        self._lib.aofast_get_stats(ctypes.byref(out))
        values = {name: int(getattr(out, name)) for name, _t in Stats._fields_}
        if self.recent_enabled:
            # The mount drains stats once per second even when no stores run.
            from .dynamic_dds_cache import memory_tight
            current = self.recent_stats(clear=memory_tight())
            values.update(("recent_" + k, v) for k, v in current.items())
        return values

    def classify(self, levels, cursor, offset, length):
        """read_pattern.classify in C; ``cursor`` is [last_end, header_end]."""
        starts = self._levels(levels)
        cur = (c_int64 * 2)(*cursor)
        out = (c_int32 * 3)()
        self._lib.aofast_classify(starts, len(levels), cur, int(offset), int(length), out)
        cursor[0], cursor[1] = cur[0], cur[1]
        wanted = None if out[1] < 0 else int(out[1])
        return bool(out[0]), wanted, int(out[2])


_native = None
_load_error = None
_load_lock = threading.Lock()


def load(path=None):
    """The process's :class:`NativeReads`, or None when the library has none."""
    global _native, _load_error
    with _load_lock:
        if _native is not None and path is None:
            return _native
        if _load_error is not None and path is None:
            return None
        try:
            lib_path = path or _library_path()
            if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(os.path.dirname(os.path.abspath(lib_path)))
                except OSError:
                    pass
            lib = ctypes.CDLL(lib_path)
            if not hasattr(lib, "aofast_entry"):
                raise OSError(f"{lib_path} has no native read support (aofast)")
            native = NativeReads(lib)
        except Exception as exc:
            if path is None:
                _load_error = exc
            log.info("Native texture reads unavailable: %s", exc)
            return None
        if path is None:
            _native = native
        log.info("Native texture reads available: %s", native.version)
        return native
