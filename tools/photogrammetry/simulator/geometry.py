"""Projection, local terrain surface and original visual reference aircraft."""
import math

import numpy as np

from autoortho.photogrammetry.geo import Cell, STEP, cell_width


def model(x, y, z, heading=0, pitch=0, roll=0):
    # X-Plane aircraft axes: -heading about Y, pitch about X, -roll about Z.
    h, p, r = map(math.radians, (-heading, pitch, -roll))
    c, s, a, b, i, j = math.cos(h), math.sin(h), math.cos(p), math.sin(p), math.cos(r), math.sin(r)
    return np.array([[c*i+s*b*j, -c*j+s*b*i, s*a, x],
                     [a*j, a*i, -b, y],
                     [-s*i+c*b*j, s*j+c*b*i, c*a, z],
                     [0, 0, 0, 1]], dtype=np.float32)


def camera(position, frame, size, near=.1, far=36000.):
    transform = model(*position, frame.heading, frame.pitch, frame.roll)
    view = transform.T.copy()
    view[3, :3] = 0
    view[:3, 3] = -view[:3, :3] @ transform[:3, 3]
    f = 1./math.tan(math.radians(frame.hfov)/2)
    projection = np.array([[frame.sx or f, 0, frame.dx, 0],
                           [0, frame.sy or f*size[0]/size[1], frame.dy, 0],
                           [0, 0, (far+near)/(near-far), 2*far*near/(near-far)],
                           [0, 0, -1, 0]], dtype=np.float32)
    return projection @ view


def planes(vp):
    rows = np.vstack((vp[3]+vp[:3], vp[3]-vp[:3]))
    return rows / np.linalg.norm(rows[:, :3], axis=1)[:, None]


def local_points(origin, lat, lon, height):
    r = np.radians(lat)
    delta = np.radians(lon-origin[1])
    e = .0066943799901413165
    s, c = np.sin(r), np.cos(r)
    s0, c0 = math.sin(math.radians(origin[0])), math.cos(math.radians(origin[0]))
    n = 6378137/np.sqrt(1-e*s*s)
    n0 = 6378137/math.sqrt(1-e*s0*s0)
    radial = (n+height)*c*np.cos(delta)-n0*c0
    polar = (n*(1-e)+height)*s-n0*(1-e)*s0
    return np.stack(((n+height)*c*np.sin(delta), radial*c0+polar*s0, radial*s0-polar*c0), axis=-1)


def ground(district, region):
    centre = Cell.at(*district.centre)
    # Share vertices along patch boundaries to avoid artificial cracks.
    radius = 14
    count = (2*radius+1)*14+1
    row, col = np.indices((count, count))
    heights = np.full(row.shape, district.floor)
    wet = np.zeros_like(heights)
    for cell, patch in district.patches.items():
        i, j = radius+centre.row-cell.row, radius+cell.col-centre.col
        if 0 <= i <= 2*radius and 0 <= j <= 2*radius and cell_width(cell.row) == cell_width(centre.row):
            area = np.s_[i*14:i*14+15, j*14:j*14+15]
            heights[area] = np.reshape(patch.heights, (15, 15))
            if patch.water:
                wet[area] = np.reshape(patch.wet_grid, (15, 15))
    a = centre.lat+(count//2-row)*STEP/14
    b = centre.lon+(col-count//2)*cell_width(centre.row)/14
    pts = local_points(district.centre, a, b, heights)
    if region:
        x, y, z, side = region
        u = ((180+b)/360*2**z - x)/side
        v = ((1-np.arcsinh(np.tan(np.radians(a)))/math.pi)/2*2**z - y)/side
    else:
        u, v = np.zeros_like(a), np.zeros_like(a)
    vbo = np.dstack((pts, wet, np.zeros_like(a), np.zeros_like(a), u, v))
    k = (row*count+col)[:-1, :-1].ravel()
    indices = k[:, None]+np.array([0, 1, count, count, 1, count+1])
    return vbo.astype("f4").reshape(-1, 8), indices.astype("i4").ravel()


def aircraft():
    """Small low-wing single with a tapered body, canopy, wing tips and empennage."""
    vertices = []
    white, navy, orange = (1., .985, .93), (.057, .16, .27), (1., .35, .075)
    glass = (.14, .35, .45)

    def tri(a, b, c, colour):
        normal = np.cross(np.subtract(b, a), np.subtract(c, a))
        normal /= max(1.e-9, np.linalg.norm(normal))
        shade = .68+.32*abs(normal @ [.27, .88, .34])
        for pt in (a, b, c):
            vertices.append((*pt, *(shade*np.array(colour)), 0, 0))

    def quad(a, b, c, d, colour):
        tri(a, b, c, colour)
        tri(a, c, d, colour)

    def body(sections, colours):
        old = None
        for x, y, z, width, height in sections:
            ring = [(x+math.cos(i*math.pi/8)*width, y+math.sin(i*math.pi/8)*height, z)
                    for i in range(16)]
            if old:
                for i in range(16):
                    quad(old[i-1], old[i], ring[i], ring[i-1], colours[i])
            old = ring

    body([(0, 0, -4.25, .025, .02), (0, 0, -3.65, .37, .4), (0, .03, -1.35, .64, .67),
          (0, 0, .65, .67, .63), (0, .04, 1.4, .5, .53), (0, .24, 4.25, .13, .19),
          (0, .26, 4.7, .035, .04)], [orange]+[white]*8+[orange]+[navy]*6)
    body([(0, .4, -1.7, .33, .15), (0, .59, -.95, .53, .49), (0, .57, .15, .59, .55),
          (0, .46, .95, .5, .36), (0, .4, 1.4, .27, .09)], [glass]*16)
    for side in (-1, 1):
        for y, z, span, chord in ((-.18, -.8, 5.55, 1.83), (.32, 3.28, 1.98, .95)):
            def section(u):
                x = span*side*u
                front = z+chord*(u**1.4)*.36
                h = y+.055*span*u
                return [(x, h, front), (x, h+.12, front+.18), (x, h, z+chord-.12*u),
                        (x, h-.075, front+.22)]
            old = section(0.)
            for u, colour in ((.74, white), (.805, navy), (.85, white), (.97, orange), (1., navy)):
                new = section(u)
                for j in range(4):
                    quad(old[j-1], new[j-1], new[j], old[j], colour)
                old = new
            quad(*old, navy)
        x = side*.07
        quad((x, .26, 2.85), (x, 1.85, 4.), (x, 1.85, 4.43), (x, .26, 4.53), navy)
        quad((x, 1.85, 4.), (x, 2.15, 4.19), (x, 2.15, 4.43), (x, 1.85, 4.43), orange)
    quad((-.07, .26, 4.53), (.07, .26, 4.53), (.07, 2.15, 4.43), (-.07, 2.15, 4.43), orange)
    return np.array(vertices, dtype="f4"), np.arange(len(vertices), dtype="i4")
