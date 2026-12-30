"""Render each scene change twice with the same pose, after the timed run."""

import csv
from hashlib import sha256
from itertools import groupby
import json

import numpy as np

from .capture import image
from .flight import COLUMNS, Frame
from .mesh import read_asset

FIELDS = ("entered", "exposed", "upgraded", "downgraded", "changed")


def difference(before, after):
    """Compare pixel centres for ownership and resolved samples for colour.

    A pixel can change level because a surface moves and reveals a neighbour.
    An unknown level is counted as geometry but cannot prove an LOD change.
    """
    rgb, a = before
    new, b = after
    if rgb.shape != a.shape or a.shape != new.shape or a.shape != b.shape or a.shape[-1] != 4:
        raise ValueError("Frames need matching RGBA and ID buffers")
    result = dict.fromkeys(FIELDS, 0)
    # Bound intermediate storage even at 4K. Cast before subtracting uint8.
    for y in range(0, len(a), 128):
        rows = slice(y, y+128)
        old = (a[rows, :, 0] != 0) | (a[rows, :, 1] != 0)
        now = (b[rows, :, 0] != 0) | (b[rows, :, 1] != 0)
        left, right = a[rows, :, 3], b[rows, :, 3]
        known = old & now & (left != 0) & (right != 0)
        result["entered"] += int(np.count_nonzero(now & ~old))
        result["exposed"] += int(np.count_nonzero(old & ~now))
        result["upgraded"] += int(np.count_nonzero(known & (right > left)))
        result["downgraded"] += int(np.count_nonzero(known & (right < left)))
        delta = np.zeros(old.shape, bool)
        for channel in range(3):
            delta |= np.abs(rgb[rows, :, channel].astype("i2") - new[rows, :, channel]) >= 24
        result["changed"] += int(np.count_nonzero(delta))
    return result


def _steps(tape, events):
    changes = groupby(map(json.loads, events), lambda e: e["frame"])
    step, group = next(changes, (None, None))
    poses, assets = {}, {}
    for row in csv.DictReader(tape):
        if step != int(row["frame"]):
            continue
        current = poses.copy()
        for event in group:
            k = event["id"]
            if event["action"] == "loaded":
                assets[k] = event["asset"]
            elif event["action"] == "place":
                current[k] = tuple(event["pose"])
            elif event["action"] == "drop":
                current.pop(k, None)
                assets.pop(k, None)
        if current.keys() != poses.keys():
            order = [int(i) for i in row["draw_ids"].split()]
            # Restore the original SDK instance order for equal-depth surfaces.
            current = {**{k: current[k] for k in order}, **current}
            yield row, poses, current, assets
        poses = current
        step, group = next(changes, (None, None))
    if step is not None:
        raise ValueError("Instance events extend beyond the frame log")


def run(out, root, host, renderer, rec, credit):
    """Replay the actual submitted files in their temporary session, without a worker."""
    while rec.pending:
        rec.flush_one()
    rec.events.flush()
    rec.stream.flush()
    for k in list(renderer.models):
        renderer.release(k)
    tiles = root/"Output/AutoOrthoPhoto/tiles"
    groups = {}
    checks = 0
    width, height = renderer.size
    worst = 0

    with ((out/"frames.csv").open(encoding="utf-8") as tape,
          (out/"objects.jsonl").open(encoding="utf-8") as events,
          (out/"transitions.csv").open("x", encoding="utf-8", newline="") as stream):
        writer = csv.writer(stream)
        writer.writerow(("frame", "t", "event", "previous_ids", "new_ids", *FIELDS, "changed_pct"))
        for row, previous, current, assets in _steps(tape, events):
            frame = Frame(**{k: float(row[k]) if k != "flags" else int(row[k]) for k in COLUMNS})
            added, removed = current.keys()-previous.keys(), previous.keys()-current.keys()
            for k in added:
                renderer.upload(k, read_asset(tiles, assets[k]), {})
            old = {renderer.models[k].meta["grid"] for k in removed}
            new = {renderer.models[k].meta["grid"] for k in added}
            kind = ("swap" if old == new else "entry" if not old else
                    "exit" if not new else "mixed")
            renderer.draw(host, frame, previous, {}, diagnostic=True)
            before = renderer.snapshot()
            renderer.draw(host, frame, current, {}, diagnostic=True)
            after = renderer.snapshot()
            if [k for k, _, _ in renderer.visible] != [int(k) for k in row["draw_ids"].split()]:
                raise ValueError("Transition replay has different submitted objects")
            if row["rgba_sha256"]:
                if sha256(memoryview(after[0][::-1]).cast("B")).hexdigest() != row["rgba_sha256"]:
                    raise ValueError(f"Transition replay differs at frame {row['frame']}")
                checks += 1
            for k in removed:
                renderer.release(k)

            change = difference(before, after)
            n = change["changed"]
            pct = round(n*100/(width*height), 5)
            writer.writerow((row["frame"], row["t"], kind, " ".join(map(str, sorted(removed))),
                             " ".join(map(str, sorted(added))), *change.values(), pct))
            total = groups.setdefault(kind, dict(count=0, peak_pct=0., peak_frame=None, **dict.fromkeys(FIELDS, 0)))
            total["count"] += 1
            for key in FIELDS:
                total[key] += change[key]
            if pct > total["peak_pct"]:
                total.update(peak_pct=pct, peak_frame=int(row["frame"]))
            if kind == "swap" and n > worst:
                worst = n
                image(out/"swap-before.png", before[0], credit)
                image(out/"swap-after.png", after[0], credit)
            del before, after
    renderer.timers.collect(wait=True)
    return dict(groups=groups, verified=checks, peak_images=bool(worst))
