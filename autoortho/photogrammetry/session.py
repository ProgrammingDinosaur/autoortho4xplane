"""Control plane for a single simulator. No decoding on this loop."""
from collections import OrderedDict
import logging
import os
from queue import Empty, Full as QueueFull
import struct
import time

from . import protocol as wire
from .adaptive import Governor
from .builder import Builder, Job
from .coordination import LOCAL, TTL, Gate, channel
from .demand import Demand
from .geo import STEP, cell_width
from .options import MiB, Options
from .scenery import Terrain
from .store import Store


log = logging.getLogger(__name__)
STATE_RETRY = .07


class Session:
    def __init__(self, root, mounts, synthetic=False, max_test_cells=0):
        self.synthetic = synthetic
        self.max_test_cells = max_test_cells
        self.options = Options()
        self.graphics = 0
        self.store = Store(root, self.options.storage_gb << 30)
        self.gate = Gate()
        self.builder = Builder(root, mounts, self.store, self.gate, synthetic)
        self.demand = Demand(synthetic)
        self.governor = Governor()
        self.sock = channel()
        self.token = os.urandom(16)
        self.peer = self.view = self.state = self.job = self.probe = None
        self.terrain = OrderedDict()
        self.cache = {}
        self.await_publish = {}
        self.probe_id = self.seq = self.mode = 0
        self.last_view = self.last_state = self.last_publish = self.last_poll = 0.
        self.last_probe = self.last_trim = self.last_budget = self.last_action = 0.
        self.start = self.first_visible = self.slow_until = self.began_busy = 0.
        self.credit = 4*MiB
        self.need_publish = False
        self.offered = ()
        self.denied = self.problem = self.guard = ""
        self.parked = self.errors = self.skipped = self.reused = self.probe_misses = 0
        self.last_metrics = {}
        self.stopping = False
        self.failure_ids = set()
        self.withdrawn = set()
        self.last_failure_count = 0
        self.test_keys = set()
        self.rank_after = 0.
        self.slowest_plan = self.last_plan = 0.
        self.generation = 0
        self._announce()

    def _announce(self):
        wire.atomic(self.store.root / "endpoint.bin",
                    wire.ENDPOINT.pack(b"APE1", self.token, self.sock.getsockname()[1], os.getpid()))

    @property
    def cleared(self):
        # A prior hide can have released everything before the user closes
        # X-Plane. A later stop command does not invalidate that exact ACK.
        return bool(self.state and self.mode == wire.CLEAR and self.state.applied == self.seq
                    and self.state.epoch == self.generation and not self.state.pinned)

    def _cancel(self):
        if self.job:
            self.job.cancel.set()
        self.probe = None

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
        if not same:
            self._cancel()
            self.demand.invalidate()
            self.store.begin_epoch()
            self.state = None
            self.terrain.clear()
            self.failure_ids.clear()
            self.withdrawn.clear()
            self.generation = v.epoch
            self.last_failure_count = v.failures
            self.need_publish = True
            self.mode = -1
            self.offered = ()
            self.began_busy = 0.
            self.governor = Governor()
            self.rank_after = 0.
            self.test_keys.clear()
        if v.frame_ms > 50:
            self.slow_until = now + (2. if v.frame_ms > 100 else .6)
        if v.moving and not self.start:
            self.start = now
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
        self.store.reconcile(state)
        self.withdrawn.intersection_update(state.active.values())
        self.demand.adopt(state, self.store.records)
        for key, asset in state.active.items():
            rec = self.store.records.get(asset)
            if rec and rec.valid:
                self.cache[key, rec.row.level] = asset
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
        if not self.probe or addr != self.peer:
            return
        magic, session, serial, epoch, flags, *h = wire.HEIGHTS.unpack(data)
        if (magic != b"APH1" or session != self.token or serial != self.probe_id
                or epoch != self.generation):
            return
        pick, level, _ = self.probe
        self.probe = None
        if any(flag not in (1, 2) for flag in flags) or any(not -1000 < z < 10000 for z in h):
            self.probe_misses += 1
            self.problem = "Waiting for loaded X-Plane terrain"
            self.demand.failure(pick.key, level, "terrain")
            return
        wet = sum(1 << i for i, flag in enumerate(flags) if flag == 2)
        self.terrain[pick.key] = Terrain(tuple(h), wet)
        self.terrain.move_to_end(pick.key)
        while len(self.terrain) > 1024:
            self.terrain.popitem(last=False)

    def _send(self, data):
        try:
            self.sock.sendto(data, self.peer)
        except OSError:
            pass

    def _ask_terrain(self, now):
        pick, level, began = self.probe
        if now-began > 7:
            self.demand.failure(pick.key, level, "terrain", now)
            self.probe_misses += 1
            self.problem = "Terrain probe timed out"
            self.probe = None
            return
        if now-self.last_probe >= 1.:
            c = pick.cell
            self._send(wire.PROBE.pack(b"APQ1", self.token, self.probe_id, self.generation,
                                       c.lat, c.lon, STEP/2, cell_width(c.row)/2))
            self.last_probe = now

    def _budget(self, now):
        v = self.view
        if not v:
            return "Waiting for the X-Plane plugin"
        if self.stopping or not self.options.enabled or not self.options.show_models:
            return "Models hidden"
        if now-self.last_view > 2:
            return "Camera updates interrupted"
        if not v.moving:
            return "Paused or replaying" if v.flags & 6 else "Waiting for X-Plane scenery"
        if not self.state:
            return "Checking X-Plane object ownership"
        if now-self.gate.stamp > TTL:
            return "Waiting for AutoOrtho"
        if now < self.slow_until:
            return "Protecting simulator frame time"
        if v.approach:
            return "Protecting takeoff or landing"
        if not self.graphics:
            return "Graphics budget unavailable"
        return ""

    def _display(self, now):
        v = self.view
        # Charge the complete largest possible upload the plugin may choose
        # in this grant. Delayed packets cannot be spent against another view.
        self.credit = min(4*MiB, self.credit + max(0., now-self.last_budget)*4*MiB)
        self.last_budget = now
        amount = 0
        if (not self.guard and not v.pending and self.mode == wire.SHOW and self.state
                and self.state.revision == v.snapshot and self.gate.clear("disk")):
            candidates = [row.texture for row in self.offered
                          if self.state.active.get(row.key) != row.asset and
                          v.used_mb*MiB + row.weight <= self.graphics*MiB and
                          row.texture <= self.credit]
            if candidates:
                amount = max(candidates)
                self.credit -= amount
        grant = wire.GRANT.pack(b"APG1", self.token, v.seq, self.generation,
                               self.seq if self.mode >= 0 else 0, self.options.far_m,
                               amount, self.graphics, int(bool(amount)))
        self._send(grant)

    def _publish(self, now):
        if not self.need_publish or not self.state or now-self.last_publish < .25:
            return
        hidden = self.stopping or not self.options.enabled or not self.options.show_models
        if hidden:
            mode, rows = wire.CLEAR, ()
        elif self.guard:
            return
        else:
            chosen = self.demand.rows(self.graphics, self.state.active, self.store.records)
            rows = tuple(chosen.values())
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
        if not hidden:
            self.demand.ready = {row.key: row for row in rows}
            self.demand.validated.intersection_update(self.demand.ready)
        self.need_publish = False

    def _collect(self):
        while True:
            try:
                damaged = self.builder.damaged.get_nowait()
            except Empty:
                break
            rec = self.store.records.get(damaged)
            if rec:
                rec.valid = False
                self.store.retired.add(damaged)
                tag = rec.row.key, rec.row.level
                if self.cache.get(tag) == damaged:
                    self.cache.pop(tag)
                if self.demand.ready.get(rec.row.key) == rec.row:
                    self.demand.validated.discard(rec.row.key)
                    self.demand.ready.pop(rec.row.key)
                    self.need_publish = True
                self.rank_after = 0.
        if not self.job:
            return
        try:
            outcome = self.builder.results.get_nowait()
        except Empty:
            return
        job = self.job
        self.job = None
        self.rank_after = 0.
        key = job.pick.key
        if outcome.row:
            self.cache[key, job.level] = outcome.row.asset
        if (job.cancel.is_set() or job.epoch != self.generation or key not in self.demand.picks):
            if outcome.row:
                self.store.release(outcome.row.asset)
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
                for level in (16, 18):
                    asset = self.cache.pop((key, level), None)
                    rec = self.store.records.get(asset)
                    if rec:
                        rec.valid = False
                        self.store.retired.add(asset)
                self.skipped += 1
                self.demand.failure(key, 16, "Deferred" if outcome.error == "ProtectionChanged"
                                    else "Protected")
                return
            self.demand.failure(key, job.level, outcome.error)
            if outcome.error == "Denied":
                self.denied = outcome.why
                self.builder.trim_buffers.set()
            elif outcome.error == "Deferred":
                self.parked += 1
            elif outcome.error in ("Unavailable", "Missing"):
                self.skipped += 1
            else:
                self.errors += 1
            return
        if key in self.await_publish:
            self.store.release(self.await_publish[key])
        self.await_publish[key] = outcome.row.asset
        self.demand.complete(outcome)
        self.need_publish = True
        self.reused += int(outcome.reused)
        self.problem = ""
        self.last_metrics = dict(
            level=job.level, texture=job.texture, triangles=outcome.row.triangles,
            download_s=round(outcome.transfer_s, 3), convert_s=round(outcome.convert_s, 3),
            removed=outcome.removed, fit_m=round(outcome.fit_error_m, 2),
            raw_m=round(outcome.raw_error_m, 2), reused=outcome.reused,
        )

    def _schedule(self, now):
        if self.guard or not self.gate.clear("cpu", "disk"):
            return
        if self.probe:
            self._ask_terrain(now)
        if self.job and self.probe:
            return
        if self.job and self.builder.stage == "indexing airports":
            return
        if now < self.rank_after:
            return
        pressure = self.governor.level > 0 or self.view.used_mb > self.graphics*.7
        tx = self.builder.transport
        waiting_for_network = not self.synthetic and (
            self.denied or (tx and tx.until > now) or not self.gate.clear("network"))
        choices = self.demand.rank(now, self.graphics, self.view.used_mb, pressure,
                                   self.governor.far_fraction, self.cache if waiting_for_network else None)
        if self.job:
            choices = [(p, l) for p, l in choices if p.key != self.job.pick.key]
        if self.max_test_cells:
            if not self.test_keys and choices:
                self.test_keys.update(p.key for p in list(self.demand.picks.values())[:self.max_test_cells])
            choices = [(p, l) for p, l in choices if p.key in self.test_keys]
        if not choices and not self.job and not self.probe:
            self.rank_after = now + (.25 if waiting_for_network else .75)
        for pick, level in choices:
            key = pick.key
            cached = self.cache.get((key, level))
            if cached and (cached not in self.store.records or cached in self.store.retired):
                self.cache.pop((key, level), None)
                cached = None
            if not cached and waiting_for_network:
                continue
            if key not in self.terrain:
                if not self.probe:
                    self.probe_id += 1
                    self.probe = pick, level, now
                    self.last_probe = 0.
                    self._ask_terrain(now)
                continue
            if not self.job and key not in self.await_publish:
                size = pick.texture if level == 18 else 512
                job = Job(self.generation, pick, level, size, self.terrain[key], cached)
                self.job = job
                self.last_action = now
                self.builder.jobs.put_nowait(job)
            if self.probe and self.job:
                break

    def configure(self, control):
        if not self.gate.apply(control["seq"], control["at"], control["blocks"], control["grant"]):
            return
        options = Options.read(control["options"]).effective()
        if (self.options != options or self.graphics != control["graphics"] or
                self.stopping != control["stop"]):
            self.need_publish = True
            self.demand.no_room.clear()
            self.rank_after = 0.
        self.options = options
        self.graphics = max(0, min(options.vram_budget_mb, control["graphics"]))
        self.store.limit = self.options.storage_gb << 30
        self.stopping |= bool(control["stop"])
        if self.stopping or not options.enabled or not options.show_models:
            self._cancel()

    def poll(self):
        now = time.monotonic()
        got_view = False
        for _ in range(32):
            try:
                data, addr = self.sock.recvfrom(2048)
            except OSError:
                break
            if addr[0] != LOCAL or data[4:20] != self.token:
                continue
            try:
                if data[:4] == b"APV1":
                    got_view |= self._new_view(wire.View.read(data, self.token), addr, now)
                elif data[:4] == b"APH1":
                    self._heights(data, addr)
            except (struct.error, ValueError):
                continue
        self._state(now)
        self.guard = self._budget(now)
        self.gate.allow(not self.guard, self.guard)
        self._collect()
        self.governor.observe(now, self.view, self.guard, self.gate.blocks,
                              now-self.job.created if self.job else 0., got_view)
        if self.view and not self.guard:
            plan_start = time.perf_counter()
            if self.demand.update(self.view, self.options, now):
                self.last_plan = 1000*(time.perf_counter()-plan_start)
                self.slowest_plan = max(self.last_plan, self.slowest_plan)
                self.rank_after = 0.
                self.need_publish = True
                if self.job and self.job.pick.key not in self.demand.picks:
                    self.job.cancel.set()
                if self.probe and self.probe[0].key not in self.demand.picks:
                    self.probe = None
        elif self.view and not self.view.moving:
            self.demand.planner.last = None
        if self.guard or any(self.gate.blocks.values()):
            self.began_busy = self.began_busy or now
            if now-self.began_busy > 30 or "memory reserve" in self.gate.blocks.get("cpu", ()):
                self.builder.trim_buffers.set()
        else:
            self.began_busy = 0.
        self._publish(now)
        if got_view:
            self._display(now)
        if now-self.last_poll >= .09 or got_view:
            self.last_poll = now
            self._schedule(now)
        if now-self.last_trim > 2 and self.state:
            if (self.store.retired or self.store.draining or
                    self.store.used >= self.store.limit*.95) and self.gate.clear("disk"):
                self.builder.maintenance.set()
            self.last_trim = now
            if len(self.cache) > len(self.store.records):
                self.cache = {tag: asset for tag, asset in self.cache.items() if asset in self.store.records}

    def status(self):
        now = time.monotonic()
        v = self.view
        requests, received = self.builder.network
        blocks = self.gate.blocks
        busy = [item for group in ("network", "cpu", "disk") for item in blocks.get(group, [])]
        stage = self.builder.stage
        tx = self.builder.transport
        retry_after = max(0, int(tx.until-now+.99)) if tx else 0
        if self.guard:
            message = self.guard
        elif self.denied:
            message = self.denied + ". Network requests stopped"
        elif retry_after:
            message = f"Google scenery temporarily unavailable. Retrying in {retry_after} s"
        elif busy and not (self.synthetic and not blocks.get("cpu") and not blocks.get("disk")):
            message = "Waiting for imagery (" + busy[0].replace("_", " ") + ")"
        elif self.problem:
            message = self.problem
        elif self.job:
            message = {
                "indexing airports": "Preparing airport protection",
                "receiving": "Receiving 3D scenery", "converting": "Building scenery",
                "publishing": "Preparing models for X-Plane",
            }.get(stage, "Checking scenery")
        elif self.probe:
            message = "Sampling X-Plane terrain"
        elif v and v.active:
            message = "Showing 3D scenery"
        else:
            message = "Waiting for local coverage"
        pins = self.store.pins()
        return dict(
            protocol=wire.VERSION, message=message, stage=stage, source="fixture" if self.synthetic else "Google Earth",
            admission=self.governor.state, limiting=self.governor.reason, reductions=self.governor.level,
            transitions=self.governor.transitions, transition_time=round(self.governor.changed_at, 3),
            plan_ms=round(self.last_plan, 3), peak_plan_ms=round(self.slowest_plan, 3),
            graphics_deferred=len(self.demand.no_room),
            linked=bool(v and now-self.last_view <= 2), camera=bool(v and v.moving and now-self.last_view <= 2),
            active=v.active if v else 0,
            loading=v.pending if v else 0, load_failures=v.failures if v else 0, tiles=len(self.offered),
            wanted=len(self.demand.picks), completed=self.demand.successes, reused=self.reused,
            errors=self.errors, deferred=self.parked, skipped=self.skipped, denied=bool(self.denied),
            retry_after_s=retry_after,
            last_error=self.problem, latest=self.last_metrics, probes_missed=self.probe_misses,
            first_detail_s=round(self.first_visible, 3), requests=requests, source_bytes=received,
            pinned=len(pins), disk_mb=round(self.store.used/MiB, 2), reserved_mb=round(self.store.reserved/MiB, 2),
            protected_mb=round(sum(self.store.records[a].size for a in pins if a in self.store.records)/MiB, 2),
            trimmed=self.store.trimmed, graphics_mb=v.used_mb if v else 0, graphics_limit_mb=self.graphics,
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
        self._cancel()
        self.gate.allow(False)
        self.builder.close()
        self.sock.close()
        if not self.builder.thread.is_alive():
            self._collect()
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
