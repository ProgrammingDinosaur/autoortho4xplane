"""Compare saved 3D scenery with and without procedural lighting, entirely offline.

This is a material diagnostic. There is no X-Plane atmosphere, exposure,
road network, ground imagery or airport lighting in these renders.
"""
import argparse
from dataclasses import dataclass
from io import BytesIO
import json
import math
from pathlib import Path
from types import SimpleNamespace
import time

import numpy as np
from PIL import Image

from autoortho.photogrammetry import night, store
from autoortho.photogrammetry.geo import Cell, distance, above, axes, wrap
from autoortho.photogrammetry.install import SetupError, plain
from autoortho.photogrammetry.scenery import Terrain
from .simulator import geometry, mesh
from .simulator.data import District


@dataclass
class Saved:
    cell: Cell
    terrain: Terrain
    record: store.Record


def catalog(tiles):
    """Only inspect complete immutable models. Never follow OBJ texture paths."""
    plain(tiles)
    found = {}
    for folder in tiles.iterdir():
        match = store.ASSET_ID.fullmatch(folder.name)
        if not match:
            continue
        try:
            record = store._read(folder, bytes.fromhex(match[1]))
            row = record.row
            cell = Cell.of(row.key)
            details = json.loads((folder/"manifest.json").read_bytes())["inputs"]
            if details["grid"] != cell.key or distance(cell.lat, cell.lon, row.lat, row.lon) > .1:
                continue
            terrain = Terrain(tuple(details["terrain"]), int(details["water"], 16), cell.place)
        except (ValueError, TypeError, KeyError, OSError, SetupError):
            continue
        rank = (record.displayed_level, row.texture, row.triangles, row.asset)
        if cell not in found or rank > found[cell][0]:
            found[cell] = rank, Saved(cell, terrain, record)
    return [item for _, item in found.values()]


def local_models(models, target, radius):
    """Select one level per footprint. Include a distant tile if it contains the target."""
    candidates = []
    for m in models:
        c = m.cell
        d = distance(*target, c.lat, c.lon)
        if d > radius+.5*math.hypot(*c.size):
            continue
        # Prefer the best available representation of the actual target,
        # even if a different part of its parent has higher resolution.
        contains = Cell.at(*target).parent(c.level) == c if c.level <= 16 else (
            abs(target[0]-c.lat) <= c.height/2 and abs(wrap(target[1]-c.lon)) <= c.width/2)
        candidates.append(((not contains, -c.level, d, c.ident), m))
    present, covered = set(), set()
    for _, item in sorted(candidates, key=lambda entry: entry[0]):
        cell = item.cell
        if cell.ident in covered or any(key in present for key in above(cell.ident)):
            continue
        yield item
        present.add(cell.ident)
        covered.update(above(cell.ident))


def bake(tiles, item, *, rebake=False):
    row = item.record.row
    model = mesh.read_asset(tiles, row.asset.hex())
    elapsed = 0.
    if not model.lit or rebake:
        day = Image.open(BytesIO(model.dds), formats=["DDS"]).convert("RGB")
        p = model.vertices
        start = time.perf_counter()
        model.lit = night.bake(item.cell, item.terrain, row.altitude, p[:, :3], p[:, 6:],
                               model.indices.reshape(-1, 3), day, lambda: None)
        elapsed = (time.perf_counter()-start)*1000
    return model, dict(grid=item.cell.key, level=item.record.displayed_level,
                       triangles=row.triangles, day=len(model.dds), emitted=len(model.lit),
                       brightness=round(night.intensity(item.cell), 3), bake_ms=round(elapsed, 2))


def contribution(ambient, night_rgb, ids):
    """Count visible material changes, independent of the sky/ground ratio.

    The threshold is in the lab's display values. It measures visibility of
    the added layer, never similarity to a photograph or emitted luminance.
    Read both colour and model IDs at the same single pixel centres.
    """
    surface = (ids[:, :, 0] | ids[:, :, 1]) != 0
    change = np.max(night_rgb.astype(np.int16)-ambient, axis=2)
    visible = change[surface]
    return dict(model_pixels=int(surface.sum()), lifted_12=int((visible >= 12).sum()),
                lifted_48=int((visible >= 48).sum()),
                background_changes=int(np.count_nonzero((night_rgb != ambient).any(axis=2) & ~surface)),
                max_channel_gain=int(visible.max(initial=0)))


def render(ctx, tiles, models, target, out, *, heading, range_m, height, aim, hfov,
           radius=650, size=(960, 600), rebake=False, material=None, diagnostics=False):
    from .simulator.renderer import Renderer
    visible = list(local_models(models, target, radius))[:48]
    if not visible or not night.available():
        raise RuntimeError("Need local scenery and the window lighting helper")
    anchor = visible[0]
    x, z = axes(target[0])
    cell = anchor.cell
    point = [[wrap(target[1]-cell.lon)*x, (cell.lat-target[0])*z]]
    floor = float(anchor.terrain.sample(np.array(point), cell)[0][0])
    district = District(target, floor)
    for m in visible:
        if m.cell.level == 16 and len(m.terrain.heights) == 225:
            district.patches[m.cell] = m.terrain
    local = lambda *p: geometry.local_points(target, *p)
    h = math.radians(heading)
    frame = SimpleNamespace(cam_lat=target[0]-range_m*math.cos(h)/z,
                            cam_lon=wrap(target[1]-range_m*math.sin(h)/x),
                            cam_alt=floor+height, hfov=hfov, heading=heading,
                            pitch=math.degrees(math.atan2(aim-height, range_m)), roll=0.,
                            sx=0., sy=0., dx=0., dy=0.)
    out.mkdir(parents=True, exist_ok=False)
    lab = Renderer(ctx, size, district, samples=2)
    lab.plane = False
    poses, stats = {}, []
    try:
        for i, m in enumerate(visible, 1):
            model, info = bake(tiles, m, rebake=rebake) if material is None else material(tiles, m)
            lab.upload(i, model, {})
            row = m.record.row
            poses[i] = (*local(row.lat, row.lon, row.altitude), 0., 0., 0.)
            stats.append(info)
        for style in ("day", "ambient", "dusk", "night"):
            lab.style = style
            host = SimpleNamespace(local=local)
            lab.draw(host, frame, poses, {})
            pixels, _ = lab.snapshot(pixels=False)
            Image.fromarray(pixels[:, :, :3]).save(out/(style+".png"))
            if style in ("ambient", "night"):
                lab.draw(host, frame, poses, {}, diagnostic=True, pixel_centres=True)
                exact, ids = lab.snapshot()
                if diagnostics:
                    # Compare the same pixel centres, independent of MSAA edge coverage.
                    Image.fromarray(exact[:, :, :3]).save(out/(style+"-exact.png"))
                    Image.fromarray(ids[:, :, :2].copy().view("<u2")[:, :, 0]).save(out/(style+"-ids.png"))
                if style == "ambient":
                    baseline = exact[:, :, :3]
                else:
                    gains = contribution(baseline, exact[:, :, :3], ids)
    finally:
        lab.close()
    (out/"scene.json").write_text(json.dumps({"target": target, "camera": vars(frame),
                                              "contribution": gains, "models": stats},
                                              indent=2), encoding="utf-8")
    return stats


def main():
    from .simulator.gl import context
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tiles", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="New private preview directory")
    parser.add_argument("--target", type=float, nargs=2, required=True, metavar=("LAT", "LON"))
    parser.add_argument("--heading", type=float, default=0.)
    parser.add_argument("--range-m", type=float, default=270.)
    parser.add_argument("--height", type=float, default=105., help="Camera height over target ground")
    parser.add_argument("--aim", type=float, default=25., help="Aim height over target ground")
    parser.add_argument("--hfov", type=float, default=55.)
    parser.add_argument("--radius", type=float, default=650.)
    parser.add_argument("--rebake", action="store_true", help="Recompute even existing night materials in RAM")
    args = vars(parser.parse_args())
    if not -90 < args["target"][0] < 90 or not -180 <= args["target"][1] <= 180:
        parser.error("Invalid target")
    if not 1 < args["hfov"] < 170 or not 0 < args["range_m"] <= 10000 or not 0 < args["radius"] <= 5000:
        parser.error("Invalid lens or distance")
    if args["out"].resolve().is_relative_to(args["tiles"].resolve()):
        parser.error("Write previews outside the scenery workspace")
    app, ctx, surface = context()
    try:
        stats = render(ctx, models=catalog(args["tiles"]), **args)
        print(f"Rendered {len(stats)} local models, {sum(bool(s['emitted']) for s in stats)} lit")
    finally:
        ctx.doneCurrent()


if __name__ == "__main__":
    main()
