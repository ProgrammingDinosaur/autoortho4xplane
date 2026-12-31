"""Run the actual receiver, converter, saved-model lanes and workspace with generated packets."""
from contextlib import contextmanager
from copy import copy
import gzip
import time
from types import SimpleNamespace

import pytest
import shapely

from autoortho.photogrammetry import builder as builds, cache_index as ci, persistent
from autoortho.photogrammetry.cache_policy import LAB
from autoortho.photogrammetry.geo import Cell, below
from autoortho.photogrammetry.planner import Pick
from autoortho.photogrammetry.protocol import State
from autoortho.photogrammetry.rocktree import Source
from autoortho.photogrammetry.scenery import Terrain
from autoortho.photogrammetry.store import Store
from tools.photogrammetry.simulator.packets import City


POINT = (19.42, -99.12)
BASE = Cell.at(*POINT)
HEIGHTS = (2200.,)*225


class Gate:
    network = True
    disk = True
    cpu = True

    def clear(self, *resources, **kwargs):
        return all(getattr(self, name) for name in resources)

    def check(self, cancel, *resources, **kwargs):
        assert not cancel.is_set() and self.clear(*resources)

    @staticmethod
    def cancel(event):
        event.set()


def job(lod=16, cell=BASE, *, terrain=None, texture=None):
    texture = texture or (512 if lod <= 16 else 1024)
    pick = Pick(cell, cell.ident, lod, texture, 30., 0., 60.)
    return builds.Job(1, pick, lod, texture, terrain or Terrain(HEIGHTS, place=cell.place),
                      max_level=22, whole=True)


@contextmanager
def engine(tmp, name, monkeypatch, *, budget=64 << 20, nodes=False, edition="loopback", mask=None):
    root = tmp/name
    root.mkdir(exist_ok=True)
    store = Store(root, 240 << 20, free_space=0)
    store.reconcile(State(0, 1, 1, {}, {}, {}))
    worker = builds.Builder(root, [], store, Gate())
    worker._airports = lambda epoch: SimpleNamespace(mask=lambda cell: mask)
    city = City(POINT, HEIGHTS[0], 0, blocks=False)
    city.deny_nodes = not nodes
    calls = []

    def serve(path):
        assert worker.gate.network
        calls.append(path)
        status, body = city.respond(path)
        assert status == 200, path
        return body if path.startswith("NodeData/") else gzip.decompress(body)

    monkeypatch.setattr(builds, "Transport", lambda *_a, **_kw: pytest.fail("real network"))
    cache = persistent.PersistentCache(worker, tmp, budget, LAB, edition=edition)
    worker.persistent = cache
    worker.source = Source(serve)
    worker.source.persistent = cache
    try:
        assert cache.ready.wait(3) and not cache.problem, cache.problem
        yield worker, cache, city, calls
    finally:
        assert cache.close()
        worker.close()
        store.close()


def dispatch(worker, request):
    cache = worker.persistent
    tag = request.pick.key, request.level
    cache.hint([tag])
    with cache.condition:
        assert cache.condition.wait_for(lambda: tag in cache.known or cache.problem, 2)
    assert not cache.problem
    worker.current = request
    outcome = builds.Outcome(request)
    if worker._build(request, outcome):
        assert request.restoring
        assert worker.results.get(timeout=3) is outcome
    return outcome


def commit(worker, item):
    cache = worker.persistent
    assert item.receipt and item.row and not item.reused
    old = cache.stats["saved"]
    cache.offer(item)
    worker.store.release(item.row.asset)
    with cache.save.all_tasks_done:
        assert cache.save.all_tasks_done.wait_for(lambda: not cache.save.unfinished_tasks, 3)
    assert not cache.problem
    assert cache.stats["saved"] == old + 1, cache.status()
    assert not worker.store.readers


@pytest.mark.parametrize("level", (16, 18))
def test_restart_recovers_final_files_without_node_or_converter(tmp_path, monkeypatch, level):
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        item = dispatch(worker, job(level))
        commit(worker, item)
        assert city.nodes
        data = {p.name: p.read_bytes() for p in worker.store.folder(item.row.asset).iterdir()}
    with engine(tmp_path, "fresh", monkeypatch) as (worker, cache, city, calls):
        monkeypatch.setattr(builds, "convert", lambda *_a, **_kw: pytest.fail("warm conversion"))
        hit = dispatch(worker, job(level))
        assert hit.origin == "persistent" and hit.reused and cache.accept(hit)
        assert hit.row.pack() == item.row.pack()
        assert data == {p.name: p.read_bytes() for p in worker.store.folder(hit.row.asset).iterdir()}
        assert city.nodes == 0 and calls[0] == "PlanetoidMetadata"
        assert not worker.store.readers and not worker.store.reserved
        cache.shown(hit.row.asset)
        cache.shown(hit.row.asset)
        assert cache.stats["displayed"] == 1
        worker.store.release(hit.row.asset)
        calls.clear()
        worker.gate.network = False
        again = dispatch(worker, job(level))
        assert again.origin == "workspace" and not calls
    with ci.Catalog(tmp_path) as catalog:
        assert catalog.get(hit.cache_entry.id).last_used > 0


def test_splitting_needs_the_exact_parent_fit(tmp_path, monkeypatch):
    child = Cell.of(below(BASE.ident)[1])
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        parent = dispatch(worker, job(18))
        commit(worker, parent)
        sub = dispatch(worker, job(child.sharpest, child))
        commit(worker, sub)
    with engine(tmp_path, "again", monkeypatch) as (worker, cache, city, calls):
        with pytest.raises(builds.Deferred):
            dispatch(worker, job(child.sharpest, child))
        assert not calls
        assert cache.accept(dispatch(worker, job(18)))
        hit = dispatch(worker, job(child.sharpest, child))
        assert hit.row == sub.row and cache.accept(hit) and not city.nodes
        assert worker.store.records[hit.row.asset].lift == worker.store.records[parent.row.asset].lift


@pytest.mark.parametrize("change", ("height", "water", "airport", "epoch", "texture", "edition", "work"))
def test_changed_input_falls_back_before_publication(tmp_path, monkeypatch, change):
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        commit(worker, dispatch(worker, job(18)))
    mask = shapely.box(0, 0, 1, 1) if change == "airport" else None
    edition = "second" if change == "edition" else "loopback"
    with engine(tmp_path, "other", monkeypatch, mask=mask, edition=edition) as (worker, cache, city, calls):
        request = job(18)
        if change == "height":
            request.terrain = Terrain((2200.001,)+HEIGHTS[1:])
        if change == "water":
            request.terrain = Terrain(HEIGHTS, 1)
        if change == "texture":
            request.texture = 2048
        if change == "epoch":
            worker.source.epoch, worker.source.expires = 2, time.monotonic()+900
        if change == "work":
            plan = worker.source.plan
            worker.source.plan = lambda *a, **kw: list(reversed(plan(*a, **kw)))
        request.cache_only = request.persistent_hint = True
        outcome = dispatch(worker, request)
        assert outcome.error == "PersistentMiss" and not outcome.row and not city.nodes
        assert not worker.store.queued and not cache.leased and not worker.store.records


def test_corrupt_model_releases_hold_and_allows_one_cold_repair(tmp_path, monkeypatch):
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        commit(worker, dispatch(worker, job()))
        entry = cache.hits[BASE.ident, 16][0]
        with cache.layout.path(entry.id).open("r+b") as f:
            f.write(b"bad!")
    with engine(tmp_path, "repeat", monkeypatch, nodes=True) as (worker, cache, city, calls):
        failed = dispatch(worker, job())
        assert failed.error == "PersistentMiss" and not city.nodes
        assert not cache.hold(BASE, 16)
        assert not worker.store.queued and not worker.store.reserved and not cache.leased
        built = dispatch(worker, job())
        assert built.row and city.nodes and not built.reused
        commit(worker, built)


@pytest.mark.parametrize("reason", ("camera", "pressure", "scenery", "reset", "transport"))
def test_late_refusal_and_camera_cancel_reject_staged_work(tmp_path, monkeypatch, reason):
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        commit(worker, dispatch(worker, job()))
    with engine(tmp_path, "repeat", monkeypatch) as (worker, cache, city, calls):
        request = job()
        worker.gate.network = False
        request.cache_only = request.persistent_hint = True
        assert dispatch(worker, request).error == "PersistentMiss" and not calls
        cache.reset()
        worker.gate.network = True
        original = worker.store.restore

        def supersede(*args, **kwargs):
            row, direct = original(*args, **kwargs)
            if reason == "camera":
                request.cancel.set()
            elif reason == "pressure":
                worker.gate.disk = False
            elif reason == "scenery":
                cache.reset()
            elif reason == "transport":
                # The transport marks a refusal before the session handles it.
                worker.transport = SimpleNamespace(denied=True)
            else:
                cache.reset(denied=True)
            return row, direct

        monkeypatch.setattr(worker.store, "restore", supersede)
        result = dispatch(worker, request)
        assert result.error == "PersistentMiss" and not result.row and not city.nodes
        assert not cache.leased and not worker.store.queued and not worker.store.reserved
        assert cache.enabled() == (reason in ("camera", "pressure", "scenery"))
        if cache.enabled():
            tag = request.pick.key, request.level
            if reason == "scenery":
                assert tag not in cache.known
            else:
                assert cache.probable(tag)
            worker.gate.disk = True
            monkeypatch.setattr(worker.store, "restore", original)
            result = dispatch(worker, job())
            assert result.origin == "workspace" and cache.accept(result)
            assert not city.nodes and not cache.leased
            worker.store.release(result.row.asset)
        worker.transport = None


def test_pressure_and_no_space_release_optional_borrow(tmp_path, monkeypatch):
    with engine(tmp_path, "cold", monkeypatch, nodes=True, budget=1000) as (worker, cache, city, calls):
        item = dispatch(worker, job())
        assert item.receipt
        for disk, reason in ((False, "dropped"), (True, "quota")):
            worker.gate.disk = disk
            cache.offer(item)
            with cache.save.all_tasks_done:
                assert cache.save.all_tasks_done.wait_for(lambda: not cache.save.unfinished_tasks, 2)
            assert cache.stats[reason] and not worker.store.readers and not worker.store.cache_reserved
        assert not ci.inspect(tmp_path)[0].live


def test_transient_lighting_failure_never_becomes_a_saved_day_model(tmp_path, monkeypatch):
    failed = []

    def transient(*args, failures, **kwargs):
        failures.append("render")
        failed.append(True)
        return b""

    monkeypatch.setattr(persistent.night, "available", lambda: True)
    monkeypatch.setattr(persistent.night, "bake", transient)
    with engine(tmp_path, "cold", monkeypatch, nodes=True) as (worker, cache, city, calls):
        item = dispatch(worker, job())
        assert failed and item.row and item.identity and not item.receipt
        cache.offer(item)
        worker.store.release(item.row.asset)
        assert not cache.save.unfinished_tasks and not worker.store.readers
    assert not ci.inspect(tmp_path)[0].live


def test_expired_root_on_a_network_hold_cannot_prove_a_hit(tmp_path, monkeypatch):
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        commit(worker, dispatch(worker, job()))
    with engine(tmp_path, "repeat", monkeypatch) as (worker, cache, city, calls):
        worker.source.current_epoch()
        worker.source.expires = worker.source.clock()
        calls.clear()
        worker.gate.network = False
        req = job()
        req.cache_only = req.persistent_hint = True
        result = dispatch(worker, req)
        assert result.error == "PersistentMiss" and not result.row
        assert not worker.store.records and not calls and not cache.leased


def test_metadata_handoff_waits_out_a_network_hold_without_losing_the_hint(tmp_path, monkeypatch):
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        commit(worker, dispatch(worker, job(18)))
    with engine(tmp_path, "repeat", monkeypatch) as (worker, cache, city, calls):
        worker.source.current_epoch()
        calls.clear()
        worker.gate.network = False
        local = job(18)
        local.persistent_hint = local.local = local.cache_only = True
        assert dispatch(worker, local).error == "PersistentMiss"
        tag = BASE.ident, 18
        assert not calls and tag in cache.need_pages
        assert tag in cache.available({}) and tag not in cache.available({}, resident=True)
        assert cache.hold(BASE, 18) and not worker.store.readers
        worker.gate.network = True
        hit = dispatch(worker, job(18))
        assert hit.reused and cache.accept(hit) and not city.nodes
        assert calls and all(path.startswith("BulkMetadata/") for path in calls)


def test_missing_metadata_refreshes_once_then_builds_normally(tmp_path, monkeypatch):
    from autoortho.photogrammetry.rocktree import Missing

    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        commit(worker, dispatch(worker, job()))
    with engine(tmp_path, "repeat", monkeypatch, nodes=True) as (worker, cache, city, calls):
        serve = worker.source.get
        failed = []

        def transient(path):
            if not failed and path.startswith("BulkMetadata/"):
                failed.append(path)
                raise Missing("old metadata")
            return serve(path)

        worker.source.get = transient
        repaired = dispatch(worker, job())
        assert repaired.row and not repaired.reused and city.nodes
        assert failed and calls.count("PlanetoidMetadata") == 2
        assert cache.stats["metadata_missing"] == 1 and not cache.hold(BASE, 16)


def test_current_source_and_edges_are_rechecked_after_expansion(tmp_path, monkeypatch):
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        commit(worker, dispatch(worker, job()))
    with engine(tmp_path, "repeat", monkeypatch) as (worker, cache, city, calls):
        hit = dispatch(worker, job())
        original = worker.source.epoch
        worker.source.epoch += 1
        assert not cache.accept(hit)
        worker.source.epoch = original
        # An intervening neighbour or conversion can establish an incompatible
        # constraint while the reader is doing file I/O.
        field = worker.store.records[hit.row.asset].lift
        changed = bytes([field[0] ^ 1]) + field[1:]
        worker.alignment.remember(hit.job, BASE, original, changed)
        assert not cache.accept(hit)
        assert cache.stats["fit"] and not cache.hold(BASE, 16)
        worker.store.release(hit.row.asset)
        assert not worker.store.pins() and not city.nodes


def test_optional_writer_does_not_block_display_or_keep_duplicate_allocations(tmp_path, monkeypatch):
    import threading
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        item = dispatch(worker, job())
        release, busy = threading.Event(), threading.Event()
        pack = persistent.fmt.pack

        def slow(*args):
            busy.set()
            assert release.wait(3)
            return pack(*args)

        monkeypatch.setattr(persistent.fmt, "pack", slow)
        asset = item.row.asset
        cache.offer(item)
        try:
            assert busy.wait(2)
            worker.store.release(asset)
            cache.shown(asset)
            cache.offer(item)
            worker.store.trim(all_unused=True)
            assert worker.store.readers[asset] == 1 and asset in worker.store.records
        finally:
            release.set()
        cache.save.join()
        assert cache.stats["saved"] == cache.stats["displayed"] == 1
        cache.offer(item)
        cache.save.join()
        assert cache.stats["duplicate"] == 1 and not worker.store.pins()
        assert ci.preview(tmp_path).count == 1


def test_complete_merged_and_split_levels_across_new_sessions(tmp_path, monkeypatch):
    """Metadata lookup, real conversion and restart for every supported footprint."""
    # Generated high-detail building packets include the additional bulk page
    # for the L21 and L22 work. Disable optional night rendering in this test
    # so it has the same purpose on platforms without the native helper.
    monkeypatch.setattr(persistent.night, "available", lambda: False)
    jobs = [(level, BASE.parent(level)) for level in (14, 15, 16)]
    jobs.append((18, BASE))
    cell = BASE
    for index in (1, 3, 2, 0):
        cell = Cell.of(below(cell.ident)[index])
        jobs.extend(((cell.base, cell), (cell.sharpest, cell)))
    saved = {}
    with engine(tmp_path, "dense", monkeypatch, nodes=True) as (worker, cache, city, calls):
        city.blocks = city.closeup = True
        for level, cell in jobs:
            item = dispatch(worker, job(level, cell))
            commit(worker, item)
            saved[cell, level] = item.row
        assert city.nodes and ci.preview(tmp_path).count == len(jobs)
    with engine(tmp_path, "return", monkeypatch) as (worker, cache, city, calls):
        city.blocks = city.closeup = True
        monkeypatch.setattr(builds, "convert", lambda *_a, **_kw: pytest.fail("unneeded conversion"))
        for level, cell in jobs:
            item = dispatch(worker, job(level, cell))
            assert item.origin == "persistent" and cache.accept(item)
            assert item.row == saved[cell, level]
            worker.store.release(item.row.asset)
            cache.shown(item.row.asset)
        assert cache.stats["displayed_hits"] == len(jobs)
        assert not city.nodes and not worker.store.pins()


@pytest.mark.parametrize("change", ["drop_level", "drop_atlas", "view", "denial", "expired", "no_room"])
def test_delayed_catalog_cannot_upgrade_after_demand_changes(tmp_path, monkeypatch, change):
    """Both levels were valid on arrival. A later grant still has to recheck them."""
    from dataclasses import replace
    from autoortho.photogrammetry.session import Session

    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, *_):
        commit(worker, dispatch(worker, job(16)))
        commit(worker, dispatch(worker, job(18)))
    with engine(tmp_path, "repeat", monkeypatch) as (worker, cache, city, calls):
        first = dispatch(worker, job(16))
        assert cache.accept(first)
        prior = first.row
        worker.store.offer(1, [prior])
        worker.store.release(prior.asset)
        item = dispatch(worker, job(18))
        assert cache.accept(item)
        key, pick, record = item.row.key, item.job.pick, item.cache_entry
        s = object.__new__(Session)
        s.store, s.persistent = worker.store, cache
        s.generation, s.options = item.job.epoch, SimpleNamespace(max_level=22)
        s.denied, s.stopping = "", False
        s.demand = SimpleNamespace(picks={key: pick}, no_room=set(), ready={key: item.row},
                                   validated={key}, fitted={key})
        s.cache = {(key, 16): prior.asset, (key, 18): item.row.asset}
        s.await_publish = {key: item.row.asset}
        s.restored = {key: (item.job, record, prior)}
        s._review_restored()
        assert key in s.await_publish and worker.store.pins() == {prior.asset, item.row.asset}
        if change == "drop_level":
            s.demand.picks[key] = replace(pick, level=16)
        elif change == "drop_atlas":
            s.demand.picks[key] = replace(pick, texture=512)
        elif change == "view":
            s.demand.picks.clear()
        elif change == "denial":
            s.denied = "HTTP 403"
            cache.reset(denied=True)
        elif change == "expired":
            worker.source.expires = 0.
        else:
            s.demand.no_room.add((key, 18))
        s._review_restored()
        assert s.demand.ready[key] == prior and not s.restored and not s.await_publish
        assert (key, 18) not in s.cache and key not in s.demand.fitted
        assert worker.store.pins() == {prior.asset} and not city.nodes
        assert item.row.asset not in cache.display
        if change not in ("denial", "expired"):
            # A second pan back to the original demand still has a fast path.
            assert cache.probable(record.tag)
            returned = dispatch(worker, job(18))
            assert returned.origin == "workspace" and cache.accept(returned)
            assert returned.row.asset == item.row.asset and not city.nodes
            worker.store.release(returned.row.asset)


@pytest.mark.parametrize("first", ["trim", "restore"])
def test_restart_and_workspace_cleanup_keep_one_valid_candidate(tmp_path, monkeypatch, first):
    """Race the real expander with removal on both sides of the publication lock."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from autoortho.photogrammetry import store as storage

    with engine(tmp_path, "same", monkeypatch, nodes=True) as (worker, cache, city, calls):
        built = dispatch(worker, job(18))
        commit(worker, built)
    with engine(tmp_path, "same", monkeypatch) as (worker, cache, city, calls):
        store = worker.store
        asset = built.row.asset
        assert asset in store.retired
        if first == "trim":
            started, finish = Event(), Event()
            remove = storage._remove

            def blocked(folder):
                started.set()
                assert finish.wait(5)
                return remove(folder)

            monkeypatch.setattr(storage, "_remove", blocked)
            with ThreadPoolExecutor(max_workers=1) as pool:
                task = pool.submit(store.trim)
                try:
                    assert started.wait(2) and asset in store.removing
                    deferred = dispatch(worker, job(18))
                    assert deferred.error == "PersistentMiss" and not deferred.row
                    assert not cache.leased and cache.probable((BASE.ident, 18))
                finally:
                    finish.set()
                task.result(timeout=2)
            assert asset not in store.records
        else:
            reuse = store._reuse

            def interleave(*args):
                # The folder has been selected, but borrow() has not run yet.
                assert asset in store._publishing and not store.readers
                store.trim(all_unused=True)
                assert asset in store.records and asset in store.retired
                return reuse(*args)

            monkeypatch.setattr(store, "_reuse", interleave)
        hit = dispatch(worker, job(18))
        assert hit.origin == ("persistent" if first == "trim" else "workspace")
        assert hit.row.asset == asset and cache.accept(hit)
        assert store.pins() == {asset} and asset not in store.retired
        assert not store.removing and not store.readers and not store.reserved
        assert not city.nodes and not any(p.startswith("NodeData/") for p in calls)
        store.release(asset)


def test_return_with_probe_drift_and_reversed_levels(tmp_path, monkeypatch):
    """The first model may have inherited an edge from an earlier neighbour."""
    from autoortho.photogrammetry.elevation import LEVEL

    child = Cell.of(below(BASE.ident)[1])
    field = bytes(v + i % 15 for i, v in enumerate(LEVEL))
    with engine(tmp_path, "out", monkeypatch, nodes=True) as (worker, cache, city, calls):
        worker.alignment.remember(job(), BASE, worker.source.current_epoch(), field)
        saved = {}
        for level, cell in [(16, BASE), (18, BASE), (child.sharpest, child)]:
            item = dispatch(worker, job(level, cell))
            commit(worker, item)
            saved[level] = item.row
    with engine(tmp_path, "back", monkeypatch) as (worker, cache, city, calls):
        heights = tuple(h + .04 - (i % 5)*.01 for i, h in enumerate(HEIGHTS))
        for level, cell in [(18, BASE), (child.sharpest, child), (16, BASE)]:
            request = job(level, cell, terrain=Terrain(heights, place=cell.place))
            request.cache_only = request.persistent_hint = True
            hit = dispatch(worker, request)
            assert hit.origin == "persistent" and cache.accept(hit)
            assert hit.row == saved[level]
            assert worker.store.records[hit.row.asset].lift == field
            worker.store.release(hit.row.asset)
        assert not city.nodes and not worker.store.pins()
        # The session can keep reusing the verified bytes under the live probes.
        again = job(18, terrain=Terrain(heights))
        again.cached = saved[18].asset
        assert dispatch(worker, again).origin == "session"


@pytest.mark.parametrize("change", ("water", "airport", "mesh", "epoch", "work"))
def test_probe_drift_does_not_hide_other_changes(tmp_path, monkeypatch, change):
    with engine(tmp_path, "out", monkeypatch, nodes=True) as (worker, *_):
        commit(worker, dispatch(worker, job(18)))
    mask = shapely.box(0, 0, 1, 1) if change == "airport" else None
    with engine(tmp_path, "back", monkeypatch, mask=mask) as (worker, cache, city, calls):
        heights = [h + .03 for h in HEIGHTS]
        if change == "mesh":
            heights[17] = HEIGHTS[17] + .26
        if change == "epoch":
            worker.source.epoch, worker.source.expires = 2, time.monotonic()+900
        if change == "work":
            plan = worker.source.plan
            worker.source.plan = lambda *a, **kw: list(reversed(plan(*a, **kw)))
        request = job(18, terrain=Terrain(tuple(heights), int(change == "water")))
        request.cache_only = request.persistent_hint = True
        result = dispatch(worker, request)
        assert result.error == "PersistentMiss" and not result.row and not city.nodes
        assert not cache.leased and not worker.store.records and not cache.bad
        assert ci.preview(tmp_path).count == 1


def test_saved_area_guides_an_unsaved_coarse_pass_before_its_quarters(tmp_path, monkeypatch):
    from autoortho.photogrammetry.elevation import LEVEL

    child = Cell.of(below(BASE.ident)[1])
    lift = bytes(v + 7 for v in LEVEL)
    with engine(tmp_path, "out", monkeypatch, nodes=True) as (worker, *_):
        worker.alignment.remember(job(), BASE, worker.source.current_epoch(), lift)
        parent = dispatch(worker, job(18))
        commit(worker, parent)
        sub = dispatch(worker, job(child.sharpest, child))
        commit(worker, sub)
    with engine(tmp_path, "back", monkeypatch, nodes=True) as (worker, cache, city, calls):
        # The first flight had no L16 file. Its L18 fit belongs to the entire area.
        cache.hint([(BASE.ident, 18)])
        coarse = dispatch(worker, job())
        assert not coarse.reused
        assert worker.store.records[coarse.row.asset].lift == lift
        city.deny_nodes = True
        for level, cell, original in [(18, BASE, parent), (child.sharpest, child, sub)]:
            request = job(level, cell)
            request.persistent_hint = request.cache_only = True
            hit = dispatch(worker, request)
            assert hit.row == original.row and cache.accept(hit)
            worker.store.release(hit.row.asset)


def test_unanswered_lookup_never_blocks_packet_preparation(tmp_path, monkeypatch):
    with engine(tmp_path, "first", monkeypatch) as (worker, cache, city, calls):
        # Hold the condition to force a pending lookup, even on a fast disk.
        with cache.condition:
            cache.hint([(BASE.ident, 18)])
            assert not cache.hold(BASE, 18)
            assert not cache.hold(BASE, 16)
            assert not cache.available({})


def test_saved_model_does_not_wait_for_an_unrelated_packet_wave(tmp_path, monkeypatch):
    first = job(18, Cell(BASE.row+1, BASE.col))
    second = job(18)
    second.persistent_hint = True
    with engine(tmp_path, "first", monkeypatch, nodes=True) as (worker, cache, city, calls):
        commit(worker, dispatch(worker, job(18)))
        worker.queued = [first, second]
        monkeypatch.setattr(worker.source, "complete", lambda *_: False)
        monkeypatch.setattr(worker.source, "feed", lambda: pytest.fail("waited on a wave"))
        assert worker._turn(time.monotonic()) == 1
        worker.queued.clear()


def test_missing_live_pages_do_not_pass_a_ready_build(tmp_path, monkeypatch):
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, *_):
        commit(worker, dispatch(worker, job(18)))
        saved = job(18)
        saved.persistent_hint = True
        fresh = job(16, Cell(BASE.row, BASE.col+1))
        worker = copy(worker)  # The idle receiver cannot take our test queue.
        worker.source.bulks.clear()
        worker.queued = [saved, fresh]
        monkeypatch.setattr(worker.source, "complete", lambda cell, level: cell == fresh.pick.cell)
        assert worker._turn(time.monotonic()) == 1


def test_repeat_batches_live_pages_with_an_unsaved_neighbour(tmp_path, monkeypatch):
    from autoortho.photogrammetry.rocktree import Transport

    # The night helper rejects the walls of this artificial city, and an unlit model is not saved.
    monkeypatch.setattr(persistent.night, "available", lambda: False)
    deep = Cell.of(below(below(below(BASE.ident)[0])[0])[0])
    east = Cell(BASE.row, BASE.col+1)
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, city, calls):
        city.blocks = city.closeup = True
        commit(worker, dispatch(worker, job(18)))
        sharp = dispatch(worker, job(21, deep))
        commit(worker, sharp)

    with engine(tmp_path, "again", monkeypatch, nodes=True) as (worker, cache, city, calls):
        city.blocks = city.closeup = True
        assert cache.accept(dispatch(worker, job(18)))
        # Only L20 index pages are missing. A cold neighbour needs its mesh.
        worker.source.plan(east, 16)
        serve = worker.source.get
        calls.clear()
        waves = []

        def wave(paths, flight):
            waves.append(paths)
            for path in paths:
                flight.arrive(path, serve(path))

        client = SimpleNamespace(get_many=None, close=lambda: None)
        tx = Transport(None, None, transport=client)
        tx.h2 = True
        worker.stream_cap = tx.window = 16
        tx.stream_limit = worker._streams
        tx._request, tx._wave = serve, wave
        worker.source.get = worker.transport = tx
        saved = job(21, deep)
        saved.persistent_hint = True
        fresh = job(16, east)
        worker = cache.builder = copy(worker)
        worker.queued = [fresh]
        hit = dispatch(worker, saved)
        assert hit.row == sharp.row and cache.accept(hit)
        tx.settle()
        worker.source.land()
        assert len(waves) == 1
        assert sum(p.startswith("BulkMetadata/") for p in waves[0]) == 4
        assert city.nodes == 1 and worker.source.complete(east, 16)
        assert len(calls) == len(set(calls)) == 5


def test_queued_restores_leave_room_for_a_miss(monkeypatch):
    from autoortho.photogrammetry import session

    # Simulate a receiver that has not picked up this scheduling pass yet.
    offered = []
    builder = SimpleNamespace(transport=None, source=None, stream_cap=16, backlog=0,
                              jobs=SimpleNamespace(put_nowait=offered.append), preparation=None, wanted=())
    monkeypatch.setattr(session, "Builder", lambda *args: builder)
    monkeypatch.setattr(session, "Store", lambda *args: None)
    monkeypatch.setattr(session, "channel", lambda: None)
    monkeypatch.setattr(session, "Joins", lambda *args: None)
    monkeypatch.setattr(session.Session, "_announce", lambda self: None)
    s = session.Session(None, [])
    s.gate, s.graphics, s.view = Gate(), 4096, SimpleNamespace(used_mb=0)
    s.governor.state = "normal"
    s.demand.options, s.demand.planner.zone = s.options, True
    s._land = lambda now: None
    s._following = lambda key, now: ()
    s._order = lambda choices, *_: choices
    s.demand.missing = lambda *_: 0.
    s.demand.quarters = lambda *args, **kwargs: []
    jobs = [job(16, Cell(BASE.row+i, BASE.col)) for i in range(5)]
    s.demand.rank = lambda *args, **kwargs: [(j.pick, j.level) for j in jobs]
    s.terrain.update((j.pick.key, j.terrain) for j in jobs)
    hits = {(j.pick.key, 16) for j in jobs[:-1]}
    s.persistent = SimpleNamespace(paused=set(), hint=lambda tags: None, available=lambda *a, **kw: hits)
    s._schedule(1.)
    assert [j.pick for j in offered] == [j.pick for j in (*jobs[:3], jobs[-1])]
    s._schedule(2.)
    assert len(offered) == 4

    # The lookup can finish after dispatch. Only the receiver knows it hit.
    for active in offered[:3]:
        active.persistent_hint, active.restoring = False, True
    s._schedule(3.)
    assert len(offered) == 4
    s._completed(builds.Outcome(offered[0], error="PersistentMiss"))
    hits.remove((jobs[0].pick.key, 16))
    jobs.pop(0)
    s._schedule(4.)
    assert len(offered) == 5 and offered[-1].pick == jobs[-2].pick


@pytest.mark.parametrize("cache_only", (False, True))
def test_late_hit_retries_after_a_restore_grant_returns(tmp_path, monkeypatch, cache_only):
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, *_):
        commit(worker, dispatch(worker, job()))
    with engine(tmp_path, "fresh", monkeypatch) as (worker, cache, city, calls):
        tag = BASE.ident, 16
        cache.hint([tag])
        with cache.condition:
            assert cache.condition.wait_for(lambda: cache.probable(tag), 2)
            cache.leased.update(range(4))
        request = job()
        request.cache_only = request.persistent_hint = cache_only
        worker.current = request
        worker._process(worker._build, request, builds.Outcome(request))
        assert worker.results.get(timeout=1).error == "PersistentMiss"
        assert cache.probable(tag) and tag not in cache.paused and not city.nodes
        with cache.condition:
            cache.leased.clear()
        calls.clear()
        hit = dispatch(worker, job())
        assert hit.reused and cache.accept(hit) and not calls
        worker.store.release(hit.row.asset)


def test_settling_does_not_discard_the_whole_save_queue(tmp_path, monkeypatch):
    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, *_):
        models = [dispatch(worker, job(cell=Cell(BASE.row+i, BASE.col))) for i in range(3)]
        worker.gate.disk = False
        try:
            with cache.condition:
                for item in models:
                    cache.offer(item)
                    worker.store.release(item.row.asset)
            with cache.save.all_tasks_done:
                assert not cache.save.all_tasks_done.wait_for(lambda: not cache.save.unfinished_tasks, .3)
            assert not worker.store.readers and not worker.store.cache_reserved
        finally:
            worker.gate.disk = True
        with cache.save.all_tasks_done:
            assert cache.save.all_tasks_done.wait_for(lambda: not cache.save.unfinished_tasks, 3)
        assert cache.stats["saved"] == 2 and cache.stats["interrupted"] == 1
        assert not cache.reading and not worker.store.readers


def test_save_queue_spends_its_last_slot_on_near_detail(tmp_path, monkeypatch):
    from dataclasses import replace
    import threading

    with engine(tmp_path, "seed", monkeypatch, nodes=True) as (worker, cache, *_):
        waiting, proceed = threading.Event(), threading.Event()
        order = []

        def blocked(index, asset, receipt, record, generation):
            order.append(asset)
            waiting.set()
            assert proceed.wait(3)

        monkeypatch.setattr(cache, "_commit", blocked)
        cache.save.maxsize = 2
        first, far, nearer = [dispatch(worker, job(cell=Cell(BASE.row+i, BASE.col))) for i in range(3)]
        sharp = dispatch(worker, job(18))
        far.job.pick = replace(far.job.pick, distance=12000.)
        nearer.job.pick = replace(nearer.job.pick, distance=2000.)
        try:
            cache.offer(first)
            assert waiting.wait(2)
            for item in (far, nearer, sharp):
                cache.offer(item)
                worker.store.release(item.row.asset)
            assert not worker.store.readers.get(far.row.asset)
        finally:
            proceed.set()
        cache.save.join()
        assert order == [first.row.asset, sharp.row.asset, nearer.row.asset]
        assert cache.stats["dropped"] == 1
        assert not worker.store.readers and not cache.reading


def test_probable_detail_keeps_its_place_in_the_terrain_queue(tmp_path, monkeypatch):
    from autoortho.photogrammetry.session import Session

    with engine(tmp_path, "out", monkeypatch, nodes=True) as (worker, cache, *_):
        item = dispatch(worker, job(18))
        commit(worker, item)
        assert cache.hold(BASE, 18)
        pick = item.job.pick
        demand = SimpleNamespace(picks={pick.key: pick}, zone=True, _due=lambda *_: True,
                                 worth=lambda *_: 1., quarters=lambda *_: ())
        session = SimpleNamespace(demand=demand, sides={}, cache={}, persistent=cache,
                                  detail_ahead=(None, 0., ()), _groundless=lambda *_: False)
        assert Session._detail_ahead(session, 1.) == [pick]
        session.cache[pick.key, 18] = item.row.asset
        assert not Session._detail_ahead(session, 2.)


def test_a_slow_coarse_read_leaves_detail_and_downloads_running(tmp_path, monkeypatch):
    import threading

    east = Cell(BASE.row, BASE.col+1)
    with engine(tmp_path, "out", monkeypatch, nodes=True) as (worker, cache, *_):
        commit(worker, dispatch(worker, job()))
        commit(worker, dispatch(worker, job(18, east)))
    with engine(tmp_path, "back", monkeypatch, nodes=True) as (worker, cache, city, calls):
        waiting, proceed = threading.Event(), threading.Event()
        restore = worker.store.restore

        def blocked(meta, *args):
            if meta.row.level == 16:
                waiting.set()
                assert proceed.wait(5)
            return restore(meta, *args)

        monkeypatch.setattr(worker.store, "restore", blocked)
        coarse = job()
        tag = BASE.ident, 16
        cache.hint([tag])
        with cache.condition:
            assert cache.condition.wait_for(lambda: tag in cache.known, 2)
        worker.current = coarse
        result = builds.Outcome(coarse)
        try:
            assert worker._build(coarse, result) and waiting.wait(2)
            detail = dispatch(worker, job(18, east))
            assert detail.origin == "persistent" and cache.accept(detail) and not city.nodes
            worker.store.release(detail.row.asset)
            fresh = dispatch(worker, job(cell=Cell(BASE.row+2, BASE.col)))
            assert fresh.row and not fresh.reused and city.nodes
            worker.store.release(fresh.row.asset)
        finally:
            proceed.set()
        assert worker.results.get(timeout=3) is result and cache.accept(result)
        worker.store.release(result.row.asset)
        assert not cache.leased and not worker.store.reserved


@pytest.mark.parametrize("change", ("none", "visit", "neighbour", "grid"))
def test_adjacent_fits_need_the_same_verified_visit(tmp_path, monkeypatch, change):
    from autoortho.photogrammetry.elevation import LEVEL

    east = Cell(BASE.row, BASE.col+1)
    lifts = {BASE: LEVEL, east: bytes(v+2 for v in LEVEL)}
    with engine(tmp_path, "out", monkeypatch, nodes=True) as (worker, cache, *_):
        epoch = worker.source.current_epoch()
        # Parallel land conversions can both have solved their own edge
        # before either result was visible to its neighbour.
        for cell, lift in lifts.items():
            if cell == east and change == "visit":
                cache.reset()
            request = job(18, cell)
            worker.alignment.remember(request, cell, epoch, lift)
            commit(worker, dispatch(worker, request))
    with engine(tmp_path, "back", monkeypatch) as (worker, cache, city, calls):
        first = dispatch(worker, job(18, east))
        assert cache.accept(first)
        second = dispatch(worker, job(18))
        if change == "visit":
            assert second.error == "PersistentMiss" and not second.row
        else:
            assert second.row
            if change in ("neighbour", "grid"):
                adjacent = job(18, east)
                if change == "grid":
                    adjacent.terrain = Terrain(HEIGHTS[:112]+(2201.,)+HEIGHTS[113:])
                lift = bytes(v+1 for v in LEVEL) if change == "neighbour" else lifts[east]
                worker.alignment.remember(adjacent, east, worker.source.epoch, lift)
            assert cache.accept(second) == (change == "none")
            worker.store.release(second.row.asset)
        assert worker.store.records[first.row.asset].lift == lifts[east] and not city.nodes
        worker.store.release(first.row.asset)


def test_missing_base_meets_an_unloaded_saved_neighbour(tmp_path, monkeypatch):
    from autoortho.photogrammetry.elevation import LEVEL

    east = Cell(BASE.row, BASE.col+1)
    lift = bytes(v+8 for v in LEVEL)
    with engine(tmp_path, "out", monkeypatch, nodes=True) as (worker, cache, *_):
        worker.alignment.remember(job(), BASE, worker.source.current_epoch(), lift)
        commit(worker, dispatch(worker, job(18)))
    with engine(tmp_path, "back", monkeypatch, nodes=True) as (worker, cache, *_):
        cache.hint([(BASE.ident, 18)])
        cold = dispatch(worker, job(cell=east, terrain=Terrain(tuple(h+.03 for h in HEIGHTS))))
        assert cold.row and not cold.reused
        assert worker.store.records[cold.row.asset].lift[::15] == lift[14::15]
        worker.store.release(cold.row.asset)
        hit = dispatch(worker, job(18))
        assert hit.origin == "persistent" and cache.accept(hit)
        worker.store.release(hit.row.asset)


def test_corrupt_ground_record_cannot_authorize_a_height_change(tmp_path, monkeypatch):
    with engine(tmp_path, "out", monkeypatch, nodes=True) as (worker, cache, *_):
        commit(worker, dispatch(worker, job(18)))
    with ci.Catalog(tmp_path, write=True) as index:
        index.db.execute("UPDATE ground SET data=zeroblob(length(data))")
    with engine(tmp_path, "back", monkeypatch) as (worker, cache, city, calls):
        request = job(18, terrain=Terrain(tuple(h+.03 for h in HEIGHTS)))
        request.cache_only = request.persistent_hint = True
        result = dispatch(worker, request)
        assert result.error == "PersistentMiss" and not result.row
        assert not cache.problem and not cache.leased and not city.nodes


def test_probe_jump_needs_an_unambiguous_dry_roof():
    def match(index, jump=12.87, *, water=0, slope=0., second=False):
        old = list(HEIGHTS)
        old[65] += slope
        new = [h+.03 for h in old]
        new[index] += jump
        if second:
            new[index+1] += jump
        return persistent.same_ground(Terrain(tuple(old), water), Terrain(tuple(new), water))

    assert match(64)
    assert not match(0)
    assert not match(112)
    assert not match(64, water=1 << 64)
    assert not match(64, slope=1.)
    assert not match(64, second=True)
    assert not match(64, -12.87)
    assert not match(64, .26)
    assert not persistent.same_ground(Terrain(HEIGHTS), Terrain(tuple(h+.12 for h in HEIGHTS)))
    # A knot away from the main centre can still move a quarter's origin.
    raised = HEIGHTS[:48]+(2212.87,)+HEIGHTS[49:]
    assert not persistent.same_ground(Terrain(HEIGHTS), Terrain(raised, place=(0., 0., .5)))


def test_rank_view_is_stable_until_hints_change(tmp_path, monkeypatch):
    with engine(tmp_path, "out", monkeypatch, nodes=True) as (worker, cache, *_):
        commit(worker, dispatch(worker, job(18)))
        local = {}
        first = cache.available(local)
        assert (BASE.ident, 18) in first and cache.available(local) is first
        cache.miss(job(18), "mismatch")
        assert (BASE.ident, 18) not in cache.available(local)


def test_another_probe_does_not_displace_an_active_fit(tmp_path, monkeypatch):
    with engine(tmp_path, "out", monkeypatch, nodes=True) as (worker, cache, *_):
        item = dispatch(worker, job(18))
        lift = worker.store.records[item.row.asset].lift
        commit(worker, item)
    with engine(tmp_path, "back", monkeypatch, nodes=True) as (worker, cache, *_):
        shifted = Terrain(tuple(h+.03 for h in HEIGHTS))
        pending = dispatch(worker, job(18, terrain=shifted))
        assert pending.origin == "persistent"
        active = bytes(b ^ 1 for b in lift)
        worker.alignment.remember(job(), BASE, worker.source.epoch, active)
        assert not cache.accept(pending)
        worker.store.release(pending.row.asset)
        # A fresh pass over the same area must keep the live field too.
        fresh = dispatch(worker, job(terrain=shifted))
        assert not fresh.reused and worker.store.records[fresh.row.asset].lift == active
        worker.store.release(fresh.row.asset)


@pytest.mark.parametrize("cluster", [65536, 131072])
def test_save_reserves_physical_clusters(tmp_path, monkeypatch, cluster):
    from autoortho.photogrammetry import cache_paths

    # Model a texture which misses the compression threshold. The packer
    # must fall back to RAW and still fit the physical reservation.
    monkeypatch.setattr(persistent.fmt.zstd, "ZstdCompressor", lambda **kw: SimpleNamespace(
        compress=lambda data: data, flush=lambda: b""))
    monkeypatch.setattr(cache_paths, "allocation_unit", lambda root: cluster)
    monkeypatch.setattr(ci, "allocation",
                        lambda path, info=None: ((info or path.stat()).st_size+cluster-1)//cluster*cluster)
    with engine(tmp_path, "large", monkeypatch, nodes=True) as (worker, cache, *_):
        commit(worker, dispatch(worker, job()))
        entry = cache.hits[BASE.ident, 16][0]
        assert entry.allocated == (entry.stored+cluster-1)//cluster*cluster
        assert not worker.store.cache_reserved
    totals = ci.summary(tmp_path)
    assert not totals.reserved and totals.live == entry.allocated
