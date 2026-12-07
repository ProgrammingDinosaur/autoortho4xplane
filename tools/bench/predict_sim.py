"""Replay a flight's demand through a prefetch model and a capacity model.

    python tools/bench/predict_sim.py D:\\ao-traces\\mx-a.trace [--line 36] [--cores 8]
        [--radius 40] [--matrix] [--zoom-shift 1] [--json out.json]

The prediction plan's simulator (docs/developer/prediction-plan.md, P0 and
Gate 0). It takes what X-Plane asked for in a recorded flight (each
texture's levels and when, ``scorecard.texture_opens``) and the aircraft's
path, and replays them through a model of the prefetcher and a model of
capacity. No network, no X-Plane, seconds per run.

**Candidates.**

* ``current``: today's velocity prefetch (``SpatialPrefetcher``,
  getortho.py) as the plan's findings describe it. Points along the 60 s
  average heading (``hdg`` is the magnetic heading: F8) every
  ``min(radius / 2, 15 nm)`` out to ten minutes ahead; the textures under
  those points (F1) and the zoom-18 ones within the radius; a new plan only
  after a quarter radius or 10 degrees (F2: textures beside the line are
  never looked at again). Each gets the level the rings give a lead ahead
  (``paging_split``); far ones are fetched first, near ones at full
  detail in order of the time until the aircraft is over them (F4).
* ``patched``: the same with F1, F2, F4 and F8 patched: every texture
  within the radius of the path, looked at every cycle, ordered by the
  moment it crosses the ring of the level it needs, along the true track.

* ``shipped``: the prefetcher as built (stage PF, 2026-12-06). It calls the
  code's own rule (``autoortho/prefetch_corridor.py``) with the code's
  constants: the speed limit (F9), the ring margin, the packaged lead, and
  the share of downloads and builds prefetch keeps while X-Plane's reads
  are built (F6).

All get the load-ahead: when X-Plane loads an area (its ``.ter`` opens,
traced since 2026-12-02; in older traces 30 s before a texture's first ask,
as X-Plane reads the load level 20 to 45 s after opening an area's ``.ter``
files), the level the rings give at that moment. ``current`` and ``patched``
do not work while X-Plane's own reads are being built (F6) or below 25 m/s
(F9). As the plan asks, a planned level counts as a finished file (the level
builder, P3, comes whichever candidate wins).

**What all know exactly:** X-Plane's rings, as measured in the trace
(``scorecard.ring_analysis``: the distance it measures, the ring constant,
and whether levels count from the top of the file, F7). The candidates
differ in where they look, when and in what order, not in the ring model.

**Capacity.** Downloads: the line (Mbit/s) over the chunk size (9 KB, the
chunk store's average), capped by requests in flight over their latency
(``provider_max_in_flight``, 320, over 0.2 s: the line binds first at any
speed the matrix runs).
Builds: pixels per second per core times AutoOrtho's share of the cores.
A level costs its own chunks and pixels (coarser levels come from it).
X-Plane's asks that find their level not ready are built first, and X-Plane
waits for them.

**Output** per candidate: ready share by level in flight and while
loading, miss causes (``never``: the texture was never planned;
``coarse``: planned only at a coarser level; ``late``: planned but not
finished), X-Plane's wait, all of it also by segment of the flight
(``scorecard.Segments``: climb, cruise, low level and so on), the lead each ask had (from the first plan of
its level or a finer one) and would have needed (its level's chunks and
pixels alone at the given capacity), the waste (planned chunks of levels
X-Plane did not read afterwards) and the chunks downloaded. ``--matrix``
runs line speeds 5, 20 and 100 Mbit/s, 4, 8 and 16 cores and zoom shifts
-1, 0 and +1 (every texture built one zoom level coarser, as recorded, or
one finer: a quarter or four times the chunks, the rings unchanged as F7
says). The flights of 2026-12-01 built their zoom-16 textures at zoom 17
(8192 px), so for them the shifts are the plan's zooms 16, 17 and 18.

**Limits.** The textures are those the trace opened: a texture X-Plane
never opened cannot be planned here, so waste is a lower bound. The
current prefetcher's coordinator (admission, retries, slots) is not
modelled. The levels of opens that native reads served are in the trace
only since 2026-12-02 (``levels`` on the release): in older traces those
asks are missing, which on a warm flight leaves mostly the misses. Gate 0
compares the two candidates against the definition of done in flight:
95 % ready cold. Its 99 % warm is met here by construction (every level
built is kept; the disk budget is not modelled), so warm is read in
flight, not here.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import re
import sys
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import scorecard  # noqa: E402

from autoortho import prefetch_corridor, read_trace, streaming_options  # noqa: E402

LOAD_LEVEL = scorecard.LOAD_LEVEL
NOT_READY = LOAD_LEVEL + 1
CHUNK_PX = 256
NM = 1852.0
CYCLE_S = 5.0
STEP_S = 1.0
AREA_LOAD_LEAD_S = 30.0
REPEAT_ASK_S = 60.0
TER_RE = re.compile(r".*/(\d+)[-_](\d+)[-_](\D*?)(\d{2})(?:_(?:sea|water)_overlay)?\.ter$",
                    re.IGNORECASE)
DONE_COLD = 0.95


# ----------------------------------------------------------------- demand


@dataclass
class Texture:
    key: str
    zoom: int
    row: int
    col: int
    maptype: str
    width: int
    lat: float
    lon: float
    size_m: float
    x: float = 0.0
    y: float = 0.0


@dataclass
class Ask:
    t: float
    key: str
    level: int
    phase: str
    segment: str = "cruise"


def flight_demand(events: list):
    """(textures, asks, area loads by texture) of a trace."""
    opens = scorecard.texture_opens(events)
    first_pos = next((float(e["t"]) for e in events if e.get("op") == "pos"), None)
    segments = scorecard.Segments(scorecard.Positions(events))
    textures: Dict[str, Texture] = {}
    asks: List[Ask] = []
    last: Dict[Tuple[str, int], float] = {}
    for record in opens:
        width = record.width
        if width is None:
            continue
        if record.key not in textures:
            lat, lon, size_m = scorecard.texture_geometry(record)
            textures[record.key] = Texture(
                record.key, record.zoom, record.row, record.col, record.maptype,
                width, lat, lon, size_m,
            )
        level = record.level
        if level is None or record.served is None:
            continue
        seen = last.get((record.key, level))
        if seen is not None and record.t - seen < REPEAT_ASK_S:
            continue
        last[(record.key, level)] = record.t
        phase = "flight" if first_pos is not None and record.t > first_pos else "loading"
        asks.append(Ask(record.t, record.key, level, phase, segments.at(record.t)))
    loads: Dict[str, float] = {}
    for event in events:
        if event.get("op") != "open":
            continue
        match = TER_RE.match(str(event.get("path", "")))
        if match is None:
            continue
        row, col, maptype, zoom = match.groups()
        key = f"{row}_{col}_{maptype}{zoom}"
        if key in textures and key not in loads:
            loads[key] = float(event.get("t", 0.0))
    if not loads:
        for ask in asks:
            loads.setdefault(ask.key, max(0.0, ask.t - AREA_LOAD_LEAD_S))
    asks.sort(key=lambda a: a.t)
    return textures, asks, loads


# ------------------------------------------------------------------ track


class Track:
    """The aircraft's path, on a flat projection around its first point."""

    def __init__(self, events: list):
        self.samples = [e for e in events if e.get("op") == "pos"]
        if not self.samples:
            raise ValueError("the trace has no aircraft positions")
        self.lat0 = float(self.samples[0]["lat"])
        self.lon0 = float(self.samples[0]["lon"])
        self.kx = 111320.0 * math.cos(math.radians(self.lat0))
        self.ky = 110574.0
        self.times = [float(s["t"]) for s in self.samples]
        self.points = [
            (self.project(float(s["lat"]), float(s["lon"])), float(s.get("agl_m") or 0.0),
             float(s.get("hdg") or 0.0), float(s.get("gs") or 0.0))
            for s in self.samples
        ]

    def project(self, lat, lon):
        return (lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky

    def unproject(self, x, y):
        return self.lat0 + y / self.ky, self.lon0 + x / self.kx

    @property
    def start(self):
        return self.times[0]

    @property
    def end(self):
        return self.times[-1]

    def _index(self, t):
        return max(0, min(len(self.times) - 1, bisect.bisect_right(self.times, t) - 1))

    def at(self, t):
        """((x, y), agl, magnetic heading, ground speed) at ``t``."""
        i = self._index(t)
        (x0, y0), agl0, hdg, gs = self.points[i]
        if i + 1 < len(self.times) and self.times[i + 1] > self.times[i]:
            f = min(1.0, max(0.0, (t - self.times[i]) / (self.times[i + 1] - self.times[i])))
            (x1, y1), agl1, _h, _g = self.points[i + 1]
            return (x0 + (x1 - x0) * f, y0 + (y1 - y0) * f), agl0 + (agl1 - agl0) * f, hdg, gs
        return (x0, y0), agl0, hdg, gs

    def averaged(self, t, window=60.0):
        """The 60 s average heading and speed the current prefetcher uses."""
        i0 = bisect.bisect_left(self.times, t - window)
        i1 = self._index(t)
        sx = sy = speed = 0.0
        n = 0
        for i in range(i0, i1 + 1):
            _p, _a, hdg, gs = self.points[i]
            sx += math.sin(math.radians(hdg))
            sy += math.cos(math.radians(hdg))
            speed += gs
            n += 1
        if n == 0:
            _p, _a, hdg, gs = self.points[i1]
            return hdg, gs
        return (math.degrees(math.atan2(sx, sy)) + 360.0) % 360.0, speed / n

    def true_track(self, t, window=5.0):
        """True track and speed over the last ``window`` seconds (F8)."""
        (x0, y0), _a0, hdg, gs = self.at(t - window)
        (x1, y1), _a1, _h, _g = self.at(t)
        dx, dy = x1 - x0, y1 - y0
        moved = math.hypot(dx, dy)
        if moved < 1.0:
            return hdg, gs
        return (math.degrees(math.atan2(dx, dy)) + 360.0) % 360.0, moved / window


# ------------------------------------------------------------------ rings


@dataclass
class Rings:
    """X-Plane's rings as the trace measured them."""

    k: float = 3700.0
    rule: str = "top_of_file"
    distance: str = "ground_m"

    def full_px(self, texture):
        return texture.width if self.rule == "own_px" else scorecard.TOP_OF_FILE_PX

    def edge_m(self, texture, level):
        """Ground distance to the near edge inside which ``level`` is read."""
        return 2 ** level * self.k * texture.size_m / self.full_px(texture)

    def centre_m(self, texture, level, agl=0.0):
        """The same as a horizontal distance to the centre."""
        reach = texture.size_m / 2 + self.edge_m(texture, level)
        if self.distance == "d3_m":
            return math.sqrt(max(0.0, reach * reach - agl * agl))
        return reach

    def level_at(self, texture, ground_m, agl=0.0):
        distance = ground_m if self.distance == "ground_m" else math.hypot(ground_m, agl)
        edge = distance - texture.size_m / 2
        for level in range(LOAD_LEVEL):
            if edge < self.edge_m(texture, level):
                return level
        return LOAD_LEVEL

    @classmethod
    def from_trace(cls, events, opens=None):
        positions = scorecard.Positions(events)
        opens = opens if opens is not None else scorecard.texture_opens(events)
        analysis = scorecard.ring_analysis(scorecard.ring_samples(opens, positions))
        f7 = analysis.get("f7")
        rule = "own_px" if f7 and f7["verdict"].startswith("own") else "top_of_file"
        width = analysis["distance"].get("width")
        k = (analysis["boundary_k"].get(rule) or {}).get(str(width)) if width else None
        return cls(k=float(k or 3700.0), rule=rule, distance=analysis["distance"]["chosen"])


# --------------------------------------------------------------- capacity


@dataclass
class Capacity:
    line_mbps: float = 36.0
    chunk_kb: float = 9.0
    inflight: int = 320
    latency_s: float = 0.2
    cores: int = 8
    mpix_per_core_s: float = 25.0
    share: float = 0.5

    @property
    def chunks_per_s(self):
        line = self.line_mbps * 1e6 / 8.0 / (self.chunk_kb * 1024.0)
        return min(line, self.inflight / self.latency_s)

    @property
    def pixels_per_s(self):
        return self.cores * self.share * self.mpix_per_core_s * 1e6


def _cells(results, part):
    """Ready share, miss causes, waits and leads of ``results``, by
    ``part`` (``phase`` or ``segment``)."""
    by_part: Dict[str, dict] = {}
    for result in results:
        cell = by_part.setdefault(result[part], {"asks": 0, "ready": 0, "by_level": {},
                                                 "causes": {}, "wait_s": [], "leads": {}})
        cell["asks"] += 1
        cell["ready"] += result["ready"]
        lead = cell["leads"].setdefault(str(result["level"]),
                                        {"had": [], "unplanned": 0, "needed": []})
        lead["needed"].append(result["lead_needed_s"])
        if result["lead_had_s"] is None:
            lead["unplanned"] += 1
        else:
            lead["had"].append(result["lead_had_s"])
        level = cell["by_level"].setdefault(str(result["level"]), [0, 0])
        level[0] += 1
        level[1] += result["ready"]
        if not result["ready"]:
            cell["causes"][result["cause"]] = cell["causes"].get(result["cause"], 0) + 1
            cell["wait_s"].append(result["wait_s"])
    out = {}
    for name, cell in by_part.items():
        waits = sorted(cell["wait_s"])
        out[name] = {
            "asks": cell["asks"],
            "ready_share": round(cell["ready"] / cell["asks"], 4) if cell["asks"] else None,
            "ready_by_level": {
                level: round(ready / asks, 3)
                for level, (asks, ready) in sorted(cell["by_level"].items())
            },
            "miss_causes": cell["causes"],
            "wait_s_total": round(sum(waits), 1),
            "wait_s_p50": round(waits[len(waits) // 2], 2) if waits else 0.0,
            "wait_s_p90": round(waits[int(0.9 * (len(waits) - 1))], 2) if waits else 0.0,
            # The lead each ask had (from the first plan of its level or a
            # finer one, load-ahead included) and would have needed (its
            # level alone at this capacity), by level.
            "leads": {
                level: {
                    "had_s_p10": _quantile(lead["had"], 0.1),
                    "had_s_p50": _quantile(lead["had"], 0.5),
                    "not_planned": lead["unplanned"],
                    "needed_s_p50": _quantile(lead["needed"], 0.5),
                }
                for level, lead in sorted(cell["leads"].items())
            },
        }
    return out


def _quantile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[int(q * (len(ordered) - 1))], 1)


def level_cost(texture, level):
    side = max(4, texture.width >> level)
    chunks = max(1, side // CHUNK_PX) ** 2
    return chunks, side * side


# ----------------------------------------------------------------- engine


@dataclass
class Job:
    key: str
    level: int
    chunks: float
    pixels: float
    priority: tuple
    source: str
    cost: int
    asks: list = field(default_factory=list)


class Simulation:
    def __init__(self, textures, asks, loads, track, rings, capacity, planner):
        self.textures = textures
        self.asks = asks
        self.loads = sorted(loads.items(), key=lambda kv: kv[1])
        self.track = track
        self.rings = rings
        self.capacity = capacity
        self.planner = planner
        self.ready: Dict[str, int] = {}
        self.prefetch: Dict[Tuple[str, int], Job] = {}
        self.live: "deque[Job]" = deque()
        self.planned: Dict[str, int] = {}
        self.built: List[tuple] = []  # (key, level, chunks, t, source)
        self.results: List[dict] = []
        self.chunks_down = {"live": 0, "prefetch": 0, "load": 0}
        self.first_request: Dict[str, Dict[int, float]] = {}
        self.now = 0.0
        self._order: List[Job] = []
        self._dirty = False

    def ready_level(self, key):
        return self.ready.get(key, NOT_READY)

    def request(self, key, level, priority, source):
        """The planner wants ``level`` of a texture ready."""
        if self.ready_level(key) <= level:
            return
        if source == "prefetch":
            self.planned[key] = min(self.planned.get(key, NOT_READY), level)
        if source != "live":
            self.first_request.setdefault(key, {}).setdefault(level, self.now)
        existing = self.prefetch.get((key, level))
        if existing is not None:
            if priority < existing.priority:
                existing.priority = priority
                self._dirty = True
            return
        for (other_key, other_level), job in self.prefetch.items():
            if other_key == key and other_level < level:
                return  # a finer level is coming
        texture = self.textures[key]
        chunks, pixels = level_cost(texture, level)
        self.prefetch[(key, level)] = Job(key, level, chunks, pixels, priority, source, chunks)
        self._dirty = True

    def _leads(self, ask):
        """(lead the ask had, lead it would have needed), in seconds."""
        planned = [t for level, t in self.first_request.get(ask.key, {}).items()
                   if level <= ask.level]
        had = ask.t - min(planned) if planned else None
        chunks, pixels = level_cost(self.textures[ask.key], ask.level)
        needed = chunks / self.capacity.chunks_per_s + pixels / self.capacity.pixels_per_s
        return had, needed

    def _result(self, ask, ready, cause, wait_s):
        had, needed = self._leads(ask)
        self.results.append({"t": ask.t, "level": ask.level, "phase": ask.phase,
                             "segment": ask.segment, "ready": ready, "cause": cause, "wait_s": wait_s,
                             "lead_had_s": had, "lead_needed_s": needed})

    def _miss(self, ask):
        planned = self.planned.get(ask.key)
        if planned is None:
            cause = "never"
        elif planned > ask.level:
            cause = "coarse"
        else:
            cause = "late"
        # A queued job for this level or finer becomes X-Plane's own build.
        job = None
        for level in range(0, ask.level + 1):
            job = self.prefetch.pop((ask.key, level), None)
            if job is not None:
                self._dirty = True
                break
        if job is None:
            for queued in self.live:
                if queued.key == ask.key and queued.level <= ask.level:
                    job = queued
                    break
            if job is None:
                chunks, pixels = level_cost(self.textures[ask.key], ask.level)
                job = Job(ask.key, ask.level, chunks, pixels, (), "live", chunks)
                self.live.append(job)
        else:
            job.source = "live"
            self.live.append(job)
        job.asks.append((ask, cause))

    def _complete(self, job, t):
        key = job.key
        self.ready[key] = min(self.ready_level(key), job.level)
        self.built.append((key, job.level, job.cost, t, job.source))
        for ask, cause in job.asks:
            self._result(ask, False, cause, max(0.0, t - ask.t))
        # Coarser queued levels of this texture are ready now too.
        for level in range(job.level + 1, NOT_READY):
            if self.prefetch.pop((key, level), None) is not None:
                self._dirty = True

    def _work(self, t, dt):
        all_chunks = self.capacity.chunks_per_s * dt
        all_pixels = self.capacity.pixels_per_s * dt
        # F6: what prefetch keeps while X-Plane's reads are built.
        share = self.planner.live_share if self.live and self.prefetch else 0.0
        chunk_budget = all_chunks * (1.0 - share)
        pixel_budget = all_pixels * (1.0 - share)

        def advance(job):
            nonlocal chunk_budget, pixel_budget
            took = min(job.chunks, chunk_budget)
            job.chunks -= took
            chunk_budget -= took
            self.chunks_down[job.source if job.source in self.chunks_down else "prefetch"] += took
            if job.chunks <= 0:
                took = min(job.pixels, pixel_budget)
                job.pixels -= took
                pixel_budget -= took
            return job.chunks <= 0 and job.pixels <= 0

        def build_live():
            while self.live and (chunk_budget > 0 or pixel_budget > 0):
                job = self.live[0]
                if advance(job):
                    self.live.popleft()
                    self._complete(job, t + dt)
                elif chunk_budget <= 0 and pixel_budget <= 0:
                    break
                elif job.chunks > 0 and chunk_budget <= 0:
                    break
                elif job.chunks <= 0 and pixel_budget <= 0:
                    break

        build_live()
        if self.live:
            if share <= 0.0:
                return
            left_chunks, left_pixels = chunk_budget, pixel_budget
            chunk_budget, pixel_budget = all_chunks * share, all_pixels * share
        else:
            left_chunks = left_pixels = 0.0
            chunk_budget += all_chunks * share
            pixel_budget += all_pixels * share
        if self._dirty:
            self._order = sorted(self.prefetch.values(), key=lambda j: j.priority)
            self._dirty = False
        done = []
        for job in self._order:
            if chunk_budget <= 0 and pixel_budget <= 0:
                break
            if (job.key, job.level) not in self.prefetch:
                continue
            if job.chunks > 0 and chunk_budget <= 0:
                continue
            if job.chunks <= 0 and pixel_budget <= 0:
                continue
            if advance(job):
                done.append(job)
        for job in done:
            if self.prefetch.pop((job.key, job.level), None) is not None:
                self._dirty = True
                self._complete(job, t + dt)
        if self.live:
            # What prefetch left of its share goes back to X-Plane's reads.
            chunk_budget += left_chunks
            pixel_budget += left_pixels
            build_live()

    def run(self):
        start = min([self.track.start] + [a.t for a in self.asks[:1]] + [t for _k, t in self.loads[:1]])
        end = max([self.track.end] + [a.t for a in self.asks[-1:]]) + 120.0
        t = start
        ask_i = load_i = 0
        next_cycle = start
        while t <= end:
            self.now = t
            while load_i < len(self.loads) and self.loads[load_i][1] <= t:
                key, _when = self.loads[load_i]
                self.planner.area_load(self, key, t)
                load_i += 1
            if t >= next_cycle:
                if self.track.start <= t <= self.track.end:
                    self.planner.cycle(self, t)
                next_cycle = t + CYCLE_S
            while ask_i < len(self.asks) and self.asks[ask_i].t <= t:
                ask = self.asks[ask_i]
                ask_i += 1
                if self.ready_level(ask.key) <= ask.level:
                    self._result(ask, True, None, 0.0)
                else:
                    self._miss(ask)
            self._work(t, STEP_S)
            t += STEP_S
        return self.summary()

    def summary(self):
        phases = _cells(self.results, "phase")
        segments = _cells(self.results, "segment")
        segments = {name: segments[name] for name in scorecard.SEGMENT_ORDER if name in segments}
        # Waste: planned chunks of levels X-Plane did not read afterwards.
        asked: Dict[str, List[Tuple[float, int]]] = {}
        for ask in self.asks:
            asked.setdefault(ask.key, []).append((ask.t, ask.level))
        planned_chunks = waste = 0.0
        for key, level, cost, t, source in self.built:
            if source == "live":
                continue
            planned_chunks += cost
            later = [lv for when, lv in asked.get(key, ()) if when >= t]
            if not later:
                waste += cost
            elif min(later) > level:
                waste += cost - level_cost(self.textures[key], min(later))[0]
        return {
            "phases": phases,
            "segments": segments,
            "waste_share": round(waste / planned_chunks, 3) if planned_chunks else 0.0,
            "chunks_downloaded": {k: int(v) for k, v in self.chunks_down.items()},
            "ready_textures_at_end": sum(1 for v in self.ready.values() if v < NOT_READY),
        }


# --------------------------------------------------------------- planners


class _Planner:
    live_share = 0.0  # F6: prefetch waits while X-Plane's reads are built

    def __init__(self, textures, track, rings, radius_nm=40.0, lookahead_s=600.0,
                 min_speed=25.0, paging_lead_s=60.0):
        self.textures = textures
        self.track = track
        self.rings = rings
        self.radius_m = radius_nm * NM
        self.lookahead_s = lookahead_s
        self.min_speed = min_speed
        self.paging_lead_s = paging_lead_s
        for texture in textures.values():
            texture.x, texture.y = track.project(texture.lat, texture.lon)
        self.by_zoom: Dict[int, Dict[Tuple[int, int], List[str]]] = {}
        for texture in textures.values():
            self.by_zoom.setdefault(texture.zoom, {}).setdefault(
                (texture.row, texture.col), []).append(texture.key)

    def lead_s(self, speed):
        # paging_split: the lead covers the gap between two plans.
        return max(self.paging_lead_s, self.radius_m * 0.25 / max(1.0, speed) + 30.0)

    def area_load(self, sim, key, t):
        """The load-ahead: the level the rings give when the area loads."""
        texture = self.textures[key]
        (x, y), agl, _hdg, _gs = self.track.at(t)
        level = self.rings.level_at(texture, math.hypot(texture.x - x, texture.y - y), agl)
        sim.request(key, level, (0, t, 0.0), "load")

    def _containing(self, x, y):
        lat, lon = self.track.unproject(x, y)
        keys = []
        for zoom, grid in self.by_zoom.items():
            n = 2.0 ** zoom
            tx = (lon + 180.0) / 360.0 * n
            lat_r = math.radians(lat)
            ty = (1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi) / 2.0 * n
            cell = (int(ty) // 16 * 16, int(tx) // 16 * 16)
            keys.extend(grid.get(cell, ()))
        return keys


class CurrentPrefetcher(_Planner):
    name = "current"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._last = None

    def cycle(self, sim, t):
        (x, y), agl, _hdg, _gs = self.track.at(t)
        hdg, speed = self.track.averaged(t)
        if speed < self.min_speed:
            return
        if self._last is not None:
            lx, ly, lh, ls = self._last
            turned = abs((hdg - lh + 180.0) % 360.0 - 180.0)
            if (math.hypot(x - lx, y - ly) < self.radius_m * 0.25 and turned < 10.0
                    and abs(speed - ls) / max(1.0, ls) < 0.15):
                return
        self._last = (x, y, hdg, speed)
        spacing = min(self.radius_m / 2.0, 15.0 * NM)
        ux, uy = math.sin(math.radians(hdg)), math.cos(math.radians(hdg))
        candidates: Dict[str, float] = {}
        distance = 0.0
        while distance <= speed * self.lookahead_s:
            for key in self._containing(x + ux * distance, y + uy * distance):
                candidates[key] = min(candidates.get(key, math.inf), distance)
            distance += spacing
        for key, texture in self.textures.items():
            if texture.zoom >= 18:
                ground = math.hypot(texture.x - x, texture.y - y)
                if ground <= self.radius_m and key not in candidates:
                    candidates[key] = ground
        lead = self.lead_s(speed)
        for key, along in sorted(candidates.items(), key=lambda kv: kv[1]):
            texture = self.textures[key]
            dx, dy = texture.x - x, texture.y - y
            ground = math.hypot(dx, dy)
            closing = speed * (dx * ux + dy * uy) / max(1.0, ground)
            soon = max(0.0, ground - max(0.0, closing) * lead)
            level = self.rings.level_at(texture, soon, agl)
            if level > 0:
                sim.request(key, level, (0, t, along), "prefetch")
            else:
                sim.request(key, 0, (1, along / speed), "prefetch")


class PatchedPrefetcher(_Planner):
    """F1 (a corridor), F2 (every cycle), F4 (urgency to the ring), F8 (true track)."""

    name = "patched"

    def cycle(self, sim, t):
        (x, y), agl, _hdg, _gs = self.track.at(t)
        track, speed = self.track.true_track(t)
        if speed < self.min_speed:
            return
        ux, uy = math.sin(math.radians(track)), math.cos(math.radians(track))
        lead = self.lead_s(speed)
        reach = speed * self.lookahead_s
        for key, texture in self.textures.items():
            dx, dy = texture.x - x, texture.y - y
            along = dx * ux + dy * uy
            across = abs(dx * uy - dy * ux)
            if along < -self.radius_m or along > reach + self.radius_m or across > self.radius_m:
                continue
            # The closest the texture comes within the lead, on a straight path.
            travel = speed * lead
            nearest_along = min(max(along, 0.0), travel)
            closest = math.hypot(along - nearest_along, across)
            level = self.rings.level_at(texture, closest, agl)
            if level >= sim.ready_level(key):
                continue
            ring = self.rings.centre_m(texture, level, agl)
            if ring <= across:
                when = nearest_along / speed
            else:
                when = max(0.0, (along - math.sqrt(ring * ring - across * across)) / speed)
            sim.request(key, level, (1, t + when), "prefetch")


class ShippedPrefetcher(_Planner):
    """The prefetcher as built: the code's own rule and constants."""

    name = "shipped"
    margin = prefetch_corridor.RING_MARGIN
    plan_lead_s = float(streaming_options.DEFAULTS["paging_lead_seconds"])
    # X-Plane's downloads go first; prefetch uses the slots they leave. At a
    # full line, which is what the simulator models, that is none.
    live_share = 0.0

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("min_speed", prefetch_corridor.MIN_SPEED_MPS)
        super().__init__(*args, **kwargs)
        # The code's rings count from the top of the file (F7).
        own = 1.0 if self.rings.rule == "top_of_file" else 0.5
        self.k = self.rings.k * own * self.margin

    def cycle(self, sim, t):
        (x, y), _agl, _hdg, _gs = self.track.at(t)
        track, speed = self.track.true_track(t)
        if speed < self.min_speed:
            return
        ux, uy = math.sin(math.radians(track)), math.cos(math.radians(track))
        reach = speed * self.lookahead_s
        for key, texture in self.textures.items():
            dx, dy = texture.x - x, texture.y - y
            along = dx * ux + dy * uy
            across = dx * uy - dy * ux
            width = prefetch_corridor.half_width_m(self.k, texture.size_m, self.radius_m)
            if not (-width <= along <= reach + width and abs(across) <= width):
                continue
            for need in prefetch_corridor.needs(along, across, texture.size_m, speed,
                                                self.plan_lead_s, self.k):
                if need.level < sim.ready_level(key):
                    sim.request(key, need.level, (1, t + need.when_s), "prefetch")


PLANNERS = {"current": CurrentPrefetcher, "patched": PatchedPrefetcher,
            "shipped": ShippedPrefetcher}


# -------------------------------------------------------------------- run


def simulate(events, candidate="current", capacity=None, rings=None, zoom_shift=0,
             demand=None, track=None, radius_nm=40.0):
    """One candidate over one trace, cold. ``demand`` and ``track`` are
    :func:`flight_demand` and :class:`Track` of ``events``, passed in to
    share them across runs."""
    textures, asks, loads = demand if demand is not None else flight_demand(events)
    track = track or Track(events)
    rings = rings or Rings.from_trace(events)
    capacity = capacity or Capacity()
    widths = {key: texture.width for key, texture in textures.items()}
    for texture in textures.values():
        texture.width = max(CHUNK_PX, int(texture.width * 2.0 ** zoom_shift))
    try:
        planner = PLANNERS[candidate](textures, track, rings, radius_nm=radius_nm)
        sim = Simulation(textures, asks, loads, track, rings, capacity, planner)
        return {"candidate": candidate, "zoom_shift": zoom_shift, **sim.run()}
    finally:
        for key, texture in textures.items():
            texture.width = widths[key]


def flight_share(result):
    return (result["phases"].get("flight") or {}).get("ready_share")


def render(results, rings, capacity):
    lines = [
        f"Rings: k {rings.k:.0f} ({rings.rule}, {rings.distance}); line "
        f"{capacity.line_mbps} Mbit/s ({capacity.chunks_per_s:.0f} chunks/s), "
        f"{capacity.cores} cores",
    ]
    for result in results:
        lines.append("")
        lines.append(f"== {result['candidate']}: waste {result['waste_share']}, chunks "
                     f"{result['chunks_downloaded']}")
        for phase, cell in result["phases"].items():
            lines.append(
                f"  {phase}: ready {cell['ready_share']} of {cell['asks']} asks, by level "
                f"{cell['ready_by_level']}"
            )
            lines.append(
                f"    misses {cell['miss_causes']}; X-Plane waited {cell['wait_s_total']} s "
                f"(p90 {cell['wait_s_p90']} s)"
            )
            lines.append("    lead had p10 / p50, needed (s), asks not planned at their level: " + "; ".join(
                f"L{level} {lead['had_s_p10']} / {lead['had_s_p50']}, {lead['needed_s_p50']}"
                + (f", {lead['not_planned']}" if lead["not_planned"] else "")
                for level, lead in cell["leads"].items()
            ))
    lines.append("")
    lines.append("By segment: ready share (asks), misses")
    for result in results:
        lines.append(f"  {result['candidate']}: " + "; ".join(
            f"{name} {cell['ready_share']} ({cell['asks']})"
            + (f" {cell['miss_causes']}" if cell["miss_causes"] else "")
            for name, cell in result["segments"].items()
        ))
    lines.append("")
    lines.append(f"Gate 0 (definition of done in flight: {DONE_COLD:.0%} ready cold)")
    for result in results:
        cold = flight_share(result)
        verdict = cold is not None and cold >= DONE_COLD
        lines.append(f"  {result['candidate']}: {cold}: "
                     f"{'reaches it' if verdict else 'does not reach it'}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trace")
    parser.add_argument("--candidate", choices=sorted(PLANNERS), action="append")
    parser.add_argument("--line", type=float, default=36.0, help="Mbit/s")
    parser.add_argument("--cores", type=int, default=8)
    parser.add_argument("--chunk-kb", type=float, default=9.0)
    parser.add_argument("--radius", type=float, default=40.0,
                        help="prefetch radius, nm (setting prefetch_radius_nm)")
    parser.add_argument("--matrix", action="store_true")
    parser.add_argument("--zoom-shift", type=int, default=0,
                        help="every texture this many zoom levels finer (x4 chunks each); "
                             "negative for coarser")
    parser.add_argument("--json")
    args = parser.parse_args(argv)
    events = read_trace.load(args.trace)
    rings = Rings.from_trace(events)
    demand = flight_demand(events)
    track = Track(events)
    candidates = args.candidate or ["current", "patched", "shipped"]
    output = {"rings": vars(rings)}

    def run(candidate, capacity, zoom_shift):
        return simulate(events, candidate, capacity, rings, zoom_shift, demand, track,
                        args.radius)

    if args.matrix:
        cells = []
        print(f"Rings: k {rings.k:.0f} ({rings.rule}, {rings.distance}); "
              f"ready share in flight, cold (waste)")
        print("zoom  line  cores  " + "  ".join(f"{c:>16}" for c in candidates))
        for zoom_shift in (-1, 0, 1):
            for line in (5.0, 20.0, 100.0):
                for cores in (4, 8, 16):
                    capacity = Capacity(line_mbps=line, cores=cores, chunk_kb=args.chunk_kb)
                    row = []
                    for candidate in candidates:
                        result = run(candidate, capacity, zoom_shift)
                        row.append(f"{flight_share(result)} ({result['waste_share']})")
                        cells.append({"line": line, "cores": cores, **result})
                    print(f"  {zoom_shift:+d}  {line:>4.0f}  {cores:>5}  "
                          + "  ".join(f"{c:>16}" for c in row))
        output["matrix"] = cells
    else:
        capacity = Capacity(line_mbps=args.line, cores=args.cores, chunk_kb=args.chunk_kb)
        results = [run(c, capacity, args.zoom_shift) for c in candidates]
        print(render(results, rings, capacity))
        output["runs"] = results
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(output, handle, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
