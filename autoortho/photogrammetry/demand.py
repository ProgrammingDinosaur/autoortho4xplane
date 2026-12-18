"""Schedule useful coarse coverage before expensive near upgrades."""
from collections import OrderedDict
from dataclasses import replace
import time

from .geo import distance
from .options import MiB
from .planner import Planner


class Demand:
    def __init__(self, synthetic):
        self.synthetic = synthetic
        self.planner = Planner()
        self.picks = {}
        self.ready = {}
        self.validated = set()
        self.retries = OrderedDict()
        self.no_room = set()
        self.age = {}
        self.cost = {16: 1., 18: 8.}
        self.successes = 0
        self.options = self.view = None

    def invalidate(self):
        self.planner = Planner()
        self.picks.clear()
        self.validated.clear()
        self.retries.clear()
        self.no_room.clear()
        self.age.clear()

    def update(self, view, options, now):
        self.view, self.options = view, options
        previous = self.planner.last
        old_options = self.planner.options
        if not self.planner.update(view, options, now, self.ready, self.synthetic):
            return False
        # Do not retry discarded, verified objects on every idle worker poll
        # or every periodic safety replan. A real change can free a slot.
        if (not previous or old_options != options or previous.epoch != view.epoch
                or distance(previous.lat, previous.lon, view.lat, view.lon) > 50
                or abs(previous.heading-view.heading) > 5 or abs(previous.pitch-view.pitch) > 5
                or abs(previous.altitude-view.altitude) > 75 or abs(previous.fov-view.fov) > 2):
            self.no_room.clear()
        self.picks = {pick.key: pick for pick in self.planner.picks}
        self.age = {key: self.age.get(key, now) for key in self.picks}
        return True

    def within(self, row):
        return distance(row.lat, row.lon, self.view.lat, self.view.lon) <= 1.5*self.options.far_m

    def adopt(self, state, records):
        for key, asset in state.active.items():
            rec = records.get(asset)
            if (rec and rec.valid and rec.row.key == key and
                    bool(key & 0x80000000) == self.synthetic):
                self.ready.setdefault(key, rec.row)

    def rank(self, now, graphics, used, constrained=False, far_fraction=1., cached_only=None):
        """Inspect only the visible set. Keep the first few choices for terrain requests."""
        free = max(0, graphics-used)*MiB
        bases, upgrades = [], []
        count = len(self.ready)
        for pick in self.picks.values():
            key = pick.key
            row = self.ready.get(key)
            if row and key in self.validated and row.level >= pick.level:
                continue
            base = not row or key not in self.validated
            level = (row.level if row else 16) if base else pick.level
            if (key, level) in self.no_room:
                continue
            if cached_only is not None and (key, level) not in cached_only:
                continue
            if not row and pick.distance > max(self.options.near_m, self.options.far_m * far_fraction):
                continue
            retry = self.retries.get((key, level))
            if retry and retry[0] > now:
                continue
            # Keep room for one positioned successor. Count geometry and
            # textures, including the old revision, until the plugin releases it.
            if (not row or row.level != level) and free < (21 if level == 18 else 2)*MiB:
                continue
            if not base:
                if pick.remaining_s < self.cost[18]*1.25:
                    continue
                if constrained and pick.distance > self.options.near_m*.5:
                    continue
                if constrained and pick.texture > 1024:
                    pick = replace(pick, texture=1024)
                upgrades.append((pick, level))
            elif row or pick.remaining_s >= self.cost[16]:
                bases.append((pick, level))
            if len(bases) >= 4 and len(upgrades) >= 2:
                break
        # Start with nearby continuity. Thereafter allow upgrades to make
        # progress while coarse tiles farther away are still missing.
        def priority(task):
            p, _ = task
            age = max(0., now-self.age.get(p.key, now))
            return p.score - min(200., age*5)
        bases.sort(key=priority)
        upgrades.sort(key=priority)
        if count >= 4 and (self.successes % 3 == 1 or not bases):
            return upgrades[:1] + bases[:3] + upgrades[1:3]
        return bases[:3] + upgrades[:2]

    def failure(self, key, level, error, now=None):
        if now is None:
            now = time.monotonic()
        tag = key, level
        attempts = self.retries.pop(tag, (0, 0))[1]
        if error == "Deferred":
            pause = .5
        elif error in ("Retry", "OSError", "Full", "terrain"):
            pause = (2, 10, 60, 900)[min(attempts, 3)]
            attempts += 1
        else:
            pause = 900
        self.retries[tag] = now+pause, attempts
        while len(self.retries) > 4096:
            self.retries.popitem(last=False)

    def complete(self, outcome):
        row = outcome.row
        self.ready[row.key] = row
        self.validated.add(row.key)
        self.retries.pop((row.key, row.level), None)
        self.successes += 1
        if not outcome.reused and outcome.duration < 30:
            self.cost[row.level] = .75*self.cost[row.level] + .25*outcome.duration

    def rows(self, graphics, active, records):
        """Preserve displayed coverage, then add eligible replacements by priority."""
        remaining = max(0, graphics*MiB)
        cap = self.options.max_cells
        # Reserve overlap for a successor when possible.
        remaining -= min(52 * MiB, remaining//5)
        candidates = []
        for key in list(self.ready):
            row = self.ready[key]
            if (row.asset not in records or not records[row.asset].valid or not self.within(row)):
                continue
            if key not in self.validated and active.get(key) != row.asset:
                continue
            pick = self.picks.get(key)
            if pick is not None:
                rank = pick.score
            elif key in active:
                rank = self.options.far_m + distance(
                    self.view.lat, self.view.lon, row.lat, row.lon)
            else:
                continue
            candidates.append((rank, key, row))
        result = {}
        for _, key, row in sorted(candidates):
            if len(result) >= cap:
                self.no_room.add((key, row.level))
                continue
            if row.weight > remaining:
                self.no_room.add((key, row.level))
                old = records.get(active.get(key))
                if not old or not old.valid or old.row.weight > remaining:
                    continue
                row = old.row
            result[key] = row
            remaining -= row.weight
        return result
