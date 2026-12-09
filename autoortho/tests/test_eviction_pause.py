"""Memory cleanup must not stop X-Plane's reads (ready share plan, R19).

A full garbage collection walks every object of every live tile while all
Python threads wait: over a second with 3,000 tiles. Closing a tile has to free
it without one, and the cleanup must not ask for one.
"""
import gc
import weakref
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from autoortho import getortho


def _tile(tmp_path, col=0):
    tile = getortho.Tile(col, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    tile._create_chunks(16)
    for index in range(256):
        tile.chunks[16][index].data = b"x" * 100
    return tile


@pytest.fixture
def collections(monkeypatch):
    """The generations the cleanup collects."""
    asked = []
    monkeypatch.setattr(getortho, "gc", SimpleNamespace(
        collect=lambda generation=2: asked.append(generation) or 0))
    return asked


def test_closing_a_tile_frees_it_without_a_collection(tmp_path):
    tile = _tile(tmp_path)
    grid = tile.chunks[16]
    refs = [weakref.ref(tile), weakref.ref(tile.dds), weakref.ref(grid), weakref.ref(grid[0])]
    del grid
    gc.collect()
    gc.disable()
    try:
        tile.close()
        del tile
        assert [ref() for ref in refs] == [None] * len(refs)
    finally:
        gc.enable()


def test_releasing_memory_runs_no_full_collection(collections):
    getortho._release_memory_to_os()
    assert collections and max(collections) < 2


def test_evicting_many_tiles_runs_no_full_collection(tmp_path, collections):
    cacher = getortho.TileCacher.__new__(getortho.TileCacher)
    cacher.tc_lock = getortho.threading.RLock()
    cacher._recently_evicted = OrderedDict()
    cacher.tiles = OrderedDict((n, _tile(tmp_path, 16 * n)) for n in range(60))
    cacher._lru_candidates = lambda: list(cacher.tiles)
    assert cacher._evict_batch(55) == 55
    assert len(cacher.tiles) == 5
    assert collections and max(collections) < 2
    cacher._close_evicted(list(cacher.tiles.items()))
