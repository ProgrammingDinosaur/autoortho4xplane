"""Control plane for a single simulator. No decoding on this loop."""
from collections import Counter, OrderedDict, deque
from dataclasses import replace
from heapq import nsmallest
import logging
import math
import os
from queue import Empty, Full as QueueFull
import shutil
import struct
import time

from . import protocol as wire
from .adaptive import Governor, Reach, nearby_models
from .builder import Builder, Job, MAX_SIDES, Preparation
from .coordination import LOCAL, MAX_PARALLEL as MAX_STREAMS, TTL, Gate, channel
from .demand import Demand, FILLED, MOST_MODELS, OVERLAP
from .detail import camera_space, magnified
from .elevation import bare, patched
from .geo import Cell, STEP, above, cell_width, distance, wrap
from .joins import Joins
from .options import MOST_GRAPHICS_MB, MiB, Options
from .planner import following_track, refinement_targets, surface_projection, visible_blocks, wall_view
from .rocktree import BUSY
from .scenery import BC1_SIDES, Terrain
from .store import HIGH_WATER, Store
from .visibility import same_view


log = logging.getLogger(__name__)
STATE_RETRY = .07
STATE_AGE = 1.    # A report this old still tells what there is left to load.
DETAIL_GRACE = .5  # Two normal camera intervals, confirmed by a fresh view.
AHEAD = 64  # Coarse cells whose terrain and packet may precede their own job.
TURN_REACH = 1500.  # Around the camera, scenery is needed whichever way it turns.
OPENING = 4  # The first models of a view come from packets that are already here.
# X-Plane has a long frame of its own every ten seconds. Such a frame holds back
# the loads that X-Plane has to do itself. Only slow frames in a row for this
# many seconds also stop the downloads and the builders, which are other processes.
SLOW_S = 3.
# X-Plane can refuse the ground of an area it has not loaded. Ask again after
# these seconds, and never let such areas take the line from the others.
NO_GROUND = 2., 10., 30., 60.
REPEATS = 3  # Of the MAX_GRIDS that are asked for together.
GRIDS = 2048  # Terrain grids kept. More than a plan can want at once.
FOLLOWING = 160  # Close models whose packets may come before their own job, two seconds of a fast line.
# Models that wait at the receiver. It takes the first one with all its packets,
# so that one still on its way holds up nothing.
QUEUED = 24
FILL_STALL = 2.  # Seconds without a new coarse cell before detail continues.
OPENING_QUIET = 1.5  # The base of a first pass takes at least the other half second.
# Seconds for a plan that has to give memory back. Coarser models replace the
# detail one by one meanwhile. After that, the most distant ones simply go.
# With next to nothing free, that has to be quicker.
GIVING, URGENT = 20., 5.
# Slowest and fastest texture upload per second. In recorded flights, frames
# took as long with 30 new models per second as with none.
UPLOAD_PACE = 4*MiB, 96*MiB
STARTING = 90.  # Seconds from the first valid camera of each scene.


def streams(rate):
    """Requests open at once for a limit in Mbit/s. The receiver still grows up to it."""
    return next(n for least, n in ((64, MAX_STREAMS), (24, 16), (16, 8), (8, 4), (0, 2)) if rate >= least)


class Session:
    persistent = None
    cache_problem = ""
    cache_generation = ""

    def __init__(self, root, mounts, synthetic=False, max_test_cells=0):
        self.synthetic = synthetic
        self.max_test_cells = max_test_cells
        self.options = Options()
        self.graphics = self.goal = 0  # MiB in force, and what the plan has to fit into.
        self.give_by = 0.
        self.store = Store(root, self.options.storage(0))
        self.spare_disk = None  # Bytes free at the start.
        self.gate = Gate()
        self.builder = Builder(root, mounts, self.store, self.gate, synthetic)
        self.demand = Demand(synthetic)
        self.governor = Governor()
        self.reach = Reach()
        self.sock = channel()
        self.token = os.urandom(16)
        self.peer = self.view = self.state = self.job = self.probe = None
        self.joins = Joins(self.store, self.gate, not synthetic)
        self.placed = None  # What the plugin really has. In state, joined models count as their parts.
        self.detail_ahead = None, 0., ()  # The last answer of _detail_ahead() and what it was for.
        self.finishing = None
        self.sides = {}  # Coarse models and received quarters next to the regular job.
        self.sheet_check = 0.
        self.reached = float("inf")  # Rank of the close model under way.
        self.upcoming = ()
        self.terrain = OrderedDict()
        self.no_ground = OrderedDict()  # Areas without an answer: when to ask again, and how often it failed.
        self.no_ground_last = ()
        self.cache = {}
        self.restoring = {}
        self.restored = {}  # Awaiting the final catalog grant. Keep the predecessor until then.
        self.await_publish = {}
        self.probe_id = self.seq = self.mode = 0
        self.ahead_probes = OrderedDict()  # Wanted soon: id, then cell and time
        self.asked = ()
        self.serial = 0
        self.pace, self.pace_after = UPLOAD_PACE[0], 0.
        self.frames = deque(maxlen=24)
        self.last_view = self.last_state = self.last_publish = self.last_poll = 0.
        self.last_probe = self.last_trim = self.last_budget = self.last_action = 0.
        self.start = self.scene_start = self.first_visible = self.slow_until = self.slow_since = self.began_busy = 0.
        self.first_job = self.first_ready = self.first_level18 = 0.
        self.credit = 4*MiB
        self.for_first = 0.  # Part of that credit protected from smaller uploads.
        self.allowed = set()  # Assets the plugin may have begun since its last report.
        self.reported = 0.
        self.need_publish = False
        self.start_hint, self.start_place, self.start_sure = None, {}, True
        self.buildings = None
        self.index_allowed = False
        self.photo_index = None
        self.building_error = ""
        self.merged_failures = {}
        self.unexpected = {}
        self.error_counts = Counter()
        self.fill_count, self.fill_at = -1, 0.
        self.offered = ()
        self.denied = self.problem = self.guard = ""
        self.provider_stop = {}
        self.parked = self.errors = self.skipped = self.reused = self.probe_misses = self.probe_patches = 0
        self.detail_lost_at = None
        self.turn_origin = None
        self.recent_angles = deque(maxlen=6)
        self.turn_at = 0.
        self.turns = 0
        self.active_refined = self.refined = self.refinement_fallbacks = 0
        self.first_refined = self.first_deep = 0.
        self.detail_targets = self.detail_reduced = self.detail_ineligible = 0
        self.detail_saved = self.detail_promotions = self.detail_no_branch = self.view_restores = 0
        self.last_promotion_failure = ""
        self.last_fallback = ""
        self.multiple_refinements = 0
        self.outside_cancels = self.detail_cancels = 0
        self.job_start_bytes = self.bytes_before_cancel = 0
        self.last_metrics = {}
        self.active_atlases = {}
        self.last_nonempty_atlases = {}
        self.peak_confirmed_active = self.peak_confirmed_refined = 0
        self.peak_deep = self.active_deep = self.deep = self.clipped = self.recovered = 0
        self.peak_l21 = self.peak_l22 = self.active_l21 = self.active_l22 = 0
        self.first_l21 = self.first_l22 = 0.
        self.cold_misses = self.reassessed = 0
        self.recovery_after = 0.
        self.resume_after = 0.
        self.resume_count = self.resumed_promotions = 0
        self.last_target = {}
        self.stopping = False
        self.failure_ids = set()
        self.withdrawn = set()
        self.last_failure_count = 0
        self.test_keys = set()
        self.rank_after = 0.
        self.slowest_plan = self.last_plan = 0.
        self.generation = 0
        self._announce()

    def enable_cache(self, parent, amount, policy, *, exclude=(), edition=""):
        """The parent supplies a fixed budget for this worker's lifetime."""
        if self.persistent or amount <= 0 or not policy.enabled or self.synthetic:
            return
        try:
            from .persistent import PersistentCache
            self.persistent = self.builder.persistent = PersistentCache(
                self.builder, parent, amount, policy, exclude=exclude, edition=edition)
        except (ImportError, OSError, ValueError, RuntimeError) as exc:
            self.cache_problem = "Saved 3D disabled ("+type(exc).__name__+")"
            log.warning(self.cache_problem)

    def _eligible_restore(self, job):
        pick = self.demand.picks.get(job.pick.key)
        if (not pick or job.cancel.is_set() or job.epoch != self.generation or self.denied
                or self.stopping or (job.pick.key, job.level) in self.demand.no_room):
            return False
        if job.level >= 18:
            if pick.level < job.level or job.level > self.options.max_level:
                return False
            if pick.texture < job.texture or (job.atlas_room and not self._atlas_room(pick)):
                return False
        return True

    def _announce(self):
        wire.atomic(self.store.root / "endpoint.bin",
                    wire.ENDPOINT.pack(wire.ENDPOINT_MAGIC, self.token, self.sock.getsockname()[1], os.getpid()))

    @property
    def cleared(self):
        # A prior hide can have released everything before the user closes
        # X-Plane. A later stop command does not invalidate that exact ACK.
        return bool(self.state and self.mode == wire.CLEAR and self.state.applied == self.seq
                    and self.state.epoch == self.generation and not self.state.pinned)

    def _cancel(self):
        if self.persistent:
            for job in self.restoring.values():
                self.gate.cancel(job.cancel)
        for job in (self.job, self.finishing, *self.sides.values()):
            if job:
                self.gate.cancel(job.cancel)
        self.probe = None
        self.ahead_probes.clear()
        self.builder.cancel_ahead()

    def _project(self, pick, samples, hint, fallback):
        focus, deep, reach = surface_projection(self.view, pick, samples, fallback, self.options.max_level)
        if (hint and pick.level == 18 and pick.texture == 2048 and pick.distance <= 350
                and same_view(hint.view, self.view)):
            focus = tuple(dict.fromkeys(hint.focus+focus))
            deep, reach = hint.deep, hint.reach
        return focus, deep, reach

    def _coarse_targets(self, pick):
        fallback = refinement_targets(self.view, pick)
        hint = self.demand.coarse_samples.get(pick.key)
        row = self.demand.ready.get(pick.key)
        if hint and row and row.asset == hint[0] and pick.key in self.demand.validated:
            if not fallback and pick.distance > 350 and self.options.max_level >= 20:
                fallback = self.demand.walls(pick, row)[1]
            return self._project(pick, hint[1], hint[2], fallback)[:2]
        return fallback, ()

    @staticmethod
    def _resumable(pick, history):
        """Finish this building in the cautious period after an imagery load?

        A large one whose quick first pass is on screen may be further away.
        It takes no more than the ordinary passes that run in this period.
        """
        started = history and history.detail.preview and pick.distance <= 350 and pick.share >= .1
        return bool(started or (pick.distance <= 180 and pick.share >= .05))

    def _focus(self, pick, *, resuming=False):
        # The startup texture exception never buys additional network work.
        history = self.demand.detail_history.get(pick.key)
        resume = resuming and self.governor.resume_detail and self._resumable(pick, history)
        if (self.options.max_level < 19 or self.synthetic or (self.governor.state != "normal" and not resume)
                or self.view.used_mb > self.graphics*.7 or self.governor.p95 > 40
                or not self.gate.clear("cpu", "disk", "network", ignore_turn=True)):
            return ()
        if not history:
            return self._coarse_targets(pick)[0]
        # Reuse the scores between camera datagrams. Never cache admission.
        old = history.projection
        # A sparse L16 model can miss an entire street. Recheck the fitted
        # L18 walls on a warm, unrefined block without re-fetching its base.
        # During a fly-in, let a broad bank of walls ahead earn its first
        # L19 pass before a single roof footprint spans 256 pixels. Keep
        # the existing cap and require actual, warm wall samples.
        middle = (350 < pick.distance <= 1200 and pick.texture == 2048 and pick.share >= .01
                  and self.options.max_level >= 20 and not history.cold and not history.applied
                  and (not self.demand.planner.forecasting
                       or (pick.share >= .05 and following_track(self.view))))
        if not old or old[0] is not self.view or old[1] != pick or old[4:] != (middle,):
            fallback = refinement_targets(self.view, pick)
            if middle and not fallback:
                fallback = wall_view(self.view, pick, history.samples)[1]
            focus, deep, history.projected_level = self._project(
                pick, history.samples, history.sight, fallback)
            history.holding = False
            if (self.options.max_level > 20 and history.fine and history.sight and history.deep
                    and pick.texture == 2048 and pick.distance <= 350 and pick.level == 18):
                tracked = history.sight.tracked_level(self.view, pick.cell)
                if tracked:
                    # A different centre estimate cannot displace visible
                    # L21/L22 surfaces while the camera is closing on them.
                    history.holding = True
                    history.projected_level = tracked
                    focus = tuple(dict.fromkeys((history.deep[0],) + focus))
                    deep = history.deep
            history.projection = self.view, pick, focus, deep, middle
        return history.projection[2]

    def _deep_target(self, history):
        if not history or not history.projection or self.options.max_level < 20:
            return ()
        target = history.projection[3]
        if (history.detail.preview and history.deep and not history.detail.work
                and history.deep[0] in history.projection[2]):
            # For a verified partial loaded from disk, the plan and masks
            # will be reconstructed against the same live source revision.
            return history.deep
        if target and any((code, digit & 3) == target for code, digit in history.detail.deeper):
            return target
        return ()

    def _preview_target(self, pick, focus):
        """Spend one of the two close branch slots on depth when well supported."""
        if not focus or self.options.max_level < 20 or pick.distance > 180:
            return ()
        coarse = self.demand.coarse_samples.get(pick.key)
        row = self.demand.ready.get(pick.key)
        if not coarse or not row or row.asset != coarse[0] or pick.key not in self.demand.validated:
            return ()
        sight = coarse[2]
        if (sight and sight.hits >= 16 and sight.deep and sight.deep[0] == focus[0]
                and same_view(sight.view, self.view)):
            return sight.deep
        return ()

    def _frame(self, job):
        """Fill at most the current screen on a settled, dry, near view.

        A small visible sliver can be finished with its first preview. For
        larger areas keep the two-branch first pass quick. Permit at most
        one bounded widening, then expand to a full cell after a turn.
        """
        if (not job.camera or not job.focus or job.terrain.water or job.resuming
                or self.demand.planner.forecasting or self.turn_origin is not None
                or job.deep_target != job.previous_deep):
            return
        if job.expand:
            first = job.promotion.preview
            if len(first) > 2:
                return
        elif job.preview and not job.deep_plan:
            first = job.preview
        else:
            return
        blocks = visible_blocks(job.camera, job.pick.cell, job.terrain)
        if not blocks:
            return
        wanted = tuple(dict.fromkeys(first+job.focus[:2]+blocks))
        if len(wanted) <= (12 if job.expand else 5) and (not job.expand or len(wanted) > len(first)):
            job.preview = wanted
            job.framed = job.camera

    def _track_turn(self, v, now):
        """Ignore ordinary flight, jitter and changes of scenery generation."""
        old = self.view
        if (not old or v.epoch != old.epoch or not v.moving or not old.moving
                or now - self.last_view > 2):
            self.turn_origin = None
            self.recent_angles.clear()
            return

        def angle(previous):
            return max(abs(wrap(v.heading - previous.heading)), abs(v.pitch - previous.pitch))

        # A pan can span two samples without a single large jump. Use a
        # smaller exit threshold so a slowing pan cannot release work early.
        self.recent_angles.append((old, self.last_view))
        while self.recent_angles and now-self.recent_angles[0][1] > .6:
            self.recent_angles.popleft()
        sample = self.recent_angles[0] if self.recent_angles else None
        threshold = max(10, min(25, v.fov / 4))
        # A quick placement acknowledgement halves the normal interval.
        # Keep the same pan speed and observation period at either cadence.
        motion = threshold / 3 * min(1., max(.5, (now-self.last_view)*4))
        step = angle(old)
        if self.turn_origin:
            if angle(self.turn_origin) <= 5:
                self.turn_origin = None
                self.recent_angles.clear()
            elif step >= motion:
                self.turn_at = now
            elif now - self.turn_at >= DETAIL_GRACE:
                self.turn_origin = None
                self.recent_angles.clear()
            return
        if step >= threshold:
            self.turn_origin = old
        elif step >= motion and sample and angle(sample[0]) >= threshold:
            self.turn_origin = sample[0]
        if self.turn_origin:
            self.turns += 1
            if not self._any_heading():
                self.gate.pause_starts(True)
            self.turn_at = now

    def _any_heading(self):
        """A turn cannot make the current work useless. With no work, choose some."""
        return bool(self.demand.zone) or self.demand.splitting and (
            self.job is None or (self.job.whole and self._near(self.job.pick) and self.detail_lost_at is None))

    def _near(self, pick):
        """Real distance. That of a quarter is a rank."""
        home = self.demand.picks.get(pick.key & 0xffffffff, pick)
        return home.distance <= TURN_REACH

    def _review_work(self, now):
        if self.persistent:
            for job in self.restoring.values():
                if not self._eligible_restore(job):
                    self.gate.cancel(job.cancel)
        # Cancel stale jobs before waking a held request on a settled view.
        if self.finishing and self.finishing.pick.key not in self.demand.picks:
            self.gate.cancel(self.finishing.cancel)
        for key, job in self.sides.items():
            if key not in self.demand.picks:
                self.gate.cancel(job.cancel)
        self._review_job(now)
        if self.job and self.job.camera is not None and self.builder.stage == "receiving":
            self.job.camera = self.view
        turning = self.turn_origin is not None
        hold = (turning and not self._any_heading()) or (
            self.detail_lost_at is not None and self.job is not None and not self.job.cancel.is_set())
        if (self.job and self.job.texture == 2048
                and (self.job.candidate or self.job.focus or self.job.promotion or self.job.reassess)
                and self.builder.stage == "receiving" and not self.job.cancel.is_set() and not hold):
            target = self.demand.picks.get(self.job.pick.key)
            self.job.focus = self._focus(target, resuming=self.job.resuming) if target else ()
            if self.job.survey and (self.demand.planner.forecasting
                                    or not same_view(self.job.survey.view, self.view)):
                self.job.survey = None
            if self.job.preview and not self.job.expand and self.job.deep_plan:
                # Recovery can end while the first pass is in progress.
                # The coarse projection reserves a slot but cannot authorize
                # any L20 transfer until _focus admits optional work.
                deep = self._preview_target(target, self.job.focus)
                if not deep or deep[0] != self.job.preview[0]:
                    self.job.deep_target = ()
                else:
                    self.job.deep_target = deep
            elif self.job.deep_target:
                history = self.demand.detail_history.get(self.job.pick.key)
                deep = self._deep_target(history)
                if not self.job.focus or self.job.deep_target != deep or self.options.max_level < 20:
                    self.job.interrupted = True
                    self.job.deep_target = ()
        if self.gate.starts_paused != hold:
            self.gate.pause_starts(hold)
            self.rank_after = 0.

    def _review_job(self, now):
        """A retained base can stay in the plan long after detail stops being useful."""
        demand = self.demand
        if self.probe:
            pick, level, _ = self.probe
            target = demand.picks.get(pick.key)
            if target is None or (target.level < level and pick.key in demand.validated):
                self.probe = None
        for serial, (pick, _) in list(self.ahead_probes.items()):
            if pick.key not in demand.picks:
                del self.ahead_probes[serial]

        job = self.job
        if job is None or job.cancel.is_set():
            return
        key = job.pick.key
        target = demand.picks.get(key)
        if target is None:
            self.outside_cancels += 1
        else:
            # Never interrupt protection checks on an inherited revision.
            # Finish local reuse and already downloaded conversions. A quick
            # turn back should also keep the work already in progress.
            base = demand.ready.get(key)
            if (job.level != 18 or target.level == 18 or job.cache_only or
                    not base or (base.level != 16 and not job.promotion) or key not in demand.validated or
                    self.builder.stage != "receiving"):
                self.detail_lost_at = None
                return
            if self.detail_lost_at is None:
                self.detail_lost_at = now
                return
            if now - self.detail_lost_at < DETAIL_GRACE:
                return
            self.detail_cancels += 1
        self.gate.cancel(job.cancel)
        # Count bytes already received, including potentially reusable work.
        # This is neither a discarded byte count nor a savings estimate.
        self.bytes_before_cancel += self.builder.network[1] - self.job_start_bytes

    def _new_view(self, v, addr, now):
        if self.view:
            same = v.epoch == self.view.epoch
            if same and (addr != self.peer or v.seq <= self.view.seq):
                return False
            if not same and addr != self.peer and now-self.last_view < 2:
                return False
            if not same and addr == self.peer and v.seq <= self.view.seq:
                return False
        else:
            same = False
        self._track_turn(v, now)
        if not same:
            self._cancel()
            self.demand.invalidate()
            self.store.begin_epoch()
            if self.persistent and self.generation:
                self.persistent.reset()
                self.restored.clear()
            self.joins.reset()
            self.state = self.placed = None
            self.active_atlases.clear()
            self.active_refined = self.active_deep = self.active_l21 = self.active_l22 = 0
            self.terrain.clear()
            self.no_ground.clear()
            self.failure_ids.clear()
            self.withdrawn.clear()
            self.generation = v.epoch
            self.last_failure_count = v.failures
            self.need_publish = True
            self.mode = -1
            self.offered = ()
            self.began_busy = 0.
            self.governor = Governor(resumed_at=now)
            self.reach = Reach()
            self.rank_after = self.scene_start = 0.
            self.test_keys.clear()
        if v.frame_ms > 50:
            if now >= self.slow_until:
                self.slow_since = now
            self.slow_until = now + (2. if v.frame_ms > 100 else .6)
        if v.moving and not self.scene_start:
            self.scene_start = now
            self.start = self.start or now
        self.view, self.peer, self.last_view = v, addr, now
        return True

    def _state(self, now):
        v = self.view
        if (not v or not v.snapshot or now-self.last_state < STATE_RETRY or
                (self.state and self.state.revision == v.snapshot)):
            return
        self.last_state = now
        try:
            state = wire.State.read(self.store.root / "state.bin", self.token)
        except (OSError, ValueError, struct.error):
            return
        if (state.epoch != v.epoch or state.revision != v.snapshot or state.applied != v.applied
                or state.applied > self.seq or len(state.active) != v.active
                or len(state.pending) != v.pending):
            return
        if self.state and (state.applied < self.state.applied or state.revision <= self.state.revision):
            return
        inherited = self.persistent and bool(self.store.unclaimed)
        self.store.reconcile(state)
        if (inherited and not self.store.draining
                and self.store.used + self.store.reserved < self.store.limit * HIGH_WATER):
            # Give verified returns one normal maintenance interval to claim
            # old folders. New reservations can still trim under pressure.
            self.last_trim = now
        if state.failed:
            self.joins.failed(state.failed.values())
        self.reported = now
        self.placed, state = state, self.joins.expand(state)
        self.withdrawn.intersection_update(state.active.values())
        self.demand.adopt(state, self.store.records)
        self.active_atlases.clear()
        self.active_refined = self.active_deep = self.active_l21 = self.active_l22 = 0
        for key, asset in state.active.items():
            rec = self.store.records.get(asset)
            if rec and rec.valid:
                self.cache[key, rec.row.level] = asset
                if key in state.waiting:
                    continue
                if self.persistent:
                    self.persistent.shown(asset)
                shown = max(rec.row.level, getattr(rec, "displayed_level", 0))
                if shown >= 20:
                    self.active_deep += 1
                    fine = shown
                    if fine >= 21:
                        self.active_l21 += 1
                        if self.start and not self.first_l21:
                            self.first_l21 = max(.001, now-self.start)
                    if fine == 22:
                        self.active_l22 += 1
                        if self.start and not self.first_l22:
                            self.first_l22 = max(.001, now-self.start)
                    if self.start and not self.first_deep:
                        self.first_deep = max(.001, now - self.start)
                if shown >= 19:
                    self.active_refined += 1
                    if self.start and not self.first_refined:
                        self.first_refined = max(.001, now - self.start)
                if self.start and rec.row.level >= 18 and not self.first_level18:
                    self.first_level18 = max(.001, now-self.start)
                side = str(BC1_SIDES.get(rec.row.texture, "unknown"))
                self.active_atlases[side] = self.active_atlases.get(side, 0) + 1
        # The final report may arrive after CLEAR has removed every instance.
        # Preserve only bounded counts from validated plugin snapshots.
        self.peak_deep = max(self.peak_deep, self.active_deep)
        self.peak_l21 = max(self.peak_l21, self.active_l21)
        self.peak_l22 = max(self.peak_l22, self.active_l22)
        self.peak_confirmed_active = max(self.peak_confirmed_active, len(state.active)-len(state.waiting))
        self.peak_confirmed_refined = max(self.peak_confirmed_refined, self.active_refined)
        if self.active_atlases:
            self.last_nonempty_atlases = self.active_atlases.copy()
        if state.active and not self.first_visible and self.start:
            self.first_visible = max(.001, now-self.start)
            log.info("First active scenery %.3f s after valid camera", self.first_visible)
        if v.failures > self.last_failure_count:
            self.last_failure_count = v.failures
            self.problem = "X-Plane could not load an object"
            # Retry scheduling is owned by XPLM's host. A failed callback
            # alone is not evidence of a damaged file.
            self.failure_ids.intersection_update(state.failed.values())
            for asset in state.failed.values():
                if asset not in self.failure_ids:
                    try:
                        self.builder.audit.put_nowait(asset)
                    except QueueFull:
                        break
                    self.failure_ids.add(asset)
        self.state = state
        self.rank_after = 0.

    def _heights(self, data, addr):
        if addr != self.peer:
            return
        magic, session, serial, epoch, flags, *h = wire.HEIGHTS.unpack(data)
        if magic != b"APH1" or session != self.token or epoch != self.generation:
            return
        if self.probe and serial == self.probe_id:
            pick, level, _ = self.probe
            self.probe = None
        elif serial in self.ahead_probes:
            pick, _ = self.ahead_probes.pop(serial)
            level = pick.cell.level
        else:
            return
        found = patched(h, flags)
        if found is None:
            self.problem = "Waiting for loaded X-Plane terrain"
            self._no_ground(pick, level, time.monotonic(), sum(flag not in (1, 2) for flag in flags))
            return
        h, wet = found
        self.no_ground.pop(pick.key, None)
        self.probe_patches += not all(flags)
        self.terrain[pick.key] = Terrain(bare(h, wet), wet)
        self.terrain.move_to_end(pick.key)
        while len(self.terrain) > GRIDS:
            # The oldest grids belong to the start of the flight. If the aircraft
            # is still there, its quarters need them for every new model.
            spare = next((key for key in self.terrain if key not in self.demand.picks), None)
            self.terrain.pop(spare if spare is not None else next(iter(self.terrain)))

    def _no_ground(self, pick, level, now, points=0):
        """X-Plane has no ground there yet. Leave the line to other areas for a while."""
        self.probe_misses += 1
        self.no_ground_last = f"{pick.key:x}", points, round(pick.distance)
        tries = self.no_ground.pop(pick.key, (0., 0))[1]
        self.no_ground[pick.key] = now+NO_GROUND[min(tries, len(NO_GROUND)-1)], tries+1
        while len(self.no_ground) > 4096:
            self.no_ground.popitem(last=False)
        self.demand.failure(pick.key, level, "terrain", now)

    def _grounded(self, key):
        """Nothing is known against its ground. Packets of the others would wait in memory for nothing."""
        return (key & 0xffffffff if key >> 32 >= 256 else key) not in self.no_ground

    def _groundless(self, key, now):
        """The ground of this area, or of the area around this quarter, was refused a moment ago."""
        return bool(self.no_ground) and self.no_ground.get(
            key & 0xffffffff if key >> 32 >= 256 else key, (0.,))[0] > now

    def _send(self, data):
        try:
            self.sock.sendto(data, self.peer)
        except OSError:
            pass

    def _ask_terrain(self, now):
        """Tell the plugin every grid still wanted. It works through them in order."""
        wanted = [(self.probe_id, *self.probe)] if self.probe else []
        wanted.extend((serial, pick, pick.cell.level, began) for serial, (pick, began) in self.ahead_probes.items())
        for serial, pick, level, began in tuple(wanted):
            if now-began <= 7:
                continue
            self.problem = "Terrain probe timed out"
            self._no_ground(pick, level, now)
            wanted = [w for w in wanted if w[0] != serial]
            if not self.ahead_probes.pop(serial, None):
                self.probe = None
        asked = tuple(w[0] for w in wanted)
        if wanted and (now-self.last_probe >= 1. or not set(asked) <= set(self.asked)):
            self._send(wire.probes(self.token, self.generation, [
                (serial, pick.cell.lat, pick.cell.lon, pick.cell.height/2, pick.cell.width/2)
                for serial, pick, _, _ in wanted]))
            self.last_probe, self.asked = now, asked

    def _want_terrain(self, pick, level, now):
        """Make this the first grid. It may already be on its way."""
        for serial, (other, began) in self.ahead_probes.items():
            if other.key == pick.key:
                del self.ahead_probes[serial]
                self.probe_id, self.probe = serial, (pick, level, began)
                return
        self.serial += 1
        self.probe_id, self.probe = self.serial, (pick, level, now)
        while len(self.ahead_probes) >= wire.MAX_GRIDS:
            self.ahead_probes.popitem()  # The furthest one can ask again.

    def _budget(self, now):
        v = self.view
        if not v:
            return "Waiting for the X-Plane plugin"
        if self.stopping or not self.options.enabled or not self.options.show_models:
            return "Models hidden"
        if now-self.last_view > 2:
            return "Camera updates interrupted"
        if not v.moving:
            return "Waiting for X-Plane scenery"
        if not self.state:
            return "Checking X-Plane object ownership"
        if now-self.gate.stamp > TTL:
            return "Waiting for AutoOrtho"
        if now < self.slow_until and now-self.slow_since >= SLOW_S:
            return "Protecting simulator frame time"
        if not self.graphics:
            return "Graphics budget unavailable"
        return ""

    def _display(self, now):
        v = self.view
        # The native loader takes the first eligible catalog row under
        # the grant. Bound the grant itself to that upload instead of
        # charging for a large atlas elsewhere in the queue.
        interval = max(0., now-self.last_budget)
        # Views come every eighth of a second while something is loading.
        most = max(4*MiB, min(wire.MAX_GRANT, int(self.pace/6)))
        earned = min(most, interval*self.pace)
        balance = self.credit + earned
        # Preserve a partially paid atlas across pending loads and vetoes.
        # Idle time alone can only fill the ordinary per-view allowance.
        self.credit = min(max(most, self.credit), balance)
        self.last_budget = now
        amount = allowed = 0
        service = getattr(self, "buildings", None)
        refresh = service.command(v, now) if service and service.pending else None
        # Let a final in-flight model settle before an airport refresh. This
        # does not stop downloads, conversion, terrain or satellite imagery.
        held = service and now < service.hold_until
        slots = 0 if refresh or held else self._slots(v, now) - v.pending
        # The report is a file and changes with every load. While models stream
        # in it is often a step behind the view. The plugin chooses by itself
        # under the total, so only what it was allowed since then must be known.
        exact = self.state and self.state.revision == v.snapshot
        if exact:
            self.allowed.clear()
        if (not self.guard and now >= self.slow_until and slots > 0 and self.mode == wire.SHOW and self.state
                and (exact or now-self.reported < STATE_AGE) and self.gate.clear("disk")):
            waiting = [row for row in self.offered
                       if self.placed.active.get(row.key) != row.asset and row.asset not in self.allowed and
                       row.key not in self.placed.pending and row.key not in self.placed.warming and
                       v.used_mb*MiB + row.weight <= self.graphics*MiB]
            # X-Plane refused these. A later attempt must not hold up the rest.
            if self.placed.failed:
                waiting.sort(key=lambda row: self.placed.failed.get(row.key) == row.asset)
            chosen = []
            if waiting:
                # A joined atlas can exceed the whole slow allowance. Only
                # that one upload can use the extra bytes, never a batch.
                limit = max(most, min(waiting[0].texture, wire.MAX_GRANT))
                self.credit = min(limit, balance)
            if waiting and waiting[0].texture <= self.credit:
                self.for_first = 0.
                # The plugin takes rows in the same order under the total.
                for row in waiting:
                    if len(chosen) < slots and amount+row.texture <= self.credit:
                        amount += row.texture
                        chosen.append(row)
            elif waiting:
                # Reserve half the incoming bytes for the first row. Even a
                # continuous stream of small models cannot delay it forever.
                self.for_first = min(self.credit, self.for_first + earned/2)
                spare = min(most, self.credit - self.for_first)
                for row in waiting[1:]:
                    if row.texture <= spare:
                        chosen.append(row)
                        amount = row.texture
                        break
            allowed = len(chosen)
            self.allowed.update(row.asset for row in chosen)
            self.credit -= amount
        grant = wire.GRANT.pack(b"APG1", self.token, v.seq, self.generation,
                               self.seq if self.mode >= 0 else 0, min(30000, self.options.far_m*7//5),
                               amount, self.graphics, allowed)
        self._send(grant)
        if refresh:
            self._send(refresh)

    def _stream_cap(self, rate):
        """Requests that may be open at once for this limit in Mbit/s.

        Frame times do not count here. Two streams for five seconds after each
        long frame of X-Plane were almost half of a flight over Mexico City.
        The gate already stops all transfers for a resource that is short.
        """
        if self.guard or self.governor.level or self.view is None or rate < 4:
            return 1
        if rate >= 16 and (self.demand.splitting or self.view.used_mb <= self.graphics*.7):
            return streams(rate)
        return 4 if rate >= 8 else 2

    def _slots(self, v, now):
        """Loads X-Plane may hold at once. Follow its frames, one view at a time.

        Start with two slow uploads. Speed up while the slowest frame of
        each interval stays close to the usual one. One uneven frame returns
        to the start. An upload is only useful if nobody notices it.
        """
        slow, fast = UPLOAD_PACE
        known = len(self.frames) >= 4
        usual = sorted(self.frames)[len(self.frames)//2] if known else v.frame_ms
        if v.frame_ms > 0:
            self.frames.append(v.frame_ms)
        # Nobody notices a single 20 ms frame while the scenery appears, but
        # each of them cost a second of loading. Over London 27 in a minute.
        mild = Reach.SMOOTH if self.scene_start and now-self.scene_start < STARTING else 0.
        if self.guard or self.governor.level or v.frame_ms > max(1.5*usual, usual+8, mild):
            self.pace, self.pace_after = slow, now+1.
        if now < self.pace_after:
            return 1
        if known and v.frame_ms <= 1.2*usual+2:
            self.pace = min(fast, self.pace*1.4)
        return min(wire.MAX_LOADS, 2 + int(self.pace/(8*MiB)))

    def _review_restored(self):
        """Stale work must never be offered to the SDK after a delayed grant."""
        for key, (job, entry, prior) in list(self.restored.items()):
            if self.await_publish.get(key) != entry.asset:
                self.restored.pop(key)
                continue
            if self._eligible_restore(job) and self.persistent.valid(entry):
                continue
            self.store.release(self.await_publish.pop(key))
            self.restored.pop(key)
            if self.cache.get(entry.tag) == entry.asset:
                self.cache.pop(entry.tag)
            if self.demand.ready.get(key) and self.demand.ready[key].asset == entry.asset:
                self.demand.ready.pop(key)
                self.demand.validated.discard(key)
                if prior and prior.asset in self.store.records and self.store.records[prior.asset].valid:
                    self.demand.ready[key] = prior
                    self.demand.validated.add(key)
                if not prior or prior.level < 18:
                    self.demand.fitted.discard(key)
            self.persistent.superseded(entry)
            self.rank_after = 0.

    def _catalog(self, now):
        """Give back the slots that joined models save on screen."""
        demand, joins = self.demand, self.joins
        joins.fresh = False
        demand.saved = joins.savings()
        # A change of detail or memory pressure may break up a group.
        # Price that change before publication. Select again by priority
        # rather than cutting the end off a family of quarters.
        for attempt in range(3):
            chosen = demand.rows(self.graphics, self.state.active, self.store.records)
            rows = joins.arrange(chosen, demand.settled, now, self.graphics*MiB,
                                 demand.filled, wait=attempt < 2, places=max(0, MOST_MODELS-len(joins.active)))
            if len(rows) <= MOST_MODELS:
                break
            # If selection itself breaks another group, the last pass
            # budgets every single and skips holds on the previous plan.
            demand.saved = max(0, len(chosen)-len(rows)) if not attempt else 0
        if demand.zone and joins.assets:
            rows = self._land_order(rows)
        return chosen, rows

    def _land_order(self, rows):
        """Use a distant base's load slot for several empty cells when possible.

        A ready block can break up as soon as one member gets more detail.
        Only rearrange new coarse land. Keep close cells, detail and exchanges
        in their catalog positions, including joins that just save places.
        """
        near = max(3000, self.options.near_m)
        active = self.state.active
        picks = self.demand.picks

        def distant(key):
            pick = picks.get(key)
            # A successor can still be warming under a parent or replacing
            # quarters. It must keep its place until the exchange finishes.
            return (pick and pick.zone > near and pick.distance > near and key not in active
                    and key not in self.demand.under and key not in self.state.warming
                    and key not in self.state.pending and not any(k in active for k in above(key)))

        slots, blocks, singles = [], [], []
        for i, row in enumerate(rows):
            if row.level != 16 or row.asset in self.joins.begun:
                continue
            whole = self.joins.assets.get(row.asset)
            if whole:
                if len(whole.parts) < 4 or not all(map(distant, whole.parts)):
                    continue
                blocks.append(row)
            elif distant(row.key):
                singles.append(row)
            else:
                continue
            slots.append(i)
        if not blocks or not singles:
            return rows
        ordered = list(rows)
        for i, row in zip(slots, blocks + singles):
            ordered[i] = row
        return tuple(ordered)

    def _publish(self, now):
        if not self.state:
            return
        zero = not self.graphics and self.give_by > 0 and 0 <= now-self.gate.stamp < TTL
        expired = zero and now >= self.give_by
        if not self.need_publish and not (expired and self.mode != wire.CLEAR):
            # With nothing left to build, no result ends the wait of a sheet
            # or of finished neighbours.
            if not self.joins.fresh:
                if now-self.sheet_check < 1. or not (self.joins.waiting or self.demand.overdue()):
                    return
                self.sheet_check = now
            self.need_publish = True
        interval = .125 if self.await_publish and self.state.applied == self.seq else .25
        if now-self.last_publish < interval:
            return
        if self.persistent and self.restored:
            self._review_restored()
        hidden = self.stopping or not self.options.enabled or not self.options.show_models
        if hidden or expired:
            mode, rows = wire.CLEAR, ()
            self.store.kept = frozenset()
        elif (zero and now >= self.give_by-1. and self.mode == wire.SHOW and self.view.moving
              and now-self.last_view <= 2 and self.placed.revision == self.view.snapshot):
            # Give distant models a second to leave before clearing the rest.
            rows = tuple(nearby_models(self.view, self.placed, self.store.records, self.options.near_m))
            if not rows:
                self.need_publish = False
                return
            mode = wire.SHOW
        elif self.guard or (getattr(self, "buildings", None) and now < self.buildings.hold_until):
            return  # The second one takes a moment and compares what is on display.
        else:
            chosen, rows = self._catalog(now)
            self.store.kept = self.joins.pins(chosen, rows)
            self.demand.workspace(chosen, self.store.records, self.joins.needed, self.store.limit)
            self.store.exchanges = frozenset(self.demand.releasing.items())
            mode = wire.SHOW if rows else (wire.CLEAR if self.withdrawn else wire.HOLD)
        if rows != self.offered or mode != self.mode:
            seq = self.store.last_offer + 1
            body = wire.catalog(self.token, seq, self.generation, mode, rows)
            self.store.offer(seq, rows)
            try:
                wire.atomic(self.store.root / "catalog.bin", body)
            except OSError:
                self.problem = "Cannot publish to the simulator output folder"
                self.last_publish = now
                return
            self.seq, self.offered, self.mode = seq, rows, mode
            self.last_publish = now
        # Logical candidates stop pinning only after a complete successful
        # publication. Store.offer persists the files until explicit release.
        for key, asset in self.await_publish.items():
            self.store.release(asset)
        self.await_publish.clear()
        if self.persistent:
            self.restored.clear()
        if not hidden and not zero:
            self.demand.ready = dict(chosen)
            self.demand.validated.intersection_update(self.demand.ready)
        self.need_publish = False

    def _collect(self):
        while True:
            try:
                damaged = self.builder.damaged.get_nowait()
            except Empty:
                break
            if self.persistent:
                self.persistent.damaged(damaged)
            rec = self.store.records.get(damaged)
            if rec:
                rec.valid = False
                self.store.retired.add(damaged)
                if rec.row is None:
                    continue
                tag = rec.row.key, rec.row.level
                if self.cache.get(tag) == damaged:
                    self.cache.pop(tag)
                if self.demand.ready.get(rec.row.key) == rec.row:
                    self.demand.validated.discard(rec.row.key)
                    self.demand.ready.pop(rec.row.key)
                    self.need_publish = True
                self.rank_after = 0.
        # At most one additional, independently admitted cell can overlap
        # OBJ/DDS conversion. Never let a new result displace its predecessor.
        finishing = getattr(self, "finishing", None)
        sides = getattr(self, "sides", {})
        if self.persistent and self.job and self.job.restoring:
            self.restoring[self.job.pick.key], self.job = self.job, None
        elif self.job and (self.job.away or self._room()):
            sides[self.job.pick.key], self.job = self.job, None
        if not self.job and not finishing and not sides and not (self.persistent and self.restoring):
            return
        try:
            outcome = self.builder.results.get_nowait()
        except Empty:
            if (not finishing and self.job and getattr(self.builder, "converting", None) is self.job
                    and self.builder.stream_cap > 1 and not self.job.cancel.is_set()
                    and self.gate.clear("cpu", "disk", "network")):
                self.finishing, self.job = self.job, None
            return False
        self._completed(outcome)
        return True

    def _completed(self, outcome):
        job, finishing = outcome.job, getattr(self, "finishing", None)
        sides = getattr(self, "sides", {})
        if self.persistent and self.restoring.get(job.pick.key) is job:
            del self.restoring[job.pick.key]
        elif sides.get(job.pick.key) is job:
            del sides[job.pick.key]
        elif job is finishing:
            self.finishing = None
        elif job is self.job:
            self.job = None
        else:
            raise RuntimeError("Unknown mesh completion")
        self.rank_after = 0.
        key = job.pick.key
        # The request may finish after a camera or scenery change. A refusal
        # still belongs to the session, even when the job no longer belongs to it.
        if outcome.error == "Denied" and not self.denied:
            tx = self.builder.transport
            self.denied = outcome.why
            self.provider_stop = dict(reason=self.denied, **(tx.denial if tx else {}))
            self.builder.trim_buffers.set()
            if self.persistent:
                self.persistent.reset(denied=True)
        if outcome.error == "PersistentMiss":
            # Retry normal ranking now. A cache rejection never penalizes
            # an unattempted network request or removes a displayed fallback.
            return
        if self.persistent and outcome.cache_entry:
            if not self._eligible_restore(job) or not self.persistent.accept(outcome):
                self.store.release(outcome.row.asset)
                self.persistent.superseded(outcome.cache_entry)
                return
        if getattr(job, "revisit", None):
            if outcome.error:
                self.demand.alternates.pop(key, None)
            elif (job.cancel.is_set() or job.epoch != self.generation or key not in self.demand.picks
                    or not same_view(job.revisit.rendered, self.view)):
                if outcome.row:
                    self.store.release(outcome.row.asset)
                return
            elif outcome.reused:
                self.view_restores += 1
        if outcome.error == "CacheMiss" and self.cache.get((key, job.level)) == job.cached:
            self.cache.pop((key, job.level), None)
        if outcome.row:
            self.cache[key, job.level] = outcome.row.asset
        if (job.cancel.is_set() or job.epoch != self.generation or key not in self.demand.picks):
            if outcome.row:
                self.store.release(outcome.row.asset)
            return
        if outcome.clipped:
            self.clipped += outcome.clipped
        if outcome.recovered:
            self.recovered += 1
        if job.promotion:
            self.last_target = dict(grid=job.pick.cell.key, branches=list(outcome.applied),
                                    depth=max((len(tag)+17 for tag in outcome.fine_applied),
                                              default=20 if outcome.deep else 19 if outcome.applied else 18),
                                    requested=list(job.focus[:2]), reason=outcome.why or outcome.fallback_reason,
                                    recovered=outcome.recovered)
            if outcome.error == "Deferred":
                # A credit or imagery hold can interrupt a running transfer.
                # It does not mean the last visible target was evaluated.
                history = self.demand.detail_history.get(key)
                if history and history.asset == job.cached:
                    history.seen.pop(history.candidate, None)
                    history.candidate = ()
                    history.next_try = max(history.next_try, time.monotonic()+1.)
            if outcome.error == "NoRefinement" and job.interrupted and not job.recover:
                history = self.demand.detail_history.get(key)
                if history and history.asset == job.cached:
                    history.interrupted(time.monotonic())
            if outcome.why == "Base geometry no longer resident":
                self.cold_misses += 1
                history = self.demand.detail_history.get(key)
                if history and history.asset == job.cached and not history.recovered:
                    history.cold = True
                    history.seen.pop(history.candidate, None)
        if outcome.fallback_reason:
            self.last_fallback = outcome.fallback_reason
        if outcome.error == "NoRefinement":
            self.last_promotion_failure = outcome.why
            self.refinement_fallbacks += 1
            return
        if outcome.error:
            self.problem = outcome.why
            if outcome.error in ("Protected", "ProtectionChanged"):
                # Never offer an old unmasked model again on a new scenery
                # generation. Keep its pin until the simulator confirms release.
                old = self.demand.ready.pop(key, None)
                self.demand.validated.discard(key)
                if old:
                    self.withdrawn.add(old.asset)
                    self.need_publish = True
                coarse = job.pick.cell.base
                for level in {coarse, job.pick.cell.sharpest}:
                    asset = self.cache.pop((key, level), None)
                    rec = self.store.records.get(asset)
                    if rec:
                        rec.valid = False
                        self.store.retired.add(asset)
                self.skipped += 1
                self.demand.failure(key, coarse, "Deferred" if outcome.error == "ProtectionChanged"
                                    else "Protected")
                return
            if outcome.error == "CacheMiss":
                self.demand.failure(key, job.level, "Deferred")
                return
            self.demand.failure(key, job.level, outcome.error)
            if job.level >= 18 and (key, job.level) in self.demand.retries:
                self.detail_ahead = None, 0., ()  # Discard forecasts made before the failure.
            if job.level < 16 and outcome.error not in ("Deferred", "Denied"):
                why = f"{outcome.error}: {outcome.why}"[:80]
                if why in self.merged_failures or len(self.merged_failures) < 8:
                    self.merged_failures[why] = self.merged_failures.get(why, 0)+1
            if outcome.error == "Denied":
                return
            if outcome.error == "Deferred":
                self.parked += 1
            elif outcome.error in ("Unavailable", "Missing", "Nothing", "NoFiner"):
                self.skipped += 1
            else:
                self.errors += 1
                # A later completion often clears last_error before the next report.
                limit = outcome.why in ("Cell exceeds geometry budget", "Too many mesh pieces")
                self.error_counts[outcome.why if limit else outcome.error] += 1
                if outcome.error == "Invalid" and (outcome.why in self.unexpected or len(self.unexpected) < 8):
                    self.unexpected[outcome.why] = self.unexpected.get(outcome.why, 0)+1
            return
        if key in self.await_publish:
            self.store.release(self.await_publish[key])
        self.await_publish[key] = outcome.row.asset
        if self.persistent and outcome.cache_entry:
            self.restored[key] = job, outcome.cache_entry, self.demand.ready.get(key)
        self.demand.complete(outcome)
        if self.persistent:
            self.persistent.offer(outcome)
        if outcome.reused and job.level == 18 and job.max_level >= 19:
            self.demand.resume(key, self.store.records)
        self.detail_saved += int(outcome.pending_detail is not None)
        self.detail_no_branch += int(outcome.refinement == "no branch")
        if self.start and not self.first_ready:
            self.first_ready = max(.001, time.monotonic()-self.start)
        self.need_publish = True
        self.reused += int(outcome.reused)
        self.refined += int(outcome.children > 0)
        self.deep += int(outcome.deep > 0)
        self.multiple_refinements += int(outcome.branches > 1)
        self.refinement_fallbacks += int(bool(outcome.refinement) and not outcome.children)
        self.problem = ""
        self.last_metrics = dict(
            level=job.level, texture=BC1_SIDES.get(outcome.row.texture), requested_texture=job.texture,
            triangles=outcome.row.triangles,
            refinement=outcome.refinement, level19_children=outcome.children, level19_branches=outcome.branches,
            level20_children=outcome.deep, grid=job.pick.cell.key, branches=list(outcome.applied),
            level21_children=len({tag[:4] for tag in outcome.fine_applied}),
            level22_children=sum(len(tag) == 5 for tag in outcome.fine_applied),
            closeup=job.closeup, fine_checked=outcome.fine_checked,
            download_s=round(outcome.transfer_s, 3), convert_s=round(outcome.convert_s, 3),
            http_s=round(outcome.http_s, 4), wait_s=round(outcome.wait_s, 4),
            local_s=round(outcome.local_s, 4),
            preview=list(job.preview), fill=job.expand, deep_applied=list(outcome.deep_applied),
            fine_applied=list(outcome.fine_applied),
            retained_leaves=outcome.retained_leaves, retained_branches=outcome.retained_branches,
            extra_quadrants=outcome.extra_quadrants, adjacent_leaves=outcome.adjacent_leaves,
            removed=outcome.removed, fit_m=round(outcome.fit_error_m, 2),
            raw_m=round(outcome.raw_error_m, 2), reused=outcome.reused,
            origin=getattr(outcome, "origin", "build"),
            **(dict(cache_queue_ms=round(outcome.cache_queue_s*1000, 3),
                    cache_open_ms=round(outcome.cache_open_s*1000, 3),
                    cache_verify_write_ms=round(outcome.cache_write_s*1000, 3))
               if getattr(outcome, "cache_entry", None) else {}),
        )

    def _room(self):
        """The receiver can take one more job, so the next one need not wait for this."""
        return (self.job is not None and self.job.whole and getattr(self.builder, "backlog", QUEUED) < QUEUED
                and self.builder.stream_cap >= BUSY and self.demand.zone is not None)

    def _start_side(self, upcoming, staged):
        """Offer the coarse cells in memory to the receiver, next to any other job."""
        busy = {j.pick.key for j in (self.job, self.finishing) if j}
        for pick in upcoming if staged else ():
            key = pick.key
            if sum(job.side for job in self.sides.values()) >= MAX_SIDES:
                return
            if (pick.cell not in staged or key not in self.terrain or key in self.await_publish
                    or key in busy or key in self.sides or (self.persistent and key in self.restoring)):
                continue
            if self.persistent and self.persistent.hold(pick.cell, pick.cell.level):
                continue
            job = Job(self.generation, pick, pick.cell.level, 512, self.terrain[key],
                      max_level=self.demand.options.max_level, side=True, whole=self.demand.splitting)
            if job.max_level >= 19 and pick.distance <= 350 and not self.demand.splitting:
                job.selected_from = job.camera = self.view
            try:
                self.builder.offer(job)
            except QueueFull:
                return  # A metadata-only restore can share the last slot.
            self.sides[key] = job

    def _land(self, now):
        """Keep the coarse land coming, whatever the detail jobs are doing."""
        self.upcoming = ()
        if (self.synthetic or self.max_test_cells or self.governor.level > 0 or self.denied
                or len(self.await_publish) >= 4*wire.MAX_LOADS):
            self.builder.wanted = ()
            return
        self.upcoming = self.demand.upcoming(now, AHEAD, self.cache, getattr(self.builder, "coverage", None))
        # The receiver may take a packet out of its store at any moment. One
        # snapshot decides both what to fetch and what to build, so that no
        # cell can be in the two lists.
        staged = self.builder.staged
        busy = {j.pick.key for j in (self.job, self.finishing) if j}.union(self.sides, self.await_publish)
        if self.persistent:
            busy.update(self.restoring)
            self.persistent.hint((p.key, p.cell.level) for p in self.upcoming)
        wanted = [p for p in self.upcoming if p.cell not in staged and p.key not in busy and self._grounded(p.key)
                  and not (self.persistent and self.persistent.hold(p.cell, p.cell.level))]
        self.builder.wanted = tuple(p.cell for p in wanted)
        self.builder.expected = frozenset(p.cell for p in self.upcoming)
        # Land that matters less than the close model under way can wait for it.
        self.builder.urgent = (sum(self.demand.worth(p, p.cell.level) <= self.reached for p in wanted)
                               if self.demand.zone else None)
        self._start_side(self.upcoming, staged)
        if self.demand.zone:
            # Without its grid a close model waits, and those behind it go first.
            close = [p for p in self._detail_ahead(now) if not p.key >> 32 and p.key not in self.terrain]
            self._ahead(close[:wire.MAX_GRIDS*2//3], now)
        self._ahead(self.upcoming, now)

    def _ahead(self, upcoming, now):
        # Sample the next holes now instead of when their turn comes, up to the
        # same short horizon. The plugin never waits for another request.
        asked = {pick.key for pick, _ in self.ahead_probes.values()}
        if self.probe:
            asked.add(self.probe[0].key)
        before = len(self.ahead_probes)
        again = sum(key in self.no_ground for key in asked)
        for pick in upcoming:
            if len(asked) >= wire.MAX_GRIDS:
                break
            if pick.key not in self.terrain and pick.key not in asked:
                if pick.key in self.no_ground:
                    if again >= REPEATS or self._groundless(pick.key, now):
                        continue
                    again += 1
                self.serial += 1
                self.ahead_probes[self.serial] = pick, now
                asked.add(pick.key)
        if len(self.ahead_probes) > before:
            self._ask_terrain(now)

    def _promotion(self, choices, now=None, *, resuming=False, filling=False):
        """Reproject warm bases and select one eligible upgrade for this pass.

        While the view fills, some coarse model is nearly always loading.
        Only then may an upgrade start next to loads of other cells.
        """
        if (self.options.max_level < 19 or self.graphics - self.view.used_mb < 21
                or not self.state or (self.view.pending and not filling)
                or (self.governor.state != "normal" and not (resuming and self.governor.resume_detail))):
            return None
        # Cover the immediate neighbourhood, and any visible or forecast
        # hole, before widening a detailed footprint. At a cell corner two
        # grids behind the camera can be closer than the visible building.
        nearby_base = any(level == 16 and p.distance < 750 for p, level in choices)
        if any(level == 16 and p.distance < 750 and (p.distance <= 350 or p.share)
               for p, level in choices):
            return None
        candidates = []
        if now is None:
            now = time.monotonic()
        idle = not any(level == 18 and p.share >= .01 for p, level in choices)
        offers = dict(self.demand.pending_detail)
        # Only reproject a few nearby models, even in a busy 2,000-cell view.
        for key, hist in self.demand.detail_history.items():
            pick = self.demand.picks.get(key)
            if not pick or pick.texture != 2048:
                continue
            if hist.detail.preview and pick.distance <= 750:
                offers[key] = hist.asset, hist.detail
            elif pick.distance <= 350:
                offers.setdefault(key, (hist.asset, hist.detail))
        for key, (asset, detail) in offers.items():
            if ((self.finishing and key == self.finishing.pick.key)
                    or (self.job and key == self.job.pick.key)):
                continue
            row = self.demand.ready.get(key)
            pick = self.demand.picks.get(key)
            if (not row or row.asset != asset or key not in self.demand.validated
                    or self.state.active.get(key) != asset or key in self.await_publish
                    or key in self.state.pending
                    or (key, 18) in self.demand.no_room or key not in self.terrain
                    or self.cache.get((key, 18)) != asset or not pick
                    or pick.remaining_s < self.demand.cost[18]*1.25):
                continue
            if nearby_base and pick.share < .05:
                continue
            if pick.distance > 350 and any(p.key != key and p.share >= .01 and level == 18
                                          for p, level in choices):
                continue
            hist = self.demand.detail_history.get(key)
            # Pulling back can expose streets outside a displayed L18
            # window. Require a settled view and a warm, prominent block.
            wider = bool(hist and hist.detail.preview and pick.distance > 350)
            if wider and (hist.deep or hist.cold or not hist.detail.work or pick.share < .02
                          or self.turn_origin is not None or self.demand.planner.forecasting):
                continue
            if resuming and (not hist or hist.cold or not hist.detail.work or pick.texture != 2048
                             or not self._resumable(pick, hist)):
                continue
            focus = self._focus(pick, resuming=resuming)
            if not focus:
                if hist:
                    hist.candidate = ()
                continue
            # Once a settled L18 window includes every visible block,
            # an L20 leaf on the same branches needs no new base. Keep
            # the exact prior selection through later close-ups too.
            if (hist and hist.adjacent and not hist.cold and hist.detail.work
                    and key not in self.demand.pending_detail and pick.distance <= 350
                    and same_view(hist.rendered, self.view) and not wider):
                deep = self._deep_target(hist)
                if deep and deep[0] in hist.applied and deep[0] in focus:
                    if not hist.deep:
                        # The focal block already has several visible L19
                        # areas. Give the next row its first L18 pass
                        # before buying L20 on the same camera heading.
                        if any(p.key != key and level == 18 and p.share >= .025
                               and 350 < p.distance <= 1200 for p, level in choices):
                            continue
                        if hist.eligible(("deepen", deep), now):
                            candidates.append(pick)
                        continue
                    if (deep == hist.deep and hist.leaves and not self.terrain[key].water
                            and self.options.max_level > 20):
                        reach = min(self.options.max_level, hist.projected_level)
                        if hist.fine_level < reach and hist.eligible(("close", deep, reach), now, idle=idle):
                            candidates.append(pick)
                        continue
            if hist and hist.detail.preview:
                if wider and (len(focus) < len(hist.applied) or not set(focus).difference(detail.preview)):
                    continue
                if (same_view(hist.settled, self.view) and self._deep_target(hist) == hist.deep
                        and (not hist.deep or hist.fine_level >= min(hist.projected_level, self.options.max_level))
                        and key not in self.demand.pending_detail):
                    hist.candidate = ()
                    continue
                if not hist.detail.work:
                    # A saved hint is only an invitation to re-plan from
                    # this session's already known, still current source.
                    source = self.builder.source
                    if not source or source.epoch != detail.epoch or now >= source.expires:
                        continue
                # Give the other close buildings their first useful detail
                # before widening the footprint of a displayed upgrade. One
                # that covers a small part of its area can wait for that.
                if any(p.key != key and p.distance <= 350
                       and (pick.share < .05 or p.share >= pick.share/4
                            or (not p.share and refinement_targets(self.view, p)))
                       for p, _ in choices):
                    continue
                if hist.eligible(("fill",), now):
                    candidates.append(pick)
                continue
            # Reconsider the same L20 quadrant when a new view crosses
            # another pixel threshold. Only a fully warm model can qualify.
            if (hist and self.options.max_level > 20 and hist.deep and hist.leaves
                    and not hist.cold and not self.terrain[key].water
                    and key not in self.demand.pending_detail
                    and self._deep_target(hist) == hist.deep and hist.deep[0] in focus):
                reach = min(self.options.max_level, hist.projected_level)
                if hist.fine_level < reach:
                    if hist.eligible(("close", hist.deep, reach), now, idle=idle):
                        candidates.append(pick)
                    continue
            if hist and (hist.holding or same_view(hist.settled, self.view)):
                continue
            if key not in self.demand.pending_detail:
                deep = self._deep_target(hist)
                codes = tuple(i for i in focus if i in detail.branches)[:2]
                if (not codes or len(codes) < len(hist.applied)
                        or (set(codes) <= set(hist.applied) and (not deep or deep == hist.deep))):
                    hist.candidate = ()
                    continue
                if hist.deep and not deep:
                    continue
                if hist.cold and (hist.recovered or now < self.recovery_after or pick.distance > 180):
                    continue
                if not hist.eligible((tuple(sorted(codes)), deep), now):
                    continue
            if detail.projected(focus) or (not detail.branches and
                    detail.rank < len(detail.targets) and detail.targets[detail.rank] in focus):
                candidates.append(pick)
        return min(candidates, key=lambda p: p.score, default=None)

    def _revisit(self, now):
        """Revalidate one previously displayed view without source traffic."""
        if (not self.demand.alternates or self.options.max_level < 19
                or not self.state or self.view.pending or self.graphics-self.view.used_mb < 21
                or self.turn_origin is not None or self.demand.planner.forecasting
                or self.governor.state != "normal" or self.governor.p95 > 40):
            return None
        best = None
        for key, prior in self.demand.alternates.items():
            if not same_view(prior.rendered, self.view):
                continue
            pick = self.demand.picks.get(key)
            current = self.demand.detail_history.get(key)
            if (not pick or pick.texture != 2048 or pick.distance > 350 or not pick.share
                    or not current or current.asset == prior.asset or same_view(current.rendered, self.view)
                    or self.state.active.get(key) != current.asset or current.holding
                    or self.cache.get((key, 18)) != current.asset or key not in self.demand.validated
                    or key not in self.terrain or key in self.await_publish or (key, 18) in self.demand.no_room
                    or (self.finishing and self.finishing.pick.key == key)
                    or prior.detail.epoch != current.detail.epoch or now < current.next_try):
                continue
            active = self.store.records.get(current.asset)
            old = self.store.records.get(prior.asset)
            if (not active or not active.valid or not old or not old.valid or prior.asset in self.store.retired
                    or old.row.key != key or old.row.level != 18 or old.context != active.context
                    or old.displayed_level > self.options.max_level or old.displayed_level < active.displayed_level):
                continue
            if best is None or pick.score < best.score:
                best = pick
        return best

    def _atlas_room(self, pick):
        """Allow a larger local bake on a prominent, crowded middle-distance block.

        A 1K atlas with 37 materials leaves 130 texels per regular chart.
        Test projected span separately from branch eligibility so the extra
        memory can never buy a child transfer or trigger a re-download.
        """
        v = self.view
        if (pick.texture != 1024 or pick.share < .01 or pick.distance > 1600
                or self.options.max_level < 19 or self.synthetic or v.agl < 20
                or self.demand.planner.forecasting or self.turn_origin is not None
                or self.governor.state != "normal" or self.governor.p95 > 40
                or v.used_mb + 21 > self.graphics*.6 or not 1 <= v.fov < 179):
            return False
        span = v.width*min(pick.cell.size)/(8*math.tan(math.radians(v.fov/2)))
        return span >= 130*math.hypot(pick.distance, v.agl)

    def _order(self, choices, quarters, holes):
        """Exposed holes, then the sharpening that shows most, then the rest.

        Everything counts by the detail it shows now and by its distance, as
        the quarters do. Level 16 is as coarse as level 18 from four times
        closer, so the whole picture sharpens before its centre is perfect.
        """
        first, detail, rest = [], [], []
        turn = self.demand.successes % 3 == 0
        zone = self.demand.zone
        place = camera_space(self.view) if not zone else None
        zoom = magnified(self.view, self.demand.planner.speed)

        def reach(pick):
            """Distance of an ordinary model as it counts for its next level."""
            far, seen = place(pick.cell)
            lens = max(zoom, pick.magnification) if seen and level == 18 else 1.
            return .25*far/(lens*(.25+.75*seen))

        # Empty land has a lane of its own beside these. It would take the turns of all close models.
        lane = zone and self.builder.stream_cap >= BUSY
        refused = getattr(self.builder.source, "refused_ahead", ())
        for pick, level in choices:
            if self.demand.releasing.get(pick.key) == level:
                first.append((pick, level))
            elif lane and level < 18 and pick.key not in self.demand.ready and pick.cell not in refused:
                rest.append((pick, level))
            elif zone:
                saved = ((pick.key, level) in self.cache
                         or self.persistent and self.persistent.probable((pick.key, level)))
                detail.append((self.demand.worth(pick, level, zoom)*(.25 if saved else 1.), len(detail), pick, level))
            elif level < 18 and (pick.key in holes or (turn and pick.share >= .001
                                                     and not self.demand.shown_otherwise(pick))):
                first.append((pick, level))
            elif level == 18 and pick.key in self.demand.ready:
                detail.append((reach(pick), len(detail), pick, level))
            elif level == 18:
                first.append((pick, level))  # A saved close model for a hole.
            elif pick.share and self.demand.shown_otherwise(pick):
                # An ordinary cell for part of a merged area. It takes a tenth
                # of the traffic of a close model and shows more the longer it waits.
                detail.append((reach(pick), len(detail), pick, level))
            else:
                rest.append((pick, level))
        for pick in quarters:
            tag = pick.key, pick.level
            saved = self.persistent and self.persistent.probable(tag)
            detail.append((pick.distance*(.25 if saved else 1.), len(detail), pick, pick.level))
        return first + [(pick, level) for _, _, pick, level in sorted(detail)] + rest

    def _following(self, key, now):
        """The close models after this one, as the plan has them."""
        return tuple((pick.cell, pick.level) for pick in self._detail_ahead(now)
                     if pick.key != key and pick.key not in self.sides and self._grounded(pick.key))

    def _detail_ahead(self, now):
        """The close models still to build, best first.

        Most of them are no choice yet, because their coarse model or their
        area is still on its way. Their grids and packets can come all the same.
        """
        demand = self.demand
        # Several jobs in a row ask for this, and a moment changes little.
        state = id(demand.picks), demand.zone
        if self.detail_ahead[0] == state and 0 <= now-self.detail_ahead[1] < .1:
            return self.detail_ahead[2]
        found = []
        # A probable disk hit still needs a live grid. Keep it within the
        # same horizon. The packet sender checks hold() separately.
        local = self.cache
        for pick in demand.picks.values():
            if (pick.level == 18 and not pick.key >> 32 and pick.key not in self.sides
                    and (pick.key, 18) not in local and demand._due(pick, now)
                    and not self._groundless(pick.key, now)):
                found.append((demand.worth(pick, 18), len(found), pick))
        for pick in demand.quarters(now, FOLLOWING):
            if (pick.key not in self.sides and (pick.key, pick.level) not in local
                    and not self._groundless(pick.key, now)):
                # During a retry delay only the plain fallback is due.
                found.append((pick.distance, len(found), pick))
        self.detail_ahead = state, now, [pick for *_, pick in nsmallest(FOLLOWING, found)]
        return self.detail_ahead[2]

    def _queued(self):
        """Texture bytes accepted for display that X-Plane has not placed yet."""
        active = self.state.active if self.state else {}
        waiting = sum(row.texture for row in self.demand.ready.values() if active.get(row.key) != row.asset)
        if self.persistent:
            # Include granted expansions before they reach Demand.complete.
            waiting += sum((2048 if j.atlas_room else j.texture)**2 * 2 // 3
                           for j in self.restoring.values())
        return waiting

    def _schedule(self, now):
        # A refusal can arrive while the next terrain probe is outstanding.
        # Resume local work if X-Plane later reports an existing asset.
        if self.denied and not self.cache:
            self.probe = None
            return
        if self.guard or not self.gate.clear("cpu", "disk"):
            return
        if self.probe or self.ahead_probes:
            self._ask_terrain(now)
        self._land(now)
        if self.job and self.probe:
            return
        if self.job and self.builder.stage == "indexing airports":
            return
        if now < self.rank_after:
            return
        # Near detail takes the place of distant models in the budget, so a
        # full budget is no reason to stop it. rank() checks the free room.
        graphics_busy = not self.demand.splitting and self.view.used_mb > self.graphics*.7
        # Revalidating a local model can take less than a millisecond.
        # Do not pin hundreds between two catalog grants or displace the
        # visible district on every intermediate heading of a fast pan.
        if len(self.await_publish) + (len(self.restoring) if self.persistent else 0) >= 8*wire.MAX_LOADS:
            return
        if self.view.used_mb >= .8*self.graphics and self.view.active and self.gate.starts_paused:
            return
        pressure = self.governor.level > 0 or graphics_busy
        tx = self.builder.transport
        waiting_for_network = not self.synthetic and (
            self.denied or (tx and tx.until > now) or not self.gate.clear("network"))
        # The first steady camera sample after a pan can start a terrain
        # probe for a large exposed base while network starts remain held.
        # Use the camera timestamps so a stalled sender cannot advance it.
        staging = (waiting_for_network and not self.denied and not pressure and not self.probe
                   and not (tx and tx.until > now) and self.governor.state == "normal"
                   and self.gate.starts_paused and self.turn_origin is not None
                   and self.last_view-self.turn_at >= .18 and not self.demand.planner.forecasting
                   and self.gate.clear("network", ignore_turn=True))
        startup_detail = (not graphics_busy and not waiting_for_network
                          and self.governor.startup_detail(now))
        available = self.cache
        if self.persistent:
            if not self.job:
                self.persistent.paused.clear()
            source = self.builder.source
            if not waiting_for_network or (source and source.clock() < source.expires):
                available = self.persistent.available(self.cache, resident=bool(waiting_for_network))
        choices = self.demand.rank(now, self.graphics, self.view.used_mb, pressure,
                                   self.governor.far_fraction,
                                   available if waiting_for_network and not staging else None,
                                   startup_detail=startup_detail, local=available,
                                   records=self.store.records if self.cache else None,
                                   active=self.state.active if self.state else None,
                                   queued=self._queued() if available else 0, started=self.sides,
                                   coverage=getattr(self.builder, "coverage", None))
        finishing = getattr(self, "finishing", None)
        if finishing and (pressure or waiting_for_network or self.guard):
            return
        upcoming = ()
        if not self.synthetic and not self.max_test_cells and not pressure and not waiting_for_network:
            upcoming = [p for p in self.upcoming if p.key not in self.sides]
        for active_job in (self.job, finishing, *self.sides.values()):
            if active_job:
                choices = [(p, l) for p, l in choices if p.key != active_job.pick.key]
        if upcoming and not self.max_test_cells and len(self.demand.ready) < OPENING:
            # Prime the first terrain batch with visible, already received
            # packets. A cold request must not block all the warm neighbours.
            warm = getattr(self.builder, "staged", ())
            if warm:
                upcoming = sorted(upcoming, key=lambda p: p.cell not in warm)
        if self.max_test_cells:
            if not self.test_keys and choices:
                self.test_keys.update(p.key for p in list(self.demand.picks.values())[:self.max_test_cells])
            choices = [(p, l) for p, l in choices if p.key in self.test_keys]
        # A probed base costs roughly one transfer. Serve exposed holes
        # ahead of another multi-packet upgrade, including a promotion.
        # Let the usual fairness rule choose once the view has coverage.
        # A hole whose packet is already in memory needs no transfer of its
        # own. The receiver builds it between two waves of that upgrade.
        staged = () if pressure or self.synthetic else getattr(self.builder, "staged", ())
        # A small, distant hole must not delay detail on a cell that takes
        # many times its area. A hole of comparable size still comes first.
        largest = max((p.share for p, level in choices if level == 18), default=0.)
        exposed = .005 if pressure else max(.005, min(.02, largest/5))
        holes = {p.key for p, level in choices if level <= 16 and p.share >= exposed
                 and not self.demand.shown_otherwise(p) and p.key in self.terrain and p.key not in self.await_publish
                 and p.cell not in staged}
        missing = 0.
        if not pressure and not self.synthetic and not waiting_for_network and not self.max_test_cells:
            coming = {p.key for p in upcoming if p.cell in staged}
            missing = self.demand.missing(now, getattr(self.builder, "coverage", None), coming.union(self.sides))
        if missing <= FILLED or self.fill_count != len(self.demand.ready):
            self.fill_count, self.fill_at = len(self.demand.ready), now
        # Outwards from the aircraft, land and detail have one common rank, and
        # each group carries both. There is no phase that is for land alone.
        filling = not self.demand.zone and missing > FILLED and now-self.fill_at < FILL_STALL
        if filling:
            # Close the view first. A single wave brings eight areas, but one
            # detailed building takes several. Only the nearest one goes ahead.
            detailed = any(j and j.level >= 18 and not j.cached for j in (self.job, finishing))
            # Optional detail needs two quiet seconds. A pass that ends before
            # them would show a plain block and need a second atlas upload.
            quiet = self.governor.quiet_since
            early = self.governor.state == "recovering" and quiet is not None and now-quiet < OPENING_QUIET
            first = None if detailed or early else self.demand.opening(choices, missing, available)
            choices = [(p, level) for p, level in choices
                       if level <= 16 or (p.key, 18) in available or p is first]
            choices.sort(key=lambda item: (item[0] is not first, item[0].key not in holes))
            # Their packets came with an earlier group. Build them all before
            # the receiver commits to another one.
            busy = {j.pick.key for j in (self.job, finishing) if j}
            ready = [(p, p.cell.level) for p in upcoming if p.cell in staged and p.key in self.terrain
                     and p.key not in self.await_publish and p.key not in busy]
            choices[:0] = ready
            if len(self.demand.ready) < OPENING and staged:
                # Ask for the first of the staged grids before starting a
                # long job. The ahead probes below cover the others.
                for p in upcoming:
                    if p.cell in staged and p.key not in busy and p.key not in self.await_publish:
                        if p.key not in self.terrain:
                            choices.append((p, p.cell.level))
                choices.sort(key=lambda item: (item[0].cell not in staged, item[0].key not in self.terrain))
        elif holes and not self.demand.zone:
            choices.sort(key=lambda item: item[0].key not in holes)
        elif (not pressure and not waiting_for_network and self.demand.options.max_level >= 19
              and self.governor.state == "recovering" and self.governor.quiet_since is not None
              and now-self.governor.quiet_since < 2
              and any(level == 18 and p.share >= .05 and (p.key, 18) not in available
                      for p, level in choices)):
            # Use the tail of the initial quiet window for nearby bases.
            # A multi-packet job now could finish before optional detail
            # is allowed and force another full atlas upload moments later.
            nearby = [(p, level) for p, level in choices if level == 16 and p.distance <= 750]
            if nearby:
                choices = nearby
        promotion = None
        resuming = (self.governor.resume_detail and not graphics_busy and self.resume_count < 3
                    and now >= self.resume_after
                    and not any(p.share >= .005 and l <= 16 and not self.demand.shown_otherwise(p)
                                for p, l in choices))
        revisit = (self._revisit(now) if self.demand.alternates and not self.job
                   and not holes and not pressure else None)
        if revisit:
            choices.insert(0, (revisit, 18))
        elif ((self.demand.pending_detail or self.demand.detail_history)
                and not self.job and not holes and (not pressure or resuming) and not waiting_for_network):
            promotion = self._promotion(choices, now, resuming=resuming, filling=filling)
            if promotion and filling and not self.demand.outweighs(promotion, missing):
                promotion = None
            if promotion:
                choices.insert(0, (promotion, 18))
        quarters = ()
        if self.demand.splitting and (not pressure or startup_detail):
            quarters = self.demand.quarters(now, FOLLOWING, available if waiting_for_network else None,
                                            display=self.state)
            if filling:
                # Only what completes an area whose best quarter is ready.
                quarters = [p for p in quarters if not p.distance]
            busy = {j.pick.key for j in (self.job, finishing) if j}.union(self.sides)
            homes = dict.fromkeys(p.key & 0xffffffff for p in quarters)
            lost = [self.demand.picks[key] for key in homes if key not in self.terrain and key in self.demand.picks]
            if lost:
                self._ahead(lost, now)  # Nothing else asks for the grid of a finished area.
            quarters = [p for p in quarters if p.key not in busy and p.key & 0xffffffff in self.terrain]
            choices = self._order(choices, quarters, holes)
        if (getattr(self, "turn_origin", None) is not None and not waiting_for_network
                and not self.demand.zone):
            # A distant sector may be gone again before its packets arrive.
            choices = [(p, level) for p, level in choices
                       if self._near(p) or (p.key, level) in available]
            upcoming = tuple(p for p in upcoming if self._near(p))
        if self.persistent:
            choices = [(p, l) for p, l in choices if p.key not in self.restoring]
            self.persistent.hint((p.key, l) for p, l in choices)
        if not choices and not self.job and not self.probe:
            # Check unfinished close detail promptly while its target
            # settles. An idle district retains the slower polling cadence.
            settling = any(h.candidate and h.candidate not in h.seen
                           and (h.advanced or h.next_try <= now+.75)
                           for h in self.demand.detail_history.values())
            self.rank_after = now + (.25 if waiting_for_network else .15 if settling else .75)
        grants = None
        for pick, level in choices:
            key = pick.key
            cached = self.cache.get((key, level))
            if cached and (cached not in self.store.records or cached in self.store.retired):
                self.cache.pop((key, level), None)
                cached = None
            # The base must come first. If its coarse cut was empty, rank()
            # offers level 18 as the first model that could show.
            quarter = key >> 32 >= 256
            cache_only = bool(waiting_for_network)
            if level == 18 and not quarter and key not in self.demand.ready:
                bare = key in self.demand.bare
                terrain = self.terrain.get(key)
                if bare and not cached and terrain and terrain.water.bit_count()*2 >= len(terrain.heights):
                    # Mostly water without a building. A sharper look costs up
                    # to 40 packets, and nobody may wait for it.
                    self.demand.empty.add(key)
                    continue
                cache_only |= not (self.demand.zone and (bare or self.demand.covered(key)))
            candidate = not cached and (key, level) in available
            if candidate and self.persistent:
                # Whole models can queue before the first restore starts.
                # Count those promises too, or a full reader falls through
                # to downloading a model we already have.
                if grants is None:
                    grants = len(self.restoring) + sum(j.persistent_hint or j.restoring
                                                       for j in self.sides.values())
                    if self.job and (self.job.persistent_hint or self.job.restoring):
                        grants += 1
                if grants >= (4 if level >= 18 else 3):
                    continue  # Keep one grant for detail and let real misses through.
            if not cached and not candidate and cache_only:
                if not (staging and level <= 16 and pick.share >= .04 and key not in self.terrain):
                    continue
            if key not in self.terrain and not quarter:
                if not self.probe and not self._groundless(key, now):
                    self._want_terrain(pick, level, now)
                    self._ask_terrain(now)
                continue
            if (self.persistent and self.job and candidate and key not in self.await_publish and key not in self.sides
                    and len(self.restoring) < 4 and self.persistent.can_overlap((key, level))
                    and self.builder.stage == "receiving" and not pressure and pick is not promotion):
                # A large miss can span many waves. Submit a metadata-only
                # check at a receiver checkpoint. It can never take credit.
                terrain = self.terrain[key & 0xffffffff if quarter else key]
                if quarter:
                    terrain = replace(terrain, place=pick.cell.place)
                local = Job(self.generation, pick, level, pick.texture if level >= 18 else 512,
                            terrain, cache_only=True, max_level=self.demand.options.max_level,
                            whole=self.demand.splitting, persistent_hint=True, local=True)
                if local.whole and level == 18 and not quarter:
                    local.atlas_room = self._atlas_room(pick)
                try:
                    self.builder.offer(local)
                except QueueFull:
                    pass
                else:
                    self.restoring[key] = local
                break
            if not self.job and key not in self.await_publish and key not in self.sides:
                # A terrain result for a major hole is often one frame
                # away. Don't tie up the sole receiver with 20+ new bodies.
                if level == 18 and not cached and not candidate and self.probe and self.probe[1] <= 16:
                    share = self.probe[0].share
                    # At the edge of coverage, even the nearest building
                    # can be small. Get both sides of the view in place
                    # before refining a distant, still tiny footprint.
                    urgent = share >= .04 or (pick.texture == 1024 and share >= max(.001, pick.share/2))
                    if urgent and now-self.probe[2] < .5:
                        continue
                size = pick.texture if level >= 18 else 512
                terrain = self.terrain[key & 0xffffffff if quarter else key]
                job = Job(self.generation, pick, level, size, terrain, cached,
                          cache_only=cache_only, max_level=self.demand.options.max_level,
                          whole=self.demand.splitting, persistent_hint=candidate)
                if quarter:
                    job.terrain = replace(terrain, place=pick.cell.place)
                if job.whole:
                    job.following = self._following(key, now) if self.demand.zone else tuple(
                        (p.cell, wanted) for p, wanted in choices
                        if p.key != key and wanted >= 18 and (p.key, wanted) not in available)[:FOLLOWING]
                    if level == 18 and not quarter and not pressure and not cached and (not cache_only or candidate):
                        job.atlas_room = self._atlas_room(pick)
                elif job.max_level >= 19 and pick.distance <= 350 and not self.synthetic:
                    job.selected_from = job.camera = self.view
                if pick is revisit:
                    job.revisit = self.demand.alternates[key]
                    job.cached = job.revisit.asset
                    job.cache_only = True
                elif (level == 18 and not job.whole and not cache_only and key in self.demand.validated
                        and self.options.max_level >= 19 and not self.synthetic):
                    job.reassess = True
                    if not pressure and not cached:
                        job.atlas_room = self._atlas_room(pick)
                    if pick is promotion:
                        if resuming:
                            job.resuming = True
                            self.resume_count += 1
                            self.resumed_promotions += 1
                            self.resume_after = now+3.
                        hist = self.demand.detail_history.get(key)
                        first = self.demand.pending_detail.pop(key, None)
                        job.promotion = first[1] if first else hist.detail
                        if hist:
                            deepen = not first and hist.candidate[:1] == ("deepen",)
                            job.closeup = not first and hist.candidate[:1] == ("close",)
                            job.expand = bool(hist.detail.preview) and not (deepen or job.closeup)
                            if job.expand:
                                job.promotion = hist.detail
                                if pick.distance > 350:
                                    job.camera = job.selected_from = self.view
                                if not hist.deep and not hist.cold:
                                    job.window_adjacent = hist.adjacent
                            job.deep_target = self._deep_target(hist)
                            if (job.deep_target and hist.sight and hist.sight.deep == job.deep_target
                                    and same_view(hist.sight.view, self.view)):
                                job.deep_plan = hist.sight.leaves
                            if (job.expand and not resuming
                                    and not self.demand.planner.forecasting and hist.sight
                                    and same_view(hist.sight.view, self.view)
                                    and (not hist.deep or (hist.deep == job.deep_target and hist.sight.neighbours))):
                                job.survey = hist.sight
                            job.previous, job.previous_deep = hist.applied, hist.deep
                            job.previous_leaves = hist.leaves
                            job.recover = hist.cold and not hist.recovered and not job.expand
                            if job.recover:
                                self.recovery_after = now+30
                                hist.recovered = True
                            codes = tuple(i for i in hist.projection[2] if i in job.promotion.branches)[:2]
                            if job.closeup or deepen:
                                if job.closeup:
                                    job.previous_fine = hist.fine
                                job.previous_adjacent = hist.adjacent
                            else:
                                hist.candidate = ("fill",) if job.expand else (tuple(sorted(codes)), job.deep_target)
                            hist.seen[hist.candidate] = now
                            hist.next_try = now+3
                            hist.advanced = False
                        self.reassessed += int(not first)
                        self.detail_promotions += 1
                    else:
                        # rank() may have reduced the texture allowance. Keep
                        # a hint from the original projection, never increase
                        # this job's budget or request children at 1,024 px.
                        job.candidate, _ = self._coarse_targets(self.demand.picks[key])
                        if job.candidate:
                            self.detail_targets += 1
                            self.detail_reduced += int(size < 2048)
                        else:
                            self.detail_ineligible += 1
                    if not pressure or job.resuming:
                        job.focus = self._focus(pick, resuming=job.resuming)
                        hint = self.demand.coarse_samples.get(key)
                        if (not job.promotion and job.candidate and job.texture == 2048
                                and pick.distance <= 350 and hint and (hint[1].size or hint[2])):
                            # A close, steady projection can exchange the
                            # second L19 area for four L20 leaves. The rest
                            # of the cell stays covered by the L17 surface.
                            job.preview = job.candidate[:2]
                            deep = self._preview_target(pick, job.candidate)
                            if deep:
                                job.preview = job.preview[:1]
                                job.deep_plan = hint[2].leaves or tuple((deep[1], i) for i in range(4))
                                if job.focus and job.focus[0] == deep[0]:
                                    job.deep_target = deep
                        self._frame(job)
                # The line is full at this point. A building larger than all
                # the remaining gaps has it to itself for its short pass.
                alone = level >= 18 and self.demand.outweighs(pick, missing)
                if upcoming and not cache_only and not job.promotion and not alone:
                    job.companions = tuple(p.cell for p in upcoming if p.key != key and self._grounded(p.key)
                                           and not (self.persistent
                                                    and self.persistent.hold(p.cell, p.cell.level)))
                self.job = job
                self.reached = self.demand.worth(pick, level) if level >= 18 else float("inf")
                self.detail_lost_at = None
                self.job_start_bytes = tx.bytes if tx else 0
                self.last_action = now
                if self.builder.preparation:
                    self.gate.cancel(self.builder.preparation.cancel)
                self.builder.wanted = tuple(c for c in self.builder.wanted if c != job.pick.cell)
                self.builder.jobs.put_nowait(job)
                if candidate and self.persistent:
                    grants += 1
                if self.start and not self.first_job:
                    self.first_job = max(.001, now-self.start)
                if self._room():
                    self.sides[key], self.job = job, None
            if self.probe and self.job:
                break
    def configure(self, control):
        if not self.gate.apply(control["seq"], control["at"], control["blocks"], control["grant"]):
            return
        if not self.denied and control.get("provider_stop"):
            self.provider_stop = control["provider_stop"]
            self.denied = self.provider_stop["reason"]
            if self.persistent:
                self.persistent.reset(denied=True)
        if "extra_helpers" in control:
            free = not self.denied and not self.guard and self.governor.state == "normal"
            self.builder.adjust_helpers(control["extra_helpers"] if free else 0)
        options = Options.read(control["options"]).effective()
        if self.spare_disk is None:
            try:
                self.spare_disk = shutil.disk_usage(self.store.root).free
            except OSError:
                self.spare_disk = 0
        self.store.limit = options.storage(self.spare_disk)
        # Store.reserve enforces the disk limit in file bytes, independently of VRAM.
        allowance = control.get("graphics")
        goal = max(0, min(options.graphics_budget_mb or MOST_GRAPHICS_MB, allowance or 0))
        if allowance is None:
            self.give_by = 0.  # Pause without retiring the existing scene.
        elif (not goal and not self.give_by) or (goal != self.goal and (
                self.goal >= self.graphics or goal >= self.graphics)):
            self.give_by = time.monotonic()+GIVING  # Further cuts cannot restart this deadline.
            self.need_publish = True
        if goal != self.goal:
            self.goal = goal
            self.demand.regroup = True
        if control.get("urgent"):
            self.give_by = min(self.give_by, time.monotonic()+URGENT)
        graphics = self.graphics
        if (not goal or goal >= graphics or not self.view or self.view.used_mb <= goal
                or time.monotonic() > self.give_by):
            graphics = goal
        else:
            graphics = min(graphics, self.view.used_mb + OVERLAP//MiB)
        if (self.options != options or self.graphics != graphics or
                self.stopping != control["stop"]):
            self.need_publish = True
            self.demand.no_room.clear()
            self.rank_after = 0.
        start = control.get("start")
        if start:
            lat, lon = map(float, start)
            if abs(lat) < 85 and abs(lon) <= 180:
                self.start_hint, self.start_place = (lat, lon), dict(control.get("start_place") or {})
                self.start_sure = bool(control.get("start_sure", True))
        self.options = options
        self.graphics = graphics
        self.mbps = control.get("mbps") or options.max_mbps  # 0 without a limit.
        self.stopping |= bool(control["stop"])
        if (getattr(self, "index_allowed", False) and not self.stopping and not self.synthetic
                and not self.max_test_cells and options.enabled and options.show_models):
            self.index_allowed = False
            try:
                from .photo_index import Service as IndexService
                index = IndexService(self, control.get("building_destination"))
                index.start()
                self.photo_index = index
            except Exception:
                self.photo_index = None  # Optional data must never stop the worker.
        at = control.get("building_focus")
        if (at is not None and self.buildings is None and not self.building_error
                and not self.stopping and not self.synthetic and not self.max_test_cells
                and options.enabled and options.show_models and options.auto_buildings):
            try:
                from .buildings import Service
                self.buildings = Service(self, tuple(at))
            except Exception:
                self.building_error = "Could not start building checks. Originals kept."
        if self.stopping or not options.enabled or not options.show_models:
            self._cancel()

    def _prepare(self, now):
        """Fetch coarse scenery around the aircraft while X-Plane still loads.

        True while such work may use the connection. Every imagery veto and
        the shared broker's idle rule apply as they do to a regular job.
        """
        builder = self.builder
        service = getattr(self, "buildings", None)
        automatic = bool(service and service.requested and self.options.auto_buildings and not self.start_hint)
        hint = service.at if automatic else self.start_hint
        job = builder.preparation
        # A menu closed during the last request must not keep packet
        # references alive or leave the receiver waiting on credit.
        if job and job.preflight and not automatic:
            job.evidence = ()
            if not job.finished and not job.cancel.is_set() and (
                    not hint or distance(*job.at, *hint) >= 600 or self.start or self.denied):
                self.gate.cancel(job.cancel)
        if (self.start or not hint or self.synthetic or self.max_test_cells or self.denied
                or self.stopping or not self.options.enabled or not self.options.show_models):
            return False
        if job:
            near = (not job.cancel.is_set() and distance(*job.at, *hint) < 600
                    and job.place == self.start_place and (job.options or not self.start_sure))
            if near and not job.finished:
                return True
            if near and (not job.error or now-job.finished < 3):
                return False
            self.gate.cancel(job.cancel)
        cells = Preparation.nearby(hint)
        if self.persistent:
            self.persistent.hint((c.ident, c.level) for c in cells)
        index = getattr(self, "photo_index", None)
        if index:
            index.location(hint, cells)
            cells = index.prioritize(cells)
        # The detail around an uncertain start would mostly be downloaded in vain.
        builder.preparation = Preparation(cells, hint, preflight=automatic, place=self.start_place,
                                          options=self.options if self.start_sure else None)
        return True

    def _latch_denial(self):
        # Preparation and background waves can finish without a job result,
        # even after the camera has taken over or while disk work is blocked.
        tx = self.builder.transport
        if not self.denied and tx and tx.denial:
            self.provider_stop = dict(reason=f"Google HTTP {tx.denial['code']}", **tx.denial)
            self.denied = self.provider_stop["reason"]
            self.builder.trim_buffers.set()
        return self.provider_stop

    def poll(self, recorder=None):
        self._latch_denial()
        now = time.monotonic()
        got_view = False
        old_probe, old_job, old_finish = self.probe, self.job, self.finishing
        old_ahead = len(self.ahead_probes)
        for _ in range(32):
            try:
                data, addr = self.sock.recvfrom(2048)
            except OSError:
                break
            if addr[0] != LOCAL or data[4:20] != self.token:
                continue
            try:
                if data[:4] == b"APV1":
                    if self._new_view(wire.View.read(data, self.token), addr, now):
                        got_view = True
                        # A poll can drain several queued views. Record each accepted
                        # packet here, even though planning only needs the latest.
                        if recorder is not None:
                            recorder.observe(self.view, now)
                elif data[:4] == b"APH1":
                    self._heights(data, addr)
            except (struct.error, ValueError):
                continue
        self._state(now)
        cache_wake = self.persistent and self.persistent.changed.is_set()
        if self.persistent and self.denied and not self.persistent.denied:
            self.persistent.reset(denied=True)
        if cache_wake:
            self.persistent.changed.clear()
            self.rank_after = 0.
        self.guard = self._budget(now)
        preparing = bool(self.guard) and self._prepare(now)
        if self.guard:
            self.gate.allow(preparing, self.guard)
            self.detail_lost_at = None
        while self._collect():
            pass
        self.governor.observe(now, self.view, self.guard, self.gate.blocks,
                              now-self.job.created if self.job else 0., got_view)
        if got_view:
            self.reach.observe(now, self.view, self.guard)
        if self.governor.state == "normal":
            self.resume_count = 0
        limit = getattr(self, "mbps", 0) or self.options.max_mbps
        rate = limit or math.inf
        self.builder.pace = limit*125000.
        if self.builder.transport:
            self.builder.transport.pace = self.builder.pace
        self.builder.stream_cap = self._stream_cap(rate)
        if preparing:
            self.builder.stream_cap = streams(rate)
        if self.view and not self.guard:
            plan_start = time.perf_counter()
            self.demand.local = self.persistent.available(self.cache) if self.persistent else self.cache
            self.demand.graphics, self.demand.limits = self.goal, self.reach.limits
            self.demand.tight = self.view.used_mb > self.goal
            changed = self.demand.update(self.view, self.options, now)
            if changed:
                if self.persistent:
                    self.persistent.hint((p.key, level) for p in self.demand.picks.values()
                                         for level in (p.cell.base, p.level) if (p.key, level) not in self.cache)
                self.builder.preferred = self.demand.nearby_detail()
                for cell in self.builder.preferred:
                    self.demand.resume(cell.ident, self.store.records)
                self.last_plan = 1000*(time.perf_counter()-plan_start)
                self.slowest_plan = max(self.last_plan, self.slowest_plan)
                self.rank_after = 0.
                self.need_publish = True
            if changed or got_view:
                # A settings change or periodic replan can reuse the same
                # camera sample. Only new samples advance the turn timer.
                self._review_work(self.last_view)
            # On resume, supersede stale work before releasing its next read.
            self.gate.allow(True)
        elif self.view and not self.view.moving:
            self.demand.planner.last = None
        if self.guard or any(self.gate.blocks.values()):
            self.began_busy = self.began_busy or now
            if "memory reserve" in self.gate.blocks.get("cpu", ()):
                self.builder.trim_buffers.set()
            elif now-self.began_busy > 30 and self.start:
                # Not on the loading screen. There this would discard what it prepares.
                self.builder.trim_geometry.set()
        else:
            self.began_busy = 0.
        self._publish(now)
        if (got_view and self.job and not self.guard and self.demand.detail_history
                and not self.gate.starts_paused and self.governor.state == "normal"):
            # Start the stability timer while the receiver is occupied.
            # Only the regular schedule path below can authorize an upgrade.
            self._promotion((), now)
        if got_view:
            self._display(now)
        if (got_view or cache_wake or now-self.last_poll >= .09 or old_probe is not self.probe
                or old_ahead != len(self.ahead_probes)
                or old_job is not self.job or old_finish is not self.finishing):
            self.last_poll = now
            self._schedule(now)
        if now-self.last_trim > 2 and self.state:
            if (self.store.retired or self.store.draining or
                    self.store.used >= self.store.limit*HIGH_WATER) and self.gate.clear("disk"):
                self.builder.maintenance.set()
            self.last_trim = now
            if len(self.cache) > len(self.store.records):
                self.cache = {tag: asset for tag, asset in self.cache.items() if asset in self.store.records}

    def status(self):
        self._latch_denial()
        now = time.monotonic()
        v = self.view
        requests, received = self.builder.network
        blocks = self.gate.blocks
        busy = [item for group in ("network", "cpu", "disk") for item in blocks.get(group, [])]
        stage = self.builder.stage
        tx = self.builder.transport
        source = self.builder.source
        retry_after = max(0, int(tx.until-now+.99)) if tx else 0
        if self.denied:
            # Simulator guards can change every frame. Keep the session-wide
            # download decision visible alongside the current guard.
            message = self.denied
            if (self.provider_stop.get("request") == 1 and
                    self.provider_stop.get("resource") == "PlanetoidMetadata"):
                message += " on the first request"
            message += ". 3D downloads stopped for this session."
            if self.guard:
                message += " " + self.guard + "."
        elif self.guard:
            preparation = self.builder.preparation
            message = ("Preparing 3D scenery around the aircraft" if preparation and not preparation.finished
                       and not self.start else self.guard)
        elif retry_after:
            message = f"Google scenery temporarily unavailable. Retrying in {retry_after} s"
        elif busy and not (self.synthetic and not blocks.get("cpu") and not blocks.get("disk")):
            message = "Waiting for imagery (" + busy[0].replace("_", " ") + ")"
        elif self.gate.starts_paused:
            message = "Camera turning. New 3D downloads paused."
        elif self.problem:
            message = self.problem
        elif self.job or self.finishing:
            message = {
                "indexing airports": "Preparing airport protection",
                "receiving": "Receiving 3D scenery", "converting": "Building scenery",
                "publishing": "Preparing models for X-Plane",
            }.get(stage, "Checking scenery")
        elif self.probe:
            message = "Sampling X-Plane terrain"
        elif v and v.active:
            message = ("Showing 3D scenery" if not self.reach.step else
                       "Showing 3D scenery closer in to keep X-Plane smooth")
        else:
            message = "Waiting for local coverage"
        pins = self.store.pins()
        # The manual recorder can distinguish completed jobs from the
        # actual levels acknowledged by the plugin near the camera.
        nearby, projected = {}, {}
        if self.state and os.getenv("AO_PHOTOGRAMMETRY_TRACE"):
            finest = {}
            for key, asset in self.state.active.items():
                rec = (self.store.records.get(asset) if key >> 32 >= 256
                       and self.state.displayed(key, asset) else None)
                old = finest.get(key & 0xffffffff)
                if rec and rec.valid and (not old or old.row.level < rec.row.level):
                    finest[key & 0xffffffff] = rec
            for pick in self.demand.picks.values():
                if pick.key >> 32 >= 256:
                    continue
                asset = self.state.active.get(pick.key)
                rec = (self.store.records.get(asset) if asset and self.state.displayed(pick.key, asset)
                       else finest.get(pick.key))
                if rec and not rec.valid:
                    rec = None
                if rec and pick.distance <= 750 and len(nearby) < 8:
                    nearby[pick.cell.key] = rec.displayed_level
                # Bounded sampling of projected demand in priority order.
                # Include holes. An active model's best level says nothing
                # about the fraction of its pixels actually drawn at that level.
                if pick.share >= .001 and len(projected) < 16:
                    projected[pick.cell.key] = (
                        round(pick.distance), round(1000*pick.share), pick.level,
                        rec.displayed_level if rec else 0, BC1_SIDES.get(rec.row.texture, 0) if rec else 0)
                if len(nearby) == 8 and len(projected) == 16:
                    break
        return dict(
            protocol=wire.VERSION, message=message, stage=stage, source="fixture" if self.synthetic else "Google Earth",
            split_areas=len(self.demand.split.children), quarters_wanted=len(self.demand.split.parts),
            quarters_ready=sum(key >> 32 >= 256 for key in self.demand.ready),
            quarters_empty=len(self.demand.void), quarters_plain=len(self.demand.dull),
            admission=self.governor.state, limiting=self.governor.reason, reductions=self.governor.level,
            close_reach=self.demand.reach, close_due=self.demand.close_due(now),
            reach_step=self.reach.step, reach_trials=self.reach.trials, reach_kept=self.reach.kept,
            mean_frame_ms=round(self.reach.mean, 1),
            transitions=self.governor.transitions, transition_time=round(self.governor.changed_at, 3),
            plan_ms=round(self.last_plan, 3), peak_plan_ms=round(self.slowest_plan, 3),
            graphics_deferred=len(self.demand.no_room), areas_full=self.demand.full,
            merged_areas=sum(0 < key >> 32 < 256 for key in self.demand.ready),
            merged_failures=self.merged_failures, unexpected=self.unexpected, error_counts=dict(self.error_counts),
            building_status=self.buildings.status() if self.buildings else self.building_error,
            building_request=bool(self.buildings and self.buildings.checking and not self.provider_stop
                                  and not self.denied),
            building_exclusions=self.buildings.count if self.buildings else 0,
            building_refreshes=self.buildings.refreshed if self.buildings else 0,
            building_commands=self.buildings.commands if self.buildings else 0,
            photo_index=self.photo_index.status() if self.photo_index else {},
            saved_3d=dict(self.persistent.status(), generation=self.cache_generation) if self.persistent else (
                {"problem": self.cache_problem} if self.cache_problem else {}),
            prepared_areas=self.builder.prepared, prepare_error=self.builder.preparation.error
            if self.builder.preparation else "",
            linked=bool(v and now-self.last_view <= 2), camera=bool(v and v.moving and now-self.last_view <= 2),
            active=v.active if v else 0, active_atlases=self.active_atlases.copy(), **self.joins.status(),
            peak_confirmed_active=self.peak_confirmed_active, peak_confirmed_refined=self.peak_confirmed_refined,
            last_nonempty_atlases=self.last_nonempty_atlases.copy(),
            loading=v.pending if v else 0, load_failures=v.failures if v else 0, tiles=len(self.offered),
            wanted=len(self.demand.picks), completed=self.demand.successes, reused=self.reused,
            errors=self.errors, deferred=self.parked, skipped=self.skipped, denied=bool(self.denied),
            filtered_hits=self.builder.filtered_hits, known_empty=self.demand.known_empty,
            turns=self.turns, held_starts=self.gate.held_starts, starts_paused=self.gate.starts_paused,
            active_refined=self.active_refined, refined=self.refined,
            refinement_fallbacks=self.refinement_fallbacks, first_refined_s=round(self.first_refined, 3),
            detail_targets=self.detail_targets, detail_reduced=self.detail_reduced,
            detail_ineligible=self.detail_ineligible, detail_no_branch=self.detail_no_branch,
            detail_saved=self.detail_saved, detail_pending=len(self.demand.pending_detail),
            resumed_promotions=self.resumed_promotions,
            detail_promotions=self.detail_promotions, last_promotion_failure=self.last_promotion_failure,
            view_restores=self.view_restores,
            outside_cancels=self.outside_cancels, detail_cancels=self.detail_cancels,
            bytes_before_cancel=self.bytes_before_cancel,
            retry_after_s=retry_after,
            last_error=self.problem, latest=self.last_metrics, probes_missed=self.probe_misses,
            probes_patched=self.probe_patches, no_ground=len(self.no_ground), no_ground_last=self.no_ground_last,
            first_job_s=round(self.first_job, 3), first_ready_s=round(self.first_ready, 3),
            first_detail_s=round(self.first_visible, 3), first_level18_s=round(self.first_level18, 3),
            requests=requests, source_bytes=received,
            request_handler=getattr(tx.client, "name", "") if tx else "",
            conversion_stage=self.builder.conversion_stage, overlapped_jobs=self.builder.overlaps,
            side_builds=self.builder.side_builds,
            ahead_requests=source.ahead_requests if source else 0,
            ahead_hits=source.ahead_hits if source else 0,
            ahead_dropped=source.ahead_dropped if source else 0,
            ahead_bytes=source.ahead_bytes if source else 0,
            conversion_wait_s=round(self.gate.conversion_wait_s, 4),
            helpers=self.builder.shop.pids, helped_builds=self.builder.shop.built,
            stream_peak=tx.peak_streams if tx else 0, early_credit_requests=self.gate.early_requests,
            mesh_waves=tx.waves if tx else 0, parallel_requests=tx.parallel_requests if tx else 0,
            multi_refined=self.multiple_refinements, last_fallback=self.last_fallback,
            active_deep=self.active_deep, peak_confirmed_deep=self.peak_deep, deep=self.deep,
            first_deep_s=round(self.first_deep, 3), nearby_levels=nearby, projected_levels=projected,
            active_l21=self.active_l21, active_l22=self.active_l22,
            peak_confirmed_l21=self.peak_l21, peak_confirmed_l22=self.peak_l22,
            first_l21_s=round(self.first_l21, 3), first_l22_s=round(self.first_l22, 3),
            detail_clipped=self.clipped, detail_reassessed=self.reassessed,
            detail_cold=self.cold_misses, detail_recovered=self.recovered, last_target=self.last_target,
            http_connections=getattr(tx.client, "connections", 0) if tx else 0,
            http1_responses=tx.http1_responses if tx else 0, http2_responses=tx.http2_responses if tx else 0,
            http_open_s=round(tx.http_open_s, 4) if tx else 0.,
            http_read_s=round(tx.http_read_s, 4) if tx else 0.,
            receiving_s=round(self.builder.receiving_s, 4),
            receive_wait_s=round(self.builder.receive_wait_s, 4),
            receive_local_s=round(self.builder.receive_local_s, 4),
            **{f"wait_{name}_s": round(value, 4) for name, value in self.gate.wait_s.items()},
            request_counts=tx.request_counts.copy() if tx else {}, provider_stop=self.provider_stop,
            bytes_by_kind=tx.bytes_by_kind.copy() if tx else {},
            gzip_responses=tx.gzip_responses if tx else 0,
            gzip_wire_bytes=tx.gzip_wire_bytes if tx else 0,
            gzip_decoded_bytes=tx.gzip_decoded_bytes if tx else 0,
            bulk_hits=source.bulk_hits if source else 0,
            decoded_hits=source.decoded_hits if source else 0,
            packet_hits=source.packet_hits if source else 0,
            source_deepest=source.deepest if source else 0,
            protected_skips=source.protected_skips if source else 0,
            packet_reused_bytes=source.packet_reused_bytes if source else 0,
            packet_bytes=source.packet_bytes if source else 0,
            pinned=len(pins), disk_mb=round(self.store.used/MiB, 2), reserved_mb=round(self.store.reserved/MiB, 2),
            protected_mb=round(sum(self.store.records[a].size for a in pins if a in self.store.records)/MiB, 2),
            trimmed=self.store.trimmed, graphics_mb=v.used_mb if v else 0, graphics_limit_mb=self.goal,
            frame_over_50=v.over_50 if v else 0, frame_over_100=v.over_100 if v else 0,
            frames=v.frames if v else 0, frames_with_models=v.covered if v else 0,
            fps=round(v.frames*1e6/v.elapsed_us, 2) if v and v.elapsed_us else 0.,
            frame_p95_ms=v.frame_p95_ms if v else 0, frame_p99_ms=v.frame_p99_ms if v else 0,
            frame_max_ms=v.frame_max_ms if v else 0,
            loop_p95_us=v.loop_p95_us if v else 0, loop_p99_us=v.loop_p99_us if v else 0,
            placements=v.placements if v else 0, load_ms=v.last_load_ms if v else 0,
            pending_ms=v.pending_ms if v else 0,
            job_age_s=round(now-self.job.created, 2) if self.job else 0.,
        )

    def close(self):
        if self.buildings:
            self.buildings.close()
        if self.photo_index:
            self.photo_index.close()
        self._cancel()
        self.gate.allow(False)
        cache_closed = not self.persistent or self.persistent.close()
        self.joins.close()
        self.builder.close()
        self.sock.close()
        if cache_closed and not any(t.is_alive() for t in (self.builder.thread, self.builder.converter,
                                                           self.joins.thread)):
            while self._collect():
                pass
            if self.cleared:
                for asset in self.await_publish.values():
                    self.store.release(asset)
                self.store.trim(all_unused=True, maximum=2000)
            try:
                (self.store.root / "endpoint.bin").unlink(missing_ok=True)
            except OSError:
                pass
            self.store.close()
        # The OS releases the exclusive lease at process exit if a native
        # decoder or a network call has not yet returned. Never wait in AO.
