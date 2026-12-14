"""Tiles kept in memory after a level build, and the guard on them
(OrthoStreamXP gap plan, memory row; measure piece 7; second round, item 1).

After a build the tile stays in memory for X-Plane's open (fix 2), while the
kept tiles' bytes stay within 256 MB. A load level (level 3 or coarser) is
kept first: it displaces the tiles of finer levels and those kept before it,
which leave memory, the least useful first. A finer level stays only when it
fits beside the load levels; otherwise it leaves as when memory is tight. The
counters say how many were kept, opened later, sent out to hold the budget or
evicted unopened, and the gauges how many bytes they hold.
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


def test_without_the_trim_load_levels_are_kept_whatever_the_budget():
    """AO_LEVEL_BUILD_KEPT_TRIM=0: the first guard."""
    kept = KeptTiles(max_bytes=10 * MB, trim=False)
    held = _Tile()
    kept.keep(held, 8 * MB)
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
    # Nothing is ever over the budget to send out.
    kept.keep(_Tile(), 50 * MB)
    assert kept.excess() == 0


def test_the_trim_is_on_unless_the_environment_turns_it_off(monkeypatch):
    monkeypatch.delenv("AO_LEVEL_BUILD_KEPT_TRIM", raising=False)
    assert KeptTiles().trim
    monkeypatch.setenv("AO_LEVEL_BUILD_KEPT_TRIM", "0")
    assert not KeptTiles().trim
    monkeypatch.setenv("AO_LEVEL_BUILD_KEPT_TRIM", "1")
    assert KeptTiles().trim


def test_a_tile_may_stay_when_it_fits_once_the_less_useful_have_left():
    kept = KeptTiles(max_bytes=10 * MB, trim=True)
    load, fine = _Tile(), _Tile()
    kept.keep(load, 6 * MB, level_builder.RANK_LOAD)
    kept.keep(fine, 3 * MB, level_builder.RANK_FINE)
    # A load level displaces everything else: it only has to fit alone.
    assert kept.may_keep(3, _Tile(), 10 * MB)
    assert kept.may_keep(4, _Tile(), 10 * MB)
    assert not kept.may_keep(3, _Tile(), 10 * MB + 1)
    # A finer level displaces finer ones, never a load level.
    assert kept.may_keep(2, _Tile(), 4 * MB)
    assert not kept.may_keep(2, _Tile(), 4 * MB + 1)
    # A load-level tile built again to a finer level gives its bytes way.
    assert kept.may_keep(1, load, 10 * MB)
    # No budget: nothing stays.
    assert not KeptTiles(max_bytes=0, trim=True).may_keep(4, _Tile(), 1)


def test_the_least_useful_come_first_in_the_eviction_order():
    kept = KeptTiles(max_bytes=0, trim=True)
    tiles = {name: _Tile() for name in ("load1", "fine1", "load2", "refused", "fine2")}
    kept.keep(tiles["load1"], MB, level_builder.RANK_LOAD)
    kept.keep(tiles["fine1"], MB, level_builder.RANK_FINE)
    kept.keep(tiles["load2"], MB, level_builder.RANK_LOAD)
    kept.keep(tiles["refused"], MB, level_builder.RANK_REFUSED)
    kept.keep(tiles["fine2"], MB, level_builder.RANK_FINE)
    names = {id(tile): name for name, tile in tiles.items()}

    def order(limit=None):
        return [names[id(tile)] for tile, _ in kept.eviction_order(limit)]

    assert order() == ["refused", "fine1", "fine2", "load1", "load2"]
    assert order(limit=2) == ["refused", "fine1"]
    # Kept again after another build: the most recent of its rank.
    assert not kept.keep(tiles["load1"], MB, level_builder.RANK_LOAD)
    assert order() == ["refused", "fine1", "fine2", "load2", "load1"]
    # Built to a finer level: it moves to that rank.
    kept.keep(tiles["load2"], 2 * MB, level_builder.RANK_FINE)
    assert order() == ["refused", "fine1", "fine2", "load2", "load1"]
    assert kept.totals() == (6 * MB, 5) and kept.excess() == 6 * MB
    assert kept.rank_for(2) == level_builder.RANK_FINE
    assert kept.rank_for(3) == level_builder.RANK_LOAD
    assert kept.rank_for(None) == level_builder.RANK_LOAD


def test_the_tally_follows_the_buffers_and_forgets_tiles_that_are_gone():
    kept = KeptTiles(max_bytes=4 * MB, trim=True)
    a, b = _Tile(), _Tile()
    kept.keep(a, MB)
    kept.keep(b, MB)
    kept.refresh([(a, 3 * MB), (_Tile(), 9 * MB)])  # a tile not kept is ignored
    assert kept.totals() == (4 * MB, 2) and kept.excess() == 0
    kept.refresh([(b, 2 * MB)])
    assert kept.excess() == MB
    # A tile that went without a release (its object freed) is dropped.
    del a
    assert [t for t, _ in kept.eviction_order()] == [b]
    assert kept.totals() == (2 * MB, 1)
    assert kept.take_stale() == 1 and kept.take_stale() == 0
    # Off, the tally keeps the bytes of the build.
    off = KeptTiles(max_bytes=MB, trim=False)
    c = _Tile()
    off.keep(c, MB)
    off.refresh([(c, 5 * MB)])
    assert off.totals() == (MB, 1)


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


def _queue(cacher):
    """The level builder's own queue, run on the test's thread: as in the
    worker, a job stays registered until the queue ends it, after its build
    returns, so it is still counted while its tile is released."""
    return level_builder.LevelBuildQueue(
        lambda job: getortho._run_level_job(cacher, job)
    )


def _register(queue, level, col=COL, due_at=0.0):
    """A job whose imagery is in: queued, run by ``queue.run_one()``."""
    assert queue.register((ROW, col, "BI", ZOOM), level, ZOOM, due_at, [])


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
    world.kept = KeptTiles(max_bytes=256 * MB, trim=True)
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


def test_without_the_trim_finer_levels_are_kept_only_within_the_budget(world):
    cacher = world.cacher
    world.kept.trim = False
    world.kept.max_bytes = SIZES[1] + SIZES[2]
    assert getortho._run_level_job(cacher, _job(1)) == BUILT
    assert getortho._run_level_job(cacher, _job(2, col=COL + 16)) == BUILT
    assert world.kept.totals() == (SIZES[1] + SIZES[2], 2)
    # Over the budget: it leaves memory, as when memory is tight.
    assert getortho._run_level_job(cacher, _job(2, col=COL + 32)) == BUILT
    assert world.bumps["level_build_kept_over_budget"] == 1
    assert world.bumps["level_build_tiles_released"] == 1
    assert len(cacher.tiles) == 2
    # A load level is kept all the same, over the budget.
    assert getortho._run_level_job(cacher, _job(3, col=COL + 48)) == BUILT
    assert len(cacher.tiles) == 3
    assert world.bumps["level_build_tiles_kept"] == 3
    assert world.kept.totals()[1] == 3
    assert "level_build_kept_evicted_unopened" not in world.bumps
    assert "level_build_kept_trimmed" not in world.bumps


def _kept_cols(world):
    return sorted(
        tile.col for tile in world.cacher.tiles.values() if KeptTiles.is_kept(tile)
    )


def test_load_levels_are_held_to_the_budget_the_oldest_leaving_first(world):
    """ref1, 2026-12-10: load-level tiles alone held a median of 538 MB."""
    cacher = world.cacher
    world.kept.max_bytes = 3 * SIZES[3]
    for i in range(5):
        assert getortho._run_level_job(cacher, _job(3, col=COL + 16 * i)) == BUILT
    # The three built last stay; the two kept longest ago left unopened.
    assert _kept_cols(world) == [COL + 32, COL + 48, COL + 64]
    assert len(cacher.tiles) == 3
    assert world.kept.totals() == (3 * SIZES[3], 3)
    assert world.bumps["level_build_tiles_kept"] == 5
    assert world.bumps["level_build_kept_trimmed"] == 2
    assert world.bumps["level_build_kept_trimmed_bytes"] == 2 * SIZES[3]
    assert world.bumps["level_build_kept_evicted_unopened"] == 2
    assert "level_build_kept_over_budget" not in world.bumps


def test_a_load_level_displaces_a_finer_one_kept_after_it(world):
    cacher = world.cacher
    world.kept.max_bytes = SIZES[2] + SIZES[3]
    getortho._run_level_job(cacher, _job(3, col=COL))
    getortho._run_level_job(cacher, _job(2, col=COL + 16))
    assert _kept_cols(world) == [COL, COL + 16]
    # Another load level: the finer tile goes, though it was kept later.
    getortho._run_level_job(cacher, _job(4, col=COL + 32))
    assert _kept_cols(world) == [COL, COL + 32]
    assert world.bumps["level_build_kept_trimmed"] == 1
    assert world.bumps["level_build_kept_trimmed_bytes"] == SIZES[2]


def test_a_finer_level_never_displaces_a_load_level(world):
    cacher = world.cacher
    world.kept.max_bytes = 2 * SIZES[3] + SIZES[2]
    getortho._run_level_job(cacher, _job(3, col=COL))
    getortho._run_level_job(cacher, _job(3, col=COL + 16))
    getortho._run_level_job(cacher, _job(2, col=COL + 32))
    assert _kept_cols(world) == [COL, COL + 16, COL + 32]
    # A second finer level fits beside the load levels once the first left.
    getortho._run_level_job(cacher, _job(2, col=COL + 48))
    assert _kept_cols(world) == [COL, COL + 16, COL + 48]
    assert world.bumps["level_build_kept_trimmed"] == 1
    # Too big to fit beside the load levels: refused, as when memory is tight.
    assert getortho._run_level_job(cacher, _job(1, col=COL + 64)) == BUILT
    assert world.bumps["level_build_kept_over_budget"] == 1
    assert world.bumps["level_build_tiles_released"] == 1
    assert _kept_cols(world) == [COL, COL + 16, COL + 48]


def test_a_tile_that_cannot_leave_now_stays_and_goes_later(world, monkeypatch):
    cacher = world.cacher
    world.kept.max_bytes = 2 * SIZES[3]
    getortho._run_level_job(cacher, _job(3, col=COL))
    getortho._run_level_job(cacher, _job(3, col=COL + 16))
    # A prefetch holds a lease on the oldest: it stays, and no other tile
    # leaves in its place.
    cacher._open_tile_background(ROW, COL, "BI", ZOOM)
    getortho._run_level_job(cacher, _job(3, col=COL + 32))
    assert _kept_cols(world) == [COL, COL + 16, COL + 32]
    assert world.bumps["level_build_kept_trim_blocked"] == 1
    assert "level_build_kept_trimmed" not in world.bumps
    # The lease ends: the clean thread's pass sends it out.
    cacher._close_tile(ROW, COL, "BI", ZOOM)
    assert cacher._trim_kept_tiles() == 1
    assert _kept_cols(world) == [COL + 16, COL + 32]

    # A level job of its texture is queued: it stays too.
    queue = _queue(cacher)
    monkeypatch.setattr(getortho, "level_build_queue", queue)
    _register(queue, 2, col=COL + 16, due_at=time.monotonic() + 600)
    _register(queue, 3, col=COL + 48)
    assert queue.run_one() == BUILT  # COL + 48's, due first
    assert _kept_cols(world) == [COL + 16, COL + 32, COL + 48]
    assert world.bumps["level_build_kept_trim_blocked"] == 2
    # Its downloads run.
    monkeypatch.setattr(getortho, "level_build_queue", None)
    real = getortho.Tile._has_downloads_under_way
    monkeypatch.setattr(
        getortho.Tile, "_has_downloads_under_way",
        lambda tile: tile.col == COL + 16 or real(tile),
    )
    assert cacher._trim_kept_tiles() == 0
    assert world.bumps["level_build_kept_trim_blocked"] == 3
    # Free again: it goes, the least useful.
    monkeypatch.setattr(getortho.Tile, "_has_downloads_under_way", real)
    assert cacher._trim_kept_tiles() == 1
    assert _kept_cols(world) == [COL + 32, COL + 48]
    assert world.kept.totals() == (2 * SIZES[3], 2)
    assert world.bumps["level_build_kept_trimmed"] == 2


def test_a_tile_refused_while_its_downloads_run_is_the_first_to_go(world, monkeypatch):
    """The review's case: it was counted as kept, over the budget."""
    cacher = world.cacher
    world.kept.max_bytes = SIZES[3] + SIZES[2]
    getortho._run_level_job(cacher, _job(3, col=COL))
    getortho._run_level_job(cacher, _job(3, col=COL + 16))
    busy = {"on": True}
    real = getortho.Tile._has_downloads_under_way

    def downloads(tile):
        return busy["on"] and tile.col == COL + 32 or real(tile)

    monkeypatch.setattr(getortho.Tile, "_has_downloads_under_way", downloads)
    # Refused (it does not fit beside the load levels), but it cannot leave.
    getortho._run_level_job(cacher, _job(1, col=COL + 32))
    assert world.bumps["level_build_kept_over_budget"] == 1
    assert world.bumps["level_build_kept_refused_stayed"] == 1
    assert COL + 32 in _kept_cols(world)
    # Once its downloads are done it goes before any load level.
    busy["on"] = False
    cacher._trim_kept_tiles()
    assert _kept_cols(world) == [COL, COL + 16]


def test_the_budget_holds_right_after_each_build_of_the_queue(world, monkeypatch):
    """The queue ends a job after its build returns, so the job is still
    registered when the tile it built is released and the kept tiles are
    held to their budget. It does not keep its own tile over the budget
    until the clean thread's next pass."""
    cacher = world.cacher
    kept = world.kept
    kept.max_bytes = 2 * SIZES[3]
    queue = _queue(cacher)
    monkeypatch.setattr(getortho, "level_build_queue", queue)
    for i in range(4):
        _register(queue, 3, col=COL + 16 * i)
        assert queue.run_one() == BUILT
        assert kept.totals()[0] <= kept.max_bytes
    assert _kept_cols(world) == [COL + 32, COL + 48]
    assert world.bumps["level_build_kept_trimmed"] == 2

    # A finer level refused while its downloads ran, which end as its hold
    # is let go: it stayed, the least useful, and its own job is no reason
    # to keep it.
    real = getortho.Tile._has_downloads_under_way
    monkeypatch.setattr(
        getortho.Tile, "_has_downloads_under_way",
        lambda tile: (tile.col == COL + 64 and tile._build_holds > 0) or real(tile),
    )
    _register(queue, 2, col=COL + 64)
    assert queue.has_jobs_for((ROW, COL + 64, "BI", ZOOM))
    assert queue.run_one() == BUILT
    assert world.bumps["level_build_kept_over_budget"] == 1
    assert world.bumps["level_build_kept_refused_stayed"] == 1
    assert kept.totals() == (2 * SIZES[3], 2)
    assert _kept_cols(world) == [COL + 32, COL + 48]
    assert world.bumps["level_build_kept_trimmed"] == 3
    assert "level_build_kept_trim_blocked" not in world.bumps
    assert not queue.has_jobs_for((ROW, COL + 64, "BI", ZOOM))

    # Another job of the same texture still to run keeps it, as before.
    _register(queue, 2, col=COL + 80)
    _register(queue, 1, col=COL + 80, due_at=time.monotonic() + 600)
    assert queue.run_one() == BUILT
    assert COL + 80 in _kept_cols(world)
    assert world.bumps["level_build_kept_trim_blocked"] == 1


def test_kept_tiles_that_grew_are_held_to_the_budget_at_the_next_pass(world, monkeypatch):
    cacher = world.cacher
    world.kept.max_bytes = 3 * SIZES[3]
    for i in range(3):
        getortho._run_level_job(cacher, _job(3, col=COL + 16 * i))
    first = next(t for t in cacher.tiles.values() if t.col == COL)
    first.fake_bytes = SIZES[2]  # grown since its build
    stats = {}
    monkeypatch.setattr(getortho, "set_stat", lambda name, value: stats.__setitem__(name, value))
    getortho._publish_tile_buffers(list(cacher.tiles.values()))
    pid = os.getpid()
    assert stats[f"tile_buffer_bytes_kept_built:{pid}"] == SIZES[2] + 2 * SIZES[3]
    assert cacher._trim_kept_tiles() == 1
    getortho._publish_tile_buffers(list(cacher.tiles.values()))
    assert stats[f"tile_buffer_bytes_kept_built:{pid}"] == 2 * SIZES[3]
    assert stats[f"tile_count_kept_built:{pid}"] == 2


def test_no_budget_keeps_nothing(world):
    cacher = world.cacher
    world.kept.max_bytes = 0
    assert getortho._run_level_job(cacher, _job(4)) == BUILT
    assert not cacher.tiles
    assert world.bumps["level_build_kept_over_budget"] == 1
    assert "level_build_tiles_kept" not in world.bumps


def test_xplane_reopening_a_texture_soon_after_its_trim_is_counted(world, monkeypatch):
    cacher = world.cacher
    world.kept.max_bytes = SIZES[3]
    getortho._run_level_job(cacher, _job(3, col=COL))
    getortho._run_level_job(cacher, _job(3, col=COL + 16))
    assert world.bumps["level_build_kept_trimmed"] == 1
    # A prefetch's open is not X-Plane's.
    cacher._open_tile_background(ROW, COL, "BI", ZOOM)
    cacher._close_prefetch_tile(ROW, COL, "BI", ZOOM)
    assert "level_build_kept_trimmed_reopened" not in world.bumps
    getortho._run_level_job(cacher, _job(3, col=COL + 32))  # trims COL + 16
    cacher._open_tile(ROW, COL + 16, "BI", ZOOM)
    assert world.bumps["level_build_kept_trimmed_reopened"] == 1
    cacher._close_tile(ROW, COL + 16, "BI", ZOOM)
    # Long after: not counted.
    getortho._run_level_job(cacher, _job(3, col=COL + 48))  # trims COL + 32
    clock = [time.monotonic() + cacher._TRIMMED_REOPEN_S + 1]
    monkeypatch.setattr(getortho.time, "monotonic", lambda: clock[0])
    cacher._open_tile(ROW, COL + 32, "BI", ZOOM)
    assert world.bumps["level_build_kept_trimmed_reopened"] == 1


def test_a_kept_tile_a_prefetch_leased_leaves_the_tally_with_it(world):
    cacher = world.cacher
    getortho._run_level_job(cacher, _job(3))
    (tile,) = cacher.tiles.values()
    assert cacher._open_tile_background(ROW, COL, "BI", ZOOM) is tile
    assert KeptTiles.is_kept(tile)  # a prefetch's open is not X-Plane's
    cacher._close_prefetch_tile(ROW, COL, "BI", ZOOM)
    assert not cacher.tiles
    assert world.kept.totals() == (0, 0)
    assert world.bumps["level_build_kept_evicted_unopened"] == 1


def test_a_tile_that_left_without_a_release_is_dropped_from_the_tally(world):
    cacher = world.cacher
    world.kept.max_bytes = 2 * SIZES[3]
    getortho._run_level_job(cacher, _job(3, col=COL))
    getortho._run_level_job(cacher, _job(3, col=COL + 16))
    # Gone from the cacher by a path that keeps no tally.
    gone = next(t for t in cacher.tiles.values() if t.col == COL)
    with cacher.tc_lock:
        cacher.tiles.pop(f"{ROW}_{COL}_BI_{ZOOM}")
    getortho._run_level_job(cacher, _job(3, col=COL + 32))
    assert world.bumps["level_build_kept_stale"] == 1
    assert not KeptTiles.is_kept(gone)
    assert _kept_cols(world) == [COL + 16, COL + 32]
    assert "level_build_kept_trimmed" not in world.bumps
    gone.close()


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
    queue = _queue(cacher)
    monkeypatch.setattr(getortho, "level_build_queue", queue)
    _register(queue, 1)
    _register(queue, 2)
    assert queue.run_one() == BUILT
    assert world.built == [1]  # level 2's job is still queued
    (tile,) = cacher.tiles.values()
    assert KeptTiles.is_kept(tile)
    assert "level_build_kept_over_budget" not in world.bumps
    assert world.bumps["level_build_kept_trim_blocked"] == 1
    # The last job of the texture decides.
    assert queue.run_one() == BUILT
    assert world.built == [1, 2]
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
