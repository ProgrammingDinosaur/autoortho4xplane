"""Bounded camera demand, independent of satellite zoom and mip selection."""
from dataclasses import dataclass
from functools import lru_cache
import math

import numpy as np

from .detail import FACADE_HEIGHT
from .geo import Cell, DEG, STEP, NROWS, above, axes, cell_width, distance, wrap
from .zone import GROW, UNSEEN, ZONED, Zone, moved


# Minimum projected width of a single level-18 footprint, in screen pixels.
REFINE_PIXELS = 256
CLOSE_PIXELS = {21: 1536, 22: 2048}
# Merge distant cells once the larger area is no wider on screen than its
# texture. One download, one terrain grid and one model then cover 4 or 16.
MERGED_TEXTURE = 512
MERGE_M = 3600.
ROOM = .9  # Of the most models there may be. Areas at the rim cannot always share.
# Single 2.4 km areas continue the land beyond the far distance. A row of
# buildings is still a few pixels high there, and bare ground looks empty.
HORIZON = 5/3
# Areas merge at the distance that suits this ordinary field of view, so that a
# zoom or a turn changes nothing. Only a lens below ZOOM_FOV needs more of the
# distant land, and only where it looks.
WIDE_FOV, ZOOM_FOV = 80., 45.
# Graphics memory of a level-18 model before it is built, by atlas width.
DETAIL_BYTES = {1024: 2 << 20, 2048: 9 << 19}
# Models past the ordinary reach, as a share of the areas in the settings. Each
# one more takes a place that distant land would need.
OUTER_CELLS = .65
TOWN_REACH = 8000.  # Metres in view where a thin L16 can leave a visible gap.


@dataclass(frozen=True, slots=True)
class Pick:
    cell: Cell
    key: int
    level: int
    texture: int
    distance: float
    score: float
    remaining_s: float
    share: float = 0.
    defer_detail: bool = False
    seen: bool = True  # In the sector of the camera, with its margin.
    magnification: float = 1.  # Effective for ranking only. Keep real distances for safety.
    zone: float = -1.  # Metres that count from the aircraft, along its way. See zone.py.

    def thin_town(self, ready):
        return self.seen and self.distance <= TOWN_REACH and bool(getattr(ready.get(self.key), "town_faces", 0))

    @property
    def keep(self):
        """Order in which models leave memory. A turn of the camera changes nothing."""
        return self.zone if self.zone >= 0 else self.score


@lru_cache(maxsize=3)
def _grid(cell, radius):
    """Superset of the visible sector, including cell-width changes at latitude bands."""
    lat_extent = math.ceil(radius / (DEG * STEP)) + 2
    first = max(0, cell.row - lat_extent)
    stop = min(NROWS, cell.row + lat_extent + 1)
    rows = np.arange(first, stop)
    lats = (rows + .5)*STEP - 90
    widths = np.array([cell_width(r) for r in range(first, stop)])
    scales = DEG * np.cos(np.deg2rad(lats))
    counts = np.rint(360 / widths).astype(int)
    center = np.floor((cell.lon + 180) / widths).astype(int)
    span = np.ceil(radius / (scales * widths)).astype(int) + 3
    lengths = np.minimum(counts, span * 2 + 1)
    idx = np.repeat(np.arange(len(rows)), lengths)
    start = np.cumsum(lengths) - lengths
    cols = (np.arange(len(idx)) + (center-span-start)[idx]) % counts[idx]
    lon = (cols+.5)*widths[idx] - 180
    keys = (rows[idx].astype(np.int64) << 16) | cols
    return keys, lats[idx], lon, scales[idx], (widths * scales * .5)[idx]


def _attached(view):
    return (view.flags & 8 and abs(view.altitude - view.aircraft_alt) < 100
            and distance(view.lat, view.lon, view.aircraft_lat, view.aircraft_lon) < 150)


def following_track(view):
    """A forward view travelling with the aircraft, including across north."""
    return (view.speed >= 8 and _attached(view)
            and abs(wrap(view.heading-view.track)) <= min(35., view.fov/2))


def _lookahead(view, previous, near):
    if _attached(view):
        length = min(near, max(0, view.speed)*45)
        angle = math.radians(view.track)
        return math.sin(angle)*length, math.cos(angle)*length, max(0, view.speed)
    if previous and previous.epoch == view.epoch:
        dt = view.sim_time - previous.sim_time
        if .05 < dt < 5:
            x = wrap(view.lon - previous.lon) * DEG * math.cos(math.radians(view.lat))
            y = (view.lat - previous.lat) * DEG
            speed = math.hypot(x, y) / dt
            if .5 < speed < 450:
                scale = min(near / (speed*dt), 10 / dt)
                return x*scale, y*scale, speed
    return 0, 0, 0


@lru_cache(maxsize=4)
def _rays(rows):
    # Shallow views compress whole streets into a small vertical strip.
    # More rows capture those successive streets without a full raster.
    cols = 40
    x = (np.arange(cols)+.5)*2/cols - 1
    y = (np.arange(rows)+.5)*2/rows - 1
    return np.tile(x, rows), np.repeat(y, cols)


def _footprint(view, far, ahead_x, ahead_y):
    """Approximate current and imminent screen coverage, for ordering only.

    Sample a tangent ground plane. Neither terrain nor occlusion is known
    yet. A missed cell retains its original eligibility and turn buffer.
    """
    # At window height most of the view is above the ground projection.
    # Use the existing centre-ray ordering until there is useful relief.
    if (view.agl < 20 or view.agl > 6000 or not view.width or not view.height
            or abs(view.lat) > 85 or not 1 <= view.fov < 179):
        return {}
    rows = max(10, min(30, round(40*view.height/view.width)))
    horizon = abs(view.pitch) < 45 and view.agl < 900
    u, v = _rays(rows*5 if horizon else rows)
    yaw, pitch, bank = map(math.radians, (view.heading, view.pitch, view.roll))
    half = math.tan(math.radians(view.fov/2))
    x, y = u*half, v*(half*view.height/view.width)
    right = x*math.cos(bank)+y*math.sin(bank)
    up = y*math.cos(bank)-x*math.sin(bank)
    forward = math.cos(pitch)-up*math.sin(pitch)
    down = -math.sin(pitch)-up*math.cos(pitch)
    height = view.agl
    hit = down > height/(far+1000.)
    if not np.any(hit):
        return {}
    t = height/down[hit]
    dx = (forward[hit]*math.sin(yaw)+right[hit]*math.cos(yaw))*t
    dy = (forward[hit]*math.cos(yaw)-right[hit]*math.sin(yaw))*t
    def cells(x, y):
        row = np.clip(((view.lat+90+y/DEG)/STEP).astype(np.int64), 0, NROWS-1)
        edge = np.minimum(row, NROWS-1-row)
        width = STEP * (1 << (14-np.frexp(edge)[1]))
        lon = view.lon + x/(DEG*math.cos(math.radians(view.lat)))
        return (row << 16) | (((lon+180)%360)/width).astype(np.int64)
    keys = cells(dx, dy)
    if math.hypot(ahead_x, ahead_y) > 150:
        # Discount a second footprint a short way down the predicted track.
        forecast = cells(dx+ahead_x*.15, dy+ahead_y*.15)
        keys = np.concatenate([keys, keys, keys, forecast])
    unique, n = np.unique(keys, return_counts=True)
    return dict(zip(unique.tolist(), (n*(len(dx)/len(keys)/len(u))).tolist()))


def _detail_sector(view, angle, forward, side, spread, closest):
    """Keep a one-cell turn buffer and every footprint that can face the camera.

    The cone through the viewport corners contains every roll angle. Its
    horizontal projection widens as the camera tilts. When it includes
    straight up or down, azimuth alone cannot rule out any nearby tile.
    """
    if not view.width or not view.height:
        return True
    diagonal = math.atan(math.tan(angle) * math.hypot(1, view.height/view.width))
    horizontal = math.cos(math.radians(view.pitch))
    if horizontal <= math.sin(diagonal):
        return True
    sine = math.sin(diagonal) / horizontal
    cosine = math.sqrt(max(0., 1 - sine*sine))
    intersects = (forward >= -spread) & (side*cosine <= forward*sine + spread)
    return (closest <= STEP*DEG) | intersects


def visible_blocks(view, cell, terrain):
    """Conservative L18 coverage of the current field of view, in horizontal octree order."""
    if (not view or view.agl < 20 or view.agl > 1200 or not view.width or not view.height
            or abs(view.lat) > 85 or not 1 <= view.fov < 179):
        return ()
    # Support function of a box under the five camera half-planes. All
    # eight corners must miss on the same side before coarsening a block.
    # Allow relief, high buildings, seams and small camera changes. Buildings
    # beyond this estimate still have full parent coverage at level 17.
    w, h = cell.size
    cx = wrap(cell.lon-view.lon)*w/cell_width(cell.row)
    cy = (cell.lat-view.lat)*h/STEP
    low, high = min(terrain.heights)-30., max(terrain.heights)+120.
    mid = .5*(high+low)-view.altitude
    half = np.array([w/8+3, h/8+3, .5*(high-low)])
    yaw, pitch, bank = map(math.radians, (view.heading, view.pitch, view.roll))
    sy, cyaw = math.sin(yaw), math.cos(yaw)
    sp, cp = math.sin(pitch), math.cos(pitch)
    sr, cr = math.sin(bank), math.cos(bank)
    forward = np.array([sy*cp, cyaw*cp, sp])
    up = np.array([-sy*sp, -cyaw*sp, cp])
    right = np.array([cyaw, -sy, 0.])
    x, y = cr*right-sr*up, sr*right+cr*up
    side = math.tan(math.radians(view.fov/2))*1.06
    top = side*view.height/view.width
    normals = np.array([forward, side*forward+x, side*forward-x, top*forward+y, top*forward-y])
    code = np.arange(16)
    x = cx+((code//4&1)*2 + (code&1) - 1.5)*w/4
    y = cy+((code//8)*2 + (code//2&1) - 1.5)*h/4
    depth = x[:, None]*normals[:, 0]+y[:, None]*normals[:, 1]+mid*normals[:, 2]
    mask = (depth >= -(np.abs(normals)@half)).all(axis=1)
    return tuple(np.flatnonzero(mask).tolist())


def refinement_targets(view, pick):
    """Rank the visible 4 x 4 level-18 footprints of one admitted cell.

    A level-19 request is worthwhile only when a single footprint can
    fill a substantial part of a 2,048 px atlas chart. Aim at the raised
    surface near the centre of the viewport. Leave the polar caps, where
    longitude subdivision changes within the cell, at the ordinary level.
    """
    cell = pick.cell
    if (pick.level != 18 or pick.texture != 2048 or pick.distance > 750
            or not view.width or not view.height or view.agl < 0
            or cell.row in (0, NROWS-1)):
        return ()
    w, h = cell.size
    cx = wrap(cell.lon - view.lon) * w / cell_width(cell.row)
    cy = (cell.lat - view.lat) * h / STEP
    yaw, pitch, roll = map(math.radians, (view.heading, view.pitch, view.roll))
    sy, cyaw = math.sin(yaw), math.cos(yaw)
    sp, cp = math.sin(pitch), math.cos(pitch)
    sr, cr = math.sin(roll), math.cos(roll)
    half = math.tan(math.radians(view.fov / 2))
    height = half * view.height / view.width
    pixels = min(view.width, 16384) / (2*half)
    targets = []
    for code in range(16):
        # Two horizontal octree digits. Strip the vertical bit at lookup.
        a, b = divmod(code, 4)
        x = cx + ((a & 1)*2 + (b & 1) - 1.5) * w/4
        y = cy + ((a >> 1)*2 + (b >> 1) - 1.5) * h/4
        fwd, right = x*sy + y*cyaw, x*cyaw - y*sy
        depth = fwd*cp - view.agl*sp
        if depth <= 0:
            continue
        up = -view.agl*cp - fwd*sp
        u = (right*cr - up*sr) / (depth * half)
        v = (up*cr + right*sr) / (depth * height)
        if abs(u) > 1 or abs(v) > 1:
            continue
        span = min(w, h)*pixels / (4*max(1, math.hypot(x, y, view.agl)))
        if span >= REFINE_PIXELS:
            targets.append((u*u + v*v + REFINE_PIXELS/span, code))
    return tuple(code for _, code in sorted(targets))


def _lens_focus(view, far, keys, ranked, priorities):
    """Keep the two broadest views and follow the sightline within four picks.

    A nearer street can cover more ground samples than the actual subject.
    Aim through the centre at facade and street height. Only use candidates
    already inside the visibility, reach and projected-area limits.
    """
    if len(ranked) <= 4 or view.pitch >= 0:
        return ranked[:4]
    slope = math.tan(math.radians(-view.pitch))
    if slope*far < view.agl-FACADE_HEIGHT or slope <= 0:
        return ranked[:4]
    # A shallow sightline through an upper floor can reach the ground
    # kilometres beyond the subject. As the ground view widens from
    # 0.8 to one ordinary cell, stop trading prominent surfaces for
    # weak guesses. Allow a close tie with the fourth choice.
    width = 2*view.agl*math.tan(math.radians(view.fov/2))/slope
    caution = min(1., max(0., (width/(STEP*DEG)-.8)/.2))
    minimum = .9*caution*priorities[3]
    angle = math.radians(view.heading)
    east, north = axes(view.lat)
    targets = set()
    for height in (FACADE_HEIGHT, 0.):
        distance_m = (view.agl-height)/slope
        if 0 < distance_m <= far:
            lat = view.lat + distance_m*math.cos(angle)/north
            lon = view.lon + distance_m*math.sin(angle)/east
            targets.add(Cell.at(lat, lon).ident)
    # The footprint calculation already excludes the polar caps.
    keep = list(ranked[:2])
    for i, index in enumerate(ranked[2:], 2):
        if priorities[i] < minimum:
            break
        if keys[index] in targets:
            keep.append(index)
            if len(keep) == 4:
                break
    for index in ranked[2:4]:
        if len(keep) < 4 and index not in keep:
            keep.append(index)
    return keep


def _has_horizon(view, far):
    return view.agl >= 0 and abs(view.lat) <= 74 and far >= 2.5*MERGE_M


def _ordinary(view, far, keys, widths, retained):
    """Split a horizon block at its last corner, gather it at its first.

    Use the same latitude scale as horizon() for all sixteen cells. A saved
    file is not a reason to start the exchange. A part already on display
    is a reason to finish it, even on the way out.
    """
    row, col = keys >> 18, (keys & 65535) >> 2
    metres = DEG*math.cos(math.radians(view.lat))
    x = np.abs(((col+.5)*widths-view.lon) % 360 - 180)*metres
    y = np.abs((row+.5)*(4*STEP)-90-view.lat)*DEG
    dx, dy = widths*metres/2, 2*STEP*DEG
    inside = np.hypot(x+dx, y+dy) <= far
    touched = np.hypot(np.maximum(0., x-dx), np.maximum(0., y-dy)) <= far
    if retained:
        # Includes L15 groups and quarters. A part waiting under its L14
        # parent has not taken over yet.
        opened = {above(k)[-1] for k in retained if above(k)}
        opened.difference_update(retained)
        if opened:
            tops = (2 << 32) | (row << 16) | col
            inside |= touched & np.isin(tops, np.fromiter(opened, np.int64), kind="sort")
    return inside, touched


def select(view, options, previous=None, retained=(), synthetic=False, merging=False):
    if not view.moving:
        return ()
    near, far = options.near_m, options.far_m
    if view.agl < 0:
        near, far = min(1500, near), min(4000, far)
    margin = max(500, far*.15)
    radius = far+max(margin, 4*STEP*DEG) if _has_horizon(view, far) else far+margin
    keys, lat, lon, scale, dx = _grid(Cell.at(view.lat, view.lon), radius)
    x = ((lon - view.lon + 180) % 360 - 180) * scale
    y = (lat - view.lat) * DEG
    dy = STEP * DEG * .5
    closest = np.hypot(np.maximum(0, np.abs(x) - dx), np.maximum(0, np.abs(y) - dy))
    heading = math.radians(view.heading)
    s, c = math.sin(heading), math.cos(heading)
    forward = x*s + y*c
    side = abs(x*c - y*s)
    # Footprint intersection with the forward sector. A downward view includes
    # the camera nadir, even if the aircraft is many kilometres away.
    angle = math.radians(min(89, view.fov/2 + 4))
    spread = np.hypot(dx, dy)
    visible = (forward >= -spread) & (side*math.cos(angle) <= forward*math.sin(angle) + spread)
    inner = min(near, 1500)
    if view.pitch < -40:
        inner = min(far, max(inner, max(0, view.agl)*math.tan(angle)))
    flag = 0x80000000 if synthetic else 0
    if flag:
        keys = keys | flag
    old = np.isin(keys, np.fromiter(retained, np.int64), kind="sort") if retained else False
    inside = (closest <= inner) | visible
    # Distant land costs a few small packets for the whole circle. Have it in
    # place before the camera turns there. At unknown height stay close.
    around = merging and not synthetic and view.agl >= 0 and abs(view.lat) <= 75
    if around and _has_horizon(view, far):
        eligible, _ = _ordinary(view, far, keys, 8*dx/scale, retained)
    else:
        eligible = ((closest <= far) & (inside | around)) | (old & (closest <= far+margin))
    ids = np.flatnonzero(eligible)
    if not len(ids):
        return ()
    x0, y0, speed = _lookahead(view, previous, near)
    x, y = x[ids], y[ids]
    ahead = np.hypot(x-x0, y-y0)
    distance_m = np.hypot(x, y)
    d = closest[ids]
    slant = np.hypot(d, max(view.agl, 0))
    score = .65*distance_m + .35*ahead
    # At a four-cell corner the nearest centre can be behind the camera.
    # Favour both sides of the footprint under the centre of a low view.
    # Keep this a bounded ordering hint, never a visibility or removal test.
    if 0 <= view.agl < 1200 and view.width and view.height and view.pitch <= 10:
        height = view.agl - min(20., view.agl*.5)
        sight = min(750., height/math.tan(math.radians(max(8., min(89., -view.pitch)))))
        error = np.hypot(np.maximum(0, np.abs(x-s*sight) - dx[ids]),
                         np.maximum(0, np.abs(y-c*sight) - dy))
        radius = min(240., max(70., sight*math.tan(angle)*.65))
        score -= np.maximum(0., 1-error/radius) * 360.
    # Move the terrain probe towards screens still missing large areas.
    # Keep estimates sparse, independent of far radius and viewport resolution.
    footprint = _footprint(view, far, x0, y0)
    if footprint:
        target = np.fromiter(footprint, dtype=np.int64) | flag
        # The grid wraps at the date line. Only the unique ray keys are sorted.
        index = np.minimum(np.searchsorted(target, keys[ids]), len(target)-1)
        ok = target[index] == keys[ids]
        shares = np.fromiter(footprint.values(), float)[index[ok]]
        # A small visible hole just across the next row should win over
        # another terrain probe or texture upload behind the aircraft.
        score[ok] -= (650.*np.minimum(1., np.sqrt(shares/.08))
                      + 750.*np.minimum(1., shares/.006))
        # A skyline block occupying one thousandth of a settled view
        # can still be thousands of pixels. Rank it before filling the
        # turn buffer. Taper smaller hits and keep the moving corridor.
        if speed < 8:
            score[ok] -= 3300.*np.minimum(1., shares/.001)
    # Keep a nearby ring, favor what is in view, and avoid thrashing a
    # displayed revision merely because the camera crossed a sector boundary.
    score += (~visible[ids]) * np.minimum(2000, distance_m * .75)
    score += (~inside[ids]) * far
    if retained:
        score -= old[ids]*200
    # A long lens can make a distant block larger than one at the gate.
    # Use the actual field of view (the four-degree margin is for culling).
    # Bound the exception to four substantial footprints on a slow camera.
    zoom = np.ones(len(ids))
    if (not synthetic and footprint and 1 <= view.fov <= 20 and view.width
            and 0 <= view.agl < 6000 and speed < 8 and options.max_level >= 18):
        lens = min(16., math.tan(math.radians(20))/math.tan(math.radians(view.fov/2)))
        field = np.zeros(len(ids))
        field[ok] = shares
        zoomed = np.flatnonzero((field >= .005) & visible[ids] & (d <= far)
                                & (d > near) & (slant <= near*lens))
        # Prefer large projected areas with a modest range penalty. A
        # narrow ground ray may otherwise sharpen every street to the horizon.
        priority = field[zoomed]/np.maximum(near, slant[zoomed])
        order = np.argsort(-priority, kind="stable")
        focus = _lens_focus(view, far, keys[ids], zoomed[order], priority[order])
        zoom[focus] = lens
        score[focus] -= d[focus]*(1.-1./lens) + np.minimum(1200., field[focus]*18000.)
    cap = options.max_cells if view.agl >= 0 else min(60, options.max_cells)
    order = np.argsort(score, kind="stable")
    if len(ids) > cap:
        # Distant cells share a model with their neighbours. See merge().
        parts = np.ones(len(ids))
        if around:
            parts[d >= MERGE_M*1.3] = 1/4
            parts[d >= MERGE_M*2.3] = 1/16
        order = order[np.cumsum(parts[order]) <= cap]
    # Screen-space width informs texture cost. Do not re-encode an existing
    # object when the projected width moves across this boundary.
    pixels = max(640, min(view.width, 16384)) / (2*math.tan(angle))
    projected = 2*spread[ids]*pixels/np.maximum(1, slant)
    # 19 refines selected branches of a normal level-18 object.
    detail = ((options.max_level in (18, 19, 20, 21, 22)) & (0 <= view.agl < 6000) &
              ((d <= near) | (zoom > 1)) & (projected >= 70) & inside[ids])
    # Keep the original coarse picks and their order. Restrict only new
    # upgrades in the all-around ring, without unloading existing detail.
    if detail.any():
        detail &= _detail_sector(view, angle, forward[ids], side[ids], spread[ids], d)
    # Spend four times the texture bytes only where the projected footprint
    # exceeds the smaller atlas. Existing revisions are never re-fetched for it.
    texture = np.where(detail, np.where((projected > 1024) | (zoom > 1), 2048, 1024), 512)
    if speed > 1:
        along = (x*x0+y*y0) / max(1, math.hypot(x0, y0))
        remaining = np.maximum(0, (along + np.where(detail, near, far) + spread[ids])/speed)
    else:
        remaining = np.full(len(ids), np.inf)
    # While crossing a district, preserve decoded surfaces for buildings
    # the camera is about to reach. In a downward view an unseen distant
    # 1K upgrade can otherwise displace two visible blocks before arrival.
    # A few rays can graze a cell well before it enters the frame. Wait for
    # half the significant-area threshold before a distant, cold 1K upgrade.
    # Keep coarse coverage, local returns and all close or stationary detail.
    top = math.tan(math.radians(view.fov/2))
    roll = math.radians(view.roll)
    top *= abs(math.sin(roll)) + abs(math.cos(roll))*view.height/max(1, view.width)
    descending = bool(footprint and speed >= 8 and view.pitch + math.degrees(math.atan(top)) < -1.)
    upgrade_radius = max(900., 8.*speed, view.agl)
    values = zip(keys[ids[order]].tolist(), detail[order].tolist(), texture[order].tolist(),
                 d[order].tolist(), score[order].tolist(), remaining[order].tolist(), zoom[order].tolist(),
                 visible[ids[order]].tolist())
    return tuple(Pick(Cell((key >> 16) & 0x7fff, key & 65535), key, 18 if high else 16,
                      size, meters, rank, seconds, footprint.get(key ^ flag, 0.),
                      descending and size == 1024 and meters > upgrade_radius
                      and footprint.get(key ^ flag, 0.) < .0005, view_, lens)
                 for key, high, size, meters, rank, seconds, lens, view_ in values)


def merge_scale(view, zoned):
    """Pixels per radian that decide how far away areas merge: in the lens, elsewhere."""
    width = max(640, min(view.width, 16384))
    lens = width / (2*math.tan(math.radians(view.fov/2)))
    if not zoned:
        return lens, lens
    # Without this limit, a look through a narrow lens takes apart every area
    # around the camera. That is a thousand models that nobody sees.
    wide = width / (2*math.tan(math.radians(WIDE_FOV/2)))
    return lens if view.fov < ZOOM_FOV else wide, wide


def outward(view, options, zone, retained=(), room=math.inf, still=False, previous=None, reach=GROW, close=(),
            most=math.inf):
    """All scenery around the aircraft, nearest first, whichever way the camera looks.

    room is the graphics memory for close models past the ordinary reach, and
    reach how far these go at present. Those in close are there already.
    most is the graphics memory for all close models. On a small card not even
    the ordinary reach fits, and the land further out matters more.
    still means that nothing passes by, as in a pause.
    """
    near, far = options.near_m, options.far_m
    if view.agl < 0:
        near, far = min(1500, near), min(4000, far)
    margin = max(500, far*.15)
    radius = far+max(margin, 4*STEP*DEG) if _has_horizon(view, far) else far+margin
    keys, lat, lon, scale, dx = _grid(Cell.at(view.lat, view.lon), radius)
    x = ((lon - view.lon + 180) % 360 - 180) * scale
    y = (lat - view.lat) * DEG
    dy = STEP * DEG * .5
    closest = np.hypot(np.maximum(0, np.abs(x) - dx), np.maximum(0, np.abs(y) - dy))
    old = np.isin(keys, np.fromiter(retained, np.int64), kind="sort") if retained else np.zeros(len(keys), bool)
    ordinary = None
    if _has_horizon(view, far):
        ordinary, touched = _ordinary(view, far, keys, 8*dx/scale, retained)
        ids = np.flatnonzero(touched)
        ordinary = ordinary[ids]
    else:
        ids = np.flatnonzero((closest <= far) | (old & (closest <= far+margin)))
    if not len(ids):
        return (), 0.
    x, y, dx, d, keys, old = x[ids], y[ids], dx[ids], closest[ids], keys[ids], old[ids]
    metres = zone.metres(x, y, dx, dy)
    heading = math.radians(view.heading)
    s, c = math.sin(heading), math.cos(heading)
    forward, side = x*s + y*c, abs(x*c - y*s)
    angle = math.radians(min(89, view.fov/2 + 4))
    spread = np.hypot(dx, dy)
    seen = (forward >= -spread) & (side*math.cos(angle) <= forward*math.sin(angle) + spread)
    if view.pitch < -40:
        seen |= d <= max(0, view.agl)*math.tan(angle)
    slant = np.hypot(d, max(view.agl, 0))
    # The picture comes first within its surroundings. It never replaces them.
    score = metres*np.where(seen, 1., UNSEEN) - old*200.
    x0, y0, speed = _lookahead(view, previous, near)
    footprint = _footprint(view, far, x0, y0)
    share = np.zeros(len(ids))
    if footprint:
        target = np.fromiter(footprint, dtype=np.int64)
        index = np.minimum(np.searchsorted(target, keys), len(target)-1)
        found = target[index] == keys
        share[found] = np.fromiter(footprint.values(), float)[index[found]]
    # A long lens can make a distant block larger than one at the gate.
    zoom = np.ones(len(ids))
    if (footprint and 1 <= view.fov <= 20 and view.width and 0 <= view.agl < 6000
            and (speed < 8 or still) and options.max_level >= 18):
        lens = min(16., math.tan(math.radians(20))/math.tan(math.radians(view.fov/2)))
        zoomed = np.flatnonzero((share >= .005) & seen & (d <= far) & (d > near) & (slant <= near*lens))
        priority = share[zoomed]/np.maximum(near, slant[zoomed])
        order = np.argsort(-priority, kind="stable")
        focus = _lens_focus(view, far, keys, zoomed[order], priority[order])
        zoom[focus] = lens
        score[focus] = np.minimum(score[focus], metres[focus]/lens)
    cap = options.max_cells if view.agl >= 0 else min(60, options.max_cells)
    chosen, whole = np.ones(len(ids), bool), float(metres.max())+1.
    if len(ids) > cap:
        # Distant cells share a model with their neighbours. See merge().
        parts = np.ones(len(ids))
        # By distance alone. The picture may only change the order below.
        order = np.argsort(metres - old*200., kind="stable")
        if view.agl >= 0 and abs(view.lat) <= 75:
            pixels = np.where(seen, *merge_scale(view, True))
            for level, floor in ((15, MERGE_M), (14, 2*MERGE_M)):
                limit = np.maximum(floor, STEP*DEG*(1 << 16-level)*pixels/MERGED_TEXTURE)
                parts[d >= limit*1.3] = 1/4 ** (16-level)
            # A shared model keeps only the tallest buildings, see low_sheets(). In Mexico City
            # nine of ten were empty, and their parts full. As many as fit keep one of their own.
            total = np.arange(len(ids)) + np.cumsum(parts[order][::-1])[::-1]
            count = int(np.searchsorted(total, ROOM*cap, "right"))
            parts[order[:count]] = 1
            if count < len(ids):
                whole = float(metres[order[count]])
        if ordinary is None:
            chosen[order[np.cumsum(parts[order]) > cap]] = False
        else:
            # The model of a whole block waits for all sixteen cells. Part of
            # them would never show and keep it waiting for ever.
            _, first, block = np.unique((keys & 0xfffcfffc)[order], return_index=True, return_inverse=True)
            # The one with the aircraft comes before any that is there already.
            first[block[np.flatnonzero(order == metres.argmin())[0]]] = -1
            ranked = np.argsort(first, kind="stable")
            fits = np.cumsum(np.bincount(block, parts[order])[ranked]) <= cap
            fits[0] = True
            paid = np.empty(len(first), bool)
            paid[ranked] = fits
            chosen[order] = paid[block]
    order = np.argsort(score, kind="stable")
    order = order[chosen[order]]
    pixels = max(640, min(view.width, 16384)) / (2*math.tan(angle))
    wide = min(pixels, max(640, min(view.width, 16384)) / (2*math.tan(math.radians(WIDE_FOV/2+4))))
    projected = 2*spread*np.where(seen, pixels, wide)/np.maximum(1, slant)
    detail = np.zeros(len(ids), bool)
    texture = np.full(len(ids), 512)
    if options.max_level >= 18 and 0 <= view.agl < 6000:
        # What is not wanted yet costs a sixteenth as part of a merged area.
        grown = metres <= near*reach
        if close:
            grown |= (metres <= near*GROW) & np.isin(keys, np.fromiter(close, np.int64), kind="sort")
        detail = (grown | (zoom > 1)) & (projected >= 70) & ((d <= far) | old)
        # A thin town needs its close model while the ordinary ring is
        # still growing. Charge it against the same texture and place limits.
        order_m = metres
        if isinstance(retained, dict):
            towns = [key for key, row in retained.items() if getattr(row, "town_faces", 0)]
            if towns:
                thin = seen & (d <= min(far, TOWN_REACH)) & np.isin(keys, towns, kind="sort")
                detail |= thin
                order_m = np.where(thin, d*.25, metres)
        sharp = (projected > 1024) | (zoom > 1)
        cost = np.where(sharp, DETAIL_BYTES[2048], DETAIL_BYTES[1024])
        # Past the ordinary reach, the nearest ones that fit.
        inner = np.flatnonzero(detail & (metres <= near) & (zoom == 1))
        if cost[inner].sum() > most:
            there = np.isin(keys, np.fromiter(close, np.int64), kind="sort") if close else np.zeros(len(keys), bool)
            inner = inner[np.argsort(metres[inner] - there[inner]*200., kind="stable")]
            detail[inner[np.cumsum(cost[inner]) > most]] = False
        room = min(room, most-cost[inner].sum())
        outer = np.flatnonzero(detail & (metres > near) & (zoom == 1))
        outer = outer[np.argsort(order_m[outer], kind="stable")]
        detail[outer[np.cumsum(cost[outer]) > room]] = False
        detail[outer[int(OUTER_CELLS*cap):]] = False
        texture = np.where(detail, np.where(sharp, 2048, 1024), 512)
    if speed > 1 and not still:
        along = (x*x0+y*y0) / max(1, math.hypot(x0, y0))
        remaining = np.maximum(0, (along + np.where(detail, near, far) + spread)/speed)
    else:
        remaining = np.full(len(ids), np.inf)
    if ordinary is not None:
        # A close model ahead of the aircraft can legitimately reach the
        # edge. Give it its entire block, never just the selected cell.
        ahead = detail & ~ordinary & chosen
        if ahead.any():
            blocks = keys & 0xfffcfffc
            ordinary |= np.isin(blocks, blocks[ahead], kind="sort")
        order = order[ordinary[order]]
    columns = (keys, detail, texture, d, score, remaining, share, seen, zoom, metres)
    return tuple(Pick(Cell(key >> 16, key & 65535), key, 18 if high else 16, size, gap, rank, seconds,
                      part, False, view_, lens, count)
                 for key, high, size, gap, rank, seconds, part, view_, lens, count
                 in zip(*(column[order].tolist() for column in columns))), whole


def _area_key(cell, level):
    """cell.parent(level).ident for merged levels, without making that cell."""
    up = cell.level-level
    return 16-level << 32 | cell.row >> up << 16 | cell.col >> up


def _merged(area, level, near, group):
    zone = min(p.zone for p in group)
    score = min(p.score for p in group)
    if zone >= 0:
        # As much traffic as one cell, for four or sixteen times the ground.
        score = min(p.score*(1 << 16-p.cell.level) for p in group)/(1 << 16-level)
    return Pick(area, area.ident, level, 512, near, score,
                max(p.remaining_s for p in group), sum(p.share for p in group),
                seen=any(p.seen for p in group), zone=zone)


def merge(view, picks, ready=(), local=(), parked=lambda key, level: False, full=False, closer=1., whole=0.):
    """Replace groups of distant coarse picks by 2 x 2 and 4 x 4 areas.

    Only where at least two downloads are saved. Keep every ordinary model
    that is already shown or saved, and keep a shown area until the camera
    is clearly inside its limit. Returns the picks and the parts of each area.

    full: too many ordinary models. Merge those outside the picture again.
    closer: part of the usual distance. Below 1 there is no memory for all of
    the land otherwise. Then models in the picture have to merge as well.
    whole: up to this far out, each area keeps a model of its own.
    """
    parts = {}
    if abs(view.lat) > 75:
        return picks, parts
    zoned = any(p.zone >= 0 for p in picks[:1])
    scales = merge_scale(view, zoned)
    kept, left = [], []
    for p in picks:
        (left if p.level == 16 and p.distance >= .85*MERGE_M else kept).append(p)
    if len(left) < 2:
        return picks, parts
    metres = DEG*math.cos(math.radians(view.lat))
    # Close models reach past the merging distance. Their area stays apart as a
    # whole, or the merged model and the close one would replace each other.
    reserved = {_area_key(p.cell, level) for p in kept for level in (15, 14)} if zoned else ()
    whole *= closer
    for level, floor in ((15, MERGE_M), (14, 2*MERGE_M)):
        groups = {}
        for p in left:
            groups.setdefault(_area_key(p.cell, level), []).append(p)
        left = []
        for key, group in groups.items():
            area = Cell.of(key)
            shown = key in ready
            lat, lon, width, height = area.frame
            width, height = width*metres, height*DEG
            near = math.hypot(max(0., abs(wrap(lon-view.lon))*metres - width/2),
                              max(0., abs(lat-view.lat)*DEG - height/2))
            seen = any(p.seen for p in group)
            limit = max(floor, max(width, height)*scales[not seen]/MERGED_TEXTURE*closer)
            held = [p.key in ready for p in group]
            again = not shown and (closer < 1 or full and not seen)
            missing = sum(not known and (p.key, p.cell.level) not in local for p, known in zip(group, held))
            if (near < (.85*limit if shown else limit) or key in reserved or parked(key, level)
                    or min(p.zone for p in group) < (.85*whole if shown else whole)
                    or (all(held) if shown else not again and (any(held) or missing < 2))):
                left += group
                continue
            smallest = [q for p in group for q in parts.pop(p.key, (p,))]
            parts[key] = smallest
            left.append(_merged(area, level, near, group))
    if not parts:
        return picks, parts
    return tuple(sorted(kept+left, key=lambda p: p.score)), parts


@lru_cache(maxsize=2)
def _ring(centre, radius):
    """All 2.4 km areas with a part inside the radius of this area."""
    lat, lon = centre.lat, centre.lon
    areas = set()
    steps = math.ceil(radius/(DEG*centre.height))+1
    for dy in range(-steps, steps+1):
        a = lat+dy*centre.height
        if abs(a) > 75:
            continue
        width = Cell.at(a, lon).parent(14).width
        count = math.ceil(radius/(DEG*math.cos(math.radians(a))*width))+1
        areas.update(Cell.at(a, wrap(lon+dx*width)).parent(14) for dx in range(-count, count+1))
    return tuple(areas)


def land(at, far, most=0):
    """All the land that a flight from here shows first, nearest first.

    The same areas that merge() and horizon() choose for an ordinary lens. With room
    for most models none of them share, or else as if there were room for few.
    """
    metres = DEG*math.cos(math.radians(at[0]))
    if abs(at[0]) > 74:
        return ()
    found = []
    share = math.pi*far*far > most*(STEP*metres)*(STEP*DEG)

    def visit(area):
        near = math.hypot(max(0., abs(wrap(area.lon-at[1]))*metres - area.width*metres/2),
                          max(0., abs(area.lat-at[0])*DEG - area.height*DEG/2))
        horizon = area.level == 14 and far >= 2.5*MERGE_M
        if near > (far*HORIZON if horizon else far):
            return
        if horizon and math.hypot((abs(wrap(area.lon-at[1]))+area.width/2)*metres,
                                  (abs(area.lat-at[0])+area.height/2)*DEG) > far:
            found.append((near, area))
            return
        limit = {14: 2*MERGE_M, 15: MERGE_M}.get(area.level, 0.)*1.02
        if near >= (limit if share or not limit else far):
            found.append((near, area))
        else:
            for i in range(4):
                visit(Cell(area.row*2+(i >> 1), area.col*2+(i & 1), area.level+1))

    for area in _ring(Cell.at(*at).parent(14), far*HORIZON):
        visit(area)
    found.sort(key=lambda item: item[0])
    return tuple(area for _, area in found)


def horizon(view, options, picks, retained=(), zone=None):
    """Whole areas past the far distance, so that the land never just ends."""
    if not _has_horizon(view, options.far_m):
        return ()
    far, end = options.far_m, options.far_m*HORIZON
    known = {above(p.key)[-1] if above(p.key) else p.key for p in picks}
    metres = DEG*math.cos(math.radians(view.lat))
    angle = math.radians(min(89, view.fov/2+8))
    result = []
    for area in _ring(Cell.at(view.lat, view.lon).parent(14), end):
        key = area.ident
        if key in known:
            continue
        lat, lon, width, height = area.frame
        x, y = wrap(lon-view.lon)*metres, (lat-view.lat)*DEG
        near = math.hypot(max(0., abs(x)-width*metres/2), max(0., abs(y)-height*DEG/2))
        if near > end*(1.1 if key in retained else 1.):
            continue
        if near <= far:
            # On approach the last corner sets the distance for the handoff.
            # Keep the zone priority tied to the actual footprint throughout.
            # Inside, only a block without any cell of its own gets here.
            near = math.hypot(abs(x)+width*metres/2, abs(y)+height*DEG/2)
        seen = abs(wrap(math.degrees(math.atan2(x, y))-view.heading)) <= math.degrees(angle)
        count = zone.around(area)+far if zone else -1.
        # Sixteen cells at the price of one, but so far away that half of that counts.
        result.append(Pick(area, key, 14, 512, near, .5*count*(1. if seen else UNSEEN) if zone else
                           near*(1. if seen else 2.)+far, math.inf, seen=seen, zone=count))
    result.sort(key=lambda p: p.score)
    return tuple(result)


class Planner:
    def __init__(self, merging=False, zoned=False):
        self.merging = merging
        self.zoned = zoned and ZONED
        self.zone = None
        self.last = self.options = self.previous = None
        self.picks = ()
        self.whole = 0.  # Metres up to which no areas share a model.
        self.footprint_changed = False
        self.when = 0
        self.forecasting = False
        self.last_motion = 0.
        self.speed = 0.
        self.reach = GROW

    def update(self, v, options, now, retained, synthetic=False, room=math.inf, reach=GROW,
               kept=lambda: ((), math.inf)):
        """kept() gives the last two arguments of outward(). It is only asked for a new plan."""
        if not v.moving:
            self.previous = self.last = None
            return False
        prev = self.last
        # An external camera can accelerate or stop with no change in
        # aircraft speed. Drop a stale forecast after a short settled view
        # even when the last camera position is still within the 50 m band.
        if v is not self.previous:
            _, _, speed = _lookahead(v, self.previous, options.near_m)
            still = self.zoned and v.flags & 2
            self.speed = 0. if still else speed
            if speed >= 8 and not still:
                self.last_motion = now
            forecast = self.speed >= 8 or (self.forecasting and now-self.last_motion < .6)
        else:
            forecast = self.forecasting
        moving = v.speed > 1 or (prev and (prev.lat != v.lat or prev.lon != v.lon))
        # At street height a 40 m pan can move an entire block off
        # screen. Scale the idle camera's hysteresis with height, preserving
        # the wider flight corridor and a floor for ordinary head motion.
        horizontal, vertical = 50., 75.
        if prev and not forecast and options.max_level >= 19 and min(v.agl, prev.agl) >= 0:
            height = min(v.agl, prev.agl)
            horizontal = min(horizontal, max(10., height*.2))
            vertical = min(vertical, max(10., height*.25))
        self.footprint_changed = (
            not prev or v.epoch != prev.epoch or options != self.options or
            distance(v.lat, v.lon, prev.lat, prev.lon) > horizontal or
            abs(wrap(v.heading-prev.heading)) > min(5., v.fov*.25)
            or abs(v.pitch-prev.pitch) > min(5., v.fov*.25) or
            abs(wrap(v.roll-prev.roll)) > 5 or
            abs(v.fov-prev.fov) > min(2., v.fov*.2) or abs(v.altitude-prev.altitude) > vertical or
            abs(v.width-prev.width) > max(64, prev.width*.05) or
            abs(v.height-prev.height) > max(64, prev.height*.05) or
            abs(v.agl-prev.agl) > vertical or
            (0 <= v.agl < 6000) != (0 <= prev.agl < 6000)
            or (self.zoned and moved(prev, v)))
        dirty = (self.footprint_changed or reach != self.reach or forecast != self.forecasting or
                 abs(v.speed-prev.speed) > 10 or (v.speed >= 8) != (prev.speed >= 8) or
                 (moving and now-self.when > 10))
        if dirty:
            if self.zoned:
                self.zone = Zone.of(v)
                self.picks, self.whole = outward(v, options, self.zone, retained, room, bool(v.flags & 2),
                                                 self.previous, reach, *kept())
            else:
                self.picks = select(v, options, self.previous, retained, synthetic, self.merging)
            self.last, self.options, self.when, self.reach = v, options, now, reach
            self.forecasting = forecast
        self.previous = v
        return dirty


def screen(view, cell, east, south, z):
    """Project local points given a vertical displacement from the camera."""
    w, h = cell.size
    x = east + wrap(cell.lon-view.lon)*w/cell_width(cell.row)
    y = (cell.lat-view.lat)*h/STEP - south
    yaw, pitch, roll = map(math.radians, (view.heading, view.pitch, view.roll))
    forward = x*math.sin(yaw) + y*math.cos(yaw)
    right = x*math.cos(yaw) - y*math.sin(yaw)
    depth = forward*math.cos(pitch) + z*math.sin(pitch)
    up = z*math.cos(pitch) - forward*math.sin(pitch)
    half = math.tan(math.radians(view.fov/2))
    scale = np.maximum(1., depth)*half
    u = (right*math.cos(roll) - up*math.sin(roll))/scale
    v = (up*math.cos(roll) + right*math.sin(roll))/scale * view.width/view.height
    distance = np.sqrt(x*x + y*y + z*z)
    span = min(w, h)*min(view.width, 16384)/(8*half*np.maximum(1., distance))
    return depth, u, v, distance, span


def wall_view(view, pick, samples):
    """Find out-of-view walls and one useful middle-distance L19 region.

    The geometry was already clipped to the airport. A ground-plane ray
    landing inside this cell need not intersect any of its buildings.
    The output is a scheduling hint only. It never removes a model.
    """
    if (samples is None or not samples.size or samples.shape[1] < 8 or not view
            or not view.width or not view.height or view.agl < 20 or view.agl > 1200
            or pick.cell.row in (0, NROWS-1)):
        return False, ()
    code, _, east, south, altitude, area = samples
    depth, u, v, _, span = screen(view, pick.cell, east, south, altitude-view.altitude)
    near = (depth > 1) & (np.abs(u) <= 1.15) & (np.abs(v) <= 1.15)
    if not near.any():
        return True, ()
    if (pick.level != 18 or pick.texture != 2048 or not 350 < pick.distance <= 1200
            or pick.share < .01):
        return False, ()
    # Give one footprint to a bank of visible walls just behind the
    # foreground when its L18 chart approaches the normal screen threshold.
    valid = near & (u*u+v*v < .85) & (span >= REFINE_PIXELS*.75)
    if valid.sum() < 4:
        return False, ()
    ids = code[valid].astype(int)
    weight = area[valid]/(depth[valid]*(1+u[valid]**2+v[valid]**2))**2
    ranks = np.bincount(ids, weight, minlength=16)
    ranks[np.bincount(ids, minlength=16) < 4] = 0
    return False, (int(ranks.argmax()),) if ranks.any() else ()


def surface_targets(view, pick, samples, fallback):
    return surface_projection(view, pick, samples, fallback)[:2]


def surface_projection(view, pick, samples, fallback, max_level=20):
    """Score visible raised surfaces at close range, keeping distant cell ranks."""
    if (samples is None or not samples.size or pick.texture != 2048 or pick.level != 18
            or pick.distance > 350 or not view.width or not view.height or view.agl < 0
            or pick.cell.row in (0, NROWS-1)):
        return fallback, (), 20
    cell = pick.cell
    code, quadrant, east, south, altitude, area = samples
    depth, u, v, distance, span = screen(view, cell, east, south, altitude-view.altitude)
    visible = (depth > 1) & (np.abs(u) <= 1) & (np.abs(v) <= 1) & (span >= REFINE_PIXELS)
    if not visible.any():
        return fallback, (), 20
    # Keep distant samples in the comparison. Discarding them first
    # wrongly promoted nearer walls at the edge of long, shallow views.
    centre = np.where(visible, u*u+v*v, np.inf).argmin()
    if distance[centre] > 350:
        return fallback, (), 20
    score = area / ((1 + u*u + v*v)*np.maximum(depth, 20))**2
    weights = np.bincount(code[visible].astype(int), score[visible], minlength=16)
    ranked = tuple(int(i) for i in np.argsort(-weights, kind="stable") if weights[i])
    focus = tuple(dict.fromkeys(ranked + fallback))
    # At most one L19 quadrant can earn L20. Require at least 512 projected
    # pixels across that quadrant and a surface near the centre of the view.
    close = visible & (code == focus[0]) & (span >= 1024) & (u*u+v*v < .65)
    if not close.any():
        return focus, (), 20
    areas = np.bincount(quadrant[close].astype(int), score[close], minlength=4)
    digit = int(areas.argmax())
    reach = 20
    if max_level > 20:
        # A wall can stay in the same L20 quadrant through a long approach.
        # This only authorizes a warm reprojection. Exact visible faces must
        # still earn the higher level before the receiver can start a request.
        pixels = span[close & (quadrant == digit)].max(initial=0.)
        for level, required in CLOSE_PIXELS.items():
            if max_level >= level and pixels >= required:
                reach = level
    return focus, (focus[0], digit), reach
