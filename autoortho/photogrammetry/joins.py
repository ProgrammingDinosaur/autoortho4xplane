"""Which neighbours X-Plane gets as one model. The planner gets the places they save.

Demand decides about single models, by area and level, and everything else in
the worker does too: jobs, saved models, night pictures and exclusions. Here,
between the planner and the catalog, finished neighbours that want nothing
better turn into one joined model. arrange() swaps them on the way out and
expand() puts the parts back into what the plugin reports.

A joined model lives in the workspace only. Saved 3D scenery keeps the single
models, exactly as they were built. Joining sixteen of them again takes less
time than reading one from a disk.
"""
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache
import logging
import os
import threading
import time
from types import SimpleNamespace

from .geo import Cell, above
from .join import fits, join
from .options import MiB
from .store import FILES, HIGH_WATER, LIT_FILE, Full, _digest


log = logging.getLogger(__name__)
ENABLED = os.getenv("AO_PHOTO_JOIN", "1") != "0"
QUIET = 5.     # Seconds without a change before neighbours in an unfinished area are joined.
SMALL = 10.    # The same for a group of two or three. It may still grow.
HOLD = 1.5     # An area that comes apart waits so long for its new groups.
UNUSED = 30.   # A joined model that nothing shows goes after this time.
MOST = 512     # Refused groups to remember.
MOST_EARNED = 256*MiB  # Of those bytes, so that not many follow one another.
SOON = 8       # Groups that will be ready in a moment. Nothing loads their parts any more.
# Pay for the duplicate only when it saves enough real objects. Stop
# expensive copies first. A cheap one may use the space up to trim.
ROOM, TIGHT = .75, 1.
PER_PLACE = 3*MiB
TURN = 4       # Bytes for bare ground or better detail to one for a model that only saves objects.


@dataclass(slots=True)
class Whole:
    row: object
    parts: dict  # Key: asset
    used: float


@dataclass(slots=True)
class Area:
    """The largest possible group, four by four ordinary cells."""
    signature: tuple = ()
    since: float = 0.
    shown: tuple = ()   # Rows of the last catalog.
    made: int = -1      # Joins.version when these were chosen.
    late: float = 0.    # When what it shows stopped to be what is wanted.
    pending: bool = True  # New groups are not planned yet, or not ready.


@lru_cache(maxsize=1024)
def _families(keys):
    """Possible joins in catalog order. Only their footprints survive a change of models."""
    inside = {}
    for key in keys:
        for area in above(key):
            inside.setdefault(area, []).append(key)
    most = {}
    for area, members in inside.items():
        for home in above(area)[:1]:
            most[home] = max(most.get(home, 0), len(members))
    leaves = tuple(key for key in keys if key not in inside)
    # Skip groups all in one quarter. The next neighbour would only break them up.
    groups = tuple((area, tuple(inside[area])) for area in sorted(inside, key=lambda k: Cell.of(k).level)
                   if len(inside[area]) != most.get(area))
    return leaves, groups


class Joins:
    def __init__(self, store, gate, enabled=True):
        self.store, self.gate, self.enabled = store, gate, enabled and ENABLED
        self.made = {}          # Top area: its joined models
        self.assets = {}        # Asset: joined model
        self.areas = {}
        self.swaps = frozenset()  # Joined ones of it whose parts are all there.
        self.offered = frozenset()  # Assets of the last catalog. Their arrival may not be reported yet.
        self.earned = 0         # Bytes of such a model that new ones have made room for.
        self.needed = 0         # Bytes of all files that have to stay.
        self.holding = {}       # Asset of a part: since when
        self.refused = OrderedDict()  # Assets of parts that do not go together.
        self.asked = OrderedDict()    # Area: rows, most useful first
        self.building = None
        self.active, self.begun = {}, frozenset()
        self.version = 0        # Of the joined models there are.
        self.fresh = False      # A new one is ready for the catalog.
        self.waiting = False    # Some neighbours have not been quiet for long enough.
        self.count = self.failures = 0
        self.last_ms = 0.
        self.next_plan = 0.
        self.closed = False
        self.condition = threading.Condition()
        self.done = deque()
        self.thread = threading.Thread(target=self._run, daemon=True, name="PhotoJoin")
        if enabled:
            self.thread.start()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        if self.thread.is_alive():
            self.thread.join(2.)

    # What the plugin reports

    def expand(self, state):
        """The same report as if each part was there on its own."""
        for key, asset in state.active.items():
            if self.active.get(key) != asset:
                rec = self.store.records.get(asset)
                if rec and rec.valid:
                    self.earned += rec.row.weight*(-TURN if asset in self.swaps else 1)
                    self.earned = max(0, min(self.earned, MOST_EARNED))
        self.active = state.active
        self.begun = frozenset((*state.active.values(), *state.pending.values(), *state.warming.values()))
        if not any(asset in self.assets for asset in state.active.values()):
            return state
        active, waiting = {}, set(state.waiting)
        inside = []
        for key, asset in state.active.items():
            whole = self.assets.get(asset)
            if whole:
                inside.append((key, whole))
                waiting.discard(key)
            else:
                active[key] = asset
        for key, whole in inside:
            for part, asset in whole.parts.items():
                if part not in active:
                    active[part] = asset
                    if key in state.waiting:
                        waiting.add(part)

        def single(models):
            return {k: a for k, a in models.items() if a not in self.assets}

        return replace(state, active=active, waiting=frozenset(waiting), pending=single(state.pending),
                       warming=single(state.warming), failed=single(state.failed))

    def savings(self):
        """Extra singles that fit because X-Plane shows one model in their place."""
        return sum(len(self.assets[a].parts)-1 for a in self.active.values() if a in self.assets)

    def outside(self, models):
        """The objects in X-Plane that show these models."""
        inside = {}
        for key, asset in self.active.items():
            whole = self.assets.get(asset)
            if whole:
                inside.update((item, (key, asset)) for item in whole.parts.items())
        return dict(inside.get(item, item) for item in models.items())

    def failed(self, assets):
        """X-Plane could not load them. Their parts go back on their own."""
        for asset in assets:
            whole = self.assets.get(asset)
            if whole:
                self._refuse(whole.parts.items())
                self._forget(whole)
                self.failures += 1
                self.fresh = True

    def reset(self):
        self.active, self.begun, self.offered = {}, frozenset(), frozenset()
        self.areas.clear()

    # What the catalog offers

    def _valid(self, asset):
        rec = self.store.records.get(asset)
        return bool(rec and rec.valid)

    def _choice(self, top, rows, now):
        """Rows for the catalog: joined models that match, the rest on its own."""
        left, result = dict(rows), []
        for whole in sorted(self.made.get(top, ()), key=lambda w: -len(w.parts)):
            key = whole.row.key
            inside = {k: row for k, row in left.items() if k == key or key in above(k)}
            if not inside or not self._valid(whole.row.asset):
                continue
            if any(whole.parts.get(k) != row.asset for k, row in inside.items()):
                continue
            if len(inside) < len(whole.parts):
                # Some are out of range or did not fit. That is no reason to
                # load all of the others again, as long as most of it counts.
                if (self.active.get(key) != whole.row.asset or not all(map(self._valid, whole.parts.values()))
                        or 2*sum(row.weight for row in inside.values()) < whole.row.weight):
                    continue
            if any(area in rows for area in above(key)):
                continue
            whole.used = now
            result.append(whole.row)
            for k in inside:
                del left[k]
        return tuple(result)+tuple(left.values())

    def arrange(self, rows, settled, now, room, filled=lambda area: False, *, wait=True, places=None):
        """rows by key become those of the catalog. room is the graphics memory in bytes.

        settled(key, row) tells whether nothing better is meant to come soon,
        filled(area) whether all models within an area are there.
        """
        self._take(now)
        if not self.enabled:
            return tuple(rows.values())
        # When a parent lives inside a displayed join, the plugin cannot
        # warm three quarters under that parent on its own. Breaking the
        # join would uncover the fourth. Keep the siblings until the
        # complete family takes over in Demand._replaced.
        parents = {key for a in self.active.values() if a in self.assets
                   for key in self.assets[a].parts if key in rows}
        if parents:
            rows = {k: r for k, r in rows.items()
                    if not k >> 40 or not any(home in parents for home in above(k))}
        tops = {}
        for key, row in rows.items():
            up = above(key)
            tops.setdefault(up[-1] if up else key, {})[key] = row
        for top in self.areas.keys()-tops.keys():
            del self.areas[top]
        result = []
        blocked = holding = False
        for top, inside in tops.items():
            area = self.areas.setdefault(top, Area())
            signature = tuple(row.asset for row in inside.values())
            if (signature == area.signature and area.made == self.version and not area.late
                    and all(self._valid(row.asset) for row in area.shown if row.asset in self.assets)):
                for row in area.shown:  # Nothing is new here.
                    if row.asset in self.assets:
                        self.assets[row.asset].used = now
                result.extend(area.shown)
                continue
            if signature != area.signature:
                area.signature, area.since = signature, now
            chosen, area.made = self._choice(top, inside, now), self.version
            extra = max(0, len(chosen)-len(area.shown))
            if (wait and area.shown and chosen != area.shown
                    and self._waits(area, chosen, now, places is not None and extra > places)):
                blocked |= places is not None and extra > places
                holding = True
                chosen = area.shown
            else:
                if places is not None and area.late:
                    places = max(0, places-extra)
                area.shown, area.late = chosen, 0.
            result.extend(chosen)
        if holding and sum(row.weight for row in result) > room:
            # _fit can only recover the parts still in rows. A held
            # group may contain a parent whose four successors are there
            # instead. Drop the wait and price the complete new offer.
            return self.arrange(rows, settled, now, room, filled, wait=False, places=places)
        result = self._fit(result, rows, room)
        self._plan(tops, settled, filled, now)
        self.waiting |= blocked
        held = self._held(rows, now)
        result = [row for row in result if row.asset not in held]
        # The plugin loads in this order. A joined model that only takes the
        # place of its parts lets others go first, but does not wait for ever.
        swaps, holders, first = [], {}, {}
        for row in result:
            whole = self.assets.get(row.asset)
            if (whole and self.active.get(row.key) != row.asset
                    and all(self.active.get(key) == asset for key, asset in whole.parts.items())):
                swaps.append(row)
                continue
            for key in whole.parts if whole else (row.key,):
                holders[key] = row
        for key in rows:
            if key in holders:
                first[holders[key].asset] = holders[key]
        for row in holders.values():  # What is no longer wanted, until its successors are there.
            first[row.asset] = row
        # The smallest saves the most for its size.
        swaps.sort(key=lambda row: (row.weight, row.key))
        self.swaps = frozenset(row.asset for row in swaps)
        first = list(first.values())
        early = 1 if swaps and self.earned >= TURN*swaps[0].weight else 0
        result = (*swaps[:early], *first, *swaps[early:])
        self.offered = frozenset(row.asset for row in result)
        return result

    def _in_progress(self):
        """Under the queue lock, include completions since the last _take."""
        if self.building:
            yield self.building
        for _, group, _ in self.done:
            yield group

    def _held(self, rows, now):
        """Parts of new groups over bare ground. They come with the group, unless that takes too long."""
        with self.condition:
            groups = [*self._in_progress(), *(group for _, group in zip(range(SOON), self.asked.values()))]
        wanted = {row.asset: row.key for group in groups for _, row in group
                  if row.level < 18 and row.asset not in self.begun and row.asset not in self.offered}
        self.holding = {asset: since for asset, since in self.holding.items() if now-since < UNUSED}
        if not wanted:
            return ()
        covered = {area for key in self.active for area in (key, *above(key))}
        return {asset for asset, key in wanted.items()
                if key not in covered and not any(area in self.active for area in above(key))
                and now-self.holding.setdefault(asset, now) < HOLD}

    def _fit(self, result, rows, room):
        """A joined model can hold parts that are no longer wanted. Not if that takes too much memory."""
        over = sum(row.weight for row in result)-room
        if over <= 0:
            return result
        spare = {}
        for row in result:
            whole = self.assets.get(row.asset)
            if whole:
                spare[row.asset] = row.weight-sum(rows[k].weight for k in whole.parts if k in rows)
        for asset in sorted(spare, key=spare.get, reverse=True):
            if over <= 0 or spare[asset] <= 0:
                break
            over -= spare[asset]
            result = [row for row in result if row.asset != asset]
            result.extend(rows[k] for k in self.assets[asset].parts if k in rows)
        return result

    def _waits(self, area, chosen, now, full):
        """Whether to keep what is there until the new groups of an area are ready."""
        gone = {row.asset for row in area.shown}-{row.asset for row in chosen}
        if not any(asset in self.assets and self._valid(asset) for asset in gone):
            return False
        for row in area.shown:
            whole = self.assets.get(row.asset)
            if not all(map(self._valid, whole.parts.values() if whole else (row.asset,))):
                return False
        if not area.late:
            area.late, area.pending, self.next_plan = now, True, 0.
        # A complete active group may have more parts than free places.
        # Keep it together until splitting no longer displaces other land.
        return (area.pending and now-area.late < HOLD or
                full and all(self.active.get(r.key) == r.asset for r in area.shown))

    def pins(self, rows, catalog):
        """Everything whose files have to stay: the wanted models and all parts of joined ones."""
        result = {row.asset for row in rows.values()}
        for row in catalog:
            whole = self.assets.get(row.asset)
            if whole:
                result.add(row.asset)
                result.update(whole.parts.values())
        with self.condition:
            for group in (*self.asked.values(), self.building or ()):
                result.update(row.asset for _, row in group)
        self.needed = sum(self._size(asset) for asset in result)
        # The plan already leaves a tenth of the folder for work and
        # handoffs. Charge any excess until X-Plane releases its files.
        if self.store.used+self.store.reserved > .80*self.store.limit:
            other = sum(self._size(a) for a in self.store.pins()-result)
            self.needed += max(0, other+self.store.reserved-self.store.limit//10)
        return frozenset(result)

    def _size(self, asset):
        rec = self.store.records.get(asset)
        return rec.size if rec else 0

    # What to join next

    def _plan(self, tops, settled, filled, now):
        if now < self.next_plan:
            return
        if self.needed > TIGHT*self.store.limit:
            # A reduced manual limit can leave an unclaimed duplicate
            # over budget. Never cancel a join that the plugin owns.
            shown = [w for w in self.assets.values() if w.used == now
                     and w.row.asset not in self.store.owned and w.row.asset not in self.store.offered]
            if shown:
                worst = max(shown, key=lambda w: self._size(w.row.asset)/(len(w.parts)-1))
                self._refuse(worst.parts.items())
                self._forget(worst)
        self.next_plan = now+.5
        self.waiting = False
        wanted = {}
        for top, rows in tops.items():
            area = self.areas[top]
            if len(rows) < 2 or (len(area.shown) == 1 and not area.late):
                continue
            quiet, area.pending = now-area.since, False
            self.waiting |= quiet < SMALL+1.
            for key, group in self._groups(top, rows, settled):
                # Sharp models show at once, each on its own. They are joined when all is done.
                if (area.late or (max(row.level for _, row in group) < 18 and filled(key)) or quiet >= (QUIET if len(group) >= 4 else SMALL)
                        and all(self.active_part(row.key, row.asset) for _, row in group)):
                    wanted[key] = group
                    area.pending = True
        for whole in [w for w in self.assets.values() if now-w.used > UNUSED
                      and self.active.get(w.row.key) != w.row.asset]:
            # A passing edge can come back on every lap. Do not keep
            # writing exactly the same temporary group under pressure.
            if self.needed >= ROOM*self.store.limit:
                self._refuse(whole.parts.items(), smaller=False)
            self._forget(whole)
        space = ROOM*self.store.limit-self.needed
        first = OrderedDict()
        costs = {k: sum(self._size(row.asset) for _, row in group) for k, group in wanted.items()}
        for key in sorted(wanted, key=lambda k: costs[k]/(len(wanted[k])-1)):
            cost = costs[key]
            places = len(wanted[key])-1
            # Past three quarters full, pay at most a MiB per place.
            # Keep the trim and replacement margins clear even then.
            room = space
            if cost <= MiB*places and cost < .05*self.store.limit:
                room += (HIGH_WATER-ROOM)*self.store.limit
            if cost < room and cost <= PER_PLACE*places:
                first[key] = wanted[key]
                space -= cost
        with self.condition:
            self.waiting |= bool(first)
            # A join can outlast a plan, or finish between _take and here.
            # Compare the parts as in _groups, independent of camera order.
            if first and (self.building or self.done):
                parts = {frozenset(row.asset for _, row in group) for group in self._in_progress()}
                for key, group in list(first.items()):
                    if frozenset(row.asset for _, row in group) in parts:
                        del first[key]
            self.asked = first
            if self.asked:
                self.condition.notify_all()

    def _groups(self, top, rows, settled):
        """The largest areas in which all models can be one and are not yet."""
        leaves, groups = _families(tuple(rows))
        fine = {key for key in leaves if settled(key, rows[key])}
        have = {frozenset(w.parts.items()) for w in self.made.get(top, ())}
        used = set()
        for area, keys in groups:
            if len(keys) < 2 or area in rows or used.intersection(keys) or not fine.issuperset(keys):
                continue
            items = frozenset((key, rows[key].asset) for key in keys)
            if items not in have and self.refused.get(items, True):
                group = [rows[key] for key in keys]
                if items in self.refused or not fits(group):
                    continue
                yield area, [(Cell.of(row.key), row) for row in group]
            used.update(keys)

    def active_part(self, key, asset):
        """On display, alone or within a joined model."""
        if self.active.get(key) == asset:
            return True
        return any(self.active.get(area) in self.assets
                   and self.assets[self.active[area]].parts.get(key) == asset for area in above(key))

    def _refuse(self, assets, *, smaller=True):
        # A failed join can still work in smaller pieces. Rebuilding
        # an expired group in four pieces would cost just as much again.
        with self.condition:
            self.refused[frozenset(assets)] = smaller
            while len(self.refused) > MOST:
                self.refused.popitem(last=False)

    def _forget(self, whole):
        self.version += 1
        self.assets.pop(whole.row.asset, None)
        for top in list(self.made):
            if whole in self.made[top]:
                self.made[top].remove(whole)
                if not self.made[top]:
                    del self.made[top]
        with self.store._lock:
            self.store.retired.add(whole.row.asset)

    def _take(self, now):
        while self.done:
            area, group, row = self.done.popleft()
            whole = Whole(row, {part.key: part.asset for _, part in group}, now)
            up = above(area)
            self.made.setdefault(up[-1] if up else area, []).append(whole)
            self.assets[row.asset] = whole
            self.store.release(row.asset)
            self.count += 1
            self.version += 1

    # Its own thread

    def _check(self):
        if self.closed:
            raise InterruptedError("Closing")
        if not self.gate.clear("cpu", "disk"):
            raise InterruptedError("Others need the computer")

    def _files(self, row):
        folder = self.store.folder(row.asset)
        rec = self.store.records.get(row.asset)
        if not rec or not rec.valid:
            raise InterruptedError("A part is gone")
        obj, dds = ((folder / name).read_bytes() for name in FILES[:2])
        lit = (folder / LIT_FILE).read_bytes() if rec.lit_hash else b""
        if len(dds)+len(lit) != row.texture:
            raise ValueError("Unexpected texture")
        if (_digest(obj) != rec.obj_hash or _digest(dds) != rec.dds_hash
                or rec.lit_hash and _digest(lit) != rec.lit_hash):
            raise ValueError("Join source checksum mismatch")
        return SimpleNamespace(obj=obj, dds=dds, lit=lit, altitude=row.altitude, triangles=row.triangles,
                               low=row.low, high=row.high)

    def _run(self):
        # Overlap reads and SHA-256 on independent parts. Keep the planner's order.
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="PhotoPart") as readers:
            self._build(readers)

    def _build(self, readers):
        while not self.closed:
            with self.condition:
                self.condition.wait_for(lambda: self.asked or self.closed, 1.)
                if self.closed:
                    return
                if not self.asked:
                    continue
                area, group = self.asked.popitem(last=False)
                self.building = group
            start = time.monotonic()
            try:
                self._check()
                cell = Cell.of(area)
                parts, rows = zip(*group)
                result = join(cell, list(zip(parts, readers.map(self._files, rows))), pool=readers)
                self._check()
                row = self.store.write(cell, area, min(row.level for _, row in group), result, "joined",
                                       {"joined": [row.asset.hex() for _, row in group]}, self._check)
                self.last_ms = (time.monotonic()-start)*1000
                with self.condition:
                    self.done.append((area, group, row))
                    self.fresh = True
            except (InterruptedError, Full):
                time.sleep(.2)
            except Exception as exc:
                # The single models stay as they are.
                log.warning("Cannot join %d models (%s: %s)", len(group), type(exc).__name__, exc)
                self.failures += 1
                self._refuse((row.key, row.asset) for _, row in group)
            finally:
                with self.condition:
                    self.building = None

    def status(self):
        shown = [self.assets[a] for a in self.active.values() if a in self.assets]
        return dict(joined=len(shown), joined_parts=sum(len(w.parts) for w in shown), joined_built=self.count,
                    joined_failures=self.failures, joined_ms=round(self.last_ms, 1),
                    joined_mb=round(sum(w.row.weight for w in shown)/MiB))
