"""Per-process resource samples for the replay benchmark.

Samples a process and every descendant once a second: CPU seconds (user and
kernel), working set, private bytes, threads, bytes read and written, I/O
operations (reads, writes, others), page faults (Windows) and context
switches. Processes that exit keep their last sample, so short-lived
brokers count. The roles are guessed from command lines: parent, mount
worker, broker.

CPU and I/O count from the first sample of a process that was already
running when sampling started (attached to a running AutoOrtho), and from
zero for one that started later. Before 2026-12-02 they counted from each
process's start, so an attached run included everything the app had done
before it (ready share plan, R15).

``summary(since, until)`` gives the totals of a window of the run (the
replay asks for the loading screen and the flight apart), ``timeline(step)``
the cumulative CPU and I/O per role and the working set of all processes
every ``step`` seconds.

**Thread census** (OrthoStreamXP gap plan, 2026-12-09): about every 10 s the
user and kernel time of every thread of every process, read from outside
the process, grouped by the thread's name. On Windows the times of all
threads come from one system snapshot (``NtQuerySystemInformation``, about
2 ms; psutil's ``threads()`` takes about 14 ms a process) and the names from
``GetThreadDescription`` (CPython 3.14 names its OS threads); on Linux from
psutil and ``/proc/<pid>/task/<tid>/comm``. Numbers at the end of a name are
dropped (``replay-3`` counts as ``replay``), others become ``#``, and a thread
without a name counts as ``unnamed``. Each thread counts from its first
census (attached processes) or from zero (threads and processes that start
during the run); a thread that exits keeps its last value in its group. CPU
of a thread that lived less than one census is in no group:
``cpu_in_unseen_threads_s`` is the process's CPU less the groups'. The
sampler's own cost is reported (``sampler``).
"""

from __future__ import annotations

import bisect
import ctypes
import math
import re
import statistics
import struct
import sys
import threading
import time
from typing import Dict, List, Optional

import psutil

CENSUS_INTERVAL_S = 10.0
# Counted from a process's first sample (attached) or from zero.
_COUNTED = ("user_s", "kernel_s", "read_bytes", "write_bytes", "read_count", "write_count",
            "other_count", "other_bytes", "page_faults", "ctx_switches")
_ZERO = {name: 0 for name in _COUNTED}


def _role(proc: psutil.Process, root_pid: int) -> str:
    if proc.pid == root_pid:
        return "parent"
    try:
        cmdline = " ".join(proc.cmdline())
        environ = {}
        try:
            environ = proc.environ()
        except (psutil.Error, OSError):
            pass
    except (psutil.Error, OSError):
        return "unknown"
    if environ.get("AO_RUN_MODE") in ("mount_worker", "macfuse_worker") or "mount_worker" in cmdline:
        return "mount-worker"
    if "multiprocessing" in cmdline or "spawn_main" in cmdline:
        return "broker"
    return "child"


def thread_group(name: Optional[str]) -> str:
    """The group a thread counts in: its name without the numbers at its
    end, other numbers as ``#``; ``unnamed`` when it has none."""
    name = (name or "").strip()
    previous = None
    while name != previous:
        previous = name
        name = re.sub(r"[\s_\-#:.]*\d+$", "", name)
    name = re.sub(r"\d+", "#", name).strip()
    return name or "unnamed"


class _ThreadNames:
    """Thread names read from outside their process."""

    def __init__(self):
        self._k32 = None
        if sys.platform == "win32":
            try:
                from ctypes import wintypes

                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.OpenThread.restype = wintypes.HANDLE
                k32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                k32.CloseHandle.argtypes = [wintypes.HANDLE]
                k32.GetThreadDescription.argtypes = [wintypes.HANDLE,
                                                     ctypes.POINTER(ctypes.c_wchar_p)]
                k32.GetThreadDescription.restype = ctypes.c_long
                k32.LocalFree.argtypes = [ctypes.c_void_p]
                k32.LocalFree.restype = ctypes.c_void_p
                self._k32 = k32
            except (OSError, AttributeError):
                self._k32 = None

    def name(self, pid: int, tid: int) -> Optional[str]:
        if self._k32 is not None:
            handle = self._k32.OpenThread(0x0800, False, int(tid))  # QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                desc = ctypes.c_wchar_p()
                ok = self._k32.GetThreadDescription(handle, ctypes.byref(desc)) >= 0
                value = desc.value if ok else None
                if desc:
                    self._k32.LocalFree(ctypes.cast(desc, ctypes.c_void_p))
                return value
            finally:
                self._k32.CloseHandle(handle)
        if sys.platform.startswith("linux"):
            try:
                with open(f"/proc/{pid}/task/{tid}/comm", encoding="utf-8") as handle:
                    return handle.read().strip()
            except OSError:
                return None
        return None


class _SystemThreads:
    """Times of every thread of some processes from one system snapshot
    (Windows, 64-bit), or None where that is not available."""

    PROC_ENTRY = 0x100  # sizeof(SYSTEM_PROCESS_INFORMATION) on x64
    THREAD_ENTRY = 0x50  # sizeof(SYSTEM_THREAD_INFORMATION) on x64

    def __init__(self):
        self._query = None
        self._size = 1 << 20
        if sys.platform == "win32" and ctypes.sizeof(ctypes.c_void_p) == 8:
            try:
                from ctypes import wintypes

                query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
                query.argtypes = [ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                  ctypes.POINTER(wintypes.ULONG)]
                query.restype = ctypes.c_long
                self._query = query
            except (OSError, AttributeError):
                self._query = None

    def snapshot(self, pids) -> Optional[Dict[int, list]]:
        """``{pid: [(tid, user_s, kernel_s, context_switches)]}``."""
        if self._query is None:
            return None
        from ctypes import wintypes

        for _ in range(8):
            buf = ctypes.create_string_buffer(self._size)
            needed = wintypes.ULONG()
            status = self._query(5, buf, self._size, ctypes.byref(needed)) & 0xFFFFFFFF
            if status == 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH
                self._size = max(self._size * 2, needed.value + 65536)
                continue
            if status != 0:
                return None
            break
        else:
            return None
        raw = memoryview(buf)
        total = len(raw)
        out: Dict[int, list] = {}
        offset = 0
        while offset + self.PROC_ENTRY <= total:
            following, count = struct.unpack_from("<II", raw, offset)
            (pid,) = struct.unpack_from("<Q", raw, offset + 0x50)
            if pid in pids:
                threads = []
                for i in range(count):
                    at = offset + self.PROC_ENTRY + i * self.THREAD_ENTRY
                    if at + self.THREAD_ENTRY > total:
                        break
                    kernel, user = struct.unpack_from("<QQ", raw, at)
                    (tid,) = struct.unpack_from("<Q", raw, at + 0x30)
                    (switches,) = struct.unpack_from("<I", raw, at + 0x40)
                    threads.append((tid, user / 1e7, kernel / 1e7, switches))
                out[pid] = threads
            if following == 0:
                break
            offset += following
        return out


class ProcessTreeSampler:
    def __init__(self, root_pid: int, interval: float = 1.0,
                 census_interval: float = CENSUS_INTERVAL_S):
        self.root_pid = int(root_pid)
        self.interval = float(interval)
        self.census_interval = float(census_interval)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._procs: Dict[int, psutil.Process] = {}
        self._roles: Dict[int, str] = {}
        self.samples: Dict[int, List[dict]] = {}
        self.started = time.monotonic()
        # Processes running at the first sample: counted from that sample.
        self._preexisting: Optional[set] = None
        # Thread census: per process its threads' state and one
        # (t, {group: [user_s, kernel_s, context switches, threads alive]})
        # per census, cumulative.
        self._system_threads = _SystemThreads()
        self._names = _ThreadNames()
        self._census_state: Dict[int, dict] = {}
        self.census: Dict[int, List[tuple]] = {}
        self._last_census: Optional[float] = None
        self.cost = {"passes": 0, "wall_s": 0.0, "cpu_s": 0.0,
                     "census_passes": 0, "census_wall_s": 0.0}

    def _tree(self) -> List[psutil.Process]:
        try:
            root = psutil.Process(self.root_pid)
        except psutil.Error:
            return []
        procs = [root]
        try:
            procs.extend(root.children(recursive=True))
        except psutil.Error:
            pass
        return procs

    def sample_once(self, census: Optional[bool] = None) -> None:
        """One pass over the tree; with a thread census when one is due
        (``census=True`` forces it, ``False`` skips it)."""
        wall, cpu = time.perf_counter(), time.thread_time()
        now = round(time.monotonic() - self.started, 3)
        tree = self._tree()
        if self._preexisting is None:
            self._preexisting = {proc.pid for proc in tree}
        alive = []
        for proc in tree:
            pid = proc.pid
            if pid not in self._procs:
                self._procs[pid] = proc
                self._roles[pid] = _role(proc, self.root_pid)
            proc = self._procs[pid]
            try:
                with proc.oneshot():
                    times = proc.cpu_times()
                    mem = proc.memory_info()
                    threads = proc.num_threads()
                    try:
                        io = proc.io_counters()
                    except (psutil.Error, AttributeError, NotImplementedError):
                        io = None
                    try:
                        switches = sum(proc.num_ctx_switches())
                    except (psutil.Error, AttributeError, NotImplementedError):
                        switches = 0
            except (psutil.Error, OSError):
                continue
            alive.append(pid)
            self.samples.setdefault(pid, []).append({
                "t": now,
                "user_s": times.user,
                "kernel_s": times.system,
                "working_set": int(getattr(mem, "wset", mem.rss)),
                "private": int(getattr(mem, "private", getattr(mem, "vms", 0))),
                "threads": int(threads),
                "read_bytes": int(getattr(io, "read_bytes", 0) or 0),
                "write_bytes": int(getattr(io, "write_bytes", 0) or 0),
                "read_count": int(getattr(io, "read_count", 0) or 0),
                "write_count": int(getattr(io, "write_count", 0) or 0),
                "other_count": int(getattr(io, "other_count", 0) or 0),
                "other_bytes": int(getattr(io, "other_bytes", 0) or 0),
                # Windows only: psutil has no page faults on other systems.
                "page_faults": int(getattr(mem, "num_page_faults", 0) or 0),
                "ctx_switches": int(switches),
            })
        due = (self._last_census is None or now - self._last_census >= self.census_interval)
        if census or (census is None and due):
            self.census_once(now, alive)
        self.cost["passes"] += 1
        self.cost["wall_s"] += time.perf_counter() - wall
        self.cost["cpu_s"] += time.thread_time() - cpu

    # -------------------------------------------------------- thread census

    def census_once(self, now: float, pids) -> None:
        wall = time.perf_counter()
        self._last_census = now
        snapshot = None
        try:
            snapshot = self._system_threads.snapshot(set(pids))
        except (OSError, ValueError, struct.error):
            snapshot = None
        for pid in pids:
            if snapshot is not None:
                threads = snapshot.get(pid)
                if threads is None:
                    continue  # gone since its sample
            else:
                try:
                    threads = [(th.id, th.user_time, th.system_time, 0)
                               for th in self._procs[pid].threads()]
                except (psutil.Error, OSError, KeyError):
                    continue
            self._census_update(pid, now, threads)
        self.cost["census_passes"] += 1
        self.cost["census_wall_s"] += time.perf_counter() - wall

    @staticmethod
    def _retire(state: dict, record: dict) -> None:
        cell = state["retired"].setdefault(record["group"], [0.0, 0.0, 0])
        cell[0] += record["user"] - record["base"][0]
        cell[1] += record["kernel"] - record["base"][1]
        cell[2] += record["ctx"] - record["base"][2]

    def _census_update(self, pid: int, now: float, threads) -> None:
        state = self._census_state.get(pid)
        first = state is None
        if first:
            state = self._census_state[pid] = {"live": {}, "retired": {}, "seen": {}}
        # An attached process's threads count from its first census.
        from_now = first and pid in (self._preexisting or ())
        live, seen = state["live"], state["seen"]
        current = set()
        for tid, user, kernel, switches in threads:
            current.add(tid)
            switches = int(switches or 0)
            group = thread_group(self._names.name(pid, tid))
            record = live.get(tid)
            if record is not None and (user + 1e-6 < record["user"]
                                       or kernel + 1e-6 < record["kernel"]):
                # Its time went down: the id belongs to a new thread now.
                self._retire(state, live.pop(tid))
                record = None
            if record is None:
                base = (user, kernel, switches) if from_now else (0.0, 0.0, 0)
                live[tid] = {"base": base, "group": group, "user": user, "kernel": kernel,
                             "ctx": switches}
                seen[group] = seen.get(group, 0) + 1
                continue
            if record["group"] != group:
                # Named after it started: all its time counts under its name.
                seen[record["group"]] = max(0, seen.get(record["group"], 1) - 1)
                seen[group] = seen.get(group, 0) + 1
            record.update(group=group, user=user, kernel=kernel, ctx=switches)
        for tid in [tid for tid in live if tid not in current]:
            self._retire(state, live.pop(tid))
        groups: Dict[str, list] = {}
        for group, (user, kernel, switches) in state["retired"].items():
            groups[group] = [user, kernel, switches, 0]
        for record in live.values():
            cell = groups.setdefault(record["group"], [0.0, 0.0, 0, 0])
            cell[0] += record["user"] - record["base"][0]
            cell[1] += record["kernel"] - record["base"][1]
            cell[2] += record["ctx"] - record["base"][2]
            cell[3] += 1
        self.census.setdefault(pid, []).append((now, {
            group: [round(u, 3), round(k, 3), int(c), n] for group, (u, k, c, n) in groups.items()
        }))

    def _threads_in_window(self, pid: int, since: float, until: Optional[float]):
        """``{group: {...}}`` of one process between two censuses, or None."""
        snaps = self.census.get(pid) or []
        ending = [s for s in snaps if until is None or s[0] < until]
        if not ending:
            return None
        last = ending[-1][1]
        starting = [s for s in snaps if s[0] < since] if since else []
        base = starting[-1][1] if starting else {}
        groups = {}
        for group, (user, kernel, switches, alive) in last.items():
            bu, bk, bc = (base.get(group) or [0.0, 0.0, 0])[:3]
            groups[group] = {"user_s": round(user - bu, 3), "kernel_s": round(kernel - bk, 3),
                             "ctx_switches": int(switches - bc), "threads_alive": alive,
                             "threads_seen": (self._census_state.get(pid) or {}).get(
                                 "seen", {}).get(group, 0)}
        return dict(sorted(groups.items(), key=lambda kv: -(kv[1]["user_s"] + kv[1]["kernel_s"])))

    # ------------------------------------------------------------- running

    def _run(self) -> None:
        while not self._stop.is_set():
            self.sample_once()
            self._stop.wait(self.interval)

    def start(self) -> "ProcessTreeSampler":
        self.sample_once()
        self._thread = threading.Thread(target=self._run, name="BenchSampler", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self.sample_once(census=True)

    # ------------------------------------------------------------ reading

    def _base(self, pid: int, samples: List[dict]) -> dict:
        """What a process's counters count from in a whole-run view."""
        if pid in (self._preexisting or set()):
            return samples[0]
        return _ZERO

    def summary(self, since: float = 0.0, until: Optional[float] = None) -> dict:
        """Totals per process and for the tree over the samples with
        ``since <= t < until`` (sampler seconds; ``until`` None: to the end).
        Counters run from the last sample before ``since`` to the last
        before ``until``, so the windows of a run add up to its total.
        A process that started at or after ``until`` is left out."""
        processes = []
        end_t = max((s[-1]["t"] for s in self.samples.values() if s), default=0.0)
        # The window's last pass: a process sampled then was alive at its end.
        last_pass = end_t if until is None else max(
            (s["t"] for samples in self.samples.values() for s in samples if s["t"] < until),
            default=0.0)
        for pid, samples in self.samples.items():
            if until is not None and samples[0]["t"] >= until:
                continue  # not started yet in this window
            ending = [s for s in samples if until is None or s["t"] < until]
            last = ending[-1]
            window = [s for s in ending if s["t"] >= since] or [last]
            if since and samples[0]["t"] < since:
                # Counted from the window start.
                base = max((s for s in samples if s["t"] < since), key=lambda s: s["t"])
            else:
                # Running before sampling started: what it did before is not
                # this run's. Started later: from zero.
                base = self._base(pid, samples)
            ws = [s["working_set"] for s in window]

            def delta(name, last=last, base=base):
                return (last.get(name, 0) or 0) - (base.get(name, 0) or 0)

            row = {
                "pid": pid,
                "role": self._roles.get(pid, "unknown"),
                "user_s": round(delta("user_s"), 3),
                "kernel_s": round(delta("kernel_s"), 3),
                "cpu_s": round(delta("user_s") + delta("kernel_s"), 3),
                "working_set_median": int(statistics.median(ws)),
                "working_set_peak": int(max(ws)),
                "private_peak": int(max(s["private"] for s in window)),
                "threads_median": int(statistics.median(s["threads"] for s in window)),
                "threads_peak": int(max(s["threads"] for s in window)),
                "read_bytes": int(delta("read_bytes")),
                "write_bytes": int(delta("write_bytes")),
                "read_count": int(delta("read_count")),
                "write_count": int(delta("write_count")),
                "other_count": int(delta("other_count")),
                "other_bytes": int(delta("other_bytes")),
                "page_faults": int(delta("page_faults")),
                "ctx_switches": int(delta("ctx_switches")),
                "alive_at_end": last["t"] >= last_pass - self.interval / 2,
            }
            groups = self._threads_in_window(pid, since, until)
            if groups is not None:
                row["threads_by_group"] = groups
                row["cpu_in_unseen_threads_s"] = round(
                    row["cpu_s"] - sum(g["user_s"] + g["kernel_s"] for g in groups.values()), 3)
            processes.append(row)
        # The tree at each pass: the samples of one pass share their time. (By
        # the second, two passes in one second counted every process twice.)
        timeline: Dict[float, Dict[int, int]] = {}
        for pid, samples in self.samples.items():
            for s in samples:
                if s["t"] >= since and (until is None or s["t"] < until):
                    timeline.setdefault(s["t"], {})[pid] = s["working_set"]
        totals = [sum(pids.values()) for pids in timeline.values()] or [0]
        by_role: Dict[str, dict] = {}
        for p in processes:
            cell = by_role.setdefault(p["role"], {
                "processes": 0, "user_s": 0.0, "kernel_s": 0.0, "cpu_s": 0.0, "read_bytes": 0,
                "write_bytes": 0, "read_count": 0, "write_count": 0, "other_count": 0,
                "other_bytes": 0, "page_faults": 0, "ctx_switches": 0})
            cell["processes"] += 1
            for name in cell:
                # Only the numbers (not the census added below for an earlier
                # process of this role).
                if name not in ("processes", "threads_by_group"):
                    cell[name] += p[name]
            for group, values in (p.get("threads_by_group") or {}).items():
                into = cell.setdefault("threads_by_group", {}).setdefault(
                    group, {"user_s": 0.0, "kernel_s": 0.0, "ctx_switches": 0})
                for name in into:
                    into[name] += values[name]
        for cell in by_role.values():
            for name in ("user_s", "kernel_s", "cpu_s"):
                cell[name] = round(cell[name], 3)
            if "threads_by_group" in cell:
                cell["threads_by_group"] = {
                    group: {k: round(v, 3) if isinstance(v, float) else v for k, v in values.items()}
                    for group, values in sorted(cell["threads_by_group"].items(),
                                                key=lambda kv: -(kv[1]["user_s"]
                                                                 + kv[1]["kernel_s"]))}
        window_end = end_t if until is None else min(until, end_t)
        return {
            "processes": sorted(processes, key=lambda p: -p["cpu_s"]),
            "total_cpu_s": round(sum(p["cpu_s"] for p in processes), 3),
            "total_user_s": round(sum(p["user_s"] for p in processes), 3),
            "total_kernel_s": round(sum(p["kernel_s"] for p in processes), 3),
            "total_working_set_median": int(statistics.median(totals)),
            "total_working_set_peak": int(max(totals)),
            "total_page_faults": sum(p["page_faults"] for p in processes),
            "total_read_bytes": sum(p["read_bytes"] for p in processes),
            "total_write_bytes": sum(p["write_bytes"] for p in processes),
            # Most processes alive at once (was every process ever seen, so a
            # broker that restarted counted twice), and every one seen.
            "process_count_peak": max((len(p) for p in timeline.values()), default=0),
            "processes_seen": len(processes),
            "threads_total_median": sum(p["threads_median"] for p in processes),
            "by_role": by_role,
            "window_s": round(max(0.0, window_end - since), 3),
            "sampler": self.cost_summary(),
        }

    def cost_summary(self) -> dict:
        """The sampler's own cost: passes, wall and CPU seconds, censuses."""
        return {
            "interval_s": self.interval,
            "census_interval_s": self.census_interval,
            "passes": self.cost["passes"],
            "wall_s": round(self.cost["wall_s"], 3),
            "cpu_s": round(self.cost["cpu_s"], 3),
            "census_passes": self.cost["census_passes"],
            "census_wall_s": round(self.cost["census_wall_s"], 3),
            "census_by_snapshot": self._system_threads._query is not None,
        }

    def timeline(self, step: float = 10.0) -> List[dict]:
        """Every ``step`` seconds: per role the cumulative user and kernel
        seconds and bytes read and written since the run's start, and the
        working set of its processes alive at that time; for all processes
        the working set then and its peak over the step (passes, not a sum
        of per-process peaks)."""
        passes = sorted({s["t"] for samples in self.samples.values() for s in samples})
        if not passes or step <= 0:
            return []
        totals: Dict[float, int] = {}
        for samples in self.samples.values():
            for s in samples:
                totals[s["t"]] = totals.get(s["t"], 0) + s["working_set"]
        times = {pid: [s["t"] for s in samples] for pid, samples in self.samples.items()}
        end = passes[-1]
        out = []
        for i in range(max(1, int(math.ceil(end / step)))):
            low, high = i * step, min(end, (i + 1) * step)
            at = passes[bisect.bisect_right(passes, high) - 1]
            roles: Dict[str, dict] = {}
            for pid, samples in self.samples.items():
                j = bisect.bisect_right(times[pid], high) - 1
                if j < 0:
                    continue
                s, base = samples[j], self._base(pid, samples)
                cell = roles.setdefault(self._roles.get(pid, "unknown"), {
                    "user_s": 0.0, "kernel_s": 0.0, "read_bytes": 0, "write_bytes": 0,
                    "working_set": 0})
                for name in ("user_s", "kernel_s", "read_bytes", "write_bytes"):
                    cell[name] += (s.get(name, 0) or 0) - (base.get(name, 0) or 0)
                if s["t"] == at:
                    cell["working_set"] += s["working_set"]
            for cell in roles.values():
                cell["user_s"] = round(cell["user_s"], 2)
                cell["kernel_s"] = round(cell["kernel_s"], 2)
            in_step = [total for t, total in totals.items() if (i == 0 or t > low) and t <= high]
            out.append({
                "t": round(high, 1),
                "roles": roles,
                "working_set_total": totals.get(at, 0),
                "working_set_peak": max(in_step) if in_step else totals.get(at, 0),
            })
        return out
