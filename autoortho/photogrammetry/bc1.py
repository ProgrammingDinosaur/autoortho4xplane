"""Encode an opaque photogrammetry atlas with AutoOrtho's bundled BC1 library."""
import ctypes
from functools import lru_cache
import io
from pathlib import Path
import struct
import sys

from PIL import Image


class _Surface(ctypes.Structure):
    _fields_ = [("data", ctypes.c_char_p), ("width", ctypes.c_uint32),
                ("height", ctypes.c_uint32), ("stride", ctypes.c_uint32)]


@lru_cache(maxsize=1)
def _encoder():
    # Same library and ABI as pydds. Keep the independent mesh worker
    # free of the mount's configuration, thread pools and import effects.
    names = {"win32": "windows/ispc_texcomp.dll", "linux": "linux/libispc_texcomp.so",
             "darwin": "macos/libispc_texcomp.dylib"}
    if sys.platform not in names:
        return None
    # The packaged worker imports photogrammetry as a top-level module.
    # The native libraries live under autoortho in both package layouts.
    bundle = getattr(sys, "_MEIPASS", None)
    root = Path(bundle)/"autoortho" if bundle else Path(__file__).resolve().parents[1]
    path = root/"lib"/names[sys.platform]
    try:
        fn = ctypes.CDLL(str(path)).CompressBlocksBC1
        fn.argtypes = (ctypes.POINTER(_Surface), ctypes.POINTER(ctypes.c_ubyte))
        fn.restype = None
        return fn
    except (OSError, AttributeError):
        return None


def _portable(image, expected):
    buf = io.BytesIO()
    image.save(buf, format="DDS", pixel_format="DXT1")
    data = buf.getvalue()
    if data[84:88] != b"DXT1" or len(data) != 128+expected:
        raise ValueError("Invalid BC1 level")
    return data[128:]


def byte_count(n):
    return 128 + sum(8*max(1, n >> (i+2))**2 for i in range(n.bit_length()))


LIT_FILE = "texture_LIT.dds"
LIT_DIRECTIVE = f"TEXTURE_LIT {LIT_FILE}\n".encode("ascii")
DAY_SIDES = {byte_count(n): n for n in (512, 1024, 2048)}
LIGHT_SIDES = {byte_count(n): n for n in (128, 256, 512, 1024)}
LIT_SIZES = {d: tuple(byte_count(n//k) for k in ((4, 2) if n >= 1024 else (4,)))
             for d, n in DAY_SIDES.items()}


def night_sizes(day):
    """Possible bytes of the night texture of a joined model, by those of its day texture."""
    def total(width, height):
        return 128+sum(8*max(1, width >> i+2)*max(1, height >> i+2) for i in range(width.bit_length()))
    return next((tuple(total(w//k, h//k) for k in (4, 2)) for w in (512, 1024, 2048, 4096) for h in (w, w//2)
                 if total(w, h) == day), ())


def _header(size, height=0):
    height = height or size
    levels = [8*max(1, size >> i+2)*max(1, height >> i+2) for i in range(max(size, height).bit_length())]
    result = bytearray(128+sum(levels))
    struct.pack_into("<4s7I", result, 0, b"DDS ", 124, 0x000A1007, height, size, levels[0], 0, len(levels))
    struct.pack_into("<II4sI", result, 76, 32, 4, b"DXT1", 32)
    struct.pack_into("<I", result, 108, 0x00401008)
    return result, levels


def _address(data):
    if isinstance(data, bytearray):
        return ctypes.addressof(ctypes.c_ubyte.from_buffer(data))
    return data


def _compress(encode, address, side, result, offset, expected):
    # Both paths only pass full 32-pixel groups to ISPC.
    if side < 32 or side % 32 or expected != side*side//2:
        raise ValueError("Invalid atlas stride")
    src = _Surface(_address(address), side, side, 4*side)
    dst = (ctypes.c_ubyte * expected).from_buffer(result, offset)
    encode(ctypes.byref(src), dst)


def dds_bc1(image, *, rgba_out=None):
    """Encode the usual day atlas. Optionally share its top level with the lighting pass."""
    size = image.width
    if not 1 <= size <= 2048 or size != image.height or size & (size-1):
        raise ValueError("Expected square power-of-two atlas")
    result, levels = _header(size)
    encode = _encoder() if image.mode == "RGB" and size >= 32 else None
    half = raw = None
    if encode is not None:
        from . import native
        half = getattr(native.engine(), "ao_mesh_half_v1", None)
    offset = 128
    for i, expected in enumerate(levels):
        n = size >> i
        if encode is not None and n >= 32:
            if raw is None:
                raw = image.convert("RGBA").tobytes()
            if len(raw) != 4*n*n:
                raise ValueError("Invalid atlas stride")
            _compress(encode, raw, n, result, offset, expected)
            if n == size and rgba_out is not None:
                rgba_out.append(raw)
        else:
            rgba = Image.frombytes("RGBA", (n, n), raw) if half else image.convert("RGBA")
            result[offset:offset+expected] = _portable(rgba, expected)
        offset += expected
        if half and n > 1:
            # The top level is shared with night lighting. Never overwrite it.
            smaller = bytearray(n*n)
            half(_address(raw), n, _address(smaller))
            raw = smaller
        elif n >= 32 and image.mode == "RGB":
            raw = None
            # BOX rounds each axis independently. Preserve that order while
            # using Pillow's integer half-scale kernels for the large mips.
            image = image.reduce((2, 1)).reduce((1, 2))
        elif n > 1:
            image = image.resize((n//2, n//2), Image.Resampling.BOX)
    return bytes(result)


def rgba_bytes(side):
    """Storage including the 1x1 level, in tightly packed level order."""
    return 4*((4*side*side-1)//3)


def night_dds(size, levels_rgba):
    """Encode native energy-filtered levels without a Pillow copy of each."""
    if size not in LIGHT_SIDES.values() or len(levels_rgba) < rgba_bytes(size):
        raise ValueError("Invalid night mip chain")
    origin = ctypes.addressof(ctypes.c_ubyte.from_buffer(levels_rgba))
    result, levels = _header(size)
    encode = _encoder()
    offset, start = 128, 0
    n = size
    for expected in levels:
        end = start+4*n*n
        if encode is not None and n >= 32:
            _compress(encode, ctypes.cast(origin+start, ctypes.c_char_p), n, result, offset, expected)
        else:
            rgba = Image.frombytes("RGBA", (n, n), memoryview(levels_rgba)[start:end])
            result[offset:offset+expected] = _portable(rgba, expected)
        offset += expected
        start = end
        n //= 2
    return bytes(result)
