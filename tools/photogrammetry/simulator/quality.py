"""Optional conversion diagnostics. Never persist source packets or vertex arrays."""
import io
import json
import time
from threading import local
from unittest.mock import patch

import numpy as np
import shapely
from PIL import Image

from autoortho.photogrammetry import scenery
from autoortho.photogrammetry.builder import Builder
from autoortho.photogrammetry.elevation import decode


def exposed(xyz, faces, *, with_face=False):
    """One-sided edges after merging only position to OBJ export precision."""
    key = np.ascontiguousarray(np.rint(xyz*1000), dtype=np.int32).view("V12").ravel()
    _, first, ids = np.unique(key, return_index=True, return_inverse=True)
    tri = ids.reshape(-1)[faces].astype(np.int32)
    edges = np.concatenate((tri[:, [0, 1]], tri[:, [1, 2]], tri[:, [2, 0]]))
    pairs = np.sort(edges, axis=1)
    keys = np.ascontiguousarray(pairs).view("V8").ravel()
    _, i, count = np.unique(keys, return_index=True, return_counts=True)
    which = i[count == 1]
    result = first[edges[which]]
    if with_face:
        return result, which % max(1, len(faces))
    return result


def _split_strips(cell, triangles, level):
    """Flag elevated open edges on thin vertical strips along an octree split.

    An overlapping pair of skirts can expose both lower edges without a hole.
    Only flag triangles flat against a split plane, including the third point.
    A real facade may coincide with a split, so retain the raw totals too.
    """
    count = 1 << (min(max(16, level), 22)-15)
    margin = .35
    xz = triangles[:, :, (0, 2)]
    width = np.asarray(cell.size)
    plane = np.rint((xz[:, :1]/width+.5)*count)
    delta = xz-(plane/count-.5)*width
    on_split = ((np.abs(delta).max(axis=1) <= margin) & (np.ptp(xz, axis=1) <= .06)
                & (plane[:, 0] > 0) & (plane[:, 0] < count))
    return on_split.any(axis=1)


def profile(cell, xyz, faces, agl, mask, level=18):
    """Screening metrics. T-junctions, source overlaps and true gaps all produce edges."""
    edges, sources = exposed(xyz, faces, with_face=True)
    ends = agl[edges]
    pos = xyz[edges][..., (0, 2)]
    length = np.linalg.norm(pos[:, 1] - pos[:, 0], axis=1)
    high = ends.min(axis=1) > 3
    step = (ends.min(axis=1) > .08) & (ends.max(axis=1) <= 1.601)
    border = (np.abs(pos) >= np.array(cell.size)/2-2).any(axis=(1, 2))
    near = np.zeros(len(edges), bool)
    if mask is not None and len(pos):
        near = shapely.dwithin(mask, shapely.points(pos.mean(axis=1)), 5.)
    internal = high & ~border & ~near
    strips = np.zeros(len(edges), bool)
    if internal.any():
        strips[internal] = _split_strips(cell, xyz[faces[sources[internal]]], level)
    a, b, c = xyz[faces].transpose(1, 0, 2)
    area = np.cross(b-a, c-a)*.5
    roof = np.maximum(0, area[:, 1])
    walls = np.linalg.norm(area[:, (0, 2)], axis=1)
    def metres(where):
        return round(float(length[where].sum()), 2)
    return dict(faces=len(faces), high_edges=int(high.sum()), high_m=metres(high),
                border_high_m=metres(high & border), airport_high_m=metres(high & near),
                split_strip_m=metres(strips), interior_other_m=metres(internal & ~strips),
                low_open_m=metres(step), roof_m2=round(float(roof.sum()), 2),
                wall_m2=round(float(walls.sum()), 2))


def deformation(before, after, faces):
    """Compare surviving, moved faces at the precision used by OBJ8."""
    before, after = np.round(before, 3), np.round(after, 3)
    touched = np.any(before != after, axis=1)
    changed = faces[touched[faces].any(axis=1)]

    def normals(points):
        a, b, c = points[changed].transpose(1, 0, 2)
        return np.cross(b-a, c-a)

    first, last = normals(before), normals(after)
    a, b = np.linalg.norm(first, axis=1), np.linalg.norm(last, axis=1)
    valid = a > 1.e-5
    dot = np.einsum("ij,ij->i", first, last)
    return dict(changed=len(changed), collapsed=int((valid & (b <= 1.e-5)).sum()),
                flipped=int((valid & (dot < 0)).sum()), stretched=int((valid & (b > 3*a)).sum()))


def fitted(cell, parts, terrain, origin, mask):
    xyz = np.concatenate([p.xyz for p in parts])
    offsets = np.cumsum([0]+[len(p.xyz) for p in parts[:-1]])
    faces = np.concatenate([p.faces + offset for p, offset in zip(parts, offsets)])
    ground, _ = terrain.sample(xyz[:, (0, 2)], cell)
    return profile(cell, xyz, faces, xyz[:, 1]+origin-ground, mask, max(p.level for p in parts))


def protected_hits(parts, mask):
    """Independently test final, millimetre-rounded footprints, including walls."""
    if mask is None:
        return 0
    hits = 0
    for piece in parts:
        points = np.round(piece.xyz[:, (0, 2)], 3)
        for start in range(0, len(piece.faces), 4096):
            tri = points[piece.faces[start:start+4096]]
            shape = shapely.convex_hull(shapely.multipoints(tri))
            hits += int(shapely.intersects(mask, shape).sum())
    return hits


def install(stack, folder, centre=None):
    """Profile real fits and a read-only counterfactual with the airport cut omitted.

    The counterfactual never reaches conversion, catalog or renderer. This option
    includes extra CPU work and must stay off during performance comparisons.
    """
    log = stack.enter_context((folder/"mesh-audit.jsonl").open("x", encoding="utf-8"))
    original, finish, pack = scenery.fit, Builder._finish, scenery.atlas
    def emit(kind, **fields):
        log.write(json.dumps(dict(at=time.monotonic(), kind=kind, **fields),
                             separators=(",", ":"), allow_nan=False)+"\n")
        log.flush()

    def fit(cell, pieces, terrain, protected=None, synthetic=False, *, added=0, skipped=None, profile=None):
        try:
            result = original(cell, pieces, terrain, protected, synthetic, added=added, skipped=skipped, profile=profile)
        except scenery.ClippedReplacement as exc:
            emit("clipped", grid=cell.key, added=added, indices=exc.indices)
            raise
        final = fitted(cell, result[0], terrain, result[1], protected)
        # Reuse the accepted field in both diagnostics. Neither is allowed
        # to mutate the pending conversion or feed measurements into history.
        measured = scenery.Profile(prior=profile.result if profile else b"")
        uncut = None
        if protected is not None:
            try:
                extra = original(cell, pieces, terrain, None, synthetic, profile=measured)
                uncut = fitted(cell, extra[0], terrain, extra[1], protected)
            except (scenery.Unavailable, ValueError):
                # A failed diagnostic must never reject the real protected fit.
                pass
        from .grade import observe
        try:
            def align(c, parts, xyz, agl, wet):
                return scenery._alignment(c, parts, terrain, xyz, agl, wet, measured)
            source = observe(cell, centre, pieces, terrain, None if synthetic else align)
            output = observe(cell, centre, result[0], terrain, None, result[1])
            shift = decode(measured.result or measured.prior)
            emit("grade", grid=cell.key, source=source, output=output,
                 protected_hits=protected_hits(result[0], protected),
                 min_lift_m=round(float(shift.min()), 1), max_lift_m=round(float(shift.max()), 1),
                 raw_error_m=round(result[4], 3), fitted_error_m=round(result[2], 3))
        except (scenery.Unavailable, ValueError, ArithmeticError) as exc:
            emit("grade", grid=cell.key, error=str(exc)[:96])
        emit("fit", grid=cell.key, added=added, source_faces=sum(len(p.faces) for p in pieces),
             uncut=uncut, final=final, skipped=skipped or [])
        return result

    def rectangles(parts):
        charts = []
        for p in parts:
            with Image.open(io.BytesIO(p.jpeg), formats=["JPEG"]) as im:
                length, (x, y, right, bottom) = scenery._chart(im, np.clip(p.uv, 0., 1.))
                charts.append((p.level, length, right-x, bottom-y))
        return charts

    # The partitioner can exchange U and V independently for each chart.
    # Observe its accepted orientation. Repacking would add work and guessing
    # from the aspect ratio fails for narrow or nearly collinear UVs.
    # Older frozen workers select orientation only in the deep layout.
    layout_name = "_denser_layout" if hasattr(scenery, "_denser_layout") else "_deep_layout"
    layout = getattr(scenery, layout_name)
    audit = local()

    def observe_layout(*args, **kw):
        result = layout(*args, **kw)
        if result is not None:
            audit.turned = {i for i, pos in enumerate(result) if len(pos) > 6 and pos[6]}
        return result

    def atlas(parts, *args, **kw):
        audit.turned = set()
        try:
            bitmap, uv = pack(parts, *args, **kw)
        except scenery.Unavailable as exc:
            # Chart dimensions are enough to reproduce a packing rejection
            # without retaining any source image, face or texture coordinate.
            emit("rejected_layout", reason=str(exc)[:80], added=kw.get("added"),
                 deep=kw.get("deep"), base_count=kw.get("base_count"), charts=rectangles(parts))
            raise
        # Aggregate the retained texel density separately for each source
        # level. The DDS resolution alone says little about a single chart.
        cursor = 0
        materials = []
        for p in parts:
            n = len(p.xyz)
            with Image.open(io.BytesIO(p.jpeg), formats=["JPEG"]) as im:
                source = np.ptp(np.clip(p.uv, 0, 1), axis=0)*im.size
                atlas_span = np.ptp(uv[cursor:cursor+n], axis=0)*bitmap.size
                turned = len(materials) in audit.turned
                if turned:
                    atlas_span = atlas_span[::-1]
                use = source > 1.
                ratio = float(np.min(atlas_span[use]/source[use])) if use.any() else None
                materials.append(dict(level=p.level, source=im.size, faces=len(p.faces), transposed=turned,
                                      retained=round(ratio, 4) if ratio is not None else None))
            cursor += n
        emit("atlas", side=bitmap.width, charts=materials, rectangles=rectangles(parts),
             added=kw.get("added"), deep=kw.get("deep"), base_count=kw.get("base_count"))
        return bitmap, uv

    def layers(cell, groups, terrain, mask):
        return {digit: dict(parts=len(v), raised=round(scenery.raised_area(cell, v, terrain, mask)))
                for digit, v in groups.items()}

    def inspect(builder, job, outcome, context, revision, mask, parts, mixed):
        try:
            return finish(builder, job, outcome, context, revision, mask, parts, mixed)
        finally:
            catalog = outcome.catalog
            nodes = {(code, digit, int(node.path[-1])): node
                     for (code, digit), children in (catalog.deeper.items() if catalog else ())
                     for node in children}
            emit("result", grid=job.pick.cell.key, level=job.level, focus=job.focus,
                 retained_leaves=outcome.retained_leaves, finer=outcome.fine_applied,
                 terminal_leaves=sum(1 for k in outcome.deep_applied if k in nodes and nodes[k].flags & 4),
                 known_leaves=sum(k in nodes for k in outcome.deep_applied),
                 available=sorted(catalog.branches) if catalog else [],
                 deeper=sorted(catalog.deeper) if catalog else [],
                 applied=outcome.applied, deep=outcome.deep_target, requested=job.deep_target,
                 selected=mixed.target if mixed else (), preview=job.preview, fill=job.expand,
                 visible=outcome.sight.focus if outcome.sight else (),
                 near=outcome.sight.deep if outcome.sight else (),
                 l20_candidates=getattr(outcome.sight, "neighbours", ()),
                 l20_selected=getattr(job.survey, "neighbours", ()) if hasattr(job, "survey") else (),
                 l20_accepted=getattr(outcome, "adjacent_leaves", ()),
                 groups={code: layers(job.pick.cell, groups, job.terrain, mask)
                         for code, (_, groups) in mixed.branches.items()} if mixed else {},
                 leaves={f"{code}.{digit}": layers(job.pick.cell, leaves, job.terrain, mask)
                         for (code, digit), leaves in mixed.leaves.items()} if mixed else {},
                 deep_plan=job.deep_plan, deep_applied=outcome.deep_applied,
                 reason=outcome.fallback_reason, visible_candidate=outcome.row is not None)
    stack.enter_context(patch.object(scenery, "fit", fit))
    stack.enter_context(patch.object(scenery, layout_name, observe_layout))
    stack.enter_context(patch.object(scenery, "atlas", atlas))
    stack.enter_context(patch.object(Builder, "_finish", inspect))


def totals(repairs):
    """Separate water, base revisions and detailed exports in offline results."""
    groups = {}
    for item in repairs:
        key = item["level"], item["wet"]
        row = groups.setdefault(key, dict(level=key[0], wet=key[1], exports=0, before=0., after=0.,
                                          rejected=0, changed=0, collapsed=0, flipped=0, stretched=0))
        row["exports"] += 1
        row["rejected"] += item["rejected"]
        for name in ("before", "after"):
            row[name] = round(row[name]+item[name]["low_open_m"], 2)
        for name, n in item["deformation"].items():
            row[name] += n
    return [groups[k] for k in sorted(groups)]


def restage(export, tiles):
    """Apply just the post-cut surface work to an existing validated OBJ8.

    This cannot restore any missing source triangle. Keep vertex order and
    BC1 bytes so detail boundaries and UVs continue to describe this asset.
    Write new immutable identities only to the disposable simulator folder.
    """
    from autoortho.photogrammetry import store
    from .mesh import read_asset

    row, cell = export.record.row, export.cell
    model = read_asset(export.folder.parent, row.asset.hex())
    raw = (export.folder/"manifest.json").read_bytes()
    if store._digest(raw)[:32] != row.asset.hex():
        raise ValueError("Saved asset changed during simulation setup")
    manifest = json.loads(raw)
    xyz = model.vertices[:, :3].astype(float)
    faces = model.indices.reshape(-1, 3)[:, [0, 2, 1]]
    ground, _ = export.terrain.sample(xyz[:, (0, 2)], cell)
    above = xyz[:, 1]+row.altitude-ground
    before = profile(cell, xyz, faces, above, None, model.meta['level'])
    rejected = scenery.repair(cell, xyz, faces, above, water=bool(export.terrain.water))
    if len(rejected):
        faces = np.delete(faces, rejected, axis=0)
    xyz.round(3, out=xyz)
    after = profile(cell, xyz, faces, xyz[:, 1]+row.altitude-ground, None, model.meta['level'])
    changes = deformation(model.vertices[:, :3].astype(float), xyz, faces)
    uv = model.vertices[:, 6:]
    blob, n = scenery.obj8([scenery.Piece(xyz, uv, faces, b"")], uv)
    if model.lit:
        from autoortho.photogrammetry.night import illuminate
        blob = illuminate(blob, model.lit)
    manifest["row"].update(geometry=len(blob), triangles=n)
    manifest["obj"] = store._digest(blob)
    raw = store._serialize(manifest)
    asset = store._digest(raw)[:32]
    folder = tiles/("pg-"+asset)
    folder.mkdir(parents=True)
    (folder/"manifest.json").write_bytes(raw)
    (folder/"mesh.obj").write_bytes(blob)
    (folder/"texture.dds").write_bytes(model.dds)
    if model.lit:
        (folder/store.LIT_FILE).write_bytes(model.lit)
    return dict(source=row.asset.hex(), asset=asset, grid=cell.key, level=export.level,
                rejected=len(rejected), lowered=int((xyz[:, 1] < model.vertices[:, 1].astype(float).round(3)).sum()),
                wet=bool(export.terrain.water), deformation=changes, before=before, after=after)
