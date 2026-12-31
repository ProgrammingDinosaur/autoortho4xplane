"""Render an offline, fixed-pose comparison of the four lighting variants.

Input is a private JSON array of camera recipes. Use --help and
docs/developer/photogrammetry-night-experiment.md. No cache writes, provider
access, telemetry, timing runs or X-Plane installation needed.
"""
import argparse
import csv
from html import escape
from io import BytesIO
import json
import math
from pathlib import Path
import random
import re

import numpy as np
from PIL import Image

from . import night_experiment as exp
from . import night_preview as preview
from .simulator import mesh


def _material(index, arm):
    def generate(tiles, item):
        row = item.record.row
        asset = row.asset.hex()
        model = mesh.read_asset(tiles, asset)
        vertices = model.vertices
        image = Image.open(BytesIO(model.dds), formats=["DDS"]).convert("RGB")
        model.lit, info = exp.illuminate(index, arm, item.cell, item.terrain, row.altitude,
                                         vertices[:, :3], vertices[:, 6:],
                                         model.indices.reshape(-1, 3), image)
        if len(model.lit)+len(model.dds) > 4 << 20:
            raise ValueError("Material exceeds a single model's upload allowance")
        geometry = exp.digest(vertices.tobytes()+model.indices.tobytes())
        return model, dict(grid=item.cell.key, asset=asset, geometry=geometry,
                           level=item.record.displayed_level, triangles=row.triangles,
                           day=len(model.dds), day_hash=exp.digest(model.dds),
                           emitted=len(model.lit), emitted_hash=exp.digest(model.lit), **info)
    return generate


def _pixels(path):
    with Image.open(path, formats=["PNG"]) as image:
        return np.asarray(image)


def _pose(scene):
    size = scene.get("size", [960, 600])
    if len(size) != 2 or not all(type(x) is int and 64 <= x <= 4096 for x in size):
        raise ValueError("Expected preview size in pixels")
    pose = {k: float(scene[k]) for k in ("heading", "range_m", "height", "aim", "hfov", "radius")}
    lat, lon = map(float, scene["target"])
    if (not -90 < lat < 90 or not -180 <= lon <= 180 or
            not 0 < pose["range_m"] <= 10000 or not 0 < pose["radius"] <= 5000 or
            not 1 < pose["hfov"] < 170 or not all(map(math.isfinite, pose.values()))):
        raise ValueError("Invalid camera")
    return dict(pose, target=(lat, lon), size=tuple(size))


def _write(path, rows):
    with path.open("x", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _read_scene(scene, root, out):
    tiles = (root/scene["tiles"]).resolve(strict=True)
    if out.resolve().is_relative_to(tiles):
        raise ValueError("Keep comparison results outside all scenery workspaces")
    pose = _pose(scene)
    size = pose["size"]
    mask = None
    if scene.get("blocked"):
        with Image.open(root/scene["blocked"], formats=["PNG"]) as image:
            if image.size != size or image.mode not in ("1", "L"):
                raise ValueError("Expected a registered monochrome blocked-surface mask")
            mask = np.asarray(image.convert("L")) > 0
        if not mask.any():
            raise ValueError("Empty blocked-surface mask")
    return tiles, pose, mask


def _diagnostics(folder):
    ids = _pixels(folder/"ambient-ids.png")
    if not np.array_equal(ids, _pixels(folder/"night-ids.png")) or not ids.any():
        raise ValueError("Model pixel IDs changed or no model was visible")
    ambient = _pixels(folder/"ambient-exact.png").astype(np.int16)
    lit = _pixels(folder/"night-exact.png").astype(np.int16)
    if np.any((lit != ambient).any(axis=2) & (ids == 0)):
        raise ValueError("Background changed")
    return ids, ambient, lit


def _effects(frames, on_model):
    """Report paired effects in display values on identical model pixels."""
    a, b, c, d = (frames[k] for k in "ABCD")
    for label, delta in (("B-A", b-a), ("D-C", d-c), ("C-A", c-a),
                         ("D-B", d-b), ("D-B-C+A", d-b-c+a)):
        change = np.abs(delta[on_model]).max(axis=1)
        yield dict(effect=label, changed=int(np.count_nonzero(change)),
                   fraction_12=float(np.mean(change >= 12)), mean_absolute=float(change.mean()),
                   mean_signed=float(delta[on_model].mean()))


def _balanced(effects):
    """Equal city weights, keeping all angles together in a resample."""
    rng = np.random.default_rng(341)
    for label in sorted({x["effect"] for x in effects}):
        rows = [x for x in effects if x["effect"] == label]
        cities = sorted({r["city"] for r in rows})
        for field in ("fraction_12", "mean_absolute", "mean_signed"):
            means = np.array([np.mean([r[field] for r in rows if r["city"] == c]) for c in cities])
            low = high = None
            if len(cities) >= 6:
                draws = rng.choice(means, size=(2000, len(cities))).mean(axis=1)
                low, high = map(float, np.percentile(draws, (2.5, 97.5)))
            yield dict(effect=label, field=field, views=len(rows), cities=len(cities),
                       mean=float(means.mean()), city_min=float(means.min()), city_max=float(means.max()),
                       lower_95=low, upper_95=high)


def _blinded(out, rows, seed):
    """The review page contains no material names, assignments or verdicts."""
    rng = random.Random(seed)
    page, scores, answers = [], [], []
    folder = out/"review"
    folder.mkdir()
    for row in rows:
        if row["arm"] != "A":
            continue
        key = row["key"]
        names = {}
        for arm in "ABCD":
            name = f"{rng.getrandbits(128):032x}.png"
            (folder/name).write_bytes((out/key/arm/"night.png").read_bytes())
            names[arm] = name
        pairs = ["AB", "AC", "AD", "BD", "CD"]
        rng.shuffle(pairs)
        for pair in pairs:
            left, right = pair if rng.randrange(2) else pair[::-1]
            code = f"{key}-{len(scores)+1:03d}"
            page.append(f'<h2>{escape(row["city"])} · {code}</h2><div>'
                        f'<img src="{names[left]}"><img src="{names[right]}"></div>')
            answers.append(dict(pair=code, left=left, right=right))
            scores.append(dict(pair=code, reviewer="", placement="", form="", intensity="", colour="",
                               reference="", notes=""))
    _write(out/"assignments.csv", answers)
    _write(folder/"scores.csv", scores)
    (folder/"index.html").write_text(
        '<!doctype html><meta charset="utf-8"><title>Paired lighting review</title>'
        '<style>body{background:#101621;color:#dbe7fc;font:16px system-ui;margin:3%}'
        'div{display:grid;grid-template-columns:1fr 1fr;gap:10px}img{width:100%}</style>'
        '<h1>Paired lighting review</h1><p>Use a matched reference. In a private copy of '
        '<a href="scores.csv">the scoresheet</a> enter left, right, tie, or unscorable '
        'for each criterion. These stills cannot establish stability in motion.</p>'+"".join(page),
        encoding="utf-8")


def _compare(ctx, index, key, city, scene, recipes, out, helpers, reference):
    tiles, pose, mask = _read_scene(scene, recipes.parent, out)
    models = preview.catalog(tiles)
    if "grids" in scene:
        want = set(scene["grids"])
        models = [m for m in models if m.cell.key in want]
        selected = list(preview.local_models(models, pose["target"], pose["radius"]))[:48]
        if not want or {m.cell.key for m in selected} != want:
            raise ValueError(f"Missing, overlapping or out-of-range models for {key}")
    frames = {}
    rows, models_out = [], []
    for arm in exp.ARMS:
        if reference and arm in ("A", "B"):
            exp.bind(reference if arm == "A" else helpers, extended=arm != "A")
        folder = out/key/arm
        stats = preview.render(ctx, tiles, models, out=folder, material=_material(index, arm),
                               diagnostics=True, **pose)
        ids, ambient, lit = _diagnostics(folder)
        frames[arm] = lit
        metadata = json.loads((folder/"scene.json").read_bytes())
        pose_json = json.dumps(metadata["camera"], sort_keys=True)
        signature = [(m["grid"], m["asset"], m["geometry"], m["day_hash"]) for m in stats]
        fingerprint = exp.digest(json.dumps(signature).encode())
        day = exp.digest((folder/"day.png").read_bytes())
        if arm == "off":
            if not np.array_equal(ambient, lit):
                raise ValueError("No-emission control changed")
            fixed = (fingerprint, day, pose_json)
            first_ids = ids
            surface = ids != 0
            Image.fromarray(surface).save(out/key/"surface.png")
            if mask is not None:
                if not (mask & surface).any():
                    raise ValueError("Blocked mask has no model pixels")
                Image.fromarray(mask & surface).save(out/key/"blocked.png")
        if (fixed != (fingerprint, day, pose_json) or not np.array_equal(ids, first_ids)
                or not np.array_equal(ambient, frames["off"])):
            raise ValueError("Day pixels, geometry, camera, visibility or ambient changed")
        delta = lit-frames.get("A", lit)
        if arm != "off":
            Image.fromarray(np.clip(128+3*delta, 0, 255).astype("u1")).save(folder/"difference.png")
        lifted = np.max(lit-ambient, axis=2) >= 12
        matched = {i for m in stats for i in m["matched_ids"]}
        scores = [m["class_confidence"] for m in stats if m["matched_buildings"]]
        row = dict(key=key, city=city, arm=arm, mesh_hash=fingerprint, camera=pose_json,
                   models=len(stats), model_pixels=int(surface.sum()),
                   quality_mean=float(np.mean([m["quality"] for m in stats])),
                   matched_buildings=len(matched), candidate_cells=sum(bool(m["candidates"]) for m in stats),
                   class_confidence_min=min(scores, default=None),
                   without_annual_sample=sum(m["quality"] == 0 for m in stats),
                   lifted_12=int((surface & lifted).sum()), changed_vs_A_12=None if arm == "off" else
                   int(np.sum(surface & (np.max(abs(delta), axis=2) >= 12))),
                   blocked_pixels=None if mask is None else int(np.sum(mask & surface)),
                   spill_12=None if mask is None else int(np.sum(mask & surface & lifted)),
                   texture_bytes=sum(m["emitted"]+m["day"] for m in stats),
                   emitted_bytes=sum(m["emitted"] for m in stats), review="unreviewed")
        rows.append(row)
        models_out.extend(dict(key=key, city=city, arm=arm, **m) for m in stats)
    return rows, models_out, [dict(key=key, city=city, **pair) for pair in _effects(frames, surface)]


def _gallery(out, rows):
    sections = []
    for row in rows:
        key, arm = row["key"], row["arm"]
        if arm == "off":
            sections.append(f"<h2>{escape(row['city'])} · {key}</h2>"
                            f'<div><figure><img src="{key}/off/day.png"><figcaption>Day</figcaption></figure>'
                            f'<figure><img src="{key}/surface.png"><figcaption>Visible models</figcaption></figure></div>')
        diff = f'<img src="{key}/{arm}/difference.png">' if arm != "off" else ""
        sections.append(f'<h3>{arm} · {row["matched_buildings"]} matched · {row["lifted_12"]} lifted pixels</h3>'
                        f'<div><img src="{key}/{arm}/night.png">{diff}</div>')
    (out/"index.html").write_text(
        '<!doctype html><meta charset="utf-8"><title>Night material comparison</title>'
        '<style>body{font:16px system-ui;background:#101621;color:#dbe7fc;margin:3%}'
        'div{display:grid;grid-template-columns:1fr 1fr;gap:12px}figure{margin:0}'
        'img{width:100%}h2{margin-top:2em}h3{font-weight:400}</style>'
        '<h1>Night material comparison</h1><p>Private offline render. The same camera, day material and mesh '
        'are used throughout. Atmosphere, roads, landscape imagery and X-Plane exposure are absent.</p>'
        '<p>Off shows ambient only. A uses current lighting, B adds annual brightness, C adds building use to A, '
        'and D combines both. Right images show three times the signed channel difference from A around middle grey. '
        'The visible model mask does not classify surfaces. A blank spill field means unlabelled.</p>'
        + "".join(sections), encoding="utf-8")


def compare(scenes, index_dir, helpers, out, reference=None):
    from .simulator.gl import context
    index, manifest = exp.verified(index_dir)
    control = exp.bind(reference, extended=False) if reference else None
    helper = exp.bind(helpers)
    recipes = json.loads(scenes.read_bytes())
    if not isinstance(recipes, list) or not recipes:
        raise ValueError("Expected a nonempty list of local views")
    seen = set()
    for scene in recipes:
        name = scene["key"]
        if not re.fullmatch("[a-zA-Z0-9_-]{1,64}", name) or name.lower() in seen:
            raise ValueError("Choose unique alphanumeric scene names")
        seen.add(name.lower())
        if not isinstance(scene["city"], str) or not scene["city"].strip():
            raise ValueError("Name each study city")
        _read_scene(scene, scenes.parent, out)
    rows, per_model, effects = [], [], []
    app, ctx, surface = context()
    try:
        out.mkdir(parents=True, exist_ok=False)
        for scene in recipes:
            measures, detail, paired = _compare(ctx, index, scene["key"], scene["city"], scene,
                                                scenes, out, helpers, reference)
            rows.extend(measures)
            per_model.extend(detail)
            effects.extend(paired)
    finally:
        ctx.doneCurrent()
    _write(out/"results.csv", rows)
    _write(out/"models.csv", per_model)
    _write(out/"effects.csv", effects)
    _write(out/"balanced.csv", list(_balanced(effects)))
    _gallery(out, rows)
    _blinded(out, rows, exp.digest(scenes.read_bytes()))
    receipt = dict(index=manifest, helper=helper, reference=control or helper, recipes=exp.digest(scenes.read_bytes()),
                   views=len(recipes), arms=exp.ARMS)
    (out/"run.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return rows


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--scenes", type=Path, required=True, help="Private JSON view recipes")
    p.add_argument("--index", type=Path, required=True, help="Validated context directory")
    p.add_argument("--helpers", type=Path, required=True, help="Trusted local build of aophotonight.dll")
    p.add_argument("--reference", type=Path, help="Preserved baseline helper directory for A")
    p.add_argument("--out", type=Path, required=True, help="New private gallery folder")
    args = p.parse_args()
    result = compare(args.scenes, args.index, args.helpers, args.out, args.reference)
    print(f"{len(result)} fixed-camera renders in {args.out}")


if __name__ == "__main__":
    main()
