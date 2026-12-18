"""Audit synthetic mesh demand against one opt-in imagery capture.

Run from the repository root with python -m tools.bench.pressure_replay.
Only the worker samples available at the time inform each decision. Slow
texture operations are independent evidence joined after the decision.
"""
import argparse
from bisect import bisect_right
from collections import Counter
from contextlib import ExitStack
import csv
import gzip
from heapq import merge
from io import StringIO
import json
from math import isfinite
from pathlib import Path

from autoortho.photogrammetry.admission import INTERVAL_S, RESOURCES, Observer, Sample


# Protect the tick loop from a damaged file or mismatched monotonic clocks.
MAX_DURATION_S = 24 * 60 * 60


def _samples(handle, worker, replay_end):
    previous = None
    for line in handle:
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("Invalid pressure trace record")
        if "end" in row:
            if (previous is None or not isfinite(row["end"]) or row["end"] < previous
                    or handle.readline()):
                raise ValueError("Invalid trace end")
            yield row["end"], worker, None
            return
        sample = Sample(**row)
        previous = sample.recorded
        yield previous, worker, sample
    # A Windows standalone worker can be terminated after the replay.
    # Require complete coverage and never extrapolate the final sample.
    if replay_end is None or previous is None or previous < replay_end:
        raise ValueError("Incomplete pressure trace")
    yield previous, worker, None


def _events(files, replay_end, root_pid):
    with ExitStack() as stack:
        workers = [stack.enter_context(p.open(encoding="utf-8")) for p in files]
        headers = [json.loads(f.readline()) for f in workers]
        parents = {h["parent"] for h in headers}
        pids = {h["pid"] for h in headers}
        if (len(parents) != 1 or len(pids) != len(files)
                or any(h["version"] != 1 or h["workers"] != len(files) for h in headers)):
            raise ValueError("Expected one complete set of workers from one mount session")
        if root_pid is not None and root_pid not in parents | pids:
            raise ValueError("Replay process does not match this capture")
        yield from merge(*(_samples(f, i, replay_end) for i, f in enumerate(workers)),
                         key=lambda event: event[0])


def _replay(path, slow_ms):
    result = json.loads(path.read_text(encoding="utf-8"))
    if result["failed"] or "pressure_clock" not in result:
        raise ValueError("Need a successful replay recorded with pressure tracing")
    clock = result["pressure_clock"]
    start, speed, duration = clock["start"], result["speed"], result["wall_s"]
    if (not all(isfinite(v) for v in (start, speed, duration))
            or speed <= 0 or not 0 < duration <= MAX_DURATION_S):
        raise ValueError("Invalid replay clock")
    starts, ends = [], []
    rows = 0
    with gzip.open(path.with_suffix(".ops.csv.gz"), "rt", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            rows += 1
            if row["kind"] not in ("open", "read") or not row["path"].lower().endswith(".dds"):
                continue
            ms = float(row["ms"])
            began = float(row["start"]) / speed
            if (not isfinite(ms) or ms < 0 or not 0 <= began <= duration + 0.01
                    or int(row["err"])):
                raise ValueError("Invalid DDS operation")
            if ms >= slow_ms:
                # 'start' is the actual start in trace seconds. Duration is
                # measured in wall milliseconds even on accelerated replays.
                starts.append(began)
                ends.append(began + ms / 1000)
    if rows != result["ops_rows"]:
        raise ValueError("Incomplete replay operation file")
    return start, start + duration, clock["root_pid"], sorted(starts), sorted(ends)


def audit(directory, replay=None, slow_ms=50.0, timeline=None):
    """Try one synthetic request per resource every 250 ms of real time."""
    if not isfinite(slow_ms) or slow_ms <= 0:
        raise ValueError("Expected a positive slow operation threshold")
    files = sorted(directory.glob("pressure-*.jsonl"))
    if not files:
        raise ValueError("No worker pressure traces found")
    observer = Observer(len(files))
    start = end = root = None
    if replay is not None:
        start, end, root, starts, ends = _replay(replay, slow_ms)

    if timeline:
        writer = csv.writer(timeline)
        writer.writerow(("elapsed_s", *RESOURCES, "slow_dds_in_progress"))
    proposed = Counter()
    overlaps = Counter()
    blocked = {key: Counter() for key in RESOURCES}
    reblocked = {key: Counter() for key in RESOURCES}
    previous_proposals = set()
    seen = set()
    ticks = 0
    samples = 0
    peak = 0
    for recorded, worker, sample in _events(files, end, root):
        if start is None:
            start = recorded
        if abs(recorded - start) > MAX_DURATION_S:
            raise ValueError("Capture and replay clocks are too far apart")
        if sample is None:
            if end is not None and recorded < end:
                raise ValueError("Worker ended before replay finished")
            if end is None:
                end = recorded
        # Samples at exactly the request time must all arrive first.
        until = recorded if end is None else min(end, recorded)
        while start + ticks * INTERVAL_S < until:
            elapsed = ticks * INTERVAL_S
            reasons = observer.blockers(start + elapsed)
            slow = None
            if replay is not None:
                slow = bisect_right(starts, elapsed) - bisect_right(ends, elapsed)
            for key in RESOURCES:
                if reasons[key]:
                    blocked[key].update(reasons[key])
                    if key in previous_proposals:
                        reblocked[key].update(reasons[key])
                        previous_proposals.remove(key)
                else:
                    proposed[key] += 1
                    previous_proposals.add(key)
                    if slow:
                        overlaps[key] += 1
            if timeline:
                writer.writerow((elapsed, *(
                    "|".join(sorted(reasons[k])) or "propose" for k in RESOURCES
                ), slow))
            ticks += 1
        if sample is None or (end is not None and recorded >= end):
            break  # first worker shutdown ends common coverage
        observer.observe(worker, sample)
        seen.add(worker)
        if recorded >= start:
            samples += 1
            peak = max(peak, sample.values["native_peak"])

    if not ticks or not samples or len(seen) != len(files):
        raise ValueError("No common observations")
    return {
        "workers": len(files),
        "samples": samples,
        "ticks": ticks,
        "peak_native_threads_per_worker": peak,
        "proposed": {k: proposed[k] for k in RESOURCES},
        "blocked_by": blocked,
        "blocked_on_next_tick_by": reblocked,
        "slow_dds_ms": slow_ms if replay is not None else None,
        "proposed_during_slow_dds": {k: overlaps[k] for k in RESOURCES} if replay else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="One fresh pressure trace directory")
    parser.add_argument("--replay", type=Path, help="Matching replay JSON beside its .ops.csv.gz")
    parser.add_argument("--slow-ms", type=float, default=50.0)
    parser.add_argument("--csv", type=Path, help="New timeline file with reasons by resource")
    args = parser.parse_args()
    try:
        output = StringIO() if args.csv else None
        report = audit(args.directory, args.replay, args.slow_ms, output)
        if args.csv:
            with args.csv.open("x", encoding="utf-8", newline="") as f:
                f.write(output.getvalue())
    except (OSError, EOFError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
