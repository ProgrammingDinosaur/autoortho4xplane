"""Bounded camera demand, independent of satellite zoom and mip selection."""
from dataclasses import dataclass
from functools import lru_cache
import math

import numpy as np

from .geo import Cell, DEG, STEP, NROWS, cell_width, distance, wrap


@dataclass(frozen=True, slots=True)
class Pick:
    cell: Cell
    key: int
    level: int
    texture: int
    distance: float
    score: float
    remaining_s: float


@lru_cache(maxsize=3)
def _grid(cell, radius):
    """Superset of the visible sector, including cell-width changes at latitude bands."""
    lat_extent = math.ceil(radius / (DEG * STEP)) + 2
    first = max(0, cell.row - lat_extent)
    stop = min(NROWS, cell.row + lat_extent + 1)
    rows = np.arange(first, stop)
    lats = (rows + .5)*STEP - 90
    widths = np.array([cell_width(r) for r in range(first, stop)])
    scales = DEG * np.cos(np.deg2rad(lats))
    counts = np.rint(360 / widths).astype(int)
    center = np.floor((cell.lon + 180) / widths).astype(int)
    span = np.ceil(radius / (scales * widths)).astype(int) + 3
    lengths = np.minimum(counts, span * 2 + 1)
    idx = np.repeat(np.arange(len(rows)), lengths)
    start = np.cumsum(lengths) - lengths
    cols = (np.arange(len(idx)) + (center-span-start)[idx]) % counts[idx]
    lon = (cols+.5)*widths[idx] - 180
    keys = (rows[idx].astype(np.int64) << 16) | cols
    return keys, lats[idx], lon, scales[idx], (widths * scales * .5)[idx]


def _lookahead(view, previous, near):
    attached = (view.flags & 8 and
                distance(view.lat, view.lon, view.aircraft_lat, view.aircraft_lon) < 150 and
                abs(view.altitude - view.aircraft_alt) < 100)
    if attached:
        length = min(near, max(0, view.speed)*45)
        angle = math.radians(view.track)
        return math.sin(angle)*length, math.cos(angle)*length, max(0, view.speed)
    if previous and previous.epoch == view.epoch:
        dt = view.sim_time - previous.sim_time
        if .05 < dt < 5:
            x = wrap(view.lon - previous.lon) * DEG * math.cos(math.radians(view.lat))
            y = (view.lat - previous.lat) * DEG
            speed = math.hypot(x, y) / dt
            if .5 < speed < 450:
                scale = min(near / (speed*dt), 10 / dt)
                return x*scale, y*scale, speed
    return 0, 0, 0


def select(view, options, previous=None, retained=(), synthetic=False):
    if not view.moving:
        return ()
    near, far = options.near_m, options.far_m
    if view.agl < 0:
        near, far = min(1500, near), min(4000, far)
    margin = max(500, far*.15)
    keys, lat, lon, scale, dx = _grid(Cell.at(view.lat, view.lon), far+margin)
    x = ((lon - view.lon + 180) % 360 - 180) * scale
    y = (lat - view.lat) * DEG
    dy = STEP * DEG * .5
    closest = np.hypot(np.maximum(0, np.abs(x) - dx), np.maximum(0, np.abs(y) - dy))
    heading = math.radians(view.heading)
    s, c = math.sin(heading), math.cos(heading)
    forward = x*s + y*c
    side = abs(x*c - y*s)
    # Footprint intersection with the forward sector. A downward view includes
    # the camera nadir, even if the aircraft is many kilometres away.
    angle = math.radians(min(89, view.fov/2 + 4))
    spread = np.hypot(dx, dy)
    visible = (forward >= -spread) & (side*math.cos(angle) <= forward*math.sin(angle) + spread)
    inner = min(near, 1500)
    if view.pitch < -40:
        inner = min(far, max(inner, max(0, view.agl)*math.tan(angle)))
    flag = 0x80000000 if synthetic else 0
    if flag:
        keys = keys | flag
    old = np.isin(keys, np.fromiter(retained, np.int64), kind="sort") if retained else False
    inside = (closest <= inner) | visible
    eligible = ((closest <= far) & inside) | (old & (closest <= far+margin))
    ids = np.flatnonzero(eligible)
    if not len(ids):
        return ()
    x0, y0, speed = _lookahead(view, previous, near)
    x, y = x[ids], y[ids]
    ahead = np.hypot(x-x0, y-y0)
    distance_m = np.hypot(x, y)
    d = closest[ids]
    slant = np.hypot(d, max(view.agl, 0))
    score = .65*distance_m + .35*ahead
    # Keep a nearby ring, favor what is in view, and avoid thrashing a
    # displayed revision merely because the camera crossed a sector boundary.
    score += (~visible[ids]) * np.minimum(2000, distance_m * .75)
    score += (~inside[ids]) * far
    if retained:
        score -= old[ids]*200
    cap = options.max_cells if view.agl >= 0 else min(60, options.max_cells)
    if len(ids) > cap:
        best = np.argpartition(score, cap-1)[:cap]
        order = best[np.argsort(score[best], kind="stable")]
    else:
        order = np.argsort(score, kind="stable")
    # Screen-space width informs texture cost. Do not re-encode an existing
    # object when the projected width moves across this boundary.
    pixels = max(640, min(view.width, 16384)) / (2*math.tan(angle))
    projected = 2*spread[ids]*pixels/np.maximum(1, slant)
    detail = ((options.max_level == 18) & (0 <= view.agl < 6000) &
              (d <= near) & (projected >= 70) & inside[ids])
    texture = np.where(detail, np.where(projected >= 320, 2048, 1024), 512)
    if speed > 1:
        along = (x*x0+y*y0) / max(1, math.hypot(x0, y0))
        remaining = np.maximum(0, (along + np.where(detail, near, far) + spread[ids])/speed)
    else:
        remaining = np.full(len(ids), np.inf)
    values = zip(keys[ids[order]].tolist(), detail[order].tolist(), texture[order].tolist(),
                 d[order].tolist(), score[order].tolist(), remaining[order].tolist())
    return tuple(Pick(Cell((key >> 16) & 0x7fff, key & 65535), key, 18 if high else 16,
                      size, meters, rank, seconds)
                 for key, high, size, meters, rank, seconds in values)


class Planner:
    def __init__(self):
        self.last = self.options = self.previous = None
        self.picks = ()
        self.when = 0

    def update(self, v, options, now, retained, synthetic=False):
        if not v.moving:
            self.previous = self.last = None
            return False
        prev = self.last
        moving = v.speed > 1 or (prev and (prev.lat != v.lat or prev.lon != v.lon))
        dirty = (not prev or v.epoch != prev.epoch or options != self.options or
                 distance(v.lat, v.lon, prev.lat, prev.lon) > 50 or
                 abs(wrap(v.heading-prev.heading)) > 5 or abs(v.pitch-prev.pitch) > 5 or
                 abs(v.fov-prev.fov) > 2 or abs(v.altitude-prev.altitude) > 75 or
                 (0 <= v.agl < 6000) != (0 <= prev.agl < 6000) or
                 abs(v.speed-prev.speed) > 10 or v.approach != prev.approach or
                 (moving and now-self.when > 10))
        if dirty:
            self.picks = select(v, options, self.previous, retained, synthetic)
            self.last, self.options, self.when = v, options, now
        self.previous = v
        return dirty
