"""Bounded SDK load emulation. Parse off-thread, finish on the flight loop."""
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
import time

from autoortho.photogrammetry.geo import above

from . import mesh


def parts(grid):
    """The finer cells inside a merged area."""
    key = int(grid, 16)
    merged, row, col = key >> 32, key >> 16 & 65535, key & 65535
    return [f"{merged-down << 32 | (row << down)+a << 16 | (col << down)+b:08x}"
            for down in range(1, merged+1) for a in range(1 << down) for b in range(1 << down)]


def home(grid):
    """The ordinary cell of a quarter. Any other area stands for itself."""
    return grid[-8:] if len(grid) > 10 else grid  # At least three digits above bit 32.


def containing(grid):
    """The larger areas around this one, merged or split."""
    return [f"{key:08x}" for key in above(int(grid, 16))]


class Loader:
    def __init__(self, host, renderer, recorder, delay_ms, fail, reference=None, start=0.):
        self.host, self.renderer, self.log = host, renderer, recorder
        self.delay, self.fail = delay_ms/1000., fail
        self.delays = {key: deque(v) for key, v in reference.loads(start).items()} if reference else {}
        self.matched_delays = self.late = self.replayed_failures = 0
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="OBJ8")
        self.pending = None
        self.waiting = set()  # In memory, but nothing shows them yet.
        self.assets, self.poses = {}, {}
        self.failed = 0
        self.replaced = self.duplicates = 0
        self.resident = self.merged = self.quarters = 0

    def complete(self, row):
        if not self.pending:
            return
        ident, began, job, target, failed = self.pending
        if row["frame"] < target or not job.done() or time.perf_counter()-began < self.delay:
            return
        self.pending = None
        if target and row["frame"] > target:
            self.late += 1
        try:
            data = job.result()
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            self.failed += 1
            self.host.finish(0)
            self.log.event(row, "invalid", ident, error=str(exc))
            return
        row["parse_ms"] = data.meta["parse_ms"]
        if ident == self.fail or failed:
            self.replayed_failures += int(failed)
            self.host.finish(0)
            self.log.event(row, "reference_failure" if failed else "injected_failure", ident)
            return
        if self.renderer:
            before = time.perf_counter()
            self.renderer.upload(ident, data, row)
            row["upload_cpu_ms"] = round(1000*(time.perf_counter()-before), 5)
        self.assets[ident] = data.meta
        self.resident += data.meta["gpu_bytes"]
        self.waiting.add(ident)
        self.host.finish(1)
        row["load_ms"] = round(1000*(time.perf_counter()-began), 4)
        self.log.event(row, "loaded", ident, **data.meta)

    def update(self, row):
        stats = self.host.stats
        if stats["pending"] and self.pending is None:
            k = self.host.stub.fake_head()
            path = self.host.path
            match = mesh.asset_id(path)
            delays = self.delays.get(match)
            target, failed, timing = 0, False, {}
            if delays:
                span, elapsed, failed = delays.popleft()
                target = row["frame"]+span
                timing = dict(reference_frame=target, reference_ms=round(1000*elapsed, 5), reference_failure=failed)
                self.matched_delays += 1
            self.log.event(row, "request", k, path=path, delay_ms=self.delay*1000., **timing)
            self.pending = (k, time.perf_counter(), self.worker.submit(mesh.load, self.host.root, path, mesh.reader(self.host.stub)),
                            target, failed)
        active = self.host.active(stats)
        if active is not self.poses or self.waiting:
            previous = {self.assets[k]["grid"]: k for k in self.poses}
            for k, pose in active.items():
                if self.poses.get(k) != pose:
                    tag = self.assets[k]["grid"]
                    old = previous.get(tag)
                    if old and old != k:
                        self.replaced += 1
                    self.log.event(row, "place", k, pose=pose, replaces=old if old != k else None)
            grids = {self.assets[k]["grid"] for k in active}
            tags = [int(grid, 16) >> 32 for grid in grids]
            # Two models on the same ground, also at different levels.
            self.duplicate = (len(grids) != len(active)
                              or any(not grids.isdisjoint(containing(grid)) for grid in grids))
            self.merged = sum(0 < tag < 256 for tag in tags)
            self.quarters = sum(tag >= 256 for tag in tags)
            self.waiting = {k for k in self.waiting if k not in active and self.host.stub.fake_held(k)}
            for k in list(self.assets):
                if k not in active and k not in self.waiting:
                    self.resident -= self.assets.pop(k)["gpu_bytes"]
                    if self.renderer:
                        self.renderer.release(k)
                    self.log.event(row, "drop", k)
            self.poses = active
            self.counts = Counter(self.assets[k]["level"] for k in active)
        self.duplicates += int(self.duplicate)
        row.update(active=len(active), resident_bytes=self.resident, terrain_fallback=self.host.stub.fake_read(11))
        row["pending"] = stats["pending"] + stats["objects"]
        # The plugin may hold these back until their whole group is ready.
        row["unseen"] = sum(self.merged > 0 or self.quarters > 0 or len(self.assets[k]["grid"]) > 8 for k in self.waiting)
        row["hidden"] = self.host.stub.fake_hidden()
        for key in ("probes", "loads", "drops", "credits", "errors"):
            row[key] = stats[key]
        for level in (16, 18, 19, 20, 21, 22):
            row[f"active{level}"] = self.counts[level]
        row["active_merged"] = self.merged
        row["active_quarters"] = self.quarters
        return active

    def close(self):
        self.worker.shutdown(wait=True, cancel_futures=True)
