"""Fewer downloads on ref1 (orthostreamxp-gap-plan.md, item 10a): a paging
prefetch that would start at level 1 starts at level 2 while level 0 is here
or the full-detail prefetch is downloading it (AO_SKIP_LEVEL1_WITH_LEVEL0=1,
off by default). The level-0 build halves level 1 from level 0. The state of
level 0 at those jobs is counted with the switch off too."""

import os
import subprocess
import sys
import types

import pytest

from autoortho import getortho

ROW, COL = 21728, 34432
INF = float("inf")


class _Cacher:
    """Opens real tiles the way TileCacher does (refs counted)."""

    def __init__(self, cache_dir):
        self.cache_dir = cache_dir
        self.tiles = {}

    def _open_tile(self, row, col, maptype, zoom):
        key = (row, col, maptype, zoom)
        tile = self.tiles.get(key)
        if tile is None:
            tile = getortho.Tile(col, row, maptype, zoom, cache_dir=self.cache_dir, max_zoom=zoom)
            self.tiles[key] = tile
        tile.refs += 1
        return tile

    def _close_tile(self, row, col, maptype, zoom):
        self.tiles[(row, col, maptype, zoom)].refs -= 1

    def close(self):
        for tile in self.tiles.values():
            tile.refs = 0
            tile.chunks.clear()
            tile.close()


class _Registry:
    def __init__(self):
        self.calls = []

    def register(self, key, level, target_zoom, due_at, chunks):
        self.calls.append((key, level, len(list(chunks))))
        return True


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "is_prefetch_runtime_allowed", lambda *a, **k: True)
    monkeypatch.setattr(getortho, "is_load_ahead_allowed", lambda *a, **k: True)
    monkeypatch.setattr(getortho, "tile_completion_tracker", None)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "prefetch_coordinator", None)
    registry = _Registry()
    monkeypatch.setattr(getortho, "level_build_queue", registry)
    submitted = []
    monkeypatch.setattr(
        getortho, "chunk_getter",
        types.SimpleNamespace(submit=lambda chunk, **kw: submitted.append(chunk) or True),
    )
    counted = {}

    def bump(key, n=1):
        counted[key] = counted.get(key, 0) + n

    def bump_many(items):
        for key, n in items.items():
            bump(key, n)

    monkeypatch.setattr(getortho, "bump", bump)
    monkeypatch.setattr(getortho, "bump_many", bump_many)
    p = getortho.SpatialPrefetcher()
    p._tile_cacher = _Cacher(str(tmp_path))
    w = types.SimpleNamespace(registry=registry, submitted=submitted, counted=counted,
                              prefetcher=p, cacher=p._tile_cacher)
    yield w
    w.cacher.close()


def _tile(world):
    """The 4096 px ZL16 texture (16 x 16 images; base level 3, ZL13)."""
    tile = world.cacher._open_tile(ROW, COL, "BI", 16)
    world.cacher._close_tile(ROW, COL, "BI", 16)
    return tile


def _level0_here(tile):
    for chunk in tile._get_chunk_grid(tile.max_zoom).ensure_all():
        chunk.data = b"jpeg"
        chunk.ready.set()


def _paging(world):
    return world.prefetcher._prefetch_tile(
        ROW, COL, 16, "BI", first_mip=1, source="paging", due_s=INF
    )


def _zooms(world):
    return {chunk.zoom for chunk in world.submitted}


# --------------------------------------------------------- the state of level 0


def test_level0_state_is_ready_only_with_every_image_here(world):
    tile = _tile(world)
    assert getortho._level0_state(tile) == "none"
    grid = tile._get_chunk_grid(tile.max_zoom)
    chunks = grid.ensure_all()
    for chunk in chunks[:-1]:
        chunk.data = b"jpeg"
        chunk.ready.set()
    assert getortho._level0_state(tile) == "none"
    chunks[-1].data = b"jpeg"
    chunks[-1].ready.set()
    assert getortho._level0_state(tile) == "ready"


def test_level0_state_is_sharp_while_the_coordinator_downloads_it(world, monkeypatch):
    tile = _tile(world)
    asked = []
    monkeypatch.setattr(
        getortho, "prefetch_coordinator",
        types.SimpleNamespace(downloads_level0_of=lambda t: asked.append(t) or True),
    )
    assert getortho._level0_state(tile) == "sharp"
    assert asked == [tile]


def test_a_failing_coordinator_probe_means_none(world, monkeypatch):
    def probe(tile):
        raise RuntimeError("boom")

    monkeypatch.setattr(
        getortho, "prefetch_coordinator", types.SimpleNamespace(downloads_level0_of=probe)
    )
    assert getortho._level0_state(_tile(world)) == "none"


# ---------------------------------------------------------------- the switch


def test_with_the_switch_off_level1_is_fetched_and_the_chance_counted(world, monkeypatch):
    monkeypatch.setattr(getortho, "_skip_level1_with_level0", False)
    tile = _tile(world)
    _level0_here(tile)
    _paging(world)
    assert 15 in _zooms(world)
    ((_key, level, chunks),) = world.registry.calls
    assert level == 1 and chunks == 64 + 16 + 4
    assert world.counted["prefetch_l1_jobs:ready"] == 1
    assert world.counted["prefetch_l1_images:ready"] == 64
    assert "level1_skipped_jobs" not in world.counted
    assert not tile._level1_skipped


@pytest.mark.parametrize("state", ["ready", "sharp"])
def test_with_the_switch_on_level1_is_left_to_level0(world, monkeypatch, state):
    monkeypatch.setattr(getortho, "_skip_level1_with_level0", True)
    tile = _tile(world)
    if state == "ready":
        _level0_here(tile)
    else:
        monkeypatch.setattr(
            getortho, "prefetch_coordinator",
            types.SimpleNamespace(downloads_level0_of=lambda t: True),
        )
    _paging(world)
    assert 15 not in _zooms(world)
    assert _zooms(world) == {14, 13}
    ((_key, level, chunks),) = world.registry.calls
    assert level == 2 and chunks == 16 + 4
    assert world.counted[f"prefetch_l1_jobs:{state}"] == 1
    assert world.counted["level1_skipped_jobs"] == 1
    assert world.counted["level1_skipped_images"] == 64
    assert tile._level1_skipped


def test_with_level0_nowhere_level1_is_fetched_even_with_the_switch_on(world, monkeypatch):
    monkeypatch.setattr(getortho, "_skip_level1_with_level0", True)
    tile = _tile(world)
    _paging(world)
    assert 15 in _zooms(world)
    assert world.counted["prefetch_l1_jobs:none"] == 1
    assert "level1_skipped_jobs" not in world.counted
    assert not tile._level1_skipped


@pytest.mark.parametrize("source", ["velocity", "dsf", "simbrief"])
def test_only_the_paging_prefetch_leaves_level1_out(world, monkeypatch, source):
    monkeypatch.setattr(getortho, "_skip_level1_with_level0", True)
    _level0_here(_tile(world))
    world.prefetcher._prefetch_tile(
        ROW, COL, 16, "BI", first_mip=1, source=source, due_s=INF
    )
    assert 15 in _zooms(world)
    assert not any(k.startswith("prefetch_l1_") for k in world.counted)


def test_a_paging_job_from_level2_is_left_alone(world, monkeypatch):
    monkeypatch.setattr(getortho, "_skip_level1_with_level0", True)
    _level0_here(_tile(world))
    world.prefetcher._prefetch_tile(
        ROW, COL, 16, "BI", first_mip=2, source="paging", due_s=INF
    )
    ((_key, level, _chunks),) = world.registry.calls
    assert level == 2
    assert not any(k.startswith("prefetch_l1_") for k in world.counted)


def test_the_flag_is_cleared_when_the_tile_is_closed(world, monkeypatch):
    monkeypatch.setattr(getortho, "_skip_level1_with_level0", True)
    tile = _tile(world)
    _level0_here(tile)
    _paging(world)
    assert tile._level1_skipped
    tile.refs = 0
    tile.close()
    world.cacher.tiles.pop((ROW, COL, "BI", 16))
    assert not tile._level1_skipped


# ------------------------------------------------------------ the default


def test_the_switch_is_off_by_default(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.abspath(getortho.__file__)))
    env = dict(os.environ)
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    for name in ("AO_SKIP_LEVEL1_WITH_LEVEL0", "AO_FALLBACK_WARM_SKIP_HELD"):
        env.pop(name, None)
    code = (
        "from autoortho import getortho as g\n"
        "print(g._skip_level1_with_level0, g._skip_held_fallback_warm)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(tmp_path), env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    # The level-1 skip is off, the fallback warm's skip (task 1) is on.
    assert result.stdout.strip().splitlines()[-1] == "False True"
