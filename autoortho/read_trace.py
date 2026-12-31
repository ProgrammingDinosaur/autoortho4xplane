"""Record X-Plane's texture opens and reads, for the replay benchmark.

Performance plan, item 0. ``tools/bench/replay.py`` replays a flight's reads
against a mount; this module records them. It is off unless the mount worker
starts with ``AO_READ_TRACE=<file>``: then every DDS open, read and release is
appended to that file as one JSON line, with the time since the first event,
and the aircraft position once a second (``op: "pos"``), which the replay
feeds back through a fake X-Plane.

    {"t": 12.345, "op": "open", "path": "/textures/21728_34432_BI16.dds", "ms": 0.6,
     "tier": "direct", "tid": 1234}
    {"t": 12.350, "op": "read", "path": "...", "offset": 0, "length": 65536, "ms": 4.1,
     "tier": "direct", "tid": 1234, "got": 65536}
    {"t": 13.000, "op": "pos", "lat": 62.06, "lon": -7.27, "agl_m": 950, "hdg": 88, "gs": 120}

    {"t": 12.400, "op": "release", "path": "...", "ms": 0.2, "tid": 1234, "fh": 77,
     "native_reads": 12}
    {"t": 12.344, "op": "getattr", "path": "...", "ms": 0.1, "tid": 1234}
    {"t": 11.002, "op": "open", "path": "/terrain/+21-099_x.ter", "ms": 0.3, "tier": "ter"}

An open's or a read's ``t`` is when it ended (it started ``ms`` earlier);
the same for a release and for a ``getattr`` of a texture, which the file
system asks for every open (traces before 2026-11-26 have neither timing).
``pid`` is the process that asked, where the file system tells: X-Plane's
opens apart from an antivirus's or the indexer's (on opens; ``getattr``
carried it too before 2026-12-02). An open also carries the ``flags`` the
file system passed. ``fh`` is the open's handle, on its open, reads and
release: it pairs them when one texture is open several times at once (none
for a live open, whose handle is 0, nor in traces before 2026-12-02).
``native_reads`` on a release is how many reads native code answered for
that open, which have no events of their own (ready share plan, R15; absent
with a library before aofast 1.2.0), and ``levels`` the levels those reads
wanted, as native code classified them (may miss reads drained in the last
second before the release). ``size`` on a texture open is the file's size,
from which a read's offset gives its level (``tools/bench/scorecard.py``;
both from 2026-12-02). A position may carry X-Plane's window width ``w``
and field of view ``fov``, which scale the rings. ``.ter`` and ``.dsf`` opens and
releases are recorded with tier ``ter`` or ``dsf``: when X-Plane loads an
area, against the position (prediction plan, P0).
With the native open (ready share plan, step 1c) native code answers some
opens, releases and getattrs: they carry ``native_open``, their ``ms`` is the
time inside the native callback, and an open's ``tier`` is what its cache
entry was when it was last looked at.
An open's ``tier`` is what will answer it (``direct``, ``partial``, ``live``;
``native`` when native reads do). A read's ``tier`` is the
path that answered it: ``direct`` or ``partial`` (the cache file),
``live`` (a tile in memory), or ``direct_to_live`` / ``partial_to_live`` when
the file could not answer and the open switched. ``tid`` is the file system's
thread; reads in flight on different threads at once show how many X-Plane
overlaps. ``got`` is the bytes returned.
A read a live tile answered also carries what it served (from 2026-12-09,
OrthoStreamXP gap plan, IN-3): ``served`` is ``real``, ``standin`` (stretched
from a coarser zoom or level) or ``flat`` (missing colour), the worst over
the levels the read needed, or ``header`` for X-Plane's header chunk, which
is answered from the base level by design; ``built`` is 1 when all its
bytes were built when it arrived (a read the cache file could have
answered, or a tile kept in memory), else 0; ``band`` its wait band
(``near``, ``middle``, ``far``). None of the three on a read answered by the
cache file, by native code (real by construction: cache files hold real
levels only) or by a fallback; no ``served`` on a read of the DDS header
alone, and no ``band`` on a header chunk.

Lines are written by a background thread ten times a second: the FUSE
threads only append to a deque. A queue woke that thread for every event, and
in a burst of opens its wake-ups and small writes took a third of the
callbacks' throughput (ready share plan, R16). No Qt and no getortho import
here.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import threading
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

ENV = "AO_READ_TRACE"
_SEPARATORS = (",", ":")


class ReadTrace:
    FLUSH_SECONDS = 0.1

    def __init__(self, path: str, position: Optional[Callable[[], Optional[dict]]] = None):
        self.path = path
        # (t, op, path or None, fields): appended by any thread, written in
        # batches by the writer. deque.append needs no lock.
        self._pending: "collections.deque" = collections.deque()
        self._t0: Optional[float] = None
        self._position = position
        self._stop = threading.Event()
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self._handle = open(path, "a", encoding="utf-8")
        self._writer = threading.Thread(target=self._write_loop, name="ReadTrace", daemon=True)
        self._writer.start()
        self._sampler = None
        if position is not None:
            self._sampler = threading.Thread(
                target=self._position_loop, name="ReadTracePos", daemon=True
            )
            self._sampler.start()

    def _now(self) -> float:
        now = time.monotonic()
        if self._t0 is None:
            self._t0 = now
        return round(now - self._t0, 4)

    def event(self, op: str, path: str, **fields) -> None:
        self._pending.append((self._now(), op, path, fields))

    def event_at(self, when: float, op: str, path: str, **fields) -> None:
        """An event that ended at ``when`` (``time.monotonic()``): what native
        code answered, which reaches Python up to a tenth of a second later
        (``load`` sorts by time)."""
        if self._t0 is None:
            self._t0 = when
        self._pending.append((round(when - self._t0, 4), op, path, fields))

    def _position_loop(self) -> None:
        while not self._stop.wait(1.0):
            if self._t0 is None:
                continue  # nothing read yet
            try:
                position = self._position()
            except Exception:
                position = None
            if position:
                self._pending.append((self._now(), "pos", None, position))

    def _write_loop(self) -> None:
        encode = json.JSONEncoder(separators=_SEPARATORS).encode
        while True:
            stopping = self._stop.wait(self.FLUSH_SECONDS)
            self._write_pending(encode)
            if stopping:
                break
        try:
            self._handle.close()
        except OSError:
            pass

    def _write_pending(self, encode) -> None:
        pending = self._pending
        lines = []
        while True:
            try:
                t, op, path, fields = pending.popleft()
            except IndexError:
                break
            record = {"t": t, "op": op}
            if path is not None:
                record["path"] = path
            for key, value in fields.items():
                if value is not None:
                    record[key] = value
            lines.append(encode(record))
        if not lines:
            return
        try:
            self._handle.write("\n".join(lines) + "\n")
            self._handle.flush()
        except OSError as exc:
            log.warning("Read trace write failed: %s", exc)

    def close(self) -> None:
        self._stop.set()
        self._writer.join(timeout=5.0)


_trace: Optional[ReadTrace] = None
_trace_lock = threading.Lock()


def from_environment(position: Optional[Callable[[], Optional[dict]]] = None) -> Optional[ReadTrace]:
    """The process's trace when ``AO_READ_TRACE`` names a file, else None."""
    global _trace
    path = os.environ.get(ENV, "").strip()
    if not path:
        return None
    with _trace_lock:
        if _trace is None:
            try:
                _trace = ReadTrace(path, position=position)
                log.info("Recording texture reads to %s", path)
            except OSError as exc:
                log.warning("Could not open read trace %s: %s", path, exc)
                return None
        return _trace


def load(path: str) -> list:
    """The events of a trace file, in time order."""
    events = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    events.sort(key=lambda e: float(e.get("t", 0.0)))
    return events


def summarize(events: list, fast_ms: float = 2.0) -> dict:
    """What a recorded flight says about the read path (hybrid read path
    plan, N6).

    * ``opens``, ``ready_opens``: texture opens, and those whose every read
      was answered from the cache file (tier ``direct`` or ``partial``).
    * ``reads`` and ``reads_by_tier``.
    * ``max_overlap``: the most reads in flight at once, and
      ``fast_overlap``: how many reads of ``fast_ms`` or less were in flight
      at once, as {count: reads} (what a native read path would serve).
    * ``ready_open_ms``: p50, p95 and mean time of the opens of ready
      textures, and ``ready_open_time_share``: the share of a ready
      texture's time (its open and its reads) that the open takes. These two
      decide whether a native open (stage S5) is worth building: see gate C
      in docs/developer/hybrid-read-path-plan.md. None in traces recorded
      before opens were timed.
    * ``native_opens``: opens answered by native reads (``native_direct_reads``
      on). Their reads never reach Python and are not in the trace: such an
      open is ready by its own tier, counts in ``ready_open_ms``, and is
      left out of ``ready_open_time_share``, which is then the share over
      textures read in Python (reads slower than native ones, so a lower
      bound of the share with native reads). When its release carries
      ``native_reads`` (traces from 2026-12-02 on), an open native code
      answered no read for is an open that read nothing, as it is.
      ``native_reads`` sums those counts (None when the trace has none).
    * ``scenery_opens``: ``.ter`` and ``.dsf`` opens, by kind; they are not
      texture opens and count nowhere else.
    * ``opens_with_reads``, ``opens_without_reads``: X-Plane (or Windows for
      it) opens a texture about eight times and reads through one of them.
      ``ready_share_of_reading`` is the ready share over the opens that
      read, the one that says how much of a flight came from the cache
      (``ready_share`` is over all opens and cannot pass about 0.15).
      ``by_phase`` gives the same before the first aircraft position
      (``loading``) and after (``flight``); None in a trace without
      positions. ``empty_open_ms``, ``getattr_ms`` and ``release_ms``:
      count, total seconds and median of the opens that read nothing and of
      the two calls around every open (ready share plan, R2, R5 and R8).
      Reads and releases are paired with opens by ``fh`` where the trace has
      it; otherwise (live opens, older traces) by path, so with several
      opens of one texture at once those counts are close, not exact.
    * ``textures_read``, ``ready_textures``, ``ready_texture_share``: the
      same question per texture, which is the number to judge a flight by:
      the textures that were read (or opened natively), and those served
      from the cache file alone. With native reads on and no
      ``native_reads`` on the releases (older traces), an open answered
      natively counts as one that read, since its reads are not in the
      trace: X-Plane's probes of a ready texture are then counted among
      ``opens_with_reads`` and lift ``ready_share_of_reading``; a texture
      counts once however often it is opened.
    """
    opens = 0
    native_opens = 0
    open_tiers = []  # per open: set of tiers its reads used
    open_native = []  # per open: answered by native reads
    open_native_tier = []  # per open: its tier when native code answers it
    open_native_reads = []  # per open: reads native code answered, None: unknown
    open_path = []  # per open: the texture
    open_ms = []  # per open: its time, or None
    read_ms = []  # per open: the time of its reads
    current = {}  # fh, or path for an open without one -> index into open_tiers
    current_by_path = {}  # path -> its latest open (reads without fh)
    scenery_opens = {}  # "ter" / "dsf" -> opens
    by_tier = {}
    intervals = []
    fast = []
    reads = 0
    open_end = []  # per open: when it ended
    getattr_ms = []
    release_ms = []
    first_pos = None  # when the aircraft's position was first known
    texture_tiers = {}  # path -> tiers that served it (reads, native opens)

    def _ms(event):
        try:
            return float(event["ms"])
        except (KeyError, TypeError, ValueError):
            return None

    for event in events:
        op = event.get("op")
        path = event.get("path")
        if op in ("open", "read", "release") and path and not str(path).lower().endswith(".dds"):
            # .ter and .dsf: when X-Plane loads an area, not texture reads.
            if op == "open":
                kind = str(path)[-3:].lower()
                scenery_opens[kind] = scenery_opens.get(kind, 0) + 1
            continue
        fh = event.get("fh")
        if op == "open":
            opens += 1
            index = len(open_tiers)
            current[fh if fh else path] = index
            current_by_path[path] = index
            open_path.append(path)
            open_end.append(float(event.get("t", 0.0)))
            native = bool(event.get("native")) and event.get("tier") in ("direct", "partial")
            native_opens += native
            open_native.append(native)
            # Whether it read is known at its release (native_reads), or
            # assumed when the trace does not say.
            open_native_tier.append(event["tier"] if native else None)
            open_native_reads.append(None)
            open_tiers.append(set())
            try:
                open_ms.append(float(event["ms"]) if "ms" in event else None)
            except (TypeError, ValueError):
                open_ms.append(None)
            read_ms.append(0.0)
        elif op == "read":
            reads += 1
            tier = event.get("tier", "unknown")
            by_tier[tier] = by_tier.get(tier, 0) + 1
            texture_tiers.setdefault(path, set()).add(tier)
            index = current.get(fh) if fh else current_by_path.get(path)
            if index is not None:
                open_tiers[index].add(tier)
            try:
                end = float(event.get("t", 0.0))
                ms = float(event.get("ms", 0.0))
            except (TypeError, ValueError):
                continue
            if index is not None:
                read_ms[index] += ms
            interval = (end - ms / 1000.0, end)
            intervals.append(interval)
            if ms <= fast_ms:
                fast.append(interval)
        elif op == "release":
            index = current.pop(fh if fh else path, None)
            if index is not None:
                if current_by_path.get(path) == index:
                    current_by_path.pop(path, None)
                counted = event.get("native_reads")
                if counted is not None:
                    open_native_reads[index] = int(counted)
            release_ms.append(_ms(event))
        elif op == "getattr":
            getattr_ms.append(_ms(event))
        elif op == "pos" and first_pos is None:
            first_pos = float(event.get("t", 0.0))
    # A native open read something unless its release says it read nothing.
    native_counted = native_read_total = native_empty = 0
    for index, tier in enumerate(open_native_tier):
        if tier is None:
            continue
        counted = open_native_reads[index]
        if counted is None or counted > 0:
            open_tiers[index].add(tier)
            texture_tiers.setdefault(open_path[index], set()).add(tier)
        if counted is not None:
            native_counted += 1
            native_read_total += counted
            native_empty += counted == 0
    ready_indices = [
        i for i, tiers in enumerate(open_tiers)
        if tiers and tiers <= {"direct", "partial"}
    ]
    ready = len(ready_indices)
    timed = [i for i in ready_indices if open_ms[i] is not None]
    ready_open_ms = None
    ready_open_share = None
    if timed:
        values = sorted(open_ms[i] for i in timed)

        def pct(q):
            return round(values[min(len(values) - 1, int(q * (len(values) - 1) + 0.5))], 3)

        ready_open_ms = {
            "p50": pct(0.50), "p95": pct(0.95),
            "mean": round(sum(values) / len(values), 3), "n": len(values),
        }
        in_python = [i for i in timed if not open_native[i]]
        total = sum(open_ms[i] + read_ms[i] for i in in_python)
        if total > 0:
            ready_open_share = round(sum(open_ms[i] for i in in_python) / total, 4)

    def overlaps(spans):
        points = []
        for start, end in spans:
            points.append((start, 1))
            points.append((end, -1))
        points.sort(key=lambda p: (p[0], p[1]))
        depth = 0
        histogram = {}
        for _t, step in points:
            depth += step
            if step > 0:
                histogram[depth] = histogram.get(depth, 0) + 1
        return histogram

    def timing(values):
        """Count, total seconds and median of some calls' times, or None."""
        values = sorted(v for v in values if v is not None)
        if not values:
            return None
        return {
            "n": len(values), "total_s": round(sum(values) / 1000.0, 1),
            "p50": round(values[len(values) // 2], 3),
        }

    # An open read something when a read was paired with it, or when native
    # code answers it (its reads are not in the trace).
    reading = [i for i in range(opens) if open_tiers[i]]
    empty = [i for i in range(opens) if not open_tiers[i]]
    ready_set = set(ready_indices)

    def share_of_reading(indices):
        indices = list(indices)
        if not indices:
            return None
        return round(sum(1 for i in indices if i in ready_set) / len(indices), 4)

    by_phase = None
    if first_pos is not None:
        by_phase = {}
        for name, keep in (("loading", lambda i: open_end[i] <= first_pos),
                           ("flight", lambda i: open_end[i] > first_pos)):
            phase_reading = [i for i in reading if keep(i)]
            by_phase[name] = {
                "opens_with_reads": len(phase_reading),
                "opens_without_reads": sum(1 for i in empty if keep(i)),
                "ready_share_of_reading": share_of_reading(phase_reading),
            }

    ready_textures = sum(
        1 for tiers in texture_tiers.values() if tiers <= {"direct", "partial"}
    )

    all_hist = overlaps(intervals)
    return {
        "opens": opens,
        "ready_opens": ready,
        "ready_share": round(ready / opens, 4) if opens else None,
        "opens_with_reads": len(reading),
        "opens_without_reads": len(empty),
        "ready_share_of_reading": share_of_reading(reading),
        "textures_read": len(texture_tiers),
        "ready_textures": ready_textures,
        "ready_texture_share": (
            round(ready_textures / len(texture_tiers), 4) if texture_tiers else None
        ),
        "empty_open_ms": timing(open_ms[i] for i in empty),
        "by_phase": by_phase,
        "getattr_ms": timing(getattr_ms),
        "release_ms": timing(release_ms),
        "reads": reads,
        "reads_by_tier": by_tier,
        "max_overlap": max(all_hist) if all_hist else 0,
        "fast_overlap": dict(sorted(overlaps(fast).items())),
        "ready_open_ms": ready_open_ms,
        "ready_open_time_share": ready_open_share,
        "native_opens": native_opens,
        "native_reads": (
            {"opens_counted": native_counted, "reads": native_read_total,
             "opens_without_reads": native_empty}
            if native_counted else None
        ),
        "scenery_opens": scenery_opens,
    }


if __name__ == "__main__":  # python -m autoortho.read_trace <trace.jsonl>
    import sys

    print(json.dumps(summarize(load(sys.argv[1])), indent=2))
