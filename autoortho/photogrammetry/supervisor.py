"""One parent arbiter for every mount process and a supervised scenery worker."""
from dataclasses import asdict
import json
import logging
import math
import os
import secrets
import select
import subprocess
import sys
import threading
import time

import psutil

from . import install, workshop
try:
    from ..cache_budget import from_config as cache_budget
except ImportError:  # Standalone/frozen worker
    from cache_budget import from_config as cache_budget
from .adaptive import Brake, Spare
from .admission import Observer, Sample
from .coordination import LOCAL, MAX_CREDIT, MAX_PACKET, channel, packet, unpack
from .geo import distance
from .options import MiB, Options


log = logging.getLogger(__name__)
_latest = {}
STATUS_GAP = 1.
CONTROL_INTERVAL = .10
CREDIT_INTERVAL = .05  # Between two grants to a blocked receiver. The rate is the same.


def status():
    return dict(_latest)


def publish(**record):
    global _latest
    _latest = record


def _launcher(pid, expected):
    """Resolve an authenticated sender once, including Windows venv redirects."""
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        raise ValueError("Invalid worker identity")
    if pid in expected:
        return pid, None
    if os.name == "nt" and not getattr(sys, "frozen", False):
        try:
            proc = psutil.Process(pid)
            parent = proc.ppid()
            if parent in expected and proc.name().lower() in ("python.exe", "pythonw.exe"):
                return parent, proc
        except psutil.Error:
            pass
    raise ValueError("Unknown worker process")


class Capacity:
    """Slow process-level checks. Reservations cover the next converter peak."""
    def __init__(self):
        self.rss = self.system_free = self.worker_rss = self.last = 0
        self.cpu = self.used_cores = 0.
        self.previous = {}
        self.graphics = self.total_graphics = 0
        self.imagery_mb = self.unknown_graphics = 0
        self.threads = 1
        self.ram_limit = 0

    def measure(self, now, handles, broker, child, limits, worker_pid=None, senders=(), helpers=()):
        worker_pid = worker_pid or child.pid
        required = {worker_pid, child.pid, *(m.pid for m in handles), *senders}
        pids = {os.getpid(), *required, *helpers}
        if broker is not None:
            pids.update(getattr(broker, "pids", ()) or ())
            if getattr(broker, "pid", None):
                pids.add(broker.pid)
        total = worker = 0
        spent = 0.
        current = {}
        for pid in pids:
            try:
                proc = psutil.Process(pid)
                with proc.oneshot():
                    mem = proc.memory_info().rss
                    cpu = proc.cpu_times()
                current[pid] = cpu.system + cpu.user
                total += mem
                if pid == worker_pid:
                    worker = mem
                elif pid in self.previous and pid not in helpers:
                    spent += max(0., current[pid] - self.previous[pid])
            except psutil.Error:
                if pid in required:
                    self.last = 0
                    return
        self.used_cores = spent / max(.25, now-self.last)
        self.previous = current
        self.cpu = psutil.cpu_percent()
        self.rss, self.worker_rss = total, worker
        self.system_free = psutil.virtual_memory().available
        self.ram_limit = int((getattr(limits, "ram_gb", 0) or 0)*1024*MiB)
        self.threads = int(getattr(limits, "cpu_threads", None) or os.cpu_count() or 1)
        # Start with an eighth after imagery. Without a live reading this
        # conservative estimate also limits subsequent growth.
        vram = getattr(limits, "vram_gb", 0) or 0
        self.total_graphics = int(vram*1024)
        self.graphics = int(vram*128) if vram else 512
        self.last = now

    def graphics_available(self, now, pids, gauges):
        # These are existing held-texture estimates published by the mount
        # cleanup threads. Do not rescan a live texture table or poll stats.
        held = unknown = 0
        for pid in pids:
            gauge = gauges.get(pid)
            if gauge is None or not 0 <= now-gauge[0] <= 12.:
                unknown += 1
            if gauge is not None:
                held += gauge[1]
        self.imagery_mb = (held + MiB-1)//MiB
        self.unknown_graphics = unknown
        cap = min(256, self.graphics) if unknown else self.graphics
        if self.total_graphics:
            left = max(0, int(.95*self.total_graphics)-self.imagery_mb)
            cap = min(cap, left//16*16)
        return cap

    def load(self):
        """Percent of the processor, or of the cores AutoOrtho may use if that is more."""
        return max(self.cpu, 100*self.used_cores/max(1, self.threads))

    def guard(self, now, reasons, converting=False):
        required = (128 if converting else 384)*MiB
        if not self.last or now-self.last > 2.5:
            for r in reasons.values():
                r.add("monitor unavailable")
        elif (self.system_free < (1024*MiB + required) or self.worker_rss > 850*MiB
              or (self.ram_limit and self.rss+required > self.ram_limit)):
            for r in reasons.values():
                r.add("memory reserve")
        elif self.cpu >= 90 or self.used_cores > max(.5, self.threads-.9):
            reasons["cpu"].add("CPU reserve")


class Supervisor:
    def __init__(self, mount):
        self.mount = mount
        self.root = install.xplane_root(mount.cfg.paths.xplane_path)
        # Keep the launch split on child restarts even if the settings page
        # has saved a different allocation for the next mount.
        self.cache_budget = cache_budget(mount.cfg)
        self.cache_parent = str(getattr(mount.cfg.paths, "cache_dir", "") or "")
        if self.cache_parent:
            self.cache_parent = os.path.abspath(os.path.expanduser(self.cache_parent))
        if self.cache_budget.problem:
            log.warning(self.cache_budget.problem)
        self.sock = channel()
        self.key = secrets.token_bytes(16)
        self.boot = b""
        self.child = self.peer = None
        self.redirected = None
        self.senders = {}
        self.thread = None
        self.quit = threading.Event()
        self.observer = None
        self.slots = {}
        self.graphics_gauges = {}
        self.capacity = Capacity()
        self.limits = None
        self.start_time = self.last = self.last_measure = self.last_credit = 0.
        self.sent = self.last_seq = self.request = 0
        self.latest = {}
        self.start_at = None  # From the first scenery that X-Plane reads.
        self.opening = self.expected = None  # From the flight that X-Plane saved.
        self.camera_seen = False
        self.building_focus = None
        self.building_destination = None
        self.building_notice = ""
        self.layer = None
        self.fault = ""
        self.restarts = 0
        self.provider_stop = {}
        self.last_report = self.last_log = 0.
        self.last_status = ""
        self.recording = bool(os.environ.get("AO_PHOTOGRAMMETRY_TRACE"))
        self.budget = 0.
        self.issued = 0
        self.spare, self.brake = Spare(), Brake()

    @property
    def target(self):
        return f"{self.sock.getsockname()[1]}/{self.key.hex()}"

    @property
    def worker_pid(self):
        return self.redirected.pid if self.redirected else self.child.pid

    def start(self):
        handles = tuple(self.mount.mount_workers)
        self.slots = {m.pid: i for i, m in enumerate(handles)}
        self.observer = Observer(len(handles))
        self.limits = self.mount._resource_limits()
        self.thread = threading.Thread(target=self._run, name="PhotoSupervisor", daemon=True)
        self.thread.start()

    def stop(self):
        self.quit.set()
        if self.thread:
            self.thread.join(timeout=3.5)
            if self.thread.is_alive():
                log.warning("Photogrammetry is still shutting down independently")
        else:
            # Prepared, but the mounts never started.
            self._withdraw()
            self.sock.close()

    def _publish(self, **record):
        # A replacement's startup message must not hide the refusal.
        if self.provider_stop and not record.get("provider_stop"):
            record.update(provider_stop=self.provider_stop, denied=True,
                          message=self.provider_stop["reason"]+". 3D downloads stopped for this session. "
                                  + record.get("message", ""))
        publish(**record)

    def _spawn(self):
        self.boot = secrets.token_bytes(16)
        self.redirected = None
        self.sent = self.last_seq = self.request = 0
        self.fault = ""
        self.latest = {}
        self.peer = None
        self.start_time = self.last = time.monotonic()
        self.last_measure = self.last_credit = self.budget = 0
        env = os.environ.copy()
        for key in list(env):
            if key.startswith(("AO_HTTP2_BROKER", "AO_STATS_", "AO_PHOTO_PRESSURE")):
                env.pop(key)
        env.update(
            AO_PHOTO_PARENT=f"{self.sock.getsockname()[1]}/{self.boot.hex()}",
            AO_PHOTO_XPLANE=str(self.root), AO_PHOTO_PPID=str(os.getpid()),
            AO_PHOTO_MOUNTS=json.dumps([str(p) for p in self.mount._active_mountpoints]),
            AO_PHOTO_THREADS=str(int(getattr(self.limits, "cpu_threads", None) or 0)),
            OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
            NUMEXPR_NUM_THREADS="1", VECLIB_MAXIMUM_THREADS="1",
        )
        # Only a real supervisor starts the optional data channel. Lab fixtures
        # and SDK hosts never ask GitHub for an index.
        for name in ("AO_PHOTO_INDEX_ACTIVE", "AO_PHOTO_DATA_SIGNING_KEY", "AO_GOOGLE_DATASET_TOKEN",
                     "AO_PHOTO_SAVED_ROOT", "AO_PHOTO_SAVED_BYTES", "AO_PHOTO_SAVED_GENERATION"):
            env.pop(name, None)
        if not any(env.get(k) for k in ("AO_TEST_PHOTO_LAB", "AO_PHOTO_TEST_SOURCE",
                                         "AO_PHOTO_TEST_CELLS", "AO_PHOTO_INDEX_OFF")):
            env["AO_PHOTO_INDEX_ACTIVE"] = "1"
        allocation = self.cache_budget
        if (allocation.photo and self.cache_parent and not any(env.get(k) for k in (
                "AO_TEST_PHOTO_LAB", "AO_PHOTO_TEST_SOURCE", "AO_PHOTO_TEST_CELLS",
                "AO_PHOTO_CACHE_OFF"))):
            env.update(AO_PHOTO_SAVED_ROOT=self.cache_parent, AO_PHOTO_SAVED_BYTES=str(allocation.photo),
                       AO_PHOTO_SAVED_GENERATION=allocation.generation(self.cache_parent))
        # A stale helper endpoint must never redirect the supervised worker.
        env.pop(workshop.ADDRESS, None)
        env.pop(workshop.SECRET, None)
        self.child = workshop.launch(env)
        self._publish(message="Starting photogrammetry", pid=self.child.pid)
        log.info("Photogrammetry worker %d started for %d imagery processes",
                 self.child.pid, len(self.slots))

    def _receive(self):
        for _ in range(128):
            try:
                data, addr = self.sock.recvfrom(MAX_PACKET+1)
            except OSError:
                break
            if addr[0] != LOCAL:
                continue
            try:
                if data[4:20] == self.key:
                    msg = unpack(data, self.key)
                    if msg["kind"] == "sample":
                        sample = Sample(**msg["sample"])
                        if (msg.get("dormant") is True
                                and (self.latest.get("camera") or
                                     (self.building_focus and self.latest.get("building_request")))
                                and time.monotonic()-self.last < 1):
                            # Live camera or the plugin's early window. This mount
                            # has never opened scenery or started any warm
                            # work. Every other pressure veto still applies.
                            sample.values["startup"] = 0
                        if self.expected and not self.camera_seen:
                            sample.values["startup"] = 0  # As below.
                        start = msg.get("start")
                        if start and not self.camera_seen:
                            lat, lon = map(float, start)
                            if abs(lat) <= 90 and abs(lon) <= 180:
                                self.start_at = lat, lon
                                # Imagery holds everything back until it has
                                # planned its own start. Every actual imagery
                                # job still blocks this, and the broker only
                                # grants bytes that nobody else is waiting for.
                                sample.values["startup"] = 0
                        if sample.recorded <= time.monotonic():
                            pid = msg["pid"]
                            if pid not in self.senders:
                                parent, _ = _launcher(pid, self.slots)
                                if parent in self.senders.values():
                                    continue
                                self.senders[pid] = parent
                            owner = self.senders[pid]
                            self.observer.observe(self.slots[owner], sample)
                            gauge = msg.get("graphics")
                            if (isinstance(gauge, list) and len(gauge) == 2 and
                                    type(gauge[1]) is int and gauge[1] >= 0 and
                                    0 <= gauge[0] <= time.monotonic()):
                                self.graphics_gauges[owner] = gauge
                else:
                    msg = unpack(data, self.boot)
                    if msg["kind"] != "status" or self.peer not in (None, addr):
                        continue
                    if self.peer is None:
                        _, self.redirected = _launcher(msg["pid"], (self.child.pid,))
                    if msg["pid"] != self.worker_pid:
                        continue
                    # The first refusal from this worker never expires, even
                    # if a later heartbeat arrived before it.
                    if not self.provider_stop and msg["status"].get("provider_stop"):
                        self.provider_stop = msg["status"]["provider_stop"]
                        self.last_report = self.last_log = -float("inf")
                    if msg["seq"] <= self.last_seq or not 0 <= time.monotonic()-msg["at"] < 1:
                        continue
                    self.peer, self.last_seq = addr, msg["seq"]
                    self.last = time.monotonic()
                    self.request = max(0, min(MAX_CREDIT, int(msg["request"])))
                    self.latest = msg["status"]
                    self.camera_seen |= bool(self.latest.get("camera"))
                    if msg.get("fatal"):
                        self.fault = str(msg["fatal"])[:200]
            except (ValueError, KeyError, TypeError, OverflowError):
                continue

    def _speed(self, options):
        """Mbit/s that the worker may use now. Infinite as long as nobody else misses anything."""
        return min(options.max_mbps or math.inf, self.brake.limit)

    def _credit(self, demand, now, options):
        # Broker-owned tokens cover *all* origins. This secondary cap can
        # only reduce the grant. It never establishes bandwidth by itself.
        limit = min(MAX_CREDIT*20, self._speed(options)*125000)
        elapsed = max(0., min(.25, now-self.last_credit))
        self.last_credit = now
        self.budget = min(limit*.2, self.budget+limit*elapsed)
        ask = min(int(self.budget), demand)
        if ask < min(demand, 4096) or not ask:
            return 0
        broker = getattr(self.mount, "_download_broker", None)
        if broker is None or not hasattr(broker, "mesh_credit"):
            return 0
        try:
            amount = broker.mesh_credit(ask, share=self.brake.roomy)
        except Exception:
            return 0
        if type(amount) is not int or not 0 < amount <= ask:
            return 0
        self.budget -= amount
        self.issued += amount
        return amount

    def _control(self, now, stopping):
        opts = Options.read(self.mount.cfg.photogrammetry).effective()
        broker = getattr(self.mount, "_download_broker", None)
        if now-self.last_measure >= 1:
            self.capacity.measure(now, tuple(self.mount.mount_workers), broker, self.child,
                                  self.limits, self.worker_pid, self.senders,
                                  self.latest.get("helpers") or ())
            self.last_measure = now
            self.brake.measure(self.capacity.load())
        # The broker says so with each grant. Without one it means nothing.
        self.brake.update(now, self.latest.get("source_bytes") or 0,
                          now-self.last_credit < 1 and getattr(broker, "imagery_slow", False))
        blocks = self.observer.blockers(time.monotonic(), share=self.brake.roomy)
        self.capacity.guard(now, blocks, self.latest.get("stage") == "converting")
        graphics = self.capacity.graphics_available(now, self.slots, self.graphics_gauges)
        if not hasattr(broker, "mesh_credit"):
            blocks["network"].add("shared broker unavailable")
        if not opts.enabled or not opts.show_models or stopping:
            for reasons in blocks.values():
                reasons.add("hidden")
        reasons = {resource: sorted(items) for resource, items in blocks.items()}
        self.spare.update(now, not any(reasons.values()) and not self.provider_stop and not self.brake.reason
                          and self.latest.get("admission") == "normal" and not self.latest.get("reductions"))
        # Only a number that the user has set counts. Otherwise the card says it.
        own = self.limits is not None and (self.limits.is_custom("vram_gb") or
                                           self.mount.cfg.is_custom("guards", "xplane_vram_reserve_gb"))
        graphics = self.spare.graphics(now, opts, graphics, self.latest.get("graphics_mb") or 0,
                                       self.capacity.total_graphics if own else 0, self.capacity.imagery_mb,
                                       bool(self.latest.get("areas_full")), self.capacity.graphics)
        start, place, sure = None, {}, True
        if not self.camera_seen:
            if self.opening:
                self.expected = self.opening.place(now)
            start, place = self.start_at, {}
            # X-Plane's own choice is exact. The first reads can only correct
            # it, for example after loading a saved situation.
            if self.expected and (start is None or distance(*start, *self.expected[0]) < 10000):
                start, place = self.expected
                # In the menu of X-Plane the user can still choose another flight.
                sure = bool(self.start_at) or self.opening.chosen
        grant = 0
        if (self.request and not self.provider_stop and not reasons["network"] and self.peer and
                now-self.last < .6 and opts.show_models and not stopping):
            grant = self._credit(self.request, now, opts)
            # Charge exactly once, even when either datagram is lost.
            self.request = 0
        if self.peer:
            self.sent += 1
            limit = self._speed(opts)
            # Only the startup layer uses this choice. Live changes would make the worker replan.
            worker_options = asdict(opts)
            del worker_options["hide_roads"]
            message = packet(self.boot, "control", seq=self.sent, at=now, blocks=reasons,
                             grant=grant, options=worker_options, stop=stopping,
                             provider_stop=self.provider_stop,
                             building_focus=self.building_focus,
                             building_destination=getattr(self, "building_destination", None),
                             start=start, start_place=place, start_sure=sure,
                             graphics=graphics, urgent=self.spare.urgent, mbps=limit if limit < math.inf else 0)
            try:
                self.sock.sendto(message, self.peer)
            except OSError:
                pass
        if now-self.last_report > STATUS_GAP and self.latest:
            self.last_report = now
            record = dict(self.latest, pid=self.worker_pid, processes=len(self.slots),
                          imagery_graphics_mb=self.capacity.imagery_mb,
                          unknown_graphics=self.capacity.unknown_graphics,
                          worker_mb=round(self.capacity.worker_rss/MiB, 1),
                          graphics_short=self.spare.spent, **self._card(),
                          imagery_blocks=reasons, granted_bytes=self.issued,
                          restarts=self.restarts)
            limit = self._speed(opts)
            record.update(download_limit=round(limit) if limit < math.inf else None, held_by=self.brake.reason,
                          processor=round(self.brake.load))
            record["building_status"] = self.building_notice
            record["building_exclusions"] = self.layer.cells if self.layer and self.layer.active else 0
            self._publish(**record)
            message = record.get("message")
            # An explicit flight recording also needs short-lived placements
            # and turns. Reuse the existing one-second UI sample in that mode.
            if (self.recording or now-self.last_log > 30
                    or (message != self.last_status and now-self.last_log > 5)):
                log.info("Photogrammetry %s", json.dumps(record, separators=(",", ":")))
                self.last_status, self.last_log = message, now

    def _card(self):
        """The graphics card as a whole, for the record of a flight."""
        reading = self.spare.reading
        return {} if reading is None else dict(
            card_mb=reading.total, card_free_mb=reading.free, card_shared=reading.shared,
            simulator_graphics_mb=reading.simulator)

    def _withdraw(self):
        """Give the original buildings back. A running simulator keeps its layer."""
        if self.building_focus is not None:
            try:
                from . import building_pack
                building_pack.after_worker(self.root)
            except Exception as exc:
                self.building_notice = "Check the building layer before the next flight."
                log.warning("Could not empty the building overlay (%s)", type(exc).__name__)
        if self.layer is None:
            return
        try:
            from . import exclusion_layer
            if not exclusion_layer.withdraw(self.root):
                log.info("X-Plane is still running. The building layer stays until the next streaming start.")
        except Exception as exc:
            self.building_notice = "Check the building layer before the next flight."
            log.warning("Could not switch off the building layer (%s)", type(exc).__name__)

    def _terminate(self):
        if self.redirected:
            try:
                # A killed Windows venv launcher can leave the actual
                # converter holding its workspace lease until its timeout.
                if self.redirected.is_running():
                    self.redirected.terminate()
                    self.redirected.wait(timeout=1.)
            except psutil.Error:
                pass
        if self.child and self.child.poll() is None:
            try:
                self.child.terminate()
                self.child.wait(timeout=1.)
            except (OSError, subprocess.TimeoutExpired):
                log.warning("Could not stop photogrammetry process %d", self.child.pid)
        if self.child:
            # Drain final status before discarding the old sender and boot key.
            self._receive()

    def _control_due(self, now, next_control, previous_seq):
        # A positive request means the converter is already blocked. Let a
        # fresh request pull the next heartbeat forward, without polling the
        # broker faster, accumulating requests, or reserving bytes ahead.
        return now >= next_control or (
            self.last_seq != previous_seq and self.request > 0 and not self.provider_stop
            and now - self.last_credit >= CREDIT_INTERVAL
        )

    def _graphics_limits(self):
        # Mount workers intentionally use hardware.basic() (CPU and RAM
        # only). Resolve automatic VRAM once in the supervisor thread,
        # keeping the configured simulator reserve and manual limits.
        if self.limits is None or getattr(self.limits, "vram_gb", None) is not None:
            return
        try:
            try:
                from autoortho import hardware, limits
            except ImportError:
                import hardware
                import limits
            info = hardware.cached() or hardware.detect()
            if info.vram:
                self.limits = limits.from_config(self.mount.cfg, info)
        except Exception:
            log.warning("GPU memory unavailable. Keeping the conservative 3D limit.")

    def _run(self):
        try:
            self._graphics_limits()
            self._spawn()
            stop_by = None
            next_control = 0.
            restart_at = None
            while True:
                now = time.monotonic()
                if self.quit.is_set() and stop_by is None:
                    stop_by = now+2.
                    next_control = 0.
                if stop_by and now >= stop_by:
                    break
                if restart_at is not None:
                    # Keep draining bounded batches with the old identity
                    # until the replacement actually starts.
                    self._receive()
                    if stop_by:
                        break
                    if now >= restart_at:
                        self._spawn()
                        restart_at = None
                    else:
                        self.quit.wait(min(.2, restart_at-now))
                        continue
                previous_seq = self.last_seq
                self._receive()
                now = time.monotonic()
                if self.child.poll() is not None or now-self.last > 15:
                    self._terminate()
                    self._withdraw()
                    if stop_by:
                        break
                    if self.fault or self.restarts >= 3:
                        reason = self.fault or "Photogrammetry stopped after repeated failures"
                        self._publish(message=reason)
                        log.warning("%s. Satellite imagery is still available.", reason)
                        return
                    self.restarts += 1
                    restart_at = now + (1, 3, 10)[self.restarts-1]
                    self._publish(message="Restarting the photogrammetry worker")
                    continue
                if self._control_due(now, next_control, previous_seq):
                    self._control(now, bool(stop_by))
                    next_control = now + CONTROL_INTERVAL
                select.select([self.sock], [], [], max(.001, next_control-time.monotonic()))
            if self.latest.get("protocol"):
                log.info("Photogrammetry final %s", json.dumps(self.latest, separators=(",", ":")))
            self._publish(message="Photogrammetry stopped")
        except Exception:
            log.exception("Photogrammetry supervisor failed. Satellite imagery continues.")
            self._publish(message="Photogrammetry unavailable. See the AutoOrtho log.")
        finally:
            self._terminate()
            self._withdraw()
            self.sock.close()


def prepare(mount):
    try:
        opts = Options.read(getattr(mount.cfg, "photogrammetry", None))
        path = mount.cfg.paths.xplane_path
        plugin_message = "Install or update the X-Plane plugin in Settings."
        try:
            ready = opts.enabled and install.status(path) == "ready"
        except (install.SetupError, OSError, ValueError) as exc:
            # Even a missing or modified plugin must not leave a previously
            # published, verified exclusion layer active on the next start.
            ready = False
            plugin_message = str(exc)[:200]
        buildings, roads = opts.exclusions
        arm = ready and (buildings or roads)
        layer, notice = None, ""
        try:
            from . import exclusion_layer
            layer = exclusion_layer.arm(install.xplane_root(path), arm, auto_buildings=buildings, hide_roads=roads)
            if arm and layer is None:
                notice = "Building layer unavailable. Original scenery kept."
            elif layer:
                notice = layer.notice
        except PermissionError:
            notice = "Cannot access the building layer. Close X-Plane and check access to Custom Scenery and Output."
            log.warning("Building layer registration denied by the file system.")
        except Exception as exc:
            notice = (str(exc) if isinstance(exc, install.SetupError) else
                      "Could not verify the building layer. Check the scenery order.")
            log.warning("Building layer unavailable (%s)", type(exc).__name__)
        if not opts.enabled:
            publish(message="Photogrammetry is off.", building_status=notice)
            return None
        if not ready:
            publish(message=plugin_message, building_status=notice)
            return None
        supervisor = Supervisor(mount)
        supervisor.layer = layer
        supervisor.building_notice = notice
        if opts.show_models:
            from .opening import Opening
            supervisor.opening = Opening(supervisor.root)
        return supervisor
    except Exception as exc:
        publish(message=str(exc)[:200])
        log.warning("Photogrammetry unavailable: %s", exc)
        return None
