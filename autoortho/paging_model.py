"""Which mipmap X-Plane wants of a tile at a given distance.

X-Plane does not document its texture paging. This is a model with one
constant, ``k`` (measured in flight by OrthoStreamXP; see its
``PagingModel.cs``):

* ``x`` is the distance over the ground from the aircraft to the tile's near
  edge, counted in pixels of a 4096 px texture of the tile's size:
  ``x = edge_distance_m * 4096 / size_m``.
* X-Plane wants mipmap ``n`` while ``x < 2^n * k``: full detail out to ``k``,
  half size out to ``2k``, quarter size out to ``4k``, and so on. These
  distances are the level's *ring* around the texture.

The read traces of 2026-12-01 to 2026-12-06 settled two points (prediction
plan, F7 and "P0 status"). The rings double when measured over the ground,
not through the air. And X-Plane counts levels from the top of the file: an
8192 px texture's level 0 has the ring of a 4096 px one's, so the file's own
width does not enter.

OrthoStreamXP measured k at about 7500-8200 with a 3840 px screen at 62
degrees field of view; here it was 3,665 to 3,700 with a 2560 px window. The
model starts from what an earlier flight measured with the same window and
field of view (:class:`RingStore`), else from a guess (window width / (2
tan(FOV/2)), times 1.8), and refines it from the levels X-Plane reads.

:func:`mip_for_k` and :func:`fit` count in the file's own pixels as this
model did before; the cost estimate (target_cost.py) and the scorecard
still use them.
"""

import json
import logging
import math
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger(__name__)

DEFAULT_K = 8000.0
# The ring constant without a measurement, a window or a field of view.
DEFAULT_RING_K = 4000.0
# X-Plane counts levels as if every texture were this wide.
REFERENCE_PX = 4096
# The coarsest level: read when an area loads, at any distance (no ring).
BASE_LEVEL = 4
SCREEN_GUESS_FACTOR = 2.5
# That factor came from :func:`fit`, which lands about sqrt(2) above the rings.
RING_GUESS_SHARE = 1.0 / math.sqrt(2.0)
MIN_K, MAX_K = 1000.0, 40000.0
EARTH_CIRCUMFERENCE_M = 40075016.686
EARTH_RADIUS_M = 6371000.0
# Below this ground speed (about 20 kt: taxiing) the path is not predicted.
MOVING_SPEED_MPS = 10.0
# First asks on a ring before a measured k replaces the guess, the share of
# them that must lie within RING_SPREAD of it, and how many are kept.
MIN_RING_SAMPLES = 60
MIN_RING_AGREEMENT = 0.6
RING_SPREAD = 1.2
_MAX_RING_SAMPLES = 2000
_MAX_ASKED = 20000
RINGS_PATH = os.path.join(os.path.expanduser("~"), ".autoortho-data", "paging_rings.json")
# A saved measurement is replaced when k moved this much, at most this often.
SAVE_CHANGE = 0.02
SAVE_EVERY_S = 60.0


@dataclass(frozen=True)
class PagingFit:
    k: float
    low: float
    high: float
    agreement: float
    samples: int


def load_level(max_mipmap):
    """The level X-Plane's load read of a texture needs.

    ``max_mipmap`` counts the texture's levels above 256 px: 5 for 8192 px,
    4 for 4096, 3 for 2048. Windows reads the file's last 16 pages along with
    X-Plane's load read (read_pattern.py, R20), and they lie in the 512 px
    level: 4 for 8192 px, 3 for 4096, 2 for 2048. Never coarser than
    :data:`BASE_LEVEL`, never level 0.
    """
    return max(1, min(BASE_LEVEL, int(max_mipmap) - 1))


def load_level_for_width(width_px, block_bytes=8):
    """:func:`load_level` of a square texture ``width_px`` pixels wide.

    By the width, not ``Tile.max_mipmap``: that is 4 for every texture of
    4096 px or less, which would give level 3 to a 2048 px texture whose
    last 16 pages lie in level 2. ``block_bytes``: 8 for BC1, 16 for BC3,
    whose levels are twice the bytes, so its last 16 pages lie one level
    coarser (the 256 px level).
    """
    levels = max(0, int(width_px).bit_length() - 9)
    return load_level(levels + (1 if int(block_bytes) >= 16 else 0))


def guess_k(screen_width_px, fov_deg):
    return SCREEN_GUESS_FACTOR * screen_width_px / (
        2 * math.tan(math.radians(fov_deg) / 2)
    )


def edge_pixels(centre_distance_m, size_m, full_px):
    """Distance to the tile's near edge in the tile's own ground pixels."""
    return max(0.0, centre_distance_m - size_m / 2) * full_px / size_m


def mip_for_k(k, centre_distance_m, size_m, full_px):
    x = edge_pixels(centre_distance_m, size_m, full_px) / k
    return 0 if x < 1 else int(math.floor(math.log2(x))) + 1


def fit(samples, minimum=20):
    """The k agreeing with the most ``(x, mip)`` samples, or None.

    A read of level n at x means 2^(n-1) k <= x < 2^n k (level 0 has no lower
    end), so x / 2^n < k <= x / 2^(n-1). Sweeping k upwards, passing a lower
    bound fixes one disagreement and passing an upper bound adds one.
    """
    if len(samples) < minimum:
        return None
    bounds = []
    for x, mip in samples:
        bounds.append((x / 2 ** mip, -1))
        if mip >= 1:
            bounds.append((x / 2 ** (mip - 1), +1))
    bounds.sort()
    disagree = len(samples)
    best = None
    low = high = 0.0
    for i, (value, change) in enumerate(bounds):
        disagree += change
        nxt = bounds[i + 1][0] if i + 1 < len(bounds) else math.inf
        if (best is None or disagree < best) and nxt > value:
            best, low, high = disagree, value, nxt
    if best is None:
        return None
    k = low * 1.25 if math.isinf(high) else math.sqrt(low * high)
    return PagingFit(k, low, high, 1 - best / len(samples), len(samples))


# ------------------------------------------------------------------ rings


def ring_edge_m(k, size_m, level):
    """Ground distance to the near edge inside which ``level`` is read."""
    return 2 ** level * k * size_m / REFERENCE_PX


def ring_m(k, size_m, level):
    """The same, to the texture's centre."""
    return size_m / 2 + ring_edge_m(k, size_m, level)


def fit_rings(values, minimum=MIN_RING_SAMPLES):
    """k from first asks, or None.

    X-Plane asks for a level once, as the aircraft crosses its ring, so each
    ask sits on the ring and ``x / 2^level`` is k itself. (:func:`fit` takes
    a sample as anywhere inside its level and lands about sqrt(2) above k on
    such asks.) The median is k; the rest say how far to trust it.
    """
    if len(values) < minimum:
        return None
    ordered = sorted(values)
    k = ordered[len(ordered) // 2]
    if k <= 0:
        return None
    low, high = k / RING_SPREAD, k * RING_SPREAD
    inside = sum(1 for value in ordered if low <= value <= high)
    return PagingFit(k, low, high, inside / len(ordered), len(ordered))


def screen_key(screen_width_px, fov_deg):
    """The key of a screen in the :class:`RingStore`, or None.

    The rings scale with both; a degree or two of field of view is nothing.
    """
    try:
        width, fov = float(screen_width_px or 0), float(fov_deg or 0)
    except (TypeError, ValueError):
        return None
    if width < 100 or not 5 < fov < 170:
        return None
    return f"{int(round(width))}px-{int(round(fov))}deg"


class RingStore:
    """The measured k per window width and field of view, kept on disk."""

    def __init__(self, path=None):
        self.path = path or RINGS_PATH

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, key):
        try:
            k = float(self._load()[key]["k"])
        except (KeyError, TypeError, ValueError):
            return None
        return k if MIN_K <= k <= MAX_K else None

    def put(self, key, found):
        data = self._load()
        data[key] = {
            "k": round(found.k, 1),
            "samples": found.samples,
            "agreement": round(found.agreement, 3),
            "saved": time.time(),
        }
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            # One temporary file per process: the mount workers share the store.
            tmp = f"{self.path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.debug("Could not save the measured rings: %s", exc)


class PagingModel:
    """The ring constant k: set by the user, else measured now, else measured
    in an earlier flight with this screen, else guessed from the screen."""

    def __init__(self, k: Optional[float] = None, store: Optional[RingStore] = None,
                 clock=time.monotonic):
        self._lock = threading.Lock()
        self._clock = clock
        self.fixed = bool(k)
        self._k = float(k) if k else DEFAULT_RING_K
        self._store = store
        self._screen = None
        self._asked = OrderedDict()  # (texture, level) asked for already
        self._values = []            # x / 2^level of the first asks
        self._fitted: Optional[PagingFit] = None
        self._saved_k = None
        self._saved_at = -math.inf

    @property
    def k(self):
        return self._k

    def use_screen(self, screen_width_px, fov_deg):
        """X-Plane's window and field of view: the saved or guessed k, unless
        k was set by the user or measured with this screen."""
        if self.fixed:
            return
        key = screen_key(screen_width_px, fov_deg)
        if key is None or key == self._screen:
            return
        saved = self._store.get(key) if self._store is not None else None
        with self._lock:
            # What was measured with another screen says nothing about this
            # one; before the first screen was known it was this one.
            if self._screen is not None:
                self._values = []
                self._asked.clear()
                self._fitted = None
            self._screen = key
            self._saved_k = saved
            if self._fitted is None:
                guess = guess_k(screen_width_px, fov_deg) * RING_GUESS_SHARE
                self._k = min(MAX_K, max(MIN_K, saved or round(guess)))

    def mip_for(self, ground_distance_m, size_m):
        """The level X-Plane wants of a texture whose centre is this far away."""
        return mip_for_k(self._k, ground_distance_m, size_m, REFERENCE_PX)

    def note_read(self, texture, mip, ground_distance_m, size_m):
        """X-Plane asked for ``mip`` of ``texture`` at this distance, in
        flight: the first ask of each level is evidence for k."""
        mip = int(mip)
        if self.fixed or ground_distance_m is None or size_m <= 0:
            return
        if not 0 <= mip < BASE_LEVEL:
            return  # read when an area loads, at any distance
        x = edge_pixels(ground_distance_m, size_m, REFERENCE_PX)
        with self._lock:
            key = (texture, mip)
            if key in self._asked:
                return
            self._asked[key] = True
            while len(self._asked) > _MAX_ASKED:
                self._asked.popitem(last=False)
            if x <= 0:
                return  # over the texture: inside every ring
            self._values.append(x / 2 ** mip)
            if len(self._values) > _MAX_RING_SAMPLES:
                del self._values[: _MAX_RING_SAMPLES // 4]
            if len(self._values) < MIN_RING_SAMPLES or len(self._values) % 20:
                return
            found = fit_rings(self._values)
            if found is None or found.agreement < MIN_RING_AGREEMENT:
                return
            self._fitted = found
            self._k = min(MAX_K, max(MIN_K, found.k))
            if not self._worth_saving_locked(found):
                return
            self._saved_k, self._saved_at = found.k, self._clock()
            screen = self._screen
        self._store.put(screen, found)

    def _worth_saving_locked(self, found):
        if self._store is None or self._screen is None:
            return False
        if self._clock() - self._saved_at < SAVE_EVERY_S:
            return False
        return self._saved_k is None or (
            abs(found.k - self._saved_k) > SAVE_CHANGE * self._saved_k
        )

    @property
    def fitted(self):
        return self._fitted


# ---------------------------------------------------------------- geometry


def tile_centre(row, col, zoom, span_tiles=16):
    """Centre (lat, lon) of a texture whose top-left slippy tile is col,row."""
    x = col + span_tiles / 2
    y = row + span_tiles / 2
    n = 2.0 ** zoom
    lon = x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    return lat, lon


def tile_size_m(lat, zoom, span_tiles=16):
    """Ground width of a texture of ``span_tiles`` tiles at ``zoom``."""
    return span_tiles * EARTH_CIRCUMFERENCE_M * math.cos(math.radians(lat)) / 2 ** zoom


def ground_distance_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return EARTH_RADIUS_M * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))


def bearing_deg(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def camera_distance_m(cam_lat, cam_lon, height_agl_m, lat, lon):
    """Straight-line distance from the camera to a point on the ground."""
    ground = ground_distance_m(cam_lat, cam_lon, lat, lon)
    return math.hypot(ground, max(0.0, height_agl_m or 0.0))


def soon_distance_m(distance_m, cam_lat, cam_lon, lat, lon, track_deg, speed_mps, lead_s):
    """The distance ``lead_s`` seconds from now, if the aircraft keeps its track."""
    if speed_mps is None or speed_mps < MOVING_SPEED_MPS or track_deg is None:
        return distance_m
    to_tile = bearing_deg(cam_lat, cam_lon, lat, lon)
    closing = speed_mps * math.cos(math.radians(to_tile - track_deg))
    return max(0.0, distance_m - max(0.0, closing) * lead_s)
