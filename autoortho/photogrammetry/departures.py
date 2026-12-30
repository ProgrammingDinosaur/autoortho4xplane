"""A local check for the actual, parked aircraft. No new traffic or simulator API calls."""
import time

from . import building_pack as pack, building_regions as regions, buildings, protocol as wire
from .geo import Cell, distance

SETTLED = .4  # Seconds without a change among the loaded successors.


class Changed(Exception):
    """A replacement changed during handoff. Its successor needs its own evidence."""


class Visit:
    """One airport selection. Run only on the optional building service thread."""

    def __init__(self, service, number, at):
        self.service = service
        self.s = service.session
        self.number = number
        self.at = at
        self.options = self.s.options
        self.next_phase_check = 0.
        self.epoch = 0
        self.models = {}
        self.tested = set()
        self.bytes = 0
        self.required = {}

    def check(self, *, final=False):
        """Abandon obsolete work promptly. Yield to imagery and the camera pipeline."""
        s = self.s
        while True:
            now = time.monotonic()
            v = s.view
            if (self.service._off() or not v or v.airport != self.number or
                    v.parking in (wire.DEPARTED, wire.REFRESHED) or s.options != self.options):
                raise buildings.Closed
            if final or now >= self.next_phase_check:
                self.next_phase_check = now+.1
                if buildings.phase(s.token, self.service.root) == buildings.OFF:
                    raise buildings.Closed
            if v.flags & 8 and distance(*self.at, v.aircraft_lat, v.aircraft_lon) > 30:
                raise buildings.Closed
            source = s.builder.source
            if self.epoch and (not source or source.epoch != self.epoch or now >= source.expires):
                raise buildings.Closed
            state = s.state
            if (v.parking == wire.PARKED and v.moving and v.flags & 8
                    and not s.guard and now-s.last_view < 1. and s.gate.clear("cpu", "disk")
                    and state and state.epoch == v.epoch):
                if not final:
                    return
                if all(state.displayed(k, a) and k in s.demand.validated for k, a in self.required.items()):
                    if state.revision == v.snapshot:
                        return
                    if now < self.service.hold_until:  # The matching report is on its way.
                        self.service.stop.wait(.02)
                        continue
            if final:
                raise Changed
            self.service.stop.wait(.15)

    def candidates(self, local):
        """Read one immutable SDK state. A visible model must also pass current validation."""
        s = self.s
        state = s.state
        if not state:
            return []
        picks = []
        for key, asset in state.active.items():
            if (key not in s.demand.validated or key in state.pending or key in state.waiting
                    or key & 0x80000000 or (key, asset) in self.tested):
                continue
            cell = Cell.of(key)
            if cell.level < 16:
                continue
            lots = local.by_cell.get(cell.parent(16))
            terrain = s.terrain.get(key & 0xffffffff)
            if lots and terrain:
                picks.append((distance(*self.at, cell.lat, cell.lon), key, asset, cell, terrain, lots))
        # Break ties within each roughly one-cell distance band. Do not
        # displace a nearby model with one across town or skip any vetoes.
        index = getattr(s, "photo_index", None)
        rank = index.ranking() if index and len(picks) > 1 else None
        if rank:
            return sorted(picks, key=lambda p: (int(p[0]//600), rank(p[3].parent(16)), p[0]))
        return sorted(picks, key=lambda p: p[0])

    def collect(self, db, local, attempt):
        """Bound mesh reads and stop once the first group of replacements settles."""
        s = self.s
        started = time.monotonic()
        first = started if attempt else None
        retry_at = started
        checked = None
        deadline = started + (5. if attempt else 45.)
        while True:
            self.check()
            state = s.state
            if not state:
                continue
            self.models = {k: pair for k, pair in self.models.items()
                           if state.displayed(k, pair[0]) and k in s.demand.validated}
            for _, key, asset, cell, terrain, lots in self.candidates(local):
                self.check()
                if len(self.models) >= wire.MAX_REPLACEMENTS or len(self.tested) >= regions.MAX_CELLS:
                    break
                rec = s.store.records.get(asset)
                if not rec or not rec.row or self.bytes+rec.row.geometry+rec.row.texture > regions.MAX_BYTES:
                    continue
                self.tested.add((key, asset))
                self.bytes += rec.row.geometry+rec.row.texture
                started_mesh = time.monotonic()
                matches = regions.displayed(s.store, db, self.epoch, cell, asset, terrain, lots, self.check)
                if index := getattr(s, "photo_index", None):
                    index.matched_ms = round(index.matched_ms + 1000*(time.monotonic()-started_mesh), 1)
                if matches:
                    self.models[key] = asset, matches
                    first = first or time.monotonic()
            # A few isolated roofs are not a group. A detail swap can also
            # retire every match while we are reading the meshes. Keep
            # looking within this visit's budget in both cases.
            self.check()
            state = s.state
            self.models = {k: pair for k, pair in self.models.items() if state and
                           state.displayed(k, pair[0]) and k in s.demand.validated}
            now = time.monotonic()
            done = (now >= deadline or len(self.tested) >= regions.MAX_CELLS
                    or self.bytes >= regions.MAX_BYTES or len(self.models) >= wire.MAX_REPLACEMENTS)
            if (first is not None and (done or now >= max(retry_at, first+(.6 if attempt else 2.)))
                    and sum(len(x) for _, x in self.models.values()) >= 3):
                signature = frozenset((k, a) for k, (a, _) in self.models.items())
                if signature != checked:
                    zones, required = regions.supported_zones(local.rows, self.models, self.at, self.check)
                    if zones and required:
                        return zones, required
                    checked, retry_at = signature, now+2.
            if done:
                return (), {}
            if now-started > 5. and checked is None and not self.models:
                self.service.message = "No verified building matches yet. Originals stay while 3D loads."
            self.service.stop.wait(.3)

    def run(self):
        service, s = self.service, self.s
        lat, lon = self.at
        if not (abs(lat) < 75 and abs(lon) < 179.8 and (lat or lon)):
            service.message = "Unsupported airport location. Original buildings kept."
            return
        index = getattr(s, "photo_index", None)
        cells = regions.departure_cells(self.at, self.options.far_m)
        if index:
            index.location(self.at, cells)
            index.matched_ms = 0.
        service.message = "Waiting for visible 3D scenery at this airport. Original buildings stay for now."
        # No second download stream, and no scanning for a start without any models.
        while True:
            self.check()
            state, source = s.state, s.builder.source
            if (state and state.active and s.builder.airports and source
                    and source.epoch and time.monotonic() < source.expires):
                self.epoch = source.epoch
                break
            service.stop.wait(.3)

        service.message = "Checking original buildings against the 3D models at this airport."
        pack.retarget(service.root, self.at, self.check)
        plan = pack.inspect(service.root, s.builder.mounts)
        db = s.builder.airports
        if not db or not db.current([p for p, _ in plan.airports]):
            raise buildings.Closed
        local = regions.inventory(plan, self.at, cells, self.options.far_m, self.check,
                                  index=index.inventory if index else None, terrain_needed=False)
        if sum(map(len, local.by_cell.values())) < 3:
            service.message = "No supported building group at this start. Originals kept."
            return
        # Detail near the aircraft arrives for several seconds after a start.
        for attempt in range(8):
            zones, self.required = self.collect(db, local, attempt)
            if not zones or not self.required:
                service.hold_until = 0.
                service.message = "No verified overlaps at this start. Original buildings kept."
                return
            # Wait for one clean view after withholding new upload grants.
            # This is bounded even if the optional worker stops. Only a change
            # of evidence can retry, never an accepted scenery reload.
            # A successor that is already in memory still takes its place meanwhile.
            service.hold_until = time.monotonic()+2.
            try:
                view, waiting, since = s.view, None, 0.
                while (now := time.monotonic()) < service.hold_until:
                    self.check()
                    v, state = s.view, s.state
                    if v and v is not view and not v.pending and state:
                        # Without new uploads, a successor that still waits for
                        # its siblings cannot take its place in this time.
                        if state.warming != waiting:
                            waiting, since = dict(state.warming), now
                        if not waiting or now-since >= SETTLED:
                            break
                    service.stop.wait(.035)
                else:
                    raise Changed
                self.check(final=True)
                pack.publish(service.root, s.builder.mounts, plan, zones, lambda: self.check(final=True))
                service.count = len(zones)
                service.at, service.epoch = self.at, self.epoch
                service.published_options = self.options
                service.tiles = {z.tile for z in zones}
                service.footprint = frozenset(cells)
                if service._refresh(self.number, self.at, self.required):
                    return
            except Changed:
                pass
            finally:
                service.hold_until = 0.
            service.message = "Rechecking buildings after a change in 3D detail."
            # Better models were on their way already. They settle now, and the
            # next look has to find the same ones that it then confirms.
            service.hold_until = time.monotonic()+3.
            service.stop.wait(.5)
        service.hold_until = 0.
        service.message = "No stable replacements at this start. Original buildings kept."
