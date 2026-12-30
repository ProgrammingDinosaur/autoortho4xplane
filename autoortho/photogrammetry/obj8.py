"""Read only the OBJ8 subset emitted by scenery.obj8, without following references."""
import re

import numpy as np


_HEADER = re.compile(rb"I\n800\nOBJ\n\nTEXTURE texture\.dds\n"
                     rb"(?:TEXTURE_LIT texture_LIT\.dds\n)?POINT_COUNTS (\d+) 0 0 (\d+)\n")


def obj8(blob, triangles):
    header = _HEADER.match(blob)
    if not header:
        raise ValueError("Unsupported OBJ8 header or material")
    vertices, count = map(int, header.groups())
    if not 0 < vertices <= 1_000_000 or count != triangles*3 or not blob.endswith(f"TRIS 0 {count}\n".encode()):
        raise ValueError("Invalid OBJ8 counts")
    start = blob.find(b"\nIDX", header.end())+1
    if start <= header.end() or blob.count(b"\nVT ") != vertices:
        raise ValueError("Invalid vertex table")
    v = np.fromstring(blob[header.end():start].replace(b"VT ", b""), sep=" ", dtype="f4")
    idx = blob[start:blob.rfind(b"TRIS ")]
    if idx.count(b"IDX10 ") != count//10 or idx.count(b"IDX ") != count%10:
        raise ValueError("Invalid OBJ8 index records")
    indices = np.fromstring(idx.replace(b"IDX10 ", b"").replace(b"IDX ", b""), sep=" ", dtype="i4")
    if v.size != 8*vertices or not np.isfinite(v).all() or len(indices) != count or (
            indices.min() < 0 or indices.max() >= vertices):
        raise ValueError("Invalid OBJ8 buffers")
    return v.reshape(-1, 8), indices
