"""Counterfactual quarter scheduling on a recorded base layer.

Keep base through L18 timing, then let Demand split the available areas and
pick the next quarters every second. Use recorded work counts for calibration.
The constant-rate experiments reserve the same earlier work and charge the
remaining capacity at the local mean cost per sharp model. No downloading,
conversion, SDK, or changes to the input recording.

python -m tools.photogrammetry.simulator.order_replay OUTPUT RUN ... --rates 0
    Compare the recording to the current order with its actual service counts.
python -m tools.photogrammetry.simulator.order_replay OUTPUT RUN ... --turns
    Pair the current and trial orders at 11, 17 and 25 MB/s. Use a separate
    output directory for each trial. Both rules are confined to this lab.
"""
from collections import defaultdict
from dataclasses import replace
import math
from types import SimpleNamespace

import numpy as np

from autoortho.photogrammetry.demand import Demand
from autoortho.photogrammetry.geo import Cell, DEG, above, below, wrap
from autoortho.photogrammetry.options import Options
from autoortho.photogrammetry.planner import Pick
from autoortho.photogrammetry.zone import Zone
from .order_trace import Ground, region


class Route:
    def __init__(self, rec):
        self.rec = rec
        self.ground = g = Ground(rec)
        self.views = [rec.view(t) for t in rec.seconds]
        self.walls = rec.frames[:, 1]
        self.parents = {}
        self.sizes = {}
        full = set()
        self.owned = set()
        self.availability = (g.best > 0) & ~g.void
        writes, forces, slots = [], [], []
        placed, last = {}, {}
        for m in rec.models:
            key = m.key
            if not key >> 40:
                writes.append(m.made)
                forces.append(m.mb)
            if m.level == 18 and key >> 32 == 0:
                self.parents[key] = m.made
            if key >> 40:
                home = key & 0xffffffff
                # Some dense areas skip the rejected L18 build.
                self.parents.setdefault(home, m.made)
                self.sizes[key] = m.card
                self.owned.add(key)
                if m.level == Cell.of(key).sharpest:
                    full.add(key)
                slots.append(m)
                group = above(key)[0]
                last[group] = m.made
                placed[group] = min(placed.get(group, math.inf), m.placed)
        self.plain = self.owned-full
        self.deeper = {above(k)[0] for k in self.owned}
        self.delay = float(np.median([p-last[k] for k, p in placed.items() if p >= last[k] and np.isfinite(p)]))
        self.size = int(np.median(list(self.sizes.values())))
        self.cost = sum(m.mb for m in slots)/len(slots)
        self.service = np.searchsorted([m.made for m in slots], self.walls, side="right")
        self.fixed = np.r_[0., np.cumsum(forces)][np.searchsorted(writes, self.walls, side="right")]
        self.begin = writes[0]
        limits = [(w, s["graphics_limit_mb"]) for w, s in rec.reports if s.get("graphics_limit_mb")]
        self.budget = np.interp(self.walls, *zip(*limits))
        self.actual = g.paint(rec.models)
        # A recorded upgrade removed its parent. Keep the underlying L18
        # until the simulated siblings replace it, even on a slower line.
        self.base = np.minimum(18, self.actual)
        self.empty = {}

    def vacant(self, key):
        if key not in self.empty:
            area = self.ground.slice(*region(key))
            self.empty[key] = key not in self.owned and not self.availability[area].any()
        return self.empty[key]

    def delivery(self, rate):
        if not rate:
            return self.service, np.arange(len(self.walls))
        total = np.maximum(0., self.walls-self.begin)*rate*(1-self.rec.dropped/self.rec.total)
        # Reserve fixed work first. When even this exceeds the available
        # bytes, delay the base and its dependants together until it fits.
        paid = np.searchsorted(self.fixed, total, side="right")-1
        stage = np.minimum(np.arange(len(self.walls)), paid)
        free = np.minimum.accumulate((total-self.fixed)[::-1])[::-1]
        return np.maximum(0, free/self.cost).astype(int), stage


def trial_order(name, view, zone, parents, quarters):
    """Change priority alone, after the ordinary split and budget decisions.

    Passing puts the first visible upgrade over ground falling behind back
    in physical distance order. Behind charges only unseen work off the
    path and beyond 1.25 km twice its usual wait. Keep sibling exchanges,
    in-progress work and every decision about retention in Demand.
    """
    distance = {p.key: p.distance for p in parents}
    seen = zone.sector(view)
    for p in quarters:
        gap = distance[p.key & 0xffffffff]
        rank = p.distance
        if name == "passing":
            if p.cell.level == 17 and p.zone > gap+300 and seen(p.cell):
                rank = min(rank, max(1250., gap))
        elif name == "behind":
            if view.speed > 8 and gap > 1250 and p.zone > gap and not seen(p.cell):
                rank *= 2
        else:
            raise ValueError(name)
        yield p if rank == p.distance else replace(p, distance=rank)


def simulate(route, rate=0, trial=None):
    """Replay completed sibling groups. No part paints before all four finish."""
    demand = Demand(False)
    options = Options(quality="custom", max_level=22)
    ground = route.ground
    completed = np.full(ground.shape, 0, np.uint8)
    capacity, stage = route.delivery(rate)
    shown = route.base[np.maximum(0, stage)]
    shown[stage < 0] = 0
    done, active = set(), set()
    display = SimpleNamespace(displayed=lambda key, asset: key in active, failed={})
    pending = defaultdict(list)
    used = []
    for t, v in enumerate(route.views):
        now = route.walls[t]
        for key in pending.pop(t, ()):
            for child in below(key):
                if child not in done:
                    continue
                active.add(child)
                area = ground.slice(*region(child))
                level = demand.ready[child].level
                np.maximum(completed[area], level, out=completed[area])
        np.maximum(shown[t], completed, out=shown[t])
        work = capacity[t]-(capacity[t-1] if t else 0)
        if work < 1:
            used.append(0)
            continue
        demand.graphics = int(route.budget[t])
        demand.planner.speed = v.speed
        zone = demand.planner.zone = Zone.of(v)
        parents = []
        for key, available in route.parents.items():
            if available > route.walls[stage[t]]:
                continue
            cell = Cell.of(key)
            lat, lon, width, height = cell.frame
            east = DEG*math.cos(math.radians(v.lat))
            distance = math.hypot(max(0., abs(wrap(lon-v.lon))-width/2)*east,
                                  max(0., abs(lat-v.lat)-height/2)*DEG)
            parents.append(Pick(cell, key, 18, 1024, distance, distance, math.inf, zone=zone.around(cell)))
            if key not in demand.fitted:
                demand.fitted.add(key)
                demand.ready[key] = SimpleNamespace(weight=2 << 20, level=18)
                demand.validated.add(key)
        quarters = demand._split(v, options, parents)
        if trial:
            quarters = trial_order(trial, v, zone, parents, quarters)
        demand.picks = {p.key: p for p in quarters}
        demand.answers.clear()
        for p in demand.picks.values():
            if route.vacant(p.key):
                demand.void.add(p.key)
        queue = demand.quarters(now, int(work), display=display)
        used.append(len(queue))
        for p in queue:
            key = p.key
            level = p.cell.base if key in route.plain else p.level
            if level == p.cell.base:
                demand.dull.add(key)
            demand.ready[key] = SimpleNamespace(asset=key, level=level, weight=route.sizes.get(key, route.size))
            demand.validated.add(key)
            # Allow L19 and L20 on mapped land. Only offer still finer
            # detail where at least one recording shows that it exists.
            if level >= 20 and key not in route.deeper and not np.any(ground.best[ground.slice(*region(key))] > level):
                demand.crowded.add(key)
            done.add(key)
            parent = above(key)[0]
            if all(k in done or k in demand.void for k in below(parent)):
                pending[max(t+1, np.searchsorted(route.walls, now+route.delay))].append(parent)
    shown[:, ground.void] = 0
    return shown, used


class Turns:
    """Fully covered ground at L18. Only the cost of sharpening can change.

    Turn at 30 s, look back at 45 s. Also exercise a rapid scan and a circle
    with the camera facing the centre. Speed is in metres per second.
    """
    def __init__(self, name, speed, yaw):
        from .flight import offset

        self.name = name
        self.walls = np.arange(76)
        self.views = []
        frames = np.zeros((len(self.walls), 21))
        self.parents, self.sizes, self.plain, self.deeper = {}, {}, set(), set()
        for t in self.walls:
            if name == "circle":
                angle = t*speed/400.
                track, heading = 90-math.degrees(angle), -math.degrees(angle)
                x, y = 400*math.sin(angle), -400*math.cos(angle)
            else:
                track, x, y = 0., 0., t*speed
                if name == "scan":
                    heading = [0., -90., 0., 90., 180., 0.][max(0, min(5, (t-26)//4))]
                else:
                    heading = yaw if 30 <= t < 45 else 0.
            lat, lon = offset((19.43, -99.13), x, y)
            frames[t, 13:21] = lat, lon, 150., heading, -10., 0., 80., 1.
            self.views.append(SimpleNamespace(lat=lat, lon=lon, agl=150., heading=heading, pitch=-10.,
                                               roll=0., fov=80., width=2560, height=1440, flags=8, speed=speed,
                                               track=track, aircraft_lat=lat, aircraft_lon=lon, aircraft_agl=150.))
            cell = Cell.at(lat, lon)
            for j in range(-8, 9):
                for i in range(-8, 9):
                    self.parents[Cell(cell.row+j, cell.col+i).ident] = 0.
        self.ground = Ground(SimpleNamespace(frames=frames, run=None))
        self.base = self.actual = np.full((len(frames), *self.ground.shape), 18, np.uint8)
        self.delay = 1.
        self.budget = np.full(len(frames), 12288.)
        self.size = 5 << 20

    def vacant(self, key):
        return False

    def delivery(self, rate):
        # About 25% of the line remains reserved for base and dropped nodes.
        return (self.walls*rate*.75/2.7).astype(int), self.walls


def measure(route, rate, before, after):
    """Score each second on the same squares. Track losses even on a tied mean."""
    g = route.ground
    rows = []
    for t, (old, new) in enumerate(zip(before, after, strict=True)):
        area, d, seen = g.distances(t, 12000)
        use = (g.mapped[area] | (route.actual[t][area] > 0)) & ~g.void[area]
        use &= (d >= 3000) | (g.best[area] > 0) | (route.actual[t][area] > 0)
        view = use & seen & (d < 3000)
        near = use & (d < 1000)
        ring = use & (d >= 1000) & (d < 3000)
        outer = use & (d >= 3000) & (d < 6000)
        far = use & seen & (d >= 3000) & (d < 12000)
        v = route.views[t]
        lost = new < old
        # A recording can move the camera independently of the aircraft.
        # Inspect all changes, including those outside the scoring masks.
        y, x = np.nonzero(lost)
        ay, ax = g.camera[t]+np.array([v.aircraft_lat-v.lat, wrap(v.aircraft_lon-v.lon)])/g.step
        dy, dx = g.scale[t]
        close = np.hypot((y+.5-ay)*dy, (x+.5-ax)*dx) < 1000
        row = dict(s=t, rate=rate, heading=v.heading, track=v.track, speed=v.speed, fov=v.fov,
                   near_losses=np.count_nonzero(close),
                   camera_losses=np.count_nonzero(lost[area] & (d < 1000)),
                   view_losses=np.count_nonzero(lost[area] & seen & (d < 3000)),
                   holes=np.count_nonzero(lost & (new == 0)),
                   base_losses=np.count_nonzero(lost & (new < 18)))
        for suffix, layer in (("_old", old[area]), ("_new", new[area])):
            for name, where, level in (("view", view, 19), ("v20", view, 20), ("near19", near, 19),
                                       ("near20", near, 20), ("ring19", ring, 19), ("ring18", ring, 18),
                                       ("outer18", outer, 18), ("far18", far, 18)):
                row[name+suffix] = 100*np.count_nonzero(where & (layer >= level))/max(1, np.count_nonzero(where))
            row["empty"+suffix] = np.count_nonzero((near | ring) & (layer == 0))
        rows.append(row)
    return rows


def replay(route, rate, trial):
    """At rate zero compare actual placement to current order at measured service."""
    if rate:
        before, first = simulate(route, rate)
        after, second = simulate(route, rate, trial)
    else:
        before, first = route.actual, np.diff(route.service, prepend=0)
        after, second = simulate(route)
    rows = measure(route, rate, before, after)
    for i, row in enumerate(rows):
        row["work_old"], row["work_new"] = first[i], second[i]
    return rows


def main():
    import argparse
    from pathlib import Path
    from .order_account import write
    from .order_trace import Recording

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("runs", nargs="*", type=Path)
    parser.add_argument("--written", type=Path, help="alternate inventory for a single recording")
    parser.add_argument("--turns", action="store_true")
    parser.add_argument("--rates", type=int, nargs="+", default=[11, 17, 25])
    parser.add_argument("--trial", choices=["passing", "behind"], default="passing")
    args = parser.parse_args()
    if args.written and len(args.runs) != 1:
        parser.error("--written needs exactly one recording")
    if not args.runs and not args.turns:
        parser.error("supply a recording or --turns")
    args.output.mkdir(exist_ok=True, parents=True)

    def compare(name, route, start):
        for rate in args.rates:
            if not rate and isinstance(route, Turns):
                continue
            rows = replay(route, rate, args.trial)
            write(args.output/f"{name}-{rate}.csv", rows)
            a, b = np.array([(r["view_old"], r["view_new"]) for r in rows[start:]]).T
            change = b-a
            print(name, rate, args.trial if rate else "calibration",
                  f"{a.mean():.2f} -> {b.mean():.2f}, MAE {abs(change).mean():.2f},",
                  f"worst {change.min():+.2f} at {start+change.argmin()} s,",
                  "seconds worse in view / within 1 km / below L18",
                  np.count_nonzero(change < 0), sum(r["near_losses"] > 0 for r in rows),
                  sum(r["base_losses"] > 0 for r in rows), flush=True)

    for path in args.runs:
        compare(path.name, Route(Recording(path, args.written)), 60)
    if args.turns:
        for name, speed, yaw in (("rest90", 0, 90), ("restL", 0, -90), ("rest180", 0, 180),
                                 ("fly90", 55, 90), ("flyL", 55, -90), ("fly180", 55, 180),
                                 ("scan", 55, 0), ("circle", 30, 0)):
            compare(name, Turns(name, speed, yaw), 30)


if __name__ == "__main__":
    main()
