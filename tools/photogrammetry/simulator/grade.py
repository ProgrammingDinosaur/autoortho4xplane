"""Height diagnostics for the optional mesh audit. Persist area statistics only."""

import numpy as np

from autoortho.photogrammetry.geo import axes, wrap


def submerged(h):
    """Fraction of each triangle below zero for linearly interpolated corner clearances."""
    lo, mid, hi = np.sort(h, axis=1).T
    share = (hi < 0.).astype(float)
    # One corner below grade gives a smaller similar-section triangle.
    one = (lo < 0.) & (mid >= 0.)
    share[one] = lo[one]**2 / ((mid[one]-lo[one])*(hi[one]-lo[one]))
    two = (mid < 0.) & (hi >= 0.)
    share[two] = 1. - hi[two]**2 / ((hi[two]-lo[two])*(hi[two]-mid[two]))
    return share


def contact(xyz, faces, agl):
    """Steep face area. Ignore harmless overlap of the footing by up to 10 cm."""
    a, b, c = xyz[faces].transpose(1, 0, 2)
    normal = np.cross(b-a, c-a)
    area = .5*np.linalg.norm(normal, axis=1)
    wall = np.abs(normal[:, 1]) < area
    h = agl[faces[wall]]
    weights = area[wall]
    return dict(steep_m2=round(float(weights.sum()), 2),
                below_10cm_m2=round(float(weights @ submerged(h+.1)), 2),
                below_1m_m2=round(float(weights @ submerged(h+1.)), 2),
                below_3m_m2=round(float(weights @ submerged(h+3.)), 2))


def _grid(cell, centre, xyz, faces, ground, change, level):
    """Group face centres in 10 m squares around a controlled reference.

    Horizontal and wall areas use projection onto the local axes. The
    elevation percentiles use projected area as a weight, so one heavily
    subdivided roof cannot overwhelm a road. Grades are MSL metres.
    """
    x, y = axes(cell.lat)
    origin = (wrap(cell.lon-centre[1])*x, (centre[0]-cell.lat)*y)
    if any(abs(off) > span*.61+100 for off, span in zip(origin, cell.size)):
        return []
    tri = xyz[faces]
    mid = tri.mean(axis=1)
    bins = np.floor((mid[:, (0, 2)]+origin)/10).astype(int)
    near = ((bins >= -10) & (bins < 10)).all(axis=1)
    if not near.any():
        return []
    k = np.flatnonzero(near)
    k = k[np.argsort(bins[k, 0]*20+bins[k, 1])]
    a, b, c = tri[k].transpose(1, 0, 2)
    area = .5*np.cross(b-a, c-a)
    weights = np.linalg.norm(area, axis=1)
    flat = np.where(area[:, 1] > .8*weights, area[:, 1], 0.)
    wall = np.where(abs(area[:, 1]) < weights*.5, weights, 0.)
    elevation = mid[k, 1]
    reference = ground[faces[k]].mean(axis=1)
    adjustment = change[faces[k]].mean(axis=1)
    above = elevation+adjustment-reference
    buried = wall*submerged((xyz[:, 1]+change-ground)[faces[k]]+.1)
    blocks = np.split(np.arange(len(k)), np.flatnonzero(np.any(np.diff(bins[k], axis=0), axis=1))+1)
    result = []
    for i in blocks:
        order = i[np.argsort(elevation[i])]
        total = flat[order].cumsum()
        percentiles = []
        if total[-1]:
            percentiles = elevation[order[np.searchsorted(total, total[-1]*np.array([.1, .5, .9]))]]
        entry = [*map(int, bins[k[i[0]]]), len(i), int(level[k[i]].max())]
        fields = [np.median(reference[i]), np.median(adjustment[i]), total[-1], wall[i].sum(),
                  buried[i].sum(), flat[i][(above[i] >= -15) & (above[i] <= 1.6)].sum(), *percentiles]
        result.append(entry + [round(float(v), 2) for v in fields])
    return result


def observe(cell, centre, parts, terrain, offset, origin=0.):
    xyz = np.concatenate([p.xyz for p in parts]).astype(float)
    xyz[:, 1] += origin
    indices = np.cumsum([0]+[len(p.xyz) for p in parts[:-1]])
    faces = np.concatenate([p.faces+n for p, n in zip(parts, indices)])
    ground, wet = terrain.sample(xyz[:, (0, 2)], cell)
    agl = xyz[:, 1]-ground
    correction = offset(cell, parts, xyz, agl, wet)[0] if offset else np.zeros(len(xyz))
    xyz[:, 1] += correction
    summary = contact(xyz, faces, agl+correction)
    xyz[:, 1] -= correction
    if centre:
        level = np.repeat([p.level for p in parts], [len(p.faces) for p in parts])
        summary["squares"] = _grid(cell, centre, xyz, faces, ground, correction, level)
    return summary
