"""Worker-owned cross-flight reuse. No XPLM calls or configuration imports.

The receiver alone walks provider metadata. The lookup thread owns a
read-only connection, the expander consumes immutable proof, and the saver
owns the only writable connection. No catalog operation runs on Session.poll.
"""
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import logging
from pathlib import Path
from queue import Empty, Full as QueueFull, Queue
import shutil
import sqlite3
import threading
import time

import numpy as np

from . import cache_format as fmt, night
from .cache_index import Catalog
from .cache_paths import SetupError, read_file
from .cache_policy import policy_for
from .elevation import SIDE, decode
from .rocktree import Missing, NoPage, Unavailable
from .store import DISK_FLOOR, Full, WorkspaceBusy, _serialize

log = logging.getLogger(__name__)
CAPACITY = 4096
LOOKUP = 64
PENDING_S = .005
META_RESERVE = 512 << 10


@lru_cache(maxsize=4)
def product(conversion, edition):
    """Explicit conversion ABI plus content digests of optional inputs."""
    from . import bc1, scenery
    recipe = dict(schema=1, adapter=1, grid=15, airport=1, alignment=1, clipping=1,
                  conversion=conversion, hillside=hasattr(scenery, "hillside"),
                  native=hasattr(scenery, "_native_obj8"), vertex_format=1,
                  atlas=1, bc1="ispc" if bc1._encoder() else "pillow", lighting=1, edition=edition)
    data = night._data()
    for path in (data/night.INDEX, data/night.LANDMARKS, night.helper_path()):
        try:
            with path.open("rb") as f:
                recipe[path.name] = hashlib.file_digest(f, "sha256").hexdigest()
        except FileNotFoundError:
            recipe[path.name] = None
    recipe["helper"] = night.available()
    return fmt.digest(_serialize(recipe))


def compatible(profile, lift):
    """Apply History.begin's edge order, including its corner precedence."""
    if profile is None or len(lift) != SIDE*SIDE:
        return False
    if profile.prior:
        return lift == profile.prior
    if not profile.edges:
        return True
    fixed = np.full((SIDE, SIDE), np.nan)
    for dest, heights in profile.edges:
        fixed[dest] = heights
    return bool(np.all(np.isnan(fixed) | (fixed == decode(lift))))


def profile_for(history, job, epoch):
    cell = job.pick.cell
    return history.quarter(job, cell) if cell.level > 16 else history.begin(job, cell, epoch)


def eligible(job):
    return (not (job.promotion or job.revisit or job.preview or job.expand or job.interrupted)
            and (job.level <= 16 or job.whole or job.level == 18 and job.max_level == 18)
            and len(job.terrain.heights) == 225 and job.pick.key == job.pick.cell.ident)


def build_identity(job, context, revision, work, policy, recipe, prior=b""):
    from .builder import _height_digest
    cell = job.pick.cell
    if not work or not eligible(job) or job.terrain.place != cell.place:
        return None
    if cell.level > 16 and not prior:
        return None
    return fmt.BuildIdentity(
        policy.provider, policy.dataset, policy.generation, context["epoch"], cell.ident, job.level,
        int(job.whole and job.level >= 18), recipe.hex(), revision, _height_digest(job.terrain).hex(),
        fmt.work_fingerprint(work), len(work), job.texture, job.atlas_room,
        fmt.digest(prior).hex() if cell.level > 16 else "", job.terrain.centre)


@dataclass(slots=True)
class Available:
    """A cheap view. Only verified session hits return a Store key."""
    verified: dict
    probable: frozenset

    def __contains__(self, tag):
        return tag in self.verified or tag in self.probable

    def __getitem__(self, tag):
        return self.verified.get(tag)

    def __bool__(self):
        return bool(self.verified or self.probable)


class _Paused(InterruptedError):
    """The camera or resource gate changed, leaving the saved model usable."""


@dataclass(slots=True)
class Request:
    entry: object
    identity: fmt.BuildIdentity
    outcome: object
    generation: int
    submitted: float


class PersistentCache:
    """A failure disables optional work. It cannot fail the live mesh worker."""

    def __init__(self, builder, parent, budget, policy, *, exclude=(), edition="", audit=None):
        if not policy.enabled or budget <= 0:
            raise ValueError("Disabled persistence")
        self.builder, self.store = builder, builder.store
        self.parent, self.budget, self.policy = Path(parent), budget, policy
        self.exclude = tuple(exclude)+(self.store.root,)
        self.edition, self.audit = edition, audit
        self.product = self.layout = None
        self.stop = threading.Event()
        self.opened = threading.Event()
        self.changed = threading.Event()
        self.ready = threading.Event()
        self.problem = ""
        self.stats = Counter()
        self.disk = self.protected = self.retiring = self.overhead = self.reserved = 0
        self.checked_at = 0
        self.lookup_ms = deque(maxlen=256)
        self.restore_ms = deque(maxlen=256)
        self.generation = 0
        self.denied = False
        self.condition = threading.Condition()
        self.pending = OrderedDict()
        self.known = OrderedDict()
        self.hits = {}  # Known IDs only, never Store records or assets in Session.cache.
        self.snapshot = None
        self.leased = set()
        self.bad = set()
        self.touches = set()
        self.display = OrderedDict()
        self.reading = OrderedDict()
        self.suspect = OrderedDict()
        self.recent = OrderedDict()
        self.paused = set()
        self.need_pages = set()
        self._invalid = OrderedDict()  # Retiring IDs can no longer obtain a read lease.
        self.save = Queue(maxsize=8)
        self.restore = Queue(maxsize=4)
        self.threads = [threading.Thread(target=fn, daemon=True, name=name) for name, fn in (
            ("PhotoSave", self._writer), ("PhotoLookup", self._lookup), ("PhotoRestore", self._reader))]
        for thread in self.threads:
            thread.start()

    def _error(self, exc):
        self.problem = f"Saved 3D unavailable ({type(exc).__name__})"
        log.warning("Saved 3D unavailable (%s)", type(exc).__name__)
        # Exclude an enqueue after the reader or saver has drained its queue.
        with self.condition:
            self.stop.set()
            self.condition.notify_all()
        self.opened.set()
        self.ready.set()
        self._notify()

    def _notify(self):
        self.changed.set()
        self.builder._notify()

    def enabled(self):
        # The network thread can observe refusal before Session collects
        # its result. Do not commit or hand off queued models in that gap.
        return (not self.denied and not self.stop.is_set()
                and not getattr(self.builder.transport, "denied", False)
                and policy_for(self.policy.provider, self.policy.dataset) == self.policy)

    def reset(self, denied=False):
        with self.condition:
            self.generation += 1
            self.denied |= denied
            self.pending.clear()
            self.known.clear()
            self.hits.clear()
            self.snapshot = None
            self.display.clear()
            self.paused.clear()
            self.need_pages.clear()
            self.recent.clear()
            self.condition.notify_all()

    def hint(self, tags):
        """Offer only missing keys. Never wait for a reader or a connection."""
        if not self.enabled():
            return
        with self.condition:
            for tag in tags:
                if tag in self.pending or tag in self.known:
                    continue
                if len(self.pending) >= CAPACITY:
                    break
                self.pending[tag] = time.monotonic()
                self.stats["lookups"] += 1
            if self.pending:
                self.condition.notify_all()

    def probable(self, tag):
        return self.enabled() and tag in self.hits

    def can_overlap(self, tag):
        return (self.probable(tag) and tag not in self.paused and len(self.leased) < 4
                and self.builder.source is not None and not self.restore.full())

    def hold(self, cell, level):
        """Exclude only speculative geometry. A true miss keeps the normal receiver."""
        if not self.enabled():
            return False
        tag = cell.ident, level
        with self.condition:
            if tag in self.hits:
                return True
            if tag in self.pending:
                return time.monotonic()-self.pending[tag] < PENDING_S
            if tag not in self.known:
                self.hint((tag,))
                return tag in self.pending
        return False

    def available(self, existing, *, resident=False):
        if not self.enabled() or not self.hits:
            return existing
        # The scheduler reads membership and may use the value as a Store ID
        # to estimate density. An unvalidated revision never supplies one.
        with self.condition:
            if self.snapshot is None:
                self.snapshot = frozenset(self.hits)
            keys = self.snapshot
            if resident and self.need_pages:
                keys = keys.difference(self.need_pages)
            return Available(existing, keys)

    def _remember(self, tag, candidates):
        self.pending.pop(tag, None)
        self.snapshot = None
        self.need_pages.discard(tag)
        self.known[tag] = True
        self.known.move_to_end(tag)
        candidates = tuple(e for e in candidates if e.id not in self._invalid and e.id not in self.bad)
        if candidates:
            self.hits[tag] = candidates
        else:
            self.hits.pop(tag, None)
        while len(self.known) > CAPACITY:
            old, _ = self.known.popitem(last=False)
            self.hits.pop(old, None)

    def _retire(self, entry):
        """Serialize the last lease check with retirement, never with disk I/O."""
        with self.condition:
            if entry.id in self.leased:
                return False
            self._invalid[entry.id] = True
            if len(self._invalid) > CAPACITY:
                self._invalid.popitem(last=False)
            if entry.tag in self.hits:
                self._remember(entry.tag, self.hits[entry.tag])
            return True

    def _forget(self, tag, reason):
        with self.condition:
            self._remember(tag, ())
            self.stats[reason] += 1
        self._notify()

    def miss(self, job, reason):
        self._forget((job.pick.key, job.level), reason)

    def superseded(self, entry):
        """Withdraw an unpublished result without invalidating a future return."""
        with self.condition:
            if self.display.get(entry.asset) == (entry.id, True):
                self.display.pop(entry.asset)
            self.stats["superseded"] += 1
        self._notify()

    def _lookup(self):
        self.opened.wait()
        if self.stop.is_set():
            return
        try:
            with Catalog(self.parent, exclude=self.exclude) as index:
                self.ready.set()
                while not self.stop.is_set():
                    with self.condition:
                        self.condition.wait_for(lambda: self.pending or self.stop.is_set(), .25)
                        if not self.pending:
                            continue
                        generation = self.generation
                        tags = []
                        for tag in self.pending:
                            tags.append(tag)
                            if len(tags) == LOOKUP:
                                break
                    start = time.monotonic()
                    with index.transaction():
                        answers = index.lookup(self.policy, tags, product=self.product)
                    self.lookup_ms.append((time.monotonic()-start)*1000)
                    with self.condition:
                        if generation != self.generation:
                            continue
                        for tag, rows in answers.items():
                            if tag in self.pending:
                                self._remember(tag, rows)
                                self.stats["candidates" if rows else "absent"] += 1
                        self.condition.notify_all()
                    self._notify()
        except Exception as exc:
            self._error(exc)

    def _candidates(self, tag):
        self.hint((tag,))
        with self.condition:
            # Lookup runs during terrain probing. Never stall the sole receiver
            # if SQLite is slow. The ordinary path owns an unresolved miss.
            if tag in self.pending:
                self.stats["late"] += 1
            return self.hits.get(tag, ())

    def attempt(self, job, outcome, context, revision):
        """Receiver only. Validate current metadata, dispatch expansion, then leave."""
        if not self.enabled() or not eligible(job) or job.side:
            return False
        tag = job.pick.key, job.level
        choices = self._candidates(tag)
        if not choices:
            return False
        builder = self.builder
        network = (not job.local and builder.gate.clear("network")
                   and (not builder.transport or builder.transport.until <= time.monotonic()))
        if not network and builder.source is None:
            return False
        builder._open_source()
        source = builder.source
        try:
            # Resident metadata permits a hit even during a network-only hold.
            # Never renew an expired root when the gate forbids a new request.
            if network:
                source.current_epoch()
            if source.clock() >= source.expires:
                return False
            epoch = source.epoch
            if not any(e.epoch == epoch for e in choices):
                self._forget(tag, "stale")
                return False
            work = source.plan(job.pick.cell, job.level, required_epoch=epoch, resident=not network)
        except NoPage:
            # A network veto or a between-wave job cannot open another page.
            # Keep this hint usable for a later ordinary receiver pass.
            with self.condition:
                self.need_pages.add(tag)
            return False
        except Missing:
            self._forget(tag, "metadata_missing")
            # Match Source.pieces' single root refresh after a 404. Do not
            # spend a second attempt when the transport already refreshed.
            if not network or source.clock()-source.refreshed < 60:
                raise
            source.refreshed = source.clock()
            source.expires = 0
            return False
        except (Unavailable, ValueError):
            self._forget(tag, "metadata_invalid")
            raise
        context = dict(context, epoch=epoch)
        prior = builder.alignment.quarter(job, job.pick.cell) if job.pick.cell.level > 16 else None
        identity = build_identity(job, context, revision, work, self.policy, self.product,
                                  prior.prior if prior else b"")
        if not identity:
            return False
        now = int(time.time())
        entry = next((e for e in choices if e.current(now) and e.recipe == identity.recipe), None)
        if not entry:
            self._forget(tag, "mismatch")
            return False
        with self.condition:
            if (not self.enabled() or entry.id in self.bad or entry.id in self._invalid
                    or entry.id in self.leased or len(self.leased) >= 4):
                return False
            self.leased.add(entry.id)
            self.stats["attempted"] += 1
            job.restoring = True
            self.restore.put_nowait(Request(entry, identity, outcome, self.generation, time.monotonic()))
        builder._notify()
        return True

    def identity(self, job, context, revision):
        """Capture the successful source work before another job can replace it."""
        if not self.enabled() or not self.product or not eligible(job):
            return None
        source = self.builder.source
        completed = getattr(source, "completed_work", None)
        if not completed or completed[:3] != (job.pick.cell, job.level, context.get("epoch")):
            return None
        profile = (self.builder.alignment.quarter(job, job.pick.cell)
                   if job.pick.cell.level > 16 else None)
        return build_identity(job, context, revision, completed[3], self.policy, self.product,
                              profile.prior if profile else b"")

    def _reader(self):
        while not self.stop.is_set() or not self.restore.empty():
            try:
                request = self.restore.get(timeout=.1)
            except Empty:
                continue
            entry, outcome = request.entry, request.outcome
            job = outcome.job
            start = time.monotonic()
            source = self.builder.source
            outcome.cache_queue_s = start-request.submitted

            def check():
                if (not self.enabled() or request.generation != self.generation or job.cancel.is_set()
                        or self.builder.shutdown.is_set() or not self.store.reconciled
                        or not self.builder.gate.clear("cpu", "disk")):
                    raise _Paused("Saved model no longer requested")
                if (source.epoch != entry.epoch or source.clock() >= source.expires
                        or not entry.current(int(time.time()))):
                    raise InterruptedError("Saved model no longer eligible")

            try:
                check()
                with read_file(self.layout.path(entry.id)) as stream:
                    meta, descriptors = fmt.open_entry(stream, entry, request.identity)
                    outcome.cache_open_s = time.monotonic()-start
                    lift = bytes.fromhex(meta.info["inputs"]["ground_dm"])
                    if not compatible(profile_for(self.builder.alignment, job, entry.epoch), lift):
                        self.stats["fit"] += 1
                        raise InterruptedError("Ground fit changed")
                    check()
                    contents = fmt.members(stream, meta, descriptors, check)
                    outcome.row, direct = self.store.restore(meta, contents, check)
                    outcome.cache_write_s = time.monotonic()-start-outcome.cache_open_s
                check()
                outcome.reused = True
                outcome.cache_entry = entry
                outcome.origin = "workspace" if direct else "persistent"
                self.stats[outcome.origin] += 1
                self.stats["restored_bytes"] += entry.expanded
                self.stats["read_bytes"] += entry.expanded if direct else entry.stored
                self.restore_ms.append((time.monotonic()-start)*1000)
            except Exception as exc:
                if outcome.row:
                    self.store.release(outcome.row.asset)
                    outcome.row = None
                if isinstance(exc, (ValueError, TypeError, KeyError, FileNotFoundError, SetupError)):
                    with self.condition:
                        self.bad.add(entry.id)
                    reason = "corrupt"
                elif isinstance(exc, (InterruptedError, Full)):
                    reason = "deferred"
                else:
                    reason = "read_failed"
                    log.warning("Saved model unavailable (%s)", type(exc).__name__)
                # Neither a cancelled pan nor a concurrent workspace rename
                # invalidates the saved bytes. Re-rank after the lease drops.
                # A changed fit or a damaged model still needs a cold build.
                with self.condition:
                    if request.generation == self.generation and not isinstance(exc, (_Paused, WorkspaceBusy)):
                        self._remember(entry.tag, ())
                    self.stats[reason] += 1
                outcome.error = "PersistentMiss"
            finally:
                with self.condition:
                    self.leased.discard(entry.id)
                outcome.duration = time.monotonic()-job.created
                outcome.local_s = time.monotonic()-start
                self.builder.results.put_nowait(outcome)
                self.restore.task_done()
                self._notify()

    def valid(self, entry):
        source = self.builder.source
        return (self.enabled() and entry.current(int(time.time())) and source is not None
                and source.epoch == entry.epoch and source.clock() < source.expires)

    def damaged(self, asset):
        """Only an independent workspace verification may disqualify a load failure."""
        with self.condition:
            entry = self.suspect.pop(asset, None)
            if entry:
                self.bad.add(entry.id)
                self._forget(entry.tag, "damaged")
                self.display.pop(asset, None)

    def accept(self, outcome):
        """Session thread. Validate again before touching the fitted set or active cache."""
        entry, job = outcome.cache_entry, outcome.job
        if not self.valid(entry):
            return False
        rec = self.store.records[entry.asset]
        history, cell = self.builder.alignment, job.pick.cell
        if not history.adopt(job, cell, entry.epoch, rec.lift, compatible):
            self._forget(entry.tag, "fit")
            return False
        self.suspect[entry.asset] = entry
        if len(self.suspect) > CAPACITY:
            self.suspect.popitem(last=False)
        self._track(entry.asset, entry.id, restored=True)
        return True

    def _track(self, asset, ident, restored=False):
        with self.condition:
            if asset in self.recent:
                self.recent.pop(asset, None)
                self.touches.add(ident)
                self.stats["displayed"] += 1
                if restored:
                    self.stats["displayed_hits"] += 1
                return
            self.display[asset] = (ident, restored)
            self.display.move_to_end(asset)
            while len(self.display) > CAPACITY:
                self.display.popitem(last=False)

    def shown(self, asset):
        # Called only on a normal-altitude active snapshot, never for a hidden sibling.
        if asset not in self.display and asset not in self.reading:
            return
        with self.condition:
            tracked = self.display.pop(asset, None)
            if tracked:
                ident, restored = tracked
                self.touches.add(ident)
                self.stats["displayed"] += 1
                if restored:
                    self.stats["displayed_hits"] += 1
            elif asset in self.reading:
                self.recent[asset] = True

    def offer(self, outcome):
        receipt = outcome.receipt
        if outcome.reused:
            if outcome.origin == "session":
                self.stats["session"] += 1
            return
        if not receipt or not self.enabled() or outcome.job.cancel.is_set():
            self.stats["ineligible"] += 1
            return
        asset = outcome.row.asset
        rec = self.store.borrow(asset)
        if not rec:
            self.stats["unavailable"] += 1
            return
        with self.condition:
            if not self.enabled() or asset in self.reading:
                self.store.give_back(asset)
                return
            self.reading[asset] = True
            try:
                self.save.put_nowait((asset, receipt, rec, self.generation))
            except QueueFull:
                self._release_save(asset)
                self.stats["dropped"] += 1

    def _release_save(self, asset):
        with self.condition:
            self.reading.pop(asset, None)
            self.recent.pop(asset, None)
        self.store.give_back(asset)

    def _duplicate(self, index, old, identity, check):
        """Verify the existing member bytes off the demand path before deduplication."""
        try:
            with read_file(index.layout.path(old.id)) as stream:
                meta, descriptors = fmt.open_entry(stream, old, identity)
                for _, chunks in fmt.members(stream, meta, descriptors, check):
                    for _ in chunks:
                        pass
            return True
        except (FileNotFoundError, SetupError, ValueError, TypeError, KeyError):
            with self.condition:
                self.bad.add(old.id)
            self._maintain(index)
            return False

    def _commit(self, index, asset, receipt, record, generation):
        def check():
            if (generation != self.generation or not self.enabled() or self.builder.shutdown.is_set()
                    or self.store.cancel_save.is_set()
                    or not self.builder.gate.clear("cpu", "disk") or not self.store.reconciled):
                raise InterruptedError("Optional save interrupted")

        self.store.cancel_save.clear()
        check()
        folder = self.store.folder(asset)
        meta = fmt.from_folder(folder, receipt, record)
        now = int(time.time())
        candidates = index.lookup(self.policy, [meta.entry.tag], now, self.product)[meta.entry.tag]
        for old in candidates:
            if (old.recipe == meta.entry.recipe and old.manifest == meta.entry.manifest
                    and self._duplicate(index, old, receipt.identity, check)):
                self._track(asset, old.id)
                self.stats["duplicate"] += 1
                return
        reserve = (meta.reserve+4095) & ~4095
        # Leave headroom for the next WAL transaction before making a file.
        need = reserve + META_RESERVE
        totals = index.totals()
        if totals.overhead + totals.protected + totals.reserved + need > self.budget:
            self.stats["quota"] += 1
            return
        if totals.disk + totals.reserved + need > self.budget:
            with self.condition:
                readers = set(self.leased)
            index.trim(self.budget, need, leased=readers, policy=self.policy, product=self.product)
            totals = index.totals()
            if totals.disk + totals.reserved + need > self.budget:
                self.stats["quota"] += 1
                return
        shared = self.layout.root.stat().st_dev == self.store.root.stat().st_dev
        free = shutil.disk_usage(self.layout.root).free
        with self.store._lock:
            if free < DISK_FLOOR+need+(self.store.reserved if shared else 0):
                self.stats["quota"] += 1
                return
            if shared:
                self.store.cache_reserved += need
        try:
            check()
            path = index.start(meta.entry.id, reserve)
            try:
                entry = fmt.pack(folder, meta, path, check)
                check()
                if shutil.disk_usage(self.layout.root).free < DISK_FLOOR:
                    raise InterruptedError("Low disk space")
                entry = index.publish(entry, check=check)
            except BaseException:
                index.abandon(meta.entry.id)
                raise
            with self.condition:
                self._invalid.pop(entry.id, None)
                self._remember(entry.tag, (entry,))
            self._track(asset, entry.id)
            self.stats["saved"] += 1
            self.stats["saved_bytes"] += entry.allocated
            self.stats["original_bytes"] += entry.expanded
        finally:
            if shared:
                with self.store._lock:
                    self.store.cache_reserved -= need

    def _maintain(self, index, final=False):
        with self.condition:
            readers = set(self.leased)
            bad = self.bad - readers
            touches, self.touches = self.touches, set()
        for ident in bad:
            if index.quarantine(ident):
                with self.condition:
                    self.bad.discard(ident)
        if touches:
            index.touch(touches, int(time.time()))
        if (not final and self.enabled() and self.store.reconciled
                and self.builder.gate.clear("disk")):
            index.trim(self.budget, leased=readers, policy=self.policy, product=self.product)
        totals = index.totals()
        self.disk, self.protected = totals.disk, totals.protected
        self.overhead, self.retiring, self.reserved = totals.overhead, totals.retiring, totals.reserved
        self.checked_at = int(time.time())

    def _writer(self):
        from .builder import CONVERSION_VERSION
        try:
            if shutil.disk_usage(self.parent).free < DISK_FLOOR + META_RESERVE:
                raise Full("Low free space on the saved 3D drive")
            self.product = product(CONVERSION_VERSION, self.edition)
            with Catalog(self.parent, write=True, create=True, exclude=self.exclude) as index:
                self.layout = index.layout
                index.can_retire = self._retire
                recovery = True
                self._maintain(index, final=True)
                self.opened.set()
                last = time.monotonic()
                while not self.stop.is_set():
                    if recovery and self.store.reconciled and self.builder.gate.clear("disk"):
                        index.recover()
                        recovery = False
                        self._maintain(index)
                    if (time.monotonic()-last > 10 or self.bad or len(self.touches) >= 128):
                        self._maintain(index)
                        last = time.monotonic()
                    try:
                        item = self.save.get(timeout=.1)
                    except Empty:
                        continue
                    try:
                        if self.bad:
                            self._maintain(index)
                        self._commit(index, *item)
                    except (InterruptedError, Full):
                        self.stats["dropped"] += 1
                    except (OSError, SetupError, ValueError, sqlite3.Error, fmt.zstd.ZstdError) as exc:
                        self.stats["save_failed"] += 1
                        log.warning("Skipping optional 3D save (%s)", type(exc).__name__)
                    finally:
                        self._release_save(item[0])
                        self.save.task_done()
                self._maintain(index, final=True)
        except Exception as exc:
            self._error(exc)
        finally:
            while True:
                try:
                    self._release_save(self.save.get_nowait()[0])
                    self.save.task_done()
                except Empty:
                    break

    def status(self):
        def p95(data):
            values = sorted(data)
            return round(values[max(0, (len(values)*95+99)//100-1)], 2) if values else 0.
        return dict(self.stats, disk=self.disk, protected=self.protected, limit=self.budget,
                    overhead=self.overhead, retiring=self.retiring, reserved=self.reserved, checked=self.checked_at,
                    lookup_p95=p95(self.lookup_ms), restore_p95=p95(self.restore_ms), problem=self.problem)

    def close(self):
        with self.condition:
            self.stop.set()
            self.condition.notify_all()
        deadline = time.monotonic()+1.
        for thread in self.threads:
            thread.join(max(0., deadline-time.monotonic()))
        return not any(t.is_alive() for t in self.threads)
