"""One bounded, cancellable scenery conversion lane, separate from imagery."""
from collections import OrderedDict
from dataclasses import dataclass, field, replace
import hashlib
import json
import logging
from queue import Empty, Full as QueueFull, Queue
import socket
import struct
import threading
import time

import shapely

from . import landmarks
from .airports import active_paths, Airports, covered_blocks
from .detail import around
from .elevation import History
from .geo import Cell, distance
from .options import MiB
from .planner import land, Pick, visible_blocks
from .replacement import Replacements
from .protocol import Row
from .rocktree import (BUSY, Deferred, Denied, matching, NoFiner, NoPage, Nothing, Refinement, Retry,
                       Source, Transport, Unavailable)
from .scenery import BC1_SIDES, convert, NoVisibleGeometry, raised_area, Terrain
from .store import Full
from .workshop import Workshop
from .zone import GROW, ZONED


log = logging.getLogger(__name__)
CONVERSION_VERSION = 15  # Rebuild detailed ground on high mountain slopes.
COARSE_RESERVATION = 6*MiB
MAX_SIDES = 24  # Coarse models under way next to one detailed job.
PASSED_S = 4.  # For so long, models that are complete may go before an older one.
LAND_LANES = 3  # Threads that build coarse land. Mostly they wait for a helper.
FINE_LANES = 6  # Threads that build quarters. Each one takes longer than its packets.
NEARBY = 96  # Coarse cells to fetch while X-Plane loads, about 3 km around.


def _clipped(cell, level, synthetic):
    # A finer mesh can disappear under the airport mask while the plain
    # one still has a building outside it. Only the plain cut settles that.
    if cell.level > 16:
        return NoFiner if level > cell.base else Nothing
    return Nothing if level <= 16 and not synthetic else Unavailable


def _revision(context):
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()


def _height_digest(terrain):
    # The regular asset revision rounds to centimetres. Even a smaller
    # change near the height cutoff could make a previously empty cell visible.
    raw = struct.pack(f"<{len(terrain.heights)}d", *terrain.heights)
    return hashlib.sha256(raw).digest()


def _leaf_slots(available, votes, weight):
    """Give each voted footprint a layer before a second layer anywhere."""
    primary, secondary = [], []
    for key in dict.fromkeys(votes):
        layers = available.get(key)
        if not layers:
            continue
        if len(layers) > 1:
            layers = sorted(layers, key=weight, reverse=True)
        primary.append(layers[0])
        secondary.extend(layers[1:])
    return (primary+secondary)[:4]


SIDES = object()  # Wakes an idle receiver for the coarse models that wait.


class CacheMiss(Deferred):
    """A local revision cannot satisfy a job while network work is blocked."""


class NoRefinement(Unavailable):
    """Keep the already displayed base. No new work or retry is needed."""


class Protected(Unavailable):
    """A current display revision must be withdrawn for safety."""


class ProtectionChanged(Protected):
    """The old mesh cannot be shown while new clipping is calculated."""


@dataclass(slots=True)
class Job:
    epoch: int
    pick: Pick
    level: int
    texture: int
    terrain: Terrain
    cached: bytes | None = None
    cache_only: bool = False
    cancel: threading.Event = field(default_factory=threading.Event)
    created: float = field(default_factory=time.monotonic)
    focus: tuple = ()
    candidate: tuple = ()
    promotion: Refinement | None = None
    reassess: bool = False
    max_level: int = 19
    deep_target: tuple = ()
    deep_plan: tuple = ()
    recover: bool = False
    previous: tuple = ()
    previous_deep: tuple = ()
    previous_leaves: tuple = ()
    previous_fine: tuple = ()
    previous_adjacent: tuple = ()
    window_adjacent: tuple = ()
    preview: tuple = ()
    expand: bool = False
    closeup: bool = False
    camera: object = None
    interrupted: bool = False
    resuming: bool = False
    survey: object = None
    framed: object = None
    selected_from: object = None
    atlas_room: bool = False
    revisit: object = None
    companions: tuple = ()  # Next coarse cells, for the free slots of a wave.
    whole: bool = False  # The complete model, without selected branches.
    following: tuple = ()  # Quarters whose packets may come next.
    side: bool = False  # Every packet is already in memory. Never opens a request.
    away: bool = False  # Received, and now with a lane of its own.
    restoring: bool = False
    persistent_hint: bool = False
    local: bool = False  # Metadata already resident. No request is permitted between waves.
    begun: float = 0.  # When the receiver took it from its queue.
    settled: threading.Event = field(default_factory=threading.Event)  # Its ground fit is final.
    after: tuple = ()  # The same of its neighbours that are being built.
    fault: Exception = None  # What went wrong before its turn.


def _touch(a, b):
    """Two areas of level 16 share an edge or a corner."""
    return abs(a.row-b.row) <= 1 and (abs(a.col-b.col) <= 1 or abs(a.col-b.col) > 32767)


@dataclass(slots=True)
class Preparation:
    """Coarse scenery around the parked aircraft, before X-Plane has a camera."""
    cells: tuple
    at: tuple
    cancel: threading.Event = field(default_factory=threading.Event)
    created: float = field(default_factory=time.monotonic)
    finished: float = 0.
    error: str = ""
    preflight: bool = False
    evidence: tuple = ()
    options: object = None  # For the close detail. Without it only the coarse cells.
    place: dict = field(default_factory=dict)  # Runway or parking spot, by name.

    @staticmethod
    def nearby(at):
        """One footprint for the local placement scan and the subsequent warm-up."""
        centre = Cell.at(*at)
        reach = range(-5, 6)
        cells = []
        for a in reach:
            lat = Cell(centre.row+a, 0).lat
            if not -90 <= lat <= 90:
                continue
            first = Cell.at(lat, at[1])
            count = round(360/first.width)
            cells.extend(Cell(first.row, (first.col+b) % count) for b in reach)
        cells.sort(key=lambda c: distance(*at, c.lat, c.lon))
        return tuple(cells[:NEARBY])


@dataclass(slots=True)
class Outcome:
    job: Job
    row: Row | None = None
    error: str = ""
    why: str = ""
    duration: float = 0.
    transfer_s: float = 0.
    http_s: float = 0.
    wait_s: float = 0.
    local_s: float = 0.
    convert_s: float = 0.
    raw_error_m: float = 0.
    fit_error_m: float = 0.
    removed: int = 0
    reused: bool = False
    refinement: str = ""
    children: int = 0
    branches: int = 0
    fallback_reason: str = ""
    pending_detail: Refinement | None = None
    catalog: Refinement | None = None
    samples: list = field(default_factory=list)
    applied: tuple = ()
    clipped: int = 0
    deep: int = 0
    deep_target: tuple = ()
    deep_applied: tuple = ()
    retained_leaves: int = 0
    retained_branches: tuple = ()
    extra_quadrants: tuple = ()
    adjacent_leaves: tuple = ()
    adjacent: tuple = ()
    fine_applied: tuple = ()
    checked_level: int = 0
    recovered: bool = False
    sight: object = None
    identity: object = None
    receipt: object = None
    cache_entry: object = None
    origin: str = "build"
    cache_queue_s: float = 0.
    cache_open_s: float = 0.
    cache_write_s: float = 0.

    @property
    def fine_checked(self):
        return self.checked_level > 20


class Builder:
    persistent = None
    landmarks = None
    on_denied = None

    def __init__(self, xplane, mounts, store, gate, synthetic=False):
        self.xplane, self.mounts = xplane, mounts
        self.store, self.gate = store, gate
        self.synthetic = synthetic
        self._stage = self.conversion_stage = "idle"
        self.converting = None
        self.at_work = {}  # What each lane builds now, by thread.
        self.fitting = []  # Close models of ordinary areas on their way through the lanes.
        self.overlaps = 0
        self.ready = Queue(maxsize=3)
        self.land = Queue()  # Coarse models, on a thread of their own.
        # A quarter keeps the ground fit of its area. Its neighbours need not
        # wait for its edges, so several can be built at the same time.
        self.fine = Queue(maxsize=FINE_LANES)
        self.wanted = ()  # Coarse cells to fetch with whatever is under way.
        self.urgent = None  # How many of them go before the next close models.
        self.expected = frozenset()  # Those and the ones already in memory.
        self.filter_lock = threading.Lock()
        self.source = self.transport = self.airports = None
        self.index_epoch = 0
        self.alignment = History()
        self.filtered = OrderedDict()
        self.filtered_hits = 0
        self.receiving_s = self.receive_http_s = self.receive_wait_s = self.receive_local_s = 0.
        # Regular jobs in their order, and MAX_SIDES coarse ones next to them.
        self.jobs, self.results = Queue(), Queue()
        self.queued = []  # Regular jobs that the receiver has seen but not begun.
        self.side_jobs = Queue(maxsize=MAX_SIDES)
        self.side_builds = 0
        self.preparation = None
        self.prepared = 0
        self.audit = Queue(maxsize=32)
        self.damaged = Queue(maxsize=32)
        self.maintenance = threading.Event()
        self.shutdown = threading.Event()
        self.pace = 0.
        # A finished stage wakes the control loop. Otherwise each cell waits
        # for the next poll before its successor starts.
        self.wake, self._signal = socket.socketpair()
        self.wake.setblocking(False)
        self._signal.setblocking(False)
        self.shop = Workshop()  # Without helpers, unless the worker program gives it some.
        self.trim_buffers = threading.Event()
        self.trim_geometry = threading.Event()
        self.current = None
        self.detail_target = None
        self.leaf_target = ()
        self.batch_targets = ()
        self.preferred = frozenset()
        self.stream_cap = 1
        self.converter = threading.Thread(name="PhotoConverter", target=self._convert_loop, daemon=True)
        self.lanes = [threading.Thread(name=f"PhotoLand{i}", target=self._lane_loop, args=(self.land,), daemon=True)
                      for i in range(LAND_LANES)]
        self.lanes += [threading.Thread(name=f"PhotoFine{i}", target=self._lane_loop, args=(self.fine,), daemon=True)
                       for i in range(FINE_LANES)]
        self.thread = threading.Thread(name="PhotoReceiver", target=self._run, daemon=True)
        self.converter.start()
        for lane in self.lanes:
            lane.start()
        self.thread.start()

    @property
    def stage(self):
        return self._stage if self._stage != "idle" else self.conversion_stage

    @stage.setter
    def stage(self, value):
        thread = threading.current_thread()
        if thread is self.converter:
            self.conversion_stage = value
        elif thread not in self.lanes:
            self._stage = value

    @property
    def coverage(self):
        return getattr(self.source, "coverage", None)

    @property
    def staged(self):
        return getattr(self.source, "staged", None) or frozenset()

    @property
    def network(self):
        tx = self.transport
        return (tx.requests, tx.bytes) if tx else (0, 0)

    def close(self):
        self.shutdown.set()
        for job in (self.current, self.converting, *tuple(self.at_work.values()), *tuple(self.queued)):
            if job:
                self.gate.cancel(job.cancel)
        try:
            self.jobs.put_nowait(None)
        except Exception:
            pass
        try:
            self.ready.put_nowait(None)
        except QueueFull:
            pass
        for _ in range(LAND_LANES):
            self.land.put(None)
        self._stop_fine()
        self.cancel_ahead()
        self.shop.close()
        deadline = time.monotonic() + .45
        self.thread.join(timeout=.45)
        self.converter.join(timeout=max(0., deadline - time.monotonic()))
        for lane in self.lanes:
            lane.join(timeout=max(0., deadline - time.monotonic()))
        self.wake.close()
        self._signal.close()

    def _stop_fine(self):
        # The pool can outgrow its bounded queue. Each lane wakes the next.
        try:
            self.fine.put_nowait(None)
        except QueueFull:
            pass  # A waiting lane will pick up an item and see the stop.

    def _notify(self):
        try:
            self._signal.send(b"1")
        except OSError:
            pass  # Full, so a wake-up is already pending, or closing.

    def adjust_helpers(self, extra):
        """Keep a conversion lane free for the next helper, as at startup."""
        self.shop.adjust(extra, time.monotonic())
        fine = len(self.lanes)-LAND_LANES
        if self.shop.count >= fine and not self.shutdown.is_set():
            lane = threading.Thread(name=f"PhotoFine{fine}", target=self._lane_loop,
                                    args=(self.fine,), daemon=True)
            self.lanes.append(lane)
            lane.start()

    def rouse(self):
        """Consume pending wake-ups. Called only by the control loop."""
        try:
            while self.wake.recv(256):
                pass
        except OSError:
            pass

    def _check(self, *resources):
        if self.shutdown.is_set():
            raise Deferred("Worker stopping")
        thread = threading.current_thread()
        if thread is self.converter:
            self.gate.check(self.converting.cancel, *resources, conversion=True)
        elif thread in self.at_work:
            self.gate.check(self.at_work[thread].cancel, *resources, conversion=True)
        else:
            self.gate.check(self._stop_event(), *resources)

    def _flight(self):
        """The background group, when called from its own thread."""
        flight = self.transport.flight if self.transport else None
        return flight if flight and threading.current_thread() is flight.thread else None

    def _stop_event(self):
        owner = self._flight() or self.current
        return owner.cancel if owner else self.shutdown

    def cancel_ahead(self):
        flight = getattr(self.transport, "flight", None)
        if flight:
            self.gate.cancel(flight.cancel)

    def _target_visible(self, job):
        if (self.detail_target not in job.focus
                or (self.leaf_target and job.deep_target != self.leaf_target)):
            return False
        if self.batch_targets:
            sight, codes = self.batch_targets
            return job.survey is sight and all(code in job.focus for code in codes)
        return True

    def _read(self, amount):
        if self.shutdown.is_set():
            raise Deferred("Worker stopping")
        flight = self._flight()
        if flight:
            # Never hold the connection for scenery that nobody asked for yet.
            self.gate.check(flight.cancel, "network", amount=amount, max_wait=1.5 if amount else .3)
            return
        self.gate.check(self.current.cancel, "network", amount=amount,
                        max_wait=1.5 if amount else 15)
        # The cell can survive a turn while its chosen child leaves the view.
        # Recheck after waiting for a grant, before Transport opens the request.
        if not amount and self.detail_target is not None:
            if not self._target_visible(self.current):
                self.current.interrupted = True
                raise Unavailable("Optional detail left the view")

    def _between(self):
        """Hand over the coarse cells in memory between two waves of an upgrade.

        Run on the receiver, the only owner of the source. It only decodes
        them, in a few milliseconds each. Their own thread builds them, so
        that empty ground never waits for the detail of one building.
        """
        main = self.current
        if main is None or getattr(main, "side", False) or getattr(main, "local", False):
            return
        if getattr(main, "whole", False) and self.wanted:
            # The view moves on while a long transfer is under way.
            self.source.companions, self.source.urgent = self.wanted, self.urgent
            self.source.expected = self.expected
        for _ in range(MAX_SIDES):
            if not self._lay(main):
                return

    def offer(self, job):
        """A coarse model whose packets are in memory, for the next pause."""
        self.side_jobs.put_nowait(job)
        self.jobs.put_nowait(SIDES)

    def _lay(self, main=None):
        if not self.gate.clear("cpu", "disk"):
            return False
        try:
            job = self.side_jobs.get_nowait()
        except Empty:
            return False
        if self.source is None:
            self._process(self._build, job, Outcome(job))
            return True
        source, stage = self.source, self._stage
        saved = source.companions, source.preferred, self.detail_target, self.leaf_target, self.batch_targets
        stream = source.split, source.overlap, source.following
        self.current = job
        source.companions = ()
        self.detail_target, self.leaf_target, self.batch_targets = None, (), ()
        try:
            self.side_builds += 1
            self._process(self._build, job, Outcome(job))
        finally:
            self.current, self._stage = main, stage
            (source.companions, source.preferred, self.detail_target,
             self.leaf_target, self.batch_targets) = saved
            source.split, source.overlap, source.following = stream
        return True

    def _streams(self):
        # Optional detail and a recovering simulator get fewer in-flight
        # bodies. Never start a wave during a turn or other resource veto.
        if not self.gate.clear("network", "cpu", "disk"):
            return 1
        # At the full rate a small group would leave the line idle in between.
        return self.stream_cap if self.stream_cap >= BUSY else min(self.stream_cap, 4)

    def _more(self):
        """May the open group take one more packet? Refuse instead of waiting."""
        if isinstance(self.current, Preparation) and not self.side_jobs.empty():
            return False  # The flight begins. Show what is here before fetching the rest.
        return (not self.shutdown.is_set() and not self._stop_event().is_set() and self.detail_target is None
                and self.stream_cap >= BUSY and self.gate.clear("network", "cpu", "disk"))

    def _airports(self, epoch):
        if self.index_epoch == epoch and self.airports is not None:
            return self.airports
        self.stage = "indexing airports"
        self._check("cpu", "disk")
        paths = active_paths(self.xplane, self.mounts)
        self.landmarks = landmarks.Index(self.xplane)
        if self.airports is not None and self.airports.current(paths):
            self.index_epoch = epoch
            return self.airports
        with self.store.building_index() as folder:
            self.airports = Airports(paths, folder, lambda: self._check("cpu", "disk"))
        self.index_epoch = epoch
        return self.airports

    def _refine(self, job, base, detail, outcome, mask=None):
        # Keep the original base untouched. Try the two most valuable
        # visible footprints and retain independent conversion fallbacks.
        if (job.window_adjacent and job.expand and job.promotion
                and (job.pick.distance > 350 or not job.survey)
                and not job.previous_deep and not job.deep_target and not job.resuming
                and not job.interrupted and not job.terrain.water and job.focus
                and job.focus[0] in job.previous and job.promotion.epoch == detail.epoch):
            # Pulling back can change the order of the same streets. Up close
            # a fresh survey selects them again, but a moving camera has none. When
            # both new targets were already covered, widen the L18 window
            # underneath the existing L19 octants with no child transfers.
            codes = set(job.previous).union(k for k, _ in job.window_adjacent)
            if (set(job.focus[:2]) <= codes and self.gate.clear("cpu", "disk")
                    and all(k in detail.branches and job.promotion.branches.get(k) == detail.branches[k]
                            for k in codes)):
                warm = Replacements()
                if warm.restore(self.source, job.pick.cell, detail, job.previous, (),
                                base, [], job.window_adjacent):
                    return warm
        plan = Replacements()
        reserved = []
        attempted = set()
        restore = job.closeup or bool(job.previous_adjacent)
        if restore:
            if (job.recover or job.expand or not job.deep_target
                    or (job.closeup and (not job.previous_leaves or job.previous_deep != job.deep_target))
                    or not plan.restore(self.source, job.pick.cell, detail, job.previous,
                                        job.previous_leaves, base, reserved, job.previous_adjacent)):
                raise NoRefinement("Detail parents no longer resident")
        for code in (() if restore else job.focus):
            if len(attempted) == 2:
                break
            branch = detail.projected((code,))
            if not branch:
                continue
            attempted.add(code)
            result = self._branch(job, base, branch, outcome, reserved)
            if result is None:
                continue
            reserved.extend(p for group in result.values() for p in group)
            plan.branches[code] = branch, result
        if job.reassess and not job.promotion:
            # A missing child or rejected fit at one location need not prevent
            # a later view from upgrading a different part of this base.
            remaining = {k: v for k, v in detail.branches.items() if k not in attempted}
            if remaining:
                outcome.pending_detail = replace(detail, branches=remaining)
        if not plan.branches:
            outcome.refinement = "kept base" if detail.branches else "no branch"
            return None
        deep_target = job.deep_target
        if job.max_level >= 20 and deep_target and deep_target[0] in plan.branches:
            self.leaf_target = deep_target
            try:
                if not job.closeup:
                    self._leaves(job, base, detail, outcome, mask, plan, reserved)
                if (not job.closeup and job.previous_leaves and plan.leaves and not job.recover
                        and self.leaf_target == job.deep_target and self.gate.clear("cpu", "disk")):
                    plan.retain(self.source, job.pick.cell, detail, job.previous_leaves, base, reserved)
                if (job.max_level in (21, 22) and job.camera and not job.recover
                        and (not job.preview or job.expand) and plan.leaves and not job.terrain.water
                        and job.previous_deep and self.leaf_target == job.deep_target
                        and self.gate.clear("cpu", "disk", "network")):
                    from .closeup import refine
                    self.detail_target = deep_target[0]
                    try:
                        outcome.checked_level = refine(self, job, detail, plan, mask, base, reserved)
                    except (Unavailable, Retry, ValueError, struct.error) as exc:
                        # Stop spending on this upgrade. Any complete sibling
                        # groups can still be tried under the normal fit guards.
                        outcome.fallback_reason = str(exc)[:96]
                    finally:
                        self.detail_target = None
                sight = job.survey
                if (sight and sight.neighbours and job.expand and not job.interrupted
                        and not job.terrain.water and not job.resuming and not outcome.fallback_reason
                        and self.leaf_target == job.deep_target == job.previous_deep
                        and plan.leaves and not plan.retained and self.gate.clear("cpu", "disk", "network")):
                    self._neighbours(job, base, detail, outcome, plan, reserved, mask, sight)
            finally:
                self.leaf_target = ()
        if job.previous_adjacent and not plan.leaves:
            raise NoRefinement("Retained surrounding detail")
        if job.closeup and (not plan.finer or (job.previous_fine and not any(len(k) == 4 for k in plan.finer))):
            raise NoRefinement(outcome.fallback_reason or "No eligible close-up surface")
        if (job.promotion and job.previous and not job.expand and not job.recover
                and not job.previous_deep and not deep_target and self.gate.clear("cpu", "disk")):
            plan.carry_forward(self.source, job.pick.cell, detail, job.previous, base, reserved)
        elif (job.expand and job.promotion and job.previous and not job.survey and job.camera
              and not job.previous_deep and not deep_target and len(plan.branches) == 2
              and not job.resuming and not job.interrupted and not job.terrain.water
              and job.promotion.epoch == detail.epoch and self.gate.clear("cpu", "disk")):
            # During a fly-by the next two targets can replace a branch
            # that still fills a corner of the screen. Keep one such
            # branch from the decoded cache only, with an exact layer match.
            visible = visible_blocks(job.camera, job.pick.cell, job.terrain)
            previous = tuple(k for k in job.previous if k not in plan.branches and k in visible
                             and k in detail.branches and job.promotion.branches.get(k) == detail.branches[k])
            if previous:
                plan.carry_forward(self.source, job.pick.cell, detail, previous, base, reserved, slots=4)
        if (job.survey and not job.previous_deep and not plan.finer
                and len(plan.branches) == 2 and not job.interrupted
                and self.gate.clear("cpu", "disk", "network")):
            self._widen(job, base, detail, outcome, plan, reserved)
        return plan

    def _widen(self, job, base, detail, outcome, plan, reserved):
        """Use leftover L19 slots on the displayed preview's visible neighbours.

        Never displace a primary branch, start another conversion, or rely on
        a projected point alone to cut a hole in a parent. For each quadrant
        include all matching vertical layers or keep its complete parent.
        """
        sight = job.survey
        budget = min(8, 16 - sum(len(group) for _, group in plan.branches.values()))
        if plan.leaves:
            # Do not ask for neighbours that are likely to crowd out
            # the native L20 texels or exceed the existing piece cap.
            budget = min(budget, max(0, (64-len(base)-len(reserved))//2))
        if not sight or sight.hits < 16 or not budget:
            return
        # Preview and replacement can rank different foreground walls even
        # on the same frame. Reuse a still-visible former selection first.
        # The parent identity also guards against a changed vertical layer.
        if job.expand and job.promotion and job.promotion.epoch == detail.epoch:
            previous = tuple(k for k in sight.focus if k in job.previous and k in job.focus
                             and k in detail.branches
                             and job.promotion.branches.get(k) == detail.branches[k])
            plan.carry_forward(self.source, job.pick.cell, detail, previous, base, reserved,
                               slots=min(budget, 4))
        if plan.carry:
            _, _, kept = plan.carry
            reserved = [*reserved, *(p for parts in kept.values() for p in parts)]
            budget -= len(kept)
            if budget <= 0:
                return
        branch_limit = 3 if plan.carry else 4
        targets = {}
        selected = {}
        for code, digit in sight.quadrants:
            if (code in plan.branches or code not in job.focus or code in job.previous
                    or (code not in selected and len(selected) >= branch_limit)):
                continue
            if code not in targets:
                branch = detail.projected((code,))
                if not branch:
                    continue
                nodes = matching(base[branch.start:branch.stop], branch.children)
                targets[code] = branch, nodes
            group = tuple(n for n in targets[code][1] if int(n.path[-1]) & 3 == digit)
            if not group or len(group) > budget:
                continue
            selected.setdefault(code, []).extend(group)
            budget -= len(group)
            if not budget:
                break
        if not selected or job.survey is not sight or job.interrupted:
            return
        branches = {k: replace(targets[k][0], children=tuple(nodes)) for k, nodes in selected.items()}
        first = next(iter(branches.values()))
        groups = self._branch(job, base, first, outcome, reserved, batch=branches, sight=sight)
        if groups:
            plan.extras = {k: (branch, groups[k]) for k, branch in branches.items()}

    def _neighbours(self, job, base, detail, outcome, plan, reserved, mask, sight):
        """Share a last L20 wave across magnified surfaces in the same view."""
        primary = sum(map(len, plan.leaves.values()))
        slots = min(2, 8 - primary)
        spare = min(2, 4 - max(primary, len(job.previous_leaves))) if job.previous_leaves else 0
        selected = {}
        parents = []
        branches = {}
        leftover = []
        for code, quadrant, child in sight.neighbours:
            if slots <= 0 and spare <= 0:
                break
            if code not in plan.branches or code not in job.focus:
                continue
            for digit, pieces in plan.branches[code][1].items():
                key = code, digit
                if digit & 3 != quadrant or key in plan.leaves:
                    continue
                candidates = matching(pieces, detail.deeper.get(key, ()))
                nodes = tuple(n for n in candidates if int(n.path[-1]) & 3 == child)
                # Include all matching vertical layers or keep their L19 parent.
                if not nodes or len(nodes) > 2:
                    continue
                if len(nodes) > slots:
                    leftover.append((key, pieces, nodes))
                    continue
                if any(raised_area(job.pick.cell, pieces, job.terrain, mask,
                                   digit=int(n.path[-1])) > 0 for n in nodes):
                    selected.setdefault(key, []).extend(nodes)
                    slots -= len(nodes)
        # A clipped preview can leave part of the four-packet primary
        # allocation unused. Keep the two original neighbour choices and
        # spend only the spare slots on complete, visible layer groups.
        if spare > 0 and selected and not job.interrupted:
            for key, pieces, nodes in leftover:
                if len(nodes) <= spare and any(raised_area(job.pick.cell, pieces, job.terrain, mask,
                                                           digit=int(n.path[-1])) > 0 for n in nodes):
                    selected.setdefault(key, []).extend(nodes)
                    plan.spare += tuple((*key, int(n.path[-1])) for n in nodes)
                    spare -= len(nodes)
        if not selected or job.survey is not sight or job.interrupted:
            return
        for (code, digit), nodes in selected.items():
            branch, groups = plan.branches[code]
            parent = next(n for n in branch.children if int(n.path[-1]) == digit)
            start = len(parents)
            parents.extend(groups[digit])
            branches[code, digit] = replace(branch, parent=parent, start=start, stop=len(parents),
                                            children=tuple(nodes), allow_deep=job.max_level > 20)
        owners = {id(p) for p in parents}
        other = [*base, *(p for p in reserved if id(p) not in owners)]
        groups = self._branch(job, parents, next(iter(branches.values())), outcome, other,
                              batch=branches, sight=sight)
        if groups:
            plan.neighbours = groups

    def _leaves(self, job, base, detail, outcome, mask, plan, reserved):
        code, primary = self.leaf_target
        votes = job.deep_plan
        if (job.survey and job.expand and job.previous_deep == self.leaf_target
                and job.previous_leaves and not votes and job.promotion.epoch == detail.epoch
                and all(detail.branches.get(k) == job.promotion.branches.get(k)
                        for k, _, _ in job.previous_leaves)):
            # Reuse exactly the fitted L20 leaves, including a partial
            # group whose other octants were already fully clipped.
            plan.retain(self.source, job.pick.cell, detail, job.previous_leaves, base, reserved)
            if sum(map(len, plan.retained.values())) == len(job.previous_leaves):
                plan.leaves, plan.retained = plan.retained, {}
                plan.target = next((k for k in plan.leaves if (k[0], k[1] & 3) == self.leaf_target),
                                   job.previous_leaves[0][:2])
                reserved.extend(p for group in plan.leaves.values() for parts in group.values() for p in parts)
                return
            plan.retained.clear()
        if (job.expand and job.camera and mask is None and not job.terrain.water
                and set(plan.branches) - set(job.previous)):
            # A newly resolved foreground wall can occlude the old target.
            # Rank the actual replacement faces before spending the leaf budget.
            # At an airport or shore rely on the already clipped projection.
            from .visibility import sight
            hint = sight(job.camera, job.pick.cell, reserved, job.terrain, 0.)
            if hint and hint.hits >= 16 and hint.deep and hint.deep[0] in plan.branches:
                key, quadrant = hint.deep
                if any((key, quadrant) == (k, d & 3) for k, d in detail.deeper):
                    code, primary = key, quadrant
                    votes = hint.leaves
        quadrants = tuple(dict.fromkeys(q for q, _ in votes)) if votes else (primary,)
        slots = {}
        selected = {}
        for quadrant in quadrants:
            candidates = []
            for digit, group in plan.branches[code][1].items():
                if digit & 3 == quadrant and (nodes := detail.deeper.get((code, digit))):
                    children = matching(group, nodes)
                    if children:
                        candidates.append((digit, group, children))
            if not candidates:
                continue
            if len(candidates) > 1:
                candidates.sort(key=lambda pair: raised_area(job.pick.cell, pair[1], job.terrain, mask),
                                reverse=True)
            digit, group, children = candidates[0]
            if not votes:
                selected[digit] = children[:8]
            else:
                for node in children:
                    slots.setdefault((quadrant, int(node.path[-1]) & 3), []).append((digit, node))
        groups = plan.branches[code][1]
        if votes:
            def weight(pair):
                digit, node = pair
                return raised_area(job.pick.cell, groups[digit], job.terrain, mask, digit=int(node.path[-1]))
            for digit, node in _leaf_slots(slots, votes, weight):
                selected.setdefault(digit, []).append(node)
        for digit, children in selected.items():
            if job.deep_target != self.leaf_target:
                job.interrupted = True
                break
            group = groups[digit]
            # A distant base may have been built without a chosen L18
            # parent. The current branch has the actual L19 parent of
            # these leaves, independent of the view at initial download.
            parent = next((n for n in plan.branches[code][0].children if int(n.path[-1]) == digit), None)
            if not parent:
                continue
            leaf = replace(detail, targets=(code,), rank=0, parent=parent, start=0, stop=len(group),
                           children=tuple(children), allow_deep=job.max_level > 20)
            # Count the base, both branches and earlier leaves, including
            # pieces that the replacement could later cover.
            other = [p for p in reserved if all(p is not current for current in group)]
            result = self._branch(job, group, leaf, outcome, [*base, *other])
            if result:
                if not plan.leaves:
                    plan.target = code, digit
                plan.leaves[code, digit] = result
                reserved.extend(p for pieces in result.values() for p in pieces)

    def _branch(self, job, base, detail, outcome, reserved, *, batch=None, sight=None):
        if not detail.parent:
            outcome.refinement = "no branch"
            return None
        target = detail.targets[detail.rank]

        def check():
            self._check("cpu")
            if not self._target_visible(job) or not self.gate.clear("network", "disk", ignore_turn=True):
                job.interrupted = True
                raise Unavailable("Optional detail no longer needed")

        self.detail_target = target
        self.batch_targets = (sight, tuple(b.targets[b.rank] for b in batch.values())) if batch else ()
        try:
            check()
            if batch:
                return self.source.child_batch(job.pick.cell, base, batch, check, reserved=reserved)
            return self.source.child_groups(job.pick.cell, base, detail, check, reserved=reserved)
        except (Unavailable, Retry, ValueError, struct.error) as exc:
            outcome.fallback_reason = str(exc)[:96]
            # No refresh or separate retry for an optional branch. A provider
            # refusal and a cancelled job always propagate to the session.
            outcome.refinement = "kept base"
            return None
        finally:
            self.batch_targets = ()
            self.detail_target = None

    def _open_source(self):
        if self.source:
            return
        self.transport = Transport(
            self._read, self.gate.receive, check_cpu=lambda: self._check("cpu"),
            cancelled=lambda: self.shutdown.is_set() or self._stop_event().is_set(),
        )
        self.transport.on_denied = self.on_denied
        self.transport.stream_limit = self._streams
        self.transport.more = self._more
        self.transport.pace = self.pace
        self.transport.receiving = lambda active: self.gate.stream(active, "ahead")
        self.transport.opening = self.gate.opening
        self.source = Source(self.transport)
        self.source.between = self._between
        self.source.persistent = self.persistent

    def _receive(self, job, outcome, context, revision, parts, mask=None):
        cell, terrain = job.pick.cell, job.terrain
        mixed = None
        if job.promotion and not job.expand:
            # Promotions can be consecutive while the aircraft moves.
            # Use this view's protection order before inserting children.
            self.source.preferred = self.preferred
            detail = job.promotion
            if parts is None:
                # Only a settled close view can authorize a cold recovery.
                # Reuse every resident node and require the same source revision.
                focus = job.focus
                if not focus:
                    raise NoRefinement("View changed during recovery")
                def check():
                    self._check("cpu")
                    if (not job.focus or job.focus[0] != focus[0] or focus[0] not in detail.branches
                            or not self.gate.clear("network", "disk", ignore_turn=True)):
                        raise NoRefinement("View changed during recovery")
                self.detail_target = focus[0]
                try:
                    check()
                    if self.source.current_epoch() != detail.epoch:
                        raise NoRefinement("Source revision changed")
                    # The validated work list contains the exact epoch and
                    # masks. A new metadata walk could select a different base.
                    parts = self.source.restore(cell, detail, check)
                    outcome.recovered = True
                finally:
                    self.detail_target = None
            outcome.catalog = detail
            mixed = self._refine(job, parts, detail, outcome, mask)
            context["epoch"] = self.source.epoch
        elif self.synthetic:
            from .fixtures import boxes
            parts = boxes(cell, job.level)
        else:
            self._open_source()
            if job.side and (cell not in self.source.staged or time.monotonic() >= self.source.expires):
                # Evicted or superseded since it was scheduled. Leave it to
                # a regular job. This path never opens a request.
                raise Deferred("Coarse packets no longer resident")
            self.source.preferred = self.preferred
            # A reload invalidates the airport index and the terrain samples.
            # Reuse an empty result only after both have been rechecked. Store
            # no source bytes and keep the normal root expiry and refusal path.
            with self.filter_lock:
                prior = self.filtered.get(revision)
            if (prior and not job.promotion and prior[1] == _height_digest(terrain)
                    and prior[0] == self.source.current_epoch()):
                with self.filter_lock:
                    if revision in self.filtered:
                        self.filtered.move_to_end(revision)
                self.filtered_hits += 1
                raise _clipped(cell, job.level, self.synthetic)(
                    "No geometry after terrain and airport protection")
            if not job.side:
                self.source.companions = job.companions
            self.source.split, self.source.following = job.whole, job.following
            self._announce()
            self.source.urgent, self.source.expected = self.urgent, self.expected
            self.source.overlap = (job.level <= 16 or job.whole) and not job.side and self.stream_cap > 1
            covered = covered_blocks(cell, mask) if job.level == 18 and not job.whole else ()
            if (job.reassess or job.candidate or job.focus or covered) and job.level == 18:
                detail = Refinement(job.candidate or job.focus, allow_deep=job.max_level >= 20,
                                    preview=job.preview, covered=covered)
                if job.expand:
                    try:
                        parts = self.source.expand(cell, job.promotion, detail, lambda: self._check("cpu"))
                    except (Unavailable, ValueError, struct.error) as exc:
                        raise NoRefinement("Could not complete this source revision") from exc
                else:
                    parts = self.source.pieces(cell, job.level, lambda: self._check("cpu"), refinement=detail)
                if detail.alternatives:
                    detail.resolve_layers(parts, lambda layer: raised_area(cell, layer, terrain, mask))
                # Optional detail has its own admission and failure rules.
                self.source.companions = ()
                if (detail.branches or job.preview) and job.reassess:
                    outcome.catalog = detail
                current = detail.projected(job.focus)
                if not detail.branches:
                    outcome.refinement = "no branch"
                elif (job.texture != 2048 or current is None or
                      (detail.parent and detail.targets[detail.rank] not in job.focus)):
                    outcome.pending_detail = detail
                else:
                    mixed = self._refine(job, parts, current, outcome, mask)
            else:
                parts = self.source.pieces(cell, job.level, lambda: self._check("cpu"))
            context["epoch"] = self.source.epoch
        return parts, mixed

    def _http_time(self):
        tx = self.transport
        return tx.receiver_time() if tx else 0.

    def _protection(self, db, job):
        cell = job.pick.cell
        airport = db.mask(cell)
        return CONVERSION_VERSION, self.landmarks.protect(cell, airport) if self.landmarks else airport

    def prepare_context(self, job):
        """One terrain, water and airport check for all three paths."""
        cell = job.pick.cell
        try:
            db = self._airports(job.epoch)
            self.stage = "checking terrain"
            self._check("cpu", "disk")
            version, mask = self._protection(db, job)
        except (Unavailable, ValueError, OSError, shapely.errors.GEOSException) as exc:
            raise Protected("Cannot establish airport protection") from exc
        if mask is not None:
            # Include the source overlap accepted by the transform check.
            half_x, half_z = (edge*.6 for edge in cell.size)
            area = shapely.box(-half_x, -half_z, half_x, half_z)
            if shapely.covers(mask, area):
                raise Protected("Protected airport")
            if shapely.disjoint(mask, area):
                mask = None
        terrain = job.terrain
        context = {
            "provider": "fixture" if self.synthetic else "Google Earth",
            "grid": cell.key, "version": version, "level": job.level,
            "terrain": [round(h, 2) for h in terrain.heights],
            "water": hex(terrain.water),
            "airport": hashlib.sha256(mask.wkb if mask is not None else b"").hexdigest(),
        }
        if job.whole and job.level >= 18:
            # A quarter belongs to one fit of its area. Rebuild it for another.
            fit = b""
            if cell.level > 16:
                shared = self.alignment.quarter(job, cell)
                if shared is None:
                    raise Deferred("Waiting for the ground fit of this area")
                fit = shared.prior
            context["fit"] = hashlib.sha256(fit).hexdigest()[:16] if fit else "own"
        return context, _revision(context), mask

    def _build(self, job, outcome):
        if job.fault:
            raise job.fault
        cell, terrain = job.pick.cell, job.terrain
        context, revision, mask = self.prepare_context(job)
        if job.cached:
            rec = self.store.records.get(job.cached)
            if rec and rec.protection != (context["airport"], context["water"]):
                raise ProtectionChanged("Airport or shoreline protection changed")
            if job.promotion:
                if not rec or not rec.valid or rec.context != revision or (rec.refined and not job.previous):
                    raise NoRefinement("Base revision changed")
            elif rec and rec.context == revision and self.store.verify(job.cached):
                outcome.row = self.store.protect(job.cached)
                if outcome.row:
                    self.alignment.remember(job, cell, rec.source_epoch, rec.lift)
                    if job.whole and job.level == 18 and cell.level == 16:
                        self.alignment.settle(job, cell, rec.lift)
                    outcome.reused = True
                    outcome.origin = "session"
                    return
            if not job.promotion and rec and rec.context == revision:
                rec.valid = False
                self.store.retired.add(job.cached)
        if self.persistent:
            if self.persistent.attempt(job, outcome, context, revision):
                return True
            if job.cache_only and job.persistent_hint:
                if job.local or (job.pick.key, job.level) in self.persistent.need_pages:
                    # Metadata can arrive with the next wave. The ordinary
                    # scheduler can still validate it as soon as we are free.
                    self.persistent.paused.add((job.pick.key, job.level))
                else:
                    self.persistent.miss(job, "local_only")
                outcome.error = "PersistentMiss"
                return
        if job.cache_only:
            raise CacheMiss("No matching local revision")
        # A cheap precheck prevents large transfers into a full workspace.
        parts = None
        preflight = 52*MiB if job.level >= 18 else COARSE_RESERVATION
        if job.promotion:
            if (not self.source or not job.cached or job.level != 18 or job.texture != 2048
                    or not job.focus):
                raise NoRefinement("No eligible base")
            if (job.expand and (job.resuming or job.pick.distance > 350)
                    and not self.source.cached_base(cell, job.promotion)):
                raise NoRefinement("Base geometry no longer resident")
            if not job.expand:
                parts = self.source.cached_base(cell, job.promotion)
                if parts is None and job.closeup:
                    raise NoRefinement("Close-up base no longer resident")
                if parts is None and not job.recover:
                    raise NoRefinement("Base geometry no longer resident")
            try:
                self.store.reserve(preflight, allow_trim=False)
            except Full as exc:
                raise NoRefinement("No spare workspace for optional detail") from exc
        else:
            self.store.reserve(preflight)
        self.store.release_space(preflight)
        self.stage = "receiving"
        # A failed, superseded or refused job still consumed time. The
        # receiver is the only writer of these cumulative totals.
        # Subtract what nested side jobs have already booked on this thread.
        before_wait = getattr(self.gate, "waited_s", 0.) - self.receive_wait_s
        before_http = self._http_time() - self.receive_http_s
        before_receive = self.receiving_s
        start = time.perf_counter()
        stream = ((job.level >= 18 or job.companions) and self.stream_cap > 1 and not self.synthetic
                  and threading.current_thread() is self.thread)
        if stream:
            self.gate.stream(True)
        try:
            parts, mixed = self._receive(job, outcome, context, revision, parts, mask)
            if self.persistent and not mixed:
                outcome.identity = self.persistent.identity(job, context, revision)
        finally:
            if stream:
                self.gate.stream(False)
            nested = self.receiving_s - before_receive
            outcome.transfer_s = time.perf_counter() - start - nested
            outcome.http_s = max(0., self._http_time() - self.receive_http_s - before_http)
            outcome.wait_s = max(0., getattr(self.gate, "waited_s", 0.) - self.receive_wait_s - before_wait)
            outcome.local_s = max(0., outcome.transfer_s - outcome.http_s - outcome.wait_s)
            self.receiving_s += outcome.transfer_s
            self.receive_http_s += outcome.http_s
            self.receive_wait_s += outcome.wait_s
            self.receive_local_s += outcome.local_s
        # The network owner never writes files for a freshly decoded cell.
        # Direct calls from the offline converter tests remain synchronous.
        args = (job, outcome, context, revision, mask, parts, mixed)
        if job.side and threading.current_thread() is self.thread:
            self.land.put(args)
            return True
        if threading.current_thread() is self.thread:
            fine = job.level >= 18 and job.whole
            if fine and cell.level == 16:
                # Neighbours share the heights of their edge, so the second
                # one waits for the fit of the first. All others can go on.
                self.fitting = [j for j in self.fitting if not j.settled.is_set()]
                job.after = tuple(j.settled for j in self.fitting if _touch(j.pick.cell, cell))
                self.fitting.append(job)
            while not self.shutdown.is_set():
                try:
                    (self.fine if fine else self.ready).put(args, timeout=.05)
                    if fine:
                        job.away = True
                        self._notify()  # The receiver is free for the next model.
                    return True
                except QueueFull:
                    continue
            raise Deferred("Worker stopping")
        self._finish(*args)

    def _finish(self, job, outcome, context, revision, mask, parts, mixed):
        cell, terrain = job.pick.cell, job.terrain
        self.stage = "converting"
        self._check("cpu")
        for fitted in job.after:
            while not fitted.wait(.05) and not self.shutdown.is_set():
                self._check("cpu")
        start = time.monotonic()
        if cell.level > 16:
            profile = self.alignment.quarter(job, cell)
            if profile is None:
                raise Deferred("Waiting for the ground fit of this area")
        else:
            profile = self.alignment.begin(job, cell, context.get("epoch"))
            if self.persistent and cell.level == 16 and not profile.prior:
                self.persistent.seed(job, context, profile)

        neighbours = {(*k, d) for k, group in mixed.neighbours.items() for d in group} if mixed else ()
        ground = ()
        if (mixed and mixed.restored_neighbours and mixed.leaves and not job.previous_deep
                and not mixed.finer and not terrain.water):
            # The first L20 pass over a settled L19 window may include
            # ground alongside a tower. Rank the received groups only.
            # Full clipping, including the exact airport mask, still runs.
            mixed.weights = {(*key, digit): raised_area(cell, group, terrain, mask)
                             for key, children in mixed.leaves.items() for digit, group in children.items()}
            if any(mixed.weights.values()):
                ground = {key for key, area in mixed.weights.items() if area == 0}

        def attempt(upgraded, tags, deep):
            return convert(cell, upgraded, terrain, job.texture, protected=mask,
                           check=lambda: self._check("cpu"), added=len(tags), groups=tags, base_count=len(parts),
                           deep=deep, samples=outcome.samples if outcome.catalog else None, camera=job.camera,
                           profile=profile, neighbours=neighbours, ground=ground, lighting=not self.synthetic)

        result = mixed.fit(parts, attempt, outcome) if mixed else None
        del mixed
        if job.promotion and job.previous:
            # A newly selected area can replace a less relevant area, but a
            # failed attempt must never downgrade an already displayed model.
            if job.previous_adjacent and not set(job.previous_adjacent).issubset(outcome.adjacent):
                raise NoRefinement("Retained surrounding detail")
            if (job.closeup and (not outcome.fine_applied or
                    not set(job.previous_leaves).issubset(outcome.deep_applied))):
                raise NoRefinement("Retained displayed close-up parents")
            if job.previous_fine and (not any(len(k) == 5 for k in outcome.fine_applied) or
                                      not set(job.previous_fine).issubset(k[:4] for k in outcome.fine_applied)):
                raise NoRefinement("Retained displayed L21 detail")
            if (len(outcome.applied) < len(job.previous)
                    or (job.previous_deep and not outcome.deep)
                    or (not job.expand and set(outcome.applied) == set(job.previous)
                        and outcome.deep_target == job.previous_deep and not outcome.fine_applied)):
                raise NoRefinement("Retained displayed detail")
        if job.promotion and result is None and not job.expand:
            raise NoRefinement("Retained displayed detail")
        try:
            if result is None:
                # Keep the regular 1K budget on sparse cells. Only a dense
                # projected block may use room reserved by the scheduler.
                side = 2048 if job.atlas_room and len(parts) > 16 else job.texture
                result = self.shop.convert(
                    convert, lambda: self._check("cpu"), cell, parts, terrain, side, protected=mask,
                    synthetic=self.synthetic, camera=job.camera, profile=profile, lighting=not self.synthetic,
                    land=job.level < 18,
                    samples=outcome.samples if outcome.catalog or (
                                     job.level == 16 and job.max_level >= 19 and not self.synthetic) else None)
        except NoVisibleGeometry as exc:
            # Never remember absent coverage, bad data, failed fits or cancellations.
            if job.expand:
                raise NoRefinement("No additional visible geometry") from exc
            if not self.synthetic and not job.preview and not job.cancel.is_set():
                with self.filter_lock:
                    self.filtered[revision] = context["epoch"], _height_digest(terrain)
                    self.filtered.move_to_end(revision)
                    if len(self.filtered) > 256:
                        self.filtered.popitem(last=False)
            raise _clipped(cell, job.level, self.synthetic)(str(exc)) from exc
        del parts
        outcome.convert_s = time.monotonic()-start
        outcome.sight = result.sight
        outcome.fit_error_m = result.residual
        outcome.raw_error_m = result.raw_residual
        outcome.removed = result.removed
        self.stage = "publishing"
        self._check("disk")
        context["atlas"] = BC1_SIDES[len(result.dds)]
        if result.base_starts:
            context["base_starts"] = result.base_starts
        if job.preview:
            context["preview"] = job.preview
            context["applied"] = outcome.applied
            if outcome.deep:
                context["preview_deep"] = outcome.deep_target
        if outcome.children:
            context["level19_children"] = outcome.children
            if result.detail_starts:
                context["detail_starts"] = result.detail_starts
        if outcome.deep:
            context["level20_children"] = outcome.deep
        if outcome.fine_applied:
            context["level21_children"] = len({key[:4] for key in outcome.fine_applied})
            context["level22_children"] = sum(len(key) == 5 for key in outcome.fine_applied)
        if profile.result:
            context["ground_dm"] = profile.result.hex()
        outcome.row = self.store.write(cell, job.pick.key, job.level, result, revision, context,
                                       lambda: self._check("disk"))
        if (outcome.identity and profile.result and not outcome.children
                and not job.cancel.is_set() and outcome.row.texture == len(result.dds)+len(result.lit)
                and result.lighting_state in ("lit", "unlit", "no-helper")):
            from .cache_format import BuildReceipt
            created = int(time.time())
            outcome.receipt = BuildReceipt(outcome.identity, created, created+self.persistent.policy.lifetime,
                                           "lit" if result.lit else "unlit")
        self.alignment.remember(job, cell, context.get("epoch"), profile.result)
        if job.whole and job.level == 18 and cell.level == 16:
            self.alignment.settle(job, cell, profile.result)

    def _process(self, function, job, outcome, *args):
        try:
            if function(job, outcome, *args):
                return  # the converter now owns this result
        except (Deferred, Denied, Retry, Unavailable, Full, OSError, ValueError,
                shapely.errors.GEOSException) as exc:
            outcome.error = type(exc).__name__
            outcome.why = str(exc)[:130]
        except Exception as exc:
            outcome.error = "Invalid"
            outcome.why = f"{type(exc).__name__}: {exc}"[:130]
            log.exception("Unexpected mesh failure")
        outcome.duration = time.monotonic()-(job.begun or job.created)
        self.results.put_nowait(outcome)
        self._notify()

    def _convert_loop(self):
        while not self.shutdown.is_set():
            args = self.ready.get()
            if args is None:
                return
            self.converting = args[0]
            self._notify()  # The receiver is free for the next cell.
            try:
                self._process(self._finish, *args)
            finally:
                self.converting = None
                self.conversion_stage = "idle"
                del args

    def _lane_loop(self, queue):
        thread = threading.current_thread()
        while not self.shutdown.is_set():
            args = queue.get()
            if queue is self.fine and self.shutdown.is_set():
                self._stop_fine()
                return
            if args is None:
                return
            self.at_work[thread] = args[0]
            try:
                self._process(self._finish, *args)
            finally:
                args[0].settled.set()
                del self.at_work[thread], args

    def _never_shown(self):
        """A test for ground inside a protected airport, as far as it is known."""
        masks = {}

        def skip(cell):
            if self.airports is None:
                return False
            area = Cell.of(cell.ident & 0xffffffff)
            if area not in masks:
                try:
                    masks[area] = self.airports.mask(area)
                except (Unavailable, OSError, ValueError, shapely.errors.GEOSException):
                    masks[area] = None
            mask = masks[area]
            if mask is None:
                return False
            # In metres from the centre of the area, with south positive. Keep
            # a tenth more on each side, as the cut itself does.
            west, north, side = cell.place
            w, h = area.size
            x, z = (west+side/2-.5)*w, (north+side/2-.5)*h
            return shapely.covers(mask, shapely.box(x-.6*side*w, z-.6*side*h, x+.6*side*w, z+.6*side*h))
        return skip

    def _prepare(self):
        """Run between jobs only. A regular job cancels it through its event."""
        job = self.preparation
        if job is None or job.finished or job.cancel.is_set():
            return
        self.current = job
        self.stage = "preparing"
        self.shop.open()
        try:
            if self.airports is None:
                try:
                    # Nothing may be written before X-Plane has reported which
                    # files it still uses. Read what an earlier flight left.
                    self.airports = Airports(active_paths(self.xplane, self.mounts), self.store.index,
                                             lambda: self._check("cpu", "disk"), build=False)
                except (Unavailable, OSError, ValueError):
                    pass
            at, cells = job.at, job.cells
            if job.place and self.airports is not None:
                try:
                    if exact := self.airports.start(at, job.place):
                        at, cells = exact, Preparation.nearby(exact)
                except OSError:
                    pass
            self._open_source()
            self.gate.stream(True)
            self.source.overlap = False
            if self.source.staged and not self.source.staged.intersection(cells):
                # A new departure must have the same prefetch room as a cold start.
                self.source.clear_ahead()
            self.source.prepare(cells, lambda: self._check("cpu", "network"))
            self.prepared = max(self.prepared, len(self.staged))
            if job.preflight and not job.cancel.is_set():
                # Borrow only already admitted packet references, never the
                # receiver's mutable caches, on the optional survey thread.
                try:
                    from .building_regions import prepared
                    source = self.source
                    job.evidence = source.epoch, source.expires, prepared(source, job.cells)
                except Exception:
                    job.evidence = ()
            if job.options and not job.preflight:
                check, skip = lambda: self._check("cpu", "network"), self._never_shown()
                if ZONED:
                    # Few packets, and the first view then shows land up to its horizon.
                    self.source.prepare([c for c in land(at, job.options.far_m, 4*job.options.max_cells)
                                         if c.level < 16 or not skip(c)], check)
                # A long loading screen has time for more than the ordinary reach.
                for grow in (1., GROW) if ZONED else (1.,):
                    self.source.stock_up(around(at, cells, job.options.max_level, job.options.near_m,
                                                skip, grow), check)
        except Exception as exc:
            # Never a fault. The regular jobs repeat and report anything real.
            job.error = f"{type(exc).__name__}: {exc}"[:130]
        finally:
            self.gate.stream(False)
            self.prepared = max(self.prepared, len(self.staged))
            self.current = None
            self.stage = "idle"
            job.finished = time.monotonic()
            self._notify()

    @property
    def backlog(self):
        """Regular jobs that wait for the receiver."""
        return self.jobs.qsize()+len(self.queued)

    def _next_job(self):
        """The first queued model that has all its packets, or else the first one.

        A model without its packets takes a round trip or more. Meanwhile
        those behind it can be built, and the line brings what it needs.
        """
        while True:
            try:
                while True:
                    job = self.jobs.get(timeout=0 if self.queued else .5)
                    if job is None or job is SIDES:
                        return job
                    self.queued.append(job)
            except Empty:
                if not self.queued:
                    raise
            if not self.source:
                return self.queued.pop(0)
            # Requests need an owner, and a refusal or a fault needs a model that
            # reports it. Nothing that happens here may end this thread.
            self.current = self.queued[0]
            try:
                turn = self._turn(time.monotonic())
                if turn is None:
                    continue
                job = self.queued[turn]
            except Exception as exc:
                turn, job = 0, self.queued[0]
                job.fault = exc
            finally:
                self.current = None
            del self.queued[turn]
            return job

    def _turn(self, now):
        """Which queued model is next. None to look again after a moment."""
        self.source.land()
        if len(self.queued) < 2 or now-self.queued[0].created >= PASSED_S:
            return 0
        pending = None
        for i, job in enumerate(self.queued):
            if job.cancel.is_set() or job.cached:
                return i
            if job.persistent_hint and self.persistent and self.persistent.can_overlap((job.pick.key, job.level)):
                # A disk hit still needs live pages. Let a complete job
                # pass it, but never wait on an unrelated wave to start it.
                try:
                    self.source.plan(job.pick.cell, job.level, required_epoch=self.source.epoch, resident=True)
                except NoPage:
                    if pending is None:
                        pending = i
                    continue
                except (Unavailable, ValueError):
                    pass  # Let the job report the fault.
                return i
            if self.source.complete(job.pick.cell, job.level):
                return i
        if pending is not None:
            return pending
        # Begun now, a model would hold up all that are complete before it.
        self._announce()
        return None if self.source.feed() and self.gate.clear("cpu", "disk", "network") else 0

    def _announce(self, restoring=None):
        """Their packets come before those of any other coming model."""
        jobs = (restoring, *self.queued) if restoring else self.queued
        self.source.queued = tuple((j.pick.cell, j.level) for j in jobs
                                   if not j.cached and not j.side and not j.cache_only and not j.cancel.is_set())

    def _run(self):
        try:
            while not self.shutdown.is_set():
                if self.trim_buffers.is_set():
                    self.trim_buffers.clear()
                    with self.filter_lock:
                        self.filtered.clear()
                    self.trim_geometry.clear()
                    if self.source:
                        self.source.reset()
                elif self.trim_geometry.is_set():
                    self.trim_geometry.clear()
                    if self.source:
                        self.source.clear_geometry()
                if self.maintenance.is_set() and self.gate.clear("disk"):
                    self.maintenance.clear()
                    self.store.trim()
                if not self.audit.empty() and self.gate.clear("disk"):
                    asset = self.audit.get_nowait()
                    if not self.store.verify(asset):
                        try:
                            self.damaged.put_nowait(asset)
                        except QueueFull:
                            pass  # A failed load remains parked in the plugin.
                try:
                    job = self._next_job()
                except Empty:
                    # A veto can consume every SIDES wake-up without taking
                    # a job. Recheck the queue on the normal idle timeout.
                    if self.side_jobs.empty() or not self._lay():
                        self._prepare()
                        continue
                    job = SIDES
                if job is None:
                    break
                if job is SIDES:
                    while self._lay():
                        pass
                    continue
                if self.source:
                    self.source.companions = ()
                self.current = job
                job.begun = time.monotonic()
                try:
                    if self.converting is not None:
                        self.overlaps += 1
                    self._process(self._build, job, Outcome(job))
                finally:
                    self.current = None
                    self.stage = "idle"
        finally:
            if self.transport:
                self.cancel_ahead()
                self.transport.close()
