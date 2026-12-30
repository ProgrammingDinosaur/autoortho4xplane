"""Schedule useful coarse coverage before expensive near upgrades."""
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from functools import lru_cache
from heapq import nsmallest
import math
from operator import itemgetter
import os
import time

from . import detail
from .geo import DEG, STEP, Cell, above, below, distance, level_of, wrap
from .options import AUTO_GRAPHICS_MB, MiB
from .planner import DETAIL_BYTES, HORIZON, MERGED_TEXTURE, Pick, Planner, horizon, merge, merge_scale, wall_view
from .protocol import MAX_ACTIVE
from .zone import GROW
from .rocktree import Refinement
from .visibility import same_view

# Models leave memory past this multiple of the far distance, two areas
# behind the last one that the horizon asks for. wire.GRANT carries it.
KEEP_FAR = 2.1
# One second of paced texture uploads. Past this, a newly found hole gets
# its small saved model first and its detailed one afterwards.
UPLOAD_QUEUE = 4*MiB
# Fill the view up to this missing share before downloading further detail.
# The nearest building may start a little earlier.
FILLED = .05
MOSTLY_FILLED = .12
MERGING = os.getenv("AO_PHOTO_MERGE") != "0"  # For comparisons only.
# Shares of the graphics budget: quarters, and close models past their
# ordinary reach. The rest is for the land and for exchanges. Quarters also
# get what the others leave, up to MOST_FILLED of everything.
QUARTERS, OUTER, MOST_FILLED = .58, .28, .85
# On a small or crowded card not all of that fits. The coarse land comes first,
# then close models take this part of the rest and their quarters the other.
# LEAST is for the nearest buildings in any case. The view ends earlier then.
CLOSE, USABLE, LEAST = .5, .95, .25
LAND_BYTES = 3 << 19  # Of a coarse model, until there are some to measure.
CLOSEST = .25
MOST_MODELS = MAX_ACTIVE-60  # Some wait to take the place of others.
OVERLAP = 52*MiB  # For models that wait to take the place of others.
# Session files, including text geometry. The sizes of actual files
# replace these estimates once the worker has written them.
BASE_FILE, SHARP_FILE = MiB//2, 8*MiB
FAMILY = 4*SHARP_FILE
PLAN_SHARE = .80  # Ten percentage points before the store starts trimming.
# Recovery of a stranded set of quarters after its split was abandoned.
# Ordinary exchanges never time out.
SHEET_WAIT, UNDERFOOT = 6., 1200.
FAR_WAIT = 30.  # In the distance a gap is worse than a coarse area.
# The reach of close models changes in steps of this part of the ordinary one.
# It grows with nothing left to do and shrinks with more than so many left.
STRIDE, NEXT, BEHIND = .25, 24, 96
# With all of that done, levels 19 and 20 go up to so many times further, until
# quarters take this part of their share. That is less than detail.HOLD_BUDGET,
# so nothing of it has to go again when there is new land to load.
MOST_SPARE, IDLE = 3., .75
# An answer about what comes next holds for this many seconds. The session asks
# again after each model, forty times a second, and each took milliseconds.
AGAIN_S = .1
ROOMY = 2000  # Areas, at most, that more graphics memory than usual can bring.
# Buildings count as if a lens of this strength looked at them. Their coarse
# shapes show from much further away than their texture does.
LENS = 4.


@dataclass(slots=True)
class DetailState:
    """Compact summaries survive eviction of the much larger decoded meshes."""
    asset: bytes
    detail: Refinement
    samples: object
    applied: tuple
    deep: tuple
    seen: dict = field(default_factory=dict)
    candidate: tuple = ()
    since: float = 0.
    next_try: float = 0.
    cold: bool = False
    recovered: bool = False
    projection: tuple = ()
    sight: object = None
    settled: object = None
    leaves: tuple = ()
    fine_level: int = 20
    fine: tuple = ()
    projected_level: int = 20
    holding: bool = False
    rendered: object = None
    adjacent: tuple = ()
    advanced: bool = False

    def interrupted(self, now):
        # This target was never evaluated in a stable view. Count the
        # interrupted visit against the same three attempts per two minutes
        # and allow one more only after settling. Do not clear other targets.
        key = "interrupted", self.candidate
        if self.candidate in self.seen and key not in self.seen:
            self.seen[key] = self.seen.pop(self.candidate)
            self.candidate = ()
            self.next_try = max(self.next_try, now+1.)

    def eligible(self, signature, now, *, idle=False):
        """idle: no other visible upgrade is waiting for the connection.

        A pass that succeeded may then go one level deeper once the target
        settles. A refused or interrupted pass always keeps its full pause.
        """
        if self.candidate != signature:
            self.candidate, self.since = signature, now
        self.seen = {s: t for s, t in self.seen.items() if now-t < 120}
        return ((now >= self.next_try or (idle and self.advanced)) and now-self.since >= .6 and
                signature not in self.seen and len(self.seen) < 3)


def room_for(options, graphics):
    """How many areas this much graphics memory has room for, in MiB. In steps, as each change needs a new plan."""
    return int(4*options.max_cells*graphics/AUTO_GRAPHICS_MB)//100*100


@lru_cache(maxsize=1024)
def _land(area):
    """All ordinary keys under a merged model, including those outside the plan."""
    cell = Cell.of(area)
    n = cell.span
    return tuple((cell.row*n+i) << 16 | cell.col*n+j for i in range(n) for j in range(n))


class Demand:
    def __init__(self, synthetic):
        self.synthetic = synthetic
        self.planner = self._planner()
        self.picks = {}
        self.ready = {}
        self.validated = set()
        self.retries = OrderedDict()
        self.coarse_samples = OrderedDict()
        self.wall_views = {}
        self.pending_detail = OrderedDict()
        self.detail_history = OrderedDict()
        self.alternates = OrderedDict()
        self.no_room = set()
        self.age = {}
        self.empty, self.coverage_epoch = set(), None
        self.known_empty = 0
        self.local = ()     # Saved models, by key and level.
        self.parts = {}     # Ordinary picks that a merged one stands for.
        self.wanted = {}    # Picks inside a merged area, by its key.
        self.split = detail.Plan()
        self.coming = 0., 0.  # Metres in which land is about to get close models or quarters.
        self.dull = set()     # Quarters without a sharper source.
        self.void = set()     # Quarters with nothing to show.
        self.bare = set()     # Areas whose coarse model is nothing but terrain.
        self.crowded = set()  # Areas whose quarters did not fit.
        self.fitted = set()   # Areas whose close model gave its ground fit.
        self.blocked = set()  # Areas that cannot have a close model as a whole, only quarters.
        self._coverage_inputs = self._land_inputs = self._quarter_inputs = None
        self.under = frozenset()  # Ordinary cells shown by their quarters.
        self.torn = frozenset()   # Those with a quarter missing that nothing else asks for.
        self.held = {}  # Merged areas with some of their parts: when the last one came, how many lack.
        self.ordinary = 0         # Models offered to X-Plane, without quarters.
        self.full = False         # As many of them as there may be.
        self.edge = float("inf")  # Priority of the last model that fits, once full.
        self.graphics = 0
        self.room = 0.  # Bytes of that for quarters.
        self.closer = 1.  # Part of the usual distance from which land shares its models.
        self.pressed = False  # Not everything fitted into the last catalog.
        self.ample = True     # Keep open quarters through a zoom while there is room.
        self.tight = False  # More is on display than fits. Coarser models have to take over.
        self.limited = False  # The session files are approaching their limit.
        self.releasing = {}  # Whole areas to exchange for smaller files
        self.saved = 0  # Places saved by joins on display.
        self.files = {}  # On-disk bytes by displayed key.
        self.targets = {}  # Paid ordinary areas and first quarters.
        self.deeper = set()  # Paid groups below the first quarters.
        self.passed = {}  # Distance when that area gave back space.
        self.folder = self.pinned = 0
        self.visible = 1.   # Projected share that can show any model.
        self.regroup = False
        self.plan_after = 0.  # New models alone ask for no other plan before this time.
        self.matched = 1800.  # Metres at which a coarse model is as sharp as the screen.
        self.answers = {}  # The last ones to what comes next, and what they were for.
        self.reach, self.reach_at = 1., 0.  # Of the close models, in ordinary reaches.
        self.limits = GROW, 1.  # Of that reach and the draw distance, by the governor.
        self.spare = 1.  # Levels 19 and 20 go so many times further with nothing else to do.
        self.cost = {16: 1., 18: 8., 19: 4.}
        self.successes = 0
        self.options = self.view = None

    def _planner(self):
        return Planner(MERGING and not self.synthetic, detail.SPLITTING and MERGING and not self.synthetic)

    @property
    def zone(self):
        """Priorities count from the aircraft instead of the camera."""
        return self.planner.zone

    def invalidate(self):
        self.planner = self._planner()
        self.reach = self.spare = 1.
        self.ordinary, self.full, self.edge = 0, False, float("inf")
        self.picks.clear()
        self.validated.clear()
        self.retries.clear()
        self.coarse_samples.clear()
        self.wall_views.clear()
        self.pending_detail.clear()
        self.detail_history.clear()
        self.alternates.clear()
        self.no_room.clear()
        self.releasing.clear()
        self.passed.clear()
        self.targets.clear()
        self.deeper.clear()
        self.saved = 0
        self.limited = False
        self.ample = True
        self.age.clear()
        self.empty.clear()
        self.parts, self.wanted = {}, {}
        self.held.clear()
        self.split = detail.Plan()
        self.answers.clear()
        for keys in (self.dull, self.void, self.bare, self.crowded, self.fitted, self.blocked):
            keys.clear()

    @property
    def splitting(self):
        return detail.SPLITTING and not self.synthetic

    def workspace(self, rows, records, needed, limit):
        """Keep the sizes of the actual pinned files, including joined copies."""
        # OBJ text, textures, and both sides of a handoff need more room
        # than a card full of models. Start budgeting before the first burst.
        limited = bool(self.zone and limit and (limit < 3*max(4096, self.graphics)*MiB
                       or needed >= limit*(.70 if self.limited else PLAN_SHARE)))
        if self.limited != limited:
            self.regroup = True
            self.answers.clear()
        self.limited = limited
        if not limited:
            self.releasing.clear()
            self.passed.clear()
            return
        self.folder, self.pinned = limit, needed
        self.files = {key: r.size for key, row in rows.items()
                      if row.level >= 18 and (r := records.get(row.asset))}
        if needed > PLAN_SHARE*limit and not self.releasing:
            # A larger than estimated file can bring the plan over budget.
            # Do not wait for another camera movement to correct it.
            self.regroup = True
            self._fund((p for p in self.picks.values() if not p.key >> 32), rows)
        else:
            self.releasing = {k: level for k, level in self.releasing.items()
                              if k not in rows or rows[k].level > level}

    def _fund(self, picks, rows):
        """Budget land and complete families before ordering any of their files.

        A paid area keeps its place through a turn. Only a much closer
        prospect can displace it, and only after it leaves the picture.
        Empty places at the edge of the plan never start speculative work.
        """
        wanted = {p.key: p for p in picks}
        used, depth, opened = {}, {}, set()
        for key, r in rows.items():
            if r.level >= 18:
                home = key & 0xffffffff
                used[home] = used.get(home, 0)+self.files.get(key, 0)
                depth[home] = 19 if key >> 40 else depth.get(home, 18)
                if key >> 40:
                    opened.update(above(key)[:key >> 40])

        # The charge already includes the singles, the parts and the
        # joins. Leave ten percent before trim for estimates and swaps.
        land = sum(p.key not in rows and p.key not in used and p.key not in self.empty
                   for p in wanted.values()) * BASE_FILE
        # Already started exchanges own the rest of their family too.
        pending = sum(max(0, FAMILY-sum(self.files.get(k, 0) for k in below(key)))
                      for key in opened if key in rows)
        room = PLAN_SHARE*self.folder-self.pinned-land-pending
        self.passed = {k: gap for k, gap in self.passed.items() if k in wanted or k in used}
        seen = self.zone.sector(self.view)
        old = []
        now = time.monotonic()
        for key in used:
            gap = self._near(key)
            if (gap >= 3000 and used[key] > BASE_FILE and not seen(Cell.of(key))
                    and not self._parked(key, 16, now)):
                old.append((gap, key))
        old.sort()
        releasing = {}

        def give():
            nonlocal room
            gap, key = old.pop()
            releasing[key] = 16
            self.passed[key] = gap
            room += used[key]-BASE_FILE
            return key

        available = room
        while room < 0 and old:
            give()

        # Reserve a full set of four sharp files even while only the
        # parent exists. Typical city files on disk are about 8 MiB.
        targets = {k: level for k, level in depth.items() if k not in releasing}
        close = []
        for p in wanted.values():
            if p.level != 18 or p.key in releasing or p.key in self.empty:
                continue
            distance = p.distance/p.magnification
            if distance > (5200 if p.seen else 3700):
                continue
            if p.distance*2 > self.passed.get(p.key, math.inf) and room < .15*self.folder:
                continue
            close.append((distance*(1. if p.seen else 1.8), p.key))
        close.sort()
        # A single L18 across the approach matters before another four
        # quarters. Otherwise paying for L19 that has yet to arrive can
        # leave a wedge of coarse ground right in front of the aircraft.
        for rank, key in close:
            if key in targets:
                continue
            if available < SHARP_FILE:
                while room < SHARP_FILE and old and old[-1][0] > max(4500., 1.5*rank):
                    targets.pop(give(), None)
                break
            targets[key] = 18
            available -= SHARP_FILE
            room -= SHARP_FILE
        quarters = self.splitting and self.options.max_level >= 19
        for rank, key in close:
            if not quarters or rank > 4200:
                break
            if targets.get(key) != 18:
                continue
            cost = max(0, FAMILY-used.get(key, SHARP_FILE))
            # Do not trade the far side of a circuit for its other side
            # every lap. A new district must be well inside the old one.
            while room < cost and old and old[-1][0] > max(6500., 3*rank) and rank < 3000:
                targets.pop(give(), None)
            # A release pays for its successor only once it has happened.
            if available < cost:
                break
            targets[key] = 19
            available -= cost
            room -= cost

        self.targets = targets
        self.releasing = releasing
        # Keep L19 coverage for this neighbourhood and the next before
        # spending any surplus on the outer ring of close models.
        surface = math.prod(Cell.at(self.view.lat, self.view.lon).size)
        districts = 2*math.pi*detail.FAR[0]**2/surface*FAMILY if quarters else 0
        self.deeper = {k for k in opened if k >> 40 and k & 0xffffffff not in releasing}
        if self.options.max_level >= 20 and available >= FAMILY:
            extra = max(.10*self.folder, PLAN_SHARE*self.folder-districts)
            extra -= sum(size for k, size in self.files.items() if k >> 40 >= 2)
            places = int(min(available, extra)//FAMILY)
            if places > 0:
                near = {key for rank, key in close if rank < detail.FAR[1]}
                more = self._deepen(rows, opened, wanted, near, seen, places)
                self.deeper.update(more)
                available -= FAMILY*len(more)
        if available > districts+SHARP_FILE:
            for p in wanted.values():  # Already in the planner's order.
                if (p.level == 18 and p.key not in targets and p.key not in releasing
                        and p.key not in self.empty and p.key not in self.passed):
                    targets[p.key] = 18
                    available -= SHARP_FILE
                    if available < districts+SHARP_FILE:
                        break
        for key, p in wanted.items():
            if p.level == 18 and key not in targets:
                wanted[key] = replace(p, level=16, texture=512)
        for key, level in releasing.items():
            cell = Cell.of(key)
            gap = self._near(key)
            wanted[key] = Pick(cell, key, level, 512, gap, gap, math.inf,
                               seen=False, zone=self.zone.around(cell))
        return list(wanted.values())

    def _deepen(self, rows, opened, wanted, near, seen, places):
        """Each deeper split spends one more family, even through a zoom."""
        candidates = []
        for k in rows:
            n = k >> 40
            home = k & 0xffffffff
            if (0 < n < self.options.max_level-18 and home in near
                    and k not in opened and k not in self.dull and self.sharp(k)):
                gap = self._near(k)/wanted[home].magnification
                if gap < detail.FAR[n]:
                    candidates.append((gap*(1 << n)*(1 if seen(Cell.of(k)) else 1.8), k))
        return [k for _, k in nsmallest(places, candidates)]

    def _detail(self):
        """Bytes left for close models and quarters with a coarse model on all other land."""
        if not self.graphics:
            return 0.
        there = [row.weight for key, row in self.ready.items() if row.level < 18]
        count = sum(pick.level < 18 and pick.key not in self.empty for pick in self.picks.values())
        land = count*(sum(there)/len(there) if there else LAND_BYTES)
        usable = self.graphics*MiB
        usable = USABLE*(usable-min(OVERLAP, usable/5))
        # Coarser land in the distance is better than none.
        most = (1-LEAST)*usable
        if land > most:
            closer = max(CLOSEST, self.closer*max(.8, math.sqrt(most/land)))
        elif self.closer < 1 and land < .6*most:
            closer = min(1., self.closer*1.1)
        else:
            closer = self.closer
        if closer != self.closer:
            self.closer, self.regroup = closer, True  # One step per plan, until it fits.
        return max(LEAST*usable, usable-land)

    @property
    def model_limit(self):
        return MOST_MODELS+self.saved

    def _keep_open(self, picks, quarters, max_level):
        """Keep displayed detail through a change of lens when memory permits.

        split() budgets new work at its estimated final size. Keep that order
        for the builders, but use the real model sizes for exchanges. A cache
        hit on the old parent would otherwise replace the whole sharp area on
        a change of lens, even with ample space on the card.
        """
        plan = self.split
        omitted = {}
        for key in quarters:
            if (key in self.validated and key not in plan.parts and key not in plan.children
                    and 18+(key >> 40) <= max_level):
                omitted.setdefault(key & 0xffffffff, []).append(key)
        if not omitted:
            return
        done = self._complete(self.ready)
        homes = [p for p in picks if p.key in omitted and p.key not in self.ready
                 and p.key not in self.crowded and p.key not in self.releasing and done(p.key)
                 and (len(self.ready) < self.model_limit or p.distance < 3000 or p.seen)]
        for home in homes:
            for key in omitted[home.key]:
                # Restore the original path through any deeper levels. A
                # retained leaf has no outstanding request for more detail.
                path = above(key)[:key >> 40]
                if any(area in self.crowded or area in self.ready for area in path):
                    continue
                for area in path:
                    if area in plan.children:
                        break
                    plan.children[area] = below(area)
                    plan.parts.pop(area, None)
                    plan.sharp.discard(area)
                plan.parts[key] = home.keep
                plan.bytes += quarters[key].weight
                if self.sharp(key):
                    plan.sharp.add(key)

    def _gaps(self):
        """An empty quarter completes a split only where the parent was empty too."""
        for key in self.void:
            area = above(key)[0]
            row = self.ready.get(area)
            if row and row.level >= 18 and row.quarters & (1 << (key >> 32 & 3)):
                yield area

    def _split(self, view, options, picks):
        """Wanted quarters as picks. Their area keeps its own pick."""
        quarters = {key: row for key, row in self.ready.items() if key >> 32 >= 256}
        sharp = {key for key, row in self.ready.items() if key in self.validated
                 and (row.level == (18+(key >> 40) if key in quarters else 18) or key in self.blocked)}
        # A plain quarter that is about to sharpen needs its final size.
        sizes = {key: row.weight for key, row in quarters.items() if key in sharp}
        graphics = self.graphics*MiB
        others = sum(row.weight for key, row in self.ready.items() if key not in quarters)
        if self.zone:
            close = sum(row.weight for key, row in self.ready.items() if key not in quarters and row.level >= 18)
            left = self._detail()
            self.room = min(max(QUARTERS*graphics, MOST_FILLED*graphics-others),
                            max(0, left-min(close, CLOSE*left if graphics else math.inf)))
        else:
            self.room = .7*graphics
        crowded = self.crowded.union(self._gaps())
        if self.limited:
            crowded = crowded | self.releasing.keys()
            crowded.update(p.key for p in picks if not p.key >> 32 and self.targets.get(p.key, 16) < 19)
            crowded.update(k for k in quarters if k not in self.deeper)
        self.split = detail.split(view, picks, options, quarters, sharp, self.dull, crowded, sizes,
                                  self.room, self.planner.speed, self.zone,
                                  self.limits[0], self.limits[0] >= GROW, self.spare,
                                  sum(sizes.values())/len(sizes) if len(sizes) >= 16 else detail.SHARP_BYTES)
        if self.zone and graphics and quarters:
            # The plugin counts old instances, joined models and warming
            # replacements. The worker also knows about finished arrivals.
            # Leave the ordinary plan in charge as the card fills, with
            # a gap so a handoff cannot keep toggling this decision.
            occupied = max(getattr(view, "used_mb", 0)*MiB, others+sum(r.weight for r in quarters.values()))
            self.ample = occupied < graphics*(.85 if self.ample else .80)
            if (self.ample and not self.tight and self.limits[0] >= GROW
                    and options.max_level >= 19):
                self._keep_open(picks, quarters, options.max_level)
        ranks = {pick.key: pick.score for pick in picks}
        places = {pick.key: pick.zone for pick in picks}
        result = []
        for key, rank in self.split.parts.items():
            cell = Cell.of(key)
            better = key in self.split.sharp
            # Next to its area in the budget and in the load order.
            result.append(Pick(cell, key, cell.sharpest if better else cell.base, 2048 if better else 1024,
                               rank, ranks[key & 0xffffffff], float("inf"), zone=places[key & 0xffffffff]))
        return result

    def _landscape(self):
        """Land and projected shares in plan order. Picks are immutable.

        Ranking, look-ahead and hole checks all revisit this plan while
        models arrive. Recheck availability and coverage on each pass.
        """
        picks = tuple(self.picks.values())
        inputs = self.planner.merging, picks
        if inputs != self._land_inputs:
            land = tuple(p for p in picks if p.cell.level <= 16)
            projected = tuple((p, p.share) for p in picks if p.share)
            if self.planner.merging and not projected:
                projected = tuple((p, .04/(1+p.distance/500)**2) for p in land if p.seen)
            self._land_plan = land, projected
            self._land_inputs = inputs
        return self._land_plan

    def _refresh(self):
        # Look-ahead and rank ask the same coverage question. Only keys
        # matter in ready. A changed void or split can close a hole too.
        inputs = tuple(self.ready), self.void.copy(), self.split.children.copy()
        if inputs == self._coverage_inputs:
            return
        self._coverage_inputs = inputs
        self.under = frozenset(key & 0xffffffff for key in self.ready if key >> 32 >= 256)
        done = self._complete(self.ready)
        self.torn = frozenset(key for key in self.under
                              if key not in self.ready and key not in self.split.children and not done(key))

    def _complete(self, keys):
        """A test whether these models cover an area, with one or with all its quarters."""
        opened = None  # Only a few areas ever need it.
        children = self.split.children

        def done(key):
            nonlocal opened
            if key in keys or key in self.void:
                return True
            if key not in children:
                if opened is None:
                    opened = {area for key in keys if key >> 32 >= 256 for area in above(key)[:key >> 40]}
                if key not in opened:
                    return False
            return all(map(done, children.get(key) or below(key)))
        return done

    def _again(self, question, now, *more):
        """What an answer depends on, and the last one if that is the same and it is fresh.

        A new model only leaves the answer. What it makes possible comes a moment later.
        """
        state = (id(self.picks), id(self.split), id(self.ready), *map(len, (
            self.retries, self.no_room, self.held, self.split.sharp)), *more)
        before, at, answer = self.answers.get(question, (None, 0., None))
        return state, answer if state == before and 0 <= now-at < AGAIN_S else None

    def _done(self, key, level):
        row = self.ready.get(key)
        return bool(row and row.level >= level and key in self.validated)

    def _usable(self, key):
        return key in self.void or (key in self.ready and key in self.validated)

    def _quarter_candidates(self):
        # Terrain look-ahead and dispatch use the same priority order. Keep
        # placement, retry times and disk availability out of this part.
        inputs = (tuple(self.picks.values()), tuple(self.split.children.items()), self.split.sharp,
                  self.fitted, self.dull, self.void, self.validated, self.ready)
        if inputs == self._quarter_inputs:
            return self._candidates
        choices = []
        for area, quarters in self.split.children.items():
            if area & 0xffffffff not in self.fitted:
                continue
            missing, upgrades = [], []
            for key in quarters:
                if key not in self.picks:
                    continue
                if not self._usable(key) and key not in self.split.children:
                    missing.append(self.picks[key])
                elif (key in self.split.sharp and key not in self.dull and not self.sharp(key)):
                    upgrades.append(self.picks[key])
            if missing:
                # The best quarter may already be split further itself.
                started = any(k in self.split.children or self.sharp(k) for k in quarters)
                # Nothing shows before the last one. The session orders by this
                # distance too, so all of them get that of the best one.
                rank = 0. if started else min(p.distance for p in missing)
                choices.extend((rank, i, p, area, False) for i, p in enumerate(missing))
                continue
            choices.extend((p.distance, 0, p, area, True) for p in upgrades)
        self._candidates = sorted(choices, key=itemgetter(0, 1))
        self._quarter_inputs = inputs[:2] + tuple(value.copy() for value in inputs[2:])
        return self._candidates

    def quarters(self, now, count=4, local=None, *, display=None):
        """The next quarters to build, most useful first.

        Four quarters take over together, each at once in the detail it is
        meant to have. A plain one first and a sharp one seconds later were two
        models for one, while the area itself still covered the ground.

        Pass the plugin snapshot when starting a conversion. The network
        look-ahead omits it so the next level can travel during warm-up.
        """
        if local is None:
            state, answer = self._again(("quarters", count, display is None), now, id(display))
            if answer is not None:
                return [pick for pick in answer if not self._done(pick.key, pick.level)]

        def unplaced(key):
            # Waiting children are already owned by X-Plane. Replacing one
            # now restarts the wait for *all* its siblings. A failed asset,
            # unlike a warming one, cannot be relied on for that exchange.
            if display is None or key not in self.validated:
                return False
            row = self.ready.get(key)
            return (row is not None and not display.displayed(key, row.asset)
                    and display.failed.get(key) != row.asset)

        result = []
        for rank, _, pick, area, upgrade in self._quarter_candidates():
            if area >> 32 >= 256 and unplaced(area) or upgrade and unplaced(pick.key):
                continue
            tag = pick.key, pick.level
            retry = self.retries.get(tag)
            if pick.level > pick.cell.base:
                if pick.key in self.dull:
                    continue  # The split plan predates a failed conversion.
                if retry and retry[1] and retry[0] > now and not self._usable(pick.key):
                    # Finish the exchange with the parent's detail while the upgrade waits.
                    pick = replace(pick, level=pick.cell.base, texture=1024)
                    tag = pick.key, pick.level
                    retry = self.retries.get(tag)
            if (tag in self.no_room or (retry and retry[0] > now)
                    or (local is not None and tag not in local)):
                continue
            result.append(pick if pick.distance == rank else replace(pick, distance=rank))
            if len(result) == count:
                break
        if local is None:
            self.answers["quarters", count, display is None] = state, now, result
        return result

    def sharp(self, key):
        row = self.ready.get(key)
        return bool(row and key in self.validated and row.level == 18+(key >> 40))

    def update(self, view, options, now):
        # The memory decides how many areas there can be. Most are coarse and take a third of a MiB.
        options = replace(options, max_cells=max(options.max_cells, min(ROOMY, room_for(options, self.graphics))))
        grow, far = self.limits
        if far < 1:
            options = replace(options, far_m=max(options.near_m, int(options.far_m*far)))
        self.view, self.options = view, options
        extra = ()
        if self.planner.zoned:
            self.matched = STEP*DEG*merge_scale(view, True)[1]/MERGED_TEXTURE
            self._expand(now)
            extra = self.reach, self._kept
        if (not self.planner.update(view, options, now, self.ready, self.synthetic, OUTER*self.graphics*MiB, *extra)
                and not (self.regroup and now >= self.plan_after)):
            return False
        start = time.perf_counter()
        # Do not retry discarded, verified objects on every idle worker poll
        # or every periodic safety replan. A real change can free a slot.
        if self.planner.footprint_changed:
            self.no_room.clear()
            self.crowded.clear()
        self.regroup = False
        picks, self.parts, self.wanted = self.planner.picks, {}, {}
        if MERGING and not self.synthetic:
            picks, self.parts = merge(view, picks, self.ready, self.local,
                                      lambda key, level: self._parked(key, level, now),
                                      bool(self.zone) and self.ordinary > 1.2*options.max_cells,
                                      self.closer, self.planner.whole)
            picks = (*picks, *horizon(view, options, picks, self.ready, self.zone))
            if self.zone:
                picks = sorted(picks, key=lambda pick: pick.score)
            for pick in picks:
                for key in above(pick.key):
                    self.wanted.setdefault(key, []).append(pick)
        if self.limited:
            picks = self._fund(picks, self.ready)
        if self.splitting:
            picks = (*picks, *self._split(view, options, picks))
        self.picks = {pick.key: pick for pick in picks}
        self.answers.clear()
        self._approach()
        self.age = {key: self.age.get(key, now) for key in self.picks}
        self.empty.intersection_update(self.picks)
        # In a large city a new model every few hundredths of a second would
        # ask for a new plan each time. It can wait for a few of them.
        took = time.perf_counter()-start
        self.plan_after = now+min(.4, 20*took) if took > .004 else 0.
        return True

    def _kept(self):
        """Areas that keep their close model past its limit, and the memory for all close ones."""
        # Under a limit, models past it go. Otherwise they stay as long as they fit.
        there = () if self.limits[0] < GROW else {key & 0xffffffff for key, row in self.ready.items()
                                                  if key >> 32 >= 256 or row and row.level >= 18}
        # The planner counts in estimated sizes. Cities differ from them by half.
        known = [(self.ready[key].weight, DETAIL_BYTES[pick.texture]) for key, pick in self.picks.items()
                 if pick.level == 18 and not key >> 32 and key in self.ready and self.ready[key].level >= 18]
        real, guess = map(sum, zip(*known)) if len(known) >= 8 else (1, 1)
        return there, CLOSE*self._detail()*guess/real if self.graphics else math.inf

    def _expand(self, now):
        """Close models go further out once those further in are there.

        The next ring counts as much as a sharper quarter at a quarter of its
        distance. Whatever is there already stays, also when new land comes in.
        """
        grow = self.limits[0]
        self.reach = min(grow, self.reach)
        if now-self.reach_at < .5 or not self.picks:
            return
        self.reach_at = now
        left = self.close_due(now)
        if left <= NEXT:
            self.reach = min(grow, self.reach+STRIDE)
        elif left > BEHIND:
            self.reach = max(1., self.reach-STRIDE)
        spare = self.spare
        if left > BEHIND or self.reach < GROW:
            spare = 1.  # What is there already stays as long as it fits.
        elif left <= NEXT and self.split.bytes < IDLE*self.room and not self.quarters(now, 1):
            spare = min(MOST_SPARE, spare+.1)
        if spare != self.spare:
            self.spare, self.regroup = spare, True

    def close_due(self, now):
        """Ordinary close models still due inside this ring. Quarters have their own order."""
        if self.options is None or not self.planner.zoned:
            return 0
        limit = self.options.near_m*self.reach
        return sum(1 for p in self.picks.values()
                   if p.level == 18 and not p.key >> 32 and p.keep <= limit and self._due(p, now))

    def _due(self, pick, now):
        """A close model that is wanted, can be had and is not there."""
        key, tag = pick.key, (pick.key, 18)
        row = self.ready.get(key)
        if ((row and row.level >= 18) or key in self.under or key in self.empty or tag in self.no_room
                or pick.keep >= self.edge or self.retries.get(tag, (0.,))[0] > now
                or (key in self.fitted and key in self.split.children)):
            return False
        if row:
            return (not pick.defer_detail or tag in self.local) and pick.remaining_s >= self.cost[18]*1.25
        # A failed base holds back its own upgrade, never the next ring.
        # An empty coarse cut can still have buildings at level 18.
        base = key, pick.cell.level
        return pick.remaining_s >= self.cost[16] and (
            key in self.bare or (base not in self.no_room and self.retries.get(base, (0.,))[0] <= now))

    def _parked(self, key, level, now):
        """No mesh, no room or a failure that will not be tried again soon."""
        if key in self.bare:
            # The parts of a merged area have no more to show, at many times the
            # traffic. An ordinary area may still get a close model.
            return not key >> 32 and key in self.picks and self.picks[key].level < 18
        retry = self.retries.get((key, level))
        return key in self.empty or (key, level) in self.no_room or bool(retry and retry[0]-now > 5.)

    def shown_otherwise(self, pick):
        """Another level already covers this ground, so it is not a hole."""
        if (pick.key in self.under and pick.key not in self.torn) or any(
                key in self.ready for key in above(pick.key)):
            return True
        parts = self.parts.get(pick.key)
        return bool(parts) and (sum(p.share for p in parts if p.key in self.ready) >= .75*pick.share
                                and any(p.key in self.ready for p in parts))

    def worth(self, pick, level, zoom=1.):
        """Metres that say what matters first. One scale for land and all detail.

        Each level counts as much as the next one at half the distance, and
        ground with nothing to show four times as much as the same model where
        something is there. Parts of an area that is about to change go a
        little earlier, since X-Plane can only show them together.
        """
        if pick.key >> 32 >= 256:
            return pick.distance
        rank = max(0., pick.score)
        if level >= 18:
            rank *= .0625 if pick.thin_town(self.ready) else .25*self._unseen(pick, LENS, 2)
        elif self.shown_otherwise(pick):
            rank *= .25*self._unseen(pick, 1 << 17-level, 1)
        else:
            rank *= .0625
        if self.held and any(area in self.held for area in above(pick.key)):
            rank *= .7
        return rank/(zoom if pick.seen and pick.magnification == 1 else 1.)

    def _unseen(self, pick, cells, levels):
        """How much later a better model comes that hardly shows on this screen.

        cells is the size of what is shown now. Its texture matches the screen
        at so many times the distance of one cell. Buildings get LENS.
        """
        gain = math.log2(max(1., self.matched*cells/max(1., pick.distance)))/levels
        return min(1., max(.08, gain))**-.5

    def direct(self, pick):
        """So close below a sheet that a small model would not last."""
        return (pick.level == 18 and pick.distance < self.matched and self.covered(pick.key)
                and not self._oversized(pick.key))

    def _oversized(self, key):
        """The close model of this area does not fit into one object. Its base and then quarters do."""
        retry = self.retries.get((key, 18))
        return bool(retry) and retry[-1] == "ValueError"

    def covered(self, key):
        """An area on display contains this one, or its quarters are."""
        return key in self.under or any(area in self.ready for area in above(key))

    def nearby_detail(self):
        # Only a bounded set of currently near cells can outlive the
        # normal eviction order. A distant cell moving closer can enter it.
        if not self.options or self.options.max_level < 19:
            return frozenset()
        cells = []
        for pick in self.picks.values():
            if pick.level == 18 and (pick.distance <= 750 or (pick.share and pick.distance <= 1800)):
                cells.append(pick.cell)
                if len(cells) == 8:
                    break
        return frozenset(cells)

    def settled(self, key, row):
        """Whether nothing better is meant to take the place of this model soon."""
        if key not in self.validated or key in self.split.children or key in self.held:
            return False
        if key >> 32 >= 256:
            return (key in self.split.parts and (key not in self.split.sharp or self.sharp(key)
                                                 or self._parked(key, 18+(key >> 40), time.monotonic())))
        pick = self.picks.get(key)
        if not pick:
            return False
        if row.level >= 18:
            return pick.keep >= self.coming[1]
        return (pick.level <= row.level and pick.keep >= self.coming[0]) or self._parked(key, 18, time.monotonic())

    def filled(self, area):
        """Whether each part of an area that can have a model has it. No part of it is out of range."""
        def there(key):
            return key in self.ready and key in self.validated

        if area in self.split.children:
            return all(self.filled(key) if key in self.split.children else there(key) or key in self.void
                       for key in self.split.children[area])
        if area not in self.wanted:
            return False
        return not self._missing_land(area, lambda k: there(k) or (
            k in self.split.children and self.filled(k)))

    def _missing_land(self, area, done):
        """A quadrant can be replaced by one L15, four cells or their quarters."""
        missing = []
        now = time.monotonic()
        for key in _land(area):
            block = above(key)[0]
            if block != area:
                if done(block) or block in self.picks and (block in self.empty or block in self.bare):
                    continue
            if done(key) or key in self.empty:
                continue
            # An empty coarse cut can still earn a close model. Wait for
            # that attempt too, except where there is no usable source.
            pick = self.picks.get(key)
            bare = key in self.bare
            if bare and pick and pick.level == 16:
                continue
            retry = self.retries.get((key, 18 if bare else 16))
            if retry and retry[0] > now:
                if retry[-1] in ("Protected", "Nothing") or not bare and retry[-1] == "Missing":
                    continue
                if bare and retry[-1] in ("Unavailable", "Missing") and retry[1] >= 4:
                    continue  # No base and the close model exhausted its retries.
                if bare and retry[-1] == "ValueError":
                    continue
            missing.append(key)
        return missing

    def _approach(self):
        """How far close models and quarters reach, with what the aircraft flies in some seconds."""
        ahead = 20.*max(0., self.view.speed) if self.view.flags & 8 else 0.
        near = [(pick.keep, key) for key, pick in self.picks.items() if pick.level >= 18 and not key >> 32]
        parts = [keep for keep, key in near if key in self.split.children]
        self.coming = tuple(max(far)+ahead if far and ahead >= 100 else 0. for far in ([k for k, _ in near], parts))
        if self.zone and self.edge == math.inf:
            # Both also grow as soon as there is nothing better to do.
            close, quarter = self.coming
            if self.reach < self.limits[0]:
                close = max(close, self.options.near_m*min(self.limits[0], self.reach+2*STRIDE))
            if parts and self.spare < MOST_SPARE:
                quarter = max(quarter, 1.15*max(parts))
            self.coming = close, quarter

    def within(self, row):
        keep = KEEP_FAR if self.limits[1] == 1 else 1.1
        return distance(row.lat, row.lon, self.view.lat, self.view.lon) <= keep*self.options.far_m

    def adopt(self, state, records):
        for key, asset in state.active.items():
            rec = records.get(asset)
            if (rec and rec.valid and rec.row.key == key and
                    bool(key & 0x80000000) == self.synthetic):
                self.ready.setdefault(key, rec.row)

    def walls(self, pick, row):
        """Reuse one small score per retained set of wall samples."""
        hint = self.coarse_samples.get(pick.key)
        if not hint or hint[0] != row.asset or self.planner.forecasting:
            return False, ()
        old = self.wall_views.get(pick.key)
        if not old or old[0] != row.asset or old[1] != pick or not same_view(old[2], self.view):
            value = wall_view(self.view, pick, hint[1])
            if value[0] and hint[2] and same_view(hint[2].view, self.view):
                value = False, ()
            old = row.asset, pick, self.view, value
            self.wall_views[pick.key] = old
        return old[3]

    def rank(self, now, graphics, used, constrained=False, far_fraction=1., cached_only=None,
             *, startup_detail=False, local=None, coverage=None, records=None, active=None, queued=0,
             started=()):
        """Inspect only the visible set. Keep the first few choices for terrain requests.

        queued is the texture data already offered but not yet on screen, and
        started holds the keys of the models that are being built.
        """
        free = max(0, graphics-used)*MiB
        bases, upgrades, unseen, giving = [], [], [], []
        available = cached_only if cached_only is not None else local
        count = len(self.ready)
        if self.synthetic or cached_only is not None or (coverage and now >= coverage.expires):
            coverage = None
        if coverage and self.coverage_epoch != coverage.epoch:
            self.coverage_epoch = coverage.epoch
            self.empty.clear()
        checks = 0
        # The session compares each of them with the quarters of closer areas.
        several = 12 if self.splitting else 2
        if self.zone and cached_only is None:
            state, answer = self._again("rank", now, graphics, constrained, startup_detail, id(available), len(active or ()),
                                        free >= 21*MiB, used >= graphics*.8, queued >= UPLOAD_QUEUE,
                                        self.tight, self.pressed)
            if answer is not None:
                return self._first(answer, started, several)
        self._refresh()
        for pick in self._landscape()[0]:
            key = pick.key
            if key in self.split.children and key in self.fitted:
                continue  # See quarters().
            if key in started:
                continue
            row = self.ready.get(key)
            if key in self.releasing:
                level = self.releasing[key]
                if ((not row or row.level > level) and (key, level) not in self.no_room
                        and (cached_only is None or (key, level) in cached_only)
                        and self.retries.get((key, level), (0.,))[0] <= now):
                    giving.append((-pick.distance, pick))
                continue
            if row and key in self.validated and row.level >= pick.level:
                # Give the memory of a close model back without a gap. The most distant ones first.
                if ((self.tight or self.pressed) and self.zone and row.level >= 18 > pick.level
                        and (key, 16) not in self.no_room
                        and self.retries.get((key, 16), (0.,))[0] <= now):
                    giving.append((-pick.keep, pick))
                continue
            base = not row or key not in self.validated
            coarse = pick.cell.level
            level = (row.level if row else coarse) if base else pick.level
            if (not row and self.zone and key not in self.under and free >= 21*MiB
                    and (self.direct(pick) or (key in self.bare and key not in self.empty and pick.level == 18
                                                 and not self._oversized(key)))
                    and (key, 18) not in self.no_room):
                level = 18
            elif not row and key in self.under:
                # Leaving a split area. Its close model was saved before the
                # quarters replaced it. The file may be gone by now. Then a
                # complete set of quarters serves as well up close. Anything
                # else needs a new model, or what is left here stays forever.
                saved = available and (key, 18) in available
                if not saved and key not in self.torn and (pick.level == 18 or not self.zone):
                    continue
                level = 18 if (saved and not self.tight) or pick.level == 18 else coarse
                if level == 18 and self.zone and free < 21*MiB:
                    level = coarse  # Four quarters hold more memory than this needs.
            if (key, level) in self.no_room:
                continue
            # The overlap reserve is for visible replacements. Under
            # pressure do not evict a displayed model to warm an unseen
            # return, even when a pan just cleared the rejection set.
            # Around the aircraft, land comes before the detail of other land.
            if (used >= graphics*.8 and active and not (self.zone and level < 18) and key not in active and not row
                    and not pick.share and key not in self.under and pick.distance > 750):
                continue
            if not row and pick.distance > max(self.options.near_m, self.options.far_m*HORIZON*far_fraction):
                continue
            if not row and pick.keep >= self.edge:
                continue  # It would be built only to be turned away again.
            retry = self.retries.get((key, level))
            if retry and retry[0] > now:
                continue
            # On a return, prefer a local detail revision over a temporary
            # coarse upload. The builder must validate it without a transfer.
            if (not row and level != 18 and pick.level == 18 and not constrained and available
                    and (key, 18) in available and (key, 18) not in self.no_room
                    and free >= 21*MiB and pick.remaining_s >= self.cost[18]*1.25):
                retry = self.retries.get((key, 18))
                if not retry or retry[0] <= now:
                    level = 18
                    # Uploads are paced. Behind a full second of them, the
                    # small model closes the hole at a sixteenth of the cost.
                    if queued >= UPLOAD_QUEUE and (key, 16) in available:
                        level = 16
            if cached_only is not None and (key, level) not in cached_only:
                continue
            # Keep room for one positioned successor. Count geometry and
            # textures, including the old revision, until the plugin releases it.
            if (not row or row.level != level) and free < (21 if level == 18 else 2)*MiB:
                continue
            # Avoid 225 main-thread terrain samples for a known hole.
            # Work through large uncached views in short passes. Never
            # exclude a resident asset, a return visit or an unknown tree.
            if coverage and not row and level == coarse and not (available and (key, level) in available):
                if key in self.empty:
                    continue
                if checks < 24:
                    checks += 1
                    if coverage.excludes(pick.cell):
                        self.empty.add(key)
                        self.known_empty += 1
                        continue
            if not base:
                if pick.defer_detail and (not available or (key, level) not in available):
                    continue
                # Do not replace a small model that is still waiting to appear.
                if (queued >= UPLOAD_QUEUE and active is not None and active.get(key) != row.asset
                        and available and (key, level) in available):
                    continue
                if pick.remaining_s < self.cost[18]*1.25:
                    continue
                if constrained and pick.distance > self.options.near_m*.5:
                    continue
                if constrained and pick.texture > 1024 and not (startup_detail and pick.distance <= 500):
                    pick = replace(pick, texture=1024)
                if (not self.zone and pick.distance <= 1200 and not (available and (key, level) in available)
                        and self.walls(pick, row)[0]):
                    if len(unseen) < 2:
                        unseen.append((pick, level))
                else:
                    upgrades.append((pick, level))
            elif row or pick.remaining_s >= self.cost[16]:
                bases.append((pick, level))
            if not self.zone and len(bases) >= 4 and len(upgrades) >= several:
                break
        if self.zone:
            land, close = [], []
            for i, task in enumerate(bases+upgrades):
                pick, level = task
                # A saved model costs no traffic.
                rank = self.worth(pick, level)*(.25 if available and (pick.key, level) in available else 1.)
                (close if level >= 18 else land).append((rank, i, task))
            # Some more than asked for. Those that start meanwhile leave the list.
            answer = (nsmallest(8, land), nsmallest(2*several, close),
                      nsmallest(2*several, giving, key=itemgetter(0)))
            if cached_only is None:
                self.answers["rank"] = state, now, answer
            return self._first(answer, started, several)
        # Start with nearby continuity. Thereafter allow upgrades to make
        # progress while coarse tiles farther away are still missing.
        def priority(task):
            p, level = task
            age = max(0., now-self.age.get(p.key, now))
            # A local return needs the same terrain grid as a cold transfer.
            # Spend probes on visible cached holes before checking a large
            # atlas in the turn buffer. Preserve the order inside each set.
            local_hit = available and (p.key, level) in available and p.share >= .001
            # Its ground already shows another level. Holes come first.
            exchange = 800. if p.key not in self.ready and self.shown_otherwise(p) else 0.
            # For steady views with a base in place, let the larger
            # projected street win close ties. Past four percent the
            # existing centre and distance order already prioritizes it.
            bonus = (min(320., p.share*8000) if level == 18 and p.key in self.validated
                     and not self.planner.forecasting else 0.)
            credit = 1200. if local_hit else 0.
            # Projected ground can be mostly empty after clipping. Scale
            # only the local-return bonus for a distant, sparse model.
            # Use the existing index, without touching the object on disk.
            # Never change eligibility, a close view or the warm upgrade path.
            if (local_hit and level == 18 and p.key not in self.validated
                    and p.distance > 900 and p.share < .02 and records):
                rec = records.get(available[p.key, level])
                if rec and rec.valid and rec.row:
                    density = min(1., rec.row.triangles/8192)
                    credit *= min(1., max(.25, p.share/.004 * density))
            return p.score + exchange - min(200., age*5) - credit - bonus
        bases.sort(key=priority)
        if not upgrades:
            upgrades = unseen
        upgrades.sort(key=priority)
        # A useful refinement in a settled view need not wait for several
        # uploads to the back of the camera. The probe loop can still stage
        # another base while this job runs. Keep moving-view fairness.
        visible_upgrade = (upgrades and upgrades[0][0].share >= .003 and
                           not self.planner.forecasting and
                           not any(p.share >= .001 and not self.shown_otherwise(p) for p, _ in bases))
        if count >= 4 and (visible_upgrade or self.successes % 3 == 1 or not bases):
            return upgrades[:1] + bases[:3] + upgrades[1:several+1]
        return bases[:3] + upgrades[:several]

    def _first(self, answer, started, several):
        """The next few tasks of rank() around the aircraft that have not started."""
        land, close, giving = answer

        def still(items, count):
            return [item for item in items if item[2][0].key not in started
                    and not self._done(item[2][0].key, item[2][1])][:count]
        tasks = sorted(still(land, 4)+still(close, several))
        return ([(pick, self.releasing.get(pick.key, 16)) for _, pick in giving if pick.key not in started][:several]
                + [task for *_, task in tasks])

    def upcoming(self, now, count, local=(), coverage=None):
        """The next cells with nothing on screen, in planner order.

        Without a zone, what the camera sees comes first, then the rest of the
        circle. Only used to order work that these cells need anyway: a terrain
        grid, or their single coarse packet in the free slot of a wave.
        """
        if self.zone:
            return self._upcoming(now, count, local, coverage)
        result, later, behind = [], [], []
        if coverage and (now >= coverage.expires or self.coverage_epoch != coverage.epoch):
            coverage = None
        checks = 0
        self._refresh()
        for pick in self.picks.values():
            key, level = pick.key, pick.cell.level
            if (key in self.ready or (key in self.under and (pick.level > 16 or not self.zone))
                    or key in self.empty or (key, level) in self.no_room
                    or level > 16 or (key, level) in local or pick.remaining_s < self.cost[16]
                    or pick.keep >= self.edge
                    or not (pick.share or self.planner.merging)):
                continue
            retry = self.retries.get((key, level))
            if retry and retry[0] > now:
                continue
            if coverage and checks < 16:
                checks += 1
                if coverage.excludes(pick.cell):
                    self.empty.add(key)
                    self.known_empty += 1
                    continue
            if self.shown_otherwise(pick):
                later.append(pick)
            elif pick.share or pick.seen or self.zone:
                result.append(pick)
                if len(result) >= count:
                    break
            else:
                behind.append(pick)
        return (result+later+behind)[:count]

    def _upcoming(self, now, count, local, coverage):
        """All of it by its worth, except where the close model comes at once."""
        if coverage and (now >= coverage.expires or self.coverage_epoch != coverage.epoch):
            coverage = None
        state, answer = self._again("upcoming", now, count, coverage is None)
        if answer is not None:
            return [pick for pick in answer if pick.key not in self.ready and (pick.key, pick.cell.level) not in local]
        self._refresh()
        found = []
        for pick in self._landscape()[0]:
            key, level = pick.key, pick.cell.level
            if (key in self.ready or key in self.empty or (key, level) in self.no_room
                    or (key, level) in local or pick.keep >= self.edge or pick.remaining_s < self.cost[16]
                    or (key in self.under and key not in self.torn and pick.level == 18)
                    or (self.direct(pick) and (key, 18) not in self.no_room)
                    or self.retries.get((key, level), (0.,))[0] > now):
                continue
            found.append((self.worth(pick, level), len(found), pick))
        found.sort()
        result, checks = [], 0
        for *_, pick in found:
            if coverage and checks < 16:
                checks += 1
                if coverage.excludes(pick.cell):
                    self.empty.add(pick.key)
                    self.known_empty += 1
                    continue
            result.append(pick)
            if len(result) >= count:
                break
        self.answers["upcoming"] = state, now, result
        return result

    def missing(self, now, coverage=None, coming=()):
        """Fraction of the projected ground with nothing on screen yet.

        coming holds the keys whose packets are here already. More downloads
        cannot speed them up. On the ground no projection exists. There each
        cell in sight counts by its distance.

        Leave out areas without any mesh, a failed one that is waiting for
        its retry and one that does not fit. None of them can fill a hole.
        """
        if coverage and (now >= coverage.expires or self.coverage_epoch != coverage.epoch):
            coverage = None
        if self.zone:
            state, answer = self._again("missing", now)
            if answer is not None:
                return answer
        total = hole = 0.
        checks = 0
        self._refresh()
        for pick, share in self._landscape()[1]:
            key, level = pick.key, pick.cell.level
            if key in self.ready or key in coming or self.shown_otherwise(pick):
                total += share
                continue
            if key in self.empty or (key, level) in self.no_room:
                continue
            retry = self.retries.get((key, level))
            if retry and retry[0] > now:
                continue
            if coverage and checks < 24:
                checks += 1
                if coverage.excludes(pick.cell):
                    self.empty.add(key)
                    self.known_empty += 1
                    continue
            total += share
            hole += share
        self.visible = total
        part = hole/total if total else 0.
        if self.zone:
            self.answers["missing"] = state, now, part
        return part

    def opening(self, choices, missing, local=()):
        """The one upgrade that may start while the view is still filling.

        The nearest building is what the user looks at first. Give it one
        detailed pass as soon as the ground around it is in place. Others
        follow only if they cover more than everything that is still empty.
        """
        if len(self.ready) < 4 or missing > MOSTLY_FILLED:
            return None
        best = max((p for p, level in choices if level == 18 and p.key in self.validated
                    and p.distance <= 750 and p.share >= .02 and (p.key, 18) not in local),
                   key=lambda p: p.share, default=None)
        if best and not self.outweighs(best, missing):
            for key, row in self.ready.items():
                pick = self.picks.get(key)
                if row.level == 18 and pick and pick.share >= .02 and key in self.validated:
                    return None
        return best

    def outweighs(self, pick, missing):
        """This one model covers more of the view than all remaining holes."""
        return missing <= MOSTLY_FILLED and pick.share >= max(.05, missing*self.visible)

    def failure(self, key, level, error, now=None):
        if now is None:
            now = time.monotonic()
        tag = key, level
        attempts = self.retries.pop(tag, (0, 0))[1]
        self.answers.clear()
        if key >> 32 >= 256:
            if error == "NoFiner":
                self.dull.add(key)
                self.regroup = True
                return
            if error in ("Nothing", "Protected"):
                self.void.add(key)
                if error == "Protected" or level > Cell.of(key).base:
                    self.dull.add(key)  # An empty plain mesh alone says nothing about a sharper one.
                self.regroup = True
                return
            if error == "ValueError" and level > Cell.of(key).base:
                # Too large or faulty as one model. A plain one takes its place,
                # and its own quarters bring the detail.
                self.dull.add(key)
                self.blocked.add(key)
                self.regroup = True
                return
        elif error == "Nothing" and level <= 16:
            self.bare.add(key)
        elif level == 16:
            # A later refusal of the base supersedes its old empty cut.
            self.bare.discard(key)
        elif (level == 18 and self.splitting and key in self.ready
                and (error == "ValueError" or (attempts and error in ("Unavailable", "Missing", "Invalid")))):
            # Splitting retires the whole model. Give a temporary failure one retry first.
            # On the Rio flight the statue on Corcovado stayed a coarse lump for
            # a quarter of an hour. Its quarters are smaller, and they can take
            # the ground fit of the coarse model.
            self.blocked.add(key)
            self.fitted.add(key)
            self.regroup = True
        if error == "Deferred":
            pause = .5
        elif error == "terrain":
            # The session asks again for its ground, and then nothing must keep the area out.
            pause = (2, 10, 30, 60)[min(attempts, 3)]
            attempts += 1
        elif error in ("Retry", "OSError", "Full", "Invalid") or (level >= 18 and error in ("Unavailable", "Missing")):
            # Invalid is a fault of ours and says nothing about this area.
            pause = (2, 10, 60, 900)[min(attempts, 3)]
            attempts += 1
        else:
            pause = 900
        if level < 16 and pause > 5 and key not in self.bare:
            self.regroup = True  # Its ordinary cells take over at once.
        self.retries[tag] = now+pause, attempts, error
        while len(self.retries) > 4096:
            self.retries.popitem(last=False)

    def _remember(self, key, state):
        self.detail_history[key] = state
        self.detail_history.move_to_end(key)
        if len(self.detail_history) > 64:
            preferred = self.nearby_detail()
            victim = next((k for k in self.detail_history
                           if k not in self.picks or self.picks[k].cell not in preferred),
                          next(iter(self.detail_history)))
            self.detail_history.pop(victim)

    def resume(self, key, records):
        """Recreate a pending fill after a turn, reload or history eviction."""
        row = self.ready.get(key)
        if not row or row.level != 18 or key not in self.validated or key in self.detail_history:
            return
        rec = records.get(row.asset)
        if rec and rec.valid and getattr(rec, "progress", ()):
            epoch, preview, applied, *deep = rec.progress
            plan = Refinement(preview, epoch=epoch, preview=preview)
            self._remember(key, DetailState(row.asset, plan, None, applied, deep[0] if deep else ()))

    def _remember_angle(self, key, prior, state):
        # Keep only a lightweight index to an already written asset. No
        # geometry, texture, file pin or extra lifetime in the disk store.
        if (prior and prior.rendered and prior.applied and state.rendered
                and prior.asset != state.asset and not same_view(prior.rendered, state.rendered)):
            self.alternates[key] = prior
            self.alternates.move_to_end(key)
            if len(self.alternates) > 8:
                self.alternates.popitem(last=False)

    def complete(self, outcome):
        row = outcome.row
        self.ready[row.key] = row
        self.validated.add(row.key)
        self.retries.pop((row.key, row.level), None)
        self.void.discard(row.key)
        self.successes += 1
        if row.level == 16 and self.splitting and self._oversized(row.key):
            self.blocked.add(row.key)
            self.fitted.add(row.key)
            self.regroup = True
        if row.level == 16 and outcome.samples:
            # The coarse conversion already found the buildings. Keep their
            # compact wall centres so the very first upgrade can aim at them.
            self.coarse_samples[row.key] = row.asset, outcome.samples[0], outcome.sight
            self.coarse_samples.move_to_end(row.key)
            if len(self.coarse_samples) > 64:
                lost, _ = self.coarse_samples.popitem(last=False)
                self.wall_views.pop(lost, None)
        elif row.level >= 18:
            self.regroup = self.regroup or self.splitting
            if row.key >> 32 == 0:
                self.fitted.add(row.key)
                self.blocked.discard(row.key)
            self.coarse_samples.pop(row.key, None)
            self.wall_views.pop(row.key, None)
        prior = self.detail_history.get(row.key)
        if outcome.job.revisit and outcome.reused and outcome.job.revisit.asset == row.asset:
            state = outcome.job.revisit
            self.alternates.pop(row.key, None)
            if prior:
                # A local view change cannot buy another network attempt.
                state.seen = prior.seen
                state.next_try = max(prior.next_try, state.next_try)
                state.recovered |= prior.recovered
            state.projection = state.candidate = ()
            self._remember_angle(row.key, prior, state)
            self._remember(row.key, state)
        elif outcome.catalog and outcome.samples:
            state = DetailState(row.asset, outcome.catalog, outcome.samples[0],
                                outcome.applied, outcome.deep_target, sight=outcome.sight,
                                leaves=outcome.deep_applied, fine=outcome.fine_applied,
                                adjacent=outcome.adjacent,
                                fine_level=max((len(k)+17 for k in outcome.fine_applied), default=20))
            # The receiver updates the projection while downloading. Never
            # index a mixed-angle conversion as a settled return view.
            job = outcome.job
            origin = job.framed or job.selected_from
            stable = origin is None or same_view(origin, job.camera)
            if stable and (not job.preview or job.framed):
                state.rendered = origin or job.camera
            if prior and outcome.job.promotion and prior.asset == outcome.job.cached:
                self._remember_angle(row.key, prior, state)
                state.seen, state.next_try = prior.seen, prior.next_try
                state.advanced = True
                state.recovered = prior.recovered
                if outcome.job.expand:
                    state.seen.pop(("fill",), None)
                if outcome.applied and (outcome.deep or outcome.job.max_level < 20 or not state.detail.deeper):
                    state.settled = state.rendered
            elif outcome.job.focus:
                codes = tuple(i for i in outcome.job.focus if i in state.detail.branches)[:2]
                if codes:
                    state.seen[tuple(sorted(codes)), outcome.job.deep_target] = time.monotonic()
            # Bind coverage to the camera used for the L18 window, not
            # the last camera received while this model was downloading.
            if stable and job.framed and outcome.applied and not outcome.pending_detail:
                state.settled = outcome.job.framed
            if outcome.fine_checked and state.deep:
                state.seen["close", state.deep, outcome.checked_level] = time.monotonic()
            self._remember(row.key, state)
        elif prior and row.level == 18 and prior.asset != row.asset:
            self.detail_history.pop(row.key)
        if not outcome.reused or (row.key in self.pending_detail and
                                  self.pending_detail[row.key][0] != row.asset):
            self.pending_detail.pop(row.key, None)
        if outcome.pending_detail:
            self.pending_detail[row.key] = row.asset, outcome.pending_detail
            if len(self.pending_detail) > 8:
                # Preserve visible bases over later, lower-priority work.
                preferred = self.nearby_detail()
                victim = next((k for k in self.pending_detail
                               if k not in self.picks or self.picks[k].cell not in preferred),
                              next(iter(self.pending_detail)))
                del self.pending_detail[victim]
        if not outcome.job.promotion and not outcome.reused and outcome.duration < 30:
            level = 16 if row.level < 18 else min(19, row.level)
            self.cost[level] = .75*self.cost[level] + .25*outcome.duration

    def _stranded(self, area, absent, active, now, since):
        """Recover an abandoned split, never an ordinary late arrival.

        A previous plan can leave only three quarters, no saved whole
        and no more requests for the fourth. The old sheet then hides
        all the working models. Only recover if every other part is
        accounted for in the simulator and the full area is in the plan.
        """
        under = self._near(area) < UNDERFOOT
        if not under and (len(absent) > 1 or now-since < FAR_WAIT):
            return False
        if under and now-since < SHEET_WAIT and not all(
                (r := self.retries.get((key, 16))) and r[1] >= 3 and r[0] > now+60 for key in absent):
            return False
        if not all(key in self.picks for key in _land(area)):
            return False
        done = self._complete(active)
        orphaned = [key for key in absent if key not in active]
        return bool(orphaned) and all(
            key not in self.split.children and (key, 16) not in self.local and (key, 18) not in self.local
            and sum(map(done, below(key))) == 3 for key in orphaned)

    def _replaced(self, keys, active=()):
        """Models that must leave the catalog in favour of another level.

        A merged area stays listed until all of its land has a successor.
        The plugin loads those parts unseen and then exchanges the
        whole group at once, in either direction.
        """
        inside = {}
        for key in keys:
            for area in above(key):
                if area in keys:
                    inside.setdefault(area, []).append(key)
        now = time.monotonic()
        gone, held = set(), {}
        children = self.split.children
        done = self._complete(keys)

        for area in sorted(inside, key=level_of):
            parts = inside[area]
            if area in gone:
                continue
            if area in children:
                # Four quarters replace their area together, or a quarter of
                # them its own four. Until then it stays on display.
                if all(map(done, children[area])):
                    gone.add(area)
                else:
                    gone.update(key for key in parts if key not in self.picks and key not in children)
                continue
            wanted = self.wanted.get(area, ()) if area not in self.picks else ()
            if not wanted:
                gone.update(parts)
            else:
                absent = self._missing_land(area, done)
                if not absent:
                    gone.add(area)
                    continue
                missing = len(absent)
                since, before = self.held.get(area, (now, missing))
                if missing < before:
                    since = now
                if self._stranded(area, absent, active, now, since):
                    gone.add(area)
                    continue
                held[area] = since, missing
                gone.update(key for key in parts if key not in self.picks and not key >> 32 >= 256)
        self.held = held
        return gone

    def overdue(self):
        """A merged area has waited long enough for the parts that replace it."""
        now = time.monotonic()
        return any(now-since >= SHEET_WAIT for since, _ in self.held.values())

    def _near(self, key):
        """Metres from the camera to the edge of an area."""
        lat, lon, width, height = Cell.of(key).frame
        view = self.view
        metres = DEG*math.cos(math.radians(view.lat))
        return math.hypot(max(0., abs(wrap(lon-view.lon))*metres - width*metres/2),
                          max(0., abs(lat-view.lat)*DEG - height*DEG/2))

    def rows(self, graphics, active, records):
        """Preserve displayed coverage, then add eligible replacements by priority."""
        for area in self._gaps():
            self.split.drop(area)
        keep = set()
        while True:
            result, short = self._rows(graphics, active, records, keep)
            if not short:
                return result
            # Keep a complete area instead of a subset of its children.
            for area in short:
                if level_of(area) < 16:
                    keep.add(area)
                else:
                    self.crowded.add(area)
                    self.split.drop(area)
            self.regroup = True

    def _outside(self, candidates, replaced):
        """Assign the last places to complete families in priority order."""
        places = self.model_limit
        if len(candidates)-len(replaced) <= places:
            return ()
        families = {}
        for _, key, _ in candidates:
            if key not in replaced:
                home = key & 0xffffffff if key >> 40 else key
                families.setdefault(home, set()).add(key)
        outside = set()
        for family in families.values():
            if len(family) > places:
                outside.update(family)
            else:
                places -= len(family)
        return outside

    def _rows(self, graphics, active, records, keep):
        remaining = max(0, graphics*MiB)
        cap = self.options.max_cells*3//2  # With the models that others replace.
        # Reserve overlap for a successor when possible.
        remaining -= min(OVERLAP, remaining//5)
        candidates = []
        for key in list(self.ready):
            row = self.ready[key]
            if (row.asset not in records or not records[row.asset].valid or not self.within(row)):
                continue
            if key not in self.validated and active.get(key) != row.asset:
                continue
            if keep and any(area in keep for area in above(key)):
                continue
            pick = self.picks.get(key)
            home = self.picks.get(key & 0xffffffff) if key >> 32 >= 256 else None
            if pick is not None:
                rank = pick.keep
            elif home and (key in active or key in self.split.children):
                rank = home.keep
            elif self.zone and key in self.wanted:
                # Its parts take over one day. X-Plane may not even have
                # reported it yet, and nothing else is there until then.
                rank = min(p.keep for p in self.wanted[key])
            elif key in active:
                rank = self.options.far_m + distance(
                    self.view.lat, self.view.lon, row.lat, row.lon)
            else:
                continue
            # Preserve displayed detail across small camera changes. All
            # siblings share the same score so their priority stays atomic.
            if key in active and (pick or home) and row.level >= 18:
                rank -= 450.
            candidates.append((rank, key, row))
        # Rather all of the land without its best detail than a part of it.
        self.pressed = crowded = bool(self.zone) and sum(row.weight for _, _, row in candidates) > remaining
        present = []
        if crowded:
            # Detail on display stays until its coarse model can replace it.
            nearest, room = set(), LEAST*remaining
            for rank, key, row in sorted(candidates):
                if row.level >= 18 and key in self.picks and self.picks[key].level >= 18 and row.weight <= room:
                    nearest.add(key)
                    room -= row.weight
            # A better model that does not fit leaves the present one in place.
            for rank, key, row in candidates:
                old = records.get(active.get(key))
                if row.level >= 18 and key not in nearest and old and old.valid and old.row.asset != row.asset:
                    present.append((rank, key, old.row))
            candidates += present
            candidates.sort(key=lambda item: (
                item[1] not in nearest and 1+(item[2].level >= 18 and active.get(item[1]) != item[2].asset), item))
        else:
            candidates.sort()
        beyond = float("inf")  # The first land that did not fit.
        replaced = self._replaced({key for _, key, _ in candidates}, active)
        outside = self._outside(candidates, replaced)
        result, short = {}, set()
        ordinary = 0
        last = 0.
        for rank, key, row in candidates:
            if key in replaced:
                continue
            there = result.get(key)
            if there:
                if row.weight-there.weight <= remaining:
                    remaining -= row.weight-there.weight
                    result[key] = row
                else:
                    self.no_room.add((key, row.level))
                continue
            if ordinary >= cap and key >> 32 < 256:
                self.no_room.add((key, row.level))
                continue
            if row.weight > remaining or key in outside:
                self.no_room.add((key, row.level))
                if row.level < 18:
                    beyond = min(beyond, rank)
                area = above(key)[0] if key >> 32 >= 256 else 0
                if area in self.split.children:
                    short.add(area)
                old = records.get(active.get(key))
                if not old or not old.valid or old.row.weight > remaining or key in outside:
                    continue
                row = old.row
            result[key] = row
            ordinary += key >> 32 < 256
            remaining -= row.weight
            last = max(last, rank)
        if self.wanted and (crowded or outside or ordinary >= cap):
            # Admission happens after the exchange decision. If it cuts
            # even one of the successors, price the whole block instead.
            for _, key, _ in candidates:
                if key not in result and key not in replaced:
                    short.update(area for area in above(key) if area in replaced and area in self.wanted)
                    if key in self.wanted and key not in keep:
                        short.add(key)  # The waiting parent itself did not fit.
        self.ordinary, self.full = ordinary, ordinary >= cap-8
        # Closer models may still take the place of the last ones. Anything
        # further away would be built only to be turned away again.
        if crowded and not self.full:
            self.edge = beyond
        else:
            self.edge = last if self.zone and (self.full or remaining < 8*MiB) else float("inf")
        return result, short
