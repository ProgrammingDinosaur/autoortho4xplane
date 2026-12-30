"""Drive the shipped admission, credit and worker protocols without a mount."""
import json
import os
import secrets
import select
import threading
import subprocess
import sys
import time
from types import SimpleNamespace as NS

import numpy as np
import psutil

from autoortho.graphics_memory import Reading
from autoortho.photogrammetry.adaptive import Spare
from autoortho.photogrammetry.admission import Observer, Sample
from autoortho.photogrammetry.supervisor import CONTROL_INTERVAL, Supervisor
from .native import ROOT


class Pressure:
    """Recorded simultaneous imagery gauges, or an explicit quiet / contention schedule."""
    def __init__(self, trace=None, start=0., stress=False):
        self.stress = stress
        self.offline = False
        self.samples = []
        self.i = 0
        self.observer = None
        self.began = None
        self.waiting = False
        self.last = {}
        if trace:
            streams = sorted(trace.glob("*.jsonl")) if trace.is_dir() else [trace]
            for i, path in enumerate(streams):
                with path.open(encoding="utf-8") as f:
                    info = json.loads(next(f))
                    if info["version"] != 1 or info["workers"] != len(streams):
                        raise ValueError("Provide the complete pressure directory from one flight")
                    for line in f:
                        record = json.loads(line)
                        if "end" in record:
                            break
                        self.samples.append((i, Sample(**record)))
            if not self.samples:
                raise ValueError("No recorded pressure samples")
            self.samples.sort(key=lambda entry: entry[1].recorded)
            self.offset = self.samples[0][1].at + start
            if self.offset > self.samples[-1][1].recorded:
                raise ValueError("Pressure start is after the last sample")
            self.observer = Observer(len(streams))

    def blockers(self, now, share=False):
        if self.began is None and not self.waiting:
            self.began = now
        # Collect initial gauges while waiting, without consuming the trace.
        t = 0. if self.began is None else max(0., now-self.began)
        if self.observer:
            clock = self.offset+t
            while self.i < len(self.samples) and self.samples[self.i][1].recorded <= clock:
                i, sample = self.samples[self.i]
                self.observer.observe(i, sample)
                self.i += 1
            result = self.observer.blockers(clock, share)
        else:
            result = {"network": set(), "cpu": set(), "disk": set()}
        if self.offline:
            result["network"].add("offline replay")
        if self.stress:
            for name, key, start in (("network", "live_network", 4.), ("cpu", "native_waiters", 9.),
                                     ("disk", "row_writing", 13.)):
                if start <= t < start+2.5:
                    result[name].add(key)
        self.last = {k: sorted(v) for k, v in result.items()}
        return result


class Budget:
    """The lab supplies controlled spare capacity. The worker still enforces every limit."""
    worker_rss = imagery_mb = unknown_graphics = total_graphics = 0
    system_free = rss = ram_limit = 0  # No extra helpers, so replays stay comparable.

    def __init__(self, graphics, processor=None, threads=32):
        self.graphics, self.threads = graphics, threads
        self.measured = processor == "measured"  # The load of this PC, as in the application.
        self.steps = [tuple(map(float, step.split(":")))
                      for step in (processor if processor and not self.measured else "0:0").split(",")]
        self.total = 0.
        self.began, self.before, self.own = None, None, 0.

    def load(self):
        if self.measured:
            return self.total
        now = time.monotonic()
        others = [percent for at, percent in self.steps if now-(self.began or now) >= at]
        return min(100., (others or [0.])[-1]+self.own)

    def graphics_available(self, *args):
        return self.graphics

    def measure(self, now, handles, broker, child, limits, pid=None, senders=(), helpers=()):
        self.began = self.began or now
        self.total = psutil.cpu_percent()
        try:
            spent = sum(sum(psutil.Process(p).cpu_times()[:2]) for p in (pid or child.pid, *helpers))
        except psutil.Error:
            return
        if self.before:
            self.own = 100*(spent-self.before[1])/max(.25, now-self.before[0])/self.threads
        self.before = now, spent

    def guard(self, now, reasons, converting=False):
        if self.load() >= 90:  # As in the shipped Capacity.
            reasons["cpu"].add("CPU reserve")


class Parent(Supervisor):
    def __init__(self, root, xp, mode, options, pressure, test_cells=0, *, mesh_audit=False, centre=None,
                 processor=None, threads=32, card=None):
        mount = NS(cfg=NS(paths=NS(xplane_path=str(root)), photogrammetry=options),
                   mount_workers=(), _download_broker=NS(mesh_credit=lambda n, share=False: n))
        super().__init__(mount)
        pressure.offline = mode in ("fixture", "recorded")
        self.observer = pressure
        self.capacity = Budget(options.graphics_mb, processor, threads)
        self.spare = Spare(lambda: None)
        if card:
            total, others = card.split("=")
            self.card = int(total), [tuple(map(float, step.split(":"))) for step in others.split(",")]
            self.capacity.graphics = min(8192, max(1024, int(total)-5120)//8)
            self.spare.card = self._reading
        self.boot = secrets.token_bytes(16)
        self.next_control = 0.
        self.history = (root.parent/"status.jsonl").open("x", encoding="utf-8")
        self.started = time.monotonic()
        self.last = self.started
        self.mode = mode
        env = {k: v for k, v in os.environ.items()
               if k in ("AO_PHOTO_MERGE", "AO_PHOTO_SPLIT", "AO_PHOTO_JOIN") or not k.startswith(("AO_", "LAB_"))}
        env.update(PYTHONPATH=str(ROOT), USERPROFILE=str(root), HOME=str(root),
                   AO_PHOTO_PARENT=f"{self.sock.getsockname()[1]}/{self.boot.hex()}",
                   AO_PHOTO_XPLANE=str(root), AO_PHOTO_TEST_SOURCE=mode, AO_PHOTO_TEST_DEBUG="1",
                   AO_PHOTO_TEST_CELLS=str(test_cells), AO_PHOTOGRAMMETRY_TRACE="1",
                   AO_PHOTO_VIEW_TRACE=str(root.parent), LAB_AIRPORTS=str(xp), LAB_MODE=mode, OPENBLAS_NUM_THREADS="1",
                   OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", NUMEXPR_NUM_THREADS="1")
        if mesh_audit:
            env["LAB_MESH_AUDIT"] = "1"
            env["LAB_AUDIT_CENTRE"] = json.dumps(centre)
        with (root.parent/"worker.log").open("xb") as log:
            self.child = subprocess.Popen([sys.executable, "-m", "tools.photogrammetry.simulator.worker"],
                                          env=env, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                          creationflags=(subprocess.CREATE_NO_WINDOW |
                                                         subprocess.BELOW_NORMAL_PRIORITY_CLASS)
                                          if os.name == "nt" else 0)

        self.failure = None

    def _reading(self):
        """A graphics card with this much memory, filled by others along straight lines between the given times."""
        total, steps = self.card
        at = time.monotonic()-(self.capacity.began or time.monotonic())
        used = float(np.interp(at, *zip(*steps)))+(self.latest.get("graphics_mb") or 0)
        return Reading(total, max(0, int(total-used)), int(used))

    def _pump(self, stop):
        prev = self.last_seq
        self._receive()
        now = time.monotonic()
        if self.last_seq != prev:
            self.history.write(json.dumps(dict(at=now, status=self.latest, issued=self.issued,
                                                pressure=self.observer.last), separators=(",", ":"))+"\n")
        if self._control_due(now, self.next_control, prev):
            self._control(now, stop)
            self.next_control = now+CONTROL_INTERVAL
        if not stop:
            if self.fault or self.child.poll() is not None or now-self.last > 8:
                raise RuntimeError(self.fault or "Mesh worker unavailable. See worker.log")
            if self.observer.offline and self.latest.get("requests"):
                raise RuntimeError("Unexpected provider activity during offline replay")

    def _run_lab(self):
        # As in the application, broker grants must not run at monitor refresh
        # rate or stall behind a screenshot, a render pass or a GPU upload.
        try:
            while True:
                stopping = self.quit.is_set()
                self._pump(stopping)
                if stopping and self.child.poll() is not None:
                    break
                select.select([self.sock], [], [], max(.001, self.next_control-time.monotonic()))
        except Exception as exc:
            self.failure = exc

    def settle_endpoint(self):
        # The reference starts at the first accepted camera. In contrast, a
        # cold lab run includes time waiting for the plugin's one-second scan.
        path = self.root/"Output/AutoOrthoPhoto/endpoint.bin"
        deadline = time.monotonic()+8.
        while not path.is_file():
            self.poll()
            if time.monotonic() > deadline:
                raise RuntimeError("Timed out waiting for the photogrammetry worker")
            self.quit.wait(.02)
        # io.c scans once a second on its own thread. Do not drive a fake frame
        # or consume a request while waiting for the first publication.
        self.quit.wait(1.1)
        self.poll()

    def poll(self):
        if self.failure:
            raise self.failure
        return self.latest

    def __enter__(self):
        self.thread = threading.Thread(target=self._run_lab, name="LabSupervisor", daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.quit.set()
        self.thread.join(timeout=3.)
        self._terminate()
        if self.thread.is_alive():
            self.thread.join(timeout=.5)
        self.history.close()
        self.sock.close()
        if exc[0] is None:
            self.poll()
            if self.child.returncode:
                raise RuntimeError(f"Worker exit {self.child.returncode}. See worker.log")
