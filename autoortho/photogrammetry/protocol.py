"""Wire format shared with plugin/wire.h. All lengths are in bytes, little endian."""
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import struct
import tempfile
from typing import ClassVar
import zlib

from .geo import FINE_LEVEL, TOP_LEVEL


VERSION = 2
ENDPOINT_MAGIC = f"APE{VERSION}".encode("ascii")
CATALOG_MAGIC = f"APC{VERSION}".encode("ascii")
MAX_ROWS = 4096
MAX_ACTIVE = 3500  # Models that the plugin shows at once.
MAX_BYTES = 512 << 10
HOLD, SHOW, CLEAR = range(3)
ACTIVE, PENDING, FAILED, WAITING, WARMING = (1, 2, 3, 4, 5)
# Fixed-size datagrams. No filenames, user configuration or JSON on the flight loop.
ENDPOINT = struct.Struct("<4s16sHI")
HEADER = struct.Struct("<4s16sQIIII")
ROW = struct.Struct("<Q16sddfIIII2f")
STATE = struct.Struct("<Q16sI")
VIEW = struct.Struct("<4s16sQII4d6f2d4f8IQQQ12I")
# An airport visit survives scenery and camera epochs. Only a new aircraft
# placement opens another refresh window.
NO_VISIT, SETTLING, PARKED, DEPARTED, REFRESHED = range(5)
REFRESH = struct.Struct("<4s16sQIII2d")
REPLACEMENT = struct.Struct("<Q16s")
MAX_REPLACEMENTS = 48
GRANT = struct.Struct("<4s16sQIQIIII")
MAX_LOADS, MAX_GRANT = 8, 16 << 20
MAX_REFERENCES = MAX_ROWS + MAX_LOADS  # Snapshot in plugin/wire.h
MAX_GRIDS = 12
PROBE = struct.Struct("<4s16sII" + "Q4d"*MAX_GRIDS)
GRID = 15
HEIGHTS = struct.Struct("<4s16sQI225s225f")


@dataclass(slots=True, frozen=True)
class Row:
    key: int
    asset: bytes
    lat: float
    lon: float
    altitude: float
    level: int
    texture: int
    geometry: int  # Bytes on the graphics card, see drawn(). The text file is twice as large.
    triangles: int
    # Lowest and highest point over the origin in metres. The plugin needs them for shadows. Both 0 when unknown.
    low: float = field(default=0., compare=False)
    high: float = field(default=0., compare=False)
    town_faces: int = field(default=0, compare=False)  # Scheduling hint in the manifest only.
    quarters: int = field(default=15, compare=False)  # Those with geometry, one bit each. In the manifest only.
    MOST: ClassVar = 4 << 20, 48 << 20, 240_000  # Texture and geometry in bytes, triangles

    @property
    def weight(self):
        return self.texture + self.geometry

    def _sharp(self, tag, depth):
        return self.level in ((17+depth, 18+depth) if depth else (16-tag,) if tag else (16, 18))

    def pack(self):
        tag = self.key >> 32
        depth = tag >> 8
        if (tag >= 256 and (depth > FINE_LEVEL-16 or tag & 255 >= 1 << 2*depth) or 16-TOP_LEVEL < tag < 256 or len(self.asset) != 16 or not any(self.asset)
                or not valid_position(self.lat, self.lon, self.altitude)
                or not self._sharp(tag, depth) or not -20000. < self.low <= self.high < 20000.
                or not all(0 < n <= most for n, most in zip((self.texture, self.geometry, self.triangles), self.MOST))):
            raise ValueError("Bad catalog row")
        return ROW.pack(self.key, self.asset, self.lat, self.lon, self.altitude, self.level,
                        self.texture, self.geometry, self.triangles, self.low, self.high)


@dataclass(slots=True, frozen=True)
class WholeRow(Row):
    """Several neighbours in one model, see join.py. Only for the plugin, never for saved scenery."""
    MOST: ClassVar = 14 << 20, 48 << 20, 400_000

    def _sharp(self, tag, depth):
        return (17+depth if depth else 16-tag) <= self.level <= FINE_LEVEL+2


def valid_position(lat, lon, alt):
    return -90 <= lat <= 90 and -180 <= lon <= 180 and -2000 < alt < 100000


@dataclass(slots=True, frozen=True)
class View:
    seq: int
    epoch: int
    flags: int
    lat: float
    lon: float
    altitude: float
    sim_time: float
    agl: float
    heading: float
    pitch: float
    roll: float
    fov: float
    frame_ms: float
    aircraft_lat: float
    aircraft_lon: float
    aircraft_agl: float
    speed: float
    track: float
    aircraft_alt: float
    width: int
    height: int
    active: int
    pending: int
    failures: int
    used_mb: int
    over_50: int
    over_100: int
    applied: int
    snapshot: int
    elapsed_us: int = 0
    frames: int = 0
    covered: int = 0
    frame_p95_ms: int = 0
    frame_p99_ms: int = 0
    frame_max_ms: int = 0
    loop_p95_us: int = 0
    loop_p99_us: int = 0
    placements: int = 0
    last_load_ms: int = 0
    pending_ms: int = 0
    airport: int = 0
    parking: int = NO_VISIT

    @property
    def moving(self):
        """A camera to work for. A pause or a replay is the best time to catch up."""
        return bool(self.flags & 1)

    @classmethod
    def read(cls, data, token):
        magic, session, *values = VIEW.unpack(data)
        if magic != b"APV1" or token != session or not all(map(math.isfinite, values)):
            raise ValueError("Foreign or malformed camera sample")
        view = cls(*values)
        if (not view.seq or not view.epoch or not valid_position(view.lat, view.lon, view.altitude)
                or not 1 <= view.fov <= 179 or not 0 <= view.frame_ms < 1e6
                or (view.flags & 8 and not valid_position(view.aircraft_lat, view.aircraft_lon, view.aircraft_alt))
                or view.parking > REFRESHED or bool(view.airport) != bool(view.parking)
                or view.pending > MAX_LOADS or view.active > MAX_ROWS or view.covered > view.frames
                or view.frame_p95_ms > view.frame_p99_ms or view.loop_p95_us > view.loop_p99_us):
            raise ValueError("Bad camera fields")
        return view


def atomic(path, data, durable=False):
    """Only replace complete siblings. On Windows a reader can briefly deny a swap."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=".aop-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            if durable:
                out.flush()
                os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def refresh(token, view, at, replacements):
    """One view, one actual airport and the exact models required for this refresh."""
    if (view.parking != PARKED or not view.airport or not view.moving or not view.flags & 8
            or not 0 < len(replacements) <= MAX_REPLACEMENTS
            or not valid_position(*at, 0) or any(len(asset) != 16 for asset in replacements.values())):
        raise ValueError("Invalid airport refresh")
    return (REFRESH.pack(b"APR1", token, view.seq, view.epoch, view.airport, len(replacements), *at)
            + b"".join(REPLACEMENT.pack(key, asset) for key, asset in replacements.items()))


def probes(token, epoch, areas):
    """Terrain grids still wanted, most useful first: (id, lat, lon, dlat, dlon)."""
    if not 0 < len(areas) <= MAX_GRIDS:
        raise ValueError("Invalid terrain request")
    values = [x for area in areas for x in area] + [0]*5*(MAX_GRIDS-len(areas))
    return PROBE.pack(b"APQ2", token, epoch, len(areas), *values)


def catalog(token, seq, epoch, mode, rows):
    if (len(token) != 16 or not seq or not epoch or len(rows) > MAX_ROWS
            or mode not in (SHOW, HOLD, CLEAR) or bool(rows) != (mode == SHOW)
            or len({row.key for row in rows}) != len(rows)):
        raise ValueError("Invalid catalog")
    payload = b"".join(row.pack() for row in rows)
    return HEADER.pack(CATALOG_MAGIC, token, seq, epoch, mode, len(rows), zlib.crc32(payload)) + payload


@dataclass(slots=True)
class State:
    applied: int
    epoch: int
    revision: int
    active: dict
    pending: dict
    failed: dict
    waiting: frozenset = frozenset()
    warming: dict = field(default_factory=dict)  # Loaded successors, not shown yet.

    def displayed(self, key, asset):
        return key not in self.waiting and self.active.get(key) == asset

    @property
    def pinned(self):
        return set(self.active.values()) | set(self.pending.values()) | set(self.warming.values())

    @classmethod
    def read(cls, path, token):
        with path.open("rb") as f:
            data = f.read(MAX_BYTES + 1)
        magic, session, seq, epoch, revision, count, crc = HEADER.unpack_from(data)
        body = memoryview(data)[HEADER.size:]
        if (magic != b"APS1" or token != session or count > MAX_REFERENCES or not revision
                or len(body) != count * STATE.size or zlib.crc32(body) != crc):
            raise ValueError("Invalid plugin state")
        tables = {ACTIVE: {}, PENDING: {}, FAILED: {}, WARMING: {}}
        waiting = set()
        for key, asset, status in STATE.iter_unpack(body):
            if status == WAITING:
                # A replacement held until its siblings arrive counts towards
                # ownership and load limits but cannot justify an exclusion.
                waiting.add(key)
                status = ACTIVE
            if status not in tables or key in tables[status]:
                raise ValueError("Invalid plugin reference")
            tables[status][key] = asset
        warming = tables.pop(WARMING)
        return cls(seq, epoch, revision, *tables.values(), frozenset(waiting), warming)
