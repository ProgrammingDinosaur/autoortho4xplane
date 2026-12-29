"""Read a bounded SDK reference recording and measure replay divergence."""
from bisect import bisect_left
from collections import defaultdict, namedtuple
import csv
import json
import math
import struct

from .capture import percentiles

HEADER = struct.Struct("<8s5I")
FRAME = struct.Struct("<8d21f8I")
EVENT = struct.Struct("<dIIQ16s6f")
Sample = namedtuple("Sample", "t clock lat lon alt cam_lat cam_lon cam_alt dt agl speed track bank "
                    "climb heading pitch roll fov zoom gpu sx sy dx dy camera_x camera_y camera_z "
                    "origin_lat origin_lon flags width height active "
                    "pending placements load_ms epoch")
Change = namedtuple("Change", "t frame action key asset x y z heading pitch roll")


def header(f):
    data = f.read(HEADER.size)
    if len(data) != HEADER.size:
        raise ValueError("Empty or incomplete reference recording")
    magic, size, event_size, n, m, full = HEADER.unpack(data)
    if magic != b"AOLAB002" or size != FRAME.size or event_size != EVENT.size:
        raise ValueError("Unsupported reference recording format")
    if not 0 < n <= 108000 or m > 65536:
        raise ValueError("No valid reference frames or invalid event count")
    return n, m, bool(full)


def first(path):
    with path.open("rb") as f:
        header(f)
        row = f.read(FRAME.size)
        if len(row) != FRAME.size:
            raise ValueError("Truncated first frame")
        return Sample(*FRAME.unpack(row))


class Reference:
    def __init__(self, path):
        with path.open("rb") as f:
            n, m, self.full = header(f)
            if path.stat().st_size != HEADER.size + n*FRAME.size + m*EVENT.size:
                raise ValueError("Truncated or extended reference recording")
            self.frames = [Sample(*v) for v in FRAME.iter_unpack(f.read(n*FRAME.size))]
            self.events = [Change(*v) for v in EVENT.iter_unpack(f.read(m*EVENT.size))]
        self.completed = []
        pending = {}
        last = 0
        for event in self.events:
            if (not last <= event.frame <= n or not math.isfinite(event.t)
                    or event.action not in b"RLFDP"):
                raise ValueError("Invalid SDK event")
            last = event.frame
            if event.action == ord("R"):
                pending[event.asset] = event
            elif event.action in b"LF" and event.asset in pending:
                request = pending.pop(event.asset)
                if event.t >= request.t:
                    self.completed.append((request, event))
        self.times = [r.t for r in self.frames]

    def loads(self, start=0.):
        """Count intervening callbacks. Event times include work within the frame."""
        first = bisect_left(self.times, start-1.e-7)
        by_asset = defaultdict(list)
        for request, result in self.completed:
            if request.frame >= first:
                by_asset[request.asset.hex()].append((max(1, result.frame-request.frame),
                                                       result.t-request.t, result.action == ord("F")))
        return by_asset

    def rows(self):
        for f in self.frames:
            row = f._asdict()
            if f.flags & 16 and not f.flags & 3:
                raise ValueError("Reference includes an invalid camera outside pause or replay")
            row["flags"] &= 3
            yield row

    def placements(self):
        origin = None
        events = iter(self.events)
        current = next(events, None)
        active = {}
        for i, frame in enumerate(self.frames):
            here = frame.origin_lat, frame.origin_lon
            if origin and origin != here and active:
                raise ValueError("Reference origin shifted while active. Use a local flight for locked playback.")
            origin = here
            while current and current.frame <= i:
                if current.action == ord("P"):
                    active[current.key] = current.asset.hex(), tuple(current[-6:])
                elif current.action == ord("D"):
                    active.pop(current.key, None)
                current = next(events, None)
            if len(active) != frame.active:
                raise ValueError(f"Reference inventory mismatch at callback {i}")
            yield active

    def summary(self):
        return dict(frames=len(self.frames), events=len(self.events), buffer_full=self.full,
                    lens_frames=sum(f.sx > 0 for f in self.frames),
                    gpu_approx_ms=percentiles([f.gpu*1000 for f in self.frames if 0 < f.gpu < 10]),
                    load_ms=percentiles([(r.t-q.t)*1000 for q, r in self.completed]))

    def measure(self, out, start):
        """Compare XPLM object inventories, independent of lab frustum culling."""
        result = self.summary()
        index = bisect_left(self.times, start-1e-7)
        expected, active, loaded = {}, {}, {}
        matched = same_count = same = nonempty = 0
        events = iter(self.events)
        event = next(events, None)
        invalid = 0
        with (out/"objects.jsonl").open(encoding="utf-8") as log, (out/"frames.csv").open(encoding="utf-8") as frames, \
                (out/"calibration.csv").open("x", encoding="utf-8", newline="") as dest:
            write = csv.writer(dest)
            write.writerow(("frame", "reference_frame", "active_expected", "active_lab", "asset_matches",
                            "missing", "extra", "gpu_total_approx_ms", "lab_photo_gpu_ms"))
            obj = json.loads(next(log, "null"))
            for row in csv.DictReader(frames):
                i = int(row["frame"])
                ref = index+i
                if ref >= len(self.frames):
                    break
                source = self.frames[ref]
                while event and event.frame <= ref:
                    if event.action == ord("P"):
                        expected[event.key] = event.asset.hex()
                    elif event.action == ord("D"):
                        expected.pop(event.key, None)
                    event = next(events, None)
                while obj and obj["frame"] <= i:
                    ident = obj["id"]
                    if obj["action"] == "loaded":
                        loaded[ident] = obj["asset"]
                    elif obj["action"] == "place":
                        active[ident] = loaded[ident]
                    elif obj["action"] == "drop":
                        active.pop(ident, None)
                        loaded.pop(ident, None)
                    obj = json.loads(next(log, "null"))
                a, b = set(expected.values()), set(active.values())
                invalid += int(len(a) != source.active or len(b) != int(row["active"]))
                shared = len(a & b)
                write.writerow((i, ref, source.active, len(b), shared, len(a)-shared, len(b)-shared,
                                f"{source.gpu*1000:.5f}" if 0 < source.gpu < 10 else "", row["photo_gpu_ms"]))
                matched += 1
                if a or b:
                    nonempty += 1
                    same_count += int(len(a) == len(b))
                    same += int(a == b)
        result.update(paired=matched, nonempty=nonempty, same_count=same_count, same_assets=same,
                      invalid_inventory=invalid)
        return result
