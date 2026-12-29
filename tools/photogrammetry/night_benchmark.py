"""Prepare or run paired *offline* material checks. Planning never starts the simulator.

Use a scratch profile and a trusted, separately built, original v5 helper.
See docs/developer/photogrammetry-night-experiment.md for the idle-PC procedure.
"""
import argparse
import csv
from collections import defaultdict
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys

import numpy as np

from autoortho.photogrammetry.bc1 import DAY_SIDES
from autoortho.photogrammetry.geo import Cell, DEG, wrap
from .simulator import native
from .simulator.flight import COLUMNS
from .simulator.loader import home


# One warm-up smoke, then opposite orders under the same fixed camera clock.
# Pixel readbacks for coverage are deliberately absent from the frame runs.
CASES = {
    "district": ("district", 20, 30, 7, ("off", "A", "B", "C", "D")),
    "moving": ("tour", 18, 30, 7, ("A", "D", "off")),
    "frames": ("zoom", 18, 60, 7, ("D", "off", "A")),
}
MARKS = (2, 4, 8)
TIERS = (512, 1024, 2048)
CONTRASTS = (("off", "A"), ("off", "D"), ("A", "D"), ("A", "B"), ("A", "C"),
             ("B", "D"), ("C", "D"))


def _inputs(case, arm, reference):
    route, seconds, hz, radius, _ = CASES.get(case, ("district", 6, 30, 3, ()))
    options = ["--mode", "packets", "--route", route, "--seconds", str(seconds),
               "--fps", str(hz), "--cadence", "fixed", "--style", "night",
               "--level", "22", "--size", "1600", "900", "--city-blocks",
               "--city-radius", str(radius), "--latency-ms", "90", "--packet-kib", "64",
               "--graphics", "3072", "--mbps", "32", "--ready-start", "--require-active",
               "--night-study", arm, "--shots"]
    if case in ("district", "moving"):
        options.extend(["--readiness", "--airport-layout"])
    if case == "moving":
        options.extend(["--busy", "--loading", "4"])
    if arm == "A":
        options.extend(["--night-reference", str(reference)])
    return options


def schedule():
    yield "smoke", "D", 0
    for phase in (1, 2):
        for name, (_, _, _, _, arms) in CASES.items():
            for arm in (arms if phase == 1 else reversed(arms)):
                yield name, arm, phase


def _read(path):
    return json.loads(path.read_bytes())


def _rows(path):
    with path.open("r", newline="", encoding="utf-8") as stream:
        yield from csv.DictReader(stream)


def _write(path, rows):
    with path.open("x", newline="", encoding="utf-8") as stream:
        out = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        out.writeheader()
        out.writerows(rows)


def plan(reference):
    from .simulator.__main__ import parse
    source = reference.resolve(strict=True)
    helper = source/"aophotonight.dll"
    sdk = Path(os.getenv("XPLANE_SDK") or native.LAB/"sdk")
    needs = [sdk/"CHeaders/XPLM/XPLMPlugin.h", sdk/"Libraries/Win/XPLM_64.lib", helper]
    if not all(p.is_file() for p in needs) or not all(shutil.which(x) for x in ("gcc", "openssl")):
        raise RuntimeError("Need the original helper, local SDK, gcc and OpenSSL")
    cases = []
    for case, arm, phase in schedule():
        args = _inputs(case, arm, source)
        opts = parse(args)
        assert opts.mode == "packets" and not opts.window and opts.city_blocks and not opts.shots
        cases.append(dict(case=case, phase=phase, arm=arm, args=args))
    return dict(code=native.checkout(), baseline=native.digest([helper]), reference=str(source),
                sdk=native.digest(needs[:2]), python=sys.version.split()[0], runs=cases)


def prepare(out, reference):
    spec = plan(reference)
    out.mkdir(exist_ok=False, parents=True)
    (out/"plan.json").write_text(json.dumps(spec, indent=2), encoding="utf8")
    print(f"Prepared {len(spec['runs'])} offline cases. No replay started.")


def _folder(out, case, phase, arm):
    return out/f"{case}-{phase}-{arm}"


def stable_threshold(rows, threshold, fps):
    """Fixed-cadence samples describe half-open frame intervals."""
    span = 0
    for i, row in enumerate(rows):
        good = row["ready_pct"] != "" and float(row["ready_pct"]) >= threshold
        span = span+1 if good else 0
        if span >= fps:
            return float(rows[i-fps+1]["t"])
    return None


@lru_cache(maxsize=2048)
def _area(grid):
    return Cell.of(int(home(grid), 16))


def detail(rows, frames, fps):
    """Share of drawn model pixels by tier. No model pixels means unmeasured."""
    samples = {t*fps: t for t in MARKS}
    totals = defaultdict(lambda: [0, 0, 0])
    for row in rows:
        i = int(row["frame"])
        if i not in samples:
            continue
        pose = frames[i]
        lat, lon = float(pose["cam_lat"]), float(pose["cam_lon"])
        cell = _area(row["grid"])
        dx = max(0., abs(wrap(cell.lon-lon))-cell.width*.5)*math.cos(math.radians(lat))
        dy = max(0., abs(cell.lat-lat)-cell.height*.5)
        rear = math.hypot(dx, dy)*DEG > 350.
        l19 = sum(int(row[f"pixels{level}"]) for level in range(19, 23))
        for band in (("", "rear_") if rear else ("",)):
            values = totals[band, samples[i]]
            values[0] += int(row["pixels"])
            values[1] += l19+int(row["pixels18"])
            values[2] += l19
    result = {}
    for t in MARKS:
        for band in ("", "rear_"):
            n, *counts = totals[band, t]
            result[f"{band}pixels_{t}"] = n
            for level, count in zip((18, 19), counts):
                result[f"{band}l{level}_{t}"] = count*100/n if n else None
    return result


def _percentile(values, pct=50):
    return float(np.percentile(values, pct)) if len(values) else None


def measure(folder, case, phase, arm):
    meta = _read(folder/"summary.json")
    frames = list(_rows(folder/"frames.csv"))
    fps = meta["fps"]
    study, check = meta["night_study"], meta["night_result"]
    if (meta["mode"] != "packets" or not meta["loopback"]["charts"] or meta["style"] != "night"
            or study["arm"] != arm or check["arm"] != arm or check["invalid"]
            or meta["wire_check"].get("first_frame") != 0 or meta["invalid_models"]
            or meta["duplicate_frames"] or meta["sdk"]["errors"] or meta["worker"].get("errors")
            or len(frames) != round(meta["target_seconds"]*fps)
            or any(int(f["frame"]) != i or abs(float(f["t"])-i/fps) > 1.e-5
                   for i, f in enumerate(frames))):
        raise ValueError(f"Unusable recording {folder}")
    jobs = list(_rows(folder/"lighting.csv"))
    if not jobs or len(jobs) != check["conversions"] or any(j["arm"] != arm for j in jobs):
        raise ValueError(f"Missing conversion records {folder}")
    if (arm in ("C", "D") and not check["matched"]) or (arm == "off") != (check["emitted"] == 0):
        raise ValueError(f"Missing material evidence {folder}")
    pose = hashlib.sha256()
    for f in frames:
        pose.update(json.dumps([f[k] for k in COLUMNS]).encode())
    pose.update(json.dumps([meta[k] for k in ("size", "terrain_sha256", "settings", "loopback",
                                                "loading_s", "pressure", "code", "native")],
                           sort_keys=True).encode())
    pose.update(study["context"].encode())
    row = dict(case=case, arm=arm, round=phase, setup_s=meta.get("setup_s"), matched=check["matched"],
               models=len(jobs), with_lights=check["emitted"], worker_peak_bytes=check["worker_peak_bytes"],
               resident_peak_bytes=max(int(r["resident_bytes"]) for r in frames),
               bytes_downloaded=int(frames[-1]["source_bytes"] or 0), requests=int(frames[-1]["requests"] or 0),
               helper_sha256=study["helper"])
    steady = [f for f in frames if float(f["t"]) >= meta["warmup"]]
    for field in ("frame_ms", "loop_ms", "photo_cpu_ms", "photo_gpu_ms", "upload_cpu_ms", "upload_gpu_ms"):
        series = [float(f[field]) for f in steady if f[field] != ""]
        row[field+"_n"] = len(series)
        row[field+"_mean"] = float(np.mean(series)) if series else None
        for pct in (50, 95, 99):
            row[field+f"_p{pct}"] = _percentile(series, pct)
    if case in ("district", "moving"):
        ready = list(_rows(folder/"readiness.csv"))
        if len(ready) != len(frames) or any(f["frame"] != r["frame"] for f, r in zip(frames, ready)):
            raise ValueError("Incomplete reference pixels")
        pose.update(json.dumps([r["reference_pixels"] for r in ready]).encode())
        for target in (80, 95):
            row[f"t{target}"] = stable_threshold(ready, target, fps)
        for t in MARKS:
            value = ready[t*fps]["ready_pct"]
            row[f"ready_{t}"] = float(value) if value else None
        row.update(detail(_rows(folder/"pixels.csv"), frames, fps))
    row["fingerprint"] = pose.hexdigest()
    return row, jobs


def _change(a, b):
    return 100*(b/a-1) if a and b is not None else None


def texture_tier(job):
    # One chart can fit into 1024 even with a requested limit of 2048.
    # Older lab logs also preserve the exact size of the encoded day DDS.
    side = DAY_SIDES.get(int(job["day"]))
    if side is None or side > int(job["atlas"]) or int(job["atlas"]) not in TIERS:
        raise ValueError("Unrecognised or oversized daytime texture")
    return side


def _group(jobs, tier):
    bins = defaultdict(list)
    for j in jobs:
        if texture_tier(j) == tier:
            bins[j["grid"], j["day_mesh"]].append(j)
    return bins


def conversion_pair(first, second, tier):
    """Only compare identical objects at the same day texture tier."""
    a, b = _group(first, tier), _group(second, tier)
    pairs = [pair for key in sorted(a.keys() & b.keys()) for pair in zip(a[key], b[key])]
    out = dict(tier=tier, shared=len(pairs), unique_shared=len(a.keys() & b.keys()),
               left=sum(map(len, a.values())), right=sum(map(len, b.values())))
    for label, index in (("base", 0), ("trial", 1)):
        for field in ("lookup_ms", "helper_ms", "bc1_ms", "convert_ms", "emitted"):
            values = [float(pair[index][field]) for pair in pairs]
            out[f"{label}_{field}"] = _percentile(values)
            out[f"{label}_{field}_p95"] = _percentile(values, 95)
    out["median_change_pct"] = _change(out["base_convert_ms"], out["trial_convert_ms"])
    out["paired_delta_ms"] = _percentile([float(y["convert_ms"])-float(x["convert_ms"]) for x, y in pairs])
    out["gate"] = ("unmeasured" if out["unique_shared"] < 5 or out["median_change_pct"] is None
                   else "review" if out["median_change_pct"] >= 5 else "within")
    return out


def compare(a, b):
    if a["fingerprint"] != b["fingerprint"] or a["round"] != b["round"] or a["case"] != b["case"]:
        raise ValueError("Different poses, dimensions, scene, reference geometry or round")
    result = {}
    warnings, missing = [], []
    if a["case"] == "frames":
        for pct in (50, 95, 99):
            key = f"frame_ms_p{pct}"
            delta = result[f"frame_pct_p{pct}"] = _change(a[key], b[key])
            if delta is None:
                missing.append(key)
            elif pct != 99 and delta >= 2:
                warnings.append(key)
        key = "loop_ms_mean"
        result["added_plugin_ms"] = b[key]-a[key]
        if result["added_plugin_ms"] >= .10:
            warnings.append(key)
    else:
        for key in ("t80", "t95"):
            result[key+"_lost_s"] = None
            if a[key] is None or b[key] is None:
                result[key+"_state"] = ("neither" if a[key] is None and b[key] is None
                                         else "trial only" if a[key] is None else "base only")
                if a[key] is None and b[key] is None:
                    missing.append(key)
                elif b[key] is None:
                    warnings.append(key)
            else:
                result[key+"_state"] = "both"
                result[key+"_lost_s"] = b[key]-a[key]
                if b[key]-a[key] > .25 + 1.e-6:
                    warnings.append(key)
        for t in MARKS:
            for band in ("", "rear_"):
                for level in (18, 19):
                    key = f"{band}l{level}_{t}"
                    delta = None
                    if a[key] is None or b[key] is None:
                        missing.append(key)
                        if a[key] is not None and b[key] is None:
                            warnings.append(key)
                    else:
                        delta = b[key]-a[key]
                        if delta < -2.-1.e-6:
                            warnings.append(key)
                    result[key+"_pp"] = delta
    return dict(review=" ".join(warnings), unmeasured=" ".join(missing), **result)


def report(out):
    baselines, pairs, tiers = [], [], []
    spec = _read(out/"plan.json")
    if spec != plan(Path(spec["reference"])):
        raise ValueError("Sources, baseline, SDK or Python changed")
    helpers = {}
    for phase in (1, 2):
        for case, (_, _, _, _, arms) in CASES.items():
            runs = {}
            for arm in arms:
                folder = _folder(out, case, phase, arm)
                row, jobs = runs[arm] = measure(folder, case, phase, arm)
                kind = "reference" if arm == "A" else "study"
                if helpers.setdefault(kind, row["helper_sha256"]) != row["helper_sha256"]:
                    raise ValueError("Native helper changed mid-study")
                baselines.append(row)
            for first, second in CONTRASTS:
                if first not in arms or second not in arms:
                    continue
                a, one = runs[first]
                b, two = runs[second]
                labels = dict(case=case, round=phase, base=first, trial=second)
                pairs.append(dict(**labels, **compare(a, b)))
                for tier in TIERS:
                    tiers.append(dict(**labels, **conversion_pair(one, two, tier)))
    for pair in pairs:
        if pair["case"] == "frames" and all((p.get("frame_pct_p99") or 0) > 0 for p in pairs
                                             if p["case"] == "frames" and p["base"] == pair["base"]
                                             and p["trial"] == pair["trial"]):
            pair["review"] = (pair["review"]+" recurring_p99").strip()
    _write(out/"runs.csv", baselines)
    _write(out/"paired.csv", pairs)
    _write(out/"conversion.csv", tiers)
    print("Review raw results and unmeasured gates before making any adoption decision.")


def run(out):
    """Invoked explicitly on an idle machine. No resume or overwrite."""
    spec = _read(out/"plan.json")
    if spec != plan(Path(spec["reference"])):
        raise ValueError("Study inputs changed. Prepare a new folder.")
    if set(out.iterdir()) != {out/"plan.json"}:
        raise ValueError("Use a fresh study folder")
    native.compile_host()  # outside the measured sequence
    for item in spec["runs"]:
        folder = _folder(out, item["case"], item["phase"], item["arm"])
        if (out/"STOP").exists():
            print("Stopped between cases.")
            return 1
        print(folder.name, flush=True)
        with folder.with_suffix(".log").open("xb") as log:
            command = [sys.executable, "-B", "-m", "tools.photogrammetry.simulator",
                       *item["args"], "--out", str(folder)]
            subprocess.run(command, cwd=native.ROOT, check=True, stdout=log, stderr=subprocess.STDOUT)
        if item["case"] == "smoke":
            measure(folder, "smoke", 0, "D")
    report(out)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("plan", help="Validate the arguments and save the plan without starting any run")
    prep.add_argument("--reference", type=Path, required=True, help="Directory of the original helper")
    for name in ("run", "report"):
        commands.add_parser(name)
    for sub in commands.choices.values():
        sub.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    if args.command == "plan":
        return prepare(out, args.reference)
    if args.command == "run":
        return run(out)
    return report(out)


if __name__ == "__main__":
    sys.exit(main())
