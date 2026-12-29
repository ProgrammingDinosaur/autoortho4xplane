"""Find local, positively backed building regions from the ordinary 3D warm-up.

No visibility inference from a city name, a coverage bounding box or the
presence of octree metadata. No requests, saved flight or new asset cache.
"""
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import io
import json
import math
import time

import numpy as np
from PIL import Image
import shapely

from . import airports, building_dsf as dsf, rocktree, scenery
from .geo import Cell, axes, distance
from .install import SetupError
from .obj8 import obj8

MAX_CELLS = 128
MAX_BYTES = 64 << 20
MAX_TRIANGLES = 65_536
MIN_HEIGHT = 4.5
MARGIN = 5.  # metres inside the confirmed surface
MAX_AGE = 7*86400


def prepared(source, cells):
    """Called only on the receiver. Borrow complete L16 packets, without taking them."""
    result = {}
    for cell in cells:
        if cell.level != 16 or cell not in source.staged:
            continue
        try:
            work = source.plan(cell, 16, required_epoch=source.epoch, resident=True)
            if not work or any(mask or len(node.path) != 16 for node, mask in work):
                continue
            parts = [source.ahead[node.resource()] for node, _ in work]
            if all(owner == cell for _, owner in parts):
                result[cell] = tuple(data for data, _ in parts)
        except (KeyError, rocktree.Unavailable, ValueError):
            continue
    return result


def terrain(cell, grids):
    """Reproduce the plugin's north-to-south sampling order on local stock posts."""
    y, x = math.floor(cell.lat), math.floor(cell.lon)
    grid, scale, bias = grids[y, x]
    line = np.linspace(-.5, .5, 15)
    u = (cell.lon-x+line*cell.width)*(len(grid)-1)
    v = (cell.lat-y-line*cell.height)*(len(grid)-1)
    if u.min() < 0 or v.min() < 0 or max(u.max(), v.max()) > len(grid)-1:
        raise ValueError("Cell crosses a terrain tile edge")
    values = scenery._interpolate(grid, u[None, :], v[:, None])*scale+bias
    if not np.isfinite(values).all() or values.min() <= 1 or values.max() > 6000 or np.ptp(values) > 85:
        raise ValueError("Sea level, steep or unresolved terrain")
    return scenery.Terrain(tuple(values.ravel()))


def _packet_mesh(cell, packets, ground, mask, check):
    pieces = []
    vertices = triangles = 0
    for packet in packets:
        for part in rocktree.decode(packet, 0, cell):
            check()
            triangles += len(part.faces)
            vertices += len(part.xyz)
            if (len(pieces) >= rocktree.MAX_PARTS or vertices > rocktree.MAX_VERTICES
                    or triangles > MAX_TRIANGLES):
                raise ValueError("Large preview")
            with Image.open(io.BytesIO(part.jpeg), formats=["JPEG"]) as image:
                if max(image.size) > 2048:
                    raise ValueError("Large texture")
                image.load()
            part.level = 16
            pieces.append(part)
    if not pieces:
        raise ValueError("No mesh")
    fitted, origin, residual, _, raw = scenery.fit(cell, pieces, ground, mask)
    if not fitted or residual > 2.75 or raw > 4.5:
        raise ValueError("Uncertain preflight fit")
    return [part.xyz[part.faces] for part in fitted]


def _cached_mesh(store, cell, record, epoch, db, *, live=None):
    """A complete verified asset can improve on a coarse preview at the same revision."""
    row = record.row
    if not store.verify(row.asset):
        raise ValueError("Model changed")
    folder = store.folder(row.asset)
    inputs = json.loads((folder/"manifest.json").read_bytes())["inputs"]
    mask = db.mask(cell)
    east, south = (x*.6 for x in cell.size)
    if mask is not None and shapely.disjoint(mask, shapely.box(-east, -south, east, south)):
        mask = None
    if (inputs.get("provider") != "Google Earth" or inputs.get("epoch") != epoch
            or inputs.get("grid") != cell.key
            or inputs.get("airport") != hashlib.sha256(mask.wkb if mask is not None else b"").hexdigest()
            or inputs.get("preview") or len(inputs.get("terrain", ())) != 225):
        raise ValueError("Uncertain local coverage")
    if live is None:
        if inputs.get("water") != "0x0":
            raise ValueError("Unconfirmed shoreline")
        ground = scenery.Terrain(tuple(inputs["terrain"]))
    else:
        # The plugin has already measured this entire grid. Check wet posts
        # at the tested roof and walls, including a quarter's grid offset.
        if (inputs.get("water") != hex(live.water)
                or inputs["terrain"] != [round(h, 2) for h in live.heights]):
            raise ValueError("Current terrain does not match the displayed asset")
        ground = scenery.Terrain(live.heights, live.water, cell.place)
    if abs(ground.centre-row.altitude) > .02:
        raise ValueError("Invalid model altitude")
    blob = (folder/"mesh.obj").read_bytes()
    if hashlib.sha256(blob).hexdigest() != record.obj_hash:
        raise ValueError("Model changed")
    vertices, indices = obj8(blob, row.triangles)
    # Export reverses the winding of every triangle for X-Plane.
    return [vertices[indices.reshape(-1, 3)[:, ::-1], :3]], ground


def existing(store, at, epoch, cells, check):
    """A saved model can corroborate only a cell with a current complete packet."""
    from .builder import CONVERSION_VERSION
    result = {}
    now = time.time()
    with store._lock:
        records = tuple(store.records.values())
    ranked = []
    for rec in records:
        row = rec.row
        if (not row or row.key >> 31 or row.level != 18 or rec.partial
                or rec.version != CONVERSION_VERSION or rec.source_epoch != epoch or not rec.valid
                or row.triangles > MAX_TRIANGLES or row.geometry > 4 << 20):
            continue
        cell = Cell.of(row.key)
        if ((cell.lat, cell.lon) != (row.lat, row.lon) or cell != Cell.at(cell.lat, cell.lon)
                or cell not in cells):
            continue
        ranked.append((distance(*at, cell.lat, cell.lon), cell, rec))
    total = 0
    for _, cell, rec in sorted(ranked, key=lambda r: r[0]):
        if cell in result:
            continue
        check()
        try:
            age = now-(store.folder(rec.row.asset)/"manifest.json").stat().st_mtime
        except OSError:
            continue
        if 0 <= age <= MAX_AGE:
            total += rec.row.geometry+rec.row.texture
            if total > MAX_BYTES or len(result) >= MAX_CELLS:
                break
            result[cell] = rec
    return result


# Test 25 points spread over each nominal lot. The central nine are mandatory.
_SAMPLES = np.stack(np.meshgrid(*[np.linspace(-.42, .42, 5)]*2), -1).reshape(-1, 2)
_CORE = np.max(np.abs(_SAMPLES), axis=1) < .3


def _lots(cell, candidates, mask):
    """Keep complete, compact lots in one cell, including their airport buffer."""
    width, depth = cell.size
    scale = np.array(axes(cell.lat)) * (1, -1)
    origin = np.array([cell.lon, cell.lat])
    rows, centres, half, rotation = [], [], [], []
    for i, p in candidates:
        if p.block:
            continue  # The polygon proof is independent of the compact lot check.
        if p.kind == "obj":
            centre = (p.points[0]-origin)*scale
            angle = math.radians(p.heading)
            cs, sn = math.cos(angle), math.sin(angle)
            axis = np.array(((cs, sn), (-sn, cs)))
            size = np.array(p.size)
        else:
            lot = shapely.Polygon((np.asarray(p.points)-origin)*scale)
            if not lot.is_valid or not 36 <= lot.area <= 3600:
                continue
            box = lot.minimum_rotated_rectangle
            if lot.area < .9*box.area:
                continue
            corners = np.array(box.exterior.coords)[:4]
            centre = corners.mean(axis=0)
            axis = corners[[1, 3]]-corners[0]
            size = np.linalg.norm(axis, axis=1)
            if size.min() < 6 or size.max() > 60:
                continue
            axis /= size[:, None]
        extent = size/2 @ np.abs(axis)+MARGIN
        if np.any(np.abs(centre)+extent >= (width/2, depth/2)):
            continue
        if mask is not None and shapely.intersects(mask, shapely.box(*(centre-extent), *(centre+extent))):
            continue
        rows.append(i)
        centres.append(centre)
        half.append(size/2)
        rotation.append(axis)
    return np.array(rows), np.asarray(centres), np.asarray(half), np.asarray(rotation)


def _query(tree, points, predicate, check, distances=None):
    """Bound intermediate hit pairs even for malformed, overlapping scenery."""
    step = max(1, min(2048, 500_000//max(1, len(tree))))
    for i in range(0, len(points), step):
        if check:
            check()
        chunk = points[i:i+step]
        radii = distances[i:i+step] if distances is not None else None
        rows, faces = tree.query(shapely.points(chunk), predicate=predicate, distance=radii)
        if len(rows) > len(chunk)*(512 if distances is not None else 32):
            raise ValueError("Ambiguous scenery layers")
        if len(rows):
            yield rows+i, faces


def matches(cell, triangles, ground, candidates, mask, *, roof_only=False, check=None):
    """Require elevated roofs and walls on two sides.

    Roof-only evidence is a second check on *already confirmed* finer buildings.
    It must never be used on its own to produce exclusions.
    """
    if not candidates or not triangles or len(candidates) > 4096:
        return []
    xyz = np.concatenate(triangles)
    if not 1 <= len(xyz) <= MAX_TRIANGLES or not np.isfinite(xyz).all():
        return []
    a, b, c = xyz.transpose(1, 0, 2)
    normal = np.cross(b-a, c-a)
    area = np.linalg.norm(normal, axis=1)
    xz = xyz[:, :, (0, 2)]
    base, water = ground.sample(xz.reshape(-1, 2), cell)
    heights = xyz[:, :, 1]+ground.centre-base.reshape(-1, 3)
    high, low = heights.max(axis=1), heights.min(axis=1)
    dry = ~water.reshape(-1, 3).any(axis=1)
    up = (normal[:, 1] >= .8*area) & (area > 1.) & dry
    up &= (high if roof_only else low) >= MIN_HEIGHT
    down = (np.abs(normal[:, 1]) < .55*area) & (high-low >= 3.) & (high > MIN_HEIGHT) & dry
    if up.sum() < 2 or (not roof_only and down.sum() < 2):
        return []
    ids, centres, half, axis = _lots(cell, candidates, mask)
    if not len(ids):
        return []
    # A dense patch of towers can have several layers at one position.
    # Verify continuity of the upper surface, not just projected area.
    points = centres[:, None, :]+(_SAMPLES[None]*half[:, None]*2) @ axis
    tree = shapely.STRtree(shapely.polygons(xz[up]))
    points = points.reshape(-1, 2)
    floor, wet = ground.sample(points, cell)
    roof = np.zeros(len(points))
    faces = np.flatnonzero(up)
    # The mean height of a large inclined triangle may be metres away
    # from its height over the actual building. Evaluate the plane at each hit.
    for point, face in _query(tree, points, "intersects", check):
        f = faces[face]
        offset = points[point]-xz[f, 0]
        y = a[f, 1]-(offset[:, 0]*normal[f, 0]+offset[:, 1]*normal[f, 2])/normal[f, 1]
        np.maximum.at(roof, point, y+ground.centre-floor[point])
    roof[wet] = 0
    roof = roof.reshape(-1, 25)
    peak = np.median(roof, axis=1)
    consistent = (roof >= MIN_HEIGHT) & (np.abs(roof-peak[:, None]) <= 3.)
    full = consistent[:, _CORE].all(axis=1) & (consistent.sum(axis=1) >= 21)
    if roof_only or not full.any():
        return ids[full].tolist()
    centres, half, axis, ids, peak = (a[full] for a in (centres, half, axis, ids, peak))
    walls = xz[down].mean(axis=1)
    tree = shapely.STRtree(shapely.points(walls))
    seen = np.zeros(len(ids), dtype=np.int32)
    upper, lower = high[down], low[down]
    for lot, face in _query(tree, centres, "dwithin", check, np.linalg.norm(half, axis=1)+6):
        local = np.einsum("nij,nj->ni", axis[lot], walls[face]-centres[lot])
        # A wall inside the centre, on a different storey, or far beyond
        # the nominal lot does not support this roof.
        offsets = np.abs(local)-half[lot]
        aligned = ((offsets.max(axis=1) <= 5.) & (offsets.max(axis=1) >= -2.5)
                   & (np.abs(upper[face]-peak[lot]) <= 4.) & (lower[face] < peak[lot]-2.5))
        side = offsets.argmax(axis=1)
        bits = 1 << (side*2+(local[np.arange(len(side)), side] > 0))
        np.bitwise_or.at(seen, lot[aligned], bits[aligned])
    return ids[(seen & (seen-1)) != 0].tolist()


def _block_cells(row):
    """Whole ordinary cells covering a facade. Never infer an unseen corner."""
    owners = {Cell.at(y, x) for x, y in row.points}
    if len(owners) == 2:
        a, b = owners
        if a.width != b.width or abs(a.row-b.row)+abs(a.col-b.col) != 1:
            return ()
    return owners if len(owners) <= 2 else ()


def _blocks(cell, triangles, ground, candidates, db, check, *, roof_only=False):
    """Prove each part of an irregular X-World building from the actual polygon.

    A seam may cut a footprint in two. Both full parent models must independently
    qualify. A missing part, a split replacement or a marginal roof vetoes it.
    """
    if cell.level != 16 or not triangles:
        return []
    blocks = [(i, row) for i, row in candidates if row.block]
    if not blocks or len(blocks) > 128:
        return []
    # Use the actual protected shape with the same clearance as mesh export
    # plus MARGIN. Airports without a boundary retain the full fallback buffer.
    protected = db.mask(cell)
    xyz = np.concatenate(triangles)
    if not 1 <= len(xyz) <= MAX_TRIANGLES or not np.isfinite(xyz).all():
        return []
    a, b, c = xyz.transpose(1, 0, 2)
    normal = np.cross(b-a, c-a)
    area = np.linalg.norm(normal, axis=1)
    xz = xyz[:, :, (0, 2)]
    base, wet = ground.sample(xz.reshape(-1, 2), cell)
    height = xyz[:, :, 1]+ground.centre-base.reshape(-1, 3)
    dry = ~wet.reshape(-1, 3).any(axis=1)
    roofs = dry & (normal[:, 1] >= .7*area) & (area > .25) & (height.min(1) >= MIN_HEIGHT)
    walls = dry & (np.abs(normal[:, 1]) < .55*area) & (np.ptp(height, axis=1) >= 2.5)
    walls &= height.max(1) >= MIN_HEIGHT
    if roofs.sum() < 2 or (not roof_only and walls.sum() < 2):
        return []
    tree = shapely.STRtree(shapely.polygons(xz[roofs]))
    wall = xz[walls].mean(axis=1)
    sides = shapely.STRtree(shapely.points(wall))
    scale = np.array(axes(cell.lat)) * (1, -1)
    w, h = np.array(cell.size)/2
    bounds = shapely.box(-w, -h, w, h)
    found = []
    for i, row in blocks:
        check()
        if cell not in _block_cells(row):
            continue
        xy = (np.asarray(row.points)-(cell.lon, cell.lat))*scale
        polygon = shapely.Polygon(xy)
        if (not polygon.is_valid or not 50 <= polygon.area <= 8000 or np.ptp(xy, axis=0).max() > 160
                or polygon.area < .45*polygon.convex_hull.area
                or (protected is not None and shapely.dwithin(protected, polygon, MARGIN))):
            continue
        part = polygon.intersection(bounds)
        if part.area < 45 or part.geom_type != "Polygon":
            continue
        x0, y0, x1, y1 = part.bounds
        # Keep narrow pieces at seams from depending on a handful of hits.
        # At most about 2,000 samples of roof per part.
        step = 1 if part.area < 1024 else 2
        x, y = np.mgrid[x0+step/2:x1:step, y0+step/2:y1:step]
        inside = shapely.contains_xy(part, x, y)
        pts = np.column_stack((x[inside], y[inside]))
        if len(pts) < 5 or ground.sample(pts, cell)[1].any():
            continue
        hits = np.zeros(len(pts), bool)
        for index, _ in _query(tree, pts, "intersects", check):
            hits[index] = True
        if hits.mean() < .80:
            continue
        if not roof_only:
            # Only actual outer walls count. The artificial cut is not a wall.
            edge = polygon.exterior.intersection(bounds)
            neighbours = sides.query(edge, predicate="dwithin", distance=5.)
            if len(neighbours) < 2:
                continue
            coords = wall[neighbours]
            if (np.ptp(coords, axis=0) < np.array([x1-x0, y1-y0])*.5).any():
                continue
        found.append(i)
    return found


def _backing(rows, evidence):
    """Keep the exact asset set, including both sides of a seam."""
    owners = defaultdict(dict)
    for key, (asset, indices) in evidence.items():
        for i in indices:
            owners[i][key] = asset
    for i, models in owners.items():
        if rows[i].block:
            if models.keys() == {c.ident for c in _block_cells(rows[i])}:
                yield i, models
        elif len(models) == 1:
            yield i, models


def _isolated(row, points, owners, tree):
    """A single corner may remove an entire group. Veto every other owner."""
    p = points[row]
    for corner, (lon, lat) in enumerate(p.points):
        if p.template is not None and not (p.template & (1 << corner)):
            continue
        east, north = axes(lat)
        x, y = dsf.CLEARANCE/east, dsf.CLEARANCE/north
        box = shapely.box(lon-x, lat-y, lon+x, lat+y)
        if np.all(owners[tree.query(box)] == row):
            zone = dsf.Zone(p.kind, lon, lat)
            if min(lon % 1, 1-lon % 1) > x and min(lat % 1, 1-lat % 1) > y:
                return zone


def regions(rows, matched, at, check):
    """Only clusters of independent matches qualify. Never fill the gaps between them."""
    if len(matched) < 3:
        return []
    anchors = np.array([p for r in rows for p in r.points])
    owners = np.repeat(np.arange(len(rows)), [len(r.points) for r in rows])
    all_anchors = shapely.STRtree(shapely.points(anchors))
    targets = []
    for n, i in enumerate(matched):
        if n % 128 == 0:
            check()
        zone = _isolated(i, rows, owners, all_anchors)
        if zone:
            targets.append(zone)
    if len(targets) < 3:
        return []
    centre = at[1], at[0]
    xz = (np.array([(z.lon, z.lat) for z in targets])-centre)*axes(at[0])
    pts = shapely.points(xz)
    tree = shapely.STRtree(pts)
    accepted = set()
    for n, i in enumerate(np.argsort(np.linalg.norm(xz, axis=1), kind="stable")):
        if n % 128 == 0:
            check()
        if i in accepted:
            continue
        nearby = tree.query(pts[i], predicate="dwithin", distance=160.)
        distances = np.linalg.norm(xz[nearby]-xz[i], axis=1)
        order = np.argsort(distances, kind="stable")
        nearby = nearby[order[distances[order] > 12.][:64]]
        # Admit a complete group of three. A chain of isolated placements
        # or two anchors on the same house cannot validate a third one.
        for j, other in enumerate(nearby[:-1]):
            rest = nearby[j+1:]
            gap = np.linalg.norm(xz[rest]-xz[other], axis=1)
            pairs = rest[(gap > 12.) & (gap <= 160.)]
            if len(pairs):
                group = {i, other, pairs[0]}
                if len(accepted)+len(group-accepted) <= dsf.MAX_ZONES:
                    accepted.update(group)
                break
        if len(accepted) == dsf.MAX_ZONES:
            break
    return [targets[i] for i in sorted(accepted)]


@dataclass(frozen=True)
class Result:
    zones: tuple
    cells: int
    tested: int
    confirmed: int


@dataclass(frozen=True)
class Inventory:
    grids: dict
    rows: list
    by_cell: dict


def departure_cells(at, far_m):
    """Bound placement checks independently of camera heading. Never request these cells."""
    centre = Cell.at(*at)
    reach = min(far_m, 4800)
    # Longitude widths can change at a row boundary. Recompute the centre
    # column on each row. Cells are about 611 metres tall.
    cells = []
    for dy in range(-9, 10):
        lat = Cell(centre.row + dy, centre.col).lat
        first = Cell.at(lat, at[1])
        across = math.ceil(reach / first.size[0]) + 1
        for dx in range(-across, across+1):
            c = Cell(first.row, first.col+dx)
            if distance(*at, c.lat, c.lon)+math.hypot(*c.size)/2 <= reach:
                cells.append(c)
    return tuple(sorted(cells, key=lambda c: distance(*at, c.lat, c.lon)))


def inventory(plan, at, candidates, far_m, check, *, index=None, terrain_needed=True):
    """Inventory the active physical layers, never taking an index as proof of coverage."""
    if index is not None:
        index.reset()
    try:
        return _inventory(plan, at, candidates, far_m, check, index, terrain_needed)
    finally:
        if index is not None:
            index.finish()


def _inventory(plan, at, candidates, far_m, check, index, terrain_needed):
    cells = {c for c in candidates if c.level == 16
             and (math.floor(c.lat), math.floor(c.lon)) in plan.tiles
             and distance(*at, c.lat, c.lon)+math.hypot(*c.size)/2 <= min(far_m, 4800)}
    if not cells:
        return Inventory({}, [], {})
    bounds = (min(c.lon-c.width/2 for c in cells)-.00025, min(c.lat-c.height/2 for c in cells)-.00025,
              max(c.lon+c.width/2 for c in cells)+.00025, max(c.lat+c.height/2 for c in cells)+.00025)
    grids, rows = {}, []
    total = 0
    ground = grids if terrain_needed else None
    for item in plan.sources:
        check()
        if index is None:
            tile, path, source, stamp = item
            part = dsf.placements(path, tile, source, bounds, check, ground=ground)
        else:
            part = index.placements(item, bounds, check, ground)
        total += sum(len(p.points) for p in part)
        if total > 250_000:
            raise SetupError("Too many lower-layer anchors.")
        rows.extend(part)
    check()
    by_cell = defaultdict(list)
    for i, row in enumerate(rows):
        if i % 1024 == 0:
            check()
        if row.kind:
            owners = _block_cells(row) if row.block else (Cell.at(*row.points[0][::-1]),)
            for c in owners:
                if c in cells:
                    by_cell[c].append((i, row))
    return Inventory(grids, rows, dict(by_cell))


def survey(plan, db, store, at, epoch, packets, check, *, far_m=4800, max_level=18, local=None):
    """Check all lower layers before considering a single exclusion.

    The source must actually have delivered a complete current mesh. A
    missing packet, negative coverage or refusal alone authorizes nothing.
    """
    if not epoch or not packets:
        return Result((), 0, 0, 0)
    if local is None:
        local = inventory(plan, at, packets, far_m, check)
    cells = set(packets).intersection(local.by_cell)
    if not cells:
        return Result((), 0, 0, 0)
    saved = existing(store, at, epoch, cells, check) if max_level >= 18 else {}
    cells = sorted(cells, key=lambda c: distance(*at, c.lat, c.lon))[:MAX_CELLS]
    evidence = {}
    count = tested = 0
    for cell in cells:
        check()
        candidates = local.by_cell[cell]
        mask = db.mask(cell, margin=airports.FALLBACK_MARGIN)
        try:
            if cell in saved:
                fine, ground = _cached_mesh(store, cell, saved[cell], epoch, db)
                confirmed = set(matches(cell, fine, ground, candidates, mask, check=check))
                confirmed.update(_blocks(cell, fine, ground, candidates, db, check))
                candidates_here = [p for p in candidates if p[0] in confirmed]
            else:
                ground = terrain(cell, local.grids)
                candidates_here = candidates
            # Never infer today's coverage from yesterday's visible model.
            # A detailed model proves walls, but a current roof is mandatory.
            triangles = _packet_mesh(cell, packets[cell], ground, mask, check)
            found = matches(cell, triangles, ground, candidates_here, mask,
                            roof_only=cell in saved, check=check)
            found.extend(_blocks(cell, triangles, ground, candidates_here, db, check, roof_only=cell in saved))
        except (KeyError, ValueError, OSError, SetupError, rocktree.Unavailable):
            continue  # No uncertain sector can support a neighbour.
        tested += len(candidates)
        count += 1
        evidence[cell.ident] = None, found
    accepted = [i for i, _ in _backing(local.rows, evidence)]
    zones = regions(local.rows, accepted, at, check)
    return Result(tuple(zones), count, tested, len(accepted))


def displayed(store, db, epoch, cell, asset, terrain, candidates, check):
    """Test the exact loaded OBJ, never a proxy for a missing model."""
    from .builder import CONVERSION_VERSION
    with store._lock:
        rec = store.records.get(asset)
    if (not rec or not rec.valid or not rec.row or rec.partial or not epoch
            or rec.version != CONVERSION_VERSION or cell.level < 16):
        return ()
    row = rec.row
    if (row.asset != asset or row.key != cell.ident or (cell.lat, cell.lon) != (row.lat, row.lon)
            or not cell.base <= row.level <= cell.sharpest or row.triangles > MAX_TRIANGLES
            or row.geometry > 4 << 20 or not terrain):
        return ()
    try:
        parts, ground = _cached_mesh(store, cell, rec, epoch, db, live=terrain)
        check()
        mask = db.mask(cell, margin=airports.FALLBACK_MARGIN)
        found = matches(cell, parts, ground, candidates, mask, check=check)
        found.extend(_blocks(cell, parts, ground, candidates, db, check))
        return tuple(found)
    except (KeyError, ValueError, OSError, SetupError, rocktree.Unavailable):
        return ()


def supported_zones(rows, evidence, at, check):
    """Include only models that back a selected zone in the plugin's final check."""
    owners = dict(_backing(rows, evidence))
    confirmed = list(owners)
    zones = regions(rows, confirmed, at, check)
    if not zones:
        return (), {}
    anchors = {(z.kind, z.lon, z.lat) for z in zones}
    models = {}
    for i in confirmed:
        if any((rows[i].kind, *p) in anchors for p in rows[i].points):
            models.update(owners[i])
    return tuple(zones), models
