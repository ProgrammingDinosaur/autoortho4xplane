"""Windows test surrogate using the installed Global Scenery elevation raster.

This never opens an AutoOrtho mount. The simulator can select another base
mesh and interpolates its own triangles. Only real XPLM probes are authoritative.
See https://developer.x-plane.com/article/dsf-file-format-specification/
"""
import math
from pathlib import Path
import struct
import subprocess

import numpy as np

from autoortho.photogrammetry.geo import STEP, cell_width


def chunks(data):
    pos = 0
    while pos+8 <= len(data):
        tag, size = struct.unpack_from("<4sI", data, pos)
        if not 8 <= size <= len(data)-pos:
            raise ValueError("Invalid atom size")
        yield tag[::-1], data[pos+8:pos+size]
        pos += size


def probe_heights(xplane, cell):
    south, west = math.floor(cell.lat), math.floor(cell.lon)
    sub = f"{south//10*10:+03d}{west//10*10:+04d}"
    filename = f"{south:+03d}{west:+04d}.dsf"
    path = Path(xplane) / "Global Scenery/X-Plane 12 Global Scenery/Earth nav data" / sub / filename
    with path.open("rb") as f:
        if f.read(2) == b"7z":
            raw = subprocess.check_output(["tar.exe", "-xOf", str(path), filename], timeout=25)
        else:
            f.seek(0)
            raw = f.read(128 << 20)
    if not raw.startswith(b"XPLNEDSF"):
        raise ValueError("Invalid DSF")
    atoms = dict(chunks(memoryview(raw)[12:-16]))
    names = bytes(dict(chunks(atoms[b"DEFN"]))[b"DEMN"]).split(b"\0")
    index = names.index(b"elevation")
    layers = list(chunks(atoms[b"DEMS"]))
    info, dem = layers[2*index:2*index+2]
    version, stride, flags, width, height, scale, offset = struct.unpack("<BBHIIff", info[1])
    if (info[0], dem[0], version, stride, flags) != (b"DEMI", b"DEMD", 1, 2, 5):
        raise ValueError("Expected a post-centric, signed 16-bit DEM")
    data = np.frombuffer(dem[1], "<i2").reshape(height, width)
    v, u = np.mgrid[.5:-.5:15j, -.5:.5:15j]
    y = (cell.lat+STEP*v-south)*(height-1)
    x = (cell.lon+cell_width(cell.row)*u-west)*(width-1)
    if x.min() < 0 or x.max() >= width-1 or y.min() < 0 or y.max() >= height-1:
        raise ValueError("Test cell spans more than one DEM")
    j, i = y.astype(int), x.astype(int)
    ey, ex = y-j, x-i
    raster = ((data[j, i]*(1-ex) + data[j, i+1]*ex)*(1-ey) +
              (data[j+1, i]*(1-ex)+data[j+1, i+1]*ex)*ey)
    return list((raster*scale+offset).ravel())
