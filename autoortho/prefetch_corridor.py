"""Which level of which texture prefetch fetches next, and how urgently.

X-Plane asks for a level of a texture when the aircraft crosses that level's
ring around it (paging_model.py). Prefetch looks at every texture in a
corridor along the true track, every few seconds, and for each one works out

* the level it needs: the sharpest level whose ring the aircraft will be
  inside at some moment of the next ``lead_s`` seconds, flying straight on;
* when: the seconds until the aircraft crosses that ring. The soonest is
  fetched first. (The time until the aircraft is *over* the texture says
  little: X-Plane reads it one ring earlier, 8 to 65 km before.)

Looking again every few seconds raises a texture's level as the aircraft
approaches, so the lead need only cover the time a level takes to fetch and
build, not the gap between two plans.

The module is pure (no getortho import, no clock, no I/O). The prefetcher
(``getortho.SpatialPrefetcher``) and the simulator
(``tools/bench/predict_sim.py``) call the same functions, so what the
simulator scores is what flies. Prediction plan, stage PF.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

try:
    from autoortho.paging_model import BASE_LEVEL, ring_m
except ImportError:
    from paging_model import BASE_LEVEL, ring_m

# Below this ground speed there is no path to look along: parked and taxiing.
# A helicopter or an ultralight cruises at 15 to 30 m/s.
MIN_SPEED_MPS = 5.0
# The corridor is planned again this often.
PLAN_EVERY_S = 5.0
# A level wanted this soon is fetched on its own before a sharper one.
SOON_S = 20.0
# The rings are widened by this, for what the ring model does not know.
RING_MARGIN = 1.06
# The corridor reaches to the ring of the coarsest level that has one, but no
# further than this: X-Plane has no scenery loaded beyond it.
MAX_HALF_WIDTH_M = 150_000.0
# Download priorities of prefetch (lower goes first; live reads are below
# 100): one step per DEADLINE_STEP_S of time left, then work without a
# deadline.
PRIORITY_BASE = 100
DEADLINE_STEP_S = 3.0
DEADLINE_STEPS = 60

M_PER_DEG = 111320.0


def deadline_priority(when_s, undated_rank=0):
    """The download priority of prefetch that X-Plane will want in ``when_s``."""
    if when_s is None or not math.isfinite(when_s):
        return PRIORITY_BASE + DEADLINE_STEPS + 1 + max(0, int(undated_rank))
    return PRIORITY_BASE + min(DEADLINE_STEPS, int(max(0.0, when_s) / DEADLINE_STEP_S))


def half_width_m(k, size_m, radius_m):
    """How far beside the path textures of ``size_m`` are looked at.

    X-Plane reads them out to the ring of level 3, wherever the configured
    radius ends: the setting can only widen the corridor.
    """
    return max(radius_m, min(MAX_HALF_WIDTH_M, ring_m(k, size_m, BASE_LEVEL - 1)))


@dataclass(frozen=True)
class Need:
    """``level`` of a texture is wanted ``when_s`` seconds from now."""

    level: int
    when_s: float


def need(along_m, across_m, size_m, speed_mps, lead_s, k):
    """The :class:`Need` of a texture whose centre lies ``along_m`` ahead of
    the aircraft and ``across_m`` beside its track."""
    speed = max(0.1, float(speed_mps))
    across = abs(across_m)
    # Where on the straight path of the lead the texture is nearest.
    nearest_along = min(max(along_m, 0.0), speed * lead_s)
    closest = math.hypot(along_m - nearest_along, across)
    level = BASE_LEVEL
    for finer in range(BASE_LEVEL):
        if closest < ring_m(k, size_m, finer):
            level = finer
            break
    ring = ring_m(k, size_m, level)
    if ring <= across:
        return Need(level, nearest_along / speed)
    crossing = along_m - math.sqrt(ring * ring - across * across)
    return Need(level, max(0.0, crossing) / speed)


def needs(along_m, across_m, size_m, speed_mps, lead_s, k):
    """The levels to fetch of a texture, the sooner wanted first.

    Usually one. A texture first seen close by (after a start, a turn, or at
    high speed) crosses coarser rings before the one its lead reaches to:
    X-Plane reads the coarse level first, and it is there in a few chunks.
    """
    sharpest = need(along_m, across_m, size_m, speed_mps, lead_s, k)
    soon = need(along_m, across_m, size_m, speed_mps, min(lead_s, SOON_S), k)
    if soon.level <= sharpest.level:
        return (sharpest,)
    return (soon, sharpest)


# The tight rule (AO_PAGING_TIGHT=1 in getortho; OrthoStreamXP gap plan,
# levers 2 and 4: images finer than X-Plane read). The rings are not
# widened, and the coarse levels are planned at most TIGHT_LEAD_S ahead;
# level 0 keeps the whole lead. Run over ref1's positions and reads with the
# k of its round-2 replay, no level X-Plane read in flight loses its
# prefetch, and 4 of 2,805 get less than 20 s of lead where they had more;
# the images of levels it never read fall by a quarter. OrthoStreamXP plans
# every level 60 s ahead, without a margin (MipWarmer.LeadSeconds).
TIGHT_MARGIN = 1.0
TIGHT_LEAD_S = 45.0


def tight_needs(along_m, across_m, size_m, speed_mps, lead_s, k,
                margin=TIGHT_MARGIN, coarse_lead_s=TIGHT_LEAD_S):
    """:func:`needs` under the tight rule.

    ``k`` is the ring model's own constant, not widened by
    :data:`RING_MARGIN`: the rings are widened by ``margin`` instead. Level
    0 is planned ``lead_s`` ahead, the coarser levels ``min(lead_s,
    coarse_lead_s)`` ahead. The coarse needs come first.
    """
    k_tight = k * margin
    sharp = tuple(
        n for n in needs(along_m, across_m, size_m, speed_mps, lead_s, k_tight)
        if n.level <= 0
    )
    coarse_lead = min(lead_s, coarse_lead_s)
    coarse = tuple(
        n for n in needs(along_m, across_m, size_m, speed_mps, coarse_lead, k_tight)
        if n.level > 0
    )
    return coarse + sharp


# Optional adaptive timing for the tight plan. Keep every ring. A straight
# path nearly through the centre can justify fetching level 0 while there
# is still time to build level 1 from it. Else limit the expensive guess
# to the coarse lookahead. Leave at least four planning cycles for level 1.
LEVEL1_RECHECK_S = 28.0
STEADY_TURN_DEG_S = 0.05


def adaptive_needs(planned, across_m, size_m, speed_mps, turn_rate, k, lead_s):
    """Return (needs, level 1 deferred) for a full-detail capable worker.

    A straight path through both rings may reach level 1 in the plan
    one or two cycles before level 0. Hold that first request too, but
    only if there will be time for a full build before the fallback.
    Do not ask for level 0 any earlier than the configured lead.
    """
    sharp = next((n for n in planned if n.level == 0), None)
    if not planned or planned[-1].level > 1:
        return planned, False
    if sharp is not None and sharp.when_s <= TIGHT_LEAD_S:
        return planned, False
    ring = ring_m(k, size_m, 0)
    across = abs(across_m)
    steady = abs(turn_rate) <= STEADY_TURN_DEG_S and across + size_m / 4 <= ring
    if steady:
        # Flight distance between the two ring crossings on this track.
        gap = (math.sqrt(ring_m(k, size_m, 1) ** 2 - across ** 2)
               - math.sqrt(ring ** 2 - across ** 2))
        window = lead_s - LEVEL1_RECHECK_S - 2 * PLAN_EVERY_S
        steady = speed_mps * window >= gap
    if not steady:
        # A custom coarse lead may also reach level 0. Never remove
        # the only request for this texture.
        coarse = tuple(n for n in planned if n.level != 0)
        return (coarse or planned), False
    # The nearer coarser ring (if any) is still needed. Reconsider
    # level 1 every plan, even if the full-detail builder was busy.
    without_one = tuple(n for n in planned
                        if n.level != 1 or n.when_s <= LEVEL1_RECHECK_S)
    return without_one, len(without_one) != len(planned)


def deferred_levels(wanted, tight):
    """The levels the plan ``wanted`` asks for now that the plan ``tight``
    leaves for later: from the finest level of ``wanted`` to the one before
    the finest of ``tight``. Both are tuples of :class:`Need`."""
    if not wanted or not tight:
        return ()
    return tuple(range(min(n.level for n in wanted), min(n.level for n in tight)))


@dataclass(frozen=True)
class Corridor:
    """The ground within ``radius_m`` of the path flown in ``lookahead_s``."""

    lat: float
    lon: float
    track_deg: float
    speed_mps: float
    radius_m: float
    lookahead_s: float

    @property
    def reach_m(self):
        return max(0.0, self.speed_mps) * self.lookahead_s

    def offsets(self, lat, lon):
        """(metres ahead along the track, metres to its right)."""
        track = math.radians(self.track_deg)
        north = (lat - self.lat) * M_PER_DEG
        d_lon = (lon - self.lon + 180.0) % 360.0 - 180.0
        # The mean latitude keeps a texture 200 km north or south in place.
        east = d_lon * M_PER_DEG * math.cos(math.radians((lat + self.lat) / 2.0))
        return (
            east * math.sin(track) + north * math.cos(track),
            east * math.cos(track) - north * math.sin(track),
        )

    def holds(self, along_m, across_m):
        return (
            -self.radius_m <= along_m <= self.reach_m + self.radius_m
            and abs(across_m) <= self.radius_m
        )

    def covers(self, lat, lon):
        return self.holds(*self.offsets(lat, lon))

    def bounds(self):
        """(lat_min, lon_min, lat_max, lon_max) around the corridor. The
        longitudes may lie beyond 180 degrees (the corridor crosses it)."""
        track = math.radians(self.track_deg)
        north = self.reach_m * math.cos(track)
        east = self.reach_m * math.sin(track)
        # Half the corridor's width and the ends, turned any way.
        pad = self.radius_m * math.sqrt(2.0)
        lat_min = self.lat + (min(0.0, north) - pad) / M_PER_DEG
        lat_max = self.lat + (max(0.0, north) + pad) / M_PER_DEG
        widest = min(85.0, max(abs(lat_min), abs(lat_max)))
        m_per_lon = M_PER_DEG * max(0.01, math.cos(math.radians(widest)))
        return (
            max(-85.0, lat_min),
            self.lon + (min(0.0, east) - pad) / m_per_lon,
            min(85.0, lat_max),
            self.lon + (max(0.0, east) + pad) / m_per_lon,
        )
