"""Split the areas around the camera until each part is as sharp as the source.

An ordinary cell carries level 18 over 600 m. Its quarters carry one level
more each time, down to level 22 over 38 m, each with a texture of its own.
Four quarters replace their parent together, so no gap can appear, and they
keep its ground fit, so nothing changes height.

Only the most useful quarter needs a download before the exchange. The other
three start from the packets their parent was built from, then sharpen one
by one, nearest first.
"""
from dataclasses import dataclass, field
import math
import os

from .geo import Cell, DEG, above, below, wrap
from .zone import GROW, late


SPLITTING = os.getenv("AO_PHOTO_SPLIT") != "0"  # For comparisons only.
# Reach of levels 19 to 22 in metres, for a 1,920 px wide view of 60 degrees.
REACH = 900., 450., 225., 110.
# The same around the aircraft, once everything further in is complete. The
# coarser levels cover far more ground for the same memory, so they go further.
FAR = 3600., 1350., 450., 220.
# Metres from which each further one counts more and more for these levels. An
# ordinary close model already looks as good as the screen can show there.
PLENTY = 2000.
KEEP = 1.35  # An open area counts as in reach until this much further away.
# Beyond that it stays as it is while there is room. Losing detail is the most
# visible change of all, and a zoom or a turn is usually undone a moment later.
HOLD_BUDGET, HOLD_PARTS = .8, 1600
LENS_SPEED = 8.  # Above this many m/s a long lens moves on too soon.
FACADE_HEIGHT = 15.  # Metres above terrain for the centre of a typical facade.
SKYLINE = 40.  # Roof height assumed when measuring from a camera above.
# A level that would pass in less time is not worth its download. At 53 m/s
# level 21 cost most of level 19 beyond 2 km and half of level 20 nearby.
SECONDS = 6.
# Graphics memory of a quarter before it is built: sharp and plain.
SHARP_BYTES, PLAIN_BYTES = 9*(1 << 19), 5*(1 << 18)


@dataclass(slots=True)
class Plan:
    parts: dict = field(default_factory=dict)     # Quarter: priority, 0 first
    sharp: set = field(default_factory=set)       # Those worth one more level
    children: dict = field(default_factory=dict)  # Split area: its quarters
    bytes: int = 0

    def drop(self, area):
        """Show this area as one model again, with everything below it."""
        for key in self.children.pop(area, ()):
            self.parts.pop(key, None)
            self.sharp.discard(key)
            self.drop(key)


def reach(view, options):
    """Distances at which each further level starts, coarsest first."""
    if options.max_level < 19 or not 1 <= view.fov < 179 or not view.width:
        return ()
    pixels = min(view.width, 16384)/(2*math.tan(math.radians(view.fov/2)))
    scale = min(1.5, max(.7, pixels/1663))
    return tuple(r*scale for r in REACH[:options.max_level-18])


def widened(limits, grow, spare=1.):
    """The distances of reach() with this much of the growth to FAR, 1 for none and GROW for all.

    spare takes levels 19 and 20 so many times further still. The levels
    above them would be finer than the screen out there.
    """
    part = min(1., max(0., (grow-1)/(GROW-1)))
    return tuple(limit*(1+part*(far/near-1))*(spare if depth < 2 else 1.)
                 for depth, (limit, near, far) in enumerate(zip(limits, REACH, FAR)))


def magnified(view, speed=0.):
    """How much closer a lens brings what is in the picture, beyond reach().

    It shows few areas, each as large as one nearby, so it costs no more.
    """
    if speed >= LENS_SPEED or not 1 <= view.fov < 179 or not view.width:
        return 1.
    focal = min(view.width, 16384)/(2*math.tan(math.radians(view.fov/2)))
    return min(16., max(1., focal/1663/1.5))


SPOTS = (0., 0.), (-.35, -.35), (-.35, .35), (.35, -.35), (.35, .35)


def camera_space(view):
    """Distance to an area and how much of the picture it can fill, 0 to 1."""
    east = DEG*math.cos(math.radians(view.lat))
    above_roofs = max(0., max(0., view.agl)-SKYLINE)
    yaw, pitch, bank = map(math.radians, (view.heading, view.pitch, view.roll))
    sy, cy, sp, cp, sr, cr = (f(a) for a in (yaw, pitch, bank) for f in (math.sin, math.cos))
    half = math.tan(math.radians(min(89., view.fov/2)))
    aspect = view.width/max(1, view.height)
    # Aim at walls, a few floors up, not at the street between them.
    z = FACADE_HEIGHT-max(0., view.agl)

    def place(cell):
        wide, high = cell.width*east, cell.height*DEG
        x, y = wrap(cell.lon-view.lon)*east, (cell.lat-view.lat)*DEG
        near = math.hypot(max(0., abs(x)-wide/2), max(0., abs(y)-high/2), above_roofs)
        shown = 0.
        for a, b in SPOTS:
            px, py = x+a*wide, y+b*high
            forward, right = px*sy+py*cy, px*cy-py*sy
            depth = forward*cp+z*sp
            if depth <= 1:
                continue
            up = z*cp-forward*sp
            u = (right*cr-up*sr)/(depth*half)
            v = (up*cr+right*sr)/(depth*half)*aspect
            if abs(u) <= 1.1 and abs(v) <= 1.1:
                shown += 1-.3*min(1.4, u*u+v*v)
        return near, shown/len(SPOTS)
    return place


def around(at, cells, max_level, near_m, skip=lambda cell: False, grow=1.):
    """What a camera at this place would ask for in any direction, best first.

    Pairs of an area or quarter and its level, with the reach of split() for
    an ordinary lens. skip leaves out ground that can never show a model.
    grow continues further out, after everything in the ordinary reach.
    """
    limits = widened(REACH, grow)
    north, east = DEG, DEG*math.cos(math.radians(at[0]))

    def near(cell):
        x, y = abs(wrap(cell.lon-at[1]))*east, abs(cell.lat-at[0])*north
        return math.hypot(max(0., x-cell.width*east/2), max(0., y-cell.height*north/2))

    found = []

    def visit(key, depth):
        for child in below(key):
            cell = Cell.of(child)
            gap = near(cell)
            if gap < limits[depth] and not skip(cell):
                found.append((gap*(1 << depth), depth, cell))
                if depth+1 < min(len(REACH), max_level-18):
                    visit(child, depth+1)

    for cell in cells:
        gap = near(cell)
        if gap >= near_m*grow or max_level < 18 or skip(cell):
            continue
        # A whole area takes no more packets than one small quarter in full
        # detail. Put all of them in the wider surroundings first.
        found.append((gap/4, -1, cell))
        if max_level > 18:
            visit(cell.ident, 0)
    found.sort(key=lambda item: item[:2])
    return [(cell, cell.sharpest) for _, _, cell in found]


def in_zone(view, zone, lens):
    """Like camera_space(), from the aircraft outwards. Only a lens looks closer."""
    seen, picture = zone.sector(view), camera_space(view) if lens > 1 else None

    def place(cell):
        near, visible = zone.around(cell), seen(cell)
        if picture and visible:
            gap, shown = picture(cell)
            if shown:
                return min(near, gap/lens), True
        return near, visible
    return place


def split(view, picks, options, shown, sharp, dull, crowded, sizes, budget, speed=0., zone=None, grow=GROW,
          hold=True, spare=1., typical=SHARP_BYTES):
    """Choose the quarters to show now, nearest and most useful first.

    shown holds every key on display or ready for it and sharp those whose
    model has the full detail of its area. dull are quarters without a finer
    source, crowded are areas that did not fit and sizes the graphics bytes
    of known models. typical is what a sharp one takes here on average. Work goes one
    level at a time.

    With a zone, everything counts from the aircraft and not from the picture.
    The reach then grows by up to grow for as long as there is budget. The order
    puts all of the ordinary reach first, so this only happens when that is complete.
    hold keeps what was passed as long as there is room.
    """
    plan = Plan()
    limits = reach(view, options)
    zoom = magnified(view, speed)
    if not limits or abs(view.lat) > 80:
        return plan
    ordinary, limits = limits, widened(limits, grow, spare) if zone else limits
    places = {}
    # Ancestors of everything on display. A split area is already open.
    opened = {area for key in shown if key >> 32 >= 256 for area in above(key) if not 0 < area >> 32 < 256}
    groups, held = [], set()

    def visit(key, depth, lens, ground=math.inf):
        if depth == len(limits) or key in crowded:
            return
        open_ = key in opened
        if not (open_ or key in sharp):
            return
        limit = limits[depth]
        wanted = {}
        nearest = useful = math.inf
        if lens not in places:
            places[lens] = in_zone(view, zone, lens) if zone else camera_space(view)
        for child in below(key):
            near, seen = places[lens](Cell.of(child))
            # A level less is as good at twice the distance. What the camera
            # cannot see comes after everything it can.
            if zone:
                value = near*(1 << depth)*max(1., near/PLENTY)
                rank = value*late(seen)
                # In a side view the forward ellipse can put nearby streets
                # behind unseen ones twice over. Use the direct distance to
                # the parent for ordering its first visible quarters only.
                if seen and speed > 0 and near > PLENTY and ground < 3000:
                    direct = max(PLENTY, math.hypot(ground, max(0., view.agl-SKYLINE)))
                    rank = min(rank, direct*direct/PLENTY)
            else:
                # Only enlarge the reach for the part actually in the lens.
                # Preserve all four siblings for a complete exchange.
                if seen:
                    near /= lens
                rank = near*(1 << depth)/(.25+.75*seen)
            nearest = min(nearest, near)
            keep = child in sharp or child in opened
            # All of an area at once. It opens at its limit, and the far side of
            # it would be a plain model for the few seconds until it is there.
            better = (child not in dull and near < limit*KEEP
                      and (keep or max(ordinary[depth], limit/2) >= speed*SECONDS))
            wanted[child] = rank, better
            if better:
                # The picture only changes the order of the work. What fits in
                # the budget must not depend on it, or a turn exchanges models.
                useful = min(useful, value if zone else rank)
        if not open_ and (nearest >= limit or not any(s for _, s in wanted.values())):
            return
        if nearest >= limit*KEEP:
            held.add(key)
        groups.append((useful if useful < math.inf else nearest*(1 << depth), depth, key, open_, wanted))
        for child in wanted:
            visit(child, depth+1, lens)

    for pick in picks:
        lens = max(zoom, getattr(pick, "magnification", 1.))
        if pick.cell.level == 16 and (pick.key in opened or (
                pick.level == 18 and (pick.zone < limits[0]*KEEP or pick.distance < ordinary[0]*KEEP*lens
                                      if zone else pick.distance < limits[0]*KEEP*lens))):
            visit(pick.key, 0, lens, pick.distance)
    # Reserve a chain to a prominent close facade before spending every
    # byte on the first level all around the camera. Parents must still
    # precede their descendants. Give open groups a small retention margin.
    priority = {}
    for rank, depth, key, open_, _ in sorted(groups, key=lambda g: -g[1]):
        value = min(priority.get(key, math.inf), rank*(.8 if open_ else 1.))
        priority[key] = value
        if depth and key not in held:
            parent = above(key)[0]
            held.discard(parent)
            priority[parent] = min(value, priority.get(parent, math.inf))
    def there(wanted):
        return sum(sizes.get(k, 0) for k in wanted)

    # An area that was passed goes as a whole. Level by level, each step would
    # build a coarser model again that the next one throws away.
    passed = {}
    for _, _, key, _, wanted in groups:
        if key in held:
            area = key & 0xffffffff
            passed[area] = passed.get(area, 0)+there(wanted)
    # What is in reach comes first. The rest keeps its place, nearest first,
    # until its room is really needed and not only planned for.
    used = 0
    for _, depth, key, open_, wanted in sorted(groups, key=lambda g: (g[2] in held, priority[g[2]], g[1])):
        if depth and above(key)[0] not in plan.children:
            continue  # Its own area did not fit.
        size = cost = there(wanted)
        if key in held:
            area = key & 0xffffffff
            if key == area or area not in held:  # Otherwise its area has decided for it.
                room = passed[area] if key == area else size
                if not hold or used+room > HOLD_BUDGET*budget or len(plan.parts) > HOLD_PARTS:
                    continue
        else:
            cost = sum(sizes.get(k, typical if s else PLAIN_BYTES) for k, (_, s) in wanted.items())
            # Leave room to exchange, so that a full budget does not oscillate.
            if plan.bytes+cost > budget*(1. if open_ else .9):
                continue
        used += size
        plan.bytes += cost
        plan.children[key] = tuple(wanted)
        plan.parts.pop(key, None)
        plan.sharp.discard(key)
        for k, (rank, better) in wanted.items():
            plan.parts[k] = rank
            if better:
                plan.sharp.add(k)
    return plan
