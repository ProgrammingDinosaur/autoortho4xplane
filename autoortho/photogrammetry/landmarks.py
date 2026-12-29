"""Protect active X-Plane Landmarks in the same coordinate frame as airports."""
from collections import defaultdict
from functools import lru_cache
from itertools import islice
import hashlib
import logging
from pathlib import Path

from . import building_dsf as dsf, building_pack as pack, landmark_data
from .geo import Cell, TOP_LEVEL, axes
from .install import SetupError

log = logging.getLogger(__name__)
MARGIN = 8.  # metres for registration differences and simplified outlines


def _present(folder, resource):
    if resource.startswith("lib/"):
        return True  # Standard library, including the two Las Vegas replicas.
    path = folder/resource
    if path.stem in ("Hohensalzburg", "airbus_ortho_Terrain"):
        return (folder/"Library.txt").is_file() and all(
            path.with_stem(path.stem+season).is_file() for season in ("_su", "_wi"))
    return path.is_file()


def _verified(path, digest):
    with path.open("rb") as f:
        content = f.read((1 << 20)+1)
    return len(content) <= 1 << 20 and hashlib.sha256(content).hexdigest() == digest


def installed(root, raw, *, below=None, covered=None, near_airport=lambda extent: False):
    """An INI entry alone is insufficient. Require the measured DSF and the model."""
    enabled = {name.casefold(): (i, name) for i, on, name in pack.entries(raw) if on}
    autogen = root/"Resources/default scenery/1000 autogen"
    verified = None
    exports = {}
    for tile, (city, digest, entries) in landmark_data.TILES.items():
        found = enabled.get(("Custom Scenery/X-Plane Landmarks - "+city).casefold())
        if not found:
            continue
        priority, name = found
        if below is not None and priority <= below:
            continue
        place = {(50, 8): "Frankfurt", (52, 13): "Berlin"}.get(tile, city)
        hide_towers = landmark_data.HIGH_RISE_POLICY.get(place) == "hide"
        if covered is not None and not hide_towers and not any(entry[3] == "hide" for entry in entries):
            continue
        folder = root/name
        try:
            # Hash the small compressed tile once, never hundreds of megabytes of OBJ.
            if not _verified(folder/dsf.relative(tile), digest):
                log.info("Unknown landmark tile in %s. No cuts for %s", city, tile)
                continue
            present = {r: _present(folder, r) for r in dict.fromkeys(e[2] for e in entries)}
        except OSError:
            continue
        for lat, lon, resource, choice, rings in entries:
            if present[resource]:
                if choice == "eiffel":
                    choice = landmark_data.EIFFEL
                pin = dsf.Zone("obj", lon, lat) if choice == "hide" else None
                yield priority, tile, lat, lon, resource, choice, rings, pin
        # The ordinary towers depend on specific stock library exports. An
        # unknown library must not invalidate the pack's own landmarks.
        if tile not in landmark_data.HIGH_RISES or (covered is not None and not hide_towers):
            continue
        if verified is None:
            try:
                verified = _verified(autogen/"library.txt", landmark_data.AUTOGEN_SHA256)
            except OSError:
                verified = False
        if verified:
            for resource in landmark_data.HIGH_RISES[tile]:
                if resource not in exports:
                    exports[resource] = (autogen/landmark_data.AUTOGEN[resource]).is_file()
            lower = below is not None and city != "Salzburg"
            for placement in _towers(tile, exports, hide_towers, covered, lower, near_airport):
                yield priority, tile, *placement


def _covered(extent, covered):
    """Require every coverage cell touched by the entire complex, including its base."""
    west, south, east, north = extent
    first, last = Cell.at(south, west), Cell.at(north, east)
    for row in range(first.row, last.row+1):
        lat = Cell(row, 0).lat
        for col in range(Cell.at(lat, west).col, Cell.at(lat, east).col+1):
            if not covered(lat, Cell(row, col).lon):
                return False
    return True


def _towers(tile, exports, hide, covered, lower, near_airport=lambda extent: False):
    towers = [(a, b, resource, ((ring,),), corner)
              for resource, entries in landmark_data.HIGH_RISES[tile].items()
              for a, b, ring, corner in entries]
    groups = landmark_data.TOWER_GROUPS[tile]
    active = set()
    for i, (members, size, veto, _, extent, extras) in enumerate(groups):
        if not hide or veto or (size > 1 and not landmark_data.HIDE_COMPLEXES):
            continue
        if not all(exports[towers[j][2]] and towers[j][4] is not None for j in members):
            continue
        if any(corner is None for _, _, corner, _ in extras):
            continue
        if covered is not None:
            if not _covered(extent, covered):
                continue
            # An off-centre object anchor can lie outside its raised outline.
            if not all(covered(*towers[j][:2]) for j in members):
                continue
            if not all(covered(a, b) for a, b, _, _ in extras):
                continue
            if near_airport(extent):
                continue
        active.add(i)

    # The measured cut of a neighbour can reach a podium or shaft even
    # when the towers themselves are far apart. Propagate every veto.
    while True:
        safe = {i for i in active if all(j in active for j in groups[i][3])}
        if safe == active:
            break
        active = safe

    for i, (members, _, _, _, _, extras) in enumerate(groups):
        buildings = [towers[j] for j in members if exports[towers[j][2]]]
        if not buildings:
            continue
        for lat, lon, resource, parts, corner in buildings:
            pin = None
            if corner is not None:
                pin = next(islice(_anchors(lat, lon, resource, parts), corner, None))
            yield lat, lon, resource, "hide" if i in active else "cut", parts, pin

        # Extra parts need upper pins and lower reservations but never
        # introduce new cuts. Index only sees the original tower table.
        if lower or (covered is not None and i in active):
            for lat, lon, corner, offsets in extras:
                resource = "part.fac" if offsets else "part.obj"
                ring = (0, 0, *(v/10 for v in offsets))
                parts = ((ring,),)
                pin = None
                if i in active:
                    pin = next(islice(_anchors(lat, lon, resource, parts), corner, None))
                yield lat, lon, resource, "hide" if pin else "keep", parts, pin


def _anchors(lat, lon, resource, parts):
    if not resource.endswith(".fac"):
        yield dsf.Zone("obj", lon, lat)
        return
    # One excluded vertex can remove the entire facade.
    east, north = axes(lat)
    for exterior, *_ in parts:
        for x, z in zip(exterior[::2], exterior[1::2]):
            yield dsf.Zone("fac", lon+x/east, lat-z/north)


def exclusion_targets(root, raw, covered, near_airport=lambda extent: False):
    """Emit every pin of an eligible group or none at all."""
    for order, tile, lat, lon, resource, choice, _, pin in installed(root, raw, covered=covered,
                                                                          near_airport=near_airport):
        if choice != "hide":
            continue
        if resource.startswith("objects/"):
            # Rio's three original objects share their 60 m square.
            if covered(lat, lon):
                yield order, tile, pin, 30.
        else:
            yield order, tile, pin, .75


def reservations(root, raw):
    """Keep original landmark anchors and buildings in verified gaps in the scan."""
    index, _ = pack._line(raw)
    tiles = {}
    for tile, blocks in landmark_data.BARE_BLOCKS.items():
        holes = {"/".join(f"{v:.9f}" for v in box) for box in blocks}
        tiles[tile] = {"sim/exclude_obj": holes, "sim/exclude_fac": holes.copy()}
    for _, tile, lat, lon, resource, choice, parts, _ in installed(root, raw, below=index):
        # Even a low-priority landmark must survive if the upper layer is off.
        if choice in ("keep", "cut", "hide"):
            kinds = tiles.setdefault(tile, {})
            for zone in _anchors(lat, lon, resource, parts):
                kinds.setdefault("sim/exclude_"+zone.kind, set()).add(zone.value())
    return {tile: {k: tuple(sorted(v)) for k, v in kinds.items()} for tile, kinds in tiles.items()}


def _subtract(box, holes):
    """Sweep the rows and rejoin equal spans. A park can contain 400 lamps."""
    w, s, e, n = box
    starts = defaultdict(list)
    levels = {s, n}
    for a, b, c, d in holes:
        if a < e and c > w and b < n and d > s:
            bottom, top = max(s, b), min(n, d)
            starts[bottom].append((max(w, a), min(e, c), top))
            levels.update((bottom, top))
    if not starts:
        yield box
        return
    live = {}
    active = []
    for y in sorted(levels)[:-1]:
        # Only a few of the thousands of facade corners span this row.
        active = [gap for gap in active if gap[2] > y]
        active.extend(starts.get(y, ()))
        x, current = w, {}
        for left, right, _ in sorted(active):
            if left > x:
                current[x, left] = live.pop((x, left), y)
            x = max(x, right)
        if e > x:
            current[x, e] = live.pop((x, e), y)
        for (left, right), first in live.items():
            yield left, first, right, y
        live = current
    for (left, right), first in live.items():
        yield left, first, right, n


def preserve(props, reserved):
    """Subtract only the matching kind. Forest, road and other rules stay intact."""
    holes = {kind: [tuple(map(float, s.split("/"))) for s in values] for kind, values in reserved.items()}
    for key, value in props:
        if key not in holes:
            yield key, value
            continue
        for box in _subtract(tuple(map(float, value.split("/"))), holes[key]):
            yield key, "/".join(f"{v:.9f}" for v in box)


def _live(root, tile, entry=pack.ENTRY):
    """A simulator already running may have loaded the old, continuous layer."""
    path = root/entry/dsf.relative(tile)
    if not path.is_file():
        return {}
    data = dsf._unpack(path, lambda: None)
    values = dsf._strings(dsf._one(dsf._one(data, b"HEAD"), b"PROP"))
    rules = defaultdict(list)
    for name, value in zip(values[::2], values[1::2], strict=True):
        if name in (b"sim/exclude_obj", b"sim/exclude_fac"):
            w, s, e, n = map(float, value.split(b"/"))
            rules[name[-3:].decode()].append((w, s, e, n))
    # The DSF exclusions are rectangles, so a bounds query is exact.
    import shapely
    return {kind: shapely.STRtree(shapely.box(*zip(*boxes))) for kind, boxes in rules.items()}


def _excluded(rules, anchors):
    import shapely
    for a in anchors:
        tree = rules.get(a.kind)
        if tree is None:
            continue
        if a.kind == "fac":
            # Allow for decimetre rounding when checking an older live layer.
            east, north = axes(a.lat)
            point = shapely.box(a.lon-.1/east, a.lat-.1/north, a.lon+.1/east, a.lat+.1/north)
        else:
            point = shapely.Point(a.lon, a.lat)
        if tree.query(point).size:
            return True
    return False


class Index:
    """One per scenery order. Only construct polygons for nearby models."""

    def __init__(self, root):
        self.blocks = defaultdict(list)
        self._mask = lru_cache(maxsize=512)(self._find_mask)
        try:
            root = Path(root)
            raw = pack.read_ini(root)
            layer, active = pack._line(raw)
            from .exclusion_layer import active_landmarks, LANDMARK_ENTRY
            upper = active_landmarks(root, raw)
            rules, hidden = {}, {}
            for priority, tile, lat, lon, resource, choice, parts, pin in installed(root, raw):
                if not parts or choice not in ("cut", "hide"):
                    continue
                # Follow the verified live overlay even if policy changed since arming.
                if pin and upper is not None and upper < priority:
                    if tile not in hidden:
                        try:
                            hidden[tile] = _live(root, tile, LANDMARK_ENTRY)
                        except (OSError, SetupError, ValueError):
                            hidden[tile] = {}
                    if _excluded(hidden[tile], (pin,)):
                        continue
                if active and layer < priority:
                    if tile not in rules:
                        rules[tile] = _live(root, tile)
                    if _excluded(rules[tile], _anchors(lat, lon, resource, parts)):
                        continue
                east, north = axes(lat)
                for rings in parts:
                    # Include the same 10% source overlap as Builder.prepare_context,
                    # even across the border between two level 14 cells.
                    x, z = rings[0][::2], rings[0][1::2]
                    w, e = lon+(min(x)-MARGIN)/east, lon+(max(x)+MARGIN)/east
                    s, n = lat-(max(z)+MARGIN)/north, lat-(min(z)-MARGIN)/north
                    width, height = Cell.at(lat, lon).parent(TOP_LEVEL).frame[2:]
                    first = Cell.at(s-.1*height, w-.1*width).parent(TOP_LEVEL)
                    last = Cell.at(n+.1*height, e+.1*width).parent(TOP_LEVEL)
                    for row in range(first.row, last.row+1):
                        for col in range(first.col, last.col+1):
                            self.blocks[row, col].append((w, s, e, n, lat, lon, rings))
        except (OSError, SetupError, ValueError):
            log.info("Cannot verify active landmark packs. No landmark cuts.")
            self.blocks.clear()

    def _find_mask(self, cell):
        block = cell.parent(TOP_LEVEL)
        choices = self.blocks.get((block.row, block.col))
        if not choices:
            return None
        import numpy as np
        import shapely

        lat, lon, width, height = cell.frame
        dx, dz = .6*width, .6*height
        east, north = axes(lat)
        shapes = []
        for w, s, e, n, a, b, rings in choices:
            if w > lon+dx or e < lon-dx or s > lat+dz or n < lat-dz:
                continue
            offset = (b-lon)*east, (lat-a)*north
            scale = np.array((east, north))/axes(a)
            local = [np.asarray(r).reshape(-1, 2)*scale+offset for r in rings]
            shapes.append(shapely.Polygon(local[0], local[1:]))
        if not shapes:
            return None
        area = shapely.box(-dx*east, -dz*north, dx*east, dz*north)
        buffered = shapely.buffer(shapes, MARGIN, quad_segs=2)
        hits = shapely.intersects(buffered, area)
        if hits.any():
            result = shapely.union_all(buffered[hits])
            shapely.prepare(result)
            return result

    def protect(self, cell, airport):
        extra = self._mask(cell) if self.blocks else None
        if extra is None:
            return airport
        if airport is None:
            return extra
        import shapely
        result = shapely.union(airport, extra)
        shapely.prepare(result)
        return result
