"""Offline reference pass for measuring what the streaming camera was missing."""
import csv
from hashlib import sha256
import math
from itertools import groupby

import numpy as np

from autoortho.photogrammetry import rocktree, scenery
from autoortho.photogrammetry.geo import Cell, DEG, STEP, cell_width, wrap
from .flight import COLUMNS, Frame
from .loader import home, parts
from .mesh import Model, mips, obj8, read_asset


def placement(host, lat, lon, alt):
    """Independently reproduce the plugin's tangent transform for unplaced cells."""
    origin = np.asarray(host.local(lat, lon, alt))
    direction = -1 if lat > 89.9999 else 1
    north = direction*(host.local(lat+direction*.0001, lon, alt)-origin)
    up = host.local(lat, lon, alt+100.)-origin
    up /= np.linalg.norm(up)
    north -= np.dot(up, north)*up
    x, y, z = north
    orientation = (math.atan2(x, -z), math.atan2(y, math.hypot(x, z)),
                   math.atan2(x*up[2]-z*up[0], np.linalg.norm(north)*up[1]))
    return tuple(map(float, np.asarray([*origin, *np.degrees(orientation)], dtype="f4")))


def blocks(district, *, radius=3, airports=None):
    """Generate the whole loopback city, with the same airport mask as the measured pass."""
    from .packets import City
    from tools.photogrammetry.packet_fixture import city_blocks
    terrain = scenery.Terrain((district.floor,)*225)
    city = City(district.centre, district.floor, 0, blocks=True, radius=radius)
    for cell in city.cells.values():
        if cell.level != 16:
            continue
        data = city_blocks(cell, "", city.jpg, district.floor)
        parts = list(rocktree.decode(data, 0, cell))
        mask = airports.mask(cell) if airports is not None else None
        try:
            asset = scenery.convert(cell, parts, terrain, 512, protected=mask)
        except scenery.NoVisibleGeometry:
            if mask is None:
                raise
            continue
        vertices, indices = obj8(asset.obj, asset.triangles)
        meta = dict(grid=cell.key, latitude=cell.lat, longitude=cell.lon, altitude=asset.altitude,
                    level=16, triangles=asset.triangles)
        yield Model(vertices, indices, asset.dds, mips(asset.dds), meta)


def saved(district, root, repairs):
    """Use the highest staged revision of each recorded grid, even if never requested."""
    repair = {item["source"]: item["asset"] for item in repairs or ()}
    for levels in district.exports.values():
        e = levels[max(levels)]
        key = e.record.row.asset.hex()
        if repairs is not None:
            yield read_asset(root/"Output/AutoOrthoPhoto/tiles", repair[key])
        else:
            yield read_asset(e.folder.parent, key)


def distance_bands(expected, camera, near):
    """Cells beyond close-up distance and cells in the configured detail radius.

    Use the reference geometry, never the scheduler's visibility decisions.
    A turn or zoom can change which cells contribute on every frame.
    """
    scale = DEG*math.cos(math.radians(camera.cam_lat))
    outer, in_range = {}, {}
    for grid, count in expected.items():
        cell = Cell(int(grid[:4], 16), int(grid[4:], 16))
        x = max(0., abs(wrap(cell.lon-camera.cam_lon))-cell_width(cell.row)/2)*scale
        y = max(0., abs(cell.lat-camera.cam_lat)-STEP/2)*DEG
        distance = math.hypot(x, y)
        if distance > 350:
            outer[grid] = count
        if distance <= near:
            in_range[grid] = count
    return outer, in_range


class Visits:
    """Stream per-cell waits, including repeat visits after looking away."""

    def __init__(self, dest):
        self.active = {}
        self.total = self.on_entry = self.never = self.dropouts = 0
        self.writer = csv.writer(dest)
        self.writer.writerow(("grid", "entry_s", "last_s", "outer_at_entry", "frames", "peak_pixels",
                              "first_l18_s", "wait_l18_s", "first_l19_s", "first_l20_s",
                              "frames_at_l18", "losses_l18"))

    def update(self, t, expected, counts, threshold, distant):
        for key in tuple(self.active):
            if expected.get(key, 0) < threshold:
                self.end(key)
        for key, pixels in expected.items():
            if pixels < threshold:
                continue
            levels = counts.get(key, (0, 0, 0))
            enough = 2*levels[0] >= pixels
            if key not in self.active:
                self.total += 1
                self.on_entry += int(enough)
                self.active[key] = dict(start=t, outer=key in distant, frames=0, peak=0,
                                        first=[None]*3, ready=False, good=0, losses=0)
            v = self.active[key]
            v["last"] = t
            v["frames"] += 1
            v["peak"] = max(v["peak"], pixels)
            for i in range(3):
                if v["first"][i] is None and 2*levels[i] >= pixels:
                    v["first"][i] = t
            if v["ready"] and not enough:
                self.dropouts += 1
                v["losses"] += 1
            v["ready"] = enough
            v["good"] += int(enough)

    def end(self, key):
        v = self.active.pop(key)
        base, middle, near = v["first"]
        self.never += int(base is None)
        wait = round(base-v["start"], 5) if base is not None else None
        self.writer.writerow((key, v["start"], v["last"], int(v["outer"]), v["frames"], v["peak"],
                              base, wait, middle, near, v["good"], v["losses"]))

    def finish(self):
        for key in tuple(self.active):
            self.end(key)
        return dict(visits=self.total, on_entry=self.on_entry, never=self.never, losses=self.dropouts)


class DetailCoverage:
    """Measure the full visible area and each significant cell independently.

    A missing cell counts against both denominators. Attribute known per-level
    pixel counts only to the same reference cell. Never substitute a model's
    maximum LOD or let one oversized silhouette pay for a missing neighbour.
    """
    columns = ("l18_area_pct", "l19_area_pct", "l20_area_pct", "significant_cells",
               "majority_l18_cells", "majority_l19_cells")

    def __init__(self):
        self.expected = self.significant = self.l17 = 0
        self.pixels = [0, 0, 0]
        self.majorities = [0, 0]
        self.since = self.sustained = None

    @staticmethod
    def count(expected, visible):
        counts = {}
        for row in visible:
            key = home(row["grid"])
            if key not in expected:
                continue
            values = counts.setdefault(key, [0, 0, 0, 0])
            n = sum(int(row["pixels"+str(i)]) for i in (20, 21, 22))
            values[2] += n
            n += int(row["pixels19"])
            values[1] += n
            n += int(row["pixels18"])
            values[0] += n
            values[3] += n+int(row.get("pixels17", 0))
        return counts

    def update(self, t, expected, visible, threshold):
        return self.update_counts(t, expected, self.count(expected, visible), threshold)

    def update_counts(self, t, expected, counts, threshold):
        total = sum(expected.values())
        area = [0, 0, 0]
        good = [0, 0]
        cells = 0
        for key, pixels in expected.items():
            at_level = counts.get(key, (0, 0, 0, 0))
            self.l17 += min(at_level[3], pixels)
            for i in range(3):
                area[i] += min(at_level[i], pixels)
            if pixels >= threshold:
                cells += 1
                for i in range(2):
                    good[i] += int(2*at_level[i] >= pixels)
        self.expected += total
        self.significant += cells
        for i in range(3):
            self.pixels[i] += area[i]
        for i in range(2):
            self.majorities[i] += good[i]
        if not cells or 5*good[0] < 4*cells or 5*area[0] < 4*total:
            self.since = None
        elif self.since is None:
            self.since = t
        elif self.sustained is None and t-self.since >= 1.-1.e-6:
            self.sustained = self.since
        return (*(round(n*100/total, 4) if total else None for n in area), cells, *good)

    def summary(self):
        def pct(value, total):
            return round(100*value/total, 4) if total else None
        return dict(l17_area_pct=pct(self.l17, self.expected),
                    l18_area_pct=pct(self.pixels[0], self.expected),
                    l19_area_pct=pct(self.pixels[1], self.expected),
                    l20_area_pct=pct(self.pixels[2], self.expected),
                    majority_l18_pct=pct(self.majorities[0], self.significant),
                    majority_l19_pct=pct(self.majorities[1], self.significant),
                    sustained_area_s=self.sustained)


class Coverage:
    """Count only pixels that the reference actually exposes on this frame."""
    def __init__(self):
        self.total = self.ready = self.late_frames = self.frames = 0
        self.reference = sha256()
        self.start = self.first = self.settled = None
        self.worst = 0
        self.entries = {}
        self.on_time = self.late = 0
        self.matched = self.regressions = self.biggest_return = 0
        self.previous = set()
        self.missing = set()

    def update(self, t, pixels, actual, threshold):
        # Fingerprint the denominators independently of delivered geometry.
        # Include empty frames and keep the result independent of draw order.
        self.reference.update(f"{threshold}:{sorted(pixels.items())}\n".encode("ascii"))
        total = sum(pixels.values())
        if not total:
            self.start = None
            self.previous.clear()
            self.missing.clear()
            return 0, 0, None
        self.frames += 1
        ready = sum(n for grid, n in pixels.items() if grid in actual)
        self.total += total
        self.ready += ready
        self.matched += sum(min(n, actual.get(k, 0)) for k, n in pixels.items())
        self.worst = max(self.worst, total-ready)
        pct = 100.*ready/total
        if pct < 95:
            self.start = None
            self.late_frames += 1
        else:
            if self.start is None:
                self.start = t
            if self.first is None:
                self.first = t
            if self.settled is None and t-self.start >= 1.-1.e-6:
                self.settled = self.start
        significant = {k for k, n in pixels.items() if n >= threshold}
        absent = significant-actual.keys()
        self.regressions += len(self.previous & absent)
        for grid in self.missing & actual.keys() & significant:
            self.biggest_return = max(self.biggest_return, pixels[grid])
        self.previous, self.missing = significant-absent, absent
        for grid in sorted(significant):
            if grid not in self.entries:
                on_time = grid in actual
                self.entries[grid] = [t, on_time, None, 0, 0]
                self.on_time += int(on_time)
                self.late += int(not on_time)
            item = self.entries[grid]
            if grid in absent:
                item[3] += 1
                item[4] = max(item[4], pixels[grid])
            elif item[2] is None:
                item[2] = t
        return total, ready, round(pct, 4)

    def save(self, path):
        with path.open("x", encoding="utf-8", newline="") as dest:
            writer = csv.writer(dest)
            writer.writerow(("grid", "first_significant_s", "on_time", "first_ready_s", "late_s",
                             "absent_frames", "peak_missing_pixels"))
            for grid, (t, on_time, ready, count, peak) in self.entries.items():
                delay = round(ready-t, 5) if ready is not None else None
                writer.writerow((grid, t, int(on_time), ready, delay, count, peak))

    def summary(self):
        return dict(reference_sha256=self.reference.hexdigest(),
                    matched_area_pct=round(100*self.matched/self.total, 4) if self.total else None,
                    dropouts=self.regressions, largest_late_entry=self.biggest_return,
                    never_ready=sum(e[2] is None for e in self.entries.values()), frames=self.frames, fraction_pct=round(100*self.ready/self.total, 4) if self.total else None,
                    under_95=self.late_frames, first_95_s=self.first, sustained_95_s=self.settled,
                    max_missing=self.worst, on_time=self.on_time, late=self.late)


def run(out, args, root, district, repairs, host, renderer, rec, inspection):
    """Second pass after the measured worker and all its asynchronous loads stopped.

    The metric is cell readiness weighted by reference screen area. A coarse
    building still counts as ready if the cell contributed any visible pixels.
    Texture quality and exact silhouettes are measured separately.
    """
    while rec.pending:
        rec.flush_one()
    rec.stream.flush()
    inspection.log.flush()
    renderer.timers.collect(wait=True)
    for ident in list(renderer.models):
        renderer.release(ident)
    airports = None
    if args.airport_layout:
        from autoortho.photogrammetry.airports import Airports, active_paths
        # Only read the installed airport definitions. The index directory
        # is part of the same temporary X-Plane as the generated session.
        airports = Airports(active_paths(args.xplane.resolve()), root/"Output/AutoOrthoPhoto/airports")
    models = (blocks(district, radius=args.city_radius, airports=airports)
              if args.city_blocks else saved(district, root, repairs))
    inventory, poses, used = {}, {}, 0
    for ident, model in enumerate(models, 1):
        used += model.vertices.nbytes + model.indices.nbytes + len(model.dds)-128
        if used > args.graphics*1024**2 or ident > 3500:
            raise ValueError("Reference set exceeds the GPU budget. Reduce --inventory")
        m = model.meta
        inventory[ident] = m["grid"]
        poses[ident] = placement(host, m["latitude"], m["longitude"], m["altitude"])
        renderer.upload(ident, model, {})
    if not poses:
        raise ValueError("No geometry for readiness reference")

    stats = Coverage()
    detail, outer, local = DetailCoverage(), DetailCoverage(), DetailCoverage()
    threshold = max(1, math.ceil(args.size[0]*args.size[1]/1000))
    with ((out/"frames.csv").open(encoding="utf-8") as tape,
          (out/"pixels.csv").open(encoding="utf-8") as log,
          (out/"visits.csv").open("x", encoding="utf-8", newline="") as stream,
          (out/"readiness.csv").open("x", encoding="utf-8", newline="") as dest):
        visits = Visits(stream)
        writer = csv.writer(dest)
        writer.writerow(("frame", "t", "reference_pixels", "ready_pixels", "ready_pct", "missing_grids",
                         *detail.columns, "outer_pixels", *("outer_"+field for field in outer.columns),
                         "in_range_pixels", *("in_range_"+field for field in local.columns)))
        actual = groupby(csv.DictReader(log), key=lambda r: int(r["frame"]))
        for row in csv.DictReader(tape):
            i, t = int(row["frame"]), float(row["t"])
            frame, visible = next(actual, (None, None))
            if frame != i:
                raise ValueError("Incomplete pixel log")
            visible = list(visible)
            present = {}
            for entry in visible:
                if int(entry["pixels"]):
                    key = home(entry["grid"])
                    present[key] = present.get(key, 0) + int(entry["pixels"])
            camera = Frame(**{k: float(row[k]) if k != "flags" else int(row[k]) for k in COLUMNS})
            renderer.draw(host, camera, poses, {}, diagnostic=True)
            _, image = renderer.snapshot(False, True)
            counts = host.pixel_counts(image, len(poses)+1)
            expected = {inventory[k]: int(counts[k, 0]) for k in np.flatnonzero(counts[:, 0])}
            # A merged area stands for the ordinary cells that it covers.
            for area in [k for k in present if len(k) > 8]:
                present.update((k, expected[k]) for k in parts(area) if k in expected and k not in present)
            total, ready, pct = stats.update(t, expected, present, threshold)
            distant, in_range = distance_bands(expected, camera, args.near)
            counts = detail.count(expected, visible)
            visits.update(t, expected, counts, threshold, distant)
            writer.writerow((i, t, total, ready, pct, " ".join(sorted(expected.keys()-present)),
                             *detail.update_counts(t, expected, counts, threshold), sum(distant.values()),
                             *outer.update_counts(t, distant, counts, threshold), sum(in_range.values()),
                             *local.update_counts(t, in_range, counts, threshold)))
        visits_summary = visits.finish()
    renderer.timers.collect(wait=True)
    stats.save(out/"arrivals.csv")
    return dict(cells=len(poses), threshold=threshold, gpu_bytes=used, detail=detail.summary(),
                outer=outer.summary(), in_range=local.summary(), near_m=args.near,
                visits=visits_summary, **stats.summary())
