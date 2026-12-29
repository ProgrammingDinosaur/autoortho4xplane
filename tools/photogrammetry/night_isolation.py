"""Separate conversion CPU from scheduling delays on fixed, generated meshes.

Only the explicit run command measures anything. This is an idle-machine
diagnostic, never a substitute for the integrated night_benchmark.
"""
import argparse
from contextlib import ExitStack
from itertools import product
import json
from pathlib import Path
from statistics import median
import sys
from unittest.mock import patch

from autoortho.photogrammetry import builder, fixtures, night, night_context, rocktree, scenery
from autoortho.photogrammetry.geo import below, Cell
from . import lighting_report, night_benchmark as bench, night_experiment as exp
from .packet_fixture import city_blocks
from .simulator import native, night_study
from .simulator.flight import HOTEL


# Four alternating pairs per model. Which arm starts also alternates by
# model, so the same code does not always pay the first cold-cache cost.
REPEATS = 4
SAMPLES = 8


def schedule():
    for repeat in range(REPEATS):
        for k in range(SAMPLES):
            for tier in bench.TIERS:
                for arm in ("AD" if (repeat+k) % 2 == 0 else "DA"):
                    yield repeat, k, tier, arm


def fixture(k, tier, jpeg):
    """Decoded L16 parents or quarters. Four or more charts for 2048."""
    root = Cell.at(*HOTEL)
    base = Cell(root.row+k//4-1, root.col+k%4-2)
    cell = base
    prefix = ""
    if tier != 512 and k % 2:
        digit = k//2
        prefix = str(digit)
        cell = Cell.of(below(base.ident)[digit])
    depth = 0 if tier == 512 else 1 if prefix or tier == 1024 else 2
    parts = []
    for path in product("0123", repeat=depth):
        suffix = prefix+"".join(path)
        packet = city_blocks(base, suffix, jpeg, 2240., closeup=True, charts=True)
        for part in rocktree.decode(packet, 0, cell):
            part.level = 16+len(suffix)
            parts.append(part)
    terrain = scenery.Terrain((2240.,)*225, place=cell.place)
    return cell, parts, terrain, tier


def plan(reference, candidate):
    helpers = {}
    for arm, directory in (("A", reference), ("D", candidate)):
        path = directory.resolve(strict=True)/"aophotonight.dll"
        helpers[arm] = dict(path=str(path), sha256=exp.digest(path.read_bytes()))
    if helpers["A"]["sha256"] == helpers["D"]["sha256"]:
        raise ValueError("Supply separate reference and study binaries")
    return dict(helpers=helpers, code=native.checkout(), python=sys.version.split()[0],
                inputs=SAMPLES*len(bench.TIERS), repeats=REPEATS,
                sequence=[list(item) for item in schedule()])


def prepare(out, reference, candidate):
    spec = plan(reference, candidate)
    out.mkdir(parents=True, exist_ok=False)
    (out/"plan.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
    print(f"Prepared {spec['inputs']} generated inputs. No conversions started.")


def _engines(spec):
    engines = {}
    with patch.object(night, "LIBRARY", night.LIBRARY):
        try:
            for arm, info in spec["helpers"].items():
                stamp = exp.bind(Path(info["path"]).parent, extended=arm == "D")
                if stamp != info["sha256"]:
                    raise ValueError("Lighting helper changed")
                engines[arm] = night._engine()
        finally:
            night._engine.cache_clear()
    return engines


def _bake(inputs, arm, engine, index):
    # Both helpers and all input packets are resident before any measured
    # block. No DLL rebind, CSV write or texture hashing inside convert_ms.
    with ExitStack() as stack:
        stack.enter_context(patch.object(night, "_engine", lambda: engine))
        rows = night_study.observe(stack, arm, index if arm == "D" else None)
        asset = builder.convert(*inputs, lighting=True)
    row, = rows
    if (bench.texture_tier(row) != inputs[-1] or not row["has_lights"]
            or not row["rendered"] or not asset.lit or len(asset.dds)+len(asset.lit) > 4 << 20):
        raise ValueError("Missing or unexpected material in the isolated check")
    row["lit_hash"] = exp.digest(asset.lit)
    return row


def summarise(records):
    keys = [(x["repeat"], x["sample"], x["atlas"], x["arm"]) for x in records]
    if keys != list(schedule()):
        raise ValueError("Partial or reordered input sequence")
    seen_day, seen_night = {}, {}
    for row in records:
        tier = bench.texture_tier(row)
        if tier != row["atlas"]:
            raise ValueError("Incorrect day texture size")
        key = row["sample"], tier
        inputs = row["grid"], row["day_mesh"], row["emitted"]
        if seen_day.setdefault(key, inputs) != inputs:
            raise ValueError("Changed day geometry, day DDS or upload size")
        signature = row["lit_hash"], row["matched"]
        if seen_night.setdefault((*key, row["arm"]), signature) != signature:
            raise ValueError("Nondeterministic night material")
    results = []
    for tier in bench.TIERS:
        a, d = ([r for r in records if r["atlas"] == tier and r["arm"] == arm] for arm in "AD")
        pairs = list(zip(a, d, strict=True))
        if len({r["grid"] for r in a}) != SAMPLES or not any(r["matched"] for r in d):
            raise ValueError("Not enough different models or no matched walls")
        # Thread CPU can be quantised. Do not interpret one short sample,
        # or treat time outside the calling thread as an exact wait measure.
        cpu = [sum(x["thread_cpu_ms"] for x in group) for group in (a, d)]
        if min(cpu) <= 0:
            raise ValueError("Insufficient thread CPU samples")
        results.append(dict(**bench.conversion_pair(a, d, tier), cpu_a_ms=cpu[0], cpu_d_ms=cpu[1],
                            cpu_change_pct=100*(cpu[1]/cpu[0]-1),
                            material_ms=lighting_report.breakdown(pairs)["material_ms"],
                            repeats=[median(y["convert_ms"]-x["convert_ms"] for x, y in pairs
                                            if x["repeat"] == i) for i in range(REPEATS)]))
    return results


def run(out):
    spec = json.loads((out/"plan.json").read_bytes())
    current = plan(*(Path(spec["helpers"][arm]["path"]).parent for arm in "AD"))
    if current != spec or set(out.iterdir()) != {out/"plan.json"}:
        raise ValueError("Changed inputs or nonempty output. Prepare a new isolated check.")
    (out/"started").touch(exist_ok=False)
    engines = _engines(spec)
    index = night_context.Index(night_study.generated(HOTEL, 3))
    jpeg = fixtures.boxes(Cell.at(*HOTEL), 16)[0].jpeg
    inputs = {(k, t): fixture(k, t, jpeg) for k in range(SAMPLES) for t in bench.TIERS}
    for tier, arm in product(bench.TIERS, "AD"):
        _bake(inputs[0, tier], arm, engines[arm], index)
    records = []
    for repeat, k, tier, arm in schedule():
        if (out/"STOP").exists():
            return 1
        row = _bake(inputs[k, tier], arm, engines[arm], index)
        records.append(dict(repeat=repeat, sample=k, **row))
    bench._write(out/"bakes.csv", records)
    checks = summarise(records)
    (out/"results.json").write_text(json.dumps(checks, indent=2, allow_nan=False), encoding="utf-8")
    print("Completed the isolated check. The integrated comparison still governs adoption.")
    return 0


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="mode", required=True)
    prep = commands.add_parser("plan")
    prep.add_argument("--reference", type=Path, required=True)
    prep.add_argument("--candidate", type=Path, required=True)
    commands.add_parser("run")
    for cmd in commands.choices.values():
        cmd.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    if args.mode == "plan":
        return prepare(args.out, args.reference, args.candidate)
    return run(args.out)


if __name__ == "__main__":
    sys.exit(main())
