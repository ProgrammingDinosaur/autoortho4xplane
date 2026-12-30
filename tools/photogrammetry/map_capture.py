"""Read a visible, user-saved Firefox panel export. Never open a browser or a socket."""
import base64
import os
from pathlib import Path
import re
import stat
import sys
import time


FORMAT = "ao-3d-surface-v1"
NAME = re.compile(r"autoortho-map-\d{13}-(\d{1,9})\.aomap")
MAX_FILE = 128 << 20
MAX_RECORDS = 30_000


def _cell(values):
    z, x, y = values
    if (any(type(n) is not int for n in values)
            or not 0 <= z <= 23 or not 0 <= x < 1 << z or not 0 <= y < 1 << z):
        raise ValueError("Bad coverage cell")
    return z, x, y


def _packed(value):
    # Only two packed number lists survive each feature. No response envelopes.
    if not isinstance(value, str) or len(value) > 2 << 20:
        raise ValueError("Bad geometry stream")
    return base64.b64decode(value, validate=True)


def records(doc, missing, dataset, max_tile):
    if (set(doc) != {"format", "dataset", "tiles"} or doc["format"] != FORMAT
            or doc["dataset"] != dataset or not isinstance(doc["tiles"], list)
            or not 0 < len(doc["tiles"]) <= MAX_RECORDS):
        raise ValueError("Unexpected surface file")
    for item in doc["tiles"]:
        if not isinstance(item, list) or len(item) != 6:
            raise ValueError("Unexpected tile entry")
        cell = _cell(item[:3])
        when, layer, entries = item[3:]
        if (type(when) is not int or not 0 < when <= 0xffffffff or
                type(layer) is not int or not 0 <= layer < MAX_RECORDS):
            raise ValueError("Invalid capture key")
        if entries is None:
            missing.add(cell)
            continue
        if not isinstance(entries, list) or len(entries) > 32768:
            raise ValueError("Bad map features")
        meshes = []
        size = 0
        for pair in entries:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("Bad geometry pair")
            points, indices = map(_packed, pair)
            size += len(points) + len(indices)
            if not points or size > max_tile:
                raise ValueError("Bad map geometry size")
            meshes.append((points, indices))
        yield cell, layer, when, tuple(meshes)


def _downloads(folder):
    # Only inspect the filenames we generate. Never follow links or touch
    # old exports, unrelated downloads or Firefox's partial files.
    with os.scandir(folder) as entries:
        for entry in entries:
            match = NAME.fullmatch(entry.name)
            if match:
                yield Path(entry.path), int(match[1])


def wait_for_map(folder, *, timeout=1800, pause=time.sleep):
    """Read one finished map once from the checked file handle."""
    if not folder.is_dir():
        raise ValueError("Missing input directory")
    previous = {p for p, _ in _downloads(folder)}
    print(f"Waiting in {folder} for a new AutoOrtho map. Ctrl+C cancels.\n"
          "1. In Firefox, load this temporary add-on from about:debugging#/runtime/this-firefox\n"
          f"   {Path(__file__).resolve().with_name('map_panel')/'manifest.json'}\n"
          "2. Open https://maps-docs-team.web.app/samples/3d-coverage-map/dist/ directly.\n"
          "3. Press F12, open Network once, then AutoOrtho. Select Start and reload the map.\n"
          "4. Explore the map, pause, and choose Save map. Keep the suggested filename.",
          file=sys.stderr, flush=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = [(p, n) for p, n in _downloads(folder) if p not in previous]
        if len(found) > 1:
            raise ValueError("More than one new map")
        if found:
            path, size = found[0]
            if not 0 < size <= MAX_FILE:
                raise ValueError("Invalid download length")
            try:
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or info.st_size > size):
                    raise ValueError("Invalid map file")
                if info.st_size == size and not path.with_name(path.name+".part").exists():
                    with path.open("rb") as stream:
                        if not os.path.samestat(info, os.fstat(stream.fileno())):
                            raise ValueError("Map file changed")
                        data = stream.read(size+1)
                        if len(data) == size:
                            return data
            except (FileNotFoundError, PermissionError):
                pass  # Firefox is publishing the finished file.
        pause(.4)
    raise TimeoutError("No new map saved")
