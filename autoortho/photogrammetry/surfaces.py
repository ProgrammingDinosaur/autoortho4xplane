"""Local repairs after terrain and exclusion tests. Never move an X/Z coordinate."""
import numpy as np
from PIL import Image, ImageDraw

from . import native


GROUND = 1.6
# A coarse source surface wanders metres around the real street and cuts the
# terrain at a flat angle. Up to this height it is ground, by source level.
FLOOR = {14: 4., 15: 3.6, 16: 3.2, 17: 2.8, 18: 2.4}
# It also blends the streets with the roofs, so its lowest parts are higher than
# the street and the fit sinks the whole town. By source level, measured on the
# same ground at several levels. Only for merged areas, which are never seen from
# close by. A nearer model would visibly drop when its finer version arrives.
RAISE = {14: 2.5, 15: 1.6}
# That is not enough. Low houses and trees melt into one sheet a few metres up.
# Over Paris such sheets hid 60 % of the ground. On a hillside, both surfaces
# part by tens of metres over whole ridges. So a coarse surface has to stand
# out this much from the lowest one nearby. Anything else only hides the
# simulator's own terrain and its sharper imagery. By source level.
STAND = {14: 25., 15: 15., 16: 6.}
HOUSES = {16: 4.}  # The same on level ground.
NEARBY = {14: 250., 15: 160., 16: 120.}  # In metres, by the size of the area.
LEVEL_GROUND, HILLSIDE = .03, .08  # Slopes from level ground to a hill in full.
# Height alone does not tell a tower from a ridge that the source has 40 m too
# high. In a recorded flight, nine tenths of what was left on the hills was
# bare ground. So from this part of a hill on, only what has walls stays:
# faces steeper than 60 degrees as high as STAND, on more than one side.
WALLED, STEEP, ONE_SIDED = .25, .5, .6
# How far the source can be off on a slope: this part of the height difference
# of the terrain within some 90 m around. In rock steeper than CLIFF, over that
# distance, nobody builds. In Rio a third of Sugarloaf hung in the air.
ERROR, AROUND, CLIFF = .4, 86., .5
DRIFT = 1.5  # Times STAND. The most that a coarse surface can be too high on level ground.
CLEARANCE = 3.
HILL_CLEARANCE = 10.  # Metres above the simulator's ground on a coarse hillside.
MAX_GROUPS = 48


def hillside(cell, terrain):
    """How much of a hill there is at each terrain knot, 0 to 1, and how far the source can be off there.

    None on level ground. A quarter uses the knots of its whole area.
    """
    width = round(len(terrain.heights)**.5)
    if width < 5:
        return None
    h = np.asarray(terrain.heights, float).reshape(width, width)
    # Over some 300 m, so that an embankment in a flat city is no hill.
    step = np.asarray(cell.size)/terrain.place[2]/(width-1)
    n = max(1, round(150./step[0]))
    i = np.arange(width)
    lo, hi = np.maximum(i-n, 0), np.minimum(i+n, width-1)
    slope = np.hypot((h[:, hi]-h[:, lo])/((hi-lo)*step[0]), ((h[hi]-h[lo])/((hi-lo)*step[1])[:, None]))
    share = np.clip((slope-LEVEL_GROUND)/(HILLSIDE-LEVEL_GROUND), 0., 1.)
    if not share.any():
        return None
    n = max(1, round(AROUND/step[0]))
    p = np.pad(h, n, mode="edge")
    near = np.stack([p[n+i:n+i+width, n+j:n+j+width] for i in range(-n, n+1) for j in range(-n, n+1)])
    relief = near.max(axis=0)-near.min(axis=0)
    return share, np.where(relief > CLIFF*2*n*step.mean(), np.inf, ERROR*relief)


def _connected(corners):
    """One number for all faces that share corners, directly or through others."""
    label = np.arange(corners.max()+1)
    while True:
        lowest, new = label[corners].min(axis=1), label.copy()
        for corner in corners.T:
            np.minimum.at(new, corner, lowest)
        new = new[new]
        if (new == label).all():
            return label[corners[:, 0]]
        label = new


def _built(xyz, faces, ids, need):
    """Faces with walls around them. A step in a hillside has only one side."""
    corners = ids[faces]
    a, b, c = xyz[faces].transpose(1, 0, 2)
    normal = np.cross(b-a, c-a)
    wall = (np.abs(normal[:, 1]) < STEEP*np.linalg.norm(normal, axis=1)) & (np.ptp(xyz[faces][..., 1], axis=1) >= need)
    if not wall.any():
        return wall
    edge = np.zeros(corners.max()+1, bool)
    edge[corners[wall]] = True
    built = wall | edge[corners].all(axis=1)
    group = _connected(corners[built])
    across = normal[built][:, (0, 2)]
    one_way = np.hypot(*(np.bincount(group, n) for n in across.T))
    built[np.flatnonzero(built)[(one_way > ONE_SIDED*np.bincount(group, np.hypot(*across.T)))[group]]] = False
    return built


def _wooded_walls(xyz, faces, ids, height, high, need, green, low):
    """A forest cut can turn a previously walled patch into one airborne side."""
    plants = green(high)
    low[high[plants]] = True
    if not plants.any() or plants.all():
        return
    left = high[~plants]
    # All these faces passed the same test with the forest still in place.
    # Keep supported faces, even a single wall touching a neighbouring roof.
    wall = _built(xyz, faces[left], ids, need[~plants])
    lifted = ~wall & (height[left].min(axis=1) > 5.)
    if not lifted.any():
        return
    # A bridge or a roof may already enter this cell aloft. The original
    # walls must reach grade themselves, not by way of a terrain sheet.
    source = _connected(ids[faces[high]])
    grounded = np.bincount(source, height[high].min(axis=1) <= 5.) > 0
    tips = left[lifted & grounded[source[~plants]]]
    if not len(tips):
        return
    low[tips] = True
    attached = np.zeros(len(ids), bool)
    attached[ids[faces[~low]]] = True
    corners = ids[faces[tips]]
    group = _connected(corners)
    # An isolated horizontal deck is not evidence of a cut wall.
    normal = _normals(xyz[faces[tips]])
    steep = np.abs(normal[:, 1]) < STEEP*np.linalg.norm(normal, axis=1)
    loose = (np.bincount(group, attached[corners].any(axis=1)) == 0) & (np.bincount(group, steep) > 0)
    low[tips] = loose[group]


def _ground(grid, window):
    """Square minimum then maximum. Each square is two one-dimensional passes."""
    pad = window//2
    for op in (np.minimum, np.maximum):
        for _ in range(2):
            extended = np.pad(grid, ((pad, pad), (0, 0)), mode="edge")
            strips = np.lib.stride_tricks.sliding_window_view(extended, window, axis=0)
            grid = op.reduce(strips, axis=-1).T
    return grid


def low_sheets(cell, xyz, faces, above, hill, stand, ids, green=None, part=(0., 0., 1.), *, rugged=False):
    """Coarse faces that are the ground itself, or too low to be more than a blur on it.

    Take the lowest surfaces nearby as the ground, whatever their height above
    the simulator's terrain, and look at what is left on top of them. stand is
    the height each face needs. Finer surfaces need none. hill comes from
    hillside() and ids from positions() of the vertices. green tells which of
    some faces are plants. On a hill they are the forest, which is already in
    the imagery. A quarter can have coarse faces where the source has no finer
    ones. part is its place in the area that hill covers. Only a wholly
    coarse, dry area with sustained relief counts as rugged.
    """
    if cell.level > 16 and hill is not None:
        # A split cell can inherit a buried parent octant. With no coarse
        # surface above grade, the top-down estimate can only cut into
        # fine geometry, e.g. the underside of an overhanging cliff.
        coarse = stand > 0
        if not (above[faces[coarse]] > GROUND).any():
            return coarse

    size = 64
    place = xyz[faces][..., (0, 2)]/cell.size+.5
    height = above[faces]
    mean = np.maximum(height.mean(axis=1), 0.)  # Nothing below the terrain is in view.
    image = Image.new("F", (size, size), 0.)
    draw = ImageDraw.Draw(image)
    # The highest one last. That is what can be seen from above.
    order = np.argsort(mean)
    for corners, value in zip((place[order]*size).reshape(-1, 6).tolist(), mean[order].tolist()):
        draw.polygon(corners, fill=value)
    window = min(size-1, 2*round(NEARBY.get(cell.level, NEARBY[16])/cell.size[0]*size/2)+1)
    ground = _ground(np.asarray(image), window)
    centre = place.mean(axis=1)
    u, v = np.clip((centre*size).astype(int), 0, size-1).T
    base = ground[v, u]
    level = np.ones(len(faces), bool)
    if hill is not None:
        hill, error = hill
        at = centre*part[2]+part[:2]
        i, j = np.clip(np.rint(at*(len(hill)-1)).astype(int), 0, len(hill)-1).T
        level = hill[j, i] <= WALLED
        ridge = level & (stand > 0) & (error[j, i] > stand)
    # Low houses are most of a city, and level ground has little drift to hide.
    stand = np.where(level, np.minimum(stand, HOUSES.get(min(16, cell.level), np.inf)), stand)
    # The roof of a stadium is wider than the window. On level ground the
    # source is never this far off, so that is not the ground.
    base[level] = np.minimum(base[level], DRIFT*stand[level])
    least = stand
    if hill is not None:
        least = np.where(level | (stand <= 0), stand, np.maximum(stand, error[j, i]))
    low = height.max(axis=1)-base < least
    if hill is not None:
        high = np.flatnonzero(~low & (stand > 0) & ~level)
        if len(high):
            need = stand[high]*hill[j[high], i[high]]
            wall = _built(xyz, faces[high], ids, need)
            low[high[~wall]] = True
            if green is not None and wall.any():
                _wooded_walls(xyz, faces, ids, height, high[wall], need[wall], green, low)
        # Opposite slopes cancel at a crest. The local relief can still be
        # much too high for the level-ground cap. Remove only whole, sloping
        # forest patches, never part of a building that crosses the crest.
        if green is not None and (ridge & ~low).any():
            # A crest can extend into a neighbouring level square. Judge the
            # whole patch, including its lower contacts, without cutting it up.
            plateau = level if rugged else ridge
            crest = np.flatnonzero(plateau & ~low)
            corners = ids[faces[crest]]
            group = _connected(corners)
            attached = np.zeros(len(ids), bool)
            attached[ids[faces[~low & ~plateau]]] = True
            wall = _built(xyz, faces[crest], ids, stand[crest])
            tri = xyz[faces[crest]]
            normal = _normals(tri)
            area, up = np.linalg.norm(normal, axis=1), np.abs(normal[:, 1])
            slope = (np.ptp(tri[..., 1], axis=1) >= stand[crest]) & (up > STEEP*area)
            count = np.bincount(group)
            plants = np.bincount(group, green(crest))
            forest = ((plants > count*.5) & (np.bincount(group, wall | ~ridge[crest]) == 0)
                      & (np.bincount(group, slope) > 0))
            if rugged:
                # Cut ends can look like walls. Only override them for continuous
                # sloping canopy, mostly on the ridge and high above the terrain.
                high = height[crest].min(axis=1) > HILL_CLEARANCE
                forest |= ((plants == count) & (np.bincount(group, ridge[crest]) > count*.5)
                           & (np.bincount(group, high) > count*.5)
                           & (np.bincount(group, slope & (up < .95*area)) > 0))
            omit = forest & (np.bincount(group, attached[corners].any(axis=1)) == 0)
            low[crest[omit[group]]] = True
    return low


def hillside_town(cell, xyz, faces, ids, above, height, colours, lower, crossing=None, keep=None):
    """Seat dense low houses whose walls have disappeared at level 16.

    height is the relief after removing the slow drift of the ground fit.
    At the water's edge keep carries the usual shore and bridge decisions.
    """
    tri = xyz[faces]
    normals = _normals(tri)
    area = np.abs(normals[:, 1])*.5
    total = area.sum()
    # A bare ridge can be grey too. Require repeated short rises across
    # the slope and light, near-neutral, varied texture over much of it.
    span = np.ptp(tri[..., (0, 2)], axis=1).max(axis=1)
    rise = np.ptp(height[faces], axis=1)
    rough = (span < 60.) & (rise >= 3.) & (rise < 15.) & (rise > .15*span)
    if total < .6*np.prod(cell.size) or area[rough].sum() < .06*total:
        return None
    green, town = colours()
    if area[green].sum() > .1*total or area[town].sum() < .45*total:
        return None

    # Keep a whole fan of faces around each high point. Never let a
    # vertical seam, open edge, tree or water crossing be that high point.
    fixed = np.ones(len(ids), bool)
    fixed[ids[faces[area > 1.]]] = False
    if crossing is not None:
        saved = np.zeros(len(ids), bool)
        saved[ids[faces[keep]]] = True
        green |= crossing | saved[ids[faces]].any(axis=1)
    fixed[ids[faces[green]]] = True
    fixed[_foot(ids, faces, above, np.inf)] = True
    height = lower(cell, xyz, height, fixed[ids])
    add = (height > 0.)[faces].any(axis=1)
    if not add.any():
        return None
    # Reject a torn or unsupported roof as a whole. Roofs touching only
    # at ground level are independent.
    selected = faces[add]
    moved = tri[add]
    moved[:, :, 1] += (height-above)[selected]
    bad = _distorted(normals[add], _normals(moved))
    high = (height > 0.)[selected]
    corners = np.where(high, ids[selected], -1)
    group = _connected(np.where(high, corners, corners.max(axis=1, keepdims=True)))
    sound = (np.bincount(group, bad) == 0) & (np.bincount(group, ~high.all(axis=1)) > 0)
    add[add] = sound[group]
    if not add.any():
        return None
    vertices = faces[add].ravel()
    xyz[vertices, 1] += height[vertices]-above[vertices]
    above[vertices] = height[vertices]
    return add


def quay_feet(faces, ids, above, keep, wall):
    """Keep original lower courses where the water clearance cut a wall.

    Require a shared edge with at least one raised endpoint, even across
    UV seams. A corner alone could lead to a neighbouring patch of water.
    """
    lower = np.flatnonzero(wall & ~keep)
    if not len(lower):
        return

    def edges(triangles):
        a = ids[triangles]
        b = a[:, (1, 2, 0)]
        return np.minimum(a, b).astype(np.int64)*len(ids) + np.maximum(a, b)

    upper = faces[wall & keep]
    height = above[upper]
    # A diagonal can already touch the ground at one end.
    top = np.maximum(height, height[:, (1, 2, 0)])
    rim = (top > GROUND) & (top <= CLEARANCE)
    if not rim.any():
        return
    pairs = edges(faces[lower])
    link = np.isin(pairs, edges(upper)[rim]).any(axis=1)
    if not link.any():
        return
    _, index = np.unique(pairs, return_inverse=True)
    group = _connected(index.reshape(-1, 3))
    # Require an edge at grade. A single low corner can add a new spike.
    grounded = np.count_nonzero(above[faces[lower]] <= GROUND, axis=1) >= 2
    restore = (np.bincount(group, link) > 0) & (np.bincount(group, grounded) > 0)
    keep[lower[restore[group]]] = True


def waves(xyz, faces, above, wet, ids):
    """Level faces on open water that belong to its surface, up to twice CLEARANCE. A pier has walls below it."""
    flat = wet[faces].all(axis=1) & (above[faces].min(axis=1) <= 2*CLEARANCE)
    index = np.flatnonzero(flat)
    if len(index):
        a, b, c = xyz[faces[index]].transpose(1, 0, 2)
        normal = np.cross(b-a, c-a)
        index = index[np.abs(normal[:, 1]) > .9*np.linalg.norm(normal, axis=1)]
    flat[:] = False
    if len(index):
        group = _connected(ids[faces[index]])
        flat[index] = np.bincount(group, above[faces[index]].min(axis=1) <= CLEARANCE)[group] > 0
    return flat


def positions(xyz):
    # Geometry on the two sides of a UV or material seam has different
    # indices. Match the position precision of OBJ8, without welding its UVs.
    rounded = np.ascontiguousarray(np.rint(xyz*1000), dtype=np.int32)
    keys = rounded.view("V12").ravel()
    group = getattr(native.engine(), "ao_mesh_positions_v1", None)
    if group and 0 < len(keys) < 1 << 31:
        ids = np.empty(len(keys), np.int32)
        work = np.empty_like(ids)
        group(keys.ctypes.data, len(keys), ids.ctypes.data, work.ctypes.data)
        return ids
    _, ids = np.unique(keys, return_inverse=True)
    return ids.reshape(-1).astype(np.int32)


def _foot(ids, triangles, above, floor):
    """Low, open edges left when the street surface was discarded."""
    # Only consider edges with two low corners. Interior low vertices and
    # the top of a sill on an intact wall must not be pulled down.
    low = (above <= floor)[triangles]
    if not low.any():
        return ()
    ends = []
    for a, b in ((0, 1), (1, 2), (2, 0)):
        which = low[:, a] & low[:, b]
        if which.any():
            ends.append(triangles[which][:, (a, b)])
    if not ends:
        return ()
    edge = ids[np.concatenate(ends)]
    edge.sort(axis=1)
    encoded = np.ascontiguousarray(edge).view(np.uint64).ravel()
    _, i, count = np.unique(encoded, return_index=True, return_counts=True)
    external = edge[i[count == 1]]
    external = external[external[:, 0] != external[:, 1]]
    return np.unique(external)


def _support(xyz, triangles):
    # Defer the full bounds pass until the first plausible isolated patch,
    # then share it between the low and high component checks.
    bounds = None

    def nearby(idx, lo, hi, margin, *, horizontal=False):
        nonlocal bounds
        if bounds is None:
            a, b, c = xyz[triangles].transpose(1, 0, 2)
            bounds = (np.minimum(a, np.minimum(b, c)).T.copy(),
                      np.maximum(a, np.maximum(b, c)).T.copy())
        near = np.ones(len(triangles), bool)
        near[idx] = False
        for axis in ((0, 2) if horizontal else (0, 2, 1)):
            near &= (bounds[1][axis] >= lo[axis]-margin) & (bounds[0][axis] <= hi[axis]+margin)
        return near.any()

    return nearby


def _scraps(cell, xyz, triangles, ids, above, nearby):
    """Discard isolated scraps, never a connected roof, wall or a shared edge.

    A coarse street can leave one or two tilted triangles straddling grade.
    Some upright patches have just three positions with a face on both sides.
    Count contacts across UV seams. Any possible neighbouring support wins.
    """
    if len(triangles) <= 2:
        return []
    corners = ids[triangles]
    degree = np.bincount(corners.ravel())
    weak = np.flatnonzero((degree[corners] <= 2).all(axis=1))
    if not len(weak) or len(weak) > 512:
        return []
    incident = {}
    candidates = dict(zip(weak.tolist(), corners[weak].tolist()))
    for i, keys in candidates.items():
        for k in keys:
            incident.setdefault(k, []).append(i)
    pairs = []
    for i, keys in candidates.items():
        group = {j for k in keys for j in incident[k]}
        if len(group) > 2 or i != min(group):
            continue
        touched = {k for j in group for k in candidates[j]}
        # A single contact with a third face is enough to retain both.
        if sum(int(degree[k]) for k in touched) == 3*len(group):
            pairs.append((i, max(group)))  # Singletons point to themselves.
    if not pairs:
        return []
    pairs = np.asarray(pairs)
    pts = xyz[triangles[pairs]]
    lo, hi = pts.min(axis=(1, 2)), pts.max(axis=(1, 2))
    margin = np.asarray(cell.size)*.5-4.
    interior = (np.maximum(abs(lo), abs(hi))[:, [0, 2]] < margin).all(axis=1)
    h = above[triangles[pairs]]
    low, high = h.min(axis=(1, 2)), h.max(axis=(1, 2))
    extent, height = (hi-lo).max(axis=1), hi[:, 1]-lo[:, 1]
    a, b, c = pts.transpose(2, 0, 1, 3)
    normal = np.cross(b-a, c-a)
    street = ((low <= .6) & (high <= 6.) & (height >= .5) & (extent < 64.)
              & (normal[:, :, 1] > .8*np.linalg.norm(normal, axis=2)).all(axis=1))
    x, y = np.sort(corners[pairs], axis=2).transpose(1, 0, 2)
    shard = ((x == y).all(axis=1) & (low > .35) & (low <= 5.) & (height >= 1.) & (extent < 16.)
             & (np.einsum("ij,ij->i", normal[:, 0], normal[:, 1]) < 0))
    rejected = []
    for i in np.flatnonzero(interior & (street | shard))[:MAX_GROUPS]:
        rows = pairs[i]
        if not nearby(rows, lo[i], hi[i], 1.5):
            rejected.append(rows[0])
            if rows[0] != rows[1]:
                rejected.append(rows[1])
    return rejected


def _shell(corners, offsets, normals):
    """Test a small, consistently wound, closed volume across material seams."""
    if len(corners) < 4 or len(corners) % 2:
        return False
    # Signed tetrahedra relative to the first corner. A double-sided
    # surface or a nearly collapsed cap encloses little to no volume.
    if abs(np.einsum("ij,ij->", offsets-offsets[0], normals)) < 6.:
        return False
    # Two closed pieces can touch along one edge. Account for both
    # traversals of that edge, but reject repeated triangles and open ends.
    edges, faces = {}, set()
    for a, b, c in corners.tolist():
        triangle = tuple(sorted((a, b, c)))
        if triangle in faces:
            return False
        faces.add(triangle)
        for edge in ((a, b), (b, c), (c, a)):
            if edge[0] == edge[1]:
                return False
            edges[edge] = edges.get(edge, 0)+1
    return all(edges.get((b, a)) == n for (a, b), n in edges.items())


def _hanging(cell, hill, points, lo, hi, shared):
    """An upright remnant on a steep hillside, possibly at a cell corner."""
    # Keep long spans, even where only the side of a viaduct survives.
    span = max(hi[0]-lo[0], hi[2]-lo[2])
    if span >= min(.5*min(cell.size), 5*(hi[1]-lo[1])):
        return False
    slopes, error = hill
    at = points.mean(axis=1)[:, (0, 2)]/cell.size+.5
    u, v = np.clip(np.rint(at*(len(slopes)-1)).astype(int), 0, len(slopes)-1).T
    # Where buildings stand, a panel at the margin may continue into the
    # next cell. Require at least 50 m of local relief there.
    if (slopes[v, u] < 1.).any() or (shared and (error[v, u] < 50.*ERROR).any()):
        return False
    # A flat deck can have many more triangles in its sides than in its top.
    normal = _normals(points)
    area = np.abs(normal[:, 1])
    flat = area > .95*np.linalg.norm(normal, axis=1)
    return not flat.any() or 2*area[flat].sum() < area.sum()


def _unsupported(cell, xyz, triangles, ids, above, nearby, *, water=False, hill=None):
    """Find small airborne wall panels without a possible neighbouring support.

    Keep roofs, large structures and paths down to 5 m AGL. At a shared
    margin consider only coarse hillside remnants clear to grade by over
    10 m. On dry land a small triangle with its exact reverse can also
    float at any tilt. Small closed shells require a clear footprint down
    to grade. Keep an ambiguous panel near any other face box, including
    T-junctions in quantized meshes.
    """
    high = (above[triangles] > 5.).all(axis=1)
    all_high = high.all()
    if not high.any() or (hill is None and all_high):
        return ()
    corners = ids[triangles[high]]
    roots = np.arange(len(ids), dtype=np.int32)
    todo = corners
    for _ in range(24):
        a, b, c = roots[todo].T
        changed = (a != b) | (b != c)
        if not changed.any():
            break
        lo = np.minimum(a, np.minimum(b, c))
        for key in (a, b, c):
            np.minimum.at(roots, key[changed], lo[changed])
        roots = roots[roots]
        todo = todo[changed]
    else:
        return ()
    # Recheck the representatives. Even a long chain must be fully merged.
    roots = roots[roots]
    labels = roots[corners]
    if (labels != labels[:, :1]).any():
        return ()
    groups = labels[:, 0]
    counts = np.bincount(groups, minlength=len(ids))
    counts[roots[ids[triangles[~high]]]] = 0
    select = np.flatnonzero((counts[groups] > 0) & (counts[groups] <= 32))
    if not len(select):
        return ()
    order = select[np.argsort(groups[select])]
    blocks = np.split(order, np.flatnonzero(np.diff(groups[order]))+1)
    high_indices = np.flatnonzero(high)
    margin = np.asarray(cell.size)*.5 - 4.
    rejected = []
    for block in blocks[:MAX_GROUPS]:
        idx = high_indices[block]
        points = xyz[triangles[idx]]
        lo, hi = points.min(axis=(0, 1)), points.max(axis=(0, 1))
        extent = (hi-lo).max()
        edge = (np.maximum(abs(lo), abs(hi))[[0, 2]] >= margin).any()
        if (hill is not None and above[triangles[idx]].min() > HILL_CLEARANCE
                and _hanging(cell, hill, points, lo, hi, edge and not all_high)
                and not nearby(idx, lo, hi, CLEARANCE, horizontal=True)):
            rejected.extend(idx)
            continue
        if all_high or extent > 32 or edge:
            continue
        a, b, c = points.transpose(1, 0, 2)
        normal = np.cross(b-a, c-a)
        if hi[1]-lo[1] < 1 or np.abs(normal[:, 1]).sum() >= .5*np.linalg.norm(normal, axis=1).sum():
            if water:
                continue
            if len(idx) == 2:
                if extent > 12 or normal[0] @ normal[1] >= 0:
                    continue
                first, second = np.sort(ids[triangles[idx]], axis=1)
                if not np.array_equal(first, second):
                    continue
            else:
                # Never discard an open roof or a shell over another surface.
                if (extent > 20 or hi[1]-lo[1] < 1 or above[triangles[idx]].min() < 8
                        or (np.maximum(abs(lo), abs(hi))[[0, 2]] >= margin-2.).any()
                        or not _shell(ids[triangles[idx]], a, normal)
                        or nearby(idx, lo, hi, 6., horizontal=True)):
                    continue
                rejected.extend(idx)
                continue
        if not nearby(idx, lo, hi, CLEARANCE):
            rejected.extend(idx)
    return rejected


def _normals(triangles):
    a, b, c = triangles.transpose(1, 0, 2)
    return np.cross(b-a, c-a)


def _distorted(before, after):
    area = np.einsum("ij,ij->i", before, before)
    size = np.einsum("ij,ij->i", after, after)
    dot = np.einsum("ij,ij->i", before, after)
    # Limit rotation to 60 degrees, stretch to 2.5x and shrinkage
    # to 40%. Do not turn a degenerate strip into a new surface.
    return ((dot <= 0) | (dot*dot < .25*area*size) | (size < .16*area)
            | (size > 6.25*area) | (size <= 1.e-10) | (area <= 1.e-10))


def _settle(xyz, faces, ids, above, lower):
    """Move adjoining UV copies together, subject to every incident face.

    A near-vertical sliver can collapse when both ends are lowered to the
    same ground height. Try smaller corrections for those corners, then
    leave them alone. Recheck their neighbours, including non-edge faces.
    """
    moving = lower[faces].any(axis=1)
    if not moving.any():
        return
    faces = faces[moving]
    points = xyz[faces]
    before = _normals(points)
    exported = _normals(points.round(3))
    index = ids[faces]
    step = np.ones(len(ids))
    down = np.where(lower, above+.05, 0.)
    for attempt in range(8):
        proposed = points.copy()
        proposed[..., 1] -= down[faces]*step[index]
        # Two columns can quantize to one X/Z position. Moving both to
        # grade could then delete a perfectly visible triangle on export.
        bad = _distorted(before, _normals(proposed))
        bad |= _distorted(exported, _normals(proposed.round(3)))
        if not bad.any():
            xyz[lower, 1] -= down[lower]*step[ids[lower]]
            return
        # Lower a wall's foot first. If two low corners share a column,
        # moving both to grade would erase the vertical edge. Back off the
        # higher corner first and use the most restrictive step at UV seams.
        blocked = index[bad]
        if attempt < 2:
            delta = down[faces[bad]]
            foot = (delta > 0) & (delta < delta.max(axis=1, keepdims=True)-.02)
            np.minimum.at(step, blocked, np.where(foot, 1., .75 if attempt == 0 else .5))
        elif attempt < 4:
            step[blocked] *= .5
        else:
            # A conflict can propagate to adjacent faces. Fall back to the
            # original mesh if it is still unresolved at the iteration cap.
            step[blocked] = 0.
        keep = ((down[faces] > 0) & (step[index] > 0)).any(axis=1)
        points, faces, index = points[keep], faces[keep], index[keep]
        before, exported = before[keep], exported[keep]


def repair(cell, xyz, faces, above, *, water=False, ids=None, floor=GROUND, crossing=None, hill=None):
    """Return excluded face indices and move only exposed land footings to grade.

    floor is the height up to which a surface counts as ground, for all
    vertices or for each of them. Pass hill only for wholly coarse, dry
    areas with substantial relief.

    Receives a private, fitted vertex buffer. The decoded source and all
    retained parent revisions remain immutable. No extra triangles or texture.
    """
    if not len(faces):
        return ()
    if ids is None:
        ids = positions(xyz)
    nearby = _support(xyz, faces)
    rejected = _unsupported(cell, xyz, faces, ids, above, nearby, water=water, hill=hill)
    if not water:
        scraps = _scraps(cell, xyz, faces, ids, above, nearby)
        if scraps:
            rejected = [*rejected, *scraps]
    # A single wet probe used to leave every land wall in the cell hanging.
    # Keep all copies of a corner fixed if any incident face crosses water.
    if not water or (crossing is not None and not crossing.all()):
        outer = _foot(ids, faces, above, floor)
        if len(outer):
            match = np.zeros(len(ids), bool)
            match[outer] = True
            if water:
                match[ids[faces[crossing]]] = False
            lower = match[ids] & (above > .05) & (above <= floor)
            _settle(xyz, faces, ids, above, lower)
    return rejected


def excluded(protected, tri):
    """Check complete projected faces, including vertical walls at OBJ precision."""
    import shapely
    if len(tri) < 256:
        return _exact(protected, tri)
    # Most faces lie completely on one side. One point inside certifies
    # exclusion. Outside needs a stronger proof, even if all three corners
    # miss a runway, a thin strip or a hole. Group short faces by 16 m boxes
    # around their midpoints, inflated by the maximum allowed half width and
    # two millimetres for the OBJ safety distance. Test every ambiguous face.
    a, b, c = tri.transpose(1, 0, 2)
    hits = shapely.intersects_xy(protected, a[:, 0], a[:, 1])
    lo, hi = np.minimum(a, np.minimum(b, c)), np.maximum(a, np.maximum(b, c))
    short = ((hi-lo) <= 16.).all(axis=1)
    possible = ~hits
    indices = np.flatnonzero(possible & short)
    if len(indices):
        grid = np.floor((lo[indices]+hi[indices])/32.).astype(np.int32)
        keys = np.ascontiguousarray(grid).view(np.uint64).ravel()
        _, first, back = np.unique(keys, return_index=True, return_inverse=True)
        x, z = (grid[first].astype(float)*16.+8.).T
        r = 16.002
        touching = shapely.intersects(protected, shapely.box(x-r, z-r, x+r, z+r))
        possible[indices] = touching[back]
    if possible.any():
        hits[possible] = _exact(protected, tri[possible])
    return hits


def _exact(protected, tri):
    import shapely
    # Euclidean displacement after rounding both X and Z is below 1 mm.
    # A vertical triangle projects to a line or a point, never pass an
    # invalid zero-area polygon to the intersection predicate.
    a, b, c = tri.transpose(1, 0, 2)
    dx, dz = (b-a).T
    x, z = (c-a).T
    flat = np.abs(dx*z-dz*x) <= 1.e-9
    shape = shapely.polygons(tri)
    if flat.any():
        shape[flat] = shapely.convex_hull(shapely.multipoints(tri[flat]))
    return shapely.dwithin(protected, shape, .001)


def clip_walls(xyz, faces, above, keep, cut, protected, limits, *, ids=None):
    """Recover the outside portion of real, cut wall faces on surviving buildings.

    Return face indices and barycentric weights for XYZ and UV. No fabricated
    walls or flattened roofs. Multiple mask crossings and holes are possible,
    so final full-footprint checks are authoritative, including at OBJ precision.
    """
    import shapely

    max_vertices, max_faces = limits
    if not keep.any() or not cut.any() or len(xyz) >= max_vertices or len(faces) >= max_faces:
        return None
    if ids is None:
        ids = positions(xyz)
    connected = np.zeros(len(xyz), bool)
    connected[ids[faces[keep]]] = True
    chosen = np.flatnonzero(cut)
    corners = faces[chosen]
    linked = connected[ids[corners]] & (above[corners] > 3.)
    chosen = chosen[linked.any(axis=1)]
    if not len(chosen) or len(chosen) > 512:
        return None
    points = xyz[faces[chosen]]
    a, b, c = points.transpose(1, 0, 2)
    normal = np.cross(b-a, c-a)
    steep = np.abs(normal[:, 1]) < .8*np.linalg.norm(normal, axis=1)
    inside = shapely.intersects_xy(protected, points[..., 0], points[..., 2])
    count = inside.sum(axis=1)
    mixed = steep & (count > 0) & (count < 3)
    if not mixed.any():
        return None

    # Rotate cyclically so corner A is on its own side of the boundary.
    # Both edges are bisected outside-to-inside, in the same direction on
    # adjacent faces. Stay a centimetre short of each first contact.
    chosen = chosen[mixed]
    split = count[mixed] == 1
    a = (inside[mixed] == split[:, None]).argmax(axis=1)
    order = (a[:, None]+np.arange(3)) % 3
    xy = xyz[faces[chosen]][..., (0, 2)]
    orient = np.eye(3)[order]
    outside = np.where(split[:, None, None], orient[:, 1:], orient[:, :1])
    other = np.where(split[:, None, None], orient[:, :1], orient[:, 1:])
    first, last = outside @ xy, other @ xy
    vector = last-first
    lo = np.zeros(vector.shape[:2])
    hi = np.ones_like(lo)
    for _ in range(16):
        t = (lo+hi)*.5
        probe = first + t[..., None]*vector
        hit = shapely.intersects_xy(protected, probe[..., 0], probe[..., 1])
        lo, hi = np.where(hit, lo, t), np.where(hit, t, hi)
    fraction = np.maximum(0., lo-.01/np.maximum(.01, np.linalg.norm(vector, axis=2)))
    edge = outside + fraction[..., None]*(other-outside)
    # One outside corner yields A, AB, AC. Two yield B, C, AC and B, AC, AB.
    w = np.where(split[:, None, None],
                 np.stack((orient[:, 1], orient[:, 2], edge[:, 1]), axis=1),
                 np.stack((orient[:, 0], edge[:, 0], edge[:, 1]), axis=1))
    tail = np.stack((orient[split, 1], edge[split, 1], edge[split, 0]), axis=1)
    weights = np.concatenate((w, tail))
    source = np.concatenate((chosen, chosen[split]))
    tri = weights @ xyz[faces[source]]
    normal = _normals(tri)
    safe = np.linalg.norm(normal, axis=1) > 1.e-4
    safe &= ~_distorted(normal, _normals(tri.round(3)))
    heights = (weights @ above[faces[source]][..., None])[..., 0]
    safe &= heights.max(axis=1) > GROUND
    projected = tri[..., (0, 2)]
    shape = shapely.convex_hull(shapely.multipoints(projected))
    # More than the half diagonal of an OBJ millimetre, even for ties.
    safe &= ~shapely.dwithin(protected, shape, .001)
    rounded = shapely.convex_hull(shapely.multipoints(np.round(projected, 3)))
    safe &= ~shapely.intersects(protected, rounded)
    n = int(safe.sum())
    if not n or len(xyz)+3*n > max_vertices or len(faces)+n > max_faces:
        return None
    return source[safe], weights[safe]
