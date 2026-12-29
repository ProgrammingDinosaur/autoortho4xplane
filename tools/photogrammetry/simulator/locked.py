"""Second, isolated graphics pass. Never feed recorded placements into the worker."""
from bisect import bisect_left
from collections import Counter
from contextlib import ExitStack
from itertools import islice
import math
import time

from .capture import Recorder, Inspection, save_json
from .compare import placements
from .flight import COLUMNS
from .mesh import read_asset


class LockedScene:
    def __init__(self, tiles, renderer, log, budget):
        self.tiles, self.renderer, self.log = tiles, renderer, log
        self.limit = budget*1024**2
        self.ids, self.assets, self.poses = {}, {}, {}
        self.used = self.loads = self.drops = self.swaps = 0

    def update(self, scene, offset, row):
        if len(scene) > 3500:
            raise ValueError("More than 2,000 reference instances")
        wanted = {asset: pose for asset, pose in scene.values()}
        if len(wanted) != len(scene):
            raise ValueError("Duplicate reference assets")
        previous = {v["grid"]: k for k, v in self.assets.items()}
        for asset in list(self.ids):
            if asset not in wanted:
                key = self.ids.pop(asset)
                self.used -= self.assets.pop(key)["gpu_bytes"]
                self.renderer.release(key)
                self.log.event(row, "drop", key)
                self.drops += 1
        poses = {}
        for asset, pose in wanted.items():
            if len(pose) != 6 or not all(map(math.isfinite, pose)):
                raise ValueError("Invalid model position")
            if asset not in self.ids:
                model = read_asset(self.tiles, asset)
                self.used += model.meta["gpu_bytes"]
                if self.used > self.limit or self.loads >= 65535:
                    raise ValueError("Recorded inventory exceeds playback budget")
                self.loads += 1
                key = self.ids[asset] = self.loads
                self.assets[key] = model.meta
                self.renderer.upload(key, model, {})
                self.log.event(row, "loaded", key, **model.meta)
                if model.meta["grid"] in previous:
                    self.swaps += 1
            key = self.ids[asset]
            placement = tuple(pose[i]+offset[i] for i in range(3))+tuple(pose[3:])
            if self.poses.get(key) != placement:
                self.log.event(row, "place", key, pose=placement)
            poses[key] = placement
        if poses != self.poses:
            self.poses = poses
        levels = Counter(m["level"] for m in self.assets.values())
        row.update(active=len(poses), loads=self.loads, drops=self.drops, pending=0, resident_bytes=self.used)
        for k in (16, 18, 19, 20, 21, 22):
            row[f"active{k}"] = levels[k]
        row["active_merged"] = row["active_quarters"] = 0
        return self.poses


def render(out, args, track, tiles, host, renderer, credit, frames, shots):
    """Use the reference timing and inventory to isolate rendering from asynchronous IO."""
    source = args.track
    out.mkdir()
    first = bisect_left(track.times, track.start-1.e-7)
    if not track.reference and not (source.parent/"objects.jsonl").is_file():
        raise ValueError("The original objects.jsonl must be beside the per-frame track")
    for ident in list(renderer.models):
        renderer.release(ident)
    dropped = renderer.timers.dropped
    label = "   |   ".join(filter(None, ("3D imagery: Google Earth", credit)))
    with ExitStack() as stack:
        feed = track.reference.placements() if track.reference else placements(source.parent)
        stack.callback(feed.close)
        changes = islice(feed, first, None)
        inspection = Inspection(out, args, credit)
        stack.callback(inspection.close)
        rec = Recorder(out, args.warmup)
        stack.callback(rec.close)
        stack.callback(renderer.timers.collect, wait=True)
        scene = LockedScene(tiles, renderer, rec, args.graphics)
        began = time.perf_counter()
        for i, (t, dt, f) in enumerate(islice(track.timeline(args.seconds), frames)):
            row = dict(frame=i, t=round(t, 7), dt=round(dt, 7), width=args.size[0], height=args.size[1],
                       wall_s=round(time.perf_counter()-began, 7), style=renderer.style, capture=int(i in shots),
                       plane=int(renderer.plane), **{k: getattr(f, k) for k in COLUMNS})
            offset = (0., 0., 0.)
            if track.reference:
                # Preserve the SDK camera-to-object displacement even when the simulated
                # tangent origin differs. The background still uses the modelled earth.
                ref = track.reference.frames[first+i]
                camera = host.local(f.cam_lat, f.cam_lon, f.cam_alt)
                offset = tuple(now-was for now, was in zip(camera, (ref.camera_x, ref.camera_y, ref.camera_z)))
            poses = scene.update(next(changes), offset, row)
            renderer.draw(host, f, poses, row, diagnostic=i in shots or args.pixels)
            row["draw_ids"] = " ".join(str(k) for k, _, _ in renderer.visible)
            if i in shots or args.pixels or args.video or args.hash_frames:
                buffers = renderer.snapshot(i in shots or args.video or args.hash_frames, i in shots or args.pixels)
                inspection.frame(row, buffers, host, scene.assets)
                if i in shots:
                    rec.snapshot(row, buffers, scene.assets.copy(), label)
            rec.frame(row, renderer.timers)
    summary = rec.summary()
    if summary["frames"] != frames:
        raise ValueError("Incomplete locked playback")
    summary.update(loads=scene.loads, drops=scene.drops, swaps=scene.swaps,
                   skipped_queries=renderer.timers.dropped-dropped)
    save_json(out/"locked.json", summary)
    return summary
