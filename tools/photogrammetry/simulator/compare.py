"""Pair two flights by simulated frame, checking camera, viewport and draw content."""
import argparse
from collections import Counter
import csv
from itertools import zip_longest
import json
import math
import os
import re
from pathlib import Path
from html import escape
from urllib.parse import quote

from .capture import percentiles, save_json
from .flight import COLUMNS
from .report import doc, fmt, table


def placements(folder):
    """Replay all object changes, including a position refresh on a retained handle."""
    with (folder/"objects.jsonl").open(encoding="utf-8") as f:
        event = json.loads(next(f, "null"))
        loaded, active = {}, {}
        frame = 0
        while True:
            while event and event["frame"] <= frame:
                key = str(event["id"])
                if event["action"] == "loaded":
                    loaded[key] = event["asset"]
                elif event["action"] == "place":
                    active[key] = (loaded[key], tuple(event["pose"]))
                elif event["action"] == "drop":
                    loaded.pop(key, None)
                    active.pop(key, None)
                event = json.loads(next(f, "null"))
            yield active
            frame += 1


def difference(left, right, a, b, out):
    """Screen-wide RGB deltas. No rescaling, camera matching or inferred quality score."""
    from PIL import Image, ImageChops
    import numpy as np

    with Image.open(left/Path(a["rgb"]).name) as x, Image.open(right/Path(b["rgb"]).name) as y:
        if x.size != y.size:
            raise ValueError("Mismatched capture sizes")
        diff = ImageChops.difference(x.convert("RGB"), y.convert("RGB"))
        data = np.asarray(diff)
        changed = (data.max(axis=2) > 3).mean()
        path = out/f"delta-{a['frame']:06d}.png"
        diff.point([min(255, i*4) for i in range(256)]*3).save(path, compress_level=2)
        return dict(frame=a["frame"], image=path.name, changed_pct=round(float(changed)*100, 4),
                    mean_absolute=round(float(data.mean()), 6), maximum=int(data.max()))


def same_input(a, b):
    return (a is not None and b is not None and all(a[k] == b[k] for k in ("frame", "width", "height"))
            and all(math.isclose(float(a.get(k, 0)), float(b.get(k, 0)), abs_tol=.000001, rel_tol=0.)
                    for k in (*COLUMNS, "dt")))


def compare(left, right):
    summaries = [json.loads((p/"summary.json").read_text(encoding="utf-8")) for p in (left, right)]
    a, b = summaries
    mismatches = [k for k in ("fps", "cadence", "pressure", "pressure_digest", "pressure_start", "injections",
                              "simulated_load_floor_ms", "ready_start", "match_loads", "reference_build",
                              "instrumented", "frame_hashes", "mode", "style", "baseline", "loopback", "ortho", "logic_only",
                              "centre", "floor", "terrain_sha256", "exports_sha256", "settings") if a.get(k) != b.get(k)]
    for k in ("samples", "anisotropy", "device", "gl"):
        if a.get("gpu", {}).get(k) != b.get("gpu", {}).get(k):
            mismatches.append(k)
    # With --baseline the SDK still loads and places objects. The hidden
    # renderer has no photo draw query. Pair the base and mesh pass sums only
    # when the entire installed scene was identical, including transforms.
    off = None
    if "baseline" in mismatches and bool(a.get("baseline")) != bool(b.get("baseline")):
        off = 0 if a.get("baseline") else 1
        mismatches.remove("baseline")
    toggle = {key: [] for key in ("hidden_ms", "shown_ms", "delta_ms", "draw_ms")}
    feeds = [placements(folder) for folder in (left, right)]
    stats = Counter()
    first_change = None
    timings = [[], []]
    shots = []
    capture = [{s["frame"]: s for s in r["captures"]} for r in summaries]
    with (left/"frames.csv").open(encoding="utf-8") as x, (right/"frames.csv").open(encoding="utf-8") as y:
        last_capture = [-10., -10.]
        for m, n in zip_longest(csv.DictReader(x), csv.DictReader(y)):
            stats["total"] += 1
            ids = [next(stream) for stream in feeds]
            for i, row in enumerate((m, n)):
                if row and row["capture"] == "1":
                    last_capture[i] = float(row["wall_s"])
            if not same_input(m, n):
                stats["different_inputs"] += 1
                continue
            stats["matched_inputs"] += 1
            index = int(m["frame"])
            if all(re.fullmatch(r"[0-9a-f]{64}", r.get("rgba_sha256", "")) for r in (m, n)):
                stats["checked_images"] += 1
                if m["rgba_sha256"] == n["rgba_sha256"]:
                    stats["same_images"] += 1
                elif first_change is None:
                    first_change = {"frame": index, "t": float(m["t"])}
            paired = True
            for i, row in enumerate((m, n)):
                t = float(row["wall_s"])
                if t-last_capture[i] < .25 or t < summaries[i]["warmup"]:
                    paired = False
            if all(index in c for c in capture):
                shots.append([c[index] for c in capture])
            same_assets = (len(ids[0]) == len(ids[1]) and
                           sorted(ids[0].values()) == sorted(ids[1].values()))
            if same_assets:
                stats["same_placements"] += 1
            if not m["draw_ids"] and not n["draw_ids"]:
                stats["both_empty"] += 1
                continue
            if off is not None:
                hidden, shown = (m, n) if off == 0 else (n, m)
                if (paired and same_assets and hidden["style"] == "hidden" and not hidden["draw_ids"]
                        and shown["draw_ids"] and shown["style"] == summaries[1-off]["style"]
                        and hidden["plane"] == shown["plane"] and shown["photo_gpu_ms"]
                        and all(r["base_gpu_ms"] and not r["upload_cpu_ms"] for r in (m, n))):
                    base = float(hidden["base_gpu_ms"])
                    draw = float(shown["photo_gpu_ms"])
                    total = float(shown["base_gpu_ms"])+draw
                    toggle["hidden_ms"].append(base)
                    toggle["shown_ms"].append(total)
                    toggle["delta_ms"].append(total-base)
                    toggle["draw_ms"].append(draw)
                continue
            stats["nonempty"] += 1
            visible = [sorted(idx[k] for k in r["draw_ids"].split()) for idx, r in zip(ids, (m, n))]
            if visible[0] == visible[1] and m["style"] == n["style"] and m["plane"] == n["plane"]:
                stats["same_submission"] += 1
                if paired and m["photo_gpu_ms"] and n["photo_gpu_ms"]:
                    for i, row in enumerate((m, n)):
                        timings[i].append(float(row["photo_gpu_ms"]))
    result = dict(counts=dict(stats), mismatches=mismatches, paired_gpu_ms=list(map(percentiles, timings)),
                  captures=shots)
    first, second = a.get("readiness"), b.get("readiness")
    if first and second and first.get("detail") and second.get("detail"):
        key = first.get("reference_sha256")
        result["same_reference"] = bool(key and key == second.get("reference_sha256")
                                        and stats["matched_inputs"] and not stats["different_inputs"])
        result["readiness"] = [first, second]
    result["first_image_change"] = first_change
    # The strict check is for two lab runs on the same GPU. Empty flights,
    # unmatched frames or missing image measurements cannot count as a pass.
    result["identical"] = bool(
        stats["same_submission"] and stats["total"] == stats["matched_inputs"] ==
        stats["same_placements"] == stats["same_images"] ==
        stats["same_submission"]+stats["both_empty"])
    if off is not None:
        result["draw_toggle"] = dict(hidden="AB"[off], **{k: percentiles(v) for k, v in toggle.items()})
    return summaries, result


def build(left, right, out):
    summaries, results = compare(left, right)
    out.mkdir(parents=True, exist_ok=False)
    deltas = [difference(left, right, a, b, out) for a, b in results["captures"]]
    results["differences"] = deltas
    save_json(out/"comparison.json", results)
    stats = results["counts"]
    toggle = results.get("draw_toggle")
    n = toggle["draw_ms"]["n"] if toggle else results["paired_gpu_ms"][0]["n"]
    issue = list(results["mismatches"])
    if stats.get("different_inputs"):
        issue.append("aircraft, camera or time")
    if any(s.get("instrumented") for s in summaries):
        issue.append("continuous readback")
    body = f"""<div class="k">AutoOrtho &nbsp; / &nbsp; Matched flight inspection</div>
    <h1>Photo Lab comparison</h1><p><strong>A</strong> &nbsp; {escape(left.name)}
    &nbsp;&nbsp; / &nbsp;&nbsp;<strong>B</strong> &nbsp; {escape(right.name)}</p>
    <p>{stats.get('matched_inputs',0):,} of {stats['total']:,} matched inputs ·
    {stats.get('same_placements',0):,} identical active scenes · {n:,} paired GPU samples</p>"""
    if not toggle:
        body += (f'<p>{stats.get("same_submission",0):,} same non-empty draw sets · '
                 f'{stats.get("both_empty",0):,} pairs without a draw</p>')
    if "readiness" in results:
        body += "<h2>Detail across the view</h2>"
        if not results["same_reference"] or results["mismatches"]:
            body += ('<p class="warn">The reference pixel counts, inputs or settings differ or cannot be '
                     'verified. Read each row independently.</p>')
        else:
            body += "<p>The camera inputs and reference pixel counts per cell match on every frame.</p>"
        rows = []
        for key, label in (("detail", "Whole view"), ("outer", "Beyond 350 m"), ("in_range", "Within near radius")):
            for side, info in zip("AB", results["readiness"]):
                metrics = info.get(key)
                if not metrics:
                    continue
                row = (f"{label} · {side}", *(fmt(metrics[k], 2)+"%" if metrics.get(k) is not None else "—"
                       for k in ("l17_area_pct", "l18_area_pct", "l19_area_pct", "l20_area_pct", "majority_l18_pct")))
                t = metrics.get("sustained_area_s")
                rows.append((*row, fmt(t)+" s" if t is not None else "Not reached"))
        body += table(("Area", "L17+", "L18+", "L19+", "L20+", "Cells at L18+", "Time to 80% at L18+"), rows)
        body += ("<p>Each cell contributes at most its reference pixels. A significant cell qualifies when "
                 "half of its reference area reaches the level. The 80% check requires both area and cell "
                 "shares for one second. The outer group uses horizontal distance to the nearest cell edge.</p>")
    if stats.get("checked_images"):
        status = "Exact lab replay passed" if results["identical"] else "Exact lab replay differs or is incomplete"
        body += (f'<h2>{status}</h2><p>{stats.get("same_images", 0):,} identical images out of '
                 f'{stats["checked_images"]:,} matched frames with hashes. Checks include all resolved RGBA pixels '
                 'before overlays. A change can come from the renderer, placements, scenery or graphics driver.</p>')
        if change := results["first_image_change"]:
            body += f'<p class="warn">First changed image at frame {change["frame"]:,} ({change["t"]:.4f} s).</p>'
    if issue or not n:
        warning = (", ".join(issue) if issue else "no matched non-empty timed draw sets")
        body += f'<p class="warn">Use this as a visual comparison. Performance is not controlled for {escape(warning)}.</p>'
    if toggle:
        body += f'<h2>GPU cost of showing the meshes</h2><p>Mesh draws were disabled in {toggle["hidden"]}. Both runs still placed and uploaded models.</p>'
        labels = (("Base only", "hidden_ms"), ("Base plus meshes", "shown_ms"),
                  ("Difference per frame", "delta_ms"), ("Mesh draw query alone", "draw_ms"))
        body += table(("Measured passes", "p50 (ms)", "p95 (ms)", "p99 (ms)"),
                      [(name, *(fmt(toggle[k].get(p), 6) for p in ("p50", "p95", "p99"))) for name, k in labels])
        body += ("<p>Each pair has the same camera, aircraft, viewport and active assets with identical poses. "
                 "Only frames with mesh draws in the visible run qualify. Warmup, screenshot windows and upload frames "
                 "are excluded. Differences subtract the two pass sums within each pair before computing percentiles. "
                 "These GPU queries omit presentation, resolve and other simulator rendering. Clock changes or contention "
                 "can produce negative differences. The direct mesh query measures the narrower draw cost.</p>")
    if results["captures"]:
        body += '<h2>Matched camera</h2><p>Move the slider to reveal A on the left and B on the right.</p>'
    for (ca, cb), delta in zip(results["captures"], deltas):
        def ref(folder, key):
            path = folder/Path(key).name
            try:
                return quote(Path(os.path.relpath(path, out)).as_posix())
            except ValueError:
                return path.resolve().as_uri()
        body += f"""<article><div class="tools">Frame {ca['frame']:,} · {ca['t']:.2f} s ·
        A covers {ca['coverage_pct']}% · B covers {cb['coverage_pct']}%</div>
        <div class="pair"><img alt="Run B" src="{ref(right, cb['rgb'])}">
        <img alt="Run A" src="{ref(left, ca['rgb'])}"></div>
        <div class="tools"><input type="range" value="50" aria-label="Reveal run A"
        oninput="this.parentNode.previousElementSibling.lastElementChild.style.clipPath='inset(0 '+(100-this.value)+'% 0 0)'"></div>
        <div class="tools"><a href="{delta['image']}">4× RGB difference</a> · {delta['changed_pct']:.3f}% of
        pixels differ by more than 3 of 255 in any channel · mean absolute difference {delta['mean_absolute']:.3f}
        </div></article>"""
    body += "<h2>Placement and cost</h2>"
    rows = []
    for field, fn in (("First active (s)", lambda s: s["first_s"].get("active")),
                      ("Peak active", lambda s: s["peaks"].get("active", 0)),
                      ("Peak submitted", lambda s: s["peaks"].get("submitted", 0)),
                      ("Peak triangles", lambda s: s["peaks"].get("triangles", 0)),
                      ("Reloads and upgrades", lambda s: s["swaps"]),
                      ("Source calls", lambda s: s["worker"].get("requests", 0)),
                      ("Source bytes", lambda s: s["worker"].get("source_bytes", 0)),
                      ("SDK errors", lambda s: s["sdk"]["errors"]),
                      ("Invalid models", lambda s: s["invalid_models"]),
                      ("Loop p95 (ms)", lambda s: s["timings"]["loop_ms"].get("p95")),
                      ("Load p95 (ms)", lambda s: s["timings"]["load_ms"].get("p95"))):
        values = [fn(s) for s in summaries]
        rows.append((field, *(fmt(v, 0 if isinstance(v, int) else 4) for v in values)))
    if not toggle:
        for key in ("p50", "p95", "p99"):
            rows.append((f"Matched draw GPU {key} (ms)", *(fmt(t.get(key), 6) for t in results["paired_gpu_ms"])))
    body += table(("Measurement", "A", "B"), rows)
    if not toggle:
        body += "<p>Matched GPU rows require equal camera and aircraft inputs, viewport, shading, plane visibility, model placements and submitted file hashes. Excludes warmup and screenshot windows. GPU numbers come from the lab renderer.</p>"
    (out/"index.html").write_text(doc("Flight comparison", body), encoding="utf-8")
    print(out/"index.html")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--require-identical", action="store_true",
                        help="Exit 5 unless every frame, active scene, draw set and RGBA hash matches")
    args = parser.parse_args()
    result = build(args.left.resolve(), args.right.resolve(), args.out.resolve())
    if args.require_identical and not result["identical"]:
        print("Exact lab replay check failed. Compare full --hash-frames runs with active meshes.")
        raise SystemExit(5)
