"""The number work of one model in C, without Python's lock. None where it is not available."""
import ctypes as ct
from functools import lru_cache
import logging
import math
from pathlib import Path
import sys

import numpy as np

from . import HELPER_SUFFIX


log = logging.getLogger(__name__)
LIBRARY = "aophotomesh" + HELPER_SUFFIX
ERRORS = {-1: "Invalid strip", -2: "Incomplete layer table", -3: "Missing replacement mask",
          -4: "Index outside vertex buffer", -5: "Invalid source elevation", -6: "Mesh outside requested cell",
          -7: "Invalid UV mapping"}


@lru_cache(maxsize=1)
def engine():
    folder = (Path(sys._MEIPASS)/"photogrammetry" if getattr(sys, "frozen", False)
              else Path(__file__).resolve().parents[2]/"build"/"photogrammetry")
    try:
        lib = ct.CDLL(str(folder/LIBRARY))
        ptr, num = ct.c_void_p, ct.c_int
        lib.ao_mesh_decode_v1.argtypes = [ptr, num, ptr, num, ptr, num, ptr, ptr, ptr, ptr, num, num,
                                          ptr, ptr, ptr, ptr, ptr]
        lib.ao_mesh_decode_v1.restype = num
        if hasattr(lib, "ao_mesh_half_v1"):
            lib.ao_mesh_half_v1.argtypes = [ptr, num, ptr]
            lib.ao_mesh_half_v1.restype = None
        if hasattr(lib, "ao_mesh_positions_v1"):
            lib.ao_mesh_positions_v1.argtypes = [ptr, num, ptr, ptr]
            lib.ao_mesh_positions_v1.restype = None
        lib.ao_mesh_obj_v1.argtypes = [ptr, num, ptr, ptr, num, ptr, num, ptr, ptr, ct.c_int64, ptr]
        lib.ao_mesh_obj_v1.restype = ct.c_int64
        lib.ao_mesh_part_v1.argtypes = [ptr, ct.c_int64, num, num, ptr, ptr, num, ptr, ct.c_int64, ptr]
        lib.ao_mesh_index_v1.argtypes = [ptr, num, ptr, ct.c_int64]
        lib.ao_mesh_part_v1.restype = lib.ao_mesh_index_v1.restype = ct.c_int64
        return lib
    except (OSError, AttributeError):
        log.warning("Mesh helper unavailable. 3D models take longer to build.")
        return None


def place(cell, radius):
    """What the decoder needs to know of the origin of a cell."""
    lat, lon = math.radians(cell.lat), math.radians(cell.lon)
    return np.array([math.sin(lat), math.cos(lat), math.sin(lon), math.cos(lon), radius], dtype="f8")


def _address(data):
    return np.frombuffer(data, np.uint8).ctypes.data if len(data) else None


def mesh(lib, planes, n, strip, layers, uv, transform, matrix, origin, mask, limit):
    """Vertices, texture coordinates, triangles and their octants. None if nothing is left."""
    room = len(strip)
    work = np.empty(room, "i4")
    faces, octants = np.empty((room, 3), "i4"), np.empty(room, "u1")
    xyz, st = np.empty((n, 3), "f4"), np.empty((n, 2), "f4")
    offsets = np.array(transform, "f4") if transform else None
    count = lib.ao_mesh_decode_v1(_address(planes), n, _address(strip), room, _address(layers), len(layers),
                                  _address(uv), None if offsets is None else offsets.ctypes.data,
                                  matrix.ctypes.data, origin.ctypes.data, mask, limit, work.ctypes.data,
                                  xyz.ctypes.data, st.ctypes.data, faces.ctypes.data, octants.ctypes.data)
    if count < 0:
        raise ValueError(ERRORS.get(count, "Invalid mesh"))
    return (xyz, st, faces[:count].copy(), octants[:count].copy()) if count else None


def obj(lib, points, uv, faces, starts):
    """Lines of an OBJ8 model, its number of triangles and its indices. A negative number is an error.

    starts holds the first triangle of each replacement and the end of the last one.
    """
    room = 100*len(points)+32*len(faces)+64
    text, order = np.empty(room, "u1"), np.empty((len(faces), 3), "i4")
    kept, first = np.zeros(max(1, len(starts)), "i4"), np.array(starts, "i4")
    size = lib.ao_mesh_obj_v1(points.ctypes.data, len(points), uv.ctypes.data, faces.ctypes.data, len(faces),
                              first.ctypes.data, len(starts)-1 if starts else 0, order.ctypes.data,
                              text.ctypes.data, room, kept.ctypes.data)
    if size < 0:
        return int(size), 0, None
    return text[:size].tobytes(), int(kept[0]), order[:kept[0]].copy()
