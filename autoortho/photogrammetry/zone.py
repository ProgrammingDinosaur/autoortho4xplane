"""What to load first: from the aircraft outwards, and further along its way.

The camera does not decide which scenery exists. If it did, every turn of the
head would find empty ground, and a turn back would find it again. It only puts
what is in the picture a little earlier than its surroundings.

At rest the zone is a circle around the aircraft. In motion it becomes an
ellipse of the same size with the aircraft near its rear end, so the same work
reaches further ahead and less far behind and to the sides.
"""
from dataclasses import dataclass
import math
import os

import numpy as np

from .geo import DEG, distance, wrap


ZONED = os.getenv("AO_PHOTO_ZONE") != "0"  # For comparisons only.
STRETCH = .7   # Of the ellipse, at most: twice as far ahead, a third behind.
TAXI = 3.      # Below this speed in m/s the direction of motion means nothing.
HALF = 40.     # So many m/s above it give half of the full effect.
AWAY = 150.    # A camera this far from the aircraft has surroundings of its own.
UNSEEN = 1.5   # Outside the picture, scenery counts as this much further away.
SKYLINE = 40.  # Roof height assumed when measuring from above.
# Everything grows to this many times its ordinary reach, as long as there is
# nothing left to do further in and graphics memory remains.
GROW = 4.


def stretch(speed):
    """Eccentricity of the ellipse for a speed in m/s."""
    fast = max(0., speed-TAXI)
    return min(STRETCH, fast/(fast+HALF))


@dataclass(frozen=True, slots=True)
class Zone:
    """Each centre is east and north of the camera in metres, then its height
    above the roofs, the pull along the track (east, north) and the scale."""
    centres: tuple
    lat: float
    lon: float

    @classmethod
    def of(cls, view):
        height = max(0., max(0., view.agl)-SKYLINE)
        here = 0., 0., height, 0., 0., 1.
        if not view.flags & 8:
            return cls((here,), view.lat, view.lon)
        e = stretch(view.speed)
        angle = math.radians(view.track)
        # The same area at every speed, so the same work and memory.
        shape = e*math.sin(angle), e*math.cos(angle), (1-e*e)**.75
        x = wrap(view.aircraft_lon-view.lon)*DEG*math.cos(math.radians(view.lat))
        y = (view.aircraft_lat-view.lat)*DEG
        aircraft = x, y, max(0., max(0., view.aircraft_agl)-SKYLINE), *shape
        gap = math.hypot(x, y)
        if gap <= AWAY:
            # A cockpit, a chase view or a tower next to the aircraft.
            return cls(((0., 0., height, *shape),), view.lat, view.lon)
        # An outside camera nearby usually travels with the aircraft.
        return cls((aircraft, (0., 0., height, *shape) if gap <= 1500. else here), view.lat, view.lon)

    def metres(self, x, y, half_x, half_y):
        """Distance that counts for areas at these places, as arrays."""
        best = None
        for cx, cy, height, east, north, scale in self.centres:
            # The closest point of each area to this centre.
            px = np.clip(cx, x-half_x, x+half_x)-cx
            py = np.clip(cy, y-half_y, y+half_y)-cy
            ground = np.maximum(0., np.hypot(px, py)-px*east-py*north)/scale
            value = np.hypot(ground, height)
            best = value if best is None else np.minimum(best, value)
        return best

    def around(self, cell):
        """The same for one cell."""
        metres = DEG*math.cos(math.radians(self.lat))
        lat, lon, width, height = cell.frame
        half_x, half_y = width*metres/2, height*DEG/2
        x, y = wrap(lon-self.lon)*metres, (lat-self.lat)*DEG
        best = math.inf
        for cx, cy, height, east, north, scale in self.centres:
            px = min(x+half_x, max(x-half_x, cx))-cx
            py = min(y+half_y, max(y-half_y, cy))-cy
            best = min(best, math.hypot(max(0., math.hypot(px, py)-px*east-py*north)/scale, height))
        return best

    def sector(self, view):
        """A quick test for ground that can be in the picture, with a margin."""
        if view.pitch < -40 or not 1 <= view.fov < 179:
            return lambda cell: True
        angle = math.radians(min(89., view.fov/2+4))
        sine, cosine = math.sin(angle), math.cos(angle)
        heading = math.radians(view.heading)
        s, c = math.sin(heading), math.cos(heading)
        metres = DEG*math.cos(math.radians(view.lat))

        def seen(cell):
            lat, lon, width, height = cell.frame
            x, y = wrap(lon-view.lon)*metres, (lat-view.lat)*DEG
            spread = math.hypot(width*metres, height*DEG)/2
            ahead = x*s+y*c
            return ahead >= -spread and abs(x*c-y*s)*cosine <= ahead*sine+spread
        return seen


def late(seen):
    """How much longer scenery outside the picture has to wait."""
    return 1. if seen else UNSEEN


def moved(old, view):
    """The aircraft has left its place in the last plan, or changed its course."""
    if not old.flags & view.flags & 8:
        return bool((old.flags ^ view.flags) & 8)
    e, before = stretch(view.speed), stretch(old.speed)
    return (abs(e-before) > .08 or (e > .1 and abs(wrap(view.track-old.track)) > 8.)
            or distance(old.aircraft_lat, old.aircraft_lon, view.aircraft_lat, view.aircraft_lon) > 50.)
