"""Tiles kept in memory after a level build, and the guard on them
(OrthoStreamXP gap plan, memory row; measure piece 7).

After a build the tile stays in memory for X-Plane's open (fix 2). It stays
after a job of a load level (level 3 or coarser), or while the kept tiles'
bytes stay within 256 MB; otherwise it leaves as when memory is tight. The
counters say how many were kept, opened later, or evicted unopened, and the
gauges how many bytes they hold.
"""

import os
import threading
import time
from collections import OrderedDict

import pytest

from autoortho import getortho, level_builder, prefetch_ledger
from autoortho.level_builder import BUILT, KeptTiles

ROW, COL, ZOOM = 21728, 34432, 16
MB = 1024 * 1024
# What a 4096 px BC1 texture holds when built from this level down.
SIZES = {1: 3 * MB, 2: 1 * MB, 3: MB // 4, 4: MB // 16}


# ------------------------------------------------------------ the tally alone


class _Tile:
    pass


def test_keep_and_release_move_the_tally():
    kept = KeptTiles(max_bytes=10 * MB)
    a, b = _Tile(), _Tile()
    assert kept.keep(a, 4 * MB) and kept.keep(b, MB)
    assert kept.totals() == (5 * MB, 2) and KeptTiles.is_kept(a)
    # Kept again after another build: the new size, not a second tile.
    assert not kept.keep(a, 6 * MB)
    assert kept.totals() == (7 * MB, 2)
    assert kept.release(a) and not kept.release(a)
    assert kept.totals() == (MB, 1) and not KeptTiles.is_kept(a)
    assert not kept.release(_Tile())


def test_load_levels_are_always_kept_and_finer_ones_within_the_budget():
    kept = KeptTiles(max_bytes=10 * MB)
    kept.keep(_Tile(), 8 * MB)
    assert kept.may_keep(3, _Tile(), 100 * MB)
    assert kept.may_keep(4, _Tile(), 100 * MB)
    assert kept.may_keep(2, _Tile(), 2 * MB)        # 10 MB: within
    assert not kept.may_keep(2, _Tile(), 2 * MB + 1)
    assert not kept.may_keep(1, _Tile(), 3 * MB)
    # A tile kept already counts once: its old bytes give way to the new.
    again = _Tile()
    kept.keep(again, 2 * MB)
    assert kept.may_keep(1, again, 2 * MB)
    assert not kept.may_keep(1, again, 2 * MB + 1)


def test_the_budget_is_256_mb_unless_the_environment_says_otherwise(monkeypatch):
    monkeypatch.delenv("AO_LEVEL_BUILD_KEPT_MB", raising=False)
    assert level_builder.kept_budget_bytes() == 256 * MB
    kept = KeptTiles()
    assert kept.max_bytes == 256 * MB and kept.keep_level_min == 3
    monkeypatch.setenv("AO_LEVEL_BUILD_KEPT_MB", "64")
    assert KeptTiles().max_bytes == 64 * MB
    monkeypatch.setenv("AO_LEVEL_BUILD_KEPT_MB", "0")
    assert KeptTiles().max_bytes == 0
    monkeypatch.setenv("AO_LEVEL_BUILD_KEPT_MB", "lots")
    assert KeptTiles().max_bytes == 256 * MB


# ------------------------------------------------- through the tile cacher


class _Cache:
    """A cache file that never holds the level yet."""

    def finest_level(self, row, col, maptype, zoom, target_zoom):
        return None


class _Queue:
    def __init__(self, others=False):
        self.others = others

    def has_other_jobs(self, job):
        return self.others


def _cacher(tmp_path):
    cacher = getortho.TileCacher.__new__(getortho.TileCacher)
    cacher.tc_lock = threading.RLock()
    cacher.tiles = OrderedDict()
    cacher.open_count = OrderedDict()
    cacher._recently_evicted = OrderedDict()
    cacher._last_access_ts = time.monotonic()
    cacher.maptype_override = None
    cacher.custom_map = None
    cacher.cache_dir = str(tmp_path / "tiles")
    cacher.min_zoom = 12
    cacher.enable_cache = True
    cacher._get_target_zoom_level = lambda zoom, row=None, col=None, count=False: zoom
    return cacher


def _job(level, col=COL):
    return level_builder.LevelJob((ROW, col, "BI", ZOOM), level, ZOOM, 0.0, 0.0)


@pytest.fixture
def world(tmp_path, monkeypatch):
    bumps = {}

    def bump(name, n=1):
        bumps[name] = bumps.get(name, 0) + n

    def build(tile, level, thread_cap=None):
        world.built.append(level)
        outcome = world.outcome(tile, level) if callable(world.outcome) else world.outcome
        if outcome == BUILT:
            tile.fake_bytes = SIZES[level]
        return outcome

    class World:
        pass

    world = World()
    world.bumps = bumps
    world.built = []
    world.outcome = BUILT
    world.kept = KeptTiles(max_bytes=256 * MB)
    world.cacher = _cacher(tmp_path)
    monkeypatch.setattr(getortho, "bump", bump)
    monkeypatch.setattr(getortho, "kept_built_tiles", world.kept)
    monkeypatch.setattr(getortho, "_tile_level_bytes", lambda tile: getattr(tile, "fake_bytes", 0))
    monkeypatch.setattr(getortho.Tile, "build_level_in_background", build)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Cache())
    monkeypatch.setattr(getortho, "_persist_partial_dds", True)
    monkeypatch.setattr(getortho, "level_build_queue", None)
    monkeypatch.setattr(getortho, "prefetch_coordinator", None)
    monkeypatch.setattr(getortho, "tile_completion_tracker", None)
    monkeypatch.setattr(getortho, "tile_ledger", prefetch_ledger.PrefetchLedger())
    yield world
    for tile in list(world.cacher.tiles.values()):
        tile.refs = 0
        tile.close()


def test_a_kept_tile_opened_later_is_counted_once(world):
    cacher = world.cacher
    assert getortho._run_level_job(cacher, _job(3)) == BUILT
    (tile,) = cacher.tiles.values()
    assert world.bumps["level_build_tiles_kept"] == 1
    assert KeptTiles.is_kept(tile) and world.kept.totals() == (SIZES[3], 1)

    assert cacher._open_tile(ROW, COL, "BI", ZOOM) is tile

    assert world.bumps["level_build_kept_opened"] == 1
    assert not KeptTiles.is_kept(tile) and world.kept.totals() == (0, 0)
    # Opened again, then evicted: neither counts as a kept tile any more.
    cacher._close_tile(ROW, COL, "BI", ZOOM)
    cacher._open_tile(ROW, COL, "BI", ZOOM)
    cacher._close_tile(ROW, COL, "BI", ZOOM)
    assert cacher._evict_batch(5) == 1
    assert world.bumps["level_build_kept_opened"] == 1
    assert "level_build_kept_evicted_unopened" not in world.bumps


def test_a_kept_tile_evicted_unopened_is_counted(world):
    cacher = world.cacher
    assert getortho._run_level_job(cacher, _job(2)) == BUILT
    assert cacher._evict_batch(5) == 1 and not cacher.tiles
    assert world.bumps["level_build_kept_evicted_unopened"] == 1
    assert "level_build_kept_opened" not in world.bumps
    assert world.kept.totals() == (0, 0)


def test_kept_tiles_are_published_as_gauges(world, monkeypatch):
    cacher = world.cacher
    getortho._run_level_job(cacher, _job(3))
    getortho._run_level_job(cacher, _job(2, col=COL + 16))
    opened = cacher._open_tile(ROW, COL + 32, "BI", ZOOM)
    opened.fake_bytes = 5 * MB
    stats = {}
    monkeypatch.setattr(getortho, "set_stat", lambda name, value: stats.__setitem__(name, value))

    getortho._publish_tile_buffers(list(cacher.tiles.values()))

    pid = os.getpid()
    assert stats[f"tile_buffer_bytes_kept_built:{pid}"] == SIZES[3] + SIZES[2]
    assert stats[f"tile_count_kept_built:{pid}"] == 2


def test_finer_levels_are_kept_only_within_the_budget(world):
    cacher = world.cacher
    world.kept.max_bytes = SIZES[1] + SIZES[2]
    assert getortho._run_level_job(cacher, _job(1)) == BUILT
    assert getortho._run_level_job(cacher, _job(2, col=COL + 16)) == BUILT
    assert world.kept.totals() == (SIZES[1] + SIZES[2], 2)
    # Over the budget: it leaves memory, as when memory is tight.
    assert getortho._run_level_job(cacher, _job(2, col=COL + 32)) == BUILT
    assert world.bumps["level_build_kept_over_budget"] == 1
    assert world.bumps["level_build_tiles_released"] == 1
    assert len(cacher.tiles) == 2
    # A load level is kept all the same.
    assert getortho._run_level_job(cacher, _job(3, col=COL + 48)) == BUILT
    assert len(cacher.tiles) == 3
    assert world.bumps["level_build_tiles_kept"] == 3
    assert world.kept.totals()[1] == 3
    assert "level_build_kept_evicted_unopened" not in world.bumps


def test_tight_memory_lets_the_tile_go_without_keeping_it(world):
    cacher = world.cacher
    cacher._memory_tight = True
    assert getortho._run_level_job(cacher, _job(3)) == BUILT
    assert not cacher.tiles
    assert "level_build_tiles_kept" not in world.bumps
    assert "level_build_kept_over_budget" not in world.bumps
    assert world.kept.totals() == (0, 0)


def test_other_jobs_of_the_texture_keep_it_over_the_budget(world, monkeypatch):
    cacher = world.cacher
    world.kept.max_bytes = 0
    monkeypatch.setattr(getortho, "level_build_queue", _Queue(others=True))
    assert getortho._run_level_job(cacher, _job(1)) == BUILT
    (tile,) = cacher.tiles.values()
    assert KeptTiles.is_kept(tile)
    assert "level_build_kept_over_budget" not in world.bumps
    # The last job of the texture decides.
    monkeypatch.setattr(getortho, "level_build_queue", _Queue(others=False))
    assert getortho._run_level_job(cacher, _job(2)) == BUILT
    assert not cacher.tiles
    assert world.bumps["level_build_kept_over_budget"] == 1
    # It was kept, and left without an open.
    assert world.bumps["level_build_kept_evicted_unopened"] == 1
    assert world.kept.totals() == (0, 0)


def test_a_tile_xplane_opened_during_the_build_is_not_kept(world):
    cacher = world.cacher

    def opens(tile, level):
        cacher._open_tile(ROW, COL, "BI", ZOOM)
        return BUILT

    world.outcome = opens
    assert getortho._run_level_job(cacher, _job(3)) == BUILT
    (tile,) = cacher.tiles.values()
    assert tile.refs == 1 and not KeptTiles.is_kept(tile)
    assert "level_build_tiles_kept" not in world.bumps
    assert "level_build_kept_opened" not in world.bumps


def test_a_second_build_of_a_kept_tile_counts_it_once(world):
    cacher = world.cacher
    getortho._run_level_job(cacher, _job(3))
    getortho._run_level_job(cacher, _job(1))
    assert world.built == [3, 1]
    assert world.bumps["level_build_tiles_kept"] == 1
    assert world.kept.totals() == (SIZES[1], 1)


def test_a_job_that_builds_nothing_keeps_nothing(world):
    cacher = world.cacher
    world.outcome = "missing_imagery"
    assert getortho._run_level_job(cacher, _job(2)) == "missing_imagery"
    (tile,) = cacher.tiles.values()
    assert not KeptTiles.is_kept(tile)
    assert "level_build_tiles_kept" not in world.bumps
    assert world.kept.totals() == (0, 0)


class _Broken:
    keep_level_min = 3

    def __getattr__(self, name):
        def fails(*args, **kwargs):
            raise RuntimeError("tally broken")

        return fails


def test_a_broken_tally_never_reaches_the_build_or_the_open(world, monkeypatch):
    cacher = world.cacher
    monkeypatch.setattr(getortho, "kept_built_tiles", _Broken())
    # The guard falls back to keeping, as before it.
    assert getortho._run_level_job(cacher, _job(1)) == BUILT
    (tile,) = cacher.tiles.values()
    assert cacher._open_tile(ROW, COL, "BI", ZOOM) is tile and tile.refs == 1
    cacher._close_tile(ROW, COL, "BI", ZOOM)
    assert cacher._evict_batch(5) == 1
