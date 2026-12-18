"""Summarize sampled photogrammetry telemetry without reading AO preferences.

Pass logs in chronological order, including rotations from the same session.
There is no provider access, upload, cache traversal or simulator connection.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import re


LINE = re.compile(r"Photogrammetry (?:final )?(\{.*\})\s*$")
START = re.compile(r"Photogrammetry worker (\d+) started for (\d+) imagery")


def segments(paths):
    records = []
    dropped = 0
    for path in paths:
        with Path(path).open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if START.search(line):
                    if records:
                        yield records, dropped
                    records, dropped = [], 0
                    continue
                match = LINE.search(line)
                if not match or len(line) > 32768:
                    continue
                try:
                    data = json.loads(match[1])
                    if not isinstance(data, dict) or not data.get("protocol"):
                        continue
                except ValueError:
                    dropped += 1
                    continue
                records.append(data)
    if records:
        yield records, dropped


def summarize(records, dropped=0):
    def high(key):
        return max((s.get(key, 0) for s in records), default=0)

    def first(key):
        return next((s[key] for s in records if s.get(key)), None)

    last = next((s for s in reversed(records) if s.get("frames")), {})
    levels = {}
    blocked = Counter()
    for s in records:
        m = s.get("latest", {})
        if m.get("level") in (16, 18) and not m.get("reused"):
            levels[str(m["level"])] = {
                name: m.get(name) for name in ("texture", "triangles", "download_s", "convert_s",
                                                "raw_m", "fit_m", "removed")
            }
        for items in s.get("imagery_blocks", {}).values():
            blocked.update(items)
    return dict(
        samples=len(records), invalid_records=dropped, source=first("source"),
        mounts=high("processes"), restarts=high("restarts"),
        first_detail_s=first("first_detail_s"),
        peak_sampled_active=high("active"), peak_sampled_worker_mib=high("worker_mb"),
        peak_sampled_graphics_mib=high("graphics_mb"), peak_sampled_disk_mib=high("disk_mb"),
        **{key: high(key) for key in (
            "requests", "source_bytes", "completed", "reused", "skipped",
            "placements", "errors", "denied", "load_failures", "probes_missed", "peak_plan_ms")},
        timing={k: last.get(k) for k in (
            "fps", "frames", "frames_with_models", "frame_p95_ms", "frame_p99_ms",
            "frame_max_ms", "frame_over_50", "frame_over_100", "loop_p95_us", "loop_p99_us")},
        last_sampled_by_level=levels, sampled_blockers=sorted(blocked),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path, nargs="+", help="AutoOrtho logs, oldest first")
    args = parser.parse_args()
    reports = [summarize(records, dropped) for records, dropped in segments(args.log)]
    if not reports:
        parser.error("No photogrammetry diagnostics found in these logs")
    print(json.dumps(reports, indent=2))


if __name__ == "__main__":
    main()
