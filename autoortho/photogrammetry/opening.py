"""Where the next flight will start, before X-Plane shows a camera.

X-Plane saves the flight that it is about to start, some seconds before it
opens the first scenery file. This and the loading screen are the best time
to fetch the 3D packets around the aircraft: nobody waits for anything else.
It is only a hint. A wrong one costs a download and never changes a model.
"""
import json
import math

from . import install
from .install import SetupError, plain


MAX_FILE = 256*1024
EVERY = 1.  # Seconds between two looks at the file.


def _position(lat, lon):
    if (all(type(n) in (int, float) and math.isfinite(n) for n in (lat, lon))
            and abs(lat) < 75 and abs(lon) < 179.8 and (lat or lon)):
        return float(lat), float(lon)
    raise ValueError("No usable position")


def read(text):
    """Position and named place of the saved flight, or None."""
    rows = {}
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key in ("_time", "_last_start"):
            rows[key] = value
    try:
        time_ = json.loads(rows["_time"])["local_time"]
        at = _position(time_["latitude"], time_["longitude"])
    except (KeyError, TypeError, ValueError, RecursionError):
        return None
    place = {}
    try:
        start = json.loads(rows["_last_start"])
        kind, = start
        details = start[kind]
        if "latitude" in details:
            return _position(details["latitude"], details["longitude"]), {}
        # An approach begins miles before the runway. Its airport is enough.
        if not any("distance" in key for key in details):
            place = {key: details[name] for key, name in
                     (("airport", "airport_id"), ("runway", "runway"), ("ramp", "ramp"))
                     if isinstance(details.get(name), str) and len(details[name]) <= 80}
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return at, place


class Opening:
    """The saved flight, a loaded flight plan or the last flight, in this order."""

    def __init__(self, root):
        self.path = root/"Output"/"preferences"/"Freeflight.prf"
        self.first = self.stamp = self._stamp()
        self.saved = self._read()
        self.running = False
        self.due = 0.

    @property
    def chosen(self):
        """X-Plane saved a flight since this program started."""
        return self.stamp != self.first

    def _stamp(self):
        try:
            return self.path.stat().st_mtime_ns if plain(self.path, directory=False, optional=True) else 0
        except (OSError, SetupError):
            return 0

    def _read(self):
        try:
            with self.path.open("rb") as f:
                data = f.read(MAX_FILE+1)
        except OSError:
            return None
        return read(data.decode("utf-8", "replace")) if len(data) <= MAX_FILE else None

    def place(self, now):
        """The expected position and place, once X-Plane runs. None until then."""
        if now >= self.due:
            self.due = now+EVERY
            self.running = self.running or install._running()
            stamp = self._stamp()
            if stamp != self.stamp:
                self.stamp, self.saved = stamp, self._read()
        if not self.running:
            return None
        if not self.chosen:
            from .building_pack import departure
            if planned := departure():
                return planned, {}
        return self.saved
