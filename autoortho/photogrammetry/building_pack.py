"""One managed, normally empty overlay. Change the pack order only with X-Plane closed."""
from collections import defaultdict
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import tempfile
import time

from . import BUILDING_BACKUPS as BACKUPS, BUILDING_LAYER as NAME, building_dsf as dsf, install
from .install import SetupError, plain
from .protocol import atomic


ENTRY = f"Custom Scenery/{NAME}/"
MAX_INI = 2 << 20
LAYER = re.compile(r"simheaven_x-world(?:-pro)?_[\w-]+-(?:0?8-footprints|0?9-scenery|5-footprints|6-scenery)",
                   re.IGNORECASE)


def stopped():
    if install._running():
        raise SetupError("Close X-Plane before registering the building layer.")


def idle_workspace(root):
    """Do not contend with a live worker, even in a different copy of AutoOrtho."""
    from .store import workspace_lock
    stopped()
    folder = root/"Output"/install.NAME
    path = folder/".worker.lock"
    plain(root/"Output")
    if plain(folder, optional=True) and plain(path, directory=False, optional=True):
        return workspace_lock(path, create=False)
    return nullcontext()


def read_ini(root):
    folder = root / "Custom Scenery"
    plain(folder)
    path = folder / "scenery_packs.ini"
    plain(path, directory=False)
    with path.open("rb") as stream:
        raw = stream.read(MAX_INI+1)
    if not raw or len(raw) > MAX_INI or b"\x00" in raw:
        raise SetupError("Cannot check the scenery order.")
    return raw


def entries(raw):
    """Read names but keep the byte lines for edits, including comments, BOM and CRLF."""
    lines = raw.decode("utf-8-sig").split("\n")
    if len(lines) < 4 or lines[0].strip() not in ("A", "I") or lines[2].strip() != "SCENERY":
        raise SetupError("Unrecognized scenery_packs.ini header.")
    for i, line in enumerate(lines[3:], 3):
        name = line.strip()
        if not name or name.startswith(("#", ";")):
            continue
        match = re.fullmatch(r"(SCENERY_PACK(?:_DISABLED)?)\s+(.+)", name)
        if not match:
            raise SetupError("Unrecognized scenery entry. Check scenery_packs.ini.")
        yield i, match[1] == "SCENERY_PACK", match[2].replace("\\", "/").rstrip("/")


def mine(name, layer=NAME):
    return name.casefold() == f"Custom Scenery/{layer}".casefold()


OWNER = install.OWNER + ".buildings"
MARKER = "autoortho-buildings.json"


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _order(data):
    # X-Plane can normalize line endings and comments on exit.
    return _digest("\n".join(name.casefold() for _, on, name in entries(data) if on).encode())


def _interrupted(root, raw, indices, *, with_buildings=False):
    """Prove ownership of a lone order entry after an interrupted rename.

    An arbitrary entry with the same name is never enough. Both the
    pre-edit backup and the digest of the exact inserted order must agree.
    """
    if len(indices) != 1:
        return False
    lines = raw.split(b"\n")
    del lines[indices[0]]
    previous = b"\n".join(lines)
    orders = {previous}
    if with_buildings:
        # The landmark and building entries can be installed in one atomic edit.
        orders.add(_strip(previous, _line(previous)[0]))
    sizes = {len(order) for order in orders}
    output = root/"Output"
    backups = output/BACKUPS
    if not plain(output, optional=True) or not plain(backups, optional=True):
        return False
    for parent in sorted(backups.glob("*-install-*"), reverse=True)[:64]:
        plain(parent)
        proof = parent/"installed.sha256"
        original = parent/"scenery_packs.ini"
        if (plain(proof, directory=False, optional=True) and proof.stat().st_size == 64
                and proof.read_bytes() == _digest(raw).encode()
                and plain(original, directory=False, optional=True)
                and original.stat().st_size in sizes and original.read_bytes() in orders):
            return True
    return False


def _backup(root, raw, action):
    output = root/"Output"
    plain(output)
    parent = output/BACKUPS
    if not plain(parent, optional=True):
        parent.mkdir()
    folder = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-")+action+"-", dir=parent))
    atomic(folder/"scenery_packs.ini", raw, durable=True)
    return folder


def _replace(root, expected, new):
    if read_ini(root) != expected:
        raise SetupError("Scenery order changed. Stop other scenery tools and check again.")
    atomic(root/"Custom Scenery"/"scenery_packs.ini", new, durable=True)


def departure():
    return _route_at("origin")


def destination():
    return _route_at("destination")


def _route_at(endpoint):
    """An already loaded, explicitly enabled plan. Never fetch or log route data."""
    import sys
    for name in ("autoortho.aostats", "aostats"):
        stats = sys.modules.get(name)
        if not stats:
            continue
        try:
            if stats.get_stat("simbrief_route_enabled") is not True:
                continue
            origin = stats.get_stat("simbrief_route_snapshot")[endpoint]
            if not isinstance(origin, dict) or not origin.get("icao_code"):
                continue
            lat, lon = float(origin["pos_lat"]), float(origin["pos_long"])
            if abs(lat) < 75 and abs(lon) < 179.8 and (lat or lon):
                return lat, lon
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            continue
    return None


def focus(root):
    """One bounded, local hint. Never treat saved flight preferences as coverage."""
    folder = root/"Output"/"preferences"
    path = folder/"Freeflight.prf"
    if not plain(folder, optional=True) or not plain(path, directory=False, optional=True):
        return None
    with path.open("rb") as f:
        data = f.read(256*1024+1)
    if len(data) > 256*1024:
        return None
    try:
        stamp, = (line[6:] for line in data.splitlines() if line.startswith(b"_time "))
        location = json.loads(stamp)["local_time"]
        lat, lon = location["latitude"], location["longitude"]
        if (all(type(n) in (float, int) for n in (lat, lon))
                and abs(lat) < 75 and abs(lon) < 179.8 and (lat or lon)):
            return float(lat), float(lon)
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def tiles_near(focus):
    lat, lon = focus
    # The preparation requests the nearest 48 ordinary cells. Include
    # neighbours across a degree line, never the opposite side of the world.
    width = .055/math.cos(math.radians(lat))
    return tuple(sorted({(math.floor(lat+dy), math.floor(lon+dx))
                         for dy in (-.055, .055) for dx in (-width, width)}))


def _owned(folder):
    """Accept only an exact generated tree. Both sides of an atomic swap are valid."""
    error = SetupError("Modified or unrecognized building layer. Left untouched.")
    plain(folder)
    marker = folder/MARKER
    plain(marker, directory=False)
    if marker.stat().st_size > 4096:
        raise error
    info = json.loads(marker.read_bytes())
    if (type(info) is not dict or info.get("owner") != OWNER or info.get("version") != 2
            or type(info.get("files")) is not list or len(info["files"]) > 4
            or not re.fullmatch("[0-9a-f]{64}", str(info.get("order")))):
        raise error
    expected = defaultdict(set)
    expected[folder].add(MARKER)
    active, seen = set(), set()
    if not info["files"]:
        # A registered layer with no predicted airport has no placeholder
        # coordinates. The nav folder must exist and be completely empty.
        nav = folder/"Earth nav data"
        plain(nav)
        expected[folder].add(nav.name)
        expected[nav] = set()
    for row in info["files"]:
        if type(row) is not list or len(row) != 3:
            raise error
        lat, lon, digest = row
        if (type(lat) is not int or type(lon) is not int or not -90 <= lat < 90 or not -180 <= lon < 180
                or (lat, lon) in seen or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise error
        tile = lat, lon
        seen.add(tile)
        path = folder/dsf.relative(tile)
        for child in (path.parent.parent, path.parent, path):
            plain(child, directory=child != path)
            expected[child.parent].add(child.name)
        if path.stat().st_size > (1 << 20):
            raise error
        data = path.read_bytes()
        if data != dsf.overlay(tile, ()):
            if _digest(data) != digest:
                raise error
            active.add(tile)
    for directory, names in expected.items():
        if {item.name for item in directory.iterdir()} != names:
            raise error
    return info, active


def _line(raw, layer=NAME):
    own = [(i, on) for i, on, name in entries(raw) if mine(name, layer)]
    if len(own) > 1:
        kind = "building" if layer == NAME else "landmark"
        raise SetupError(f"Duplicate {kind} layer entries. Check the scenery order.")
    return own[0] if own else (None, False)


def _source(base):
    if LAYER.fullmatch(base):
        return "xworld"
    if base.casefold() == "yautoortho_overlays":
        return "extracted"  # Installed, physical copies of stock overlay placements.
    return ""


def _ordered(raw):
    """Protect airports and higher priority packs. With no supported overlay, go last."""
    rows = list(entries(raw))
    if not rows:
        raise SetupError("No active scenery order to check.")
    targets = [i for i, on, n in rows if on and _source(n.rsplit("/", 1)[-1])]
    last = max(i for i, _, _ in rows)
    index = min(targets, default=last+1)
    if not any(i < index and on and name == "*GLOBAL_AIRPORTS*" for i, on, name in rows):
        raise SetupError("Global Airports must be above the building layers.")
    if any(on and "exclusion" in name.casefold() and ("building" in name.casefold()
           or "xpme" in name.casefold()) for _, on, name in rows):
        raise SetupError("Another building exclusion layer is enabled.")
    lines = raw.split(b"\n")
    suffix = b"\r" if lines[index-1].endswith(b"\r") else b""
    lines.insert(index, b"SCENERY_PACK " + ENTRY.encode("ascii") + suffix)
    return b"\n".join(lines)


def _strip(raw, index):
    if index is None:
        return raw
    lines = raw.split(b"\n")
    del lines[index]
    return b"\n".join(lines)


def _save(folder, info):
    atomic(folder/MARKER, json.dumps(info, separators=(",", ":")).encode(), durable=True)


@contextmanager
def _staging(root, prefix=".ao-buildings-"):
    """Build the public scenery tree with ordinary directory inheritance.

    A Windows rename keeps the source ACL. Python's private temporary
    directories can leave a pack readable by the registering process but
    inaccessible to a simulator running with a different access token.
    Keep the INI backups private. Never recurse through a failed swap.
    """
    parent = root/"Output"
    plain(parent)
    tmp = parent/(prefix+secrets.token_hex(12))
    tmp.mkdir()
    try:
        yield tmp
    finally:
        try:
            tmp.rmdir()
        except OSError:
            pass  # Leave an incomplete or modified tree for inspection.


class MissingLayer(SetupError):
    pass


def _blank(folder, raw, tiles):
    (folder/"Earth nav data").mkdir(parents=True)
    files = []
    for tile in tiles:
        path = folder/dsf.relative(tile)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = dsf.overlay(tile, ())
        atomic(path, data, durable=True)
        files.append([*tile, _digest(data)])
    _save(folder, dict(owner=OWNER, version=2, order=_order(raw), files=files))
    _owned(folder)


def clear(root):
    """The workspace owner may always withdraw its own exclusions.

    Existing scenery in the simulator stays as loaded. The next tile read
    sees an empty overlay. Never change the order during this operation.
    """
    folder = root/"Custom Scenery"/NAME
    plain(folder.parent)
    _, active = _owned(folder)
    for tile in active:
        atomic(folder/dsf.relative(tile), dsf.overlay(tile, ()), durable=True)


def arm(root, enabled, *, planned=None, follow=False):
    """Return a prediction, () for actual-airport only, or None for no layer.

    Only the owner of a stopped simulator may register or change pack order.
    A later streaming start can attach to a verified, already empty layer.
    """
    folder = root/"Custom Scenery"/NAME
    if not plain(folder.parent, optional=True):
        return None
    exists = plain(folder, optional=True)
    if enabled and follow and install._running():
        if not exists:
            raise SetupError("Start streaming before X-Plane once to register the building layer.")
        _idle_layer(root)
        return ()
    if not enabled and not exists:
        # A crash can leave just the order entry after the INI replacement.
        # Without our backup there is no proof and nothing to remove.
        if not plain(root/"Output"/BACKUPS, optional=True):
            return None
        raw = read_ini(root)
        index, _ = _line(raw)
        if index is None or not _interrupted(root, raw, [index]):
            return None
    with idle_workspace(root):
        old = None
        if exists:
            clear(root)
            old, _ = _owned(folder)
        raw = read_ini(root)
        index, on = _line(raw)
        if not exists and index is None and not enabled:
            return None
        if index is not None and not exists and not _interrupted(root, raw, [index]):
            raise SetupError("Cannot verify the existing building entry. Left untouched.")
        if enabled and index is not None and not on:
            raise SetupError("The building layer is disabled in scenery_packs.ini.")
        at = (planned or focus(root)) if enabled else None
        if not at and enabled:
            if not follow:
                return None
            at = ()
        original = _strip(raw, index)
        new = _ordered(original) if enabled else original
        tiles = tiles_near(at) if at else ()
        if old and enabled and _order(raw) == _order(new) == old["order"]:
            # A new departure alone does not justify another INI backup.
            if tuple(tuple(r[:2]) for r in old["files"]) != tiles:
                retarget(root, at, stopped)
            return at
        if enabled and old:
            # X-Plane drops packs it could not read. Restore a missing line
            # only if that one insertion reproduces the previously recorded
            # order. A disabled line or a priority edit belongs to the user.
            if index is None:
                if _order(new) != old["order"]:
                    raise SetupError("Building layer missing and scenery priority changed. Original buildings kept.")
            elif _order(raw) != _order(new):
                raise SetupError("Building layer priority changed. Original buildings kept.")
        # Never leave an unlisted active folder. Stage an inert replacement
        # and back up the previous INI before touching the user's order.
        with _staging(root) as tmp:
            staged = tmp/NAME
            if enabled:
                _blank(staged, new, tiles)
            backup = _backup(root, raw, "install" if enabled else "remove")
            if enabled:
                atomic(backup/"installed.sha256", _digest(new).encode(), durable=True)
            stopped()
            if (read_ini(root) != raw or plain(folder, optional=True) != exists
                    or (old and _owned(folder) != (old, set()))):
                raise SetupError("Scenery changed before registration.")
            if old:
                folder.rename(backup/NAME)
            try:
                if new != raw:
                    _replace(root, raw, new)
                if enabled:
                    stopped()
                    if read_ini(root) != new or plain(folder, optional=True):
                        raise SetupError("Scenery changed during registration.")
                    staged.rename(folder)
            except Exception:
                if not plain(folder, optional=True):
                    if new != raw and read_ini(root) == new:
                        _replace(root, new, raw)
                    if old and read_ini(root) == raw:
                        (backup/NAME).rename(folder)
                raise
        return at


def _folder(root, name):
    parts = name.split("/")
    if (len(parts) != 2 or parts[0].casefold() != "custom scenery" or not parts[1]
            or ":" in parts[1] or parts[1].endswith((".", " "))):
        raise SetupError(f"Cannot verify the location of {name}. Keep existing buildings.")
    return root / name


def _tile(pack, tile):
    nav, block, filename = dsf.relative(tile).parts
    for path in (pack, pack/nav, pack/nav/block):
        if not plain(path, optional=True):
            return None
    path = pack/nav/block/filename
    return path if plain(path, directory=False, optional=True) else None


def _stamp(path):
    st = path.stat()
    return st.st_size, st.st_mtime_ns, st.st_ino


@dataclass(frozen=True, slots=True)
class Plan:
    order: str
    tiles: tuple
    sources: tuple
    airports: tuple


def _idle_layer(root):
    """Revalidate ownership, priority and every path before changing any file."""
    folder = root/"Custom Scenery"/NAME
    raw = read_ini(root)
    index, enabled = _line(raw)
    if index is None:
        raise MissingLayer("X-Plane omitted the building layer. Close X-Plane and restart streaming to register it again.")
    info, active = _owned(folder)
    if (not enabled or active or info["order"] != _order(raw)
            or info["order"] != _order(_ordered(_strip(raw, index)))):
        raise SetupError("The building layer or scenery order changed.")
    return raw, index, info


def _discard_blank(folder, info):
    """Remove only the individual files of an unchanged, inactive copy."""
    if _owned(folder) != (info, set()):
        raise SetupError("The previous building layer changed. Left it in Output.")
    subdirs = set()
    for lat, lon, _ in info["files"]:
        path = folder/dsf.relative((lat, lon))
        path.unlink()
        subdirs.add(path.parent)
    for path in subdirs:
        path.rmdir()
    (folder/"Earth nav data").rmdir()
    (folder/MARKER).unlink()
    folder.rmdir()


def retarget(root, at, check):
    """Swap only a verified *empty* layer for another. Never edit live pack order."""
    tiles = tiles_near(at) if at else ()
    registered = _idle_layer(root)
    raw, _, previous = registered
    if tuple(tuple(r[:2]) for r in previous["files"]) == tiles:
        return
    folder = root/"Custom Scenery"/NAME
    plain(root/"Output")
    # Never put a previously live folder under recursive temporary cleanup.
    # Another tool could insert a file or reclaim the destination mid-swap.
    with _staging(root, ".ao-visit-") as tmp:
        _swap_empty(root, check, tiles, registered, folder, tmp)


def _swap_empty(root, check, tiles, registered, folder, tmp):
    raw, _, previous = registered
    staged, old = tmp/NAME, tmp/"previous"
    prepared = None
    try:
        _blank(staged, raw, tiles)
        prepared, _ = _owned(staged)
        check()
        if _idle_layer(root) != registered:
            raise SetupError("Building layer changed during airport selection.")
        folder.rename(old)
        try:
            if read_ini(root) != raw or _owned(old) != (previous, set()):
                raise SetupError("Scenery changed during airport selection.")
            # Do not wait for imagery or a worker heartbeat between the
            # two renames. Both directories contain only empty DSFs.
            staged.rename(folder)
        except Exception:
            if not plain(folder, optional=True):
                old.rename(folder)
            raise
        _discard_blank(old, previous)
    finally:
        # Only the scratch copy we made is expendable after a failed swap.
        # Leave any unrecognized files and a blocked rollback under Output.
        try:
            if prepared and plain(staged, optional=True):
                _discard_blank(staged, prepared)
        except (OSError, ValueError, SetupError):
            pass


def inspect(root, mounts=()):
    """All layers below us can block an exclusion. Never open a virtual DSF."""
    from . import airports
    raw, index, info = _idle_layer(root)
    tiles = tuple(tuple(r[:2]) for r in info["files"])
    sources = []
    paths = {Path(p) for p in mounts}
    for i, on, name in entries(raw):
        if not on or i <= index:
            continue
        pack = _folder(root, name)
        base = pack.name.lower()
        if base == "z_ao_stream_xp12":
            continue  # AutoOrtho base mesh. No objects or facades.
        if pack in paths or base.startswith(("yao_stream_", "y_ao_", "z_ao_")):
            raise SetupError("Can't verify a lower streamed overlay.")
        plain(pack)
        nav = pack/"Earth nav data"
        if not plain(nav, optional=True):
            continue
        if (nav/"apt.dat").exists():
            raise SetupError("An airport is below the building layers.")
        for tile in tiles:
            path = _tile(pack, tile)
            if path:
                sources.append((tile, path, _source(base), _stamp(path)))
    plain(root/"Global Scenery")
    for region in ("X-Plane 12 Global Scenery", "X-Plane 12 Demo Areas"):
        for tile in tiles:
            path = _tile(root/"Global Scenery"/region, tile)
            if path:
                sources.append((tile, path, "native", _stamp(path)))
    if len(sources) > 32:
        raise SetupError("Too many lower scenery layers to verify safely.")
    apt = airports.active_paths(root, mounts)
    default = root/"Global Scenery"/"Global Airports"/"Earth nav data"/"apt.dat"
    if default not in apt:
        raise SetupError("Cannot verify Global Airports. Original buildings kept.")
    return Plan(info["order"], tiles, tuple(sources), tuple((p, _stamp(p)) for p in apt))


def publish(root, mounts, plan, zones, check):
    """Publish only complete DSFs in a verified startup or parked window.

    Save the intended checksums first. If the worker stops during a write
    both the empty and the published versions are still recognizable.
    """
    if not 0 < len(zones) <= dsf.MAX_ZONES or len(set(zones)) != len(zones):
        raise ValueError("Invalid exclusion set")
    folder = root/"Custom Scenery"/NAME
    grouped = defaultdict(list)
    for item in zones:
        if item.tile not in plan.tiles:
            raise ValueError("Unregistered tile")
        grouped[item.tile].append(item)
    files = {t: dsf.overlay(t, grouped[t]) for t in plan.tiles}
    check()
    if inspect(root, mounts) != plan:
        raise SetupError("A lower scenery layer changed.")
    check()
    _save(folder, dict(owner=OWNER, version=2, order=plan.order,
                       files=[[*t, _digest(blob)] for t, blob in files.items()]))
    try:
        for tile, items in grouped.items():
            if items:
                path = folder/dsf.relative(tile)
                plain(path, directory=False)
                if path.read_bytes() != dsf.overlay(tile, ()) or _order(read_ini(root)) != plan.order:
                    raise SetupError("Scenery changed during activation.")
                check()
                atomic(path, files[tile], durable=True)
        if _owned(folder)[1] != {t for t, items in grouped.items() if items}:
            raise SetupError("Could not verify the active exclusions.")
    except Exception:
        clear(root)
        raise


def after_worker(root):
    """Parent fallback for a terminated worker. Never clear another worker's layer."""
    from .store import workspace_lock
    output = root/"Output"
    plain(output)
    plain(output/install.NAME)
    with workspace_lock(output/install.NAME/".worker.lock", create=False):
        clear(root)
