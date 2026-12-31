"""Warm the textures around the start airport before X-Plane sends a position.

On the loading screen X-Plane reads the load level of every texture it loads,
then the near and middle levels of the textures around the aircraft. It sends
no position until the flight starts, so those reads waited for their images:
154 s on ref1 (orthostreamxp-gap-plan.md, "Waits on the loading screen").
OrthoStreamXP infers the aircraft from the first full-detail read and warms
the textures nearby.

The start warm (:class:`StartWarm`, OrthoStreamXP gap plan, second round,
item 5) does it along OrthoStreamXP's lines:

* **Focus** (:class:`FocusEstimate`): X-Plane's first level-0 read places it
  at that texture's centre; then it is the mean of the centres of the
  textures whose level 0 X-Plane read in the last 60 s, and the plan is made
  again whenever it moves 1.5 km. Without a level-0 read, the old rule: the
  median of the first three textures read at level 1 or finer. A real
  position replaces it (``start_focus_error_km`` says how far the estimate
  was), and after a jump the start begins again around the new position.
* **Plan** (:func:`plan`): each loaded texture (those whose ``.ter`` X-Plane
  opened) gets the level the paging model wants at its distance: for an
  8192 px texture level 0 to about 9 km over the ground, 1 to 17, 2 to 33,
  3 to 66 (4096 px textures by their size). Finest level first, nearest
  first; then the level-3 ring (within 100 km), so the lead on level 3 stays.
  The fine textures take at most ``MEMORY_MB`` (their levels and the images
  of their finest level). Textures whose ``.ter`` opens later join the plan
  (looked for every second).
* **Lane**: the images are asked for in the live lane, at priorities
  behind every read X-Plane waits on, far textures' first reads included,
  and ahead of the read-ahead (50) and prefetch (``PRIORITIES``); the images
  outstanding at those priorities are capped by band (``CAPS``), and those
  still waiting when the plan drops a texture or the start ends are taken
  back out. A planned level 0 asks for the images of the rows it builds
  next only, at a priority by its rank in the plan (the nearest first).
* **Speed**: the texture list is prepared while X-Plane loads its scenery,
  before the first sharp read, so queueing takes milliseconds. Nothing is
  downloaded before the focus, unless the idle-gap warm is on
  (``AO_START_IDLE_WARM``, off: :class:`IdleGapWarm`, level 3 and the tail
  of level 2 around the loaded DSFs' centre).
* **Whole levels**: while the start lasts (until the aircraft first passes
  10 m/s, or again after a jump), levels 0 to 2 of the planned textures are
  built whole ahead of X-Plane (``getortho.build_level_ahead``): at most
  ``HEAVY_JOBS`` heavy textures at once, so they finish one after another.
  A level above 0 is built once its images are all here (or from level 0 by
  halving), never beside a read's build of it, never with an image that does
  not decode; a read that waits for it raises its build to a live one. A
  read of level 0 to 2 that finds its level not built starts the same work
  for that texture, at the read's own priority, instead of leaving the rest
  of the level to the read-ahead; a read's own level-0 job made whole gets
  its lead behind the reads back when the start ends.

Internal switches, all on unless said: ``AO_START_FOCUS=0`` turns every
start warm off; ``AO_START_WARM=0`` brings back the old start focus and its
one pass (:class:`StartFocus`); ``AO_START_FOCUS_LEVEL0=0``: the focus by the
old rule only; ``AO_START_REPLAN=0``: planned once, never moved;
``AO_START_WARM_PAGING=0``: the old fixed rings instead of the paging model;
``AO_START_WARM_LIVE=0``: the old bounded prefetch lane;
``AO_START_WARM_PREPARE=0``: the list made only once the focus is set;
``AO_START_WARM_WHOLE=0``: images only, no whole-level builds;
``AO_START_WARM_READS=0``: reads start nothing; ``AO_START_IDLE_WARM=1``
(off): call the idle-gap hook; ``AO_START_FOCUS_AT_ONCE=0``: the focus
evidence of textures native code opened only from the native read drain
(once a second), as before 2026-12-15. Tunables: ``AO_START_PLAN_SETTLE_S``
(0.9: the first plan of a start waits that long after the first evidence;
0 plans at once), ``AO_START_WARM_HEAVY`` (8),
``AO_START_WARM_LIGHT`` (4), ``AO_START_WARM_CAPS`` (``2048,512``: fine
levels, level-3 ring), ``AO_START_WARM_PRIORITIES`` (``36,44,45,46,47``:
levels 0 to 3, ring; the level-0 builds by rank from the first up to just
before the second), ``AO_START_WARM_MEMORY_MB`` (1024),
``AO_START_FOCUS_WINDOW_S`` (60), ``AO_START_REPLAN_KM`` (1.5).

The old start focus (``AO_START_WARM=0``): before the first real position, a
read of level 1 or finer that reaches past X-Plane's first 64 KB read places
the focus at that texture's centre: the median of the first three such
textures. One pass then warms the loaded textures around it, coarse levels
first and nearest first within each: level 3 within 100 km, 2 within 50 km,
1 within 25 km, 0 within 8 km. The first real position ends it.
"""

import logging
import math
import os
import statistics
import threading
import time

try:
    from autoortho import paging_model
except ImportError:  # direct execution / PyInstaller layout
    import paging_model

log = logging.getLogger(__name__)

ENV_SWITCH = "AO_START_FOCUS"
# Reads of this level or finer place the focus.
SHARP_LEVEL = 1
DDS_HEADER_BYTES = 128
# X-Plane's read size: its first read of every texture is the header chunk.
XPLANE_CHUNK = 65536
# Textures whose centres make the focus (their median).
SAMPLES = 3
# (level, radius from the focus to a texture's centre in metres), coarse
# levels first: the pass runs in this order.
RINGS = ((3, 100_000.0), (2, 50_000.0), (1, 25_000.0), (0, 8_000.0))
# Seconds until X-Plane reads each level, for the download order: the
# coarse levels go first, all of them ahead of the .ter load-ahead (which
# has no deadline) and behind X-Plane's own reads.
RING_DUE_S = {3: 0.0, 2: 3.0, 1: 6.0, 0: 9.0}
# The pass waits this long at most for download capacity, in all.
PASS_SECONDS = 120.0
RETRY_SECONDS = 0.25


def enabled(environ=None):
    """The internal switch: on unless ``AO_START_FOCUS`` says off."""
    value = (os.environ if environ is None else environ).get(ENV_SWITCH, "1")
    return str(value).strip().lower() not in ("0", "false", "no", "off")


def level_end(width_px, level, block_bytes=8):
    """The byte offset where ``level`` of a square texture file ends."""
    end = DDS_HEADER_BYTES
    w = max(1, int(width_px))
    for _ in range(int(level) + 1):
        end += max(1, (w * w) >> 4) * int(block_bytes)
        w = max(1, w >> 1)
    return end


def reaches_past_first_read(width_px, level, block_bytes=8):
    """Whether X-Plane reads ``level`` at offset 65536 or more.

    The reads report the level they want (``note_texture_wanted``), not their
    offset. X-Plane reads a level from the 64 KB chunk that holds its start,
    or, for level 0, on from where the header chunk ended: at 65536 or later
    exactly when the level ends past the first 64 KB. A small texture's
    levels 0 and 1 lie inside its first read and say nothing of distance.
    """
    return level_end(width_px, level, block_bytes) > XPLANE_CHUNK


def ring_jobs(focus, textures, rings=RINGS):
    """The pass: ``[(level, texture)]``, coarse levels first, nearest first.

    ``textures``: ``(row, col, maptype, zoom, lat, lon)`` each.
    """
    lat, lon = focus
    placed = sorted(
        (
            (paging_model.ground_distance_m(lat, lon, t[4], t[5]), t)
            for t in textures
        ),
        key=lambda item: item[0],
    )
    jobs = []
    for level, radius in rings:
        for distance, texture in placed:
            if distance > radius:
                break
            jobs.append((level, texture))
    return jobs


class StartFocus:
    """The aircraft's place before X-Plane sends it, and one pass of warming."""

    def __init__(self, on=None, clock=time.monotonic, sleep=time.sleep):
        self.on = enabled() if on is None else bool(on)
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._samples = []  # (texture key, lat, lon)
        self.focus = None
        # A real position arrived (or the switch is off): nothing more to do.
        self.done = not self.on
        self.error_km = None
        self._thread = None

    def note_read(self, row, col, zoom, width_px, level, block_bytes=8):
        """X-Plane wants ``level`` of a texture and sent no position yet.

        Returns the focus ``(lat, lon)`` when this read sets it, else None.
        """
        if self.done or self.focus is not None:
            return None
        if level is None or int(level) > SHARP_LEVEL:
            return None
        if not reaches_past_first_read(width_px, level, block_bytes):
            return None
        key = (int(row), int(col), int(zoom))
        lat, lon = paging_model.tile_centre(*key)
        with self._lock:
            if self.done or self.focus is not None:
                return None
            if any(sample[0] == key for sample in self._samples):
                return None
            self._samples.append((key, lat, lon))
            if len(self._samples) < SAMPLES:
                return None
            self.focus = (
                statistics.median(sample[1] for sample in self._samples),
                statistics.median(sample[2] for sample in self._samples),
            )
            return self.focus

    def note_position(self, lat, lon):
        """The first real position: the start focus ends here.

        Returns how far the focus was from it in km, once; None when no
        focus was set.
        """
        with self._lock:
            if self.done:
                return None
            self.done = True
            focus = self.focus
        if focus is None:
            return None
        self.error_km = paging_model.ground_distance_m(
            focus[0], focus[1], lat, lon
        ) / 1000.0
        return self.error_km

    def start_ring(self, textures, prefetch, metric=None):
        """Run :meth:`run_ring` on a thread of its own."""
        focus = self.focus
        if focus is None or self.done:
            return None
        thread = threading.Thread(
            target=self.run_ring,
            args=(focus, textures, prefetch, metric),
            name="StartRing",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return thread

    def run_ring(self, focus, textures, prefetch, metric=None):
        """One pass over the loaded textures around ``focus``.

        ``textures()``: the loaded textures, ``(row, col, maptype, zoom, lat,
        lon)`` each. ``prefetch(texture, level) -> (submitted, complete)``
        queues the images of ``level`` and the coarser ones; 0 and not
        complete means nothing could start now (no capacity), and it is
        tried again until the pass's time is up. Ends at the first real
        position. Returns ``(textures, chunks)`` reached.
        """
        count = metric or (lambda name, n=1: None)
        jobs = ring_jobs(focus, textures())
        deadline = self._clock() + PASS_SECONDS
        seen = set()
        chunks = 0
        for level, texture in jobs:
            while True:
                if self.done:
                    return len(seen), chunks
                try:
                    submitted, complete = prefetch(texture, level)
                except Exception as exc:
                    log.debug(f"Start ring warm of {texture[:4]} failed: {exc}")
                    submitted, complete = 0, True  # not tried again
                if submitted or complete:
                    break
                if self._clock() >= deadline:
                    log.info(
                        f"Start ring stopped after {PASS_SECONDS:.0f} s without "
                        f"download capacity: {len(seen)} textures, {chunks} images"
                    )
                    return len(seen), chunks
                self._sleep(RETRY_SECONDS)
            key = tuple(texture[:4])
            if key not in seen:
                seen.add(key)
                count("start_ring_textures")
            if submitted:
                chunks += submitted
                count("start_ring_chunks", submitted)
        log.info(f"Start ring queued {chunks} images of {len(seen)} textures")
        return len(seen), chunks


# ===========================================================================
# The start warm (OrthoStreamXP gap plan, second round, item 5)
# ===========================================================================

WARM_SWITCH = "AO_START_WARM"
# The finest level of a texture's own work goes to level 2; level 3 is the
# ring's (and the last level of a planned texture's chain).
FINE_LEVEL = 2
RING_LEVEL = 3
# Download priorities in the live lane (lower first) of the planned work by
# level (0 to 3) and of the level-3 ring. X-Plane's own reads ask at 0 (near
# band), 10 + level (middle) and 30 (far; wait_bands.chunk_priority), plus at
# most about 5 by distance once a position is known: the planned work goes
# behind every read X-Plane waits on, far textures' first reads included, and
# ahead of the read-ahead (50), prefetch and the .ter load-ahead (100). The
# planned level-0 builds go from the first priority up by their rank in the
# plan (nearest first, at most up to the level-1 priority), so the nearest
# texture's level is done first instead of all of them a little at a time;
# they ask for the images of the rows they build next only (no rest of the
# level in the live lane). A level X-Plane started reading during the start
# asks at its read's priority + 1 (StartWarm.on_level_read).
PRIORITIES = (36, 44, 45, 46)
RING_PRIORITY = 47
# Images the planned work may have asked for at those priorities and not
# received yet (a level-0 build counts the rows it asks for ahead), fine
# levels and ring: what the read-ahead and the load-ahead wait behind, and
# what a wrong focus can waste before the next plan. Those still waiting in
# the live lane when the plan drops a texture or the start ends are taken
# back out (ChunkGetter.withdraw).
CAPS = (2048, 512)
# Textures whose level 0 is built ahead at once (heavy: 256 images or more),
# and whole builds of a coarser level at once (from images in memory).
HEAVY_JOBS = 8
LIGHT_JOBS = 4
FOCUS_WINDOW_S = 60.0
REPLAN_M = 1500.0
# The level-3 ring: textures within this distance of the focus.
RING_M = 100_000.0
# The planned textures' levels, at most this much memory in all: their
# levels' texture bytes and the images of the finest level asked for, which
# stay in memory while the start holds the tile (IMAGE_BYTES each, a typical
# 256 px JPEG: ~1,024 of them for level 0 of an 8192 px texture).
MEMORY_MB = 1024
IMAGE_BYTES = 32 * 1024
# The first plan of a start waits this long after the first focus evidence
# (AO_START_PLAN_SETTLE_S). X-Plane opens and starts reading the nearest
# textures in the second after its first level-0 read (ref1: about 20 of
# them, 119.6 to 120.5 s); a plan made inside that second raced those opens
# and was slow (ref1load, 2026-12-15: four runs whose plan came 0.08 to
# 0.28 s after the read waited 147 to 203 s; four whose plan came 0.90 to
# 0.97 s after it waited 107 s). The plan's time was set by the native read
# drain's phase (once a second), not on purpose: the focus evidence now
# comes at once (AO_START_FOCUS_AT_ONCE) and the plan this long after it.
PLAN_SETTLE_S = 0.9
# The idle-gap warm (AO_START_IDLE_WARM, off; IdleGapWarm): before the
# first focus, level 3 and the last rows of level 2 of the textures around
# the loaded DSFs' centre. On ref1 X-Plane opened its DSFs by 30 s and read
# its first level 0 at 119 s; 62 to 71 % of the burst's wait after it was on
# textures 20 km or more out (level 3 and the tail of level 2, levels 1 and
# 2 at 20 to 40 km). The DSFs' centre was 24.9 km from the first position:
# level 3 and three rows of level 2 within 62 km of the truth plus that
# error covered 24.5 % of the burst's images for 11,856 images.
IDLE_PRIORITY = 48  # behind the plan's ring (47), ahead of the read-ahead (50)
IDLE_IMAGES = 12_000  # the most images it asks for in a start
IDLE_RADIUS_M = 87_000.0  # the level-3 band (about 62 km) and the guess's error
IDLE_KEEP_M = 66_000.0  # at the focus: farther textures are taken back
IDLE_L2_ROWS = 3  # the tail of level 2: X-Plane's level-3 reads start in it
# The loaded DSFs place the aircraft only approximately. Keep about a
# quarter of a degree of uncertainty around the predicted level-2 ring.
IDLE_POSITION_ALLOWANCE_M = 28_000.0
IDLE_SETTLE_S = 10.0  # no new DSF for this long: the place is loaded
IDLE_CAP = 1024  # its images asked for and not here yet
IDLE_ACQUIRE_PER_CALL = 64
# The images a planned level-0 build asks for ahead (its rows being built:
# getortho.ROW_AHEAD_WINDOW rows), before its tile is there to count them.
ROW_WINDOW_IMAGES_GUESS = 160

NEW, ASKED, BUILD, DONE = "new", "asked", "build", "done"


def _environ(environ):
    return os.environ if environ is None else environ


def _flag(name, default=True, environ=None):
    value = _environ(environ).get(name)
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() not in ("0", "false", "no", "off")


def _number(name, default, low, high, environ=None):
    try:
        value = float(_environ(environ).get(name, default))
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return min(high, max(low, value))


def _numbers(name, default, low, high, environ=None):
    raw = _environ(environ).get(name)
    if raw is None or not str(raw).strip():
        return tuple(default)
    try:
        values = [float(v) for v in str(raw).replace(";", ",").split(",") if v.strip()]
    except ValueError:
        return tuple(default)
    if len(values) != len(default) or not all(math.isfinite(v) for v in values):
        return tuple(default)
    return tuple(min(high, max(low, v)) for v in values)


def warm_enabled(environ=None):
    """The start warm: on unless ``AO_START_FOCUS`` or ``AO_START_WARM`` is off."""
    return enabled(environ) and _flag(WARM_SWITCH, True, environ)


class WarmSettings:
    """The start warm's internal switches and tunables (see the module)."""

    def __init__(self, environ=None):
        self.on = warm_enabled(environ)
        self.level0_focus = _flag("AO_START_FOCUS_LEVEL0", True, environ)
        self.replan = _flag("AO_START_REPLAN", True, environ)
        self.paging = _flag("AO_START_WARM_PAGING", True, environ)
        self.live_lane = _flag("AO_START_WARM_LIVE", True, environ)
        self.prepare = _flag("AO_START_WARM_PREPARE", True, environ)
        self.whole_levels = _flag("AO_START_WARM_WHOLE", True, environ)
        self.start_rows = _flag("AO_START_ROWS", False, environ)
        self.read_levels = _flag("AO_START_WARM_READS", True, environ)
        self.idle_warm = _flag("AO_START_IDLE_WARM", False, environ)
        self.idle_selective = _flag("AO_START_IDLE_SELECTIVE", False, environ)
        self.idle_head = _flag("AO_START_IDLE_HEAD", False, environ)
        self.idle_build_l3 = _flag("AO_START_IDLE_BUILD_L3", False, environ)
        # X-Plane's first level-0 read of a texture native code opened
        # places the focus at once (getortho.note_start_focus_read), not at
        # the native read drain's next pass (up to a second later).
        self.focus_at_once = _flag("AO_START_FOCUS_AT_ONCE", True, environ)
        self.plan_settle_s = _number(
            "AO_START_PLAN_SETTLE_S", PLAN_SETTLE_S, 0.0, 10.0, environ
        )
        # The idle-gap warm's tunables (IdleGapWarm).
        self.idle_images = int(_number("AO_START_IDLE_WARM_IMAGES", IDLE_IMAGES, 0, 1_000_000, environ))
        self.idle_radius_m = 1000.0 * _number(
            "AO_START_IDLE_WARM_RADIUS_KM", IDLE_RADIUS_M / 1000.0, 1.0, 500.0, environ
        )
        self.idle_keep_m = 1000.0 * _number(
            "AO_START_IDLE_WARM_KEEP_KM", IDLE_KEEP_M / 1000.0, 0.0, 500.0, environ
        )
        self.idle_l1_rows = int(_number("AO_START_IDLE_WARM_L1_ROWS", 0, 0, 64, environ))
        self.idle_l2_rows = int(_number("AO_START_IDLE_WARM_L2_ROWS", IDLE_L2_ROWS, 0, 64, environ))
        self.idle_settle_s = _number("AO_START_IDLE_WARM_SETTLE_S", IDLE_SETTLE_S, 0.0, 600.0, environ)
        self.heavy_jobs = int(_number("AO_START_WARM_HEAVY", HEAVY_JOBS, 1, 64, environ))
        self.light_jobs = int(_number("AO_START_WARM_LIGHT", LIGHT_JOBS, 1, 64, environ))
        caps = _numbers("AO_START_WARM_CAPS", CAPS, 16, 1_000_000, environ)
        self.fine_cap, self.ring_cap = int(caps[0]), int(caps[1])
        priorities = _numbers(
            "AO_START_WARM_PRIORITIES", PRIORITIES + (RING_PRIORITY,), 1, 49, environ
        )
        self.priorities = tuple(int(p) for p in priorities[:4])
        self.ring_priority = int(priorities[4])
        # The planned level-0 builds' priorities by plan rank: from the
        # first one to just before level 1's.
        self.rank_spread = max(1, min(64, self.priorities[1] - self.priorities[0]))
        self.window_s = _number("AO_START_FOCUS_WINDOW_S", FOCUS_WINDOW_S, 1.0, 3600.0, environ)
        self.replan_m = 1000.0 * _number(
            "AO_START_REPLAN_KM", REPLAN_M / 1000.0, 0.1, 1000.0, environ
        )
        self.memory_bytes = int(
            _number("AO_START_WARM_MEMORY_MB", MEMORY_MB, 0, 1 << 20, environ) * (1 << 20)
        )
        self.ring_m = RING_M


class Prepared:
    """A loaded texture, ready to be planned: made while X-Plane loads its
    scenery, so planning on the first sharp read is arithmetic only."""

    __slots__ = ("key", "texture", "lat", "lon", "size_m", "width", "block",
                 "max_zoom")

    def __init__(self, key, texture, lat, lon, size_m, width, block=8,
                 max_zoom=None):
        self.key = key  # the tile's id
        self.texture = tuple(texture)  # (row, col, maptype, zoom)
        self.lat = float(lat)
        self.lon = float(lon)
        self.size_m = float(size_m)
        self.width = max(256, int(width))
        self.block = int(block)
        self.max_zoom = max_zoom  # the zoom of its images at level 0

    def level_images(self, level):
        side = max(1, (self.width // 256) >> int(level))
        return side * side

    def level_bytes(self, level):
        side = max(1, self.width >> int(level))
        return max(1, (side * side) >> 4) * self.block

    def chain_bytes(self, level, last=RING_LEVEL):
        return sum(self.level_bytes(lv) for lv in range(int(level), last + 1))

    def memory_bytes(self, level, last=RING_LEVEL):
        """What warming it to ``level`` keeps in memory: the levels' texture
        bytes and the images of ``level`` (the coarser ones are halved from
        it, or built from fewer images)."""
        return self.chain_bytes(level, last) + self.level_images(level) * IMAGE_BYTES

    def __repr__(self):
        return f"Prepared({self.key}, {self.width}px)"


def _ring_level(distance_m, rings=RINGS):
    """The old fixed rings (AO_START_WARM_PAGING=0): the finest level whose
    radius holds the texture, else the base level."""
    for level, radius in sorted(rings):
        if distance_m <= radius:
            return level
    return paging_model.BASE_LEVEL


def plan(focus, prepared, mip_for, *, paging=True, ring_m=RING_M, memory_bytes=None,
         used=0):
    """The start's work around ``focus``: ``(fine, ring, over_budget)``.

    ``fine``: ``[(level, distance_m, prepared)]`` for the textures X-Plane
    will want at level 0 to 2 (``mip_for(distance_m, size_m)``, the paging
    model), finest level first and nearest first. ``ring``: ``[(distance_m,
    prepared)]`` for those at level 3 within ``ring_m``, nearest first. Fine
    textures past ``memory_bytes`` (``Prepared.memory_bytes``; ``used`` of
    it taken already, by an earlier plan these join) are left out;
    ``over_budget`` counts them.
    """
    lat, lon = focus
    fine, ring = [], []
    for prep in prepared:
        if prep is None:
            continue
        distance = paging_model.ground_distance_m(lat, lon, prep.lat, prep.lon)
        if paging:
            level = min(paging_model.BASE_LEVEL, int(mip_for(distance, prep.size_m)))
        else:
            level = _ring_level(distance)
        if level <= FINE_LEVEL:
            fine.append((level, distance, prep))
        elif level == RING_LEVEL and distance <= ring_m:
            ring.append((distance, prep))
    fine.sort(key=lambda entry: (entry[0], entry[1]))
    ring.sort(key=lambda entry: entry[0])
    over = 0
    if memory_bytes:
        kept, used = [], int(used)
        for entry in fine:
            cost = entry[2].memory_bytes(entry[0])
            if (kept or used) and used + cost > memory_bytes:
                over += 1
                continue
            kept.append(entry)
            used += cost
        fine = kept
    return fine, ring, over


class FocusEstimate:
    """Where the aircraft is while the start lasts.

    * X-Plane's first level-0 read (one past its first 64 KB read) puts it
      at that texture's centre; later it is the mean of the centres of the
      textures read at level 0 in the last ``window_s``.
    * Before any level-0 read, the old rule: the median of the first three
      textures read at level 1 or finer (``SAMPLES``).
    * A real position replaces both; how far the estimate was from it is
      returned once, by the first :meth:`note_position`.

    ``planned`` is the focus the start was last planned around; :meth:`due`
    says when to plan again.
    """

    def __init__(self, *, level0=True, mean=True, window_s=FOCUS_WINDOW_S,
                 replan_m=REPLAN_M, clock=time.monotonic):
        self.level0 = bool(level0)
        self.mean = bool(mean)
        self.window_s = float(window_s)
        self.replan_m = float(replan_m)
        self._clock = clock
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        with self._lock:
            self._level0 = {}  # texture key -> (at, lat, lon)
            self._sharp = []  # (texture key, lat, lon)
            self.focus = None
            self.source = None
            self.set_at = None
            self.changed_at = None
            self.first_texture = None
            self.planned = None
            self.handed_over = False
            # The work around the planned focus stopped (prefetch switched
            # off, the warm stopped) while the start goes on: plan again.
            self.again = False

    def note_read(self, row, col, zoom, width_px, level, block_bytes=8):
        """X-Plane wants ``level`` of a texture. True when the focus moved."""
        return self.note_evidence(row, col, zoom, width_px, level, block_bytes)[1]

    def note_evidence(self, row, col, zoom, width_px, level, block_bytes=8):
        """As :meth:`note_read`, returning ``(taken, moved)``: ``taken`` when
        the read counts as evidence (not too coarse, past its first read,
        no position yet, a texture not sampled already)."""
        if level is None:
            return False, False
        level = int(level)
        if level > SHARP_LEVEL or not reaches_past_first_read(width_px, level, block_bytes):
            return False, False
        key = (int(row), int(col), int(zoom))
        now = self._clock()
        with self._lock:
            if self.source == "position":
                return False, False
            if level == 0 and self.level0:
                if not self.mean and self.source == "level0":
                    return False, False
                lat, lon = paging_model.tile_centre(*key)
                self._level0[key] = (now, lat, lon)
                cutoff = now - self.window_s
                for old in [k for k, v in self._level0.items() if v[0] < cutoff]:
                    del self._level0[old]
                points = list(self._level0.values())
                # Longitudes from the first one's side, so textures either
                # side of the antimeridian average near it, not near 0.
                ref = points[0][2]
                lon = ref + sum(
                    ((p[2] - ref + 180.0) % 360.0) - 180.0 for p in points
                ) / len(points)
                if not -180.0 <= lon < 180.0:
                    lon = ((lon + 180.0) % 360.0) - 180.0
                focus = (sum(p[1] for p in points) / len(points), lon)
                return True, self._set_locked(focus, "level0", key, now)
            if self.focus is not None:
                return False, False  # the old rule only places a first focus
            if any(sample[0] == key for sample in self._sharp):
                return False, False
            lat, lon = paging_model.tile_centre(*key)
            self._sharp.append((key, lat, lon))
            if len(self._sharp) < SAMPLES:
                return True, False
            focus = (
                statistics.median(sample[1] for sample in self._sharp),
                statistics.median(sample[2] for sample in self._sharp),
            )
            return True, self._set_locked(focus, "sharp", key, now)

    def _set_locked(self, focus, source, key, now):
        if focus == self.focus and source == self.source:
            return False
        if self.focus is None:
            self.set_at = now
            self.first_texture = key
        self.focus = focus
        self.source = source
        self.changed_at = now
        return True

    def note_position(self, lat, lon):
        """A real position. Returns how far the estimate was in km, once (at
        the first position after an estimate), else None."""
        now = self._clock()
        with self._lock:
            error_km = None
            if not self.handed_over:
                self.handed_over = True
                if self.focus is not None and self.source != "position":
                    error_km = paging_model.ground_distance_m(
                        self.focus[0], self.focus[1], lat, lon
                    ) / 1000.0
            focus = (float(lat), float(lon))
            if focus != self.focus:
                if self.focus is None:
                    self.set_at = now
                self.focus = focus
                self.changed_at = now
            self.source = "position"
            return error_km

    def due(self, replan=True):
        """``"first"``, ``"again"`` (the work stopped, see :meth:`unplan`),
        ``"moved"`` (by ``replan_m`` or more since the last plan) or None."""
        with self._lock:
            if self.focus is None:
                return None
            if self.planned is None:
                return "again" if self.again else "first"
            if not replan:
                return None
            moved = paging_model.ground_distance_m(
                self.planned[0], self.planned[1], self.focus[0], self.focus[1]
            )
            return "moved" if moved >= self.replan_m else None

    def mark_planned(self):
        """The focus is planned now: ``(focus, source, since)``, ``since``
        the time the focus took this value."""
        with self._lock:
            self.planned = self.focus
            self.again = False
            return self.focus, self.source, self.changed_at

    def unplan(self):
        """The work of the last plan was dropped while the start goes on:
        the focus (kept) is planned again (``due`` says ``"again"``)."""
        with self._lock:
            if self.planned is not None:
                self.planned = None
                self.again = True


class _Step:
    """One level of one texture: its images asked for, then its build."""

    __slots__ = ("level", "state", "pending", "left", "poll", "band", "job",
                 "owned", "window", "rank", "deferred")

    def __init__(self, level):
        self.level = level
        self.state = NEW
        self.pending = ()
        self.left = 0
        self.poll = False
        self.band = None
        self.job = None
        self.owned = False  # the start's own job, not a read's it raised
        self.window = 0  # images a planned level-0 build holds of the fine cap
        self.rank = None  # a planned level-0 build's rank: its priority offset
        self.deferred = False  # its whole build waited for a read's (counted once)

    def active_job(self):
        """A build job of this step that has not ended (it may be under way
        after the step was dropped: its tile is let go of once it ends)."""
        job = self.job
        return job is not None and not job.done.is_set()


class _Item:
    """One texture of the start: planned, or read by X-Plane (``read``)."""

    __slots__ = ("key", "prep", "target", "distance", "source", "seq", "tile",
                 "held", "steps", "done", "built", "worked", "read_levels",
                 "read_priority", "memory_blocked")

    def __init__(self, key, prep, target, distance, source, seq, tile=None):
        self.key = key
        self.prep = prep
        self.target = int(target)
        self.distance = float(distance)
        self.source = source
        self.seq = seq
        self.tile = tile
        self.held = False
        self.steps = {}
        self.done = False
        self.built = None  # the finest level the start built
        self.worked = False  # asked for images or started a build
        self.read_levels = set()
        self.read_priority = None
        self.memory_blocked = False  # waited for memory once (counted once)

    @property
    def ring(self):
        return self.source == "plan" and self.target >= RING_LEVEL

    @property
    def band(self):
        if self.source == "read":
            return "read"
        return "ring" if self.ring else "fine"

    def levels(self, last):
        """The levels whose work may run now, to ``last`` (the texture's
        base level at most: X-Plane reads on to the end of the file, and the
        coarser levels are halved from the base). Level 0 first and alone:
        built exact, it gives the coarser levels without downloads. A level
        X-Plane reads goes on at once, whatever the plan."""
        first = self.steps.get(0)
        if self.target <= 0 and (first is None or first.state != DONE):
            chain = {0}
        else:
            chain = set(range(min(self.target, last), last + 1))
        for level in self.read_levels:
            if level > 0:
                chain.update(range(level, last + 1))
        return sorted(level for level in chain if level <= last)

    def sort_key(self):
        kind = {"read": 0, "fine": 1, "ring": 2}[self.band]
        return (kind, self.target, self.distance, self.seq)

    def note_built(self, level):
        if self.built is None or level < self.built:
            self.built = level


class _Round:
    """What one dispatch round may still start."""

    __slots__ = ("heavy", "light", "room", "jobs", "images", "acquire",
                 "tight", "items", "blocked")

    ACQUIRE_PER_ROUND = 32

    def __init__(self, heavy, light, room, tight):
        self.heavy = heavy
        self.light = light
        self.room = room
        self.jobs = 0
        self.images = 0
        self.acquire = self.ACQUIRE_PER_ROUND
        self.tight = tight
        self.items = 0  # items looked at
        self.blocked = 0  # of them, those waiting for memory


class StartWarm:
    """The start warm: focus, plan, lane, preparation and whole levels.

    ``glue`` is the app (getortho's ``_StartWarmGlue``):

    * ``textures()``: the loaded textures, ``(row, col, maptype, zoom, ...)``;
      ``prepare(texture)``: a :class:`Prepared`, or None;
    * ``allowed()`` (prefetch is on), ``starting()`` (the start phase),
      ``camera()`` (``(lat, lon, ...)`` or None), ``mip_for(distance_m,
      size_m)`` (the paging model), ``memory_tight()``;
    * ``in_file(prepared, level)`` (the cache file holds the level),
      ``acquire(prepared) -> (tile, held)``, ``release(tile, built_level)``
      (a hold only), ``gone(tile)``, ``last_level(tile)`` (its base level);
    * ``at_hand(tile, level)`` (built, or in the cache file),
      ``level_images(tile, level)``, ``window_images(tile)``,
      ``request(tile, level, priority, live) -> (chunks, pending, asked) or
      None``, ``withdraw(tile, level, chunks, low, high)`` (the images
      still waiting at the start's priorities taken back out),
      ``whole_ready(tile, level) -> "images", "derive" or None``,
      ``level_busy(tile, level)`` (a read builds rows of it now),
      ``reading(tile)`` (X-Plane holds it open) and
      ``start_job(tile, level, build_priority, chunk_priority,
      rest_priority) -> job or None`` (``getortho.build_level_ahead``);
      ``raise_job(job, build_priority, chunk_priority)``, ``hurry(job)``
      (a read waits for it) and ``give_back(job)`` (a read's job made whole
      gets its own priorities and lead back).

    Read threads call :meth:`note_read` (focus evidence) and
    :meth:`on_level_read` (a level read during the start); everything else
    runs on the ``StartWarm`` thread (:meth:`run_once`).
    """

    TICK_S = 0.04
    IDLE_S = 0.5
    PREPARE_EVERY_S = 1.0
    # Native build slots and the row scheduler's order: X-Plane's reads (0),
    # the textures X-Plane is reading (1, getortho.PRIORITY_ROW_AHEAD), then
    # the planned level-0 builds from 2 up by plan rank (``rank_spread`` of
    # them), then the whole builds of levels 1 and 2.
    READ_BUILD_PRIORITY = 1
    PLAN_BUILD_PRIORITY = 2
    # The rest of a level 0 X-Plane is reading: the read-ahead's.
    READ_REST_PRIORITY = 50
    # A whole build of a level above 0 waits this long at most for an image
    # gone missing since its images were all here.
    WHOLE_WAIT_S = 0.5

    def __init__(self, glue, settings=None, clock=time.monotonic, metric=None):
        self.glue = glue
        self.settings = settings if settings is not None else WarmSettings()
        s = self.settings
        self._clock = clock
        self._metric = metric or (lambda name, n=1: None)
        self.estimate = FocusEstimate(
            level0=s.level0_focus, mean=s.replan, window_s=s.window_s,
            replan_m=s.replan_m, clock=clock,
        )
        self._lock = threading.Lock()
        self._count_lock = threading.Lock()
        # Held by the thread for a round, and by stop() for the last end.
        self._round_lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._exit_end = False  # stop() asked for the end of the start
        # Reads may place the focus and start work (the start phase).
        self.accepting = bool(s.on)
        self.armed = False
        self._armed_at = clock()
        self._new_start = False
        self._prepared = {}  # (row, col, maptype, zoom) -> Prepared or None
        self._prepared_at = None
        self._items = {}  # tile id -> _Item
        self._order = []
        self._seq = 0
        self._adopt = []  # (tile, level, priority) from reads
        self._adopted = set()  # (tile id, level) taken from reads this start
        self._started = set()  # (tile id, level) whose work started
        self._out = {"fine": 0, "ring": 0, "read": 0}
        self._releases = []  # items whose holds go once their jobs end
        # Whole builds dropped while under way: (job, level, tile), counted
        # once they end.
        self._finishing = []
        self._queue_since = None  # the focus change the next round queues for
        # The first plan of the start waits for the settle until then
        # (AO_START_PLAN_SETTLE_S); its first queuing round is timed from
        # its plan (start_first_round_ms).
        self._settle_until = None
        self._first_round_from = None
        self._plan_used = 0  # memory the plan's fine textures take
        self.plans = 0
        s_priorities = tuple(s.priorities) + (s.ring_priority,)
        # The start's own download priorities: what withdraw takes back.
        self._own_priorities = (min(s_priorities), max(s_priorities))
        # The idle-gap warm (AO_START_IDLE_WARM, off): called with the
        # prepared textures while no focus is set. Nothing else downloads
        # before the focus.
        self.idle_gap_hook = None
        self.counts = {}

    # -- read threads ------------------------------------------------------

    def note_read(self, row, col, zoom, width_px, level, block_bytes=8):
        """X-Plane wants ``level`` of a texture (any read, Python or native).
        True when the focus moved."""
        return self.note_evidence(row, col, zoom, width_px, level, block_bytes)[1]

    def note_evidence(self, row, col, zoom, width_px, level, block_bytes=8):
        """As :meth:`note_read`: ``(taken, moved)``, see
        :meth:`FocusEstimate.note_evidence`."""
        if not self.accepting:
            return False, False
        try:
            taken, moved = self.estimate.note_evidence(
                row, col, zoom, width_px, level, block_bytes
            )
        except Exception as exc:  # never into the read
            log.debug(f"Start focus note failed: {exc}")
            return False, False
        if moved:
            self._wake.set()
        return taken, moved

    def on_level_read(self, tile, level, built, whole=None, priority=None):
        """A read starting on ``level`` (0 to 2) of a live tile, during the
        start. ``built``: this read's bytes were built when it came;
        ``whole``: the whole level was; ``priority``: its images' download
        priority.

        Counted as finding its level ready, waited (the start's work for it
        had begun) or not started (``start_python_reads_<kind>_l<level>``),
        which is returned (None outside the start). A level not whole has its
        work started now at ``priority`` + 1 (``AO_START_WARM_READS``).

        Only the reads Python answers come here (``Tile.
        _read_dds_bytes_budgeted``), hence the counters' names: those
        answered elsewhere (the native read path, the texture's cache file)
        are not counted.
        """
        if not self.accepting or level is None:
            return None
        level = int(level)
        if not 0 <= level <= FINE_LEVEL:
            return None
        key = getattr(tile, "id", None)
        if key is None:
            return None
        if whole is None:
            whole = built
        adopt = False
        with self._lock:
            if built:
                kind = "ready"
            elif (key, level) in self._started:
                kind = "waited"
            else:
                kind = "unstarted"
            if (
                not whole
                and self.settings.read_levels
                and (key, level) not in self._adopted
            ):
                self._adopted.add((key, level))
                self._adopt.append((tile, level, priority))
                adopt = True
        self._count(f"start_python_reads_{kind}_l{level}")
        if adopt:
            self._count(f"start_python_reads_adopted_l{level}")
            self._wake.set()
        return kind

    # -- the thread --------------------------------------------------------

    def start(self):
        if not self.settings.on:
            return None
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        old = getattr(self, "_old_thread", None)
        if old is not None and old.is_alive() and old is not threading.current_thread():
            old.join(2.0)  # a round stop() did not wait for to the end
        self._old_thread = None
        # A stop event of its own: a thread stop() did not wait for leaves
        # on its own, whatever starts after it.
        self._stop = threading.Event()
        self._exit_end = False
        self._armed_at = self._clock()
        self._thread = threading.Thread(
            target=self._run, args=(self._stop,), name="StartWarm", daemon=True
        )
        self._thread.start()
        return self._thread

    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def stop(self, timeout=2.0):
        """Stop the thread and end the start. A round still under way after
        ``timeout`` ends it itself as it leaves (never two at once)."""
        self._exit_end = True
        self._stop.set()
        self._wake.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                self._old_thread = thread
        if self._round_lock.acquire(timeout=max(0.0, float(timeout))):
            try:
                self._end_on_stop()
            finally:
                self._round_lock.release()

    def _end_on_stop(self):
        """Under the round lock: the end stop() asked for, once."""
        if not self._exit_end:
            return
        self._exit_end = False
        self._end("stopped")
        self._release_ended(force=True)

    def wake(self):
        self._wake.set()

    def _run(self, stop=None):
        stop = self._stop if stop is None else stop
        while not stop.is_set():
            self._wake.clear()
            with self._round_lock:
                try:
                    delay = self.run_once()
                except Exception as exc:
                    log.debug(f"Start warm round failed: {exc}")
                    delay = self.IDLE_S
            self._wake.wait(delay)
        with self._round_lock:
            self._end_on_stop()

    def run_once(self):
        """One round: the start phase, the focus, the plan, the dispatch.
        Returns how long to wait before the next."""
        s = self.settings
        if not s.on:
            return 5.0
        glue = self.glue
        self._release_ended()
        self._count_finishing()
        if not glue.allowed():
            if self.armed:
                self._end("prefetch_off")
            return 1.0
        if not glue.starting():
            if self.armed:
                self._end("start_ended")
            # The next start (a jump, another flight) begins from nothing.
            self._new_start = True
            self.accepting = False
            return 1.0
        if not self.armed:
            self._arm()
        camera = glue.camera()
        if camera is not None:
            error_km = self.estimate.note_position(camera[0], camera[1])
            if error_km is not None:
                log.info(f"Start focus handed over: start_focus_error_km={error_km:.1f}")
                self._count("start_focus_handed_over")
                self._count("start_focus_error_m", int(round(error_km * 1000.0)))
        self._take_adoptions()
        self._idle_event("poll")
        due = self.estimate.due(replan=s.replan)
        if due == "first" and self._settling():
            # The reads' own work (adoptions, above) goes on meanwhile.
            due = None
        if due is not None:
            self._plan(due)
        elif (
            self._prepared_at is None
            or self._clock() - self._prepared_at >= self.PREPARE_EVERY_S
        ):
            if self.estimate.focus is None:
                if s.prepare:
                    self._prepare()
                    self._idle_gap()
            elif self.estimate.planned is not None:
                # Textures whose .ter X-Plane opened since: into the plan.
                added = self._prepare()
                if added:
                    self._extend_plan(added)
        state = self._dispatch()
        if self._queue_since is not None and (state.jobs or state.images or not self._order):
            since, self._queue_since = self._queue_since, None
            now = self._clock()
            ms = max(0.0, (now - since) * 1000.0)
            self._count("start_queue_ms", int(round(ms)))
            self._count("start_queue_samples")
            round_text = ""
            if self._first_round_from is not None:
                # The first plan's own queuing (the settle not counted):
                # 0.84 to 1.31 s in the slow runs of 2026-12-15, 0.23 to 0.31
                # s in the fast ones.
                first_ms = max(0.0, (now - self._first_round_from) * 1000.0)
                self._first_round_from = None
                self._count("start_first_round_ms", int(round(first_ms)))
                round_text = f" ({first_ms:.0f} ms after its plan)"
            log.info(
                f"Start warm queued {state.jobs} level builds and {state.images} "
                f"images {ms:.0f} ms after the focus{round_text}"
            )
        if not self._order or (state.tight and state.items and state.blocked == state.items):
            # Nothing to do, or nothing that can go on before memory frees.
            delay = self.IDLE_S
        else:
            delay = self.TICK_S
        if self._settle_until is not None:
            # Wake for the end of the settle, not a round later.
            left = self._settle_until - self._clock()
            if left <= 0:
                self._settle_until = None
                left = 0.0
            delay = min(delay, max(0.005, left))
        return delay

    def _settling(self):
        """The first plan of the start still waits (``AO_START_PLAN_SETTLE_S``
        after the first focus evidence): True while it does. A real position
        is planned around at once."""
        settle = self.settings.plan_settle_s
        estimate = self.estimate
        set_at = estimate.set_at
        if settle <= 0 or set_at is None or estimate.source == "position":
            self._settle_until = None
            return False
        until = set_at + settle
        if self._clock() >= until:
            self._settle_until = None
            return False
        if self._settle_until is None:
            self._count("start_plan_settles")
        self._settle_until = until
        return True

    def _arm(self):
        """A start begins: the first, or again after a jump."""
        if self._new_start:
            self.estimate.reset()
            log.info("Start warm: a new start (a jump or another flight)")
        self._new_start = False
        self.armed = True
        self.accepting = True
        self._armed_at = self._clock()
        self._settle_until = None

    def _idle_gap(self):
        hook = self.idle_gap_hook
        if not self.settings.idle_warm or hook is None:
            return
        try:
            hook([prep for prep in self._prepared.values() if prep is not None])
        except Exception as exc:
            log.debug(f"Idle-gap warm hook failed: {exc}")

    def _idle_event(self, name, *args):
        """Tell the idle-gap hook (an :class:`IdleGapWarm`) of the start's
        events: ``on_focus(focus)``, ``on_end(reason)``, ``poll()``."""
        if not self.settings.idle_warm:
            return
        handler = getattr(self.idle_gap_hook, name, None)
        if handler is None:
            return
        try:
            handler(*args)
        except Exception as exc:
            log.debug(f"Idle-gap warm {name} failed: {exc}")

    def _count(self, name, n=1):
        if not n:
            return
        with self._count_lock:
            self.counts[name] = self.counts.get(name, 0) + n
        try:
            self._metric(name, n)
        except Exception:
            pass

    # -- the list and the plan ---------------------------------------------

    def _prepare(self):
        """The loaded textures not prepared yet. Returns those added (the
        ones that could be prepared)."""
        self._prepared_at = self._clock()
        try:
            textures = self.glue.textures()
        except Exception as exc:
            log.debug(f"Start warm texture list failed: {exc}")
            return []
        added = []
        tried = 0
        for texture in textures:
            key = tuple(texture[:4])
            if key in self._prepared:
                continue
            try:
                prep = self.glue.prepare(texture)
            except Exception as exc:
                log.debug(f"Start warm could not prepare {key}: {exc}")
                prep = None
            self._prepared[key] = prep
            tried += 1
            if prep is not None:
                added.append(prep)
        self._count("start_prepared_textures", tried)
        return added

    def _plan(self, due):
        started = self._clock()
        self._prepare()
        focus, source, since = self.estimate.mark_planned()
        if focus is None:
            return
        s = self.settings
        fine, ring, over = plan(
            focus,
            self._prepared.values(),
            self.glue.mip_for,
            paging=s.paging,
            ring_m=s.ring_m,
            memory_bytes=s.memory_bytes or None,
        )
        self._plan_used = sum(prep.memory_bytes(level) for level, _d, prep in fine)
        wanted = {}
        for level, distance, prep in fine:
            wanted.setdefault(prep.key, (level, distance, prep))
        for distance, prep in ring:
            wanted.setdefault(prep.key, (RING_LEVEL, distance, prep))
        dropped = 0
        for key, item in list(self._items.items()):
            if item.source != "plan":
                continue
            entry = wanted.get(key)
            if entry is None or entry[0] > item.target:
                # Gone from the plan, or wanted coarser now: made again.
                self._drop(item, "replanned")
                del self._items[key]
                dropped += 1
        added = {0: 0, 1: 0, 2: 0, RING_LEVEL: 0}
        for key, (level, distance, prep) in wanted.items():
            item = self._items.get(key)
            if item is None:
                self._seq += 1
                self._items[key] = _Item(key, prep, level, distance, "plan", self._seq)
                added[level] += 1
                continue
            if item.prep is None:
                item.prep = prep
            item.distance = distance
            if level < item.target:
                item.target = level
                added[level] += 1
                if item.done:
                    item.done = False
                    if not item.held and item.source == "plan":
                        item.tile = None  # let go of: hold it again
        self._resort()
        self.plans += 1
        if due == "first":
            self._count("start_focus_set")
            self._count(f"start_focus_source_{source}")
            at = since if since is not None else started
            at_ms = int(round(max(0.0, at - self._armed_at) * 1000.0))
            self._count("start_focus_at_ms", at_ms)
            texture = self.estimate.first_texture
            origin = {
                "level0": f"X-Plane's first level-0 read (texture {texture})",
                "sharp": "the first sharp reads",
                "position": "the aircraft's position",
            }.get(source, source)
            # From the first evidence to this plan: the settle, and how late
            # the evidence came (AO_START_PLAN_SETTLE_S, AO_START_FOCUS_AT_ONCE).
            first_at = self.estimate.set_at
            settled_ms = 0
            if first_at is not None:
                settled_ms = int(round(max(0.0, started - first_at) * 1000.0))
            self._count("start_plan_settle_ms", settled_ms)
            self._first_round_from = started
            self._idle_event("on_focus", focus)
            log.info(
                f"Start focus at {focus[0]:.4f}, {focus[1]:.4f} from {origin}, "
                f"{at_ms / 1000.0:.1f} s after the start, planned {settled_ms} ms "
                f"after the first evidence: warming the textures around it"
            )
        elif due == "again":
            self._count("start_plans_again")
            log.info(
                f"Start warm planning again around {focus[0]:.4f}, {focus[1]:.4f}: "
                f"its work had stopped while the start went on"
            )
        else:
            self._count("start_focus_moves")
            log.info(
                f"Start focus moved to {focus[0]:.4f}, {focus[1]:.4f} ({source}): "
                f"planning again, {dropped} textures dropped"
            )
        for level, n in added.items():
            name = "start_planned_ring" if level == RING_LEVEL else f"start_planned_l{level}"
            self._count(name, n)
        self._count("start_planned_over_budget", over)
        plan_ms = (self._clock() - started) * 1000.0
        self._count("start_plan_ms", int(round(plan_ms)))
        self._queue_since = since if since is not None else started
        log.info(
            f"Start warm plan {self.plans}: {added[0]} textures at level 0, "
            f"{added[1]} at level 1, {added[2]} at level 2, {added[RING_LEVEL]} "
            f"in the level-3 ring ({len(self._prepared)} loaded, {over} over the "
            f"memory budget), made in {plan_ms:.0f} ms"
        )

    def _resort(self):
        self._order = sorted(
            (item for item in self._items.values() if not item.done),
            key=_Item.sort_key,
        )

    def _extend_plan(self, prepared):
        """Textures prepared since the last plan (X-Plane opened their .ter
        later) join it, around the same focus and within what is left of
        the memory budget: a plan is made again only when the focus moves."""
        focus = self.estimate.planned
        if focus is None:
            return 0
        s = self.settings
        new = [prep for prep in prepared if prep.key not in self._items]
        if not new:
            return 0
        fine, ring, over = plan(
            focus,
            new,
            self.glue.mip_for,
            paging=s.paging,
            ring_m=s.ring_m,
            memory_bytes=s.memory_bytes or None,
            used=self._plan_used,
        )
        added = {0: 0, 1: 0, 2: 0, RING_LEVEL: 0}
        for level, distance, prep in fine:
            if prep.key in self._items:
                continue
            self._seq += 1
            self._items[prep.key] = _Item(prep.key, prep, level, distance, "plan", self._seq)
            self._plan_used += prep.memory_bytes(level)
            added[level] += 1
        for distance, prep in ring:
            if prep.key in self._items:
                continue
            self._seq += 1
            self._items[prep.key] = _Item(
                prep.key, prep, RING_LEVEL, distance, "plan", self._seq
            )
            added[RING_LEVEL] += 1
        for level, n in added.items():
            name = (
                "start_planned_late_ring" if level == RING_LEVEL
                else f"start_planned_late_l{level}"
            )
            self._count(name, n)
        self._count("start_planned_over_budget", over)
        if any(added.values()):
            self._resort()
            log.debug(
                f"Start warm plan {self.plans}: {sum(added.values())} textures "
                f"loaded since joined it ({added})"
            )
        return sum(added.values())

    def _take_adoptions(self):
        with self._lock:
            adopt, self._adopt = self._adopt, []
        if not adopt:
            return
        for tile, level, priority in adopt:
            key = tile.id
            prio = self.settings.priorities[0] if priority is None else int(priority) + 1
            item = self._items.get(key)
            if item is None:
                self._seq += 1
                item = _Item(key, None, level, 0.0, "read", self._seq, tile=tile)
                self._items[key] = item
            else:
                item.source = "read"
                item.done = False
                if item.tile is None or (not item.held and item.tile is not tile):
                    item.tile = tile
                item.target = min(item.target, level)
            item.read_levels.add(level)
            if item.read_priority is None or prio < item.read_priority:
                item.read_priority = prio
            for step in item.steps.values():
                if step.level >= level or (level == 0 and step.level == 0):
                    self._raise(item, step, level)
        self._resort()

    def _raise(self, item, step, read_level=None):
        """X-Plane reads a level (``read_level``) whose work the plan had
        started: the work goes on at the read's priority, off the planned
        caps."""
        tile = item.tile
        prio = self._priority(item, step.level)
        if read_level is None:
            read_level = step.level
        try:
            if step.level == 0 and step.active_job():
                # The same job, more urgent, and the rest of the level asked
                # for at the read-ahead's priority, as a read's own would.
                job = self.glue.start_job(
                    tile, 0, self.READ_BUILD_PRIORITY, prio, self.READ_REST_PRIORITY
                )
                if job is not None and job is not step.job:
                    step.job = job
                    step.owned = getattr(job, "reason", "start") == "start"
                step.rank = None
                self._count("start_jobs_raised_by_read_l0")
            elif step.level >= 1 and step.active_job():
                if read_level >= 1:
                    # A whole build of it, or of a level it is halved from,
                    # under way: X-Plane waits for it, so its build slot
                    # goes as a live build's.
                    self.glue.hurry(step.job)
                    self._count(f"start_builds_hurried_l{step.level}")
            elif step.state == ASKED and step.left > 0:
                self.glue.request(tile, step.level, prio, True)
        except Exception as exc:
            log.debug(f"Start warm could not raise {item.key} mm{step.level}: {exc}")
        with self._lock:
            if step.state == ASKED and step.band != "read":
                self._out[step.band] = max(0, self._out[step.band] - step.left)
                self._out["read"] += step.left
                step.band = "read"
        step.window = 0

    # -- dispatch ------------------------------------------------------------

    def _priority(self, item, level):
        s = self.settings
        if item.source == "read" and item.read_priority is not None:
            return item.read_priority
        if item.ring:
            return s.ring_priority
        return s.priorities[min(level, len(s.priorities) - 1)]

    def _cap(self, band):
        return self.settings.ring_cap if band == "ring" else self.settings.fine_cap

    def _fits(self, state, band, need):
        """Room for ``need`` more images in ``band``: always, with nothing
        of the band outstanding (a level larger than the cap still goes)."""
        if band == "read":
            return True
        room = state.room[band]
        return room >= need or room >= self._cap(band)

    def _build_priorities(self, rank):
        """A planned level-0 build's ``(build, chunk)`` priorities at plan
        ``rank`` (0: the nearest under way)."""
        s = self.settings
        rank = max(0, min(int(rank), s.rank_spread - 1))
        return min(48, self.PLAN_BUILD_PRIORITY + rank), s.priorities[0] + rank

    def _light_build_priority(self):
        """The whole builds of levels 1 and 2: after every planned level 0
        (native build slots: still ahead of the read-ahead's and prefetch)."""
        return min(49, self.PLAN_BUILD_PRIORITY + self.settings.rank_spread)

    def _dispatch(self):
        s = self.settings
        heavy = light = window = 0
        for item in self._order:
            for step in item.steps.values():
                if not step.active_job():
                    continue
                if step.level == 0:
                    if step.owned and item.source == "plan":
                        # Nearest first: once those ahead are done, a build
                        # moves up to their priorities.
                        if step.rank is not None and step.rank > heavy:
                            self._move_up(item, step, heavy)
                        heavy += 1
                        window += step.window
                else:
                    light += 1
        with self._lock:
            out = dict(self._out)
        room = {
            "fine": s.fine_cap - out["fine"] - window,
            "ring": s.ring_cap - out["ring"],
        }
        try:
            tight = bool(self.glue.memory_tight())
        except Exception:
            tight = False
        if tight:
            self._let_go_for_memory()
        state = _Round(heavy, light, room, tight)
        finished = False
        for item in list(self._order):
            if item.done:
                continue
            state.items += 1
            try:
                self._advance_item(item, state)
            except Exception as exc:
                log.debug(f"Start warm step for {item.key} failed: {exc}")
                self._count("start_item_errors")
                self._finish(item)
            finished = finished or item.done
        if finished:
            self._resort()
        return state

    def _move_up(self, item, step, rank):
        build, chunk = self._build_priorities(rank)
        try:
            self.glue.raise_job(step.job, build, chunk)
        except Exception as exc:
            log.debug(f"Start warm could not move {item.key} up: {exc}")
        step.rank = rank
        self._count("start_jobs_moved_up_l0")

    def _let_go_for_memory(self):
        """Memory is tight: the planned textures done and kept for X-Plane's
        reads that X-Plane does not hold open are let go of (evictable)."""
        for item in self._items.values():
            if (
                item.held
                and item.done
                and item.source == "plan"
                and item.tile is not None
                and not self.glue.reading(item.tile)
            ):
                self._release(item)
                if not item.held:
                    self._count("start_holds_let_go_memory_tight")

    def _advance_item(self, item, state):
        s = self.settings
        glue = self.glue
        if item.tile is None:
            if item.prep is None:
                self._finish(item)
                return
            if state.tight and item.source == "plan":
                state.blocked += 1
                if not item.memory_blocked:
                    item.memory_blocked = True
                    self._count("start_items_memory_tight")
                return
            if state.acquire <= 0:
                return
            band = item.band
            first = min(item.target, RING_LEVEL)
            if first == 0 and s.whole_levels and s.live_lane:
                if state.heavy >= s.heavy_jobs:
                    return
                need = min(item.prep.level_images(0), ROW_WINDOW_IMAGES_GUESS)
            else:
                need = item.prep.level_images(first)
            if not self._fits(state, band, need):
                return
            state.acquire -= 1
            # Looked at only when its turn comes (two stat calls).
            if glue.in_file(item.prep, first):
                self._count("start_items_in_file")
                self._finish(item)
                return
            tile, held = glue.acquire(item.prep)
            if tile is None:
                self._count("start_items_no_tile")
                self._finish(item)
                return
            item.tile, item.held = tile, held
        tile = item.tile
        if glue.gone(tile):
            self._count("start_items_closed")
            self._finish(item)
            return
        last = min(int(glue.last_level(tile)), RING_LEVEL + 1)
        levels = item.levels(last)
        for _pass in range(2):
            # Twice when level 0 got done: the coarser levels go at once.
            building = False
            for level in levels:
                step = item.steps.get(level)
                if step is None:
                    step = item.steps[level] = _Step(level)
                if step.state != DONE:
                    self._advance_step(item, step, state, building)
                if level >= 1 and step.active_job():
                    building = True
            chain = item.levels(last)
            if chain == levels:
                break
            levels = chain
        if all(
            item.steps.get(level) is not None and item.steps[level].state == DONE
            for level in levels
        ):
            self._finish(item)

    def _mark_started(self, item, level):
        item.worked = True
        with self._lock:
            self._started.add((item.key, level))

    def _advance_step(self, item, step, state, building):
        s = self.settings
        glue = self.glue
        tile = item.tile
        level = step.level
        read = item.source == "read"
        band = item.band
        live = s.live_lane or read
        # Whole levels: 0 by rows beside the reads; 1 and 2 of a planned
        # texture X-Plane is not reading, from images in memory.
        whole = (
            s.whole_levels
            and live
            and level <= FINE_LEVEL
            and not item.ring
            and (level == 0 or not read)
        )
        prio = self._priority(item, level)
        if step.state == NEW:
            if building and level >= 1:
                # A whole build of a finer level makes this one too (from
                # its images if they are all here, else by halving).
                return
            if level == 0 and whole:
                window = 0
                if not read:
                    if state.heavy >= s.heavy_jobs:
                        return
                    window = glue.window_images(tile)
                    if not self._fits(state, "fine", window):
                        return
                if glue.at_hand(tile, 0):
                    step.state = DONE
                    return
                if read:
                    build, chunk = self.READ_BUILD_PRIORITY, prio
                    rest = self.READ_REST_PRIORITY
                else:
                    # After the planned level-0 builds under way (nearer),
                    # and no rest of the level: its window only, capped.
                    rank = state.heavy
                    build, chunk = self._build_priorities(rank)
                    rest = None
                job = glue.start_job(tile, 0, build, chunk, rest)
                self._mark_started(item, 0)
                if job is None:
                    self._count("start_jobs_unbuildable_l0")
                    step.state = DONE
                    return
                step.job, step.state, step.band = job, BUILD, band
                step.owned = getattr(job, "reason", "start") == "start"
                step.window = window if step.owned and not read else 0
                step.rank = None if read or not step.owned else min(
                    state.heavy, s.rank_spread - 1
                )
                if not read:
                    state.heavy += 1
                    state.room["fine"] -= step.window
                state.jobs += 1
                self._count(
                    "start_jobs_started_l0" if step.owned else "start_jobs_raised_l0"
                )
                return
            if whole and level >= 1 and glue.whole_ready(tile, level) == "derive":
                # Level 0 is here and exact: this level and the coarser
                # ones are halved from it, nothing downloaded.
                if glue.at_hand(tile, level):
                    step.state = DONE
                elif self._start_build(item, step, state) != "wait":
                    self._mark_started(item, level)
                return
            need = glue.level_images(tile, level)
            if not self._fits(state, band, need):
                return
            if glue.at_hand(tile, level):
                step.state = DONE
                return
            result = glue.request(tile, level, prio, live)
            self._mark_started(item, level)
            if result is None:
                step.state = DONE
                return
            pending = list(result[1])
            # Those this asked for (queued or moved up), not those already
            # on their way for others.
            asked = int(result[2]) if len(result) > 2 else len(pending)
            self._watch(step, pending, band)
            if band != "read":
                state.room[band] -= len(pending)
            state.images += len(pending)
            self._count(f"start_images_asked_l{level}", asked)
        if step.state == ASKED:
            if step.poll:
                self._repoll(step)
            if step.left > 0:
                return
            # After a fine read the next small level is consumed whole.
            # Use the existing light job limit and only its own resident
            # images. No extra requests, and no plan on a fresh airborne
            # connection means no speculative work there.
            tail = (
                s.start_rows and self.plans and s.whole_levels and read
                and level == RING_LEVEL and item.read_levels.intersection((1, 2))
                and not state.tight and glue.reading(tile)
            )
            if not (whole or tail) or glue.at_hand(tile, level):
                self._forget(step)
                return
            if building:
                return
            if glue.whole_ready(tile, level) is None:
                # An image did not come: the reads have the fallbacks.
                self._count(f"start_whole_skipped_l{level}")
                self._forget(step)
                return
            self._start_build(item, step, state)
            return
        if step.state == BUILD:
            job = step.job
            if job is not None and not job.done.is_set():
                return
            reason = getattr(job, "end_reason", None) or "finished"
            if reason == "busy":
                # A build of the level (a read's rows) was under way when it
                # began: tried again once that is done.
                self._defer(step)
                with self._lock:
                    step.state = ASKED
                    step.left = 0
                step.pending = ()
                step.job = None
                return
            step.state = DONE
            step.window = 0
            if reason in ("finished", "level_done"):
                self._count(f"start_jobs_finished_l{level}")
                if glue.at_hand(tile, level):
                    # Counted apart: a job can finish with rows left to the
                    # reads (an image missing, or a read built them first).
                    item.note_built(level)
                    self._count(f"start_levels_built_l{level}")
            else:
                self._count(f"start_jobs_ended_{reason}_l{level}")

    def _start_build(self, item, step, state):
        """The whole build of a level above 0: ``"started"``, ``"wait"``
        (no slot, or a read builds rows of it now) or ``"none"``."""
        if state.light >= self.settings.light_jobs:
            return "wait"
        if self.glue.level_busy(item.tile, step.level):
            # A cheap look first; the build itself claims the level only if
            # nothing builds it (begin_full_if_idle, "busy" otherwise).
            self._defer(step)
            return "wait"
        with self._lock:
            if step.state == ASKED:
                self._out[step.band] = max(0, self._out[step.band] - step.left)
                step.left = 0
        job = self.glue.start_job(
            item.tile, step.level,
            self.READ_BUILD_PRIORITY if item.source == "read"
            else self._light_build_priority(),
            self._priority(item, step.level),
            None,
        )
        item.worked = True
        if job is None:
            step.state = DONE
            return "none"
        step.job, step.state = job, BUILD
        step.owned = getattr(job, "reason", "start") == "start"
        state.light += 1
        state.jobs += 1
        self._count(f"start_jobs_started_l{step.level}")
        return "started"

    def _defer(self, step):
        if not step.deferred:
            step.deferred = True
            self._count(f"start_whole_deferred_l{step.level}")

    def _watch(self, step, pending, band):
        step.pending = pending
        step.band = band
        callbacks = all(
            getattr(chunk.ready, "add_callback", None) is not None for chunk in pending
        )
        with self._lock:
            step.state = ASKED
            step.left = len(pending)
            step.poll = not callbacks
            self._out[band] += len(pending)
        if callbacks:
            for chunk in pending:
                chunk.ready.add_callback(lambda _event=None, step=step: self._settled(step))

    def _settled(self, step):
        """An image of ``step`` settled (on the thread that settled it)."""
        with self._lock:
            if step.state != ASKED or step.left <= 0:
                return
            step.left -= 1
            self._out[step.band] = max(0, self._out[step.band] - 1)
            done = step.left == 0
        if done:
            self._wake.set()

    def _repoll(self, step):
        left = sum(1 for chunk in step.pending if not chunk.ready.is_set())
        with self._lock:
            if step.state == ASKED and left < step.left:
                self._out[step.band] = max(0, self._out[step.band] - (step.left - left))
                step.left = left

    def _forget(self, step):
        """The step is done: what it asked for no longer counts."""
        with self._lock:
            if step.state == ASKED and step.left:
                self._out[step.band] = max(0, self._out[step.band] - step.left)
            step.left = 0
            step.state = DONE
        step.pending = ()

    def _finish(self, item):
        """All of an item's levels are done (or it cannot go on). A ring
        texture, and one the start did nothing for, lets go of its tile now;
        the others keep it for X-Plane's reads until the start ends."""
        item.done = True
        for step in item.steps.values():
            if step.state == ASKED:
                self._forget(step)
        if item.held and (item.ring or not item.worked or self.glue.gone(item.tile)):
            self._release(item)

    def _release(self, item):
        """Let go of the item's tile once its jobs have ended."""
        if not item.held or item.tile is None:
            item.held = False
            return
        if any(step.active_job() for step in item.steps.values()):
            self._releases.append(item)
            return
        try:
            self.glue.release(item.tile, item.built)
        except Exception as exc:
            log.debug(f"Start warm release of {item.key} failed: {exc}")
        item.held = False

    def _release_ended(self, force=False):
        if not self._releases:
            return
        waiting, self._releases = self._releases, []
        for item in waiting:
            if not item.held:
                continue
            if force or not any(step.active_job() for step in item.steps.values()):
                try:
                    self.glue.release(item.tile, item.built)
                except Exception as exc:
                    log.debug(f"Start warm release of {item.key} failed: {exc}")
                item.held = False
            else:
                self._releases.append(item)

    def _withdraw(self, item, level, chunks):
        """The images the start asked for ``level`` of ``item`` that still
        wait in the live lane at its priorities go back out (``chunks``
        None: those of a level 0 built by rows)."""
        tile = item.tile
        if tile is None or item.source == "read" or self.glue.gone(tile):
            return  # (X-Plane reads it: its images are wanted)
        low, high = self._own_priorities
        try:
            taken = self.glue.withdraw(tile, level, chunks, low, high)
        except Exception as exc:
            log.debug(f"Start warm could not withdraw {item.key} mm{level}: {exc}")
            return
        self._count(f"start_images_withdrawn_l{level}", taken)

    def _drop(self, item, reason):
        """Stop an item: its own jobs are cancelled (a read's it raised get
        their own priorities and lead back), the images it asked for that
        still wait at its priorities are taken back, its tile let go of once
        the jobs have ended."""
        for step in item.steps.values():
            if step.active_job():
                job = step.job
                if step.owned:
                    try:
                        stopped = job.cancel(reason)
                    except Exception:
                        stopped = None
                    if stopped is False:
                        # A whole build under way finishes: counted then.
                        self._finishing.append((job, step.level, item.tile))
                    else:
                        self._count(f"start_jobs_ended_{reason}_l{step.level}")
                    if step.level == 0:
                        self._withdraw(item, 0, None)
                else:
                    try:
                        if self.glue.give_back(job):
                            self._count(f"start_jobs_given_back_l{step.level}")
                    except Exception as exc:
                        log.debug(f"Start warm could not give {item.key} back: {exc}")
                step.state = DONE
            elif step.state == ASKED:
                if step.left > 0:
                    self._withdraw(item, step.level, step.pending)
                self._forget(step)
            else:
                step.state = DONE
        item.done = True
        self._release(item)

    def _count_finishing(self):
        """Whole builds dropped while under way, once they have ended."""
        if not self._finishing:
            return
        waiting, self._finishing = self._finishing, []
        for job, level, tile in waiting:
            if not job.done.is_set():
                self._finishing.append((job, level, tile))
                continue
            reason = getattr(job, "end_reason", None) or "finished"
            if reason == "finished":
                self._count(f"start_jobs_finished_l{level}")
                try:
                    built = tile is not None and not self.glue.gone(tile) and (
                        self.glue.at_hand(tile, level)
                    )
                except Exception:
                    built = False
                if built:
                    self._count(f"start_levels_built_l{level}")
            else:
                self._count(f"start_jobs_ended_{reason}_l{level}")

    def _end(self, reason):
        """The start is over (or the warm stopped): every item dropped."""
        for item in list(self._items.values()):
            self._drop(item, reason)
        self._items.clear()
        self._order = []
        self._plan_used = 0
        with self._lock:
            self._adopt = []
            self._adopted.clear()
            self._started.clear()
            self._out = {"fine": 0, "ring": 0, "read": 0}
        if reason != "start_ended":
            # The start goes on (prefetch off, the warm stopped): its focus
            # is planned again once the work may run.
            self.estimate.unplan()
        if self.armed and reason != "stopped":
            def by_level(prefix, last=FINE_LEVEL):
                return {
                    level: self.counts.get(f"{prefix}{level}", 0)
                    for level in range(last + 1)
                }
            log.info(
                f"Start warm ended ({reason}): {self.plans} plans, "
                f"{self.counts.get('start_focus_moves', 0)} focus moves, level "
                f"builds started {by_level('start_jobs_started_l')}, finished "
                f"{by_level('start_jobs_finished_l')}, levels built "
                f"{by_level('start_levels_built_l')}, images asked "
                f"{by_level('start_images_asked_l', RING_LEVEL)}, Python reads ready "
                f"{by_level('start_python_reads_ready_l')}, waited "
                f"{by_level('start_python_reads_waited_l')}, not started "
                f"{by_level('start_python_reads_unstarted_l')}"
            )
        if self.armed:
            self._count(f"start_warm_ended_{reason}")
            self._idle_event("on_end", reason)
        self.armed = False
        self._queue_since = None
        self._settle_until = None
        self._first_round_from = None



class _IdleEntry:
    """One texture the idle-gap warm asked for: its hold and images."""

    __slots__ = ("prep", "tile", "held", "pending", "asked", "read",
                 "withdrawn", "distance")

    def __init__(self, prep, tile, held, distance):
        self.prep = prep
        self.tile = tile
        self.held = held
        self.distance = distance
        self.pending = []  # (level, chunk) asked for and not here yet
        self.asked = {}  # level -> images asked for
        self.read = set()  # levels X-Plane read since
        self.withdrawn = 0


class IdleGapWarm:
    """The idle-gap warm: :attr:`StartWarm.idle_gap_hook` (``AO_START_IDLE_WARM``,
    off).

    While X-Plane loads a flight and before its first level-0 read, the
    textures it loaded are known but not where the aircraft is. Once no new
    DSF has opened for ``AO_START_IDLE_WARM_SETTLE_S`` (10 s), this asks for
    level 3 and the last ``AO_START_IDLE_WARM_L2_ROWS`` (3) rows of level 2
    of the loaded textures within ``AO_START_IDLE_WARM_RADIUS_KM`` (87) of
    the loaded DSFs' centre, nearest first, at most
    ``AO_START_IDLE_WARM_IMAGES`` (12,000) images, behind the plan's ring
    (``IDLE_PRIORITY``), ``IDLE_CAP`` outstanding. Those are the far
    textures' first reads in the burst after the first level-0 read: their
    images are on disk by then. Levels the texture's cache file holds are
    not asked for. With AO_START_IDLE_SELECTIVE=1 the tail is only
    requested within the level-2 ring plus a position allowance.
    AO_START_IDLE_HEAD spends that same budget on the first rows instead.
    AO_START_IDLE_BUILD_L3 uses the idle thread to build exact level 3
    before releasing its images. Neither adds requests to the idle pass.
    AO_START_IDLE_WARM_L1_ROWS optionally spends spare image budget on
    the first rows of level 1 inside its ring plus position uncertainty.
    While memory is tight (the glue's ``memory_tight()``) no
    texture is taken (``start_idle_warm_memory_tight``, per round); those
    past the radius are judged again when the centre moves.

    When the first focus is set, the textures farther than
    ``AO_START_IDLE_WARM_KEEP_KM`` (66, the level-3 band) from it are taken
    back (the guess was off there); the others go on. Counters:
    ``start_idle_warm_textures``, ``start_idle_warm_images`` (asked),
    ``start_idle_warm_images_read`` (of texture levels X-Plane then read in
    the start), ``start_idle_warm_images_unread`` (neither read nor taken
    back by the start's end), ``start_idle_warm_images_withdrawn`` and
    ``start_idle_warm_error_m`` (the centre's distance from the first focus).

    The glue (``_StartWarmGlue``) gives ``dsf_centre(since)`` ->
    ``(lat, lon, count, mark)`` or None, ``request_tail(tile, level, rows,
    priority)`` and ``release_images(tile)`` besides the warm's own.
    """

    POLL_EVERY_S = 1.0

    def __init__(self, warm):
        self.warm = warm
        self._lock = threading.Lock()
        self._mark = 0
        self.reset()

    @property
    def glue(self):
        return self.warm.glue

    @property
    def settings(self):
        return self.warm.settings

    def _clock(self):
        return self.warm._clock()

    def _count(self, name, n=1):
        self.warm._count(name, n)

    def reset(self):
        with self._lock:
            self._warmed = {}  # (row, col, zoom) -> _IdleEntry
        self._seen = set()  # queued or taken: never again this start
        self._far = set()  # past the radius from _far_for, judged again
        self._far_for = None  # when the centre moves
        self._queue = []  # (distance, sequence, prep), nearest first
        self._sequence = 0
        self._active = []  # entries with images still to come
        self._outstanding = 0
        self._budget = int(self.settings.idle_images)
        self._dsf_count = None
        self._dsf_changed_at = None
        self._centre = None
        self._started = False
        self._closed = False  # the focus came: nothing more asked for
        self._polled_at = None

    @property
    def active(self):
        return bool(self._warmed)

    # -- the hook ------------------------------------------------------------

    def __call__(self, prepared):
        """Every second or so while no focus is set (StartWarm._idle_gap)."""
        if self._closed:
            return
        centre = self._settled_centre()
        if centre is None:
            return
        if not self._started:
            self._started = True
            log.info(
                f"Idle-gap warm: the loaded DSFs' centre {centre[0]:.4f}, "
                f"{centre[1]:.4f}; level 3 and the "
                f"{'start' if self.settings.idle_head else 'tail'} of level 2 within "
                f"{self.settings.idle_radius_m / 1000.0:.0f} km"
            )
        self._centre = centre
        self._add(prepared, centre)
        self.poll(force=True)
        self._dispatch()

    def _settled_centre(self):
        try:
            found = self.glue.dsf_centre(self._mark)
        except Exception as exc:
            log.debug(f"Idle-gap warm: no DSF centre: {exc}")
            return None
        if not found:
            return None
        lat, lon, count = found[0], found[1], int(found[2])
        now = self._clock()
        if count != self._dsf_count:
            self._dsf_count = count
            self._dsf_changed_at = now
        if now - self._dsf_changed_at < self.settings.idle_settle_s:
            return None
        return float(lat), float(lon)

    def _add(self, prepared, centre):
        radius = self.settings.idle_radius_m
        if centre != self._far_for:
            # The centre moved: what was past the radius may be in reach,
            # and the queue goes by the new distances (what is past the
            # radius now leaves it, and may come back).
            self._far = set()
            self._far_for = centre
            queue = []
            for _distance, sequence, prep in self._queue:
                distance = paging_model.ground_distance_m(
                    centre[0], centre[1], prep.lat, prep.lon
                )
                if distance > radius:
                    self._seen.discard(prep.key)
                    self._far.add(prep.key)
                    continue
                queue.append((distance, sequence, prep))
            self._queue = queue
        for prep in prepared:
            if prep is None or prep.key in self._seen or prep.key in self._far:
                continue
            distance = paging_model.ground_distance_m(centre[0], centre[1], prep.lat, prep.lon)
            if distance > radius:
                self._far.add(prep.key)
                continue
            self._seen.add(prep.key)
            self._sequence += 1
            self._queue.append((distance, self._sequence, prep))
        self._queue.sort(key=lambda entry: (entry[0], entry[1]))

    def _idle_rows(self, prep, distance):
        """Keep level 3 in the whole search area. Only warm the more
        expensive level-2 rows inside their own ring plus position error.
        A later live read or the focused plan can always fetch the rest.
        """
        rows = self.settings.idle_l2_rows
        if rows and self.settings.idle_selective:
            near = max(0.0, distance - IDLE_POSITION_ALLOWANCE_M)
            try:
                if self.glue.mip_for(near, prep.size_m) > FINE_LEVEL:
                    return 0
            except Exception as exc:
                log.debug(f"Idle-gap warm: no paging estimate for {prep.key}: {exc}")
        return rows

    def _idle_head_rows(self, prep, distance, spare):
        """Only spend budget left after the queued level 2 and 3 work."""
        side = max(1, (prep.width // 256) >> 1)
        rows = min(self.settings.idle_l1_rows, side, spare // side)
        if rows > 0:
            near = max(0.0, distance - IDLE_POSITION_ALLOWANCE_M)
            try:
                if self.glue.mip_for(near, prep.size_m) <= 1:
                    return rows
            except Exception as exc:
                log.debug(f"Idle-gap warm: no level 1 estimate for {prep.key}: {exc}")
        return 0

    def _cost(self, prep, rows):
        side2 = max(1, (prep.width // 256) >> 2)
        return prep.level_images(RING_LEVEL) + min(rows, side2) * side2

    def _memory_tight(self):
        try:
            return bool(self.glue.memory_tight())
        except Exception:
            return False

    def _dispatch(self):
        glue = self.glue
        acquired = 0
        if self._queue and self._budget > 0 and self._memory_tight():
            # A hold keeps a tile in memory: none taken while it is tight.
            self._count("start_idle_warm_memory_tight")
            return
        extra = self.settings.idle_head and self.settings.idle_l1_rows
        reserved = sum(
            self._cost(prep, self._idle_rows(prep, distance))
            for distance, _, prep in self._queue
        ) if extra else 0
        while (
            self._queue
            and acquired < IDLE_ACQUIRE_PER_CALL
            and self._outstanding < IDLE_CAP
            and self._budget > 0
        ):
            distance, _seq, prep = self._queue.pop(0)
            rows = self._idle_rows(prep, distance)
            cost = self._cost(prep, rows)
            if extra:
                spare = self._budget - reserved
                reserved -= cost
            if cost > self._budget:
                continue
            try:
                if glue.in_file(prep, FINE_LEVEL):
                    continue  # level 2 and coarser are in its cache file
                want3 = not glue.in_file(prep, RING_LEVEL)
                if not rows and not want3:
                    continue
                tile, held = glue.acquire(prep)
            except Exception as exc:
                log.debug(f"Idle-gap warm could not take {prep.key}: {exc}")
                continue
            if tile is None:
                continue
            acquired += 1
            entry = _IdleEntry(prep, tile, held, distance)
            try:
                base = int(glue.last_level(tile))
                if want3 and RING_LEVEL <= base:
                    self._ask(entry, RING_LEVEL, glue.request(tile, RING_LEVEL, IDLE_PRIORITY, True))
                if rows > 0 and FINE_LEVEL <= base:
                    request = glue.request_head if self.settings.idle_head else glue.request_tail
                    self._ask(entry, FINE_LEVEL, request(tile, FINE_LEVEL, rows, IDLE_PRIORITY))
                    if extra:
                        head = self._idle_head_rows(prep, distance, spare)
                        if head:
                            self._ask(entry, 1, glue.request_head(tile, 1, head, IDLE_PRIORITY))
            except Exception as exc:
                log.debug(f"Idle-gap warm could not ask for {prep.key}: {exc}")
            asked = sum(entry.asked.values())
            if not asked and not entry.pending:
                self._let_go(entry)
                continue
            key = (int(prep.texture[0]), int(prep.texture[1]), int(prep.texture[3]))
            with self._lock:
                self._warmed[key] = entry
            self._budget -= max(asked, len(entry.pending))  # what it may download
            self._count("start_idle_warm_textures")
            self._count("start_idle_warm_images", asked)
            for level, count in entry.asked.items():
                if count:
                    self._count(f"start_idle_warm_images_l{level}", count)
            if entry.pending:
                self._active.append(entry)
                self._outstanding += len(entry.pending)
            else:
                self._images_arrived(entry)

    def _ask(self, entry, level, result):
        if not result:
            return
        pending = list(result[1])
        asked = int(result[2]) if len(result) > 2 else len(pending)
        entry.asked[level] = entry.asked.get(level, 0) + asked
        entry.pending.extend((level, chunk) for chunk in pending)

    def _images_arrived(self, entry):
        """Use the existing hold only while the aircraft position is unknown.

        One synchronous, low-priority job at a time on the idle thread.
        Recheck focus before each texture so new read evidence ends this
        work even in the middle of a batch. Never build on withdrawal.
        """
        try:
            if (not self.settings.idle_build_l3 or not self.settings.whole_levels
                    or self._closed or not entry.held or RING_LEVEL not in entry.asked
                    or self.warm.estimate.focus is not None or self.warm._stop.is_set()
                    or self._memory_tight() or self.glue.reading(entry.tile)):
                return
            if self.glue.build_idle_level(entry.tile, RING_LEVEL):
                self._count("start_idle_built_l3")
            else:
                self._count("start_idle_skipped_l3")
        except Exception as exc:
            self._count("start_idle_build_error")
            log.debug(f"Idle-gap build skipped for {entry.prep.key}: {exc}")
        finally:
            self._let_go(entry)

    def _let_go(self, entry):
        if not entry.held:
            return
        entry.held = False
        try:
            self.glue.release_images(entry.tile)
        except Exception as exc:
            log.debug(f"Idle-gap warm could not let go of {entry.prep.key}: {exc}")

    def poll(self, force=False):
        """Lets go of the textures whose images all came (their tiles may
        leave memory: the images are in the image store). Each warm round
        while the start lasts (StartWarm.run_once), at most once a second."""
        if not self._active:
            return
        now = self._clock()
        if not force and self._polled_at is not None and now - self._polled_at < self.POLL_EVERY_S:
            return
        self._polled_at = now
        still = []
        outstanding = 0
        for entry in self._active:
            entry.pending = [
                (level, chunk) for level, chunk in entry.pending
                if not chunk.ready.is_set() and not getattr(chunk, "permanent_failure", False)
            ]
            if entry.pending:
                still.append(entry)
                outstanding += len(entry.pending)
            else:
                self._images_arrived(entry)
        self._active = still
        self._outstanding = outstanding

    # -- the warm's events ---------------------------------------------------

    def on_focus(self, focus):
        """The first focus is set: nothing more is asked for, and what the
        textures farther than the keep distance from it wait for is taken
        back."""
        if self._closed:
            return
        self._closed = True
        self._queue = []
        centre = self._centre
        if centre is None or not self._warmed:
            return
        error_m = paging_model.ground_distance_m(centre[0], centre[1], focus[0], focus[1])
        self._count("start_idle_warm_error_m", int(round(error_m)))
        keep = self.settings.idle_keep_m
        withdrawn = 0
        far = 0
        with self._lock:
            entries = list(self._warmed.values())
        for entry in entries:
            distance = paging_model.ground_distance_m(
                focus[0], focus[1], entry.prep.lat, entry.prep.lon
            )
            if distance <= keep:
                continue
            far += 1
            withdrawn += self._withdraw(entry)
        self._active = [entry for entry in self._active if entry.pending]
        log.info(
            f"Idle-gap warm: the focus is {error_m / 1000.0:.1f} km from the DSFs' "
            f"centre; {far} of {len(entries)} textures past "
            f"{keep / 1000.0:.0f} km, {withdrawn} images taken back"
        )

    def _withdraw(self, entry):
        taken = 0
        by_level = {}
        for level, chunk in entry.pending:
            if not chunk.ready.is_set():
                by_level.setdefault(level, []).append(chunk)
        for level, chunks in by_level.items():
            try:
                taken += int(self.glue.withdraw(
                    entry.tile, level, chunks, IDLE_PRIORITY, IDLE_PRIORITY
                ) or 0)
            except Exception as exc:
                log.debug(f"Idle-gap warm could not withdraw {entry.prep.key}: {exc}")
        entry.pending = []
        entry.withdrawn += taken
        self._let_go(entry)
        if taken:
            self._count("start_idle_warm_images_withdrawn", taken)
        return taken

    def note_read(self, row, col, zoom, mip):
        """X-Plane wants level ``mip`` of a texture: the images asked for its
        warmed levels count as read once for a read at that level or finer."""
        if not self._warmed or mip is None:
            return
        try:
            key = (int(row), int(col), int(zoom))
            mip = int(mip)
        except (TypeError, ValueError):
            return
        read = 0
        with self._lock:
            entry = self._warmed.get(key)
            if entry is None:
                return
            for level, asked in entry.asked.items():
                if mip <= level and level not in entry.read:
                    entry.read.add(level)
                    read += asked
        if read:
            self._count("start_idle_warm_images_read", read)

    def on_end(self, reason):
        """The start ended (or the warm stopped): what still waits is taken
        back, the holds let go, the images never read counted."""
        self._closed = True
        self.poll(force=True)
        with self._lock:
            entries = list(self._warmed.values())
        withdrawn = 0
        for entry in entries:
            if entry.pending:
                withdrawn += self._withdraw(entry)
            else:
                self._let_go(entry)
        unread = 0
        read = 0
        asked = 0
        with self._lock:
            for entry in entries:
                total = sum(entry.asked.values())
                seen = sum(
                    images for level, images in entry.asked.items() if level in entry.read
                )
                asked += total
                read += seen
                unread += max(0, total - entry.withdrawn - seen)
        if unread:
            self._count("start_idle_warm_images_unread", unread)
        if entries:
            log.info(
                f"Idle-gap warm ended ({reason}): {len(entries)} textures, {asked} "
                f"images asked, {read} read, {unread} unread, {withdrawn} taken back"
            )
        mark = self._mark
        try:
            found = self.glue.dsf_centre(None)
            if found and len(found) > 3:
                mark = found[3]  # the next start counts the DSFs opened after now
        except Exception:
            pass
        self.reset()
        self._mark = mark
