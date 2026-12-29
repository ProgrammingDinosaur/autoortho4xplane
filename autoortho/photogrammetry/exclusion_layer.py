"""Hide original buildings, trees and optionally road networks in mapped 3D areas.

X-Plane reads an exclusion only while it loads a one-degree tile. The layer
is therefore written for the whole coverage map before the simulator starts,
and never needs a scenery reload. It holds rectangles and nothing else.
X-Plane applies them to the packs below it, so every airport above the layer
keeps its buildings.

A separate layer hides selected stock objects and facades. Both
layers and the scenery order change only with X-Plane closed.
"""
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import tempfile
import time

import numpy as np

from . import BUILDING_LAYER as NAME, LANDMARK_LAYER, building_dsf as dsf, building_pack as pack, install, landmarks
from .cache_paths import checked_file, lock_file, read_file
from .geo import Cell, NROWS, STEP, axes, cell_width
from .install import SetupError, plain
from .protocol import atomic
from .surface_index import HEADER, START, Region, SurfaceIndex, priority

log = logging.getLogger(__name__)

FORMAT = 3
OWNER = pack.OWNER
LANDMARK_OWNER = install.OWNER + ".landmarks"
LANDMARK_ENTRY = f"Custom Scenery/{LANDMARK_LAYER}/"
MARKER = pack.MARKER
NAV = "Earth nav data"
# Without streaming there are no models. The same folder under a name that
# X-Plane does not read restores the original buildings in one rename.
OFF = "Earth nav data (3D off)"
KINDS = "obj", "fac", "for"
AIRPORT_ROOM = 3000.   # around an airport in a pack below the layer
MAX_LOWER_AIRPORTS = 500
BLOCK = re.compile(r"[+-]\d\d[+-]\d{3}")
FILE = re.compile(r"[+-]\d\d[+-]\d{3}\.dsf")
FIRST = re.compile(r"simheaven_x-world.*|y_?autoortho_overlays.*|yortho4xp_overlays.*|.*global_forests.*",
                   re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Layer:
    """What is on disk after arm(). Active means that X-Plane would read it."""
    tiles: int
    cells: int
    active: bool
    kinds: tuple[str, ...] = KINDS

    @property
    def notice(self):
        if not self.active:
            return "Restart X-Plane to apply the scenery settings. It started before streaming."
        items = "Original buildings and trees"
        if "net" in self.kinds:
            items = ("Original buildings, trees, roads, street lamps and traffic"
                     if "obj" in self.kinds else "Original roads, street lamps and traffic")
        return f"{items} are hidden where 3D scenery is available."


def coverage(now=None, root=None):
    """The newest valid coverage map, without network access. Bytes and reader."""
    now = time.time() if now is None else now
    grids = []
    try:
        from . import index_channel
        folder = root or Path.home()/".autoortho-data"/"photo-index-v1"
        rev = index_channel.Channel(folder, None).local(now)
        if rev and rev.surface and rev.surface.as_of <= now < rev.surface.expires:
            grids.append(rev.surface)
            if rev.catalog.world_hints:
                return grids
    except Exception as exc:
        log.debug("No signed coverage map (%s)", type(exc).__name__)
    base = SurfaceIndex.bundled()
    if base:
        grids.append(base)
    return grids


def _covered(grids):
    """Column runs with 3D for each row. A dated survey may withdraw a hint."""
    tables = []
    for grid in grids:
        offsets = np.frombuffer(grid._data, "<u4", NROWS+1, HEADER.size)
        runs = np.frombuffer(grid._data, np.dtype([("a", "<u2"), ("b", "<u2"), ("kind", "u1")]), offset=START)
        tables.append((offsets, runs))
    used = np.zeros(NROWS, bool)
    for offsets, _ in tables:
        used |= np.diff(offsets) > 0
    for row in np.flatnonzero(used).tolist():
        line = None
        for offsets, runs in tables:
            part = runs[offsets[row]:offsets[row+1]]
            yes = part[part["kind"] != Region.OUTSIDE.value]
            if len(tables) == 1:
                a, b = yes["a"].astype(int), yes["b"].astype(int)
                break
            if line is None:
                line = np.zeros(round(360/cell_width(row)), np.int8)
            for value, chosen in ((1, yes), (-1, part[part["kind"] == Region.OUTSIDE.value])):
                for item in chosen:
                    piece = line[item["a"]:item["b"]+1]
                    piece[piece == 0] = value
        else:
            change = np.flatnonzero(np.diff(np.concatenate(([0], line == 1, [0]))))
            a, b = change[::2], change[1::2]-1
        if len(a):
            first = np.concatenate(([True], a[1:] != b[:-1]+1))
            yield row, a[first], b[np.concatenate((first[1:], [True]))]


def _without(row, a, b, airports):
    """Leave the cells around an airport that sits in a pack below the layer."""
    lat = -90+(row+.5)*STEP
    width = cell_width(row)
    x, z = axes(lat)
    for place in airports:
        if abs(place[0]-lat)*z > AIRPORT_ROOM:
            continue
        half = AIRPORT_ROOM/(x*width)
        middle = (place[1]+180)/width
        lo, hi = math.floor(middle-half), math.ceil(middle+half)
        out = []
        for i, j in zip(a, b):
            if j < lo or i > hi:
                out.append((i, j))
                continue
            if i < lo:
                out.append((i, lo-1))
            if j > hi:
                out.append((hi+1, j))
        a, b = [i for i, _ in out], [j for _, j in out]
    return a, b


def rectangles(grids, airports=()):
    """West, south, east, north of the covered blocks inside each DSF tile."""
    tiles = defaultdict(list)
    cells = 0
    live, previous = {}, -2

    def close(items):
        # Cells do not line up with degrees of latitude either.
        for (lon, west, east), first in items:
            south, north = -90+first*STEP, -90+(previous+1)*STEP
            for lat in range(math.floor(south+1e-9), math.ceil(north-1e-9)):
                tiles[lat, lon].append((west, max(south, lat), east, min(north, lat+1)))

    for row, a, b in _covered(grids):
        width = cell_width(row)
        a, b = a.tolist(), b.tolist()
        if airports:
            a, b = _without(row, a, b, airports)
        current = {}
        for i, j in zip(a, b):
            cells += j-i+1
            west, east = i*width-180, (j+1)*width-180
            for lon in range(math.floor(west+1e-9), math.ceil(east-1e-9)):
                key = lon, max(west, lon), min(east, lon+1)
                # Equal spans in consecutive rows make one tall rectangle.
                current[key] = live.pop(key, row) if row == previous+1 else row
        close(live.items())
        live, previous = current, row
    close(live.items())
    return dict(tiles), cells


def overlay(tile, boxes, reserved=None, kinds=KINDS):
    lat, lon = tile
    props = [*dsf._properties(tile).items(), ("sim/planet", "earth"), ("sim/overlay", 1)]
    for w, s, e, n in boxes:
        if not (lon-1e-9 <= w < e <= lon+1+1e-9 and lat-1e-9 <= s < n <= lat+1+1e-9):
            raise ValueError("Exclusion outside its tile")
        box = f"{w:.9f}/{s:.9f}/{e:.9f}/{n:.9f}"
        # The upper layer targets exactly one kind per anchor. The lower
        # layer applies the same set of kinds to every coverage rectangle.
        targets = (boxes[w, s, e, n],) if isinstance(boxes, dict) else kinds
        props.extend(("sim/exclude_"+kind, box) for kind in targets)
    if reserved:
        props = landmarks.preserve(props, reserved)
    table = "".join(f"{k}\0{v}\0" for k, v in props).encode("ascii")
    defs = b"".join(dsf._atom(t) for t in (b"TERT", b"OBJT", b"POLY", b"NETW", b"DEMN"))
    body = (dsf.HEADER + dsf._atom(b"HEAD", dsf._atom(b"PROP", table)) + dsf._atom(b"DEFN", defs)
            + dsf._atom(b"GEOD") + dsf._atom(b"CMDS"))
    return body+dsf._footer(body)


# Folder


class _EditedLayer(SetupError):
    """A complete generated layer whose tiles no longer match its marker."""


def _tile_hash(path, digest):
    return (path.parent.name+"/"+path.name).encode("utf-8") + digest.digest()


def _digest(tiles):
    # Fixed-format paths relative to NAV or OFF, independent of the OS and traversal order.
    return hashlib.sha256(b"".join(sorted(tiles))).hexdigest()


def _inspect(folder, owner=OWNER):
    """The marker and nav folder of a complete layer of ours. Refuse anything else."""
    kind = "landmark" if owner == LANDMARK_OWNER else "building"
    error = SetupError(f"Modified or unrecognized {kind} layer. Left untouched.")
    plain(folder)
    marker = folder/MARKER
    plain(marker, directory=False)
    if marker.stat().st_size > 4096:
        raise error
    try:
        info = json.loads(marker.read_bytes())
    except ValueError:
        raise error from None
    if type(info) is not dict or info.get("owner") != owner or info.get("version") != FORMAT:
        raise error
    if owner == LANDMARK_OWNER:
        if info.get("kinds") not in (["obj"], ["obj", "fac"]) or "sha256" not in info:
            raise error
    elif "kinds" in info and info["kinds"] not in (["net"], [*KINDS, "net"]):
        raise error
    names = {item.name for item in folder.iterdir()}-{MARKER}
    if names not in ({NAV}, {OFF}):
        raise error
    nav = folder/names.pop()
    plain(nav)
    count = size = 0
    tiles = []
    for block in nav.iterdir():
        plain(block)
        if not BLOCK.fullmatch(block.name):
            raise error
        for path in block.iterdir():
            plain(path, directory=False)
            if not FILE.fullmatch(path.name):
                raise error
            count += 1
            size += path.stat().st_size
            if "sha256" in info:
                with read_file(path) as stream:
                    tiles.append(_tile_hash(path, hashlib.file_digest(stream, "sha256")))
    if [count, size] != info.get("files"):
        raise error
    if "sha256" in info and _digest(tiles) != info["sha256"]:
        raise _EditedLayer(f"Edited {kind} layer. Left untouched.")
    return info, nav


def _inspect_or_backup(root, folder):
    try:
        return _inspect(folder)
    except _EditedLayer:
        backup = pack._backup(root, pack.read_ini(root), "edited")
        pack.stopped()
        folder.rename(backup/NAME)
        log.warning("Moved the edited building layer to %s.", pack.BACKUPS)
        return None, None


def _version(folder, owner=OWNER):
    try:
        plain(folder/MARKER, directory=False)
        with read_file(folder/MARKER) as stream:
            info = json.loads(stream.read(4097))
        return info.get("version") if info.get("owner") == owner else None
    except (OSError, ValueError, AttributeError, SetupError):
        return None


def _discard(folder, owner=OWNER):
    """Delete a verified layer. It contains nothing but generated files."""
    _, nav = _inspect(folder, owner)
    for block in tuple(nav.iterdir()):
        for path in tuple(block.iterdir()):
            path.unlink()
        block.rmdir()
    nav.rmdir()
    (folder/MARKER).unlink()
    folder.rmdir()


def _write(folder, key, tiles, cells, reserved, kinds, owner=OWNER):
    nav = folder/OFF
    nav.mkdir(parents=True)
    size = 0
    hashes = []
    for tile, boxes in tiles.items():
        relative = dsf.relative(tile)
        block = nav/relative.parent.name
        block.mkdir(exist_ok=True)
        data = overlay(tile, boxes, reserved.get(tile), kinds)
        (block/relative.name).write_bytes(data)
        hashes.append(_tile_hash(relative, hashlib.sha256(data)))
        size += len(data)
    info = dict(owner=owner, version=FORMAT, key=key, cells=cells, files=[len(tiles), size],
                sha256=_digest(hashes))
    # A marker without kinds, including every older one, means KINDS.
    if kinds != KINDS:
        info["kinds"] = kinds
    atomic(folder/MARKER, json.dumps(info, separators=(",", ":")).encode(), durable=True)
    return _inspect(folder, owner)[0]


def _switch(folder, nav, active):
    target = folder/(NAV if active else OFF)
    if nav != target:
        nav.rename(target)
    return target


# Order


def _position(raw):
    """Below Global Airports and above the first pack that places city buildings."""
    rows = list(pack.entries(raw))
    airports = [i for i, on, name in rows if on and name == "*GLOBAL_AIRPORTS*"]
    if not airports:
        raise SetupError("Global Airports must be enabled in the scenery order.")
    first = [i for i, _, name in rows if i > airports[0] and FIRST.fullmatch(name.rsplit("/", 1)[-1])]
    return min(first) if first else max(i for i, _, _ in rows)+1


def ordered(raw):
    """The order with one entry of ours in place. Unchanged if it already is."""
    index, on = pack._line(raw)
    if index is not None:
        if not on:
            raise SetupError("The building layer is disabled in scenery_packs.ini.")
        # Between the airports and the first building pack is good enough.
        rows = [(i, name) for i, enabled, name in pack.entries(raw) if enabled and i != index]
        above = any(i < index and name == "*GLOBAL_AIRPORTS*" for i, name in rows)
        if above and not any(i < index and FIRST.fullmatch(name.rsplit("/", 1)[-1]) for i, name in rows):
            return raw
    rest = pack._strip(raw, index)
    at = _position(rest)
    lines = rest.split(b"\n")
    suffix = b"\r" if lines[at-1].endswith(b"\r") else b""
    lines.insert(at, b"SCENERY_PACK " + pack.ENTRY.encode("ascii") + suffix)
    return b"\n".join(lines)


def _lower_airports(root, raw):
    """Airports in packs below the layer would lose their buildings with the city."""
    from .airports import offsets
    index, _ = pack._line(raw)
    places = []
    for i, on, name in pack.entries(raw):
        if not on or i <= index or name.startswith("*"):
            continue
        path = root/name/NAV/"apt.dat"
        try:
            if not path.is_file():
                continue
            for _, _, lat, lon, _ in offsets(path, lambda: None):
                places.append((round(lat, 4), round(lon, 4)))
                if len(places) > MAX_LOWER_AIRPORTS:
                    raise SetupError("Move custom airports above the building layer in scenery_packs.ini.")
        except (OSError, ValueError):
            log.info("Could not read an airport below the building layer")
    return tuple(sorted(set(places)))


# The small layer above the stock landmarks


def active_landmarks(root, raw):
    """Verify the entire upper layer once per index, not once per tower."""
    try:
        index, on = pack._line(raw, LANDMARK_LAYER)
        if on:
            _, nav = _inspect(root/LANDMARK_ENTRY, LANDMARK_OWNER)
            if nav.name == NAV:
                return index
    except (OSError, SetupError, ValueError):
        log.warning("Cannot verify landmark exclusions. Keeping the stock landmark cut.")
    return None


def _park_landmarks(root, folder):
    """Keep foreign files in place. Disable our own entry if an edit prevents parking."""
    if not plain(folder, optional=True):
        return None
    try:
        info, nav = _inspect(folder, LANDMARK_OWNER)
        if nav.name == NAV:
            pack.stopped()
            _switch(folder, nav, False)
        return info
    except (OSError, SetupError) as exc:
        log.warning("Cannot park landmark exclusions: %s", exc)
        if plain(folder/NAV, optional=True):
            raw = pack.read_ini(root)
            index, on = pack._line(raw, LANDMARK_LAYER)
            if on and (_version(folder, LANDMARK_OWNER) == FORMAT
                       or pack._interrupted(root, raw, [index], with_buildings=True)):
                pack.stopped()
                lines = raw.split(b"\n")
                lines[index] = lines[index].replace(b"SCENERY_PACK", b"SCENERY_PACK_DISABLED", 1)
                _order_update(root, raw, b"\n".join(lines), False)
        return None


def _near_airport(root):
    """The 3D models are cut around every airport and helipad, also on a roof.

    X-Plane's tower must stay there, or nothing is left. Use the same shapes as
    the cut. Without airport data every tower stays.
    """
    import shapely
    from .airports import Airports, Unavailable, active_paths
    airports = None

    def near(extent):
        nonlocal airports
        try:
            if airports is None:
                with tempfile.TemporaryDirectory(prefix="ao-airports-") as index:
                    airports = Airports(active_paths(root), Path(index))
            west, south, east, north = extent
            cell = Cell.at((south+north)/2, (west+east)/2)
            mask = airports.mask(cell)
        except (Unavailable, OSError, ValueError) as exc:
            log.warning("Keeping a stock tower. Cannot check the airports: %s", exc)
            return True
        x, z = axes(cell.lat)
        # A fragment of a building that reaches into the cut goes with it.
        room = landmarks.MARGIN
        return mask is not None and bool(mask.intersects(shapely.box(
            (west-cell.lon)*x-room, (cell.lat-north)*z-room, (east-cell.lon)*x+room, (cell.lat-south)*z+room)))
    return near


def _landmark_order(root, folder, raw, info, grids, active=True):
    """Stage a parked overlay and put its entry immediately above the first target."""
    if info is None and plain(folder, optional=True):
        return raw, False  # Foreign folder.
    index, on = pack._line(raw, LANDMARK_LAYER)
    if index is not None and (info is None or not on):
        return raw, False  # Foreign entry or explicitly disabled.
    rest = pack._strip(raw, index)
    tiles = defaultdict(dict)
    first = None
    kinds = ("obj",)
    if grids:
        now = time.time()
        def covered(lat, lon):
            return priority(Cell.at(lat, lon), now, *grids) == 0

        # Settings only prepare the layer. Reading all airports would freeze
        # their window, and the next start of streaming checks again.
        near = _near_airport(root) if active else lambda extent: False
        for i, tile, pin, radius in landmarks.exclusion_targets(root, rest, covered, near):
            if pin.kind == "fac":
                kinds = ("obj", "fac")
            x, z = axes(pin.lat)
            box = (pin.lon-radius/x, pin.lat-radius/z, pin.lon+radius/x, pin.lat+radius/z)
            tiles[tile][box] = pin.kind
            first = i if first is None else min(first, i)
    if not tiles:
        return rest, False
    key = pack._digest(repr(dict(tiles)).encode())
    if not info or info.get("key") != key:
        _stage(root, folder, key, tiles, sum(map(len, tiles.values())), bool(info), {}, kinds, LANDMARK_OWNER)
    if first == index:
        return raw, True
    lines = rest.split(b"\n")
    suffix = b"\r" if lines[first-1].endswith(b"\r") else b""
    lines.insert(first, b"SCENERY_PACK "+LANDMARK_ENTRY.encode("ascii")+suffix)
    return b"\n".join(lines), True


# Life cycle


def _retire_legacy(root, folder):
    """The earlier layer checked single buildings. Keep it with the INI backups."""
    pack.clear(root)
    pack._owned(folder)
    backup = pack._backup(root, pack.read_ini(root), "upgrade")
    folder.rename(backup/NAME)


def claim(root, owner=None):
    """Cover the gap before the child takes its own workspace lock, including restarts."""
    plain(root/"Output")
    path = root/"Output"/".autoortho-buildings.lock"
    if owner is not None:
        checked_file(path, owner)
        return nullcontext()
    return lock_file(path, resource="building layer")


def arm(root, enabled, *, active=True, grids=None, auto_buildings=True, hide_roads=False, owner=None):
    """Register, refresh or remove the layer. Return a Layer, or None without one.

    Both the order and the folder change with X-Plane closed only. A running
    simulator keeps the layer that it started with.
    """
    kinds = KINDS if auto_buildings else ()
    if hide_roads:
        # A network segment supplies its own street lamps and moving traffic.
        # Exclude it only in the same mapped rectangles as the buildings.
        kinds += ("net",)
    if not kinds:
        enabled = False
    folder = root/"Custom Scenery"/NAME
    if not plain(folder.parent, optional=True):
        return None
    if not enabled and not plain(folder, optional=True) and not plain(root/LANDMARK_ENTRY, optional=True):
        return None
    with claim(root, owner):
        return _arm(root, folder, enabled, active, grids, kinds)


def _arm(root, folder, enabled, active, grids, kinds):
    exists = plain(folder, optional=True)
    top = root/LANDMARK_ENTRY
    version = _version(folder) if exists else None
    if install._running():
        if version == FORMAT:
            info, nav = _inspect(folder)
            return Layer(info["files"][0], info["cells"], nav.name == NAV, tuple(info.get("kinds", KINDS)))
        if enabled:
            raise SetupError("Start streaming before X-Plane to hide original scenery.")
        return None
    with pack.idle_workspace(root):
        # An interrupted session may have left the layer active. Make it safe
        # before even reading the order or map. A failed rebuild stays off.
        top_info = _park_landmarks(root, top)
        info = nav = None
        if version == FORMAT:
            info, nav = _inspect_or_backup(root, folder)
            exists = info is not None
            if exists:
                pack.stopped()
                nav = _switch(folder, nav, False)
        elif exists:
            if version != 2:
                raise SetupError("Modified or unrecognized building layer. Left untouched.")
            _retire_legacy(root, folder)
            exists = False
        # An edited building layer may now be in the backups. Its entry
        # still belongs to us even though the original folder is gone.
        if not enabled and version is None and not top_info:
            return None
        raw = pack.read_ini(root)
        if not enabled:
            new = pack._strip(raw, pack._line(raw)[0]) if version is not None else raw
            if top_info:
                new = pack._strip(new, pack._line(new, LANDMARK_LAYER)[0])
            _order_update(root, raw, new, False)
            if top_info:
                pack.stopped()
                _discard(top, LANDMARK_OWNER)
            if exists:
                pack.stopped()
                _discard(folder)
            return None
        new = ordered(raw)
        airports = _lower_airports(root, new)
        grids = coverage() if grids is None else grids
        if not grids:
            raise SetupError("No 3D coverage map. Original scenery kept.")
        digest = hashlib.sha256(repr((FORMAT, kinds, AIRPORT_ROOM, airports)).encode())
        reserved = landmarks.reservations(root, new)
        if reserved:
            digest.update(repr(reserved).encode())
        for grid in grids:
            digest.update(grid._data)
        key = digest.hexdigest()
        if not info or info.get("key") != key:
            info, nav = _replace(root, folder, key, grids, airports, exists, reserved, kinds)
        try:
            new, use_top = _landmark_order(root, top, new, top_info, grids if "obj" in kinds else (), active)
        except (SetupError, OSError, ValueError) as exc:
            log.warning("Keeping stock landmarks. Cannot prepare exclusions: %s", exc)
            top_info, use_top = None, False  # Leave the parked folder and its entry alone.
        _order_update(root, raw, new, True)
        if top_info and not use_top and pack._line(new, LANDMARK_LAYER)[0] is None:
            pack.stopped()
            _discard(top, LANDMARK_OWNER)
        layer = Layer(info["files"][0], info["cells"], active, kinds)
        pack.stopped()
        _switch(folder, nav, active)
        if use_top and active:
            pack.stopped()
            _switch(top, top/OFF, True)
        return layer


def _replace(root, folder, key, grids, airports, exists, reserved, kinds):
    start = time.monotonic()
    tiles, cells = rectangles(grids, airports)
    if not tiles:
        raise SetupError("No 3D coverage map. Original scenery kept.")
    info = _stage(root, folder, key, tiles, cells, exists, reserved, kinds)
    log.info("Building layer: %d tiles, %d areas, %.1f s", len(tiles), cells, time.monotonic()-start)
    return info, folder/OFF


def _stage(root, folder, key, tiles, cells, exists, reserved, kinds, owner=OWNER):
    with pack._staging(root) as tmp:
        staged, old = tmp/folder.name, tmp/"previous"
        info = _write(staged, key, tiles, cells, reserved, kinds, owner)
        pack.stopped()
        if exists:
            folder.rename(old)
        try:
            staged.rename(folder)
        except OSError:
            if exists:
                old.rename(folder)
            raise
        if exists:
            _discard(old, owner)
    return info


def _order_update(root, raw, new, installing):
    if new != raw:
        backup = pack._backup(root, raw, "install" if installing else "remove")
        if installing:
            atomic(backup/"installed.sha256", pack._digest(new).encode(), durable=True)
        pack.stopped()
        pack._replace(root, raw, new)


def withdraw(root, *, owner=None):
    """Give the original buildings back after streaming. True if that is done.

    A running simulator indexed these files when it started. Leave them in
    place until it closes. The next start of AutoOrtho then settles it.
    """
    folder = root/"Custom Scenery"/NAME
    top = root/LANDMARK_ENTRY
    if not plain(folder.parent, optional=True):
        return True
    if not plain(folder, optional=True) and not plain(top, optional=True):
        return True
    with claim(root, owner):
        building = plain(folder, optional=True) and plain(folder/NAV, optional=True)
        landmark = plain(top, optional=True) and plain(top/NAV, optional=True)
        if not building and not landmark:
            return True
        if install._running():
            return False
        with pack.idle_workspace(root):
            try:
                if landmark:
                    _park_landmarks(root, top)
            finally:
                if building and _version(folder) == 2:
                    pack.clear(root)
                elif building:
                    _, nav = _inspect_or_backup(root, folder)
                    if nav is not None:
                        pack.stopped()
                        _switch(folder, nav, False)
    return True
