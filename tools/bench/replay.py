"""Replay a flight's texture reads against an AutoOrtho mount and measure it.

Performance plan, item 0. Two ways to run:

``--attach``
    AutoOrtho is already running and streaming (started normally, X-Plane
    closed): its parent, mount worker, brokers and stats all count, exactly as
    in a flight. Give its scenery mount with ``--mountpoint``; the parent is
    found by process name, or pass ``--pid``.

``--launch-worker``
    Start one mount worker alone (``AO_RUN_MODE=mount_worker``) for a quick
    worker-only A/B. No brokers or stats server run then; downloads go direct.

The trace is a file recorded with ``AO_READ_TRACE`` (autoortho/read_trace.py)
or made by ``make_scenario.py``. Its ``pos`` events are fed to AutoOrtho by a
fake X-Plane on the dataref UDP port, so ``flight_is_starting()`` goes false
after the load as in a real flight. Reads native code answered in the
recorded flight have no events of their own; they are put back from the
levels on each release (``with_native_reads``; ``--no-native-reads`` replays
only what was recorded).

Before timing, orphaned broker processes of earlier runs are killed, the run
refuses to start while other processes use more than one core (``--force``
overrides), and the log level the mount runs at is printed (the shipped
default is DEBUG).

    python tools/bench/replay.py --attach --mountpoint "X:/.../z_ao_eur" \\
        --trace tools/bench/scenarios/cruise-cold.trace --label B0 --out runs/

Output: one JSON per run, read by ``compare.py``.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import queue
import re
import statistics
import subprocess
import sys
import threading
import time
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import psutil  # noqa: E402

import scorecard  # noqa: E402
from autoortho import read_pattern, read_trace  # noqa: E402
from fake_xplane import FakeXPlane, TracePositions, wait_for_subscriber  # noqa: E402
from sampler import ProcessTreeSampler  # noqa: E402

# Counters the plan judges items by (STATS lines of the AutoOrtho log).
COUNTERS = (
    "native_teams_released", "native_partial_dds_cleared", "native_partial_strict_build",
    "native_mipmap_threshold_miss", "read_wait_ended_all_settled",
    "dds_direct_opens", "dds_direct_partial_opens", "dds_direct_partial_fallbacks",
    "dds_direct_fallbacks", "mm0_served_exact_bytes", "mm0_served_lower_zl_bytes",
    "mm0_served_missing_bytes", "near_reads_real", "near_reads_standin",
    "prefetch_admission_no_capacity", "chunk_hit", "chunk_miss", "chunk_no_imagery",
    "chunk_no_imagery_remembered", "bytes_dl", "local_cache_write_backpressure",
    "prefetch_lease_held_for_rows", "prefetch_lease_row_hold_expired",
    # Hybrid read path plan: native reads, why opens are not direct, policies.
    "dds_native_opens", "dds_native_reads", "dds_native_deferred",
    "dds_native_deferred_rows", "dds_native_deferred_level", "dds_direct_no_imagery_opens",
    "dds_direct_skip_no_entry", "dds_direct_skip_zoom", "dds_direct_skip_stale",
    "dds_direct_skip_healing", "dds_direct_skip_partial_no_level",
    "dds_direct_skip_partial_coarse", "dds_direct_skip_size", "dds_direct_skip_live_tile",
    "reads_wanted_real", "reads_wanted_standin",
    # Ready share plan: the cache's evictions, partial entries while loading.
    "dds_cache_evicted", "dds_direct_loading_opens", "dds_direct_loading_fallbacks",
    # Its step 1c, the native open.
    "native_getattr", "native_opens", "native_opens_unread", "native_late_opens",
    "native_late_direct", "native_late_live", "native_late_outgrown",
    "native_releases_queued", "native_notes_dropped", "native_ready_puts_refused",
    "native_ready_misses_dds", "native_open_no_slot",
    *(f"wait_policy_{p}_{k}" for p in ("quality", "balanced", "smooth")
      for k in ("reads", "read_ms_total", "near_standins")),
)


# --------------------------------------------------------------- prechecks


def kill_orphaned_brokers() -> int:
    """Kill multiprocessing children of this Python whose parent is gone."""
    killed = 0
    me = os.path.normcase(os.path.abspath(sys.executable))
    for proc in psutil.process_iter(["pid", "cmdline", "exe"]):
        try:
            cmdline = " ".join(proc.info.get("cmdline") or [])
            if "spawn_main" not in cmdline:
                continue
            exe = os.path.normcase(os.path.abspath(proc.info.get("exe") or ""))
            if exe != me:
                continue
            match = re.search(r"parent_pid=(\d+)", cmdline)
            if match and psutil.pid_exists(int(match.group(1))):
                continue
            proc.kill()
            killed += 1
        except (psutil.Error, OSError):
            continue
    return killed


def busy_cores(exclude=(), seconds: float = 3.0) -> float:
    """Cores used by processes outside ``exclude`` (pids), over ``seconds``."""
    exclude = set(exclude) | {os.getpid(), 0}
    procs = []
    for proc in psutil.process_iter(["name"]):
        if proc.pid in exclude:
            continue
        # Windows reports its idle time as the "System Idle Process"'s CPU.
        if (proc.info.get("name") or "").lower() in ("system idle process", "idle"):
            continue
        try:
            proc.cpu_percent(None)
            procs.append(proc)
        except (psutil.Error, OSError):
            continue
    time.sleep(seconds)
    total = 0.0
    for proc in procs:
        try:
            total += proc.cpu_percent(None)
        except (psutil.Error, OSError):
            continue
    return total / 100.0


def find_autoortho_parent() -> int | None:
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = " ".join(proc.info.get("cmdline") or [])
            if "autoortho" not in cmdline.lower() or "spawn_main" in cmdline:
                continue
            if proc.environ().get("AO_RUN_MODE"):
                continue
            return proc.pid
        except (psutil.Error, OSError):
            continue
    return None


def config_log_level(home: str | None = None) -> str:
    path = os.path.join(home or os.path.expanduser("~"), ".autoortho")
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if line.strip().startswith("file_log_level"):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return "DEBUG (default)"


# The parent writes this line at every start: it divides the log, which
# outlives restarts, into app sessions.
SESSION_MARK = "AutoOrtho version: "


def session_stats(log_path: str | None) -> tuple:
    """``(stats, session)``: the last ``STATS: {...}`` line of the latest app
    session in an AutoOrtho log, as a dict ({} when that session wrote none
    yet), and that session's start line (None when the log does not show
    it). STATS counters run from the app's start, so a difference is only
    meaningful within one session: the last line before a restart, less
    the first after it, gave negative counts (ready share plan, R15).

    The log rotates at 10 MB (``autoortho.log.1`` to ``.5``, the highest the
    oldest), about every 45 minutes: the rotated files beside ``log_path``
    are read first, oldest first, as ``scorecard.stats_series`` does. Read
    alone, the current file loses the start line at the first rotation, and
    a two-hour replay looked like a restart (ref1's warm replay, 2026-12-04)."""
    if not log_path or not os.path.exists(log_path):
        return {}, None
    rotated = [f"{log_path}.{n}" for n in range(9, 0, -1) if os.path.exists(f"{log_path}.{n}")]
    last = None
    session = None
    for path in rotated + [log_path]:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if "STATS: {" in line:
                    last = line
                elif SESSION_MARK in line:
                    session = line.strip()
                    last = None
    if last is None:
        return {}, session
    try:
        return ast.literal_eval(last.split("STATS: ", 1)[1].strip()), session
    except (ValueError, SyntaxError):
        return {}, session


def last_stats(log_path: str | None) -> dict:
    """The last ``STATS: {...}`` line of the log's latest app session."""
    return session_stats(log_path)[0]


def counter_deltas(before: dict, after: dict) -> dict:
    return {
        name: (after.get(name, 0) or 0) - (before.get(name, 0) or 0)
        for name in COUNTERS
        if isinstance(after.get(name, 0), (int, float))
    }


def is_texture(path: str) -> bool:
    return str(path).lower().endswith(".dds")


# ------------------------------------------------- reads native code answered

STANDIN_CHUNK = read_pattern.XPLANE_CHUNK


def _sharpest_wanted(levels, reads) -> int | None:
    """The sharpest level a sequence of ``(offset, length)`` reads wanted."""
    cursor = read_pattern.ReadCursor()
    wanted = set()
    for offset, length in reads:
        _header, level, _first = read_pattern.classify(levels, cursor, offset, length)
        if level is not None:
            wanted.add(int(level))
    return min(wanted) if wanted else None


def _standin_reads(levels, level: int) -> list:
    """X-Plane's reads of a file it wants at ``level``, as read_pattern.py
    describes them: the header chunk, then 64 KB chunks from the one holding
    the level's start to the end of the file (make_scenario.py's rule)."""
    end = levels[-1].endpos
    reads = [(0, min(STANDIN_CHUNK, end))]
    start = max(STANDIN_CHUNK, levels[level].startpos // STANDIN_CHUNK * STANDIN_CHUNK)
    for offset in range(start, end, STANDIN_CHUNK):
        reads.append((offset, min(STANDIN_CHUNK, end - offset)))
    return reads


def with_native_reads(events: list) -> tuple:
    """``(events, counts)``: the trace with reads put back for the opens
    native code answered in the recorded flight, and what was added.

    Those reads have no events: the release carries only the levels they
    wanted (``levels``, traces from 2026-12-02). Replayed without them, an
    open that was ready in the flight read nothing, and fell out of the
    scorecard's count (ref1's warm replay, 2026-12-04: 933 opens, 70 %
    printed for 84 %).

    X-Plane reads a level the same way every time (read_pattern.py): the
    header chunk, then from the chunk holding the start of the sharpest
    level it wants to the end of the file, in pieces the file system sizes.
    So a native open gets the reads the trace recorded for opens of a file
    of the same size that wanted the same sharpest level (their most common
    sequence), or 64 KB stand-ins where the trace has none. They go right
    after the open, as X-Plane reads as soon as it is answered (native opens
    lasted 10 ms at the median in ref1). A native open that also has
    recorded reads (it fell back to a live tile) is left as recorded."""
    sizes = scorecard.sizes_from_reads(events)
    opens = {}  # index of each open by its pairing key
    recorded = defaultdict(list)  # open index -> its recorded (offset, length)
    native = []  # (open index, sharpest native level)
    current = {}
    for index, event in enumerate(events):
        op = event.get("op")
        path = event.get("path")
        if op not in ("open", "read", "release") or not path or not is_texture(path):
            continue
        key = event.get("fh") or path
        if op == "open":
            current[key] = index
            opens[index] = event
            continue
        at = current.get(key)
        if at is None:
            continue
        if op == "read":
            try:
                recorded[at].append((int(event["offset"]), int(event["length"])))
            except (KeyError, TypeError, ValueError):
                pass
        else:
            current.pop(key, None)
            levels = [int(level) for level in event.get("levels") or ()]
            if levels:
                native.append((at, min(levels)))

    def size_of(open_event):
        size = open_event.get("size") or sizes.get(open_event["path"])
        return int(size) if size else None

    shapes = defaultdict(lambda: defaultdict(int))  # (size, level) -> reads -> opens
    for at, reads in recorded.items():
        size = size_of(opens[at])
        layout = scorecard.dds_levels(size)
        if not layout or not reads or reads[0][0] != 0:
            continue  # without the header chunk it is not a whole sequence
        sharpest = _sharpest_wanted(layout, reads)
        if sharpest is not None:
            shapes[(size, sharpest)][tuple(reads)] += 1

    counts = {"opens": 0, "reads": 0, "from_trace": 0, "standin": 0,
              "left_as_recorded": 0, "no_size": 0}
    added = {}
    for at, level in native:
        if recorded.get(at):
            counts["left_as_recorded"] += 1
            continue
        size = size_of(opens[at])
        layout = scorecard.dds_levels(size)
        if not layout:
            counts["no_size"] += 1
            continue
        level = min(level, len(layout) - 1)
        seen = shapes.get((size, level))
        if seen:
            # Most common first; the first seen wins a tie (dicts keep order).
            reads = max(seen.items(), key=lambda item: item[1])[0]
            counts["from_trace"] += 1
        else:
            reads = _standin_reads(layout, level)
            counts["standin"] += 1
        open_event = opens[at]
        added[at] = [
            {"t": open_event.get("t", 0.0), "op": "read", "path": open_event["path"],
             "offset": offset, "length": length, "fh": open_event.get("fh"),
             "synth": "native"}
            for offset, length in reads
        ]
        counts["opens"] += 1
        counts["reads"] += len(reads)
    if not added:
        return events, counts
    out = []
    for index, event in enumerate(events):
        out.append(event)
        out.extend(added.get(index, ()))
    return out, counts


# ------------------------------------------------------------------ replay


class Replayer:
    def __init__(self, mountpoint: str, events: list, speed: float = 1.0, threads: int = 16):
        self.mountpoint = mountpoint
        self.events = [e for e in events if e.get("op") in ("open", "read", "release")]
        self.speed = max(0.01, float(speed))
        self.started = None
        self.latencies = []
        self.slowest = []
        self.errors = 0  # texture opens and reads that failed: the run fails
        self.scenery_errors = 0  # .ter and .dsf opens the root may not have
        self.bytes_read = 0
        # What X-Plane waits for around its reads: one (read?, open ms,
        # close ms) per texture open, with the file system's own share.
        self.opens = []
        self._opening = {}  # open file -> [read?, open ms]
        self._lanes = defaultdict(queue.Queue)
        self._handles = {}
        self._pool = queue.Queue()
        self._threads = [
            threading.Thread(target=self._work, daemon=True, name=f"replay-{i}")
            for i in range(threads)
        ]
        self._lane_busy = set()
        self._lock = threading.Lock()

    def _path(self, trace_path: str) -> str:
        return os.path.join(self.mountpoint, trace_path.lstrip("/\\"))

    def clock(self) -> float:
        if self.started is None:
            return 0.0
        return (time.monotonic() - self.started) * self.speed

    def _run_event(self, event: dict) -> None:
        path = self._path(event["path"])
        op = event["op"]
        # The recorded handle pairs an open with its reads and release when
        # the trace has one (2026-12-02 on); otherwise the path does.
        key = event.get("fh") or event["path"]
        if op == "open":
            started = time.perf_counter()
            try:
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
                if is_texture(event["path"]):
                    self._opening[fd] = [False, (time.perf_counter() - started) * 1000.0]
                self._handles.setdefault(key, []).append(fd)
            except OSError:
                if is_texture(event["path"]):
                    self.errors += 1
                else:
                    self.scenery_errors += 1
        elif op == "read":
            fds = self._handles.get(key)
            fd = fds[-1] if fds else None
            opened_here = False
            if fd is None:
                try:
                    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
                    opened_here = True
                except OSError:
                    self.errors += 1
                    return
            opening = self._opening.get(fd)
            if opening is not None and not opened_here:
                opening[0] = True
            started = time.monotonic()
            try:
                os.lseek(fd, int(event["offset"]), os.SEEK_SET)
                data = os.read(fd, int(event["length"]))
                self.bytes_read += len(data)
            except OSError:
                self.errors += 1
                data = b""
            ms = (time.monotonic() - started) * 1000.0
            with self._lock:
                self.latencies.append(ms)
                self.slowest.append((ms, event["path"], event["offset"], event["t"]))
                if len(self.slowest) > 400:
                    self.slowest.sort(reverse=True)
                    del self.slowest[100:]
            if opened_here:
                os.close(fd)
        elif op == "release":
            fds = self._handles.get(key)
            if fds:
                fd = fds.pop()
                # Before the close: the number may be another open's after it.
                opening = self._opening.pop(fd, None)
                started = time.perf_counter()
                try:
                    os.close(fd)
                except OSError:
                    pass
                if opening is not None:
                    closing = (time.perf_counter() - started) * 1000.0
                    self.opens.append((opening[0], opening[1], closing))

    def _work(self) -> None:
        while True:
            key = self._pool.get()
            if key is None:
                return
            lane = self._lanes[key]
            while True:
                try:
                    event = lane.get_nowait()
                except queue.Empty:
                    break
                self._run_event(event)
            with self._lock:
                self._lane_busy.discard(key)
                if not lane.empty() and key not in self._lane_busy:
                    self._lane_busy.add(key)
                    self._pool.put(key)

    def run(self) -> float:
        """Replay on the recorded timeline (scaled by ``speed``)."""
        for thread in self._threads:
            thread.start()
        self.started = time.monotonic()
        for event in self.events:
            delay = float(event["t"]) / self.speed - (time.monotonic() - self.started)
            if delay > 0:
                time.sleep(delay)
            key = event["path"]
            self._lanes[key].put(event)
            with self._lock:
                if key not in self._lane_busy:
                    self._lane_busy.add(key)
                    self._pool.put(key)
        # Let every lane drain.
        while True:
            with self._lock:
                busy = bool(self._lane_busy)
            if not busy:
                break
            time.sleep(0.05)
        for _ in self._threads:
            self._pool.put(None)
        for fds in self._handles.values():
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
        return time.monotonic() - self.started

    def open_times(self) -> dict:
        """Texture opens and closes as a program sees them, the ones that
        read nothing apart (ready share plan, K2 and step 1c)."""
        out = {}
        for name, wanted in (("unread", False), ("read", True)):
            pairs = [(o, c) for read, o, c in self.opens if read == wanted]
            row = {"count": len(pairs)}
            for part, values in (
                ("open", sorted(o for o, _c in pairs)), ("close", sorted(c for _o, c in pairs)),
            ):
                at = lambda p, v=values: round(v[min(len(v) - 1, int(len(v) * p))], 3) if v else None
                row.update({
                    f"{part}_ms_p50": at(0.50), f"{part}_ms_p95": at(0.95),
                    f"{part}_ms_total": round(sum(values), 1),
                })
            out[name] = row
        return out

    def summary(self) -> dict:
        lat = sorted(self.latencies) or [0.0]

        def pct(p):
            return round(lat[min(len(lat) - 1, int(len(lat) * p))], 2)

        self.slowest.sort(reverse=True)
        return {
            "opens": sum(1 for e in self.events if e["op"] == "open" and is_texture(e["path"])),
            "scenery_opens": sum(
                1 for e in self.events if e["op"] == "open" and not is_texture(e["path"])
            ),
            "reads": len(self.latencies),
            "errors": self.errors,
            "scenery_errors": self.scenery_errors,
            "bytes_read": self.bytes_read,
            "read_ms_p50": pct(0.50),
            "read_ms_p95": pct(0.95),
            "read_ms_p99": pct(0.99),
            "read_ms_max": round(lat[-1], 2),
            "read_ms_total": round(sum(self.latencies), 1),
            "open_times": self.open_times(),
            "slowest_reads": [
                {"ms": round(ms, 1), "path": path, "offset": offset, "t": t}
                for ms, path, offset, t in self.slowest[:20]
            ],
        }


def launch_worker(root: str, mountpoint: str, home: str | None, log_file: str) -> subprocess.Popen:
    env = dict(os.environ)
    env["AO_RUN_MODE"] = "mount_worker"
    if home:
        env["USERPROFILE"] = home
        env["HOME"] = home
    handle = open(log_file, "a", encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-m", "autoortho", "--root", root, "--mountpoint", mountpoint],
        cwd=REPO, env=env, stdout=handle, stderr=subprocess.STDOUT,
    )


def wait_for_mount(mountpoint: str, timeout: float = 120.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(os.path.join(mountpoint, "textures")):
            return True
        time.sleep(0.5)
    return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--attach", action="store_true")
    mode.add_argument("--launch-worker", action="store_true")
    parser.add_argument("--trace", required=True)
    parser.add_argument("--mountpoint", required=True)
    parser.add_argument("--root", help="scenery root for --launch-worker")
    parser.add_argument("--home", help="isolated home (config) for --launch-worker")
    parser.add_argument("--pid", type=int, help="AutoOrtho parent pid for --attach")
    parser.add_argument("--udp-port", type=int, default=49000)
    parser.add_argument("--speed", type=float, default=1.0)
    parser.add_argument("--threads", type=int, default=16)
    parser.add_argument("--log", default=os.path.expanduser("~/.autoortho-data/logs/autoortho.log"))
    parser.add_argument("--label", default="run")
    parser.add_argument("--scenario", default=None)
    parser.add_argument("--out", default=os.path.join(HERE, "runs"))
    parser.add_argument("--force", action="store_true", help="run on a busy PC")
    parser.add_argument("--no-feed", action="store_true", help="no fake X-Plane")
    parser.add_argument("--no-native-reads", action="store_true",
                        help="replay only the reads the trace recorded, not the ones"
                             " native code answered, as runs up to ref1's warm replay did")
    args = parser.parse_args(argv)

    events = read_trace.load(args.trace)
    if not events:
        print(f"{args.trace} holds no events", file=sys.stderr)
        return 2
    native = None
    if not args.no_native_reads:
        events, native = with_native_reads(events)
        print(f"Reads native code answered in the flight: {native['reads']} put back for"
              f" {native['opens']} opens ({native['from_trace']} as the trace read the same"
              f" level, {native['standin']} stand-ins; {native['left_as_recorded']} left as"
              f" recorded, {native['no_size']} without a size)")
    killed = kill_orphaned_brokers()
    if killed:
        print(f"Killed {killed} orphaned broker process(es) of earlier runs")

    worker = None
    if args.launch_worker:
        if not args.root:
            parser.error("--launch-worker needs --root")
        worker = launch_worker(args.root, args.mountpoint, args.home, os.path.join(args.out, "worker.log"))
        root_pid = worker.pid
    else:
        root_pid = args.pid or find_autoortho_parent()
        if root_pid is None:
            print("No running AutoOrtho found: start it, or pass --pid", file=sys.stderr)
            return 2

    tree = {root_pid}
    try:
        tree |= {p.pid for p in psutil.Process(root_pid).children(recursive=True)}
    except psutil.Error:
        pass
    others = busy_cores(exclude=tree)
    print(f"Other processes use {others:.2f} cores; mount log level: {config_log_level(args.home)}")
    if others > 1.0 and not args.force:
        print("Refusing to time a busy PC (more than one core in use); --force overrides",
              file=sys.stderr)
        if worker is not None:
            worker.terminate()
        return 3

    replayer = Replayer(args.mountpoint, events, speed=args.speed, threads=args.threads)
    fake = None
    if not args.no_feed and any(e.get("op") == "pos" for e in events):
        fake = FakeXPlane(args.udp_port, TracePositions(events, replayer.clock)).start()

    if args.launch_worker and not wait_for_mount(args.mountpoint):
        print("The mount did not appear", file=sys.stderr)
        worker.terminate()
        return 4
    if fake is not None and not wait_for_subscriber(fake, timeout=30.0):
        print("Warning: AutoOrtho did not subscribe to the fake X-Plane feed;"
              " reads run in loading-screen mode", file=sys.stderr)

    stats_before, session_before = session_stats(args.log)
    sampler = ProcessTreeSampler(root_pid).start()
    wall = replayer.run()
    time.sleep(2.0)  # let in-flight background work show up in the samples
    sampler.stop()
    if fake is not None:
        fake.stop()
    stats_after, session_after = session_stats(args.log)

    failures = []
    if session_after != session_before:
        # The counters of two app sessions cannot be subtracted.
        counters = None
        failures.append("AutoOrtho restarted during the run: no counters")
    else:
        counters = counter_deltas(stats_before, stats_after)
        negative = sorted(name for name, value in counters.items() if value < 0)
        if negative:
            failures.append(f"counters went down: {', '.join(negative)}")
    reads = replayer.summary()
    reads["native_put_back"] = native  # None: replayed as recorded (--no-native-reads)
    if reads["errors"]:
        failures.append(f"{reads['errors']} texture opens or reads failed")
    result = {
        "label": args.label,
        "scenario": args.scenario or os.path.splitext(os.path.basename(args.trace))[0],
        "trace": os.path.abspath(args.trace),
        "mode": "attach" if args.attach else "worker",
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "wall_s": round(wall, 2),
        "speed": args.speed,
        "other_cores": round(others, 2),
        "log_level": config_log_level(args.home),
        "feed_packets": fake.packets_sent if fake is not None else 0,
        # This harness's own CPU (reads, fake X-Plane, sampler): what a check
        # of the PC's other load during the run must leave out.
        "harness_cpu_s": round(time.process_time(), 2),
        "reads": reads,
        "resources": sampler.summary(),
        "counters": counters,
        # Not evidence when set: compare.py refuses such runs.
        "failed": "; ".join(failures) or None,
    }
    os.makedirs(args.out, exist_ok=True)
    out = os.path.join(
        args.out, f"{result['scenario']}-{args.label}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    )
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)
    print(f"Wrote {out}")
    print(
        f"reads {result['reads']['reads']}  p50 {result['reads']['read_ms_p50']} ms  "
        f"p95 {result['reads']['read_ms_p95']} ms  max {result['reads']['read_ms_max']} ms  "
        f"CPU {result['resources']['total_cpu_s']} s"
    )
    for name, row in reads["open_times"].items():
        print(
            f"{name} opens {row['count']}  open p50 {row['open_ms_p50']} ms "
            f"p95 {row['open_ms_p95']} ms  close p50 {row['close_ms_p50']} ms  "
            f"total {(row['open_ms_total'] + row['close_ms_total']) / 1000.0:.1f} s"
        )
    if reads["scenery_errors"]:
        print(f"{reads['scenery_errors']} .ter or .dsf opens failed (not counted against the run)")
    if worker is not None:
        worker.terminate()
    if failures:
        print("RUN FAILED: " + "; ".join(failures), file=sys.stderr)
        return 5
    return 0


if __name__ == "__main__":
    sys.exit(main())
