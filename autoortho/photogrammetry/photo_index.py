"""Optional worker-side photogrammetry data. Never wait for GitHub to check a building."""
from collections import deque
from pathlib import Path
import logging
import threading
import time

from . import building_pack, index_cache as cache, index_channel as channel
from .coordination import TTL
from .surface_index import Region, SurfaceIndex, priority

log = logging.getLogger(__name__)
PENDING_BYTES = 64 << 20
WARM_BYTES = 16 << 20


class Service:
    """One session, one immutable revision. Only the background thread talks to GitHub."""

    def __init__(self, session, destination, *, root=None, network=None, keys=None):
        self.session = session
        self.destination = self._location(destination)
        self.root = root or Path.home()/".autoortho-data"/"photo-index-v1"
        self.transport = network or channel.Transport(self._grant)
        self.channel = channel.Channel(self.root, self.transport, keys=keys)
        self.revision = self.inventory = None
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.saves = deque()
        self.queued = 0
        self.pending = {}
        self.hint = None
        self.baseline = None
        self.departure = ()
        self._area = None
        self.update = "local"
        self.staged = 0
        self.matched_ms = 0.
        self.thread = threading.Thread(target=self._run, name="PhotoIndex", daemon=True)

    @staticmethod
    def _location(point):
        if (isinstance(point, (list, tuple)) and len(point) == 2
                and all(type(n) in (int, float) for n in point)
                and abs(point[0]) < 75 and abs(point[1]) < 179.8):
            return tuple(point)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join(timeout=.25)

    def _alive(self):
        s = self.session
        return not self.stop.is_set() and not s.stopping and not s.denied and not s.provider_stop

    def _enabled(self):
        opts = self.session.options
        return self._alive() and opts.enabled and opts.show_models

    def _disk(self):
        g = self.session.gate
        if (not self._enabled() or not 0 <= time.monotonic()-g.stamp < TTL
                or g.blocks.get("cpu") or g.blocks.get("disk")):
            raise channel.Paused

    def _idle(self):
        s = self.session
        return (self._enabled() and s.gate.clear("network", "cpu", "disk")
                and not s.gate.streaming and not s.job and not s.sides
                and not s.builder.current and not s.finishing
                and not (s.buildings and s.buildings.checking))

    def _grant(self, amount):
        deadline = time.monotonic()+3.
        while self._enabled() and time.monotonic() < deadline:
            if self._idle() and self.session.gate.spare(amount):
                return
            self.stop.wait(.04)
        raise channel.Paused

    def _current(self, now):
        rev = self.revision
        return rev if rev is not None and rev.head.issued <= now < rev.head.expires else None

    def _maps(self, now):
        """Use one signed world edition, or fill gaps in a regional survey locally."""
        rev = self._current(now)
        grid = rev.surface if rev else None
        if grid and not grid.as_of <= now < grid.expires:
            grid = None
        if grid and rev.catalog.world_hints:
            # The publisher may have withdrawn an older positive. Unknown
            # retains normal discovery without reviving a stale hint.
            return grid, None
        base = self.baseline
        return grid, base if base and base.as_of <= now else None

    def ranking(self):
        """Freeze both maps for this sort. Never wait for either one."""
        now = time.time()
        survey, base = self._maps(now)
        if survey or base:
            return lambda cell: priority(cell, now, survey, base)

    def prioritize(self, cells):
        rank = self.ranking()
        return tuple(sorted(cells, key=rank)) if rank else cells

    def _area_status(self, now):
        cells = self.departure
        grid, base = self._maps(now)
        # Refresh after a late map load or expiry, never rescan the footprint
        # on every statistics tick. A hint is distinct from a current survey.
        key = cells, grid, base
        if not self._area or self._area[0] != key:
            mapped = grid.region(cells, now) if grid else Region.UNKNOWN
            hinted = bool(base and mapped is Region.UNKNOWN and any(
                priority(c, now, grid, base) == 0 for c in cells))
            origin = "github" if grid and not hinted else "bundled" if base else "local"
            self._area = key, (mapped.name.lower(), hinted, origin)
        return self._area[1]

    def location(self, at, cells):
        """Record a real start, never a turn of the camera or a normal landing."""
        self.departure = tuple(cells)
        self.hint = self._location(at)
        self.wake.set()

    def _enqueue(self, pending):
        cost = pending.cost()
        with self.lock:
            if self.queued+cost > PENDING_BYTES or self.stop.is_set():
                return
            self.queued += cost
            self.saves.append((cost, pending))
        self.wake.set()

    def _request(self, asset):
        if asset is None:
            return
        with self.lock:
            if len(self.pending) < 64:
                self.pending.setdefault(asset.digest, asset)
        self.wake.set()

    def _window(self, layer, bounds):
        rev = self._current(time.time())
        window = rev.catalog.match(layer, bounds) if rev else None
        if not window:
            return None
        # Lookup is disk-only. If a member is missing, the current verification
        # continues down the ordinary local path without another reload.
        table = self.channel.member(window.table)
        rules = self.channel.member(window.rules) if window.rules else None
        if table is None:
            self._request(window.table)
        if window.rules and rules is None:
            self._request(window.rules)
        if table is not None:
            return table, rules

    def _warm(self, at):
        from .builder import Preparation
        now = time.time()
        rev = self._current(now)
        if (not at or not self.session.buildings or not self.session.options.auto_buildings or not rev or not rev.surface
                or rev.surface.region(Preparation.nearby(at), now) not in (Region.INTERIOR, Region.MIXED)):
            return
        left = WARM_BYTES
        for tile in building_pack.tiles_near(at):
            for window in rev.catalog.tiles.get(tile, ()):
                w, s, e, n = window.bounds
                if not (w <= at[1] <= e and s <= at[0] <= n):
                    continue
                for asset in (window.table, window.rules):
                    if asset and asset.size <= left:
                        self._request(asset)
                        left -= asset.size

    def _save_one(self):
        with self.lock:
            if not self.saves:
                return False
            cost, work = self.saves[0]
        try:
            work.save(self.inventory.private, self._disk)
        except cache.BAD_DATA:
            pass
        with self.lock:
            self.saves.popleft()
            self.queued -= cost
        return True

    def _refresh(self, now):
        try:
            new = self.channel.refresh(now, self._disk)
            if new is not None:
                if self.revision is None:
                    self.revision = new
                elif new.head.sequence != self.revision.head.sequence:
                    self.staged = new.head.sequence
            self.update = "ready"
        except channel.Paused:
            self.update = "deferred"
            self.channel.next_check = now+60
        except Exception as exc:
            self.update = "unavailable"
            self.channel.next_check = now+channel.RETRY
            log.debug("Optional photo data refresh unavailable (%s)", type(exc).__name__)

    def _run(self):
        try:
            # A missing or unwritable user cache must not disable the built-in map.
            self.baseline = SurfaceIndex.bundled()
            cache.folder(self.root.parent)
            cache.folder(self.root)
            self.inventory = cache.InventoryCache(self.root, enqueue=self._enqueue, remote=self._window)
            self.revision = self.channel.local(time.time())
            warmed = None
            # Hiding models during a flight is reversible. Keep the pinned
            # revision, but do no disk or network work until models return.
            while self._alive():
                self.wake.clear()
                try:
                    self._disk()
                    if self._save_one():
                        continue
                    now = time.time()
                    if self._idle():
                        if now >= self.channel.next_check:
                            self._refresh(now)
                        if self.revision and warmed != (self.revision.head.sequence, self.hint):
                            self._warm(self.hint)
                            if warmed is None:
                                self._warm(self.destination)
                            warmed = self.revision.head.sequence, self.hint
                        with self.lock:
                            asset = self.pending.pop(next(iter(self.pending))) if self.pending else None
                        if asset and self._current(now) and self.session.options.auto_buildings:
                            try:
                                self.channel.fetch(asset, self._disk)
                            except channel.Paused:
                                self._request(asset)
                                raise
                            except Exception as exc:
                                log.debug("Optional photo region unavailable (%s)", type(exc).__name__)
                            continue
                except channel.Paused:
                    pass
                self.wake.wait(1.)
        except Exception as exc:
            self.update = "unavailable"
            log.debug("Photo index unavailable (%s)", type(exc).__name__)
        finally:
            self.inventory = None
            with self.lock:
                self.saves.clear()
                self.queued = 0

    def status(self):
        now = time.time()
        rev = self._current(now)
        area, hinted, origin = self._area_status(now)
        db = self.inventory
        return dict(revision=rev.head.sequence if rev else 0, staged=self.staged,
                    area=area, built_in=hinted, map_source=origin, update=self.update,
                    bytes=self.transport.received, reused=db.reused if db else 0,
                    shared=db.shared if db else 0, templates=db.templates if db else 0,
                    decoded=db.decoded if db else 0, inventory_ms=db.elapsed_ms if db else 0.,
                    geometry_ms=self.matched_ms)
