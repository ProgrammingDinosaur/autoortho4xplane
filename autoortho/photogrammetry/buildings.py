"""Session-owned duplicate building suppression. Never called by the flight loop."""
from functools import lru_cache
import logging
import os
import shutil
import sys
import tempfile
import threading
import time

from . import building_pack as pack
from .coordination import TTL
from .geo import Cell, distance
from .install import NAME
from . import protocol as wire

log = logging.getLogger(__name__)

OFF, STARTING, LOCKED = range(3)


@lru_cache(maxsize=1)
def _kernel():
    import ctypes as c
    from ctypes import wintypes as w
    kernel = c.WinDLL("kernel32")
    kernel.OpenEventW.argtypes = (w.DWORD, w.BOOL, w.LPCWSTR)
    kernel.OpenEventW.restype = w.HANDLE
    return kernel


def _file_phase(root, token):
    """Only the plugin's exclusive lock makes its one-byte signal live."""
    import fcntl

    directory = root/"Output"/NAME
    path = directory/f"start-{token.hex()}.lock"
    try:
        pack.plain(directory.parent)
        pack.plain(directory)
        pack.plain(path, directory=False)
        # A swapped link or FIFO must never redirect or block this check.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            value = os.read(fd, 1)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                info = os.fstat(fd)
                if info.st_nlink == 1 and os.path.samestat(info, path.lstat()):
                    return STARTING if value == b"S" else LOCKED if value == b"L" else OFF
        finally:
            os.close(fd)
    except (OSError, pack.SetupError):
        pass
    return OFF


def phase(token, root=None):
    """Check the matching plugin's early loading window without retaining a handle.

    A new token at every worker restart prevents a stale signal from being used.
    Missing, unsupported and inaccessible all mean leave original buildings.
    """
    if len(token) != 16:
        return OFF
    if sys.platform != "win32":
        return _file_phase(root, token) if root is not None else OFF
    from ctypes import wintypes as w
    kernel = _kernel()
    handle = kernel.OpenEventW(0x00100000, False, "Local\\AutoOrthoPhoto-" + token.hex())
    if not handle:
        return OFF
    try:
        result = kernel.WaitForSingleObject(w.HANDLE(handle), 0)
        return STARTING if result == 0 else LOCKED if result == 258 else OFF
    finally:
        kernel.CloseHandle(w.HANDLE(handle))


def _log_cursor(root):
    """Remember only the file identity and length before asking X-Plane to reload."""
    path = root/"Log.txt"
    try:
        pack.plain(path, directory=False)
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size
    except (OSError, pack.SetupError):
        return None


def _logged_tiles(root, tiles, *, managed=False, since=None):
    """A matching log entry can veto an early write or report a later layer read.

    The flight loop may not run during synchronous loading. X-Plane 12
    can log earlier DSFs before another SDK callback arrives. Look only
    at the last MiB of the current simulator log. Keep no text or paths.
    Missing logs, changed formats or buffering leave the SDK checks intact.
    """
    from . import building_dsf
    path = root/"Log.txt"
    try:
        pack.plain(path, directory=False)
        with path.open("rb") as stream:
            first = 0
            if since is not None:
                stat = os.fstat(stream.fileno())
                device, inode, first = since
                if (stat.st_dev, stat.st_ino) != (device, inode) or stat.st_size <= first:
                    return set()
            stream.seek(max(first, stream.seek(0, 2)-(1 << 20)))
            data = stream.read(1 << 20)
    except (OSError, pack.SetupError):
        return set()
    prefix = "/"+pack.ENTRY if managed else "/"
    paths = {(prefix+building_dsf.relative(t).as_posix()).lower().encode("ascii"): t for t in tiles}
    hits = set()
    for line in data.splitlines():
        if b" I/SCN: DSF load time: " not in line:
            continue
        _, found, name = line.partition(b" for file ")
        if not found:
            continue
        stem, extension, rest = name.replace(b"\\", b"/").lower().rpartition(b".dsf")
        if extension and (not rest or rest.startswith(b" ")):
            name = b"/"+stem+extension
            for suffix, tile in paths.items():
                if name.endswith(suffix):
                    hits.add(tile)
    return hits


class Closed(Exception):
    """The window closed or another workload took priority."""


class Service:
    """A fast preflight and one actual-position check per airport placement."""

    def __init__(self, session, at):
        self.session = session
        self.root = session.builder.xplane
        if self.root != session.store.root.parent.parent or (at and not (
                len(at) == 2 and abs(at[0]) < 75 and abs(at[1]) < 179.8)):
            raise ValueError("Invalid building workspace")
        self.at = at
        self.count = 0
        self.footprint = frozenset()
        self.withdrawal = ""
        self.pending = None
        self.observation = None
        self.hold_until = 0.
        self.commands = self.refreshed = 0
        self.message = "Waiting for X-Plane. No building exclusions active."
        self.checking = self.requested = False
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="PhotoBuildings", daemon=True)
        self.thread.start()

    def status(self):
        """Describe the current view without changing any scenery or starting a scan."""
        view = self.session.view
        if self.footprint and view and Cell.at(view.lat, view.lon) not in self.footprint:
            return ("Outside the area checked at departure. Original buildings here "
                    "may overlap 3D models.")
        return self.message

    def _off(self):
        s = self.session
        return (self.stop.is_set() or s.stopping or s.denied or s.provider_stop
                or not (s.options.enabled and s.options.auto_buildings and s.options.show_models))

    def _check(self, *, immediate=False):
        s = self.session
        while True:
            now = time.monotonic()
            if (self._off() or s.start or s.start_hint or now >= self.until
                    or now-s.gate.stamp >= TTL):
                raise Closed
            if immediate or now >= self.check_after:
                if phase(s.token, self.root) != STARTING:
                    raise Closed
                self.check_after = now+.05
            # No permission to open a transfer here. CPU and disk work
            # independently yield to imagery even after prefetch finished.
            if not any(s.gate.blocks.get(k) for k in ("cpu", "disk")):
                return
            if immediate:
                raise Closed
            self.stop.wait(.08)

    def _room(self, cells):
        """A read-only preflight. Never trim, reserve or unpin models for exclusions."""
        from .builder import COARSE_RESERVATION
        from .options import MiB
        s = self.session
        store = s.store
        size = cells*COARSE_RESERVATION
        return (0 < cells <= s.options.max_cells and s.graphics*MiB >= size
                and store.used+store.reserved+size <= store.limit
                and shutil.disk_usage(store.root).free >= store.free_space+store.reserved+size)

    def _airports(self, plan):
        from .airports import Airports
        from .rocktree import Unavailable
        paths = [p for p, _ in plan.airports]
        try:
            return Airports(paths, self.session.store.index, self._check, build=False)
        except Unavailable:
            # On a first installation no persistent index exists yet. Never
            # modify the unreconciled workspace, even to create an index.
            if shutil.disk_usage(tempfile.gettempdir()).free < 2 << 30:
                raise Closed
            with tempfile.TemporaryDirectory(prefix="ao-airports-") as tmp:
                from pathlib import Path
                return Airports(paths, Path(tmp), self._check)

    def _survey(self):
        from .building_regions import inventory, survey
        from .builder import Preparation
        s = self.session
        builder = s.builder
        self.until = time.monotonic()+30
        self.check_after = 0.
        # Lift only a dormant mount's startup veto for the local scan.
        # The receiver stays idle until there are eligible placements.
        self.checking = True
        self._check()
        options = s.options
        if not self._room(1):
            self.message = "Low space for 3D models. Original buildings kept."
            return
        self.message = "Checking local buildings near the expected start."
        plan = pack.inspect(self.root, builder.mounts)
        if _logged_tiles(self.root, plan.tiles):
            self.message = "Scenery loading already started. Original buildings kept."
            return
        if not any(source for _, _, source, _ in plan.sources):
            self.message = "No supported building layers near departure. Originals kept."
            return
        nearby = Preparation.nearby(self.at)
        index = getattr(s, "photo_index", None)
        if index:
            index.location(self.at, nearby)
        local = inventory(plan, self.at, nearby, options.far_m, self._check,
                          index=index.inventory if index else None)
        if sum(map(len, local.by_cell.values())) < 3:
            self.message = "No supported building group near this start. Originals kept."
            return
        self._check(immediate=True)
        self.message = "Checking 3D coverage around the expected start."
        self.requested = True
        db = self._airports(plan)
        while True:
            self._check()
            job = builder.preparation
            if job and job.preflight and job.finished:
                if job.error or not job.evidence:
                    raise Closed
                epoch, expires, packets = job.evidence
                job.evidence = ()
                self.until = min(self.until, expires)
                break
            self.stop.wait(.05)
        started = time.monotonic()
        result = survey(plan, db, s.store, self.at, epoch, packets, self._check,
                        max_level=options.max_level, local=local)
        if index:
            index.matched_ms = round(1000*(time.monotonic()-started), 1)
        if s.options != options:
            raise Closed
        if not result.zones:
            self.message = "No verified overlaps near departure. Originals kept."
            return
        if not self._room(len({Cell.at(z.lat, z.lon) for z in result.zones})):
            self.message = "Insufficient space for the replacement models. Originals kept."
            return
        self.message = "Verifying the building layer."
        self.tiles = {zone.tile for zone in result.zones}
        if _logged_tiles(self.root, self.tiles):
            self.message = "Scenery loading already started. Original buildings kept."
            return
        pack.publish(self.root, builder.mounts, plan, result.zones, lambda: self._check(immediate=True))
        self.published_options, self.epoch = options, epoch
        self.count = len(result.zones)
        self.message = (f"{self.count:,} building rules prepared near departure. "
                        "X-Plane may already have read the scenery.")
        self.footprint = frozenset(nearby)
        log.info("Automatic building exclusions: %d cells, %d placements, %d verified, %d zones",
                 result.cells, result.tested, result.confirmed, self.count)

    def _clear(self, reason):
        """Drop our rules before preparing a different airport, never edit the INI."""
        self.pending = None
        self.observation = None
        self.footprint = frozenset()
        if self.count:
            pack.clear(self.root)
            self.count = 0
        self.message = reason

    def command(self, view, now):
        """Only the control thread can send. No file checks or blocking in this path."""
        pending = self.pending
        s = self.session
        if not pending or self._off() or s.guard or not s.state or view.pending:
            return None
        visit, at, models, until = pending
        if (now >= until or view.airport != visit or view.parking != wire.PARKED
                or not view.moving or not view.flags & 8 or s.state.epoch != view.epoch
                or s.state.revision != view.snapshot or s.mode != wire.SHOW
                or s.options != self.published_options or not s.gate.clear("cpu", "disk")
                or not s.builder.source or s.builder.source.epoch != self.epoch
                or now >= s.builder.source.expires or
                any(not s.state.displayed(k, a) or k not in s.demand.validated for k, a in models.items())):
            return None
        self.commands += 1
        return wire.refresh(s.token, view, at, s.joins.outside(models))

    def _refresh(self, visit, at, models):
        """Keep the DSFs stable across a synchronous scenery load, even if a view is lost."""
        s = self.session
        cursor = _log_cursor(self.root)
        until = time.monotonic()+2.
        self.message = "Verified buildings at this start. Refreshing scenery while parked may pause X-Plane."
        self.pending = visit, at, models, until
        try:
            while not self._off() and phase(s.token, self.root) != OFF:
                v = s.view
                if v and v.parking == wire.REFRESHED and distance(*at, v.aircraft_lat, v.aircraft_lon) < 35:
                    self.refreshed += 1
                    if cursor is not None:
                        self.observation = cursor, time.monotonic()+1., 0
                    self.message = (f"Scenery reload requested for {self.count:,} building rules near "
                                    "departure. Actual removals are unknown.")
                    return True
                if (not v or v.airport != visit or v.parking == wire.DEPARTED
                        or (s.last_view >= until and v.parking != wire.REFRESHED)):
                    break
                state = s.state
                if (state and state.revision == v.snapshot and
                        any(not state.displayed(k, a) for k, a in models.items())):
                    break
                self.stop.wait(.06)
        finally:
            self.pending = None
        self._clear("Scenery refresh cancelled. Original buildings kept for future loads.")
        return False

    def _observe_reload(self):
        """Report new DSF reads only. A missing log can never cause another reload."""
        cursor, due, attempt = self.observation
        now = time.monotonic()
        if now < due or now-self.session.last_view >= 1. or not self.session.gate.clear("disk"):
            return
        reads = _logged_tiles(self.root, self.tiles, managed=True, since=cursor)
        if reads == self.tiles or attempt == 2:
            self.observation = None
            if reads:
                self.message = (f"After the reload request X-Plane logged the building layer for "
                                f"{len(reads)} of {len(self.tiles)} tiles. Actual removals are unknown.")
            else:
                self.message = "Building layer read unconfirmed after the reload request. Overlaps may remain."
            log.info("Airport refresh: %d rules, %d of %d layer reads logged",
                     self.count, len(reads), len(self.tiles))
        else:
            self.observation = cursor, now+(3., 10.)[attempt], attempt+1

    def _retirement(self):
        """A prior survey cannot outlive the assumptions it verified."""
        opts = self.session.options
        if (opts.far_m < self.published_options.far_m or
                opts.max_level < 18 <= self.published_options.max_level):
            return "3D range or detail reduced."
        source = self.session.builder.source
        if source and source.epoch not in (0, self.epoch):
            return "3D coverage changed."
        return ""

    def _selected(self, number, at):
        from .departures import Visit
        self._clear("Checking buildings near the selected airport.")
        self.withdrawal = ""
        try:
            Visit(self, number, at).run()
        except Closed:
            self._clear("Airport check interrupted. Original buildings kept for future loads.")
        except pack.MissingLayer as exc:
            self._clear(str(exc))
        except PermissionError:
            self._clear("Cannot read the building layer. Check folder access with X-Plane closed.")
        except Exception as exc:
            log.warning("Airport check skipped (%s)", type(exc).__name__)
            self._clear("Could not verify this airport. Original buildings kept for future loads.")

    def _monitor(self):
        """Use aircraft placement events, never the camera or a normal landing, as a new start."""
        s = self.session
        handled = 0
        checked = read_log = early_read = False
        while not (self.stop.is_set() or s.stopping or s.denied or s.provider_stop):
            v = s.view
            if self._off() or phase(s.token, self.root) == OFF:
                if self.count:
                    self._clear("Layer emptied. Loaded areas may have gaps until X-Plane reloads the scenery.")
                self.stop.wait(.25)
                continue
            if self.count:
                reason = self._retirement()
                if reason:
                    self.withdrawal = reason
                    self._clear(reason + " Layer emptied for future loads.")
            if self.count and self.observation and v and v.airport == handled:
                self._observe_reload()
            if self.count and not handled:
                if not checked:
                    at = s.start_hint
                    if v and v.moving and v.flags & 8:
                        at = v.aircraft_lat, v.aircraft_lon
                        checked = True
                    if at and distance(*self.at, *at) > 6000:
                        self.withdrawal = "Different departure detected."
                        self._clear(self.withdrawal + " Checking the selected start when parked.")
                if self.count and checked and not read_log and not s.gate.blocks.get("disk"):
                    read_log = True
                    reads = _logged_tiles(self.root, self.tiles, managed=True)
                    early_read = reads == self.tiles
                    if reads:
                        self.message = (f"{self.count:,} rules near departure. X-Plane logged the layer for "
                                        f"{len(reads)} of {len(self.tiles)} tiles. Actual removals are unknown.")
            if v and v.airport and v.airport != handled:
                if v.parking == wire.PARKED and v.flags & 8 and v.moving:
                    at = v.aircraft_lat, v.aircraft_lon
                    # A successful early read avoids any additional load. A
                    # prediction alone must never consume an actual visit.
                    covered = not handled and self.count and early_read and Cell.at(*at) in self.footprint
                    handled = v.airport
                    if not covered:
                        self._selected(handled, at)
                elif v.parking == wire.REFRESHED:
                    handled = v.airport  # A duplicate airport message during our own reload.
                elif v.parking == wire.DEPARTED:
                    if handled and self.count:
                        self._clear("New start in motion. Layer emptied for future loads.")
                    handled = v.airport
                    if not self.count:
                        self.message = "Aircraft moving or on-ground check unavailable. Original buildings kept."
            self.stop.wait(.25)

    def _run(self):
        try:
            while not self._off():
                window = phase(self.session.token, self.root)
                if window != OFF:
                    break
                self.stop.wait(.25)
            else:
                return
            try:
                if self.at and window == STARTING and not self.session.start:
                    self._survey()
                else:
                    self.message = "Waiting for the selected airport. Original buildings kept for now."
            except Closed:
                self.message = "Early check incomplete. Waiting for the selected airport."
            except pack.MissingLayer as exc:
                self.message = str(exc)
            except Exception as exc:
                self.message = "Early building check unavailable. Waiting for the selected airport."
                log.warning("Automatic building check skipped (%s)", type(exc).__name__)
            finally:
                self.requested = self.checking = False
                job = self.session.builder.preparation
                if job and job.preflight:
                    job.evidence = ()
            self._monitor()
        except Exception as exc:
            self.message = "Could not verify building coverage. Check the building layer."
            log.warning("Automatic building check stopped (%s)", type(exc).__name__)
        finally:
            if self.count:
                try:
                    self._clear((self.withdrawal+" Layer emptied. Loaded areas may have gaps until "
                                 "X-Plane reloads the scenery.").strip())
                except Exception as exc:
                    self.message = "Could not empty building exclusions. Restart streaming with X-Plane closed."
                    log.warning("Could not clear building exclusions (%s)", type(exc).__name__)

    def close(self):
        self.stop.set()
        self.thread.join(timeout=1.)
