"""Replay the imagery veto on hypothetical mesh work.

No I/O or AutoOrtho imports. An empty list of reasons only means the imagery
workers saw no conflict. It cannot establish spare bandwidth, frame time,
memory or space for an actual job.
"""
from dataclasses import dataclass
from math import isfinite


INTERVAL_S = 0.25
MAX_AGE_S = 1.0
QUIET_S = 2.0
RESOURCES = ("network", "cpu", "disk")

# This is also the required trace schema. Missing observations must never
# silently turn into zeroes. A held image alone occupies no resource.
VETOES = {
    "stopping": RESOURCES,
    "startup": RESOURCES,
    "warm_jobs": RESOURCES,
    "warm_images": RESOURCES,
    "early_rows": RESOURCES,
    "ram_brake": RESOURCES,
    "live_network": ("network",),
    "live_queued": ("network",),
    "live_deferred": ("network",),
    "live_outstanding": ("network",),
    "stage_unknown": ("network",),
    "timeout_cluster": ("network",),
    "alternate_eligible": ("network",),
    "alternate_active": ("network",),
    "probe_due": ("network",),
    "probe_active": ("network",),
    "live_build": ("cpu", "disk"),
    "admission_waiters": ("cpu", "disk"),
    "native_peak": ("cpu",),
    "native_waiters": ("cpu",),
    "exact_rows": ("cpu", "disk"),
    "deferred_repairs": ("cpu", "disk"),
    "row_queue_bytes": ("disk",),
    "row_writing": ("disk",),
    "disk_brake": ("disk",),
    # Context only. A parked flight can still be starting and the .ter
    # queue can contain distant textures which will never be built.
    "starting": (),
    "load_ahead_waiting": (),
    "live_reads": (),
    "native_threads": (),
    "building_now": (),
    "build_weight_bytes": (),
}


@dataclass(frozen=True, slots=True)
class Sample:
    sequence: int
    generation: int
    at: float        # monotonic, before reading any gauges
    recorded: float  # when the complete observation became available
    values: dict[str, int]

    def __post_init__(self):
        if (type(self.sequence) is not int or self.sequence < 1
                or type(self.generation) is not int or self.generation < 1
                or not isfinite(self.at) or not isfinite(self.recorded)
                or self.recorded < self.at):
            raise ValueError("Invalid sample identity or time")
        if (not isinstance(self.values, dict) or self.values.keys() != VETOES.keys()
                or any(type(v) is not int or v < 0 for v in self.values.values())):
            raise ValueError("Incomplete or invalid imagery gauges")
        if self.values["native_threads"] > self.values["native_peak"]:
            raise ValueError("Native reservations exceed the observed peak")


class Observer:
    """One slot per mount process, including a single slot for shared mounts.

    Consume every sample, even between synthetic requests. Each worker must
    independently demonstrate uninterrupted quiet for each resource.
    """

    def __init__(self, workers: int):
        if type(workers) is not int or workers < 1:
            raise ValueError("Expected a positive number of workers")
        self._workers = workers
        self._last = {}
        self._quiet_since = {}
        self._reasons = {}

    def observe(self, worker: int, sample: Sample):
        if not 0 <= worker < self._workers:
            raise ValueError("Unexpected worker")
        previous = self._last.get(worker)
        if previous is not None and (
            sample.sequence <= previous.sequence or sample.generation < previous.generation
            or sample.at < previous.recorded
        ):
            raise ValueError("Out-of-order imagery sample")

        if (previous is None or sample.generation != previous.generation
                or sample.sequence != previous.sequence + 1
                or sample.recorded - previous.at > MAX_AGE_S):
            self._quiet_since[worker] = {}

        reasons = {key: set() for key in RESOURCES}
        for gauge, resources in VETOES.items():
            if sample.values[gauge]:
                for key in resources:
                    reasons[key].add(gauge)
        quiet = self._quiet_since[worker]
        for key in RESOURCES:
            if reasons[key]:
                quiet.pop(key, None)
            else:
                quiet.setdefault(key, sample.recorded)
        self._last[worker] = sample
        self._reasons[worker] = reasons

    def blockers(self, now: float) -> dict[str, set[str]]:
        """Reasons to defer each resource at this simulated request time."""
        if not isfinite(now) or any(s.recorded > now for s in self._last.values()):
            raise ValueError("Cannot use future samples")
        result = {key: set() for key in RESOURCES}
        if len(self._last) < self._workers:
            for reasons in result.values():
                reasons.add("missing_worker")
        for worker, sample in self._last.items():
            quiet = self._quiet_since[worker]
            for key, reasons in result.items():
                if now - sample.at > MAX_AGE_S:
                    reasons.add("stale_worker")
                elif key not in quiet:
                    reasons.update(self._reasons[worker][key])
                elif now - quiet[key] < QUIET_S:
                    reasons.add("settling")
        return result
