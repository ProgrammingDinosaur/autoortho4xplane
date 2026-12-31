"""Optional native acceleration for the maintainer's packed triangle streams."""
import ctypes as ct
from functools import cache
import hashlib
from pathlib import Path
import sys


SOURCE = Path(__file__).with_suffix(".c")
OUTPUT = SOURCE.parents[2]/"build"/"photo-native"


def library_path():
    digest = hashlib.sha256(SOURCE.read_bytes()).hexdigest()[:16]
    suffix = ".dll" if sys.platform == "win32" else ".so"
    return OUTPUT/("coverage-"+digest+suffix)


@cache
def library():
    try:
        dll = ct.CDLL(str(library_path()))
    except OSError:
        return None
    numbers = ct.POINTER(ct.c_int64)
    dll.unpack16.argtypes = (ct.c_char_p, ct.c_int, numbers, ct.c_int)
    dll.unpack16.restype = ct.c_int
    dll.classify.argtypes = (ct.c_char_p, ct.c_int, ct.c_char_p, ct.c_int, numbers)
    dll.classify.restype = ct.c_int
    dll.parse_tile.argtypes = (ct.c_char_p, ct.c_uint, ct.c_uint, ct.c_uint, ct.c_uint,
                               ct.c_char_p, ct.c_uint, ct.POINTER(ct.c_uint32), ct.c_uint)
    dll.parse_tile.restype = ct.c_int
    return dll


def unpack(data, limit, fallback):
    import numpy as np

    dll = library()
    if dll is None:
        return np.fromiter(fallback(data), dtype=np.int64)
    values = np.empty(min(len(data), limit), dtype=np.int64)
    n = dll.unpack16(data, len(data), values.ctypes.data_as(ct.POINTER(ct.c_int64)), values.size)
    if n < 0:
        raise ValueError("Invalid packed geometry stream")
    return values[:n]



def parse_tile(tile, blob, dataset):
    """Return layer flags and geometry slices, or None for the Python fallback."""
    dll = library()
    if dll is None:
        return None
    name = dataset.encode("ascii")
    # Each valid mesh includes a separate dataset attribute.
    capacity = len(blob) // len(name)
    offsets = (ct.c_uint32 * (1+4*capacity))()
    count = dll.parse_tile(blob, len(blob), *tile, name, len(name), offsets, capacity)
    if count < 0:
        raise ValueError("Invalid coverage envelope, address or dataset")
    meshes = []
    for i in range(1, 1+4*count, 4):
        a, b, c, d = offsets[i:i+4]
        meshes.append((blob[a:b], blob[c:d] if c else None))
    return bool(offsets[0] & 128), bool(offsets[0] & 256), meshes



def classify(meshes, max_triangles):
    """Return intersection, proven full rectangle, area bound and face count."""
    dll = library()
    if dll is None or not meshes:
        return None
    result = (ct.c_int64 * 2)()
    kind = upper = total = 0
    for vertices, faces in meshes:
        if not faces:
            return None  # Keep the reader's explicit empty-face handling.
        code = dll.classify(vertices, len(vertices), faces, len(faces), result)
        if code < 0:
            raise ValueError("Invalid triangle mesh")
        total += result[0]
        if total > max_triangles:
            raise ValueError("Too many triangles")
        upper += result[1]
        kind = max(kind, code)
    if not kind:
        raise ValueError("No nondegenerate triangles")
    return kind >= 2, kind == 3, upper, total


if __name__ == "__main__":
    import subprocess
    import tempfile

    compiler = sys.argv[1] if len(sys.argv) > 1 else "gcc"
    OUTPUT.mkdir(parents=True, exist_ok=True)
    target = library_path()
    with tempfile.TemporaryDirectory(dir=OUTPUT) as stage:
        binary = Path(stage)/target.name
        subprocess.run([compiler, "-std=c11", "-O3", "-Wall", "-Wextra", "-shared",
                        "-fPIC", str(SOURCE), "-o", str(binary)], check=True)
        binary.replace(target)
    print(target)
