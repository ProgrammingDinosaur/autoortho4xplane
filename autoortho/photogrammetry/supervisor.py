"""One parent arbiter for every mount process and a supervised scenery worker."""
from dataclasses import asdict
import json
import logging
import os
from pathlib import Path
import secrets
import select
import subprocess
import sys
import threading
import time

import psutil

from . import install
from .admission import Observer, Sample
from .coordination import LOCAL, MAX_CREDIT, MAX_PACKET, channel, packet, unpack
from .options import MAX_MESH_MBPS, MiB, Options


log = logging.getLogger(__name__)
_latest = {}
STATUS_GAP = 1.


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

    def measure(self, now, handles, broker, child, limits, worker_pid=None, senders=()):
        worker_pid = worker_pid or child.pid
        required = {worker_pid, child.pid, *(m.pid for m in handles), *senders}
        pids = {os.getpid(), *required}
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
                elif pid in self.previous:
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
        # The configured total covers imagery first. Reserve no more than
        # one eighth for meshes, including simultaneous old and new objects.
        vram = getattr(limits, "vram_gb", 0) or 0
        self.total_graphics = int(vram*1024)
        self.graphics = min(8192, int(vram*128)) if vram else 512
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
        self.fault = ""
        self.restarts = 0
        self.last_report = self.last_log = 0.
        self.last_status = ""
        self.budget = 0.
        self.issued = 0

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
            self.sock.close()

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
            AO_RUN_MODE="photogrammetry",
            AO_PHOTO_PARENT=f"{self.sock.getsockname()[1]}/{self.boot.hex()}",
            AO_PHOTO_XPLANE=str(self.root), AO_PHOTO_PPID=str(os.getpid()),
            AO_PHOTO_MOUNTS=json.dumps([str(p) for p in self.mount._active_mountpoints]),
            OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
            NUMEXPR_NUM_THREADS="1", VECLIB_MAXIMUM_THREADS="1",
        )
        args = [sys.executable]
        if not getattr(sys, "frozen", False):
            parent = str(Path(__file__).resolve().parents[2])
            env["PYTHONPATH"] = parent + os.pathsep + env.get("PYTHONPATH", "")
            args.extend(("-m", "autoortho.photogrammetry.worker"))
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
                 if os.name == "nt" else 0)
        self.child = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      creationflags=flags, close_fds=True)
        publish(message="Starting photogrammetry", pid=self.child.pid)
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
                        if (msg.get("dormant") is True and self.latest.get("camera")
                                and time.monotonic()-self.last < 1):
                            # The plugin has a live camera and this mount
                            # has never opened scenery or started any warm
                            # work. Every other pressure veto still applies.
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
                    if (msg["kind"] != "status"
                            or msg["seq"] <= self.last_seq or self.peer not in (None, addr)
                            or not 0 <= time.monotonic()-msg["at"] < 1):
                        continue
                    if self.peer is None:
                        _, self.redirected = _launcher(msg["pid"], (self.child.pid,))
                    if msg["pid"] != self.worker_pid:
                        continue
                    self.peer, self.last_seq = addr, msg["seq"]
                    self.last = time.monotonic()
                    self.request = max(0, min(MAX_CREDIT, int(msg["request"])))
                    self.latest = msg["status"]
                    if msg.get("fatal"):
                        self.fault = str(msg["fatal"])[:200]
            except (ValueError, KeyError, TypeError, OverflowError):
                continue

    def _credit(self, demand, now, options):
        # Broker-owned tokens cover *all* origins. This secondary cap can
        # only reduce the grant. It never establishes bandwidth by itself.
        limit = min(MAX_MESH_MBPS, options.max_mbps or MAX_MESH_MBPS)*125000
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
            amount = broker.mesh_credit(ask)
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
                                  self.limits, self.worker_pid, self.senders)
            self.last_measure = now
        blocks = self.observer.blockers(time.monotonic())
        self.capacity.guard(now, blocks, self.latest.get("stage") == "converting")
        graphics = self.capacity.graphics_available(now, self.slots, self.graphics_gauges)
        if not hasattr(broker, "mesh_credit"):
            blocks["network"].add("shared broker unavailable")
        if not opts.enabled or not opts.show_models or stopping:
            for reasons in blocks.values():
                reasons.add("hidden")
        reasons = {resource: sorted(items) for resource, items in blocks.items()}
        grant = 0
        if (self.request and not reasons["network"] and self.peer and
                now-self.last < .6 and opts.show_models and not stopping):
            grant = self._credit(self.request, now, opts)
            # Charge exactly once, even when either datagram is lost.
            self.request = 0
        if self.peer:
            self.sent += 1
            message = packet(self.boot, "control", seq=self.sent, at=now, blocks=reasons,
                             grant=grant, options=asdict(opts), stop=stopping,
                             graphics=min(opts.vram_budget_mb, graphics))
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
                          imagery_blocks=reasons, granted_bytes=self.issued,
                          restarts=self.restarts)
            publish(**record)
            message = record.get("message")
            if now-self.last_log > 30 or (message != self.last_status and now-self.last_log > 5):
                log.info("Photogrammetry %s", json.dumps(record, separators=(",", ":")))
                self.last_status, self.last_log = message, now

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
            self.redirected = None
        if self.child and self.child.poll() is None:
            try:
                self.child.terminate()
                self.child.wait(timeout=1.)
            except (OSError, subprocess.TimeoutExpired):
                log.warning("Could not stop photogrammetry process %d", self.child.pid)

    def _run(self):
        try:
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
                    if stop_by:
                        break
                    if now >= restart_at:
                        self._spawn()
                        restart_at = None
                    else:
                        self.quit.wait(min(.2, restart_at-now))
                        continue
                self._receive()
                now = time.monotonic()
                if self.child.poll() is not None or now-self.last > 15:
                    self._terminate()
                    if stop_by:
                        break
                    if self.fault or self.restarts >= 3:
                        reason = self.fault or "Photogrammetry stopped after repeated failures"
                        publish(message=reason)
                        log.warning("%s. Satellite imagery is still available.", reason)
                        return
                    self.restarts += 1
                    restart_at = now + (1, 3, 10)[self.restarts-1]
                    publish(message="Restarting the photogrammetry worker")
                    continue
                if now >= next_control:
                    self._control(now, bool(stop_by))
                    next_control = now+.10
                select.select([self.sock], [], [], max(.001, next_control-time.monotonic()))
            if self.latest.get("protocol"):
                log.info("Photogrammetry final %s", json.dumps(self.latest, separators=(",", ":")))
            publish(message="Photogrammetry stopped")
        except Exception:
            log.exception("Photogrammetry supervisor failed. Satellite imagery continues.")
            publish(message="Photogrammetry unavailable. See the AutoOrtho log.")
        finally:
            self._terminate()
            self.sock.close()


def prepare(mount):
    try:
        if not Options.read(getattr(mount.cfg, "photogrammetry", None)).enabled:
            return None
        found = install.status(mount.cfg.paths.xplane_path)
        if found != "ready":
            publish(message="Install or update the X-Plane plugin in Settings.")
            return None
        return Supervisor(mount)
    except Exception as exc:
        publish(message=str(exc)[:200])
        log.warning("Photogrammetry unavailable: %s", exc)
        return None
