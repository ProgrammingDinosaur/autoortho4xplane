"""Optional close-up refinement of an already displayed L20 footprint."""
from collections import Counter
from dataclasses import replace

import numpy as np

from . import rocktree
from .elevation import SIDE, decode
from .planner import CLOSE_PIXELS
from .rocktree import matching, Unavailable
from .scenery import _grid, _interpolate
from .visibility import project, same_view

# A level-20 page covers both deeper levels. Never walk the entire subtree.
MAX_PAGES = 2
LIMITS = {21: 8, 22: 4}


def targets(view, cell, groups, terrain, mask, prior, level):
    """Rank exact parent triangles, including the vertical octant bit.

    One centre vote cannot identify which side of a tall building matters.
    Keep the original screen and source-face correspondence through projection.
    Only use evidence from the current admitted L20 or L21 groups.
    """
    if (not view or not view.width or not view.height or view.agl < 0
            or terrain.water or not groups or level not in LIMITS):
        return ()
    pieces = [(key, p) for key, (_, parts) in groups.items() for p in parts if p.octants is not None]
    if not pieces or sum(len(p.faces) for _, p in pieces) > 65000:
        return ()
    pts = np.concatenate([p.xyz for _, p in pieces])
    if prior:
        pts[:, 1] += _interpolate(decode(prior), *_grid(pts[:, (0, 2)], cell.size, SIDE, terrain.place))
    offset = np.cumsum([0]+[len(p.xyz) for _, p in pieces[:-1]])
    faces = np.concatenate([p.faces+i for (_, p), i in zip(pieces, offset)])
    projected = project(view, cell, pts, faces, 0.)
    if projected is None:
        return ()
    hit, indices, span, radius = projected
    ground, wet = terrain.sample(hit[:, (0, 2)], cell)
    # The projected L20 footprint must be prominent in the central view.
    # A narrower FOV can justify the same work from farther away.
    close = (span >= CLOSE_PIXELS[level]) & (radius < .92)
    close &= (hit[:, 1] > ground+2.) & ~wet
    if mask is not None:
        import shapely
        close &= ~shapely.intersects_xy(mask, hit[:, 0], hit[:, 2])
    if close.sum() < 8:
        return ()
    ends = np.cumsum([len(p.faces) for _, p in pieces])
    scores, hits = Counter(), Counter()
    for i in np.flatnonzero(close):
        pos = int(np.searchsorted(ends, indices[i], side="right"))
        key, piece = pieces[pos]
        local = int(indices[i]-(ends[pos-1] if pos else 0))
        bit = int(piece.octants[local])
        if not 0 < bit <= 128 or bit & (bit-1):
            continue
        candidate = key, bit.bit_length()-1
        scores[candidate] += float(1./(1.+2.*radius[i])**2)
        hits[candidate] += 1
    return tuple(k for k, _ in scores.most_common() if hits[k] >= 2)


def refine(builder, job, detail, plan, mask, base, reserved):
    """Operate only on the receiver. A refusal or cancellation always propagates."""
    source = builder.source
    view = job.camera
    cell = job.pick.cell
    fit = (builder.alignment.quarter(job, cell) if cell.level > 16
           else builder.alignment.begin(job, cell, detail.epoch))
    prior = fit.prior if fit else b""
    pages = {}
    groups = {}
    for key, children in plan.leaves.items():
        for node in detail.deeper.get(key, ()):
            digit = int(node.path[-1])
            if digit in children and not node.flags & 4:
                groups[(*key, digit)] = node, children[digit]

    def check():
        builder._check("cpu")
        if (not same_view(view, job.camera) or builder.leaf_target != job.deep_target
                or builder.detail_target not in job.focus or not builder.gate.clear("network", "disk")):
            job.interrupted = True
            raise Unavailable("Close-up no longer eligible")
        if source.epoch != detail.epoch or source.clock() >= source.expires:
            raise Unavailable("Close-up revision expired")

    # Reserve room for every unchanged chart in the same 2048 px atlas.
    # Dense districts tend to carry several materials per source node.
    slots = 4 if len(base) >= 28 else 6 if len(base) >= 20 else 8
    start = 21
    if job.previous_fine:
        # Restore the entire L21 footprint first. No cache miss here is
        # allowed to request a parent or even a replacement metadata page.
        check()
        groups = plan.restore_fine(source, cell, job.previous_fine, groups, pages, base, reserved)
        if not groups:
            raise Unavailable("Close-up L21 parents no longer resident")
        start = 22
    checked = 0
    for level in range(start, job.max_level+1):
        check()
        available = rocktree.MAX_PARTS-len(base)-len(reserved)
        if available <= 0:
            break
        votes = targets(view, cell, groups, job.terrain, mask, prior, level)
        if not votes:
            break
        checked = level
        selected = {}
        left = min(available, LIMITS[level], slots if level == 21 else slots//2)
        for key, digit in votes:
            node, parts = groups[key]
            prefix = node.path[:20]
            if prefix not in pages:
                if level > 21 or len(pages) >= MAX_PAGES:
                    continue
                check()
                pages[prefix] = source._bulk(prefix, node.bulk)
            child = pages[prefix].get(node.path+str(digit))
            if child and not child.flags & 8 and matching(parts, (child,)):
                selected.setdefault(key, []).append(child)
                left -= 1
                if not left:
                    break
        next_groups = {}
        for key, children in selected.items():
            check()
            parent, parts = groups[key]
            branch = replace(detail, parent=parent, start=0, stop=len(parts),
                             children=tuple(children), allow_deep=level < job.max_level)
            owners = {id(p) for p in parts}
            other = [*base, *(p for p in reserved if id(p) not in owners)]
            result = source.child_groups(cell, parts, branch, check, reserved=other)
            plan.finer[key] = result
            for child in children:
                digit = int(child.path[-1])
                reserved.extend(result[digit])
                if not child.flags & 4:
                    next_groups[(*key, digit)] = child, result[digit]
        groups = next_groups
        if not groups:
            break
    return checked
