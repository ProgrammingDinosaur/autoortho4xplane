"""How much graphics memory is left right now, whoever uses the rest.

Windows answers this for every make of card: its own counters tell how much of
each card is in use, and the graphics kernel tells how much X-Plane holds and
how much Windows lets it have. On Linux the drivers of AMD and NVIDIA say it.

Apple processors, and graphics built into other processors, have no memory of
their own. X-Plane, its scenery and every other program share the RAM. So the
free RAM is the reading there, less what the RAM brake wants to stay free.
Otherwise 3D scenery would grow until the imagery has to stop.

Without a reading, whoever asks has to get by with estimates. A reading takes
about 0.1 ms. Nothing here starts a program or needs rights.
"""

from __future__ import annotations

import ctypes as ct
import glob
import logging
import os
import sys
import threading
import time
from typing import NamedTuple, Optional

import psutil

if __package__:
    from autoortho.ram_brake import RamBrake
else:
    from ram_brake import RamBrake

log = logging.getLogger(__name__)

SIMULATOR = "x-plane.exe"
KEEP_S = 1.          # Reuse a reading for imagery for up to a second.
SEARCH_S = 15.       # Between two searches for a simulator that is not running.
INTEGRATED_MB = 1024  # A card with less memory of its own shares that of the PC.


class Reading(NamedTuple):
    total: int                 # MiB
    free: int                  # MiB that X-Plane can still get
    simulator: Optional[int]   # MiB that X-Plane holds, with all scenery
    shared: bool = False       # It is the RAM of the PC


class Margins(NamedTuple):
    """What should stay free, by the size of the card. All in MiB."""
    low: int     # Below this the card counts as full.
    roomy: int   # This much stays free after anything new is allowed.
    step: int    # How much to give or take at a time.


def margins(total: int) -> Margins:
    """Free memory and step size for 3D scenery only."""
    low = min(1024, max(512, total//16))
    return Margins(low, 2*low, min(512, max(128, total//32//64*64)))


def shared(ram, size: Optional[int] = None, simulator: Optional[int] = None) -> Optional[Reading]:
    """The reading where graphics use the RAM, from its (total, available) MiB.

    size is the part of it that graphics may use, if that is known.
    """
    total, available = ram
    if not total:
        return None
    keep = RamBrake.thresholds(total << 20)[1] >> 20
    size = size or total//2
    return Reading(size, max(0, min(size, available-keep)), simulator, True)


def combine(cards, simulator, ram=(0, 0)) -> Optional[Reading]:
    """One reading from {card: (total, used)} and {card: (budget, usage)} of X-Plane.

    X-Plane's own card counts. Before it runs, the one with the most memory does.
    None instead of the numbers stands for a card that did not answer. That
    says nothing about its free memory, and no other card can stand in for it.
    """
    ours = {card: use for card, use in simulator.items() if use[1] > 0}
    if ours:
        card = max(ours, key=lambda c: ours[c][1])
        if not cards.get(card):
            return None
        (total, used), (budget, usage) = cards[card], ours[card]
        left = max(0, budget-usage)
        if total < INTEGRATED_MB:
            reading = shared(ram, budget, usage)
            return reading and reading._replace(free=min(left, reading.free))
        # Windows keeps a little for itself, and lowers the budget of X-Plane
        # when other programs need their share.
        return Reading(total, min(max(0, total-used), left) if budget else max(0, total-used), usage)
    total, used = max(filter(None, cards.values()), default=(0, 0))
    if total >= INTEGRATED_MB:
        return Reading(total, max(0, total-used), None)
    return shared(ram) if cards and None not in cards.values() else None


def _ram():
    memory = psutil.virtual_memory()
    return memory.total >> 20, memory.available >> 20


class _Luid(ct.Structure):
    _fields_ = [("low", ct.c_uint32), ("high", ct.c_int32)]


class _Adapter(ct.Structure):
    _fields_ = [("handle", ct.c_uint32), ("luid", _Luid), ("sources", ct.c_uint32), ("moves", ct.c_int32)]


class _Adapters(ct.Structure):
    _fields_ = [("count", ct.c_uint32), ("list", ct.POINTER(_Adapter))]


class _AdapterInfo(ct.Structure):
    _fields_ = [("handle", ct.c_uint32), ("type", ct.c_int), ("data", ct.c_void_p), ("size", ct.c_uint32)]


class _ProcessMemory(ct.Structure):
    _fields_ = [("process", ct.c_void_p), ("handle", ct.c_uint32), ("group", ct.c_int),
                ("budget", ct.c_uint64), ("usage", ct.c_uint64), ("reserved", ct.c_uint64),
                ("reservable", ct.c_uint64), ("physical", ct.c_uint32)]


class _Counter(ct.Structure):
    _fields_ = [("name", ct.c_wchar_p), ("status", ct.c_uint32), ("value", ct.c_int64)]


class _Process(ct.Structure):
    _fields_ = [("size", ct.c_uint32), ("usage", ct.c_uint32), ("pid", ct.c_uint32), ("heap", ct.c_size_t),
                ("module", ct.c_uint32), ("threads", ct.c_uint32), ("parent", ct.c_uint32),
                ("priority", ct.c_int32), ("flags", ct.c_uint32), ("name", ct.c_wchar*260)]


def _name(luid) -> str:
    """The start of this card's name in the counters."""
    return f"luid_0x{luid.high & 0xffffffff:08X}_0x{luid.low:08X}_".lower()


class _Windows:
    def __init__(self):
        self.gdi, self.pdh = ct.WinDLL("gdi32"), ct.WinDLL("pdh")
        self.kernel = ct.WinDLL("kernel32")
        for call in (self.kernel.OpenProcess, self.kernel.CreateToolhelp32Snapshot):
            call.restype = ct.c_void_p
        self.query, self.counter = ct.c_void_p(), ct.c_void_p()
        if self.pdh.PdhOpenQueryW(None, 0, ct.byref(self.query)) or self.pdh.PdhAddEnglishCounterW(
                self.query, r"\GPU Adapter Memory(*)\Dedicated Usage", 0, ct.byref(self.counter)):
            raise OSError("no graphics counters")
        self.process, self.searched = None, -float("inf")
        self.adapters = self._adapters()

    def _adapters(self):
        """Handle and own memory in MiB of each card, by its name in the counters."""
        found = _Adapters(0, None)
        if self.gdi.D3DKMTEnumAdapters2(ct.byref(found)):
            return {}
        rows = (_Adapter*found.count)()
        found.list = rows
        if self.gdi.D3DKMTEnumAdapters2(ct.byref(found)):
            return {}
        out = {}
        for row in rows[:found.count]:
            sizes = (ct.c_uint64*3)()  # Own memory, own part of the PC's memory, shared.
            info = _AdapterInfo(row.handle, 3, ct.cast(sizes, ct.c_void_p), ct.sizeof(sizes))
            if not self.gdi.D3DKMTQueryAdapterInfo(ct.byref(info)):
                out[_name(row.luid)] = row.handle, sizes[0] >> 20
        return out

    def _used(self):
        """MiB in use on each card, by its name in the counters."""
        size, count = ct.c_uint32(), ct.c_uint32()
        if self.pdh.PdhCollectQueryData(self.query):
            return {}
        large = 0x400
        self.pdh.PdhGetFormattedCounterArrayW(self.counter, large, ct.byref(size), ct.byref(count), None)
        if not size.value:
            return {}
        data = ct.create_string_buffer(size.value)
        if self.pdh.PdhGetFormattedCounterArrayW(self.counter, large, ct.byref(size), ct.byref(count), data):
            return {}
        rows = ct.cast(data, ct.POINTER(_Counter))
        return {rows[i].name.lower(): max(0, rows[i].value) >> 20 if rows[i].status in (0, 1) else None
                for i in range(count.value)}

    def _find(self):
        """A handle that may ask about X-Plane, or None."""
        listing = self.kernel.CreateToolhelp32Snapshot(2, 0)
        if listing in (None, ct.c_void_p(-1).value):
            return None
        try:
            row = _Process(size=ct.sizeof(_Process))
            more = self.kernel.Process32FirstW(ct.c_void_p(listing), ct.byref(row))
            while more:
                if row.name.lower() == SIMULATOR:
                    return self.kernel.OpenProcess(0x400, False, row.pid)
                more = self.kernel.Process32NextW(ct.c_void_p(listing), ct.byref(row))
        finally:
            self.kernel.CloseHandle(ct.c_void_p(listing))
        return None

    def _simulator(self, now):
        """Budget and use of X-Plane in MiB on each card."""
        if self.process:
            code = ct.c_uint32()
            if not self.kernel.GetExitCodeProcess(ct.c_void_p(self.process), ct.byref(code)) or code.value != 259:
                self.kernel.CloseHandle(ct.c_void_p(self.process))
                self.process, self.searched = None, now
        if not self.process:
            if now-self.searched < SEARCH_S:
                return {}
            self.searched = now
            self.process = self._find()
            if not self.process:
                return {}
        out = {}
        for name, (handle, _) in self.adapters.items():
            ask = _ProcessMemory(process=self.process, handle=handle)
            if not self.gdi.D3DKMTQueryVideoMemoryInfo(ct.byref(ask)):
                out[name] = ask.budget >> 20, ask.usage >> 20
        return out

    def read(self, now) -> Optional[Reading]:
        used = self._used()
        cards = {}
        for name, (_, own) in self.adapters.items():
            parts = [n for k, n in used.items() if k.startswith(name)]
            if parts:
                cards[name] = None if None in parts else (own, sum(parts))
        # A virtual screen lists its card a second time. That entry has no
        # counters, but the same memory and X-Plane's use of it.
        sizes = {self.adapters[name][1] for name in cards}
        simulator = {name: use for name, use in self._simulator(now).items()
                     if name in cards or self.adapters[name][1] not in sizes}
        return combine(cards, simulator, _ram())


class _Linux:
    def __init__(self, root="/sys/class/drm"):
        devices = glob.glob(os.path.join(root, "card*/device"))
        self.cards = [d for d in devices if any(os.path.exists(os.path.join(d, "mem_info_vram_"+name))
                                                for name in ("total", "used"))]
        # Intel's own cards publish their size, but not how full they are.
        silent = [f for d in devices for f in glob.glob(os.path.join(d, "tile*/physical_vram_size_bytes"))
                  if self._number(f)]
        self.built_in = any(self._number(os.path.join(d, "vendor")) == 0x8086 for d in devices) and not silent
        self.nvml, self.handles = None, []
        try:
            lib = ct.CDLL("libnvidia-ml.so.1")
            count = ct.c_uint()
            if not lib.nvmlInit_v2() and not lib.nvmlDeviceGetCount_v2(ct.byref(count)):
                for i in range(count.value):
                    handle = ct.c_void_p()
                    if not lib.nvmlDeviceGetHandleByIndex_v2(i, ct.byref(handle)):
                        self.handles.append(handle)
                self.nvml = lib
        except (OSError, AttributeError):
            pass
        if not self.handles and (silent or not self.cards and not self.built_in):
            raise OSError("no driver that tells")

    @staticmethod
    def _number(path, unknown=0):
        try:
            with open(path, encoding="ascii") as file:
                number = int(file.read().strip(), 0)
                return number if number >= 0 else unknown
        except (OSError, ValueError):
            return unknown

    def read(self, now) -> Optional[Reading]:
        cards = {"built in": (0, 0)} if self.built_in else {}
        for path in self.cards:
            total, used = (self._number(os.path.join(path, "mem_info_vram_"+name), None) for name in ("total", "used"))
            cards[path] = None if not total or used is None else (total >> 20, used >> 20)
        for i, handle in enumerate(self.handles):
            memory = (ct.c_ulonglong*3)()  # Total, free, used.
            failed = self.nvml.nvmlDeviceGetMemoryInfo(handle, memory)
            cards[i] = None if failed else (memory[0] >> 20, (memory[0]-memory[1]) >> 20)
        return combine(cards, {}, _ram())


class _Mac:
    """Apple processors. The system allows graphics a fixed part of the RAM."""
    def __init__(self):
        if __package__:
            from autoortho.hardware import _is_apple_silicon, apple_unified_vram
        else:
            from hardware import _is_apple_silicon, apple_unified_vram
        # Intel Macs do not tell how full their own cards are.
        self.size = apple_unified_vram(_ram()[0] << 20) >> 20 if _is_apple_silicon() else 0

    def read(self, now) -> Optional[Reading]:
        return shared(_ram(), self.size) if self.size else None


_lock = threading.Lock()
_source = None   # False once it is clear that nobody can tell.
_last = (-float("inf"), None)


def read(now: Optional[float] = None, *, max_age: float = KEEP_S) -> Optional[Reading]:
    """The reading now, or None on a PC that does not tell. Any thread may ask."""
    global _source, _last
    now = time.monotonic() if now is None else now
    with _lock:
        if 0 <= now-_last[0] < max_age:
            return _last[1]
        try:
            if _source is None:
                _source = (_Windows if os.name == "nt" else _Mac if sys.platform == "darwin" else _Linux)()
            reading = _source.read(now) if _source else None
        except Exception as exc:
            log.info("No reading of the graphics memory (%s)", type(exc).__name__)
            _source, reading = False, None
        _last = now, reading
        return reading
