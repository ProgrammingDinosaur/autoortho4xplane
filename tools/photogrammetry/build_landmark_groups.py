"""Print TOWER_GROUPS after regenerating HIGH_RISES.

Run python -m tools.photogrammetry.build_landmark_groups XPLANE_ROOT.
The resource classifications and geometry here apply only to the measured
DSFs. Inspect new resources before accepting a change of digest.
"""
from collections import defaultdict
from functools import lru_cache
import hashlib
import math
from pathlib import Path
import sys
import textwrap

import numpy as np
import shapely

from autoortho.photogrammetry import building_dsf as dsf, landmark_data, landmarks
from autoortho.photogrammetry.geo import axes
from .build_landmark_towers import placements, safe_corners


def tower_rows(rows, tile):
    """Match by resource, origin AND ring. Some stacks share the same origin."""
    by = defaultdict(list)
    for i, (name, _, pts, always) in enumerate(rows):
        if always:
            by[round(float(pts[0, 1]), 9), round(float(pts[0, 0]), 9), name].append(i)
    for name, buildings in landmark_data.HIGH_RISES[tile].items():
        for a, b, ring, corner in buildings:
            candidates = by[a, b, name]
            if name.endswith(".fac"):
                candidates = [i for i in candidates if offsets(rows[i][2]) == ring]
            i, = candidates
            yield i, (a, b, ring, corner)


def offsets(pts):
    xy = (pts[:, :2]-pts[0, :2])*axes(pts[0, 1])*[1, -1]
    return tuple(np.round(xy, 1).ravel())


def library(root):
    exports = defaultdict(list)
    for folder in ("1000 autogen", "airport scenery", "sim objects", "900 us objects", "900 europe objects"):
        file = root/"Resources/default scenery"/folder/"library.txt"
        if file.is_file():
            for line in file.read_text(errors="replace").splitlines():
                words = line.split()
                if len(words) >= 3 and words[0].startswith("EXPORT"):
                    exports[words[-2]].append(file.parent/words[-1].replace("\\", "/"))
    return exports


@lru_cache(None)
def outline(path):
    vertices = [line.split()[1:4] for line in path.read_text(errors="replace").splitlines()
                if line.startswith(("VT ", "VT\t"))]
    return np.asarray(vertices, float)[:, ::2]


@lru_cache(None)
def agp_radius(path):
    # An AGP is itself a group. Bound the local building meshes irrespective
    # of rotation and keep the entire complex if even this envelope touches.
    objects = []
    commands = defaultdict(list)
    for line in path.read_text(errors="replace").splitlines():
        if words := line.split():
            commands[words[0]].append(words[1:])
    for name, in commands["OBJECT"]:
        objects.append(None if name.startswith("lib/") else path.parent/name)
    scale = np.asarray(commands["TEXTURE_SCALE"][0], float)
    size = np.array([float(commands["TEXTURE_"+d][0][0]) for d in ("WIDTH", "HEIGHT")])
    anchor = np.asarray(commands["ANCHOR_PT"][0], float)
    radii = []
    for x, y, _, index, *_ in commands["OBJ_DRAPED"]+commands["OBJ_GRADED"]:
        child = objects[int(index)]
        if child and not child.name.startswith("light"):
            distance = np.linalg.norm((np.array([x, y], float)-anchor)*size/scale)
            radii.append(distance+np.linalg.norm(outline(child), axis=1).max())
    return max(radii)+1.


# Parking_1 is a draped line of cars. Garage_*, parking_garages, roof
# attachments, terminal walls, columns and bridges are building parts.
GROUND = (
    "/Parking/", "/Parking_Items/", "/Vehicles/", "/ground/", "/landscape/", "/cars/", "/piers/",
    "/forests/", "/streetlights/", "/garden/", "/goods/", "/lights/", "/public_area/", "/ships/",
    "/street/", "/Barriers/", "CafeTbls", "tennis_net", "ProjRdDrp", "Amen", "Flagpole", "ad_sign",
    "Ramp_Equipment/cargo", "Cargo_", "Luggage_Truck",
)


def footprints(tile, rows, exports):
    entries = landmark_data.TILES[tile][2]
    named = {(round(a, 6), round(b, 6), r): rings for a, b, r, _, rings in entries}
    scale = np.array(axes(tile[0]+.5))
    shapes, labels = {}, {}
    for i, (name, height, pts, _) in enumerate(rows):
        if not name.endswith((".fac", ".obj", ".agp")):
            continue
        b, a = pts[0, :2]
        key = round(float(a), 6), round(float(b), 6), name
        xy = (pts[:, :2]-tile[::-1])*scale*[1, -1]
        if key in named:
            if not named[key]:  # Flags, palms, lights, paths and other ground details.
                continue
            shapes[i] = shapely.union_all([
                shapely.Polygon(np.asarray(exterior).reshape(-1, 2)/axes(a)*scale+xy[0])
                for exterior, *_ in named[key]])
            labels[i] = "named"
        elif name.endswith(".fac"):
            if any(s in name for s in ("/Parking/", "/Fence_Facades/", "/fencing/", "/piers/",
                                       "fencing_Wall", "wall_res_stucco")):
                continue
            shape = shapely.Polygon(xy) if len(xy) >= 3 else None
            shapes[i] = shape if shape and shape.is_valid else shapely.MultiPoint(xy).convex_hull
        elif name.startswith("lib/street/streetlights/"):
            continue  # Street lights at measured road elevation.
        elif height is None or not any(s in name for s in GROUND):
            paths = exports[name]
            if not paths:
                raise ValueError(f"Unreviewed building {name}")
            if name.endswith(".agp"):
                radius = max(map(agp_radius, paths))
                shapes[i] = shapely.Point(xy[0]).buffer(radius*1.02)
                labels[i] = "AGP"
            else:
                angle = math.radians(pts[0, 2])
                c, s = math.cos(angle), math.sin(angle)
                vertices = np.concatenate([outline(path) for path in paths])
                local = vertices @ ((c, s), (-s, c))/axes(a)*scale+xy[0]
                shapes[i] = shapely.MultiPoint(local).convex_hull
    return shapes, labels


def connected(shapes, towers):
    """Flood through all placements, including pieces below the tower threshold."""
    ids = list(shapes)
    tree = shapely.STRtree(list(shapes.values()))
    seen = set()
    for i in towers:
        if i in seen:
            continue
        group = {i}
        stack = [i]
        while stack:
            # Include sub-decimetre seams and projection rounding at shared walls.
            for j in tree.query(shapes[stack.pop()], predicate="dwithin", distance=.25):
                other = ids[j]
                if other not in group:
                    group.add(other)
                    stack.append(other)
        seen.update(group)
        yield group


def groups(tile, rows, exports):
    scale = np.array(axes(tile[0]+.5))
    towers = dict(tower_rows(rows, tile))
    ids = {i: j for j, i in enumerate(towers)}
    shapes, labels = footprints(tile, rows, exports)
    parts = list(connected(shapes, towers))
    owner = {i: j for j, group in enumerate(parts) for i in group}
    choose = safe_corners(rows)

    # Only the existing outlines can cut the scan. A dependency is directed:
    # a kept tower can cut a neighbour's low wing without the reverse being true.
    cuts = {i: shapes[i] for i in labels if labels[i] == "named"}
    for i, (a, b, ring, corner) in towers.items():
        assert choose(i) == corner
        origin = np.array([b-tile[1], tile[0]-a])*scale
        cuts[i] = shapely.Polygon(np.asarray(ring).reshape(-1, 2)/axes(a)*scale+origin)
    keys = list(cuts)
    tree = shapely.STRtree(list(cuts.values()))
    for group in parts:
        members = tuple(sorted(ids[i] for i in group if i in towers))
        required = set()
        veto = {labels[i] for i in group if i in labels}
        extras = []
        for i in sorted(group):
            # Match the cut margin in Index, plus projection and rounding slack.
            for k in tree.query(shapes[i], predicate="dwithin", distance=landmarks.MARGIN+.3):
                other = keys[k]
                if other in group:
                    continue
                if other in towers:
                    required.add(owner[other])
                else:
                    veto.add("landmark cut")
            if labels.get(i) == "named":
                continue
            corner = choose(i)
            if corner is None:
                veto.add("shared")
            if i not in towers:
                name, _, pts, _ = rows[i]
                b, a = pts[0, :2]
                # For the lower layer retain every vertex, even in a vetoed stack.
                ring = ()
                if name.endswith(".fac"):
                    ring = tuple(int(round(v*10)) for v in offsets(pts)[2:])
                extras.append((round(float(a), 9), round(float(b), 9), corner, ring))
        reason = next((v for v in ("named", "AGP", "shared", "landmark cut") if v in veto), None)
        west, top, east, bottom = shapely.total_bounds([shapes[i] for i in group])
        extent = (tile[1]+west/scale[0], tile[0]-bottom/scale[1], tile[1]+east/scale[0], tile[0]-top/scale[1])
        yield members, len(group), reason, tuple(sorted(required)), tuple(round(float(v), 9) for v in extent), extras


def render(tile, entries):
    yield f"    {tile}: ("
    for members, size, reason, required, extent, extras in entries:
        yield f"        ({members}, {size}, {reason!r}, {required},"
        yield f"         {extent}, "+("(" if extras else "()),")
        if extras:
            for a, b, corner, ring in extras:
                row = f"({a:.9f}, {b:.9f}, {corner}, {ring}),"
                yield textwrap.fill(row, 112, initial_indent=" "*12, subsequent_indent=" "*16)
            yield "        )),"
    yield "    ),"


def source_digest():
    # Group indices and cut dependencies rely on both the tower order and
    # the named outlines. Regenerate if either table or the margin changes.
    tiles = [landmark_data.TILES[t] for t in landmark_data.HIGH_RISES]
    source = landmarks.MARGIN, landmark_data.HIGH_RISES, tiles
    return hashlib.sha256(repr(source).encode()).hexdigest()


def generate(root):
    exports = library(root)
    print(f'TOWER_GROUP_SOURCE = "{source_digest()}"')
    print("TOWER_GROUPS = {")
    for tile in landmark_data.HIGH_RISES:
        city, digest, _ = landmark_data.TILES[tile]
        file = root/("Custom Scenery/X-Plane Landmarks - "+city)/dsf.relative(tile)
        rows = list(placements(file, digest))
        print(*render(tile, groups(tile, rows, exports)), sep="\n")
    print("}")


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
