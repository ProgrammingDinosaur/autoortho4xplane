"""Cut a recorded flight trace into a replay scenario.

    python tools/bench/cut_trace.py D:\\ao-traces\\ref1.trace --start 2687 --minutes 20 --out cruise.trace

The performance plan's scenarios (``load``, ``cruise-cold``,
``cruise-cached``) are windows of a recorded flight. A window is cut by
opens, not by time alone:

* every file opened in ``[start, start + minutes)`` is kept whole: its
  reads and its release, and the levels the release carries (the reads
  native code answered, which ``replay.py`` puts back), even when they
  fall after the window ends (``--tail`` seconds at most; X-Plane holds a
  texture open for seconds);
* the reads and releases of files opened before the window are dropped:
  X-Plane opened those earlier, and a replay would open the file again for
  each such read;
* positions are kept from the last one before the window, moved to the
  window's first moment, so the fake X-Plane knows where the aircraft is
  from the start, to the last event kept;
* other events (``getattr``) are kept inside the window.

Times are shifted so the window starts at 0. Reads and releases pair with
their open by the recorded handle (``fh``) when the trace has one, else by
path, as in ``replay.py``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from autoortho import read_trace  # noqa: E402

PAIRED = ("open", "read", "release")


def cut(events: list, start: float, end: float, tail: float = 120.0) -> tuple:
    """``(events, counts)``: the window's events shifted to start at 0."""
    kept = []
    held = {}  # key -> stack of "keep" / "drop", one per open
    counts = {"opens": 0, "dropped_before": 0, "dropped_late": 0, "positions": 0}
    last_pos = None
    for event in events:
        t = float(event.get("t", 0.0))
        op = event.get("op")
        if op == "pos":
            if t < start:
                last_pos = event
            elif t < end + tail:
                kept.append(event)
                counts["positions"] += 1
            continue
        if op not in PAIRED:
            if start <= t < end:
                kept.append(event)
            continue
        key = event.get("fh") or event.get("path")
        if op == "open":
            if t < start:
                held.setdefault(key, []).append("drop")
            elif t < end:
                held.setdefault(key, []).append("keep")
                kept.append(event)
                counts["opens"] += 1
            continue
        stack = held.get(key)
        state = stack[-1] if stack else None
        if t < start:
            pass
        elif state == "keep":
            if t < end + tail:
                kept.append(event)
            else:
                counts["dropped_late"] += 1
        elif state == "drop":
            counts["dropped_before"] += 1
        elif t < end:
            # A read or release with no open in the trace at all.
            kept.append(event)
        if op == "release" and stack:
            stack.pop()
    if last_pos is not None:
        first = dict(last_pos)
        first["t"] = start
        kept.insert(0, first)
        counts["positions"] += 1
    shifted = []
    for event in kept:
        moved = dict(event)
        moved["t"] = round(float(event.get("t", 0.0)) - start, 4)
        shifted.append(moved)
    shifted.sort(key=lambda e: e["t"])
    return shifted, counts


def write(events: list, path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event, separators=(",", ":")) + "\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trace")
    parser.add_argument("--start", type=float, default=0.0, help="window start, seconds")
    parser.add_argument("--minutes", type=float, required=True)
    parser.add_argument("--tail", type=float, default=120.0,
                        help="seconds after the window to keep the reads of files opened in it")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    events = read_trace.load(args.trace)
    end = args.start + args.minutes * 60.0
    out, counts = cut(events, args.start, end, args.tail)
    write(out, args.out)
    reads = sum(1 for e in out if e.get("op") == "read")
    print(f"{args.out}: {counts['opens']} opens, {reads} reads, {counts['positions']} positions;"
          f" dropped {counts['dropped_before']} reads and releases of earlier opens,"
          f" {counts['dropped_late']} after the tail")
    return 0


if __name__ == "__main__":
    sys.exit(main())
