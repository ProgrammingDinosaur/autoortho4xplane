"""Read-only inputs from a local simulator. Only the temporary worker tree is writable."""
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
import sqlite3

import numpy as np

from autoortho.photogrammetry import store
from autoortho.photogrammetry.geo import Cell, STEP, cell_width, distance, wrap
from autoortho.photogrammetry.install import plain
from autoortho.photogrammetry.scenery import Terrain


@dataclass
class Export:
    folder: Path
    record: store.Record
    terrain: Terrain
    cell: Cell
    level: int


def read_export(folder):
    match = store.ASSET_ID.fullmatch(folder.name)
    if not match:
        raise ValueError("Unexpected asset name")
    rec = store._read(folder, bytes.fromhex(match[1]))
    inputs = json.loads((folder/"manifest.json").read_bytes())["inputs"]
    cell = Cell.at(rec.row.lat, rec.row.lon)
    if (inputs["grid"] != cell.key or int(cell.key, 16) != rec.row.key
            or inputs["provider"] != "Google Earth" or inputs["level"] != rec.row.level
            or len(inputs["terrain"]) != 225):
        raise ValueError("Expected a georeferenced flight export")
    from .mesh import displayed_level
    level = displayed_level(rec)
    return Export(folder, rec, Terrain(tuple(inputs["terrain"]), int(inputs["water"], 16)), cell, level)


class District:
    def __init__(self, centre, floor=2240.):
        self.centre, self.floor = centre, floor
        self.patches = {}
        self.exports = {}
        self.rejected = Counter()

    def scan(self, tiles, level, count):
        plain(tiles)
        rows = []
        for folder in tiles.iterdir():
            if not store.ASSET_ID.fullmatch(folder.name):
                continue
            try:
                e = read_export(folder)
            except (ValueError, TypeError, KeyError, OSError, store.SetupError) as exc:
                self.rejected[type(exc).__name__] += 1
                continue
            d = distance(*self.centre, e.cell.lat, e.cell.lon)
            if d <= 30000:
                rows.append((d, e))
        rows.sort(key=lambda r: (r[0], -r[1].level, -r[1].record.row.texture, r[1].folder.name))
        for _, e in rows:
            if len(self.patches) < 4096:
                self.patches.setdefault(e.cell, e.terrain)
            if e.level > level or (e.cell not in self.exports and len(self.exports) >= count):
                continue
            self.exports.setdefault(e.cell, {}).setdefault(e.record.row.level, e)
        if self.patches:
            self.floor = float(np.median(next(iter(self.patches.values())).heights))
        return self

    @property
    def has_centre(self):
        return Cell.at(*self.centre) in self.patches

    def fingerprint(self):
        h = sha256()
        for cell, terrain in sorted(self.patches.items(), key=lambda p: p[0].key):
            h.update(cell.key.encode("ascii"))
            h.update(np.asarray(terrain.heights, dtype="<f4"))
            h.update(terrain.water.to_bytes(29, "little"))
        return h.hexdigest()

    def generate_terrain(self, shape, radius):
        """Deterministic 15 x 15 probes across a hillside or a curved shore.

        Use world coordinates at grid points so both sides of a shared edge
        have the same height and wet mask. Only used with the packet fixture.
        """
        from autoortho.photogrammetry.geo import axes

        if shape not in ("ridge", "coast") or self.patches or not 3 <= radius <= 18:
            raise ValueError("Invalid synthetic terrain request")
        lat, lon = self.centre
        if abs(lat) > 85 or abs(lon) > 177:
            raise ValueError("Choose a synthetic city away from the poles and date line")
        east, north = axes(lat)
        centre = Cell.at(lat, lon)
        for dy in range(-radius, radius+1):
            row = centre.row+dy
            middle = Cell.at(-90+(row+.5)*STEP, lon).col
            for dx in range(-radius, radius+1):
                cell = Cell(row, middle+dx)
                heights = []
                wet = 0
                for i in range(225):
                    r, c = divmod(i, 15)
                    x = ((cell.col*14+c)*cell.width/14 - 180 - lon)*east
                    y = ((cell.row*14+14-r)*STEP/14 - 90 - lat)*north
                    if shape == "ridge":
                        h = 36*math.tanh((x+.4*y)/125)
                    else:
                        land = 160+100*math.sin(y/180)-x
                        h = min(14., max(0., land/25))
                        if land < 0:
                            wet |= 1 << i
                    heights.append(self.floor+h)
                self.patches[cell] = Terrain(tuple(heights), wet)

    def ground(self, a, b):
        cell = Cell.at(a, b)
        patch = self.patches.get(cell)
        if not patch:
            return self.floor
        u = 7 + 14*wrap(b-cell.lon)/cell_width(cell.row)
        v = 7 + 14*(cell.lat-a)/STEP
        col, row = int(min(13, max(0, u))), int(min(13, max(0, v)))
        x, y = u-col, v-row
        i = 15*row + col
        p = patch.heights
        return ((1-y)*((1-x)*p[i]+x*p[i+1]) + y*((1-x)*p[i+15]+x*p[i+16]))

    def prepare(self, root, xp, mode, *, repairs=None):
        """Stage bounded independent copies. Never pass the real Output folder to Store."""
        if root.exists():
            raise FileExistsError(root)
        root.mkdir()
        from tools.photogrammetry.check_host import airport
        airport(root)
        if mode in ("fixture", "packets"):
            return {}
        if not (xp/"Custom Scenery/scenery_packs.ini").is_file():
            raise FileNotFoundError("Specify --xplane to read active airport protection")
        out = store.root_for(root)
        index = xp/"Output/AutoOrthoPhoto/airports"
        if index.is_dir():
            plain(index)
            target = out/"airports"
            target.mkdir()
            for src in index.glob("*.idx"):
                if store.AUX_ID.fullmatch(src.name):
                    plain(src, directory=False)
                    shutil.copyfile(src, target/src.name)
        if mode != "recorded":
            return {}
        if not self.exports:
            raise RuntimeError("No compatible nearby exports. Use --mode fixture or --tiles with a flight directory")
        result = {}
        size = sum(e.record.size for rows in self.exports.values() for e in rows.values())
        if size + store.DISK_FLOOR > shutil.disk_usage(out).free:
            raise OSError("Insufficient space for the bounded flight workspace")
        for rows in self.exports.values():
            for e in rows.values():
                if repairs is not None:
                    from .quality import restage
                    item = restage(e, out/"tiles")
                    repairs.append(item)
                    result["pg-"+item["asset"]] = e.level
                    continue
                dst = out/"tiles"/e.folder.name
                dst.mkdir(parents=True)
                for name in e.record.files:
                    src = e.folder/name
                    plain(src, directory=False)
                    shutil.copyfile(src, dst/name)
                result[e.folder.name] = e.level
        return result


def mercator(lat, lon, z):
    return ((180+lon)/360*2**z, (1-math.asinh(math.tan(math.radians(lat)))/math.pi)/2*2**z)


def base_image(centre, chunks, z=16, side=12, provider=None):
    """Optional existing satellite context. No ChunkStore writer, virtual disk or HTTP."""
    from contextlib import closing
    from io import BytesIO
    from PIL import Image
    from autoortho.chunk_store import row_id, band_for
    x, y = mercator(*centre, z)
    x0, y0 = int(x)-side//2, int(y)-side//2
    band = chunks/(band_for(int(x), int(y), z)+".sqlite")
    if not band.is_file() or any(Path(str(band)+s).exists() for s in ("-wal", "-journal")):
        return None
    plain(band, directory=False)
    rgb = Image.new("RGB", (side*256, side*256), (99, 109, 103))
    with closing(sqlite3.connect(band.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
        names = db.execute("SELECT id, name FROM maptypes ORDER BY id").fetchall()
        for number, name in names:
            if provider and name != provider:
                continue
            found = 0
            for i in range(side):
                for j in range(side):
                    row = db.execute("SELECT data FROM chunks WHERE id=? AND length(data) <= 1048576",
                                     (row_id(number, z, x0+i, y0+j),)).fetchone()
                    if row and row[0]:
                        with Image.open(BytesIO(row[0])) as tile:
                            if tile.size != (256, 256):
                                continue
                            rgb.paste(tile.convert("RGB"), (i*256, j*256))
                            found += 1
            if found:
                return np.asarray(rgb), (x0, y0, z, side), name, found
    return None


def leave_models(root, count):
    """Leave small models of an earlier flight. A worker deletes them as the next one starts."""
    from types import SimpleNamespace
    from autoortho.photogrammetry.geo import Cell
    from autoortho.photogrammetry.protocol import State
    from autoortho.photogrammetry.store import Store
    with Store(root, 1 << 30, free_space=0) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        for i in range(count):
            model = SimpleNamespace(obj=b"%06d" % i + bytes(60000), dds=bytes(174888), altitude=0., triangles=1)
            store.write(Cell(20000, i), i, 16, model, "earlier flight", {})
    return count
