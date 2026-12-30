"""Opt-in mount-worker imagery pressure reports and bench diagnostics.

Keep the dependency on the imagery implementation here. Never instantiate a
lazy getter, drive the flight tracker, poll a broker or reset a stats peak.
"""
from dataclasses import asdict
import json
import logging
import os
from pathlib import Path
import socket
import threading
import time
import uuid

from .admission import INTERVAL_S, MAX_AGE_S, Sample


log = logging.getLogger(__name__)
MAX_SAMPLES = 64_000  # over four hours at 4 Hz per worker


class ImagerySampler:
    """One consumer per process. Each latch uses its producer's lock."""

    def __init__(self, imagery):
        self.g = imagery
        self.native_peak = 0
        self.graphics = None
        self.alternate_eligible = 0
        self.alternate_started = False
        self.probe_started = False
        self._row_lock = threading.Lock()
        self._rows = self._row_peak = 0
        self._row_writes = None
        self._sequence = self._generation = 0
        self._phase = None
        self._since = time.monotonic()

    def watch_row(self, future):
        # Count submissions until completion, including queued jobs that
        # are cancelled before running. No reference to a row or its JPEG.
        with self._row_lock:
            self._rows += 1
            self._row_peak = max(self._rows, self._row_peak)
        future.add_done_callback(self._row_done)

    def _row_done(self, future):
        with self._row_lock:
            self._rows -= 1

    def _startup(self, values):
        g = self.g
        tracker = g.datareftracker
        connected = bool(tracker.connected and tracker.data_valid)
        starting = bool(g._flight_start.starting)
        warm = g.start_warm_state
        phase = (connected, starting, warm._armed_at, warm.plans)
        if phase != self._phase:
            self._phase = phase
            self._generation += 1

        # The .ter queue and retained warm tiles are not work in progress.
        # _order contains only unfinished items. Never wait for a planning
        # round (it can itself be waiting on imagery).
        pending_focus = starting and warm.settings.on and (
            not warm.armed or warm.estimate.planned is None
        )
        values["starting"] = int(starting)
        values["startup"] = int(not connected or pending_focus)
        values["warm_jobs"] = (
            len(warm._order) + len(warm._adopt) + len(warm._finishing) + len(warm._releases)
        )
        idle = warm.idle_gap_hook
        with warm._lock:
            outstanding = sum(warm._out.values())
        # Withdrawing the final entries on focus empties _active before
        # poll() has a chance to refresh its previous outstanding count.
        if warm.armed and idle is not None and idle._active:
            outstanding += idle._outstanding
        values["warm_images"] = outstanding
        values["early_rows"] = int(g.spatial_prefetcher._early is not None)
        ahead = g.terrain_load_ahead
        values["load_ahead_waiting"] = ahead.waiting() if ahead is not None else 0

    def _downloads(self, values, at):
        controller = self.g.live_pressure_controller
        with controller._condition:
            # A rise and fall entirely between samples still resets quiet.
            values["live_network"] = int(
                controller._network_pressure or (controller._network_clear_since or 0) > self._since
            )
            values["live_build"] = int(
                controller._build_pressure or (controller._build_clear_since or 0) > self._since
            )
            values["live_reads"] = controller._live_reads

        getter = self.g.chunk_getter._instance  # __getattr__ would start it
        stage = getter._async_stage if getter is not None else None
        values["live_queued"] = getter.live_queue.qsize() if getter is not None else 0
        values["stage_unknown"] = int(stage is None)
        if stage is None:
            values.update(live_outstanding=0, live_deferred=0, alternate_eligible=0,
                          alternate_active=0, timeout_cluster=0)
            return
        with stage._lock:
            values["live_outstanding"] = max(0, stage._outstanding - stage._background_outstanding)
            values["alternate_eligible"] = self.alternate_eligible
            values["alternate_active"] = int(self.alternate_started or stage._rescue is not None)
            self.alternate_eligible = 0
            self.alternate_started = False
            failures = stage._bi_timeouts
            values["timeout_cluster"] = int(len(failures) == failures.maxlen and at - failures[0] < 15)
        values["live_deferred"] = stage._deferred.live_size()

    def _recovery(self, values, at):
        g = self.g
        registry = g.unanswered_chunks
        with registry._lock:
            # Only the bounded recovery table (at most 64 deadlines).
            # Never walk the download heap or the five-minute hold table.
            values["probe_due"] = sum(
                entry[0] <= at + MAX_AGE_S and at < entry[1]
                for entry in registry._probes.values()
            )
            values["probe_active"] = int(self.probe_started or registry._active_probe is not None)
            self.probe_started = False
            values["deferred_repairs"] = len(registry._deferred_rows)
        with self._row_lock:
            values["exact_rows"] = self._row_peak
            self._row_peak = self._rows
        return self._row_pressure(values)

    def _row_pressure(self, values):
        """Distinguish memory-only rows from imminent or active persistence."""
        cache = self.g.dynamic_dds_cache
        if cache is None:
            self._row_writes = None
            values.update(row_queue_bytes=0, row_writing=0)
            return False
        with cache._partial_row_condition:
            queued = cache._partial_row_queue_bytes
            # A whole write can start and finish between two 4 Hz samples.
            writes = (getattr(cache, "_partial_row_persisted", 0),
                      getattr(cache, "_partial_row_not_persisted", 0))
            writing = (getattr(cache, "_partial_row_active", True) or
                       (self._row_writes is not None and writes != self._row_writes))
            self._row_writes = writes
            values.update(row_queue_bytes=queued, row_writing=int(writing))
            if not queued or writing or not hasattr(cache, "_grace_left_locked"):
                return False
            # Match the cache worker's early-write paths. Only peek at the
            # head. Taking due rows would mutate the queue and call tile code.
            if (cache._partial_row_stop or cache._partial_row_flushers
                    or cache._partial_row_released or queued >= cache._partial_row_queue_soft
                    or queued > cache._partial_row_hold_bytes):
                return False
            # Reserve two sample lifetimes before the oldest possible write.
            # A control grant expires in 0.4 s, even if a sample is lost.
            left = cache._grace_left_locked()
            return left is not None and left > 2 * MAX_AGE_S

    def sample(self):
        at = time.monotonic()
        g = self.g
        values = {
            "stopping": int(g.is_shutdown_requested()),
            "ram_brake": int(g.ram_brake.engaged_now),
            "disk_brake": int(g.disk_brake._engaged),
        }
        self._startup(values)
        self._downloads(values, at)
        in_grace = self._recovery(values, at)
        gate = g._live_tile_admission
        with gate._cond:
            values["building_now"] = gate._held
            values["build_weight_bytes"] = gate._weight
            values["admission_waiters"] = len(gate._queue)
        with g._active_native_builds_lock:
            active = g._active_native_thread_count
            values["native_threads"] = active
            values["native_peak"] = max(active, self.native_peak)
            values["native_waiters"] = len(g._native_build_waiters)
            self.native_peak = active
        self._since = at
        self._sequence += 1
        return Sample(self._sequence, self._generation, at, time.monotonic(), values, row_queue_in_grace=in_grace)


class Recorder:
    """One off-path sampler for both runtime and the optional bounded trace."""

    def __init__(self, imagery, directory, target=None):
        self._imagery = imagery
        self._path = Path(directory) / f"pressure-{uuid.uuid4().hex}.jsonl" if directory else None
        self._target = target
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="ImageryPressure", daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=0.5)

    def _run(self):
        out = sock = None
        sampler = ImagerySampler(self._imagery)
        try:
            if self._target:
                from .coordination import address, packet
                dest, key = address(self._target)
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setblocking(False)
            if self._path:
                try:
                    workers = int(os.environ.get("AO_MOUNT_WORKER_COUNT", "1"))
                    out = self._path.open("x", encoding="utf-8", newline="\n")
                    header = dict(version=1, workers=workers, parent=os.getppid(), pid=os.getpid())
                    out.write(json.dumps(header) + "\n")
                except OSError:
                    log.exception("Cannot open imagery pressure trace")
            self._imagery._imagery_observer = sampler
            while out or sock:
                sample = sampler.sample()
                data = asdict(sample)
                if out:
                    out.write(json.dumps(data, separators=(",", ":")) + "\n")
                    if sample.sequence % 4 == 0:
                        out.flush()
                    if sample.sequence >= MAX_SAMPLES:
                        out.write(json.dumps({"end": time.monotonic()}) + "\n")
                        out.close()
                        out = None
                if sock:
                    # An unopened getter has no direct transfers. A failed
                    # broker connection or a real synchronous stage vetoes
                    # all new network grants, including mid-flight fallback.
                    g = self._imagery
                    if g._http2_client_failed or not g._broker_env_configured():
                        data["values"]["stage_unknown"] = 1
                    elif g.chunk_getter._instance is None:
                        data["values"]["stage_unknown"] = 0
                    try:
                        # A dormant regional mount may never run the lazy
                        # flight tracker. Keep the raw trace conservative.
                        dormant = (g.chunk_getter._instance is None and not g._dsf_open_count
                                   and not g.start_warm_state.armed)
                        # Where imagery expects the aircraft, from the first
                        # detailed reads or the simulator's own position.
                        start = g.start_warm_state.estimate.focus
                        sock.sendto(packet(key, "sample", pid=os.getpid(), sample=data, start=start,
                                           dormant=dormant, graphics=sampler.graphics), dest)
                    except OSError:
                        pass  # A gap expires permits in the parent.
                if self._stop.wait(max(0.0, sample.at + INTERVAL_S - time.monotonic())):
                    break
            if out:
                out.write(json.dumps({"end": time.monotonic()}) + "\n")
        except Exception:
            log.exception("Stopped imagery pressure diagnostics")
        finally:
            self._imagery._imagery_observer = None
            if sock:
                sock.close()
            if out:
                out.close()


class CameraTrace:
    """Opt-in copy of accepted plugin views for replay. Never wait for disk in poll()."""
    def __init__(self, folder):
        import queue

        self.path = Path(folder)/f"views-{uuid.uuid4().hex}.csv"
        self.queue = queue.Queue(maxsize=128)
        self.last = None
        self.dropped = 0
        self.shutdown = threading.Event()
        self.thread = threading.Thread(target=self._write, name="PhotoViews", daemon=True)
        self.thread.start()

    def observe(self, view, stamp):
        if view is None or self.last is view or self.shutdown.is_set():
            return
        import queue

        self.last = view
        try:
            self.queue.put_nowait((stamp, view, self.dropped))
        except queue.Full:
            self.dropped += 1

    def _write(self):
        import csv
        import queue
        from dataclasses import fields

        from .protocol import View
        columns = [f.name for f in fields(View)]
        try:
            with self.path.open("x", newline="", encoding="utf-8") as out:
                writer = csv.writer(out)
                writer.writerow(["received", "dropped", *columns])
                count = 0
                while count < MAX_SAMPLES and not (self.shutdown.is_set() and self.queue.empty()):
                    try:
                        stamp, view, dropped = self.queue.get(timeout=.1)
                    except queue.Empty:
                        continue
                    writer.writerow([stamp, dropped, *(getattr(view, c) for c in columns)])
                    count += 1
                    if count % 8 == 0:
                        out.flush()
        except OSError:
            log.warning("Camera trace unavailable")
        finally:
            self.shutdown.set()

    def close(self):
        self.shutdown.set()
        self.thread.join(timeout=.35)
