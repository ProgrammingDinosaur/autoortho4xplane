"""Read a single Photo Lab city run without running the worker or changing the score.

The recorder measures SDK requests, loads and placements. It has no per-model
network trace. Estimate node bytes from the footprint at the requested level
and the worker's totals. Joins reuse the original models and cost no packets.
"""
import csv
from dataclasses import dataclass, field
from datetime import datetime
import json
import math
import struct
from types import SimpleNamespace

import numpy as np

from autoortho.photogrammetry.geo import Cell, STEP, axes, cell_width
from .reference import Reference

FLY = struct.Struct("<2d4f2f2I6d5f")


@dataclass
class Model:
    key: int
    level: int
    made: float
    card: int
    request: float = math.inf
    loaded: float = math.inf
    intervals: list = field(default_factory=list)
    mb: float = 0.
    ask: float = 0.

    @property
    def placed(self):
        return self.intervals[0][0] if self.intervals else math.inf


def inventory(assets, changes, written):
    """Expand joins, including replacements with no intervening drop."""
    models = {name: Model(a["key"], a["level"], written.get(name, a["wall"]), a["card"])
              for name, a in assets.items() if not a["joined"]}
    active = {}

    def members(name):
        return assets[name]["parts"] if assets[name]["joined"] else (name,)

    for wall, action, key, name in changes:
        if action in "RL":
            for part in members(name):
                m = models[part]
                if action == "R":
                    m.request = min(m.request, wall)
                    m.made = min(m.made, wall)
                else:
                    m.loaded = min(m.loaded, wall)
        if action == "P" or (action == "D" and active.get(key) == name):
            if key in active:
                for part in members(active.pop(key)):
                    models[part].intervals[-1][1] = wall
            if action == "P":
                active[key] = name
                for part in members(name):
                    models[part].intervals.append([wall, math.inf])
    return sorted(models.values(), key=lambda m: m.made)


def alignment(fly, frames):
    """Align QPC clocks using camera positions on the moving part of the route."""
    index = {}
    for f in frames:
        index.setdefault((round(f.cam_lat, 7), round(f.cam_lon, 7)), f.t)
    moving = fly[np.flatnonzero(abs(np.diff(fly[:, 13])) > 1e-9)]
    delta = [r[1]-index[k] for r in moving[::3]
             if (k := (round(r[13], 7), round(r[14], 7))) in index]
    if len(delta) < 5:
        raise ValueError("Not enough common moving frames to align recordings")
    return float(np.median(delta))


def traffic(run):
    with (run/"samples.jsonl").open(encoding="utf-8") as samples:
        sample = json.loads(samples.readline())
    offset = sample["time"]-sample["wall"]
    for path in sorted(run.glob("autoortho.log*"), reverse=True):
        with path.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if "Photogrammetry {" in line or "Photogrammetry final {" in line:
                    status = json.loads(line[line.index("{"):])
                    if "bytes_by_kind" in status:
                        yield datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S,%f").timestamp()-offset, status


def allocate(models, reports):
    """Return measured node MB and estimated MB dropped from read-ahead.

    A base model spans one horizontal node, a full upgrade 4 x 4, and a
    fallback quarter 2 x 2. Fit the mean cost of a full upgrade to this run
    after allowing one mean packet per base and per dropped node. Approximate
    network issue by matching cumulative model cost in write order to logs.
    Actual packet size, order, reuse, skips and individual starts are unknown.
    """
    last = reports[-1][1]
    total = last["bytes_by_kind"]["NodeData"]/1e6
    packet = total/last["request_counts"]["NodeData"]
    drop = packet*last["ahead_dropped"]
    weights = [4**(m.level-Cell.of(m.key).level) for m in models]
    coarse = sum(n == 1 for n in weights)
    unit = (total-drop-coarse*packet)/(sum(weights)-coarse)
    wall, received = zip(*[(w, s["bytes_by_kind"].get("NodeData", 0)/1e6) for w, s in reports])
    starts = np.flatnonzero(np.diff(received) > 0)
    if not starts.size or unit <= 0:
        raise ValueError("Missing node delivery history")
    cost = np.where(np.array(weights) == 1, packet, unit*np.array(weights))
    # Anchor batches of about 100 full models to delivered bytes one second
    # before their writes. This allows for differences between districts.
    # The first few MB can arrive on the loading screen, before camera data.
    cumulative = np.cumsum(cost)
    ends = np.searchsorted(cumulative, np.arange(1600*unit, cumulative[-1], 1600*unit))
    delivered = np.interp([models[i].made-1 for i in ends], wall, received)
    billed = np.interp(cumulative, np.r_[0, cumulative[ends], cumulative[-1]],
                       np.r_[0, delivered, total])
    times = np.interp(np.r_[0, billed[:-1]], received[starts[0]:], wall[starts[0]:])
    shares = np.diff(np.r_[0, billed])*(total-drop)/total
    for m, mb, t in zip(models, shares, times):
        m.mb, m.ask = float(mb), min(m.made, float(t))
    return total, drop


def half_angle(fly):
    return np.arctan(np.tan(np.deg2rad(fly[..., 19]/2))/np.maximum(.1, fly[..., 20]))


class Recording:
    def __init__(self, run, written=None):
        self.run = run
        path = next(run.glob("*.frames.bin"))
        self.city = path.name.split(".")[0]
        data = path.read_bytes()
        magic, size, count = struct.unpack_from("<3I", data)
        if magic != 0x31464F41 or size != FLY.size:
            raise ValueError("Unknown flight record")
        self.fly = np.asarray(list(FLY.iter_unpack(data[12:12+count*size])))
        ref = self.reference = Reference(next(run.glob("*.aoref")))
        if ref.full:
            raise ValueError("Incomplete event list")
        self.zero = alignment(self.fly, ref.frames)
        changes = ((e.t+self.zero, chr(e.action), e.key, e.asset.hex()) for e in ref.events)
        with (run/"assets.jsonl").open(encoding="utf-8") as f:
            assets = {r["asset"]: r for r in map(json.loads, f)}
        with (written or run/"written.tsv").open(encoding="utf-8") as f:
            made = {r["asset"]: float(r["written"]) for r in csv.DictReader(f, delimiter="\t")}
        self.missing_writes = len(assets.keys()-made.keys())
        self.models = inventory(assets, changes, made)
        self.reports = list(traffic(run))
        self.total, self.dropped = allocate(self.models, self.reports)
        self.seconds = np.arange(int(self.fly[-1, 0])+1)
        self.frames = self.fly[np.searchsorted(self.fly[:, 0], self.seconds)]
        self.indices = np.searchsorted(ref.times, self.frames[:, 1]-self.zero)

    def view(self, t):
        f = self.frames[t]
        i = min(len(self.reference.frames)-1, self.indices[t])
        r = self.reference.frames[i]
        return SimpleNamespace(lat=f[13], lon=f[14], agl=f[7], heading=f[16], pitch=f[17], roll=f[18],
                               fov=math.degrees(2*half_angle(f)), width=r.width, height=r.height,
                               flags=8, speed=r.speed, track=r.track, aircraft_lat=r.lat,
                               aircraft_lon=r.lon, aircraft_agl=r.agl)


def region(key):
    """Half-open rectangle in level 19 squares. A finer footprint counts once."""
    cell = Cell.of(key)
    scale = 2**(19-cell.level)
    a, b = int(cell.row*scale), int(cell.col*scale)
    size = max(1, int(scale))
    return a, b, a+size, b+size


class Ground:
    """One local grid per route, shared by every replay and both orders."""
    def __init__(self, recording):
        self.frames = recording.frames
        wide = cell_width(Cell.at(*self.frames[0, 13:15]).row)
        if any(cell_width(Cell.at(*f[13:15]).row) != wide for f in self.frames):
            raise ValueError("The route crosses a longitude subdivision")
        self.step = np.array([STEP, wide])/8
        camera = (self.frames[:, 13:15]+[90, 180])/self.step
        self.scale = np.array([axes(f[13])[::-1] for f in self.frames])*self.step
        margin = np.ceil(12500/self.scale.min(axis=0)).astype(int)
        origin = camera.min(axis=0).astype(int)-margin
        self.row, self.col = origin
        self.camera = camera-origin
        self.shape = tuple(camera.max(axis=0).astype(int)-origin+margin+1)
        self.best = np.zeros(self.shape, np.uint8)
        self.void = np.zeros(self.shape, bool)
        self.mapped = np.zeros(self.shape, bool)
        if not recording.run:
            self.best.fill(22)
            self.mapped.fill(True)
            return
        from autoortho.photogrammetry.exclusion_layer import _covered, coverage

        root = recording.run.parent.parent
        for row, left, right in _covered(coverage(root=root/"home/.autoortho-data/photo-index-v1")):
            if self.row-8 < 8*row < self.row+self.shape[0]:
                for a, b in zip(left, right):
                    self.mapped[self.slice(8*row, 8*a, 8*(row+1), 8*(b+1))] = True
        path = root/"reach"
        best = json.loads((path/f"{recording.city}.json").read_text(encoding="utf-8"))
        ground = json.loads((path/f"{recording.city}.ground.json").read_text(encoding="utf-8"))
        for points, dest in ((best, self.best), (ground["skipped"], self.void)):
            for key, level in points.items():
                r, c = map(int, key.split())
                if 0 <= r-self.row < self.shape[0] and 0 <= c-self.col < self.shape[1]:
                    dest[r-self.row, c-self.col] = (level if dest is self.best
                                                    else ground["filled"].get(key, 0) < level)

    def slice(self, r, c, end_r, end_c):
        return (slice(max(0, r-self.row), max(0, end_r-self.row)),
                slice(max(0, c-self.col), max(0, end_c-self.col)))

    def paint(self, models, *, placed=True, threshold=0):
        """Replay at integer path seconds. A join paints only its actual members."""
        times = self.frames[:, 1]
        levels = np.zeros((len(times), *self.shape), np.uint8)
        for m in models:
            if m.level < threshold:
                continue
            box = self.slice(*region(m.key))
            for start, end in m.intervals if placed else [(m.made, math.inf)]:
                section = levels[(slice(*np.searchsorted(times, [start, end])), *box)]
                np.maximum(section, m.level, out=section)
        levels[:, self.void] = 0
        return levels

    def distances(self, t, radius=3000):
        """Grid slice and horizontal range and sector mask for a path second."""
        f = self.frames[t]
        y, x = self.camera[t]
        dy, dx = self.scale[t]
        ry, rx = int(radius/dy)+1, int(radius/dx)+1
        area = np.s_[int(y)-ry:int(y)+ry+1, int(x)-rx:int(x)+rx+1]
        j, i = np.ogrid[area]
        n, e = (j+.5-y)*dy, (i+.5-x)*dx
        angle = np.arctan2(e, n)-math.radians(f[16])
        return area, np.hypot(e, n), abs((angle+math.pi) % math.tau-math.pi) <= half_angle(f)
