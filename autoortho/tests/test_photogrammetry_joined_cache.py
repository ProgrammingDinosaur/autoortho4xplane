"""Joined models beside the saved 3D models: the single ones are kept, the joined ones never."""
import time
from types import SimpleNamespace as NS

import pytest

from autoortho.photogrammetry import cache_index as ci, cache_policy, joins, protocol as wire
from autoortho.photogrammetry.geo import Cell
from autoortho.tests.test_photogrammetry_repeat import BASE, commit, dispatch, engine, job

AREA = BASE.parent(15)
CELLS = [Cell(2*AREA.row+i, 2*AREA.col+j) for i in (0, 1) for j in (0, 1)]


def group(worker, rows):
    """Join them as in a flight and return the catalog, what the plugin reports and the joins."""
    joined = joins.Joins(worker.store, worker.gate)
    try:
        state = wire.State(1, 1, 1, {k: r.asset for k, r in rows.items()}, {}, {})
        for i in range(200):
            joined.expand(state)
            catalog = joined.arrange(rows, lambda key, row: True, 100.+i, 1 << 34)
            worker.store.kept = joined.pins(rows, catalog)
            if len(catalog) == 1:
                break
            time.sleep(.02)
        assert [r.key for r in catalog] == [AREA.ident] and not joined.failures
        whole, = catalog
        shown = joined.expand(wire.State(2, 1, 2, {whole.key: whole.asset}, {}, {}))
        assert shown.active == {k: r.asset for k, r in rows.items()}
        folder = worker.store.folder(whole.asset)
        return whole, shown, {p.name: p.read_bytes() for p in folder.iterdir()}
    finally:
        joined.close()


def test_the_next_flight_joins_the_same_from_saved_models(tmp_path, monkeypatch):
    with engine(tmp_path, "first", monkeypatch, nodes=True) as (worker, cache, city, calls):
        rows = {}
        for cell in CELLS:
            item = dispatch(worker, job(cell=cell))
            commit(worker, item)
            rows[item.row.key] = item.row
        whole, _, before = group(worker, rows)
        saved = cache.stats["saved"]
        assert saved == 4 and not worker.store.readers
    with ci.Catalog(tmp_path) as catalog:
        # Nothing of the joined model reaches the saved scenery.
        tags = [(AREA.ident, level) for level in range(14, 23)]
        assert not any(catalog.lookup(cache_policy.LAB, tags).values())
    with engine(tmp_path, "second", monkeypatch) as (worker, cache, city, calls):
        again = {}
        for cell in CELLS:
            hit = dispatch(worker, job(cell=cell))
            assert hit.origin == "persistent" and cache.accept(hit)
            again[hit.row.key] = hit.row
        assert again == rows
        same, shown, after = group(worker, again)
        assert same == whole and after == before  # The very same file, without one download.
        assert not city.nodes
        for asset in shown.active.values():
            cache.shown(asset)
        assert cache.stats["displayed"] == 4
    with ci.Catalog(tmp_path) as catalog:
        found = catalog.lookup(cache_policy.LAB, [(c.ident, 16) for c in CELLS])
        assert all(catalog.get(entry.id).last_used > 0 for (entry,) in found.values())


def test_a_joined_model_cannot_be_saved(tmp_path, monkeypatch):
    from autoortho.photogrammetry import cache_format
    with engine(tmp_path, "first", monkeypatch, nodes=True) as (worker, cache, city, calls):
        items = [dispatch(worker, job(cell=cell)) for cell in CELLS]
        whole, *_ = group(worker, {i.row.key: i.row for i in items})
        with pytest.raises((ValueError, KeyError, TypeError)):
            cache_format.from_folder(worker.store.folder(whole.asset), items[0].receipt, worker.store.records[whole.asset])


def test_saving_a_part_goes_on_while_it_is_joined(tmp_path, monkeypatch):
    """The two hold their own references. Neither removes files from under the other."""
    with engine(tmp_path, "first", monkeypatch, nodes=True) as (worker, cache, city, calls):
        items = [dispatch(worker, job(cell=cell)) for cell in CELLS]
        rows = {i.row.key: i.row for i in items}
        borrowed = worker.store.borrow(items[0].row.asset)
        whole, *_ = group(worker, rows)
        worker.store.trim(all_unused=True)
        assert borrowed.valid and all(worker.store.folder(r.asset).exists() for r in rows.values())
        worker.store.give_back(items[0].row.asset)
        for item in items:
            commit(worker, item)
        assert worker.store.folder(whole.asset).exists()
        worker.store.kept = frozenset()
        worker.store.trim(all_unused=True)
        assert not worker.store.folder(whole.asset).exists()
