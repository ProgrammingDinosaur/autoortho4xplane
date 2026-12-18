"""Procedural boxes for offline host tests. No network or external scenery data."""
import io

import numpy as np
from PIL import Image, ImageDraw

from .rocktree import Piece


def boxes(cell, level):
    patch = Image.new("RGB", (256, 256), (147, 108, 78))
    draw = ImageDraw.Draw(patch)
    for x in range(8, 256, 32):
        for y in range(9, 256, 32):
            draw.rectangle((x, y, x+16, y+18), fill=(42, 90, 111), outline=(204, 201, 163))
    stream = io.BytesIO()
    patch.save(stream, "JPEG", quality=97)
    vertices, faces, uv = [], [], []
    width, depth = cell.size
    n = 3 if level == 16 else 5
    for i in range(n):
        for j in range(n):
            x, z = (i-(n-1)/2)*width/n, (j-(n-1)/2)*depth/n
            w, d = width/(5*n), depth/(6*n)
            h = 24 + (i*13+j*19+cell.col) % 55
            points = [(x-w, 0, z-d), (x+w, 0, z-d), (x+w, 0, z+d), (x-w, 0, z+d),
                      (x-w, h, z-d), (x+w, h, z-d), (x+w, h, z+d), (x-w, h, z+d)]
            for quad in ((4, 7, 6, 5), (1, 0, 4, 5), (2, 1, 5, 6),
                         (3, 2, 6, 7), (0, 3, 7, 4)):
                k = len(vertices)
                vertices.extend(points[m] for m in quad)
                faces.extend([(k, k+1, k+2), (k+2, k+3, k)])
                uv.extend([(0, 1), (1, 1), (1, 0), (0, 0)])
    return [Piece(np.array(vertices, np.float32), np.array(uv, np.float32),
                  np.array(faces, np.int32), stream.getvalue())]
