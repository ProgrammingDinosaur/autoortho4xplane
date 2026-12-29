"""Print the high-rise tables for landmark_data.py from a stock installation.

Run python -m tools.photogrammetry.build_landmark_towers XPLANE_ROOT.
Only the command subset in the measured DSFs is supported. No library art
is emitted. Review new DSFs and library exports before updating the tables.
"""
from collections import defaultdict
from functools import lru_cache
import hashlib
import math
from pathlib import Path
import struct
import sys
import textwrap

import numpy as np
import shapely

from autoortho.photogrammetry import building_dsf as dsf, landmark_data
from autoortho.photogrammetry.geo import axes


def placements(path, digest):
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Unmeasured DSF {path}")
    data = dsf._unpack(path, lambda: None)
    head = dsf._strings(dsf._one(dsf._one(data, b"HEAD"), b"PROP"))
    # Only definitions required even at the lowest object density.
    required = {k: int(v[2:]) for k, v in zip(head[::2], head[1::2]) if v.startswith(b"1/")}
    defs = dsf._one(data, b"DEFN")
    objects, polygons = (dsf._strings(dsf._one(defs, tag)) for tag in (b"OBJT", b"POLY"))
    geo = dsf._one(data, b"GEOD")
    pools = [p for k, p in dsf._atoms(geo) if k == b"POOL"]
    scales = [p for k, p in dsf._atoms(geo) if k == b"SCAL"]
    cmd = dsf._one(data, b"CMDS")
    pos = 0

    def take(fmt):
        nonlocal pos
        values = struct.unpack_from("<"+fmt, cmd, pos)
        pos += struct.calcsize("<"+fmt)
        return values

    decoded = {}
    while pos < len(cmd):
        op, = take("B")
        if op == 1:
            pool, = take("H")
            if pool not in decoded:
                decoded[pool] = dsf._coordinates(pools[pool], scales[pool], (-180, -90, 180, 90))
            coords, _, planes = decoded[pool]
        elif op == 3:
            idx, = take("B")
        elif op in (7, 8):
            ids = take("H") if op == 7 else range(*take("HH"))
            always = planes == 3 and idx >= required.get(b"sim/require_object", len(objects))
            for i in ids:
                # Four-plane objects have explicit elevation. Even a road
                # barrier can be a parapet on a building's raised walkway.
                yield objects[idx].decode(), None if planes == 4 else 0, coords[i:i+1], always
        elif op == 13:
            height, first, end = take("HHH")
            always = planes <= 3 and idx >= required.get(b"sim/require_facade", len(polygons))
            yield polygons[idx].decode(), height, coords[first:end], always
        elif op == 15:
            # Every winding still vetoes a nearby exclusion, even a courtyard.
            height, count = take("HB")
            ends = take(f"{count+1}H")
            yield polygons[idx].decode(), height, coords[ends[0]:ends[-1]], False
        elif op in dsf._FIXED:
            pos += dsf._FIXED[op]
        elif op == 32:
            pos += 1+cmd[pos]
        else:
            raise ValueError(f"Unexpected DSF opcode {op}")


def safe_corners(rows):
    """Test against every placement, including optional objects and non-building polygons."""
    vertices = np.concatenate([points[:, :2] for _, _, points, _ in rows])
    owner = np.repeat(np.arange(len(rows)), [len(points) for _, _, points, _ in rows])
    tree = shapely.STRtree(shapely.points(vertices))

    def choose(i):
        # The runtime half-width is 0.75 m. Leave at least 0.25 m for
        # decimetre vertex rounding, projection and DSF property precision.
        points = rows[i][2]
        x, y = points[:, :2].T
        east, north = axes(y[0])
        for radius in (2., 1.):
            dx, dy = radius/east, radius/north
            corners, hits = tree.query(shapely.box(x-dx, y-dy, x+dx, y+dy))
            blocked = set(corners[owner[hits] != i])
            for j in range(len(points)):
                if j not in blocked:
                    return j
        return None

    return choose


@lru_cache(None)
def tower(path):
    lines = path.read_text(errors="replace").splitlines()
    if not any(line.split()[0:2] in (["LOD", "0"], ["ATTR_LOD", "0"])
               and float(line.split()[2]) >= 15000 for line in lines):
        return None
    if path.suffix == ".fac":
        return any(line.split() == ["RING", "1"] for line in lines) or None
    xyz = np.array([line.split()[1:4] for line in lines if line.startswith(("VT ", "VT\t"))], float)
    if xyz[:, 1].max() < 30:
        return None
    # Only the raised structure. Some anchors are at the foot of one wall.
    hull = shapely.MultiPoint(xyz[xyz[:, 1] > 4, ::2]).convex_hull.simplify(1.)
    return np.array(hull.exterior.coords[:-1])


def generate(root):
    library = root/"Resources/default scenery/1000 autogen"
    exports = defaultdict(list)
    for line in (library/"library.txt").read_text(errors="replace").splitlines():
        words = line.split()
        if words and words[0].startswith("EXPORT") and len(words) >= 3:
            exports[words[-2]].append(words[-1].replace("\\", "/"))

    used, tables = {}, {}
    for tile, (city, digest, _) in landmark_data.TILES.items():
        file = root/("Custom Scenery/X-Plane Landmarks - "+city)/dsf.relative(tile)
        groups = defaultdict(list)
        rows = list(placements(file, digest))
        corner = safe_corners(rows)
        for i, (name, height, points, always) in enumerate(rows):
            if not always:
                continue
            fac = name.startswith(("lib/buildings/facades/generic/high_", "lib/g10/buildings/generic/high_"))
            obj = name.startswith("lib/g10/US/urban_high/") and name.endswith(".obj")
            if not (fac and height >= 30 or obj) or len(exports[name]) != 1:
                continue
            model, = exports[name]
            outline = tower(library/model)
            if outline is None:
                continue
            lon, lat = points[0, :2]
            if fac:
                # Keep EVERY corner for lower packs, even on nearly straight walls.
                xy = (points[:, :2]-[lon, lat])*axes(lat)*[1, -1]
            else:
                angle = math.radians(points[0, 2])
                c, s = math.cos(angle), math.sin(angle)
                xy = outline @ ((c, s), (-s, c))
            xy = np.round(xy, 1)
            polygon = shapely.Polygon(xy)
            # Avoid narrow trim, large halls and whole blocks.
            if (not polygon.is_valid or not 150 <= polygon.area <= 6000
                    or polygon.area < 3*polygon.length or np.linalg.norm(np.ptp(xy, axis=0)) > 160):
                continue
            used[name] = model
            ring = tuple(int(v) if v.is_integer() else float(v) for v in xy.ravel())
            groups[name].append(f"({lat:.9f}, {lon:.9f}, {ring}, {corner(i)}),")
        if groups:
            tables[tile] = groups

    digest = hashlib.sha256((library/"library.txt").read_bytes()).hexdigest()
    print(f'AUTOGEN_SHA256 = "{digest}"')
    print("AUTOGEN = {")
    for name, model in sorted(used.items()):
        print(f'    "{name}": "{model}",')
    print("}\n\nHIGH_RISES = {")
    for tile, groups in tables.items():
        print(f"    {tile}: {{")
        for name, entries in sorted(groups.items()):
            print(f'        "{name}": (')
            for entry in entries:
                print(textwrap.fill(entry, 110, initial_indent=" "*12, subsequent_indent=" "*16))
            print("        ),")
        print("    },")
    print("}")


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
