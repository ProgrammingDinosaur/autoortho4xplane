"""Score a recorded flight: what X-Plane asked for, and what was ready.

    python tools/bench/scorecard.py D:\\ao-traces\\mx-b.trace [--report <dir>] [--json out.json]

The prediction plan's P0 scorecard (docs/developer/prediction-plan.md), read
from a read trace (``AO_READ_TRACE``, autoortho/read_trace.py):

* **Ready share by level and phase.** For every texture open that read, the
  level X-Plane wanted (the sharpest one its reads asked for, classified as
  the read path does, ``read_pattern.classify``) and how it was served:
  ``ready`` (from the cache file or native reads alone), ``partly`` (the
  file had an entry but a read fell back to a live tile) or ``built`` (live).
  Phases: ``loading`` before the first aircraft position, ``flight`` after.
* **By segment.** The same, with the flight's minutes, distance, height
  and speed, for each part of it (:class:`Segments`: ground, departure,
  climb, cruise, descent, low, slow), so one reference flight that takes
  off, cruises, flies low and lands answers for each regime.
* **The rings.** For each texture and level, the distance from the aircraft
  (3-D, to the texture's centre) when X-Plane first asked for that level in
  flight: median, 90th percentile and largest, by file width.
* **The paging constant k** (``paging_model.fit``) per file width, from
  levels 0 to 3 only: level 4 is the load level, read when an area loads at
  any distance, and would pull k up.
* **F7.** One k fitted on 4096 px and 8192 px textures together, under two
  rules: each texture measured in its own pixels (what ``paging_model``
  does), or levels counted from the top of the file whatever its size, as
  OrthoStudio found (an 8192 px file measured as 4096 px). The rule X-Plane
  follows fits both widths with one k; the other splits them a factor of
  two apart. Needs both widths read at their rings in flight (zoom-18
  airport textures are 4096 px when the rest are 8192 px).
* **Miss causes**, copied from the session report (``--report``): blurry
  near reads by what prefetch had done for the texture.
* **Gates W, R and M** of the in-place texture plan, from the session's
  ``STATS`` lines (``--log``): bytes written by kind against texture bytes
  kept, live reads of bytes already built, texture bytes in tile buffers;
  and the time from a row built to servable from the file.

* **Live waits by phase and level** (OrthoStreamXP gap plan, 2026-12-09):
  the time reads waited on a live tile, by phase and the open's wanted
  level, split into the header chunk, the read that first asked for a level
  and the reads that continue one.
* **Open times by phase**, answered by native code or by Python, of opens
  that read and that did not, as the file system's callbacks timed them.
* **The client's side** (``--ops``, the replay's per-operation file): each
  open and read the harness timed joined to the trace's event for it, so the
  cost outside the callback (``transit``) shows, opens by who answered them
  (``native-row``, ``native-cold``, ``python-cache``, ``python-live``) and
  reads with no event (native reads) apart.

The level of a read needs the file's size: traces record it on texture
opens from 2026-12-02 (opens without it count under level ``None``). Reads
answered by native code reach the trace only as the levels they wanted, on
the release (``levels``; from 2026-12-02 too). ``texture_opens`` is the
per-open view the simulator (``predict_sim.py``) replays.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import functools
import gzip
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, NamedTuple, Optional

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from autoortho import paging_model, read_pattern, read_trace  # noqa: E402

TEXTURE_RE = re.compile(r".*/(\d+)[-_](\d+)[-_]((?!ZL)\S*?)(\d{2})\.dds$", re.IGNORECASE)
HEADER = 128
READY_TIERS = {"direct", "partial", "native"}
FALLBACK_TIERS = {"direct_to_live", "partial_to_live", "standin"}
# A position older than this says nothing about where the aircraft is.
POSITION_MAX_AGE_S = 5.0
# The width X-Plane counts in if it counts levels from the top of the file.
TOP_OF_FILE_PX = 4096
# The level X-Plane reads of every texture when it loads an area, wherever
# the texture is (prediction plan, "Terms"): left out of the ring fits.
LOAD_LEVEL = 4
# Ring samples (levels 0 to 3) each width needs before F7 is judged.
F7_MIN_SAMPLES = 10


def _float(value) -> Optional[float]:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


class Level(NamedTuple):
    """One mipmap of a DDS file, as ``pydds.MipMap`` lays it out."""

    idx: int
    startpos: int
    endpos: int
    length: int


def _layout(width: int, block: int) -> List[Level]:
    levels = []
    position = HEADER
    w = h = width
    idx = 0
    while w >= 1 and h >= 1:
        length = max(1, (w * h) >> 4) * block
        levels.append(Level(idx, position, position + length, length))
        position += length
        idx += 1
        w >>= 1
        h >>= 1
    return levels


@functools.lru_cache(maxsize=64)
def _match(size: int):
    """(width, levels) of the square BC1 or BC3 file of ``size`` bytes, or
    None. No two such layouts have the same size."""
    for block in (8, 16):
        for exponent in range(8, 15):  # 256 to 16384 px
            levels = _layout(1 << exponent, block)
            if levels[-1].endpos == size:
                return 1 << exponent, tuple(levels)
    return None


def dds_levels(size: Optional[int]):
    """The mipmaps of a texture file of ``size`` bytes, or None."""
    match = _match(int(size)) if size else None
    return match[1] if match else None


def dds_width(size: Optional[int]) -> Optional[int]:
    """The width in pixels of a texture file of ``size`` bytes, or None."""
    match = _match(int(size)) if size else None
    return match[0] if match else None


@dataclass
class TextureOpen:
    """One open of a texture and what its reads asked for."""

    t: float
    path: str
    row: int
    col: int
    maptype: str
    zoom: int
    size: Optional[int]
    tier: str
    native: bool
    tiers: set = field(default_factory=set)
    wanted: set = field(default_factory=set)
    live_ms: float = 0.0
    reads: int = 0
    native_reads: Optional[int] = None
    released: Optional[float] = None
    # The open's own callback time, and whether native code answered it.
    open_ms: Optional[float] = None
    native_open: bool = False
    # Each read that waited on a live tile: (t, ms, kind), kind header,
    # first (it first asked for a level) or cont (it continued one).
    live_reads: list = field(default_factory=list)

    @property
    def level(self) -> Optional[int]:
        """The sharpest level X-Plane wanted in this open."""
        return min(self.wanted) if self.wanted else None

    @property
    def width(self) -> Optional[int]:
        return dds_width(self.size)

    @property
    def read_something(self) -> bool:
        if self.reads:
            return True
        if self.native:
            return self.native_reads is None or self.native_reads > 0 or bool(self.wanted)
        return False

    @property
    def served(self) -> Optional[str]:
        """``ready``, ``partly``, ``built``, or None when it read nothing."""
        if not self.read_something:
            return None
        tiers = set(self.tiers)
        if self.native and (self.native_reads is None or self.native_reads > 0 or self.wanted):
            tiers.add("native")
        if tiers and tiers <= READY_TIERS:
            return "ready"
        if tiers & FALLBACK_TIERS:
            return "partly"
        return "built"

    @property
    def key(self) -> str:
        return f"{self.row}_{self.col}_{self.maptype}{self.zoom}"


def sizes_from_reads(events: list) -> Dict[str, int]:
    """Each texture's file size where a read ran short at the end of the
    file, for traces recorded before opens carried ``size``."""
    sizes: Dict[str, int] = {}
    for event in events:
        if event.get("op") != "read" or event.get("path") in sizes:
            continue
        try:
            got, length = int(event["got"]), int(event["length"])
            end = int(event["offset"]) + got
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= got < length and dds_levels(end):
            sizes[event["path"]] = end
    return sizes


def texture_opens(events: list) -> List[TextureOpen]:
    """Every texture open of a trace, with the levels its reads wanted.

    Reads and releases pair with their open by handle (``fh``) where the
    trace has it, else by path, as ``read_trace.summarize`` does.
    """
    opens: List[TextureOpen] = []
    current: Dict[object, int] = {}
    by_path: Dict[str, int] = {}
    cursors: Dict[int, read_pattern.ReadCursor] = {}
    sizes = sizes_from_reads(events)
    for event in events:
        op = event.get("op")
        path = event.get("path")
        if op not in ("open", "read", "release") or not path:
            continue
        match = TEXTURE_RE.match(str(path))
        if match is None:
            continue
        fh = event.get("fh")
        if op == "open":
            row, col, maptype, zoom = match.groups()
            index = len(opens)
            opens.append(TextureOpen(
                t=float(event.get("t", 0.0)), path=path, row=int(row), col=int(col),
                maptype=maptype, zoom=int(zoom),
                size=int(event["size"]) if event.get("size") else sizes.get(path),
                tier=str(event.get("tier", "")),
                native=bool(event.get("native")) and event.get("tier") in ("direct", "partial"),
                open_ms=_float(event.get("ms")),
                native_open=bool(event.get("native_open")),
            ))
            current[fh if fh else path] = index
            by_path[path] = index
            continue
        index = current.get(fh) if fh else by_path.get(path)
        if index is None:
            continue
        record = opens[index]
        if op == "read":
            record.reads += 1
            tier = str(event.get("tier", "unknown"))
            record.tiers.add(tier)
            live = tier == "live" or tier.endswith("_to_live")
            live_ms = _float(event.get("ms")) if live else None
            if live_ms is not None:
                record.live_ms += live_ms
            levels = dds_levels(record.size) if record.size else None
            header, wanted = False, None
            if levels:
                cursor = cursors.setdefault(index, read_pattern.ReadCursor())
                try:
                    header, wanted, _first = read_pattern.classify(
                        levels, cursor, int(event.get("offset", 0)), int(event.get("length", 0))
                    )
                except (TypeError, ValueError):
                    wanted = None
                if wanted is not None:
                    record.wanted.add(int(wanted))
            if live_ms is not None:
                kind = ("unknown" if not levels else "header" if header
                        else "first" if wanted is not None else "cont")
                record.live_reads.append((float(event.get("t", 0.0)), live_ms, kind))
        else:  # release
            current.pop(fh if fh else path, None)
            if by_path.get(path) == index:
                by_path.pop(path, None)
            cursors.pop(index, None)
            record.released = float(event.get("t", 0.0))
            if event.get("native_reads") is not None:
                record.native_reads = int(event["native_reads"])
            for level in event.get("levels") or ():
                record.wanted.add(int(level))
    return opens


class Positions:
    """The aircraft's position at any time of a trace."""

    def __init__(self, events: list):
        self.samples = [e for e in events if e.get("op") == "pos"]
        self.times = [float(e.get("t", 0.0)) for e in self.samples]

    @property
    def first(self) -> Optional[float]:
        return self.times[0] if self.times else None

    def at(self, t: float) -> Optional[dict]:
        """The latest position at or before ``t``, if recent enough."""
        i = bisect.bisect_right(self.times, t) - 1
        if i < 0 or t - self.times[i] > POSITION_MAX_AGE_S:
            return None
        return self.samples[i]


GROUND_AGL_M = 20.0       # below this the aircraft is on the ground
SLOW_GS_MPS = 25.0        # the prefetcher's minimum speed (F9)
LOW_AGL_M = 900.0         # about 3,000 ft: low level, circuits, approaches
CRUISE_MIN_AGL_M = 3000.0  # a flight that never gets this high has no cruise
CRUISE_SHARE = 0.7        # cruise: above this share of the flight's top height
SEGMENT_ORDER = ("loading", "ground", "departure", "climb", "cruise", "descent", "low",
                 "high", "slow")


class Segments:
    """Which part of the flight each moment is, from the positions alone.

    One reference flight covers several regimes (prediction plan, "Proving
    it without flying every time"): take-off, climb, cruise with a turn,
    descent, a low-level leg and a circuit, landing. Positions carry height
    above the ground and ground speed, not altitude, so the parts are told
    apart by height bands and by order:

    * ``loading``: before the first position (the loading screen).
    * ``ground``: below 20 m (taxi, take-off and landing rolls).
    * ``slow``: airborne below 25 m/s, the prefetcher's minimum (F9: a
      helicopter, a hover), and below 3,000 m (higher up it is a glitch
      while X-Plane repositions the aircraft).
    * ``cruise``: at or above 70 % of the flight's top height (its 95th
      percentile), when that top is at least 3,000 m; and anything between
      the first and the last cruise moment that is not low.
    * ``climb`` and ``descent``: between low level and cruise, before the
      first and after the last cruise moment.
    * ``departure`` and ``low``: below 900 m before the first cruise moment,
      and after it (the low-level leg, the circuit, the approach).
      Without a cruise, everything below 900 m is ``low`` and everything
      above it ``high``.
    """

    def __init__(self, positions: "Positions"):
        self.times = positions.times
        samples = positions.samples
        airborne = [float(p.get("agl_m") or 0.0) for p in samples
                    if float(p.get("agl_m") or 0.0) >= GROUND_AGL_M]
        top = _pct(airborne, 0.95) if airborne else None
        self.cruise_floor = (CRUISE_SHARE * top
                             if top is not None and top >= CRUISE_MIN_AGL_M else None)
        cruise_times = [
            t for t, p in zip(self.times, samples)
            if self.cruise_floor is not None
            and float(p.get("agl_m") or 0.0) >= self.cruise_floor
        ]
        first = cruise_times[0] if cruise_times else None
        last = cruise_times[-1] if cruise_times else None
        self.names = [self._name(t, p, first, last) for t, p in zip(self.times, samples)]
        self.speeds = [float(p.get("gs") or 0.0) for p in samples]
        self.heights = [float(p.get("agl_m") or 0.0) for p in samples]

    def _name(self, t, sample, first, last):
        agl = float(sample.get("agl_m") or 0.0)
        if agl < GROUND_AGL_M:
            return "ground"
        if float(sample.get("gs") or 0.0) < SLOW_GS_MPS and agl < CRUISE_MIN_AGL_M:
            return "slow"
        if first is None:
            return "low" if agl < LOW_AGL_M else "high"
        if agl >= self.cruise_floor:
            return "cruise"
        if agl < LOW_AGL_M:
            return "departure" if t < first else "low"
        if t < first:
            return "climb"
        if t > last:
            return "descent"
        return "cruise"

    def at(self, t: float) -> str:
        """The segment of time ``t``: that of the latest position before it."""
        i = bisect.bisect_right(self.times, t) - 1
        return "loading" if i < 0 else self.names[i]

    def summary(self) -> Dict[str, dict]:
        """Per segment: minutes, distance flown, median height and speed."""
        out: Dict[str, dict] = {}
        for i, name in enumerate(self.names):
            dt = self.times[i + 1] - self.times[i] if i + 1 < len(self.times) else 0.0
            dt = min(dt, POSITION_MAX_AGE_S)  # a pause is not flight time
            cell = out.setdefault(name, {"s": 0.0, "m": 0.0, "agl": [], "gs": []})
            cell["s"] += dt
            cell["m"] += dt * self.speeds[i]
            cell["agl"].append(self.heights[i])
            cell["gs"].append(self.speeds[i])
        return {
            name: {
                "minutes": round(cell["s"] / 60.0, 1),
                "km": round(cell["m"] / 1000.0, 1),
                "agl_p50_m": round(_pct(cell["agl"], 0.5)),
                "gs_p50_mps": round(_pct(cell["gs"], 0.5)),
            }
            for name, cell in sorted(out.items(), key=lambda kv: SEGMENT_ORDER.index(kv[0]))
        }


def texture_geometry(record: TextureOpen):
    """Centre (lat, lon) and ground width in metres of a texture."""
    lat, lon = paging_model.tile_centre(record.row, record.col, record.zoom)
    return lat, lon, paging_model.tile_size_m(lat, record.zoom)


def _pct(values, q):
    values = sorted(values)
    if not values:
        return None
    return values[min(len(values) - 1, int(q * (len(values) - 1) + 0.5))]


def ring_samples(opens: List[TextureOpen], positions: "Positions") -> List[dict]:
    """Each texture's first ask for each level in flight, with the distances
    from the aircraft to its centre: over the ground and in 3-D."""
    first_pos = positions.first
    seen = set()
    samples = []
    for record in opens:
        level = record.level
        width = record.width
        if level is None or width is None or first_pos is None or record.t <= first_pos:
            continue
        if (record.key, level) in seen:
            continue
        seen.add((record.key, level))
        position = positions.at(record.t)
        if position is None:
            continue
        lat, lon, size_m = texture_geometry(record)
        ground = paging_model.ground_distance_m(
            float(position["lat"]), float(position["lon"]), lat, lon
        )
        agl = max(0.0, float(position.get("agl_m") or 0.0))
        samples.append({
            "key": record.key, "width": width, "level": level, "size_m": size_m,
            "ground_m": ground, "d3_m": (ground ** 2 + agl ** 2) ** 0.5, "agl_m": agl,
        })
    return samples


def _doubling_error(samples, distance):
    """How far the rings of levels 0 to 3 are from doubling, measured to
    the near edge with ``distance`` (mean |log2(ratio) - 1| of successive
    medians), and the ratios; (None, None) with too few samples."""
    import math

    edges = []
    for level in range(LOAD_LEVEL):
        values = [s[distance] - s["size_m"] / 2 for s in samples if s["level"] == level]
        if len(values) < 5:
            return None, None
        edges.append(_pct(values, 0.5))
    if any(edge <= 0 for edge in edges):
        return None, None
    ratios = [b / a for a, b in zip(edges, edges[1:])]
    return (
        round(sum(abs(math.log2(r) - 1) for r in ratios) / len(ratios), 3),
        [round(r, 2) for r in ratios],
    )


def ring_analysis(samples: List[dict]) -> dict:
    """The rings, which distance X-Plane measures, the paging constant and
    F7, from :func:`ring_samples`.

    X-Plane's rings double from level to level (prediction plan, "How
    X-Plane asks for textures"). Measured to the near edge over the ground
    they do on the flights of 2026-12-01 at cruise (ratios 1.96 to 1.99);
    in 3-D they do not (1.54 to 1.93). The distance whose rings double best
    is the one the fits use.
    """
    by_width: Dict[int, List[dict]] = {}
    for sample in samples:
        by_width.setdefault(sample["width"], []).append(sample)
    rings = {}
    for width, group in sorted(by_width.items()):
        rings[str(width)] = {}
        for level in sorted({s["level"] for s in group}):
            sel = [s for s in group if s["level"] == level]
            edges = [(s["ground_m"] - s["size_m"] / 2) / 1000.0 for s in sel]
            rings[str(width)][str(level)] = {
                "n": len(sel),
                "edge_ground_p50_km": round(_pct(edges, 0.5), 1),
                "edge_ground_p90_km": round(_pct(edges, 0.9), 1),
                "edge_ground_max_km": round(max(edges), 1),
                "centre_3d_p50_km": round(_pct([s["d3_m"] / 1000.0 for s in sel], 0.5), 1),
                "size_km": round(_pct([s["size_m"] / 1000.0 for s in sel], 0.5), 2),
            }
    ring_counts = {
        width: sum(1 for s in group if s["level"] < LOAD_LEVEL) for width, group in by_width.items()
    }
    distance = {"chosen": "ground_m", "doubling_error": {}, "ratios": {}, "width": None}
    if ring_counts:
        widest = max(ring_counts, key=ring_counts.get)
        distance["width"] = widest
        for mode in ("ground_m", "d3_m"):
            error, ratios = _doubling_error(by_width[widest], mode)
            distance["doubling_error"][mode] = error
            distance["ratios"][mode] = ratios
        errors = distance["doubling_error"]
        if errors.get("ground_m") is not None and errors.get("d3_m") is not None:
            distance["chosen"] = "ground_m" if errors["ground_m"] <= errors["d3_m"] else "d3_m"
    mode = distance["chosen"]

    def fitted(points):
        result = paging_model.fit(points, minimum=20)
        if result is None:
            return None
        return {"k": round(result.k), "agreement": round(result.agreement, 3),
                "samples": result.samples}

    def points(group, rule):
        out = []
        for s in group:
            if s["level"] >= LOAD_LEVEL:
                continue  # read when an area loads, at any distance: no ring
            full_px = s["width"] if rule == "own_px" else TOP_OF_FILE_PX
            out.append((paging_model.edge_pixels(s[mode], s["size_m"], full_px), s["level"]))
        return out

    fits = {
        rule: {str(width): fitted(points(group, rule)) for width, group in by_width.items()}
        for rule in ("own_px", "top_of_file")
    }

    def boundary(group, rule):
        # X-Plane asks each level once, as the texture crosses its ring: a
        # first ask sits on the ring, so x / 2^level is the ring constant
        # itself. paging_model.fit reads samples as anywhere inside a level
        # and lands about sqrt(2) above it on such samples.
        values = [x / 2 ** level for x, level in points(group, rule)]
        return round(_pct(values, 0.5)) if len(values) >= 5 else None

    boundary_k = {
        rule: {str(width): boundary(group, rule) for width, group in by_width.items()}
        for rule in ("own_px", "top_of_file")
    }
    f7 = None
    if (ring_counts.get(4096, 0) >= F7_MIN_SAMPLES
            and ring_counts.get(8192, 0) >= F7_MIN_SAMPLES):
        both = by_width[4096] + by_width[8192]
        own, top = fitted(points(both, "own_px")), fitted(points(both, "top_of_file"))
        f7 = {
            "samples": {"4096": ring_counts[4096], "8192": ring_counts[8192]},
            "own_px": own,
            "top_of_file": top,
            "verdict": (
                "top of the file (F7 holds)" if top["agreement"] > own["agreement"]
                else "own pixels (F7 does not hold)"
            ),
        }
    return {"rings": rings, "distance": distance, "paging_fits": fits,
            "boundary_k": boundary_k, "f7": f7}


def _phase(t: float, boundary: Optional[float]) -> str:
    return "flight" if boundary is not None and t > boundary else "loading"


def ms_stats(values) -> dict:
    """Count, p50, p95, p99, max and total of some times in ms (the
    percentiles taken as the replay takes them)."""
    values = sorted(v for v in values if v is not None)

    def at(p):
        return round(values[min(len(values) - 1, int(len(values) * p))], 3) if values else None

    return {"count": len(values), "ms_p50": at(0.50), "ms_p95": at(0.95), "ms_p99": at(0.99),
            "ms_max": round(values[-1], 3) if values else None,
            "ms_total": round(sum(values), 1)}


def live_wait_by_phase_level(opens: List[TextureOpen], boundary: Optional[float]) -> dict:
    """Seconds reads waited on a live tile: ``{phase: {level: {header_s,
    first_s, cont_s, total_s, reads}}}``, the level the open's sharpest
    wanted one (``None`` unknown), the phase that of the read."""
    table: Dict[str, Dict[str, dict]] = {}
    for record in opens:
        level = str(record.level)
        for t, ms, kind in record.live_reads:
            cell = table.setdefault(_phase(t, boundary), {}).setdefault(level, {
                "header_s": 0.0, "first_s": 0.0, "cont_s": 0.0, "unknown_s": 0.0,
                "total_s": 0.0, "reads": 0})
            cell[f"{kind}_s"] += ms / 1000.0
            cell["total_s"] += ms / 1000.0
            cell["reads"] += 1
    return {
        phase: {level: {k: round(v, 3) if isinstance(v, float) else v for k, v in cell.items()}
                for level, cell in sorted(levels.items(), key=lambda kv: (kv[0] == "None", kv[0]))}
        for phase, levels in sorted(table.items(), key=lambda kv: kv[0] != "loading")
    }


def open_ms_by_phase(opens: List[TextureOpen], boundary: Optional[float]) -> dict:
    """The callback time of texture opens: ``{phase: {native|python:
    {read|unread: ms_stats}}}``, native when native code answered the open
    (the native open), read when the open read anything."""
    groups: Dict[tuple, list] = defaultdict(list)
    for record in opens:
        side = "native" if record.native_open else "python"
        read = "read" if record.read_something else "unread"
        groups[(_phase(record.t, boundary), side, read)].append(record.open_ms)
    out: Dict[str, dict] = {}
    for (phase, side, read), values in sorted(groups.items()):
        out.setdefault(phase, {}).setdefault(side, {})[read] = ms_stats(values)
    return out


# ------------------------------------------------- the client's side (--ops)


def read_ops(path: str) -> List[dict]:
    """The replay's per-operation file (``replay.OPS_COLUMNS``)."""
    def number(text, kind=float):
        return kind(text) if text not in (None, "") else None

    rows = []
    with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            rows.append({
                "kind": row["kind"], "t": float(row["t"]), "start": float(row["start"]),
                "lag_ms": number(row.get("lag_ms")), "ms": float(row["ms"]), "path": row["path"],
                "offset": number(row.get("offset"), int), "length": number(row.get("length"), int),
                "open_id": number(row.get("open_id"), int), "read": number(row.get("read"), int),
                "err": number(row.get("err"), int) or 0,
            })
    return rows


def _is_texture(path) -> bool:
    return str(path).lower().endswith(".dds")


def _open_class(event: Optional[dict]) -> str:
    if event is None:
        return "unmatched"
    tier = str(event.get("tier", ""))
    cached = tier in ("direct", "partial", "native")
    if event.get("native_open"):
        return "native-row" if cached else "native-cold"
    return "python-cache" if cached else "python-live"


def join_ops(events: list, ops: List[dict], boundary: Optional[float] = None,
             speed: float = 1.0, window_s: float = 0.5) -> dict:
    """Join the harness's texture opens and reads to the trace's events.

    The two clocks differ by a constant: it is the median, over the first
    500 texture paths both opened, of the trace's first open of the path
    less the client's (start plus its time). Each client open or read then
    takes the trace's event of the same kind, path (and offset) that ended
    nearest to when the client saw it end, within ``window_s``. A client
    read with none was answered by native code (no event); ``transit`` is
    the client's time less the callback's. Phases split at ``boundary``,
    the replay's (its ``reads.boundary_s``, in the client's ``t``); without
    it, at the trace's first position moved to the client's clock. Trace
    opens of other processes than the harness (its most common ``pid``)
    are left out. The replays run at ``speed`` 1."""
    speed = max(0.01, float(speed or 1.0))
    trace_opens = [e for e in events if e.get("op") == "open" and _is_texture(e.get("path"))]
    pids = Counter(e.get("pid") for e in trace_opens if e.get("pid") is not None)
    harness_pid = pids.most_common(1)[0][0] if pids else None
    trace_opens = [e for e in trace_opens if e.get("pid") in (None, harness_pid)]
    trace_reads = [e for e in events if e.get("op") == "read" and _is_texture(e.get("path"))]
    client = [op for op in ops if _is_texture(op["path"]) and not op["err"]]
    client_opens = sorted((op for op in client if op["kind"] == "open"), key=lambda op: op["start"])
    client_reads = [op for op in client if op["kind"] == "read"]

    def ended(op):
        return op["start"] / speed + op["ms"] / 1000.0

    first_client: Dict[str, float] = {}
    for op in client_opens:
        first_client.setdefault(op["path"], ended(op))
    first_trace: Dict[str, float] = {}
    for event in trace_opens:
        first_trace.setdefault(event["path"], float(event.get("t", 0.0)))
    common = [path for path in first_client if path in first_trace][:500]
    if not common:
        return {"clock_offset_s": None, "harness_pid": harness_pid, "matched": 0,
                "why": "no texture path opened by both"}
    offset = statistics.median(first_trace[p] - first_client[p] for p in common)
    if boundary is None:
        first_pos = Positions(events).first
        boundary = first_pos - offset if first_pos is not None else None

    index: Dict[tuple, list] = defaultdict(list)
    for event in trace_opens:
        index[("open", event["path"], None)].append(event)
    for event in trace_reads:
        try:
            index[("read", event["path"], int(event.get("offset", 0)))].append(event)
        except (TypeError, ValueError):
            continue
    times = {}
    for key, found in index.items():
        found.sort(key=lambda e: float(e.get("t", 0.0)))
        times[key] = [float(e.get("t", 0.0)) for e in found]
    used = set()

    def match(op):
        key = (op["kind"], op["path"], op["offset"] if op["kind"] == "read" else None)
        found = index.get(key)
        if not found:
            return None
        expected = ended(op) + offset
        at = bisect.bisect_left(times[key], expected)
        best, best_gap = None, window_s
        for i in range(max(0, at - 3), min(len(found), at + 3)):
            gap = abs(times[key][i] - expected)
            if gap <= best_gap and id(found[i]) not in used:
                best, best_gap = found[i], gap
        if best is not None:
            used.add(id(best))
        return best

    read_by_open = {op["open_id"] for op in client_reads if op["open_id"] is not None}
    opens: Dict[tuple, dict] = defaultdict(lambda: {"client": [], "transit": []})
    for op in client_opens:
        event = match(op)
        read = "read" if op["open_id"] in read_by_open else "unread"
        cell = opens[(_phase(op["t"], boundary), _open_class(event), read)]
        cell["client"].append(op["ms"])
        callback = _float(event.get("ms")) if event is not None else None
        if callback is not None:
            cell["transit"].append(op["ms"] - callback)
    reads: Dict[tuple, dict] = defaultdict(lambda: {"client": [], "transit": []})
    for op in client_reads:
        event = match(op)
        cell = reads[(_phase(op["t"], boundary), "python" if event is not None else "native")]
        cell["client"].append(op["ms"])
        callback = _float(event.get("ms")) if event is not None else None
        if callback is not None:
            cell["transit"].append(op["ms"] - callback)

    def row(cell):
        out = ms_stats(cell["client"])
        transit = ms_stats(cell["transit"])
        out["transit_ms_p50"], out["transit_ms_p95"] = transit["ms_p50"], transit["ms_p95"]
        out["transit_ms_total"] = transit["ms_total"]
        return out

    open_table: Dict[str, dict] = {}
    for (phase, kind, read), cell in sorted(opens.items()):
        open_table.setdefault(phase, {}).setdefault(kind, {})[read] = row(cell)
    read_table: Dict[str, dict] = {}
    for (phase, kind), cell in sorted(reads.items()):
        read_table.setdefault(phase, {})[kind] = row(cell)
    return {
        "clock_offset_s": round(offset, 4),
        "harness_pid": harness_pid,
        "boundary_s": boundary,
        "client_opens": len(client_opens),
        "client_reads": len(client_reads),
        "opens_unmatched": sum(len(c["client"]) for (p, k, r), c in opens.items()
                               if k == "unmatched"),
        "reads_without_event": sum(len(c["client"]) for (p, k), c in reads.items()
                                   if k == "native"),
        "opens": open_table,
        "reads": read_table,
    }


def boundary_beside(ops_path: str) -> Optional[float]:
    """The replay's ``reads.boundary_s`` from the run's JSON beside its
    per-operation file (``X.ops.csv.gz`` beside ``X.json``), or None."""
    if not ops_path.endswith(".ops.csv.gz"):
        return None
    try:
        with open(ops_path[: -len(".ops.csv.gz")] + ".json", encoding="utf-8") as handle:
            return (json.load(handle).get("reads") or {}).get("boundary_s")
    except (OSError, ValueError):
        return None


def score(events: list, report: Optional[dict] = None) -> dict:
    opens = texture_opens(events)
    positions = Positions(events)
    first_pos = positions.first

    def phase_of(t):
        return "flight" if first_pos is not None and t > first_pos else "loading"

    segments = Segments(positions)
    by_level: Dict[str, Dict[str, Dict[str, int]]] = {}
    by_segment: Dict[str, Dict[str, Dict[str, int]]] = {}
    segment_wait_ms: Dict[str, float] = {}
    unknown_level = 0
    wait_by_level: Dict[str, float] = {}
    for record in opens:
        served = record.served
        if served is None:
            continue
        level = record.level
        if level is None:
            unknown_level += 1
        segment = segments.at(record.t)
        for table, part in ((by_level, phase_of(record.t)), (by_segment, segment)):
            cell = table.setdefault(part, {}).setdefault(
                str(level), {"opens": 0, "ready": 0, "partly": 0, "built": 0}
            )
            cell["opens"] += 1
            cell[served] += 1
        wait_by_level[str(level)] = wait_by_level.get(str(level), 0.0) + record.live_ms
        segment_wait_ms[segment] = segment_wait_ms.get(segment, 0.0) + record.live_ms
    for table in (by_level, by_segment):
        for part in table.values():
            for cell in part.values():
                cell["ready_share"] = (round(cell["ready"] / cell["opens"], 4)
                                       if cell["opens"] else None)
    segment_cards = {}
    flown = segments.summary()
    for name in SEGMENT_ORDER:
        levels = by_segment.get(name)
        if levels is None and name not in flown:
            continue
        levels = levels or {}
        known = {lv: c for lv, c in levels.items() if lv != "None"}
        opens_known = sum(c["opens"] for c in known.values())
        segment_cards[name] = {
            **flown.get(name, {}),
            "opens": sum(c["opens"] for c in levels.values()),
            "ready_share_known_levels": (
                round(sum(c["ready"] for c in known.values()) / opens_known, 4)
                if opens_known else None
            ),
            "ready_by_level": {lv: c["ready_share"] for lv, c in sorted(known.items())},
            "live_wait_s": round(segment_wait_ms.get(name, 0.0) / 1000.0, 1),
        }

    rings = ring_analysis(ring_samples(opens, positions))

    screens = sorted({
        (int(p["w"]), float(p["fov"])) for p in positions.samples if p.get("w") and p.get("fov")
    })
    summary = read_trace.summarize(events)
    result = {
        "opens": len(opens),
        "opens_that_read": sum(1 for r in opens if r.served is not None),
        "opens_level_unknown": unknown_level,
        "ready_texture_share": summary.get("ready_texture_share"),
        "ready_share_of_reading": summary.get("ready_share_of_reading"),
        "ready_by_level": {
            phase: dict(sorted(levels.items(), key=lambda kv: (kv[0] == "None", kv[0])))
            for phase, levels in by_level.items()
        },
        "live_wait_s_by_level": {
            level: round(ms / 1000.0, 1) for level, ms in sorted(wait_by_level.items())
        },
        "live_wait_s_by_phase_level": live_wait_by_phase_level(opens, first_pos),
        "open_ms_by_phase": open_ms_by_phase(opens, first_pos),
        "segments": segment_cards,
        "rings": rings["rings"],
        "distance": rings["distance"],
        "paging_fits": rings["paging_fits"],
        "boundary_k": rings["boundary_k"],
        "f7": rings["f7"],
        "screens": [{"width": w, "fov": fov} for w, fov in screens],
        "scenery_opens": summary.get("scenery_opens"),
    }
    if report is not None:
        result["miss_causes"] = (report.get("flight") or {}).get("misses_by_phase")
    return result


SESSION_MARK = "AutoOrtho version: "  # as replay.py: a new app session
TEXTURE_WRITE_KINDS = ("complete", "staging", "level", "rows", "promote", "recompress", "heal")
GB = 1024 ** 3
MB = 1024 ** 2


def stats_series(log_path: str) -> list:
    """``(seconds, stats)`` for every ``STATS: {...}`` line of the latest app
    session of an AutoOrtho log, seconds from that session's first line.

    The log rotates at 10 MB (``autoortho.log.1`` to ``.5``, the highest the
    oldest), about every 45 minutes in flight: the rotated files beside
    ``log_path`` are read first, oldest first, so a long flight is whole."""
    import ast
    from datetime import datetime

    rotated = []
    for n in range(9, 0, -1):
        older = f"{log_path}.{n}"
        if os.path.exists(older):
            rotated.append(older)
    series = []
    for path in rotated + [log_path]:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if SESSION_MARK in line:
                    series = []
                    continue
                if "STATS: {" not in line:
                    continue
                try:
                    when = datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S,%f").timestamp()
                    stats = ast.literal_eval(line.split("STATS: ", 1)[1].strip())
                except (ValueError, SyntaxError):
                    continue
                series.append((when, stats))
    if not series:
        return []
    start = series[0][0]
    return [(round(when - start, 1), stats) for when, stats in series]


def _by_pid(stats: dict, prefix: str) -> int:
    return sum(
        int(value) for name, value in stats.items()
        if name.startswith(prefix) and isinstance(value, (int, float))
    )


def _last_with(series, prefix: str) -> dict:
    """The last STATS line that has the gauge. A mount worker takes its own
    gauges back when it stops, so a line written after that has none."""
    for _when, stats in reversed(series):
        if any(name.startswith(prefix) for name in stats):
            return stats
    return {}


def gates_from_log(log_path: str) -> Optional[dict]:
    """The in-place texture plan's gates W, R and M from a session's STATS
    (thresholds in docs/developer/in-place-texture-plan.md, T0), with the
    numbers behind them. Counters exist from 2026-12-02 on.

    Counters run from the process's start: each is read as its change from
    the first STATS line to the last, so the window is consistent even if
    the session's start has rotated out of the log."""
    series = stats_series(log_path)
    if len(series) < 2:
        return None
    (t0, first), (t1, last) = series[0], series[-1]
    hours = max(1e-6, (t1 - t0) / 3600.0)

    def counted(name):
        return max(0, int(last.get(name, 0) or 0) - int(first.get(name, 0) or 0))

    written = {
        kind: counted(f"cache_write_bytes_{kind}")
        for kind in TEXTURE_WRITE_KINDS + ("sidecar", "chunks")
    }
    texture_written = sum(written[kind] for kind in TEXTURE_WRITE_KINDS)
    kept = (_by_pid(_last_with(series, "dds_cache_bytes:"), "dds_cache_bytes:")
            - _by_pid(first, "dds_cache_bytes:"))
    gate_w = None
    if any(written.values()):
        above = (texture_written - max(0, kept)) / hours
        gate_w = {
            "texture_written_gb": round(texture_written / GB, 2),
            "texture_kept_gb": round(kept / GB, 2),
            "excess_gb_per_hour": round(above / GB, 2),
            "fsyncs": counted("cache_fsyncs"),
            "open": bool(texture_written > 1.5 * max(0, kept) or above > 2 * GB),
        }
    built_s = counted("live_read_us_built_total") / 1e6
    gate_r = None
    if last.get("live_reads_built") is not None or last.get("live_reads_waited") is not None:
        per_25_min = built_s / (hours * 60.0 / 25.0)
        gate_r = {
            "reads_built": counted("live_reads_built"),
            "reads_built_s": round(built_s, 1),
            "reads_waited": counted("live_reads_waited"),
            "reads_waited_s": round(counted("live_read_us_waited_total") / 1e6, 1),
            "reads_header": counted("live_reads_header"),
            "built_s_per_25_min": round(per_25_min, 1),
            "open": bool(per_25_min > 30.0),
        }
    held = []
    shares = []
    for _t, stats in series:
        buffers = _by_pid(stats, "tile_buffer_bytes_open:") + _by_pid(stats, "tile_buffer_bytes_closed:")
        if not any(name.startswith("tile_buffer_bytes_") for name in stats):
            continue
        held.append(buffers)
        pids = {name.split(":", 1)[1] for name in stats if name.startswith("tile_buffer_bytes_")}
        memory = sum(int(stats.get(f"proc_mem_mb:{pid}", 0) or 0) for pid in pids) * MB
        if memory:
            shares.append(buffers / memory)
    gate_m = None
    if held:
        median = _pct(held, 0.5)
        share = _pct(shares, 0.5) if shares else None
        gate_m = {
            "tile_buffers_median_mb": round(median / MB),
            "tile_buffers_p90_mb": round(_pct(held, 0.9) / MB),
            "share_of_worker_memory": round(share, 3) if share is not None else None,
            "open": bool(median > 500 * MB or (share is not None and share > 0.25)),
        }
    rows = counted("row_servable_count")
    return {
        "session_minutes": round(hours * 60.0, 1),
        "written_mb_by_kind": {kind: round(value / MB, 1) for kind, value in written.items()},
        "gate_w": gate_w,
        "gate_r": gate_r,
        "gate_m": gate_m,
        "row_to_servable": {
            "rows": rows,
            "mean_ms": round(counted("row_servable_ms_total") / rows) if rows else None,
            "over_1s": counted("row_servable_over_1s"),
        },
    }


def load_report(path: Optional[str]) -> Optional[dict]:
    """A session report (``report.json``, or the folder holding it)."""
    if not path:
        return None
    if os.path.isdir(path):
        path = os.path.join(path, "report.json")
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _ms_line(s: dict) -> str:
    return (f"{s['count']:>7}  {s['ms_p50']} / {s['ms_p95']} / {s['ms_p99']} / {s['ms_max']} ms,"
            f" total {s['ms_total'] / 1000.0:.1f} s")


def _render_waits_and_opens(card: dict) -> list:
    lines = []
    waits = card.get("live_wait_s_by_phase_level")
    if waits:
        lines.append("")
        lines.append("Live waits by phase and the open's wanted level (s: header / first / cont)")
        for phase, levels in waits.items():
            for level, cell in levels.items():
                lines.append(
                    f"  {phase:<8} level {level:>4}: {cell['total_s']:>8} s  ({cell['header_s']}"
                    f" / {cell['first_s']} / {cell['cont_s']}), {cell['reads']} reads")
    opens = card.get("open_ms_by_phase")
    if opens:
        lines.append("")
        lines.append("Texture opens, callback time (count, p50 / p95 / p99 / max)")
        for phase, sides in opens.items():
            for side, by_read in sides.items():
                for read, stats in by_read.items():
                    lines.append(f"  {phase:<8} {side:<7} {read:<7}: {_ms_line(stats)}")
    join = card.get("ops_join")
    if join:
        lines.append("")
        if join.get("clock_offset_s") is None:
            lines.append(f"Client side: not joined ({join.get('why')})")
            return lines
        lines.append(
            f"Client side (clock offset {join['clock_offset_s']} s, harness pid "
            f"{join['harness_pid']}): {join['client_opens']} opens"
            f" ({join['opens_unmatched']} without a trace event), {join['client_reads']} reads"
            f" ({join['reads_without_event']} native, no event)")
        for phase, kinds in join["opens"].items():
            for kind, by_read in kinds.items():
                for read, stats in by_read.items():
                    lines.append(f"  open {phase:<8} {kind:<12} {read:<7}: {_ms_line(stats)},"
                                 f" transit p50 {stats['transit_ms_p50']} p95"
                                 f" {stats['transit_ms_p95']} ms")
        for phase, kinds in join["reads"].items():
            for kind, stats in kinds.items():
                lines.append(f"  read {phase:<8} {kind:<12}        : {_ms_line(stats)},"
                             f" transit p50 {stats['transit_ms_p50']} p95"
                             f" {stats['transit_ms_p95']} ms")
    return lines


def render(card: dict) -> str:
    lines = [
        f"Texture opens {card['opens']}, that read {card['opens_that_read']}, "
        f"level unknown {card['opens_level_unknown']}",
        f"Ready textures {card['ready_texture_share']}, "
        f"ready share of reading opens {card['ready_share_of_reading']}",
        "",
        "Ready share by level (opens that read: ready / partly / built)",
    ]
    for phase, levels in card["ready_by_level"].items():
        lines.append(f"  {phase}")
        for level, cell in levels.items():
            lines.append(
                f"    level {level:>4}: {cell['opens']:>6} opens, ready {cell['ready_share']}"
                f"  ({cell['ready']} / {cell['partly']} / {cell['built']})"
            )
    if card.get("segments"):
        lines.append("")
        lines.append("By segment (opens that read; ready share of those with a known level)")
        for name, cell in card["segments"].items():
            flown = (f"{cell['minutes']:>5} min {cell['km']:>6} km, AGL {cell['agl_p50_m']:>5} m, "
                     f"{cell['gs_p50_mps']:>3} m/s" if "minutes" in cell else " " * 41)
            lines.append(
                f"  {name:<9} {flown}: {cell['opens']:>6} opens, ready "
                f"{cell['ready_share_known_levels']}, by level {cell['ready_by_level']}, "
                f"live wait {cell['live_wait_s']} s"
            )
    lines.extend(_render_waits_and_opens(card))
    lines.append("")
    lines.append("Rings: where X-Plane first asked for a level in flight, to the near edge "
                 "over the ground (km)")
    for width, levels in card["rings"].items():
        lines.append(f"  {width} px")
        for level, ring in levels.items():
            lines.append(
                f"    level {level}: n {ring['n']:>5}  p50 {ring['edge_ground_p50_km']:>6}  "
                f"p90 {ring['edge_ground_p90_km']:>6}  max {ring['edge_ground_max_km']:>6}  "
                f"(3-D to the centre {ring['centre_3d_p50_km']}, size {ring['size_km']})"
            )
    distance = card.get("distance") or {}
    if distance.get("doubling_error"):
        lines.append(
            f"Rings from level to level (should double): over the ground "
            f"{distance['ratios'].get('ground_m')}, in 3-D {distance['ratios'].get('d3_m')}; "
            f"fits use {'the ground distance' if distance['chosen'] == 'ground_m' else '3-D'}"
        )
    lines.append("")
    for rule, by_width in card["paging_fits"].items():
        for width, fitted in by_width.items():
            if fitted:
                lines.append(
                    f"Paging k ({rule}, {width} px): {fitted['k']}, agreement "
                    f"{fitted['agreement']} over {fitted['samples']} samples"
                )
    for rule, by_width in (card.get("boundary_k") or {}).items():
        values = {w: k for w, k in by_width.items() if k}
        if values:
            lines.append(f"Ring constant ({rule}, median of x / 2^level): {values}")
    if card.get("f7"):
        f7 = card["f7"]
        lines.append(
            f"F7: both widths under one k: own pixels {f7['own_px']['k']} "
            f"(agreement {f7['own_px']['agreement']}), top of the file "
            f"{f7['top_of_file']['k']} (agreement {f7['top_of_file']['agreement']}), "
            f"samples {f7['samples']}: {f7['verdict']}"
        )
    else:
        lines.append(
            f"F7: needs {F7_MIN_SAMPLES} ring reads (levels 0 to 3) of 4096 px and of "
            "8192 px textures in flight"
        )
    if card.get("miss_causes"):
        lines.append("")
        lines.append(f"Miss causes (session report): {json.dumps(card['miss_causes'])}")
    gates = card.get("gates")
    if gates:
        lines.append("")
        lines.append(f"From the log ({gates['session_minutes']} minutes):")
        lines.append(f"  written MB by kind: {json.dumps(gates['written_mb_by_kind'])}")
        for name in ("gate_w", "gate_r", "gate_m"):
            gate = gates.get(name)
            if gate is None:
                lines.append(f"  {name}: no counters in this log")
                continue
            verdict = "open" if gate["open"] else "closed"
            numbers = ", ".join(f"{k} {v}" for k, v in gate.items() if k != "open")
            lines.append(f"  {name}: {verdict} ({numbers})")
        lines.append(f"  row built to servable: {json.dumps(gates['row_to_servable'])}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trace")
    parser.add_argument("--report", help="the session report folder or report.json")
    parser.add_argument("--log", help="the session's autoortho.log: gates W, R and M")
    parser.add_argument("--ops", help="the replay's per-operation file (<run>.ops.csv.gz):"
                                      " the client's side joined to the trace")
    parser.add_argument("--boundary", type=float, default=None,
                        help="with --ops: the loading screen's end in the replay's time"
                             " (default: the run's JSON beside the --ops file)")
    parser.add_argument("--json", help="write the scorecard to this file")
    args = parser.parse_args(argv)
    events = read_trace.load(args.trace)
    card = score(events, load_report(args.report))
    if args.log:
        card["gates"] = gates_from_log(args.log)
    if args.ops:
        boundary = args.boundary if args.boundary is not None else boundary_beside(args.ops)
        card["ops_join"] = join_ops(events, read_ops(args.ops), boundary=boundary)
    print(render(card))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(card, handle, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
