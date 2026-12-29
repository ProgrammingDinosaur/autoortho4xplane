"""Build the optional worldwide night brightness prior from NASA's published grid.

Run offline with BlackMarble_2016_3km_gray_geo.tif. No downloads, credentials
or flight data. Only the packed grid is distributed with AutoOrtho.
"""
import argparse
import hashlib
from pathlib import Path
import struct
import warnings
import zlib

import numpy as np
from PIL import Image

SOURCE = "https://assets.science.nasa.gov/content/dam/science/esd/eo/images/imagerecords/144000/144897/BlackMarble_2016_3km_gray_geo.tif"
SHA256 = "3c1bc09978fa6a7f2c65453460fbd290b66441389f1135c111d699816b59b926"
WIDTH, HEIGHT, SIDE = 13500, 6750, 128


def source(path):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != SHA256:
            raise ValueError("Expected the NASA 2016 3 km grayscale GeoTIFF. See "+SOURCE)
        stream.seek(0)
        # Only this known 91 MP input exceeds Pillow's warning threshold.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            image = Image.open(stream, formats=["TIFF"])
            with image:
                if (image.size != (WIDTH, HEIGHT) or image.mode != "RGB"
                        or tuple(image.tag_v2[33922]) != (0., 0., 0., -180., 90., 0.)
                        or not np.allclose(image.tag_v2[33550], [360/WIDTH, 180/HEIGHT, 0.])):
                    raise ValueError("Unexpected projection or resolution")
                return np.asarray(image.getchannel("R"))


def pack(grid):
    """One nibble per sample with a square-root curve, independent blocks."""
    if grid.shape != (HEIGHT, WIDTH) or grid.dtype != np.uint8:
        raise ValueError("Expected the global 3 km grid")
    curve = np.rint(np.sqrt(np.arange(256)/255)*15).astype("u1")
    offsets, blocks = [0], bytearray()
    for y in range(0, HEIGHT, SIDE):
        for x in range(0, WIDTH, SIDE):
            region = grid[y:y+SIDE, x:x+SIDE]
            if region.any():
                chunk = np.zeros((SIDE, SIDE), "u1")
                chunk[:region.shape[0], :region.shape[1]] = curve[region]
                pairs = chunk[:, ::2] | (chunk[:, 1::2] << 4)
                blocks.extend(zlib.compress(pairs.tobytes(), level=6))
            offsets.append(len(blocks))
    payload = struct.pack(f"<{len(offsets)}I", *offsets)+blocks
    return struct.pack("<4sI", b"ANL1", zlib.crc32(payload))+payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tiff", type=Path, help=SOURCE)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    data = pack(source(args.tiff))
    with args.output.open("xb") as stream:
        stream.write(data)
    print(f"{len(data):,} bytes  {hashlib.sha256(data).hexdigest()}")


if __name__ == "__main__":
    main()
