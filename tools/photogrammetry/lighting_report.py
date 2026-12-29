"""Explain an existing offline lighting study without replaying or modifying it.

Keep the original acceptance tests in night_benchmark. The extra per-object
and per-frame measurements below are diagnostic and cannot turn a miss into
a pass. All inputs are local numeric logs from a single completed plan.
"""
import argparse
from collections import defaultdict
import csv
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import median

from . import night_benchmark as bench


def _rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        yield from csv.DictReader(stream)


def _pairs(before, after, tier):
    a, b = (bench._group(items, tier) for items in (before, after))
    return [(x, y) for key in sorted(a.keys() & b.keys()) for x, y in zip(a[key], b[key])]


def _time(row, key):
    elapsed = float(row[key])
    if not math.isfinite(elapsed) or elapsed < 0:
        raise ValueError(f"Invalid {key}")
    return elapsed


def material(job):
    return sum(_time(job, key) for key in ("lookup_ms", "helper_ms", "bc1_ms"))


def _centre(values):
    values = list(values)
    return median(values) if values else None


def breakdown(pairs):
    """Median of within-model deltas. Never subtract the medians of substeps."""
    if any(a["day"] != b["day"] for a, b in pairs):
        raise ValueError("Identical day meshes disagree on their texture size")
    full = [_time(b, "convert_ms") - _time(a, "convert_ms") for a, b in pairs]
    direct = [material(b) - material(a) for a, b in pairs]
    # Older logs predate the thread CPU columns. Keep them unmeasured.
    thread_cpu = {}
    if any("thread_cpu_ms" in job for pair in pairs for job in pair):
        if any("thread_cpu_ms" not in job for pair in pairs for job in pair):
            raise ValueError("Incomplete thread CPU recording")
        for i, label in enumerate(("base", "trial")):
            thread_cpu[label + "_thread_cpu_ms"] = sum(_time(p[i], "thread_cpu_ms") for p in pairs)
    return dict(shared=len(pairs), distinct=len({(x["grid"], x["day_mesh"]) for x, _ in pairs}),
                full_ms=_centre(full), material_ms=_centre(direct),
                outside_material_ms=_centre(x-y for x, y in zip(full, direct)),
                absolute_full_ms=_centre(abs(x) for x in full),
                material_pct=_centre(100*y/x for y, (a, _) in zip(direct, pairs)
                                     if (x := _time(a, "convert_ms")) > 0),
                changed_texture_sizes=sum(x["emitted"] != y["emitted"] for x, y in pairs),
                day_bytes=sum(int(x["day"]) for x, _ in pairs),
                base_lit_bytes=sum(int(x["emitted"]) for x, _ in pairs),
                trial_lit_bytes=sum(int(y["emitted"]) for _, y in pairs), **thread_cpu)


def detail_counts(pixels, fps, frame_count):
    """Retain absolute counts when a growing denominator lowers the share."""
    totals = [[0, 0, 0] for _ in range(frame_count)]
    for row in pixels:
        i = int(row["frame"])
        if not 0 <= i < frame_count:
            raise ValueError("Pixel sample outside the recording")
        levels = [int(row[f"pixels{k}"]) for k in range(16, 23)]
        n = int(row["pixels"])
        if min(levels) < 0 or sum(levels) != n:
            raise ValueError("Detail counts disagree with the drawn pixels")
        t = totals[i]
        t[0] += n
        t[1] += sum(levels[2:])
        t[2] += sum(levels[3:])
    marked = {str(s): dict(zip(("model", "l18", "l19"), totals[s*fps]))
              for s in bench.MARKS if s*fps < frame_count}
    return dict(checkpoints=marked,
                first_l19_s=next((i/fps for i, t in enumerate(totals) if t[2]), None),
                last_l19_pct=100*totals[-1][2]/totals[-1][0] if totals and totals[-1][0] else None)


def arrivals(delivery, t95, fps):
    """Models first seen on the threshold frame, not proof of causality."""
    if t95 is None:
        return []
    return [dict(grid=x["grid"], ready=float(x["ready_s"]), request=float(x["request_s"]),
                 visible=float(x["visible_s"]))
            for x in delivery if x["ready_s"] and x["request_s"] and x["visible_s"]
            and round(float(x["visible_s"])*fps) == round(t95*fps)]


def placements(delivery):
    """Track each loaded quarter until placement, removal, or the end of observation.

    An off-screen instance can be placed without contributing any pixels.
    A load still waiting at the end of a recording has an unknown outcome.
    """
    for row in delivery:
        if not row["loaded_s"] or int(row["grid"], 16) >> 32 < 256:
            continue
        loaded = _time(row, "loaded_s")
        placed = _time(row, "place_s") if row["place_s"] else None
        removed = _time(row, "end_s") if row["end_s"] else None
        if (bool(row["end"]) != (removed is not None)
                or (placed is not None and placed < loaded)
                or (removed is not None and removed < (placed if placed is not None else loaded))):
            raise ValueError("Inconsistent quarter lifetime")
        outcome = ("placed" if placed is not None else
                   "unfinished" if removed is None else
                   "dropped_before_placement" if row["end"] == "drop" else row["end"])
        yield dict(grid=row["grid"], level=row["level"], asset=row["asset"], id=row["id"],
                   loaded_s=loaded, place_s=placed, visible_s=row["visible_s"], end_s=removed,
                   outcome=outcome)


def placement_rows(path, runs):
    for name in runs:
        for item in placements(_rows(path/name/"delivery.csv")):
            yield dict(run=name, **item)


def _evidence(folder, case, run, summary):
    fps, frames = summary["fps"], summary["frames"]
    result = dict(frames=frames, wire_samples=summary["wire_check"]["samples"],
                  pending=summary["sdk"]["pending"])
    if case == "frames":
        values = [_time(x, "frame_ms") for x in _rows(folder/"frames.csv")
                  if float(x["t"]) >= summary["warmup"]]
        result.update(steady_frames=len(values), over_20ms=sum(v > 20 for v in values),
                      worst_frame_ms=max(values))
    elif case in ("district", "moving"):
        result.update(detail_counts(_rows(folder/"pixels.csv"), fps, frames))
        result["arrivals_at_95"] = arrivals(_rows(folder/"delivery.csv"), run["t95"], fps)
    return result


def _interaction(by_arm, key):
    values = [by_arm[a][key] for a in "ABCD"]
    if None in values:
        return None
    a, b, c, d = values
    return {"B-A": b-a, "D-C": d-c, "C-A": c-a, "D-B": d-b, "D-B-C+A": d-b-c+a}


def factorial(jobs, tier):
    """Use one shared population for all four costs, including the interaction."""
    groups = [bench._group(jobs[arm], tier) for arm in "ABCD"]
    common = set.intersection(*(set(group) for group in groups))
    matched = [four for key in sorted(common) for four in zip(*(group[key] for group in groups))]
    by_arm = {arm: dict(convert_ms=_centre(_time(row[i], "convert_ms") for row in matched),
                        material_ms=_centre(material(row[i]) for row in matched))
              for i, arm in enumerate("ABCD")}
    return dict(shared=len(matched), distinct=len(common), medians=by_arm,
                effects={k: _interaction(by_arm, k) for k in ("convert_ms", "material_ms")})


def analyse(path):
    path = Path(path)
    spec = json.loads((path/"plan.json").read_bytes())
    order = [(r["case"], r["arm"], r["phase"]) for r in spec["runs"]]
    if order != list(bench.schedule()):
        raise ValueError("Unexpected study plan")
    runs = list(_rows(path/"runs.csv"))
    by_name = {f"{r['case']}-{r['round']}-{r['arm']}": r for r in runs}
    if len(runs) != len(by_name) or len(runs) != len(order)-1:
        raise ValueError("Missing or duplicate runs")
    cases, helpers, signatures = {}, {}, {}
    jobs = defaultdict(dict)
    evidence = {"code": spec["code"], "helpers": helpers, "runs": cases, "cost": {},
                "encoded_tiers": [], "smaller_than_requested": {},
                "repeat": {}, "factorial": {}, "reports": {}}
    for case, arm, phase in order:
        name = f"{case}-{phase}-{arm}"
        folder = path/name
        meta = json.loads((folder/"summary.json").read_bytes())
        check = meta["wire_check"]
        if (meta["code"] != spec["code"] or meta["reference_failures"]
                or meta["worker"]["load_failures"] or check["matched"] != check["samples"]
                or check["dropped"] or check["sequence_gaps"]):
            raise ValueError(f"Invalid comparison evidence for {name}")
        measured, models = bench.measure(folder, case, phase, arm)
        if phase:
            saved = by_name[name]
            if any(saved[k] != ("" if v is None else str(v)) for k, v in measured.items()):
                raise ValueError(f"Changed run data for {name}")
            signature = signatures.setdefault(case, measured["fingerprint"])
            if signature != measured["fingerprint"]:
                raise ValueError(f"Nonidentical scene or camera for {name}")
            jobs[case, phase][arm] = models
            evidence["smaller_than_requested"][name] = sum(
                bench.texture_tier(j) < int(j["atlas"]) for j in models)
        kind = "v5" if arm == "A" else "study"
        helper = measured["helper_sha256"]
        if helper != helpers.setdefault(kind, helper):
            raise ValueError("Inconsistent lighting helpers")
        cases[name] = dict(**measured, **_evidence(folder, case, measured, meta))
    for (case, phase), arms in jobs.items():
        tag = f"{case}-{phase}"
        for base, trial in bench.CONTRASTS:
            if base in arms and trial in arms:
                for tier in bench.TIERS:
                    pair = bench.conversion_pair(arms[base], arms[trial], tier)
                    evidence["encoded_tiers"].append(dict(case=case, round=phase, base=base,
                                                          trial=trial, **pair))
        evidence["cost"][tag] = {str(t): breakdown(_pairs(arms["A"], arms["D"], t))
                                  for t in bench.TIERS}
        if all(k in arms for k in "ABCD"):
            by_arm = {k: cases[f"{tag}-{k}"] for k in "ABCD"}
            metrics = ("t80", "t95", "ready_2", "ready_4", "ready_8", "l18_4", "l18_8",
                       "resident_peak_bytes", "worker_peak_bytes")
            evidence["factorial"][tag] = dict(
                costs={str(t): factorial(arms, t) for t in bench.TIERS},
                effects={k: _interaction(by_arm, k) for k in metrics})
    for case in bench.CASES:
        for arm in ("A", "D"):
            first, second = (jobs[case, phase][arm] for phase in (1, 2))
            evidence["repeat"][f"{case}-{arm}"] = {
                str(t): breakdown(_pairs(first, second, t)) for t in bench.TIERS}
    for filename in ("plan.json", "runs.csv", "paired.csv", "conversion.csv"):
        evidence["reports"][filename] = sha256((path/filename).read_bytes()).hexdigest()
    return evidence


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("study", type=Path)
    cli.add_argument("--out", required=True, type=Path)
    cli.add_argument("--tiers", type=Path, help="Also save comparisons grouped by encoded side as CSV")
    cli.add_argument("--placements", type=Path, help="Also save each loaded quarter's display outcome as CSV")
    args = cli.parse_args()
    outputs = [p.resolve() for p in (args.out, args.tiers, args.placements) if p]
    if len(set(outputs)) != len(outputs) or any(p.exists() for p in outputs):
        cli.error("Choose new, separate result paths")
    evidence = analyse(args.study)
    text = json.dumps(evidence, indent=2, allow_nan=False)
    with args.out.open("x", encoding="utf-8") as stream:
        stream.write(text + "\n")
    if args.tiers:
        bench._write(args.tiers, evidence["encoded_tiers"])
    if args.placements:
        bench._write(args.placements, list(placement_rows(args.study, evidence["runs"])))


if __name__ == "__main__":
    main()
