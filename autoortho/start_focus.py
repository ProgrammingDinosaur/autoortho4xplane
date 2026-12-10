"""Warm the textures around the start airport before X-Plane sends a position.

On the loading screen X-Plane reads the load level of every texture it loads,
then the near and middle levels of the textures around the aircraft. It sends
no position until the flight starts, so those reads waited for their images:
154 s on ref1 (orthostreamxp-gap-plan.md, "Waits on the loading screen").
OrthoStreamXP infers the aircraft from the first full-detail read and warms
the textures nearby.

So, before the first real position, a read of level 1 or finer that reaches
past X-Plane's first 64 KB read places the focus at that texture's centre:
the median of the first three such textures. One pass then warms the loaded
textures (those whose ``.ter`` X-Plane opened) around it, coarse levels first
and nearest first within each: level 3 within 100 km, 2 within 50 km, 1
within 25 km, 0 within 8 km. The first real position ends it, and how far the
focus was from it is logged as ``start_focus_error_km``.

Internal switch, on by default: ``AO_START_FOCUS=0`` turns it off.
"""

import logging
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
