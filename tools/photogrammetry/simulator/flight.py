"""Deterministic aircraft and camera inputs. Distances are metres, angles degrees."""
from bisect import bisect_left, bisect_right
import csv
from dataclasses import dataclass, fields, replace
import json
import math

from autoortho.photogrammetry.geo import Cell, axes, wrap


HOTEL = (19.43544, -99.08530)


def offset(origin, east, north):
    a, b = origin
    x, y = axes(a)
    return a + north/y, wrap(b+east/x)


def along(origin, heading, metres):
    yaw = math.radians(heading)
    return offset(origin, math.sin(yaw)*metres, math.cos(yaw)*metres)


@dataclass(frozen=True, slots=True)
class Frame:
    clock: float
    lat: float
    lon: float
    alt: float
    agl: float
    speed: float
    track: float
    bank: float
    climb: float
    cam_lat: float
    cam_lon: float
    cam_alt: float
    heading: float
    pitch: float
    roll: float = 0.
    fov: float = 70.
    zoom: float = 1.
    flags: int = 0
    sx: float = 0.
    sy: float = 0.
    dx: float = 0.
    dy: float = 0.

    @property
    def hfov(self):
        return math.degrees(2*math.atan(math.tan(math.radians(self.fov)/2)/self.zoom))

    def chase(self):
        a, b = along((self.lat, self.lon), self.track, -24.)
        return replace(self, cam_lat=a, cam_lon=b, cam_alt=self.alt+8, heading=self.track,
                       pitch=-11., roll=.18*self.bank, sx=0., sy=0., dx=0., dy=0.)

    def validate(self):
        if (not all(math.isfinite(getattr(self, k)) for k in COLUMNS)
                or not 1 < self.fov < 179 or not .05 < self.zoom < 64 or not 1 <= self.hfov <= 179
                or not (self.sx == self.sy == self.dx == self.dy == 0
                        or 0 < self.sx < 500 and 0 < self.sy < 500 and max(abs(self.dx), abs(self.dy)) < 32)
                or not 0 <= self.flags < 16 or max(abs(self.lat), abs(self.cam_lat)) > 89.9
                or max(abs(self.lon), abs(self.cam_lon)) > 180
                or not -2000 < self.alt < 100000 or not -2000 < self.cam_alt < 100000):
            raise ValueError("Invalid aircraft or camera sample")
        return self


COLUMNS = [f.name for f in fields(Frame)]


class Track:
    """Replay recorded simulator inputs or interpolate the older aircraft-only trace."""
    def __init__(self, path, start=0.):
        self.frames = []
        self.times = []
        self.steps = []
        self.aircraft_only = path.suffix.lower() == ".trace"
        self.start = start
        self.views = False
        self.dropped = self.gaps = 0
        self.size = None
        from contextlib import nullcontext
        self.reference = None
        if path.suffix.lower() == ".aoref":
            from .reference import Reference
            self.reference = Reference(path)
        with (nullcontext() if self.reference else path.open(encoding="utf-8-sig")) as f:
            if self.aircraft_only:
                for line in f:
                    if '"pos"' not in line:
                        continue
                    row = json.loads(line)
                    if row.get("op") != "pos":
                        continue
                    if "trk" not in row:
                        row["trk"] = row["hdg"]
                    self.frames.append(row)
                    self.times.append(float(row["t"]))
            else:
                reader = self.reference.rows() if self.reference else csv.DictReader(f)
                self.views = not self.reference and "received" in (reader.fieldnames or ())
                origin = previous = None
                for row in reader:
                    if self.views:
                        flags = int(row["flags"])
                        if not flags & 1 and not self.frames:
                            continue
                        if not flags & 8:
                            raise ValueError("Flight packet has no valid aircraft position")
                        stamp = float(row["received"])
                        if origin is None:
                            origin = stamp
                        seq = int(row["seq"])
                        if previous is not None and seq != previous+1:
                            self.gaps += 1
                        previous = seq
                        self.dropped = max(self.dropped, int(row["dropped"]))
                        lat, lon, alt, heading, pitch, roll = (float(row[k]) for k in
                                                              ("lat", "lon", "altitude", "heading", "pitch", "roll"))
                        if not flags & 1:
                            old = self.frames[-1]
                            lat, lon, alt = old.cam_lat, old.cam_lon, old.cam_alt
                            heading, pitch, roll = old.heading, old.pitch, old.roll
                        frame = Frame(float(row["sim_time"]), float(row["aircraft_lat"]),
                                      float(row["aircraft_lon"]), float(row["aircraft_alt"]),
                                      float(row["aircraft_agl"]), float(row["speed"]), float(row["track"]),
                                      0., 0., lat, lon, alt, heading, pitch, roll, float(row["fov"]), 1.,
                                      ((flags >> 1) & 3) | (8 if flags & 1 and float(row["agl"]) < 0 else 0))
                        self.times.append(stamp-origin)
                    else:
                        frame = Frame(**{k: (int if k == "flags" else float)(row[k]) for k in COLUMNS if k in row})
                        self.times.append(float(row["t"]))
                        if "dt" in row:
                            step = float(row["dt"])
                            if not 0 < step <= 60:
                                raise ValueError("Expected positive frame intervals no greater than 60 s")
                            self.steps.append(step)
                    self.frames.append(frame.validate())
                    if "width" in row:
                        size = (int(row["width"]), int(row["height"]))
                        if self.size and size != self.size:
                            raise ValueError("Split a recording at viewport changes before comparing projections")
                        self.size = size
        if (not self.times or not all(map(math.isfinite, self.times))
                or any(b < a for a, b in zip(self.times, self.times[1:]))):
            raise ValueError("Expected time-ordered position samples")
        self.start = max(self.start, self.times[0])
        if self.start > self.times[-1]:
            raise ValueError("Start is past the last sample")
        self.duration = self.times[-1] - self.start

    def timeline(self, seconds=None):
        """Preserve each recorded callback even if the source missed its frame target."""
        if not self.steps:
            raise ValueError("Replay cadence needs per-frame data with callback intervals")
        first = bisect_left(self.times, self.start-1e-7)
        origin = self.times[first]
        for i in range(first, len(self.frames)):
            offset = self.times[i]-origin
            if seconds and offset >= seconds-1e-7:
                break
            yield offset, self.steps[i], self.frames[i]

    def at(self, t, ground):
        when = self.start+t
        i = max(0, bisect_right(self.times, when+1e-7)-1)
        a = self.frames[i]
        if not self.aircraft_only and not self.views:
            return a
        j = min(i+1, len(self.frames)-1)
        b = self.frames[j]
        gap = self.times[j]-self.times[i]
        fraction = min(1., max(0., (when-self.times[i])/max(.0001, gap)))
        if self.views:
            if (a.flags or b.flags or gap > .6 or abs(b.cam_lat-a.cam_lat) > .01
                    or abs(wrap(b.cam_lon-a.cam_lon)) > .01):
                return a
            values = {}
            for key in COLUMNS[:COLUMNS.index('flags')]:
                v = getattr(a, key)
                change = getattr(b, key)-v
                if key in ("lon", "cam_lon", "heading", "track", "roll"):
                    change = wrap(change)
                values[key] = v + change*fraction
                if key in ("lon", "cam_lon", "roll"):
                    values[key] = wrap(values[key])
                if key in ("heading", "track"):
                    values[key] %= 360
            return Frame(**values).validate()

        def lerp(field, angle=False):
            initial = float(a[field])
            delta = float(b[field])-initial
            return initial + (wrap(delta) if angle else delta)*fraction

        lat, lon = lerp("lat"), wrap(lerp("lon", True))
        agl, track = lerp("agl_m"), lerp("trk", True)%360
        fov = float(a.get("fov") or 70)
        return Frame(when, lat, lon, ground(lat, lon)+agl, agl, lerp("gs"), track, 0., 0.,
                     lat, lon, 0., track, 0., fov=fov).chase().validate()


def preset(name, t, centre, ground):
    """Clockwise 36 m/s racetrack with an independent camera for the close-up."""
    radius = 425.
    speed = 36.
    angle = t*speed/radius
    lat, lon = offset(centre, radius*math.sin(angle), radius*math.cos(angle))
    track = (90+math.degrees(angle))%360
    agl = 184+14*math.sin(angle)
    bank = math.degrees(math.atan(speed*speed/(9.81*radius)))
    if name == "flyin":
        # Keep the forward edge of the 7×7 test district outside the
        # initial frustum. At 64 m/s, enter the city without a camera cut.
        lat, lon = along(centre, 20., 64.*t-3800.)
        base = ground(*centre)+164.
        plane = Frame(t, lat, lon, base, base-ground(lat, lon), 64., 20., 0., 0.,
                     lat, lon, base, 20., -29.)
        return replace(plane.chase(), pitch=-29.)
    if name == "inbound":
        # Fast and straight across a large district. Distant merged areas
        # must give way to ordinary cells without a hole or an overlap.
        lat, lon = along(centre, 20., 200.*t-5000.)
        base = ground(*centre)+450.
        plane = Frame(t, lat, lon, base, base-ground(lat, lon), 200., 20., 0., 0.,
                     lat, lon, base, 20., -8.)
        return replace(plane.chase(), pitch=-8.)
    if name == "approach":
        lat, lon = along(centre, 55., (t-10)*41.)
        track, agl, bank, speed = 55., max(2., 220-11*t), 0., 41.
    plane = Frame(t, lat, lon, ground(lat, lon)+agl, agl, speed, track, bank,
                  -9. if name == "approach" else 1.9*math.cos(angle), lat, lon, 0., 0., 0.)
    if name == "tour":
        # Start on the same sight line as the hotel camera. At six seconds
        # the camera is exactly 572 m back and can separate without a cut.
        target = offset(centre, -29., 0.)
        run = 36*(t-6.)-548.
        if run <= 100:
            lat, lon = along(target, 20., run)
            bank, track = 0., 20.
        else:
            arc = (run-100.)/radius
            lat, lon = along(along(target, 20., 100.+radius*math.sin(arc)),
                             110., radius*(1.-math.cos(arc)))
            track = (20.+math.degrees(arc)) % 360
        alt = ground(*centre)+179.
        plane = replace(plane, lat=lat, lon=lon, alt=alt, agl=alt-ground(lat, lon),
                        track=track, bank=bank, climb=0.)
    if name == "district":
        # Wide stationary view over several rows. The near and far buildings
        # compete with the hotel from the very first frame.
        a, b = along(centre, 20., -345.)
        return replace(plane, cam_lat=a, cam_lon=b, cam_alt=ground(*centre)+195.,
                       heading=20., pitch=-18.)
    if name == "frontage":
        # Keep the entire façade and forecourt in view, including the
        # drive and the first storey obscured in the original close-up.
        heading = 20.
        a, b = along(offset(centre, -14., -13.), heading, -88.)
        return replace(plane, cam_lat=a, cam_lon=b, cam_alt=ground(*centre)+46.,
                       heading=heading, pitch=-20.)
    if name == "refocus":
        # Hold the tour's oblique view long enough for a complete upgrade,
        # then ease into its last two seconds. Keep the aircraft in motion.
        u = min(1., max(0., (t-8.)/2.))
        target = preset("tour", 15.+2.*u*u*(3.-2.*u), centre, ground)
        return replace(plane, cam_lat=target.cam_lat, cam_lon=target.cam_lon,
                       cam_alt=target.cam_alt, heading=target.heading, pitch=target.pitch)
    if name == "detail":
        cell = Cell.at(*centre)
        return replace(plane, cam_lat=cell.lat, cam_lon=cell.lon, cam_alt=ground(cell.lat, cell.lon)+45.,
                       heading=0., pitch=-12.)
    if name in ("chase", "approach"):
        return plane.chase()
    heading, distance, height, zoom = 20., 87., 39., 1.
    if name == "tour":
        if t < 6:
            return plane.chase()
        u = min(1., (t-6)/11)
        # Cubic position matches the chase velocity on entry and eases to rest.
        approach = u*(1.-u)**2*396./485. + u*u*(3.-2.*u)
        distance += 485*(1-approach)
        height += 148*(1-u*u*(3.-2.*u))
        if t > 24:
            heading += min(100., (t-24)*6.)
    if name == "orbit":
        heading = (heading + t*5.)%360
    a, b = along(offset(centre, -29., 0), heading, -distance)
    pitch = math.degrees(math.atan2(25-height, distance))
    if name == "tour" and t < 9.:
        pan = (t-6.)/3.
        pitch = -11.+(pitch+11.)*pan*pan*(3.-2.*pan)
    if name == "turn":
        heading += 110*min(1., max(0., t-5), max(0., 10-t))
    if name == "zoom":
        zoom += min(2., max(0., (t-5)*.4))
    flags = (1 if 4 <= t < 6 else 2 if 9 <= t < 11 else 0) if name == "pause" else 0
    return replace(plane, cam_lat=a, cam_lon=b, cam_alt=ground(*centre)+height, heading=heading%360,
                   pitch=pitch, zoom=zoom, flags=flags)


class Pilot:
    """Independent free camera, chase view and repeatable route, with pause."""
    def __init__(self, name, centre, ground, tape=None):
        self.name, self.centre, self.ground, self.tape = name, centre, ground, tape
        self.mode, self.paused, self.held, self.now = "route", False, None, 0.
        self.running = 0.

    def frame(self, dt, keys=(), mouse=(0, 0)):
        self.running += dt
        if not self.paused:
            self.now += dt
        t = self.now
        f = self.tape.at(t, self.ground) if self.tape else preset(self.name, t, self.centre, self.ground)
        if not self.tape:
            # The simulator's total uptime does not reset with camera presets.
            f = replace(f, clock=self.running)
        if self.mode == "chase":
            f = f.chase()
        if self.mode == "free":
            old = self.held or f
            yaw = (old.heading + 60*dt*(("Right" in keys)-("Left" in keys)) + mouse[0]*.18)%360
            pitch = old.pitch + 45*dt*(("Up" in keys)-("Down" in keys)) - mouse[1]*.18
            speed = (120 if "Shift" in keys else 22)*dt
            a, b = along((old.cam_lat, old.cam_lon), yaw, speed*(("W" in keys)-("S" in keys)))
            a, b = along((a, b), yaw+90, speed*(("D" in keys)-("A" in keys)))
            alt = old.cam_alt + speed*(("E" in keys)-("Q" in keys))
            zoom = old.zoom * math.exp(dt*(("X" in keys)-("Z" in keys)))
            f = replace(f, cam_lat=a, cam_lon=b, cam_alt=alt, heading=yaw,
                        pitch=max(-89., min(89., pitch)), roll=0., zoom=max(.5, min(8., zoom)),
                        sx=0., sy=0., dx=0., dy=0.)
        if self.paused:
            f = replace(f, flags=f.flags | 1)
        self.held = f
        return f.validate()
