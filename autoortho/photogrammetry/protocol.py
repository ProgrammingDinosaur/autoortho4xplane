"""Wire format shared with plugin/wire.h. All lengths are in bytes, little endian."""
from dataclasses import dataclass
import math
import os
from pathlib import Path
import struct
import tempfile
import zlib


VERSION = 1
MAX_ROWS = 4096
MAX_BYTES = 512 << 10
HOLD, SHOW, CLEAR = range(3)
ACTIVE, PENDING, FAILED = (1, 2, 3)
# Fixed-size datagrams. No filenames, user configuration or JSON on the flight loop.
ENDPOINT = struct.Struct("<4s16sHI")
HEADER = struct.Struct("<4s16sQIIII")
ROW = struct.Struct("<Q16sddfIIII")
STATE = struct.Struct("<Q16sI")
VIEW = struct.Struct("<4s16sQII4d6f2d4f8IQQQ10I")
GRANT = struct.Struct("<4s16sQIQIIII")
PROBE = struct.Struct("<4s16sQI4d")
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
    geometry: int
    triangles: int

    @property
    def weight(self):
        # Account for both the upload and geometry expansion.
        return self.texture + max(self.geometry, self.triangles * 72)

    def pack(self):
        if (not 0 <= self.key <= 0xffffffff or len(self.asset) != 16 or not any(self.asset)
                or not valid_position(self.lat, self.lon, self.altitude)
                or self.level not in (16, 18) or not 0 < self.texture <= 4 << 20
                or not 0 < self.geometry <= 48 << 20 or not 0 < self.triangles <= 240_000):
            raise ValueError("Bad catalog row")
        return ROW.pack(self.key, self.asset, self.lat, self.lon, self.altitude, self.level,
                        self.texture, self.geometry, self.triangles)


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

    @property
    def moving(self):
        return bool(self.flags & 1) and not self.flags & 6

    @property
    def approach(self):
        return bool(self.flags & 8) and 0 <= self.aircraft_agl < 150 and self.speed > 30

    @classmethod
    def read(cls, data, token):
        magic, session, *values = VIEW.unpack(data)
        if magic != b"APV1" or token != session or not all(map(math.isfinite, values)):
            raise ValueError("Foreign or malformed camera sample")
        view = cls(*values)
        if (not view.seq or not view.epoch or not valid_position(view.lat, view.lon, view.altitude)
                or not 1 <= view.fov <= 179 or not 0 <= view.frame_ms < 1e6
                or view.pending > 4 or view.active > MAX_ROWS or view.covered > view.frames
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


def catalog(token, seq, epoch, mode, rows):
    if (len(token) != 16 or not seq or not epoch or len(rows) > MAX_ROWS
            or mode not in (SHOW, HOLD, CLEAR) or bool(rows) != (mode == SHOW)
            or len({row.key for row in rows}) != len(rows)):
        raise ValueError("Invalid catalog")
    payload = b"".join(row.pack() for row in rows)
    return HEADER.pack(b"APC1", token, seq, epoch, mode, len(rows), zlib.crc32(payload)) + payload


@dataclass(slots=True)
class State:
    applied: int
    epoch: int
    revision: int
    active: dict
    pending: dict
    failed: dict

    @property
    def pinned(self):
        return set(self.active.values()) | set(self.pending.values())

    @classmethod
    def read(cls, path, token):
        with path.open("rb") as f:
            data = f.read(MAX_BYTES + 1)
        magic, session, seq, epoch, revision, count, crc = HEADER.unpack_from(data)
        body = memoryview(data)[HEADER.size:]
        if (magic != b"APS1" or token != session or count > MAX_ROWS + 8 or not revision
                or len(body) != count * STATE.size or zlib.crc32(body) != crc):
            raise ValueError("Invalid plugin state")
        tables = {ACTIVE: {}, PENDING: {}, FAILED: {}}
        for key, asset, status in STATE.iter_unpack(body):
            if status not in tables or key in tables[status]:
                raise ValueError("Invalid plugin reference")
            tables[status][key] = asset
        return cls(seq, epoch, revision, *tables.values())
