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


RESOURCES = ("PlanetoidMetadata", "BulkMetadata", "NodeData")
DELIVERY = ("http_open_s", "http_read_s", "receiving_s", "receive_wait_s", "receive_local_s",
            "wait_cpu_s", "wait_disk_s", "wait_network_s", "wait_credit_s", "wait_turn_s",
            "wait_guard_s", "wait_stale_s", "conversion_wait_s")
DETAIL = ("detail_targets", "detail_reduced", "detail_ineligible", "detail_no_branch",
          "detail_saved", "detail_promotions", "resumed_promotions", "multi_refined", "detail_reassessed",
          "detail_clipped", "detail_cold", "detail_recovered", "deep")


def _provider_stop(records):
    for record in records:
        stop = record.get("provider_stop") or {}
        if isinstance(stop, dict) and type(stop.get("code")) is int:
            result = {"code": stop["code"]}
            if stop.get("resource") in RESOURCES:
                result["resource"] = stop["resource"]
            if type(stop.get("request")) is int:
                result["request"] = stop["request"]
            if "previous_gap_s" in stop and type(stop["previous_gap_s"]) in (int, float, type(None)):
                result["previous_gap_s"] = stop["previous_gap_s"]
            if type(stop.get("retry_after")) is bool:
                result["retry_after"] = stop["retry_after"]
            return result
        if record.get("denied"):
            # Older logs only identified the status in the first refusal.
            for key in ("last_error", "message"):
                match = re.match(r"Google HTTP ([0-9]{3})\b", str(record.get(key, "")))
                if match:
                    return {"code": int(match[1])}
    return {}


def projected_cells(sample):
    """Planned grid, nearest metres, estimated per mille, target, placed peak, atlas.

    Only opt-in traces contain this sample. A planned footprint can include
    occluded surfaces or an airport exclusion. It is not a GPU visibility test.
    """
    entries = sample.get("projected_levels")
    if not isinstance(entries, dict) or len(entries) > 16:
        return
    for grid, values in entries.items():
        if (not isinstance(grid, str) or not re.fullmatch(r"[0-9a-f]{8,9}", grid)
                or not isinstance(values, (list, tuple)) or len(values) != 5
                or not all(type(n) is int for n in values)):
            continue
        distance, share, target, level, side = values
        if (0 <= distance <= 40000 and 1 <= share <= 1000 and target in (14, 15, 16, 18)
                and level in (0, 14, 15, 16, 17, 18, 19, 20, 21, 22) and side in (0, 512, 1024, 2048)):
            yield grid, distance, share, target, level, side


def summarize(records, dropped=0):
    def high(key, default=0):
        return max((s[key] for s in records if type(s.get(key)) in (int, float, bool)), default=default)

    def first(key):
        return next((s[key] for s in records if s.get(key)), None)

    def resource_totals(key):
        counts = next((s[key] for s in reversed(records) if isinstance(s.get(key), dict) and s[key]), {})
        return {k: counts[k] for k in RESOURCES if type(counts.get(k)) is int}

    last = next((s for s in reversed(records) if s.get("frames")), {})
    atlases = next((s.get("active_atlases") or s["last_nonempty_atlases"] for s in reversed(records)
                    if s.get("active_atlases") or s.get("last_nonempty_atlases")), {})
    levels = {}
    blocked = Counter()
    for s in records:
        m = s.get("latest", {})
        if m.get("level") in (16, 18) and not m.get("reused"):
            levels[str(m["level"])] = {
                name: m.get(name) for name in ("texture", "requested_texture", "triangles", "download_s", "convert_s",
                                                "http_s", "wait_s", "local_s", "raw_m", "fit_m", "removed",
                                                "refinement", "level19_children", "level20_children",
                                                "level21_children", "level22_children")
            }
        for items in s.get("imagery_blocks", {}).values():
            blocked.update(items)
    return dict(
        samples=len(records), invalid_records=dropped, source=first("source"),
        mounts=high("processes"), restarts=high("restarts"),
        request_counts=resource_totals("request_counts"), bytes_by_kind=resource_totals("bytes_by_kind"),
        peak_sampled_packet_bytes=high("packet_bytes"),
        # A negative difference records overhead on very small responses.
        gzip_saved_bytes=high("gzip_decoded_bytes") - high("gzip_wire_bytes"),
        provider_stop=_provider_stop(records),
        request_handler="curl-cffi" if first("request_handler") == "curl-cffi" else None,
        stream_peak=high("stream_peak", None), mesh_waves=high("mesh_waves", None),
        early_credit_requests=high("early_credit_requests", None),
        peak_confirmed_deep=high("peak_confirmed_deep", None), first_deep_s=high("first_deep_s", None),
        peak_confirmed_l21=high("peak_confirmed_l21", None), first_l21_s=high("first_l21_s", None),
        peak_confirmed_l22=high("peak_confirmed_l22", None), first_l22_s=high("first_l22_s", None),
        parallel_requests=high("parallel_requests", None), overlapped_jobs=high("overlapped_jobs", None),
        http_connections=high("http_connections", None), http1_responses=high("http1_responses", None),
        http2_responses=high("http2_responses", None),
        delivery={key: high(key, None) for key in DELIVERY},
        detail_selection={key: high(key, None) for key in DETAIL},
        peak_pending_detail=high("detail_pending", None),
        **{f"peak_{key}": high(key, None) for key in
           ("split_areas", "quarters_wanted", "quarters_ready", "quarters_empty")},
        last_nonempty_atlases={k: atlases[k] for k in ("512", "1024", "2048", "unknown")
                               if type(atlases.get(k)) is int},
        first_job_s=first("first_job_s"), first_ready_s=first("first_ready_s"),
        first_detail_s=first("first_detail_s"), first_level18_s=first("first_level18_s"),
        first_refined_s=first("first_refined_s"), peak_sampled_refined=high("active_refined"),
        peak_confirmed_active=high("peak_confirmed_active", None),
        peak_confirmed_refined=high("peak_confirmed_refined", None),
        peak_sampled_active=high("active"), peak_sampled_worker_mib=high("worker_mb"),
        peak_sampled_graphics_mib=high("graphics_mb"), peak_sampled_disk_mib=high("disk_mb"),
        **{key: high(key) for key in (
            "requests", "source_bytes", "completed", "reused", "skipped", "filtered_hits",
            "gzip_responses", "gzip_wire_bytes", "gzip_decoded_bytes",
            "refined", "refinement_fallbacks", "turns", "held_starts", "outside_cancels", "detail_cancels", "bytes_before_cancel",
            "bulk_hits", "decoded_hits", "packet_hits", "packet_reused_bytes", "protected_skips", "view_restores",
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
