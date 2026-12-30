"""Frame telemetry and bounded screenshot analysis, separate from plugin callbacks."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import csv
import json
from pathlib import Path

import numpy as np

from .flight import COLUMNS


PALETTE = {0: (143, 157, 171), 16: (244, 140, 63), 17: (243, 201, 61), 18: (56, 166, 246), 19: (41, 202, 139), 20: (205, 119, 249),
           21: (248, 77, 120), 22: (69, 227, 232)}
TIMES = ("loop_ms", "frame_ms", "photo_cpu_ms", "photo_gpu_ms", "upload_cpu_ms",
         "upload_gpu_ms", "base_gpu_ms", "parse_ms", "load_ms", "readback_ms")
FIELDS = ("frame", "t", "wall_s", "dt", "width", "height", *COLUMNS, "style", "capture", "plane",
          "active", "pending", "submitted", "triangles", "resident_bytes", "active16", "active18",
          "active19", "active20", "active21", "active22", "active_merged", "active_quarters", "unseen", "hidden", "probes", "terrain_fallback", "loads", "drops", "credits", "errors",
          "requests", "source_bytes", "stage", "admission", "guard", "turn", "draw_ids", "rgba_sha256", *TIMES)


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf-8")


def image(path, rgb, credit):
    from PIL import Image, ImageDraw, ImageFont
    im = Image.fromarray(np.ascontiguousarray(rgb[:, :, :3]))
    if credit:
        draw = ImageDraw.Draw(im)
        try:
            font = ImageFont.truetype("segoeui.ttf", max(12, im.width//155))
        except OSError:
            font = ImageFont.load_default()
        text = draw.textbbox((0, 0), credit, font=font)
        x, y = 10, im.height-10-text[3]
        draw.rectangle((x-6, y-4, x+text[2]+6, im.height-4), fill=(14, 26, 31))
        draw.text((x, y), credit, font=font, fill=(255, 255, 255))
    im.save(path, compress_level=2)


def regions(diagnostic):
    """Summarize visible fragments independently of the model's maximum LOD."""
    height, width = diagnostic.shape[:2]
    result = []
    for y, band in enumerate(("Top", "Middle", "Bottom")):
        for x, side in enumerate(("left", "centre", "right")):
            block = diagnostic[y*height//3:(y+1)*height//3, x*width//3:(x+1)*width//3]
            present = (block[:, :, 0] | block[:, :, 1]) != 0
            level = block[:, :, 3][present]
            result.append(dict(region=band+" "+side, pixels=len(level), area=present.size,
                               l18=int((level >= 18).sum()), l19=int((level >= 19).sum()),
                               l20=int((level >= 20).sum()), l21=int((level >= 21).sum()),
                               magnified=int((block[:, :, 2][present] < 64).sum())))
    return result


def analyse(diagnostic, assets):
    ids = diagnostic[:, :, 0].astype("u2")+(diagnostic[:, :, 1].astype("u2") << 8)
    pixels = ids != 0
    counts = np.bincount(ids.ravel())
    detail = diagnostic[:, :, 3]
    amounts = np.bincount(detail.ravel(), minlength=256)
    unknown = int(amounts[0])-int(counts[0])
    by_level = {str(k): int(amounts[k]) for k in (16, 18, 19, 20)}
    for k in (17, 21, 22):
        if amounts[k]:
            by_level[str(k)] = int(amounts[k])
    by_level["mixed"] = unknown
    if sum(by_level.values()) != ids.size-int(counts[0]):
        raise ValueError("Invalid pixel-level detail code")
    colours = np.zeros((256, 3), "u1")
    for level, colour in PALETTE.items():
        colours[level] = colour
    visible = []
    for ident in np.flatnonzero(counts[1:])+1:
        asset = assets[int(ident)]
        visible.append(dict(id=int(ident), grid=asset["grid"], level=asset["level"], atlas=asset["atlas"],
                            pixels=int(counts[ident]), asset=asset["asset"]))
    visible.sort(key=lambda v: -v["pixels"])
    footprint = diagnostic[:, :, 2][pixels].astype("f4")/16-4
    sampled = len(footprint)
    level_map = colours[detail]
    level_map[~pixels] = (15, 28, 41)
    return dict(pixels=sampled, pixels_by_level=by_level, regions=regions(diagnostic),
                coverage_pct=round(100*sampled/ids.size, 3), visible=visible,
                magnified_pct=round(float((footprint < 0).mean())*100, 3) if sampled else None,
                mip_estimate_median=round(float(np.median(np.maximum(0, footprint))), 3) if sampled else None,
                centre_id=int(ids[ids.shape[0]//2, ids.shape[1]//2])), level_map


def screenshot(out, frame, t, rgb, diagnostic, assets, credit, style):
    base = f"frame-{frame:06d}"
    info, levels = analyse(diagnostic, assets)
    info.update(frame=frame, t=t, style=style, rgb=base+".png", levels=base+"-levels.png")
    image(out/info["rgb"], rgb, credit)
    image(out/info["levels"], levels, credit)
    save_json(out/(base+".json"), info)
    return info


def percentiles(samples):
    if not samples:
        return {"n": 0}
    v = np.asarray(samples, dtype="f8")
    return {"n": len(v), "max": round(float(v.max()), 6),
            **{f"p{k}": round(float(np.percentile(v, k)), 6) for k in (50, 95, 99)}}


class Recorder:
    def __init__(self, out, warmup):
        self.out, self.warmup = out, warmup
        self.stream = (out/"frames.csv").open("x", newline="", encoding="utf-8")
        self.writer = csv.DictWriter(self.stream, fieldnames=FIELDS)
        self.writer.writeheader()
        self.events = (out/"objects.jsonl").open("x", encoding="utf-8")
        self.pending = deque()
        self.samples = {k: [] for k in TIMES}
        self.frames = 0
        self.end_s = 0.
        self.first = {}
        self.peaks = {}
        self.captures = []
        self.shot_ids = set()
        self.writing = deque()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture")
        self.last_gpu = None
        self.last_capture = -100.
        self.drawn = 0

    def event(self, row, action, ident, **meta):
        self.events.write(json.dumps(dict(frame=row["frame"], t=row["t"], wall_s=row["wall_s"],
                                          action=action, id=ident, **meta), separators=(",", ":"))+"\n")

    def snapshot(self, row, buffers, assets, credit):
        self.shot_ids.add(row["frame"])
        while self.writing and (self.writing[0].done() or len(self.writing) >= 2):
            self.captures.append(self.writing.popleft().result())
        self.writing.append(self.executor.submit(screenshot, self.out, row["frame"], row["t"],
                                                 *buffers, assets, credit, row["style"]))

    def frame(self, row, timed):
        self.frames += 1
        self.end_s = row["t"]
        self.drawn += int(bool(row.get("submitted")))
        if row["capture"]:
            self.last_capture = row["wall_s"]
        usable = row["wall_s"] >= self.warmup and row["wall_s"]-self.last_capture >= .25
        for key in ("active", "submitted", "triangles", "resident_bytes", "active16", "active18",
                    "active19", "active20", "active21", "active22", "active_merged", "active_quarters"):
            if row.get(key):
                self.first.setdefault(key, row["wall_s"])
                self.peaks[key] = max(self.peaks.get(key, 0), row[key])
        self.pending.append((row, usable))
        # A row may still be awaiting its GPU query. Keep it until the query
        # has completed, or the timer ring has explicitly skipped that frame.
        waiting = {id(q[1]) for q in timed.pending} if timed else set()
        while self.pending and id(self.pending[0][0]) not in waiting:
            self.flush_one()

    def flush_one(self):
        row, usable = self.pending.popleft()
        if row.get("photo_gpu_ms") is not None:
            self.last_gpu = row["photo_gpu_ms"]
        for name, series in self.samples.items():
            if row.get(name) is not None and (usable or name in (
                    "load_ms", "parse_ms", "upload_cpu_ms", "upload_gpu_ms", "readback_ms")):
                series.append(row[name])
        self.writer.writerow(row)

    def close(self):
        self.executor.shutdown(wait=True)
        while self.pending:
            self.flush_one()
        self.stream.close()
        self.events.close()
        self.captures.extend(job.result() for job in self.writing)

    def summary(self):
        return dict(frames=self.frames, last_frame_s=self.end_s, frames_submitted=self.drawn, peaks=self.peaks, first_s=self.first,
                    timings={k: percentiles(v) for k, v in self.samples.items()}, captures=self.captures)


EDGE = 1.e-4  # Share of the picture that rounding may move in one exchange.


def wide(mask):
    """Pixels of a mask that belong to a gap at least two pixels wide."""
    block = mask[:-1, :-1] & mask[1:, :-1] & mask[:-1, 1:] & mask[1:, 1:]
    full = np.zeros_like(mask)
    for rows in (slice(None, -1), slice(1, None)):
        for cols in (slice(None, -1), slice(1, None)):
            full[rows, cols] |= block
    return int(np.count_nonzero(full))


class Silhouette:
    """Exact visible coverage for a stationary, fixed-footprint city.

    Newly arriving cells may add pixels. They may never remove an existing
    building pixel. While the same cells are drawn a swap cannot add one
    either. This also detects a dropped model on an intermediate frame.
    """
    def __init__(self):
        self.previous = None
        self.visible = {}
        self.checked = self.changed = self.swaps = 0
        self.lost = self.added = self.edges = self.most_edges = 0
        self.first_error = None

    def observe(self, row, diagnostic, assets, counts):
        current = (diagnostic[..., 0] != 0) | (diagnostic[..., 1] != 0)
        visible = {assets[int(i)]["grid"]: int(i) for i in np.flatnonzero(counts[:, 0])}
        if self.previous is None and not visible:
            return
        if self.previous is not None:
            self.checked += 1
            # Four quarters can take the place of one model or the reverse.
            # Their corners are rounded apart, so an edge can move a pixel.
            regrouped = visible.keys() != self.visible.keys()
            self.swaps += regrouped and bool({g[-8:] for g in visible.keys()-self.visible.keys()}
                                             & {g[-8:] for g in self.visible.keys()-visible.keys()})
            self.swaps += sum(grid in visible and visible[grid] != asset
                              for grid, asset in self.visible.items())
            if not np.array_equal(current, self.previous):
                gone = self.previous & ~current
                lost = int(np.count_nonzero(gone))
                if lost and regrouped:
                    thin = lost-wide(gone)
                    self.edges += thin
                    self.most_edges = max(self.most_edges, thin)
                    if thin <= gone.size*EDGE:
                        lost -= thin
                added = (int(np.count_nonzero(current & ~self.previous))
                         if visible.keys() == self.visible.keys() else 0)
                if lost or added:
                    self.changed += 1
                    self.lost += lost
                    self.added += added
                    if self.first_error is None:
                        self.first_error = row["frame"]
        self.previous = current
        self.visible = visible

    def summary(self):
        return dict(compared_frames=self.checked, visible_swaps=self.swaps, changed_frames=self.changed,
                    lost_pixels=self.lost, unexpected_pixels=self.added, first_error_frame=self.first_error,
                    edge_pixels=self.edges, most_edge_pixels=self.most_edges,
                    passed=bool(self.swaps and not self.changed))


class Inspection:
    """Optional every-frame pixel log and review video. Both intentionally cost extra."""
    def __init__(self, out, args, credit):
        import shutil
        import subprocess

        self.hash_frames = args.hash_frames
        self.silhouette = Silhouette() if getattr(args, "verify_coverage", False) else None
        self.video = self.log = None
        self.peak_pixels = 0
        self.first = {}
        self.nonempty = 0
        if args.video:
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise FileNotFoundError("--video requires FFmpeg on PATH")
            if args.mode in ("recorded", "live"):
                caption = "3D imagery: Google Earth"
            elif args.mode == "packets":
                caption = "Photo Lab    /    Generated HTTP/2 packets"
            else:
                caption = "Photo Lab    /    Procedural scene"
            (out/"credit.txt").write_text("    |    ".join(filter(None, (caption, credit))), encoding="utf-8")
            w, h = args.size
            import os
            font = (Path(os.environ["WINDIR"])/"Fonts/segoeui.ttf").as_posix().replace(":", r"\:")
            filters = (f"vflip,drawtext=fontfile='{font}':textfile=credit.txt:expansion=none:fontsize=15:"
                       "fontcolor=white:x=12:y=h-28:box=1:boxcolor=black@0.75:boxborderw=6")
            with (out/"encoder.log").open("xb") as log:
                self.video = subprocess.Popen(
                    [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt",
                     "rgba", "-s", f"{w}x{h}", "-framerate", str(args.fps), "-i", "pipe:0",
                     "-vf", filters, "-c:v", "libx264", "-threads", "3", "-crf", "17", "-preset",
                     "veryfast", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-n", "flight.mp4"],
                    stdin=subprocess.PIPE, stderr=log, stdout=subprocess.DEVNULL, cwd=out,
                    creationflags=subprocess.CREATE_NO_WINDOW)
        if args.pixels:
            self.log = (out/"pixels.csv").open("x", encoding="utf-8", newline="")
            self.csv = csv.writer(self.log)
            self.csv.writerow(("frame", "t", "id", "grid", "level", "atlas", "pixels",
                               "magnified_pixels", "mean_mip_estimate",
                               "mixed", "pixels16", "pixels17", "pixels18", "pixels19", "pixels20", "pixels21", "pixels22"))

    def frame(self, row, buffers, host, assets):
        rgb, diagnostic = buffers
        if self.hash_frames:
            # The top-down view is a negative-stride slice. Hash the original
            # packed GL rows before overlays, without copying the framebuffer.
            row["rgba_sha256"] = sha256(memoryview(rgb[::-1]).cast("B")).hexdigest()
        if self.log:
            counts = host.pixel_counts(diagnostic, row["loads"]+1)
            if self.silhouette:
                self.silhouette.observe(row, diagnostic, assets, counts)
            total = 0
            for ident in np.flatnonzero(counts[:, 0]):
                asset = assets[int(ident)]
                n, magnified, mip, *levels = map(int, counts[ident])
                total += n
                for level, amount in zip(("mixed", "16", "17", "18", "19", "20", "21", "22"), levels):
                    if amount:
                        self.first.setdefault(level, row["wall_s"])
                self.csv.writerow((row["frame"], row["t"], ident, asset["grid"], asset["level"],
                                   asset["atlas"], n, magnified, round(mip/(16*n), 4), *levels))
            if not total:
                self.csv.writerow((row["frame"], row["t"], 0, "", "", "", 0, 0, "", 0, 0, 0, 0, 0, 0, 0, 0))
            self.peak_pixels = max(self.peak_pixels, total)
            self.nonempty += int(bool(total))
        if self.video:
            try:
                self.video.stdin.write(memoryview(rgb[::-1]).cast("B"))
            except (OSError, BrokenPipeError) as exc:
                raise RuntimeError("Video encoding failed. See encoder.log.") from exc

    def close(self):
        if self.log:
            self.log.close()
            self.log = None
        if self.video:
            if self.video.poll() == 0 and self.video.stdin.closed:
                return
            try:
                self.video.stdin.close()
                if self.video.wait(timeout=20):
                    raise RuntimeError("Video encoding failed. See encoder.log.")
            finally:
                if self.video.poll() is None:
                    self.video.terminate()
                    self.video.wait(timeout=5)
