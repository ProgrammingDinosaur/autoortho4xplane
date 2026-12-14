"""The load-ahead fetches a texture's load level, which follows its width
(orthostreamxp-gap-plan.md, "Load level by texture width")."""

import os
import sys
import types

import pytest

from autoortho import getortho, paging_model

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "tools", "bench"))

import scorecard  # noqa: E402

ROW, COL = 21728, 34432


def _dds_size(width, block=8):
    size, w = 128, width
    while w >= 1:
        size += max(1, (w * w) >> 4) * block
        w >>= 1
    return size


def _level_holding(levels, position):
    for level in levels:
        if level.startpos <= position < level.endpos:
            return level.idx
    return None


# ------------------------------------------------------------ the level


@pytest.mark.parametrize("max_mipmap, level", [(5, 4), (4, 3), (3, 2), (2, 1), (1, 1), (6, 4)])
def test_load_level_by_level_count(max_mipmap, level):
    assert paging_model.load_level(max_mipmap) == level


@pytest.mark.parametrize("width, level", [(8192, 4), (4096, 3), (2048, 2), (1024, 1)])
def test_the_files_last_64_kb_lie_in_the_load_level(width, level):
    """Windows reads the last 16 pages of the file with X-Plane's load read
    (R20): they lie in the 512 px level of a BC1 texture, by the same level
    table the scorecard uses."""
    size = _dds_size(width)
    levels = scorecard.dds_levels(size)
    assert levels is not None and scorecard.dds_width(size) == width
    assert _level_holding(levels, size - 65536) == level
    # Counted in whole 4 KB pages from the end of the file, too.
    assert _level_holding(levels, -(-size // 4096) * 4096 - 65536) == level
    assert paging_model.load_level_for_width(width) == level


@pytest.mark.parametrize("width, level", [(8192, 4), (4096, 4), (2048, 3)])
def test_bc3_tail_lies_one_level_coarser(width, level):
    size = _dds_size(width, block=16)
    tail = _level_holding(scorecard.dds_levels(size), size - 65536)
    assert min(tail, paging_model.BASE_LEVEL) == level
    assert paging_model.load_level_for_width(width, block_bytes=16) == level


# ------------------------------------------------------------ _prefetch_tile


class _Cacher:
    """Opens real tiles the way TileCacher does (refs counted)."""

    def __init__(self, cache_dir, max_zoom_for=None):
        self.cache_dir = cache_dir
        self.tiles = {}
        self.max_zoom_for = max_zoom_for or (lambda zoom: zoom)

    def _open_tile(self, row, col, maptype, zoom):
        key = (row, col, maptype, zoom)
        tile = self.tiles.get(key)
        if tile is None:
            tile = getortho.Tile(col, row, maptype, zoom, cache_dir=self.cache_dir,
                                 max_zoom=self.max_zoom_for(zoom))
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
    registry = _Registry()
    monkeypatch.setattr(getortho, "level_build_queue", registry)
    submitted = []
    monkeypatch.setattr(
        getortho, "chunk_getter",
        types.SimpleNamespace(submit=lambda chunk, **kw: submitted.append(chunk) or True),
    )
    bumps = []
    monkeypatch.setattr(getortho, "bump", lambda key, n=1: bumps.append(key))
    w = types.SimpleNamespace(registry=registry, submitted=submitted, bumps=bumps)

    def prefetcher(max_zoom_for=None):
        p = getortho.SpatialPrefetcher()
        p._tile_cacher = _Cacher(str(tmp_path), max_zoom_for)
        w.cacher = p._tile_cacher
        return p

    w.prefetcher = prefetcher
    yield w
    if hasattr(w, "cacher"):
        w.cacher.close()


def test_a_4096_px_texture_from_the_ter_load_ahead_gets_level_3(world):
    p = world.prefetcher()
    submitted, complete = p._prefetch_tile(ROW, COL, 16, "BI", first_mip=4, source="ter",
                                           imminent=True)
    # ZL13 only: level 3 is this texture's base level, level 4 is halved
    # from it (getortho._base_level), so no ZL12 image is fetched.
    assert complete and submitted == 4
    assert world.registry.calls == [((ROW, COL, "BI", 16), 3, 4)]
    assert "load_ahead_level_3" in world.bumps


def test_an_8192_px_texture_still_gets_level_4(world):
    p = world.prefetcher(max_zoom_for=lambda zoom: zoom + 1)
    p._prefetch_tile(ROW, COL, 16, "BI", first_mip=4, source="ter", imminent=True)
    ((_key, level, chunks),) = world.registry.calls
    assert level == 4 and chunks == 4  # ZL13; level 5 is halved from it
    assert "load_ahead_level_4" in world.bumps


def test_a_2048_px_texture_gets_level_2(world):
    p = world.prefetcher(max_zoom_for=lambda zoom: zoom - 1)
    p._prefetch_tile(ROW, COL, 16, "BI", first_mip=4, source="dsf", due_s=float("inf"))
    ((_key, level, _chunks),) = world.registry.calls
    assert level == 2
    assert "load_ahead_level_2" in world.bumps


def test_a_finer_level_asked_is_kept(world):
    p = world.prefetcher()
    p._prefetch_tile(ROW, COL, 16, "BI", first_mip=2, source="dsf", due_s=float("inf"))
    ((_key, level, chunks),) = world.registry.calls
    assert level == 2 and chunks == 16 + 4


def test_the_start_focus_source_is_capped_too(world):
    p = world.prefetcher(max_zoom_for=lambda zoom: zoom - 1)  # 2048 px
    p._prefetch_tile(ROW, COL, 16, "BI", first_mip=3, source="start", imminent=True)
    ((_key, level, _chunks),) = world.registry.calls
    assert level == 2


@pytest.mark.parametrize("source", ["velocity", "paging", "simbrief"])
def test_other_sources_are_unchanged(world, source):
    p = world.prefetcher()
    p._prefetch_tile(ROW, COL, 16, "BI", first_mip=4, source=source)
    ((_key, level, chunks),) = world.registry.calls
    # Level 4 of a 4096 px texture is halved from its base level 3
    # (getortho._base_level), so these fetch the base: not a load level.
    assert level == 3 and chunks == 4
    assert not any(b.startswith("load_ahead_level_") for b in world.bumps)


def test_full_detail_dsf_prefetch_is_not_counted_as_a_load_level(world):
    p = world.prefetcher()
    p._prefetch_tile(ROW, COL, 16, "BI", max_chunks=3, source="dsf")
    assert not any(b.startswith("load_ahead_level_") for b in world.bumps)
