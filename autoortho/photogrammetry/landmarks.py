"""Protect active X-Plane Landmarks in the same coordinate frame as airports."""
from collections import defaultdict
from functools import lru_cache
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


def installed(root, raw, *, below=None, hide_only=False):
    """An INI entry alone is insufficient. Require the measured DSF and the model."""
    enabled = {name.casefold(): (i, name) for i, on, name in pack.entries(raw) if on}
    for tile, (city, digest, entries) in landmark_data.TILES.items():
        found = enabled.get(("Custom Scenery/X-Plane Landmarks - "+city).casefold())
        if not found:
            continue
        priority, name = found
        if below is not None and priority <= below:
            continue
        if hide_only and not any(entry[3] == "hide" for entry in entries):
            continue
        folder = root/name
        try:
            # Hash the small compressed tile once, never hundreds of megabytes of OBJ.
            with (folder/dsf.relative(tile)).open("rb") as f:
                content = f.read((1 << 20)+1)
            if len(content) > 1 << 20 or hashlib.sha256(content).hexdigest() != digest:
                log.info("Unknown landmark tile in %s. No cuts for %s", city, tile)
                continue
            present = {r: _present(folder, r) for r in dict.fromkeys(e[2] for e in entries)}
        except OSError:
            continue
        for lat, lon, resource, choice, rings in entries:
            if present[resource]:
                if choice == "eiffel":
                    choice = landmark_data.EIFFEL
                yield priority, tile, lat, lon, resource, choice, rings


def _anchors(lat, lon, resource, parts):
    if not resource.endswith(".fac"):
        yield dsf.Zone("obj", lon, lat)
        return
    # One excluded vertex can remove the entire facade.
    east, north = axes(lat)
    for exterior, *_ in parts:
        for x, z in zip(exterior[::2], exterior[1::2]):
            yield dsf.Zone("fac", lon+x/east, lat-z/north)


def reservations(root, raw):
    """Keep original landmark anchors and buildings in verified gaps in the scan."""
    index, _ = pack._line(raw)
    tiles = {}
    for tile, blocks in landmark_data.BARE_BLOCKS.items():
        holes = {"/".join(f"{v:.9f}" for v in box) for box in blocks}
        tiles[tile] = {"sim/exclude_obj": holes, "sim/exclude_fac": holes.copy()}
    for _, tile, lat, lon, resource, choice, parts in installed(root, raw, below=index):
        # Even a low-priority landmark must survive if the upper layer is off.
        if choice in ("keep", "cut", "hide"):
            kinds = tiles.setdefault(tile, {})
            for zone in _anchors(lat, lon, resource, parts):
                kinds.setdefault("sim/exclude_"+zone.kind, set()).add(zone.value())
    return {tile: {k: tuple(sorted(v)) for k, v in kinds.items()} for tile, kinds in tiles.items()}


def _subtract(box, holes):
    """Sweep the rows and rejoin equal spans. A park can contain 400 lamps."""
    w, s, e, n = box
    gaps = sorted((max(w, a), max(s, b), min(e, c), min(n, d))
                  for a, b, c, d in holes if a < e and c > w and b < n and d > s)
    if not gaps:
        yield box
        return
    levels = sorted({s, n} | {y for _, bottom, _, top in gaps for y in (bottom, top)})
    live = {}
    for y, next_y in zip(levels, levels[1:]):
        x, current = w, {}
        for left, bottom, right, top in gaps:
            if bottom < next_y and top > y:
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
    return rules


def _excluded(rules, anchors):
    return any(w <= a.lon <= e and s <= a.lat <= n
               for a in anchors for w, s, e, n in rules.get(a.kind, ()))


class Index:
    """One per scenery order. Only construct polygons for nearby models."""

    def __init__(self, root):
        self.blocks = defaultdict(list)
        self._mask = lru_cache(maxsize=512)(self._find_mask)
        try:
            root = Path(root)
            raw = pack.read_ini(root)
            layer, active = pack._line(raw)
            rules = {}
            for priority, tile, lat, lon, resource, choice, parts in installed(root, raw):
                if not parts or choice not in ("cut", "hide"):
                    continue
                if choice == "hide":
                    from .exclusion_layer import hidden
                    if hidden(root, raw, priority, tile, lat, lon):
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
            shape = shapely.Polygon(local[0], local[1:]).buffer(MARGIN, quad_segs=2)
            if shape.intersects(shapely.box(-dx*east, -dz*north, dx*east, dz*north)):
                shapes.append(shape)
        if shapes:
            result = shapely.union_all(shapes)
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
