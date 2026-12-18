"""One bounded, cancellable scenery conversion lane, separate from imagery."""
from dataclasses import dataclass, field
import hashlib
import json
import logging
from queue import Empty, Full as QueueFull, Queue
import threading
import time

import shapely

from .airports import active_paths, Airports
from .options import MiB
from .planner import Pick
from .protocol import Row
from .rocktree import Deferred, Denied, Retry, Source, Transport, Unavailable
from .scenery import convert, Terrain
from .store import Full


log = logging.getLogger(__name__)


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
    cancel: threading.Event = field(default_factory=threading.Event)
    created: float = field(default_factory=time.monotonic)


@dataclass(slots=True)
class Outcome:
    job: Job
    row: Row | None = None
    error: str = ""
    why: str = ""
    duration: float = 0.
    transfer_s: float = 0.
    convert_s: float = 0.
    raw_error_m: float = 0.
    fit_error_m: float = 0.
    removed: int = 0
    reused: bool = False


class Builder:
    def __init__(self, xplane, mounts, store, gate, synthetic=False):
        self.xplane, self.mounts = xplane, mounts
        self.store, self.gate = store, gate
        self.synthetic = synthetic
        self.stage = "idle"
        self.source = self.transport = self.airports = None
        self.index_epoch = 0
        self.jobs, self.results = Queue(maxsize=1), Queue(maxsize=1)
        self.audit = Queue(maxsize=32)
        self.damaged = Queue(maxsize=32)
        self.maintenance = threading.Event()
        self.shutdown = threading.Event()
        self.trim_buffers = threading.Event()
        self.current = None
        self.thread = threading.Thread(name="PhotoConverter", target=self._run, daemon=True)
        self.thread.start()

    @property
    def network(self):
        tx = self.transport
        return (tx.requests, tx.bytes) if tx else (0, 0)

    def close(self):
        if self.current:
            self.current.cancel.set()
        self.shutdown.set()
        try:
            self.jobs.put_nowait(None)
        except Exception:
            pass
        self.thread.join(timeout=.45)

    def _check(self, *resources):
        if self.shutdown.is_set():
            raise Deferred("Worker stopping")
        self.gate.check(self.current.cancel, *resources)

    def _read(self, amount):
        if self.shutdown.is_set():
            raise Deferred("Worker stopping")
        self.gate.check(self.current.cancel, "network", amount=amount,
                        max_wait=1.5 if amount else 15)

    def _airports(self, epoch):
        if self.index_epoch == epoch and self.airports is not None:
            return self.airports
        self.stage = "indexing airports"
        self._check("cpu", "disk")
        paths = active_paths(self.xplane, self.mounts)
        with self.store.building_index() as folder:
            self.airports = Airports(paths, folder, lambda: self._check("cpu", "disk"))
        self.index_epoch = epoch
        return self.airports

    def _build(self, job, outcome):
        cell = job.pick.cell
        try:
            db = self._airports(job.epoch)
            self.stage = "checking terrain"
            self._check("cpu", "disk")
            mask = db.mask(cell)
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
            "grid": cell.key, "version": 2, "level": job.level,
            "terrain": [round(h, 2) for h in terrain.heights],
            "water": hex(terrain.water),
            "airport": hashlib.sha256(mask.wkb if mask is not None else b"").hexdigest(),
        }
        revision = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
        if job.cached:
            rec = self.store.records.get(job.cached)
            if rec and rec.protection != (context["airport"], context["water"]):
                raise ProtectionChanged("Airport or shoreline protection changed")
            if rec and rec.context == revision and self.store.verify(job.cached):
                outcome.row = self.store.protect(job.cached)
                if outcome.row:
                    outcome.reused = True
                    return
            if rec and rec.context == revision:
                rec.valid = False
                self.store.retired.add(job.cached)
        # A cheap precheck prevents large transfers into a full workspace.
        preflight = (52 if job.level == 18 else 6) * MiB
        self.store.reserve(preflight)
        self.store.release_space(preflight)
        self.stage = "receiving"
        start = time.monotonic()
        if self.synthetic:
            from .fixtures import boxes
            parts = boxes(cell, job.level)
        else:
            if not self.source:
                self.transport = Transport(self._read, self.gate.receive)
                self.source = Source(self.transport)
            parts = self.source.pieces(cell, job.level, lambda: self._check("cpu"))
            context["epoch"] = self.source.epoch
        outcome.transfer_s = time.monotonic() - start
        self.stage = "converting"
        self._check("cpu")
        start = time.monotonic()
        result = convert(cell, parts, terrain, job.texture, protected=mask,
                         synthetic=self.synthetic, check=lambda: self._check("cpu"))
        del parts
        outcome.convert_s = time.monotonic()-start
        outcome.fit_error_m = result.residual
        outcome.raw_error_m = result.raw_residual
        outcome.removed = result.removed
        self.stage = "publishing"
        self._check("disk")
        context["atlas"] = job.texture
        outcome.row = self.store.write(cell, job.pick.key, job.level, result, revision, context,
                                       lambda: self._check("disk"))

    def _run(self):
        try:
            while not self.shutdown.is_set():
                if self.trim_buffers.is_set():
                    if self.source:
                        self.source.reset()
                    self.trim_buffers.clear()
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
                    job = self.jobs.get(timeout=.5)
                except Empty:
                    continue
                if job is None:
                    break
                self.current = job
                outcome = Outcome(job)
                try:
                    self._build(job, outcome)
                except (Deferred, Denied, Retry, Unavailable, Full, OSError, ValueError,
                        shapely.errors.GEOSException) as exc:
                    outcome.error = type(exc).__name__
                    outcome.why = str(exc)[:130]
                except Exception as exc:
                    outcome.error = "Invalid"
                    outcome.why = type(exc).__name__
                    log.exception("Unexpected conversion failure")
                finally:
                    self.current = None
                    self.stage = "idle"
                outcome.duration = time.monotonic()-job.created
                self.results.put_nowait(outcome)
        finally:
            if self.transport:
                self.transport.close()
