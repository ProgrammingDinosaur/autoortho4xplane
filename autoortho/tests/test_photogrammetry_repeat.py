"""Run the actual receiver, converter, saved-model lanes and workspace with generated packets."""
from contextlib import contextmanager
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
