"""Offline connectivity checks for local AutoOrtho Photo models.

Pass exported tile folders containing mesh.obj and manifest.json. This
only reads the supplied files. Counts describe disconnected geometry,
never instructions to remove it. Call inspect_mesh with a verified
airport polygon to separate known cut edges from interior candidates.
"""
import argparse
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path

import numpy as np
import shapely

from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.scenery import Terrain


@dataclass(frozen=True)
class Island:
    faces: int
    min_agl: float
    east: float
    south: float
    height: float
    near_boundary: bool
    near_airport: bool | None
    nearby_surface: bool


def _groups(xyz, faces):
    # Merge positions to OBJ precision across UV and material splits.
    points = np.ascontiguousarray(np.rint(xyz * 1000), dtype=np.int32)
    unique, ids = np.unique(points.view("V12").ravel(), return_inverse=True)
    corners = ids.reshape(-1)[faces]
    roots = np.arange(len(unique))
    for _ in range(48):
        labels = roots[corners]
        if (labels == labels[:, :1]).all():
            return labels[:, 0]
        np.minimum.at(roots, labels, labels.min(axis=1, keepdims=True))
        roots = roots[roots]
    raise ValueError("Incomplete connectivity analysis")


def inspect_mesh(cell, xyz, faces, agl, *, protected=None, mask_known=False):
    """Find whole components above 5 m with a conservative proximity test."""
    if not len(faces):
        return []
    if (not np.isfinite(xyz).all() or not np.isfinite(agl).all() or len(xyz) != len(agl)
            or faces.min() < 0 or faces.max() >= len(xyz)):
        raise ValueError("Invalid mesh")
    groups = _groups(xyz, faces)
    tri = xyz[faces]
    low, high = tri.min(axis=1), tri.max(axis=1)
    # Only investigate components with no connection down to the ground.
    grounded = np.unique(groups[agl[faces].min(axis=1) <= 5.])
    candidates = np.flatnonzero(~np.isin(groups, grounded))
    order = candidates[np.argsort(groups[candidates])]
    result = []
    for idx in np.split(order, np.flatnonzero(np.diff(groups[order])) + 1):
        if not len(idx):
            continue
        vertices = np.unique(faces[idx])
        points = xyz[vertices]
        left, right = points.min(axis=0), points.max(axis=0)
        # An intersection is only possible support. An empty expanded box
        # rules out contact with every other triangle in this export.
        nearby = ((groups != groups[idx[0]]) & (high >= left-1.5).all(axis=1)
                  & (low <= right+1.5).all(axis=1))
        xz = points[:, (0, 2)]
        near_airport = False if mask_known else None
        if protected is not None:
            near_airport = bool(shapely.dwithin(protected, shapely.points(xz), 5.).any())
        east, south = xz.mean(axis=0)
        result.append(Island(len(idx), float(agl[vertices].min()), float(east), float(south),
                             float(right[1]-left[1]), bool((np.abs(xz) >= np.array(cell.size)/2-2).any()),
                             near_airport, bool(nearby.any())))
    return result


def inspect_export(folder, *, airports=None):
    manifest = json.loads((folder/"manifest.json").read_bytes())
    row, inputs = manifest["row"], manifest["inputs"]
    cell = Cell.at(row["lat"], row["lon"])
    terrain = Terrain(tuple(inputs["terrain"]), int(inputs["water"], 16))
    obj = (folder/"mesh.obj").read_bytes()
    if hashlib.sha256(obj).hexdigest() != manifest["obj"]:
        raise ValueError("OBJ does not match manifest")
    lines = obj.splitlines()
    n = int(lines[5].split()[1])
    xyz = np.fromstring(b" ".join(line[3:] for line in lines[6:n+6]), sep=" ").reshape(n, 8)[:, :3]
    indices = b" ".join(line.partition(b" ")[2] for line in lines[n+6:] if line.startswith(b"IDX"))
    faces = np.fromstring(indices, sep=" ", dtype=np.int32).reshape(row["triangles"], 3)
    ground, _ = terrain.sample(xyz[:, (0, 2)], cell)
    mask = None
    if airports is not None:
        mask = airports.mask(cell, margin=35.) if inputs.get("version") == 4 else airports.mask(cell)
        if mask is not None and shapely.disjoint(mask, shapely.box(*(-np.array(cell.size)*.6),
                                                                  *(np.array(cell.size)*.6))):
            mask = None
        if hashlib.sha256(mask.wkb if mask is not None else b"").hexdigest() != inputs["airport"]:
            raise ValueError("Airport mask does not match export")
    return inspect_mesh(cell, xyz, faces, xyz[:, 1]+row["altitude"]-ground,
                        protected=mask, mask_known=airports is not None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", type=Path, nargs="+")
    for folder in parser.parse_args().folders:
        print(json.dumps(dict(tile=folder.name, groups=[asdict(g) for g in inspect_export(folder)])))
