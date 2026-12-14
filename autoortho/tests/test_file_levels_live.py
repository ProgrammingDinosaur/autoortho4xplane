"""Levels a texture's cache file holds, read by live tiles and fallbacks
(orthostreamxp-gap-plan.md, round 2, item 4).

A live tile reads a level its partial cache file holds from the file, byte
for byte, instead of building it again from its images; no build replaces
it later. The lower-zoom fallbacks of finer levels paint from those levels.
A cache file holds real levels only (R23): a level left out of it, or a file
being healed, gives nothing. With both on, the images of those levels are
not kept: level stores consume them, and prefetched ones are dropped at the
end of their hold.
"""

import json
import os
import subprocess
import sys
import zlib
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from autoortho import chunk_store, dxt_upscale, getortho, prefetch_ledger, pydds
from autoortho.aopipeline import dynamic_dds_cache as ddc
from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
from autoortho.chunk_store import HOLD_DROP, ChunkStore
from autoortho.level_builder import BUILT

ROW, COL, ZOOM = 21728, 34432, 16
TILE_ID = f"{ROW}_{COL}_BI_{ZOOM}"
SIZE = 4096  # 16 x 16 chunks


def _layout():
    dds = pydds.DDS(SIZE, SIZE, dxt_format="BC1")
    return dds, {mm.idx: (mm.startpos, mm.length) for mm in dds.mipmap_list}


def _level_bytes(level, length):
    seed = zlib.crc32(f"level{level}".encode())
    return (seed.to_bytes(4, "little") * (length // 4 + 1))[:length]


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho.CFG.pydds, "format", "BC1")
    monkeypatch.setattr(getortho.CFG.pydds, "serve_from_disk", True, raising=False)
    c = DynamicDDSCache(cache_dir=str(tmp_path / "dds"), max_size_mb=0, enabled=True)
    monkeypatch.setattr(c, "_submit_maintenance", lambda fn, *a, **k: False)
    yield c
    c.close()


def _store_levels(cache, levels):
    dds, offsets = _layout()
    data = {level: _level_bytes(level, offsets[level][1]) for level in levels}
    assert cache.store_incremental(
        TILE_ID, ZOOM, ROW, COL, "BI", ZOOM, dds.header.getvalue(), dds.total_size,
        SIZE, SIZE, dds.mipMapCount, data, {level: offsets[level] for level in levels},
    ) is not False
    return dds, data


# ------------------------------------------------------------ the cache side


def test_read_levels_gives_the_file_bytes_of_the_levels_it_holds(cache):
    dds, data = _store_levels(cache, range(2, 13))
    levels, first = cache.held_levels(ROW, COL, "BI", ZOOM, ZOOM, dds.total_size)
    assert levels == frozenset(range(2, 13)) and first == 2
    got = cache.read_levels(
        ROW, COL, "BI", ZOOM, ZOOM, dds.total_size,
        {1: None, 2: None, 3: (64, 128), 4: (0, 10 ** 9)},
    )
    # Level 1 is not in the file; a part outside its level is not read.
    assert set(got) == {2, 3}
    assert got[2] == data[2]
    assert got[3] == data[3][64:192]
    dds_path, _ddm = cache._paths_for(ROW, COL, "BI", ZOOM, ZOOM)
    with open(dds_path, "rb") as f:
        raw = f.read()
    start, length = _layout()[1][2]
    assert got[2] == raw[start:start + length]


def test_levels_left_out_of_the_file_are_never_read(cache):
    # R23: a stretched level is left out of the file; the run to the last
    # level starts after it.
    dds, _data = _store_levels(cache, [2] + list(range(4, 13)))
    levels, first = cache.held_levels(ROW, COL, "BI", ZOOM, ZOOM, dds.total_size)
    assert 3 not in levels and first == 4
    assert cache.read_levels(ROW, COL, "BI", ZOOM, ZOOM, dds.total_size, {3: None}) == {}


def test_a_file_being_healed_or_of_another_size_gives_nothing(cache):
    dds, _data = _store_levels(cache, range(2, 13))
    assert cache.held_levels(ROW, COL, "BI", ZOOM, ZOOM, dds.total_size + 1) == (
        frozenset(), None)
    _dds_path, ddm_path = cache._paths_for(ROW, COL, "BI", ZOOM, ZOOM)
    with open(ddm_path) as f:
        meta = json.load(f)
    meta["needs_healing"] = True
    with open(ddm_path, "w") as f:
        json.dump(meta, f)
    assert cache.held_levels(ROW, COL, "BI", ZOOM, ZOOM, dds.total_size) == (frozenset(), None)
    assert cache.read_levels(ROW, COL, "BI", ZOOM, ZOOM, dds.total_size, {2: None}) == {}


def test_a_file_written_while_it_is_read_gives_nothing(cache, monkeypatch):
    dds, _data = _store_levels(cache, range(2, 13))
    real = os.fstat
    calls = []

    def fstat(fd):
        st = real(fd)
        calls.append(1)
        if len(calls) == 1:
            return st
        return SimpleNamespace(st_size=st.st_size, st_mtime_ns=st.st_mtime_ns + 1)

    monkeypatch.setattr(ddc.os, "fstat", fstat)
    assert cache.read_levels(ROW, COL, "BI", ZOOM, ZOOM, dds.total_size, {2: None}) == {}


# ----------------------------------------------------------- the block decoder


def test_bc1_blocks_decode_to_their_colours():
    red, blue = 0xF800, 0x001F
    # Four-colour block: index 0 red, 1 blue, 2 two-thirds red, 3 one-third.
    indices = sum(((i % 4) << (2 * i)) for i in range(16))
    block = red.to_bytes(2, "little") + blue.to_bytes(2, "little") + indices.to_bytes(4, "little")
    # Three-colour block (c0 <= c1): index 2 the mean, index 3 black.
    three = blue.to_bytes(2, "little") + red.to_bytes(2, "little") + indices.to_bytes(4, "little")
    rgba = dxt_upscale.decode_blocks_rgba(block + three, 2, 1, 8)
    assert len(rgba) == 8 * 4 * 4

    def pixel(x, y):
        at = (y * 8 + x) * 4
        return tuple(rgba[at:at + 4])

    assert pixel(0, 0) == (255, 0, 0, 255)
    assert pixel(1, 0) == (0, 0, 255, 255)
    assert pixel(2, 0) == (170, 0, 85, 255)
    assert pixel(3, 0) == (85, 0, 170, 255)
    assert pixel(4, 0) == (0, 0, 255, 255)
    assert pixel(5, 0) == (255, 0, 0, 255)
    assert pixel(6, 0) == (127, 0, 127, 255)
    assert pixel(7, 0) == (0, 0, 0, 255)
    # BC3: the colour block always has four colours (index 3 of blue, red
    # is two-thirds red), not black.
    bc3 = b"\xff" * 2 + b"\x00" * 6 + three
    assert dxt_upscale.decode_blocks_rgba(bc3, 1, 1, 16)[12:16] == bytes((170, 0, 85, 255))
    assert dxt_upscale.block_columns(block + three, 2, 1, 1, 8) == three


# ----------------------------------------------------------------- live tiles


_JPEGS = {}


def _colour_of(name):
    seed = zlib.crc32(name.encode())
    return (seed & 0xFF, (seed >> 8) & 0xFF, (seed >> 16) & 0xFF)


def _jpeg_for(path, folder):
    from autoortho.aoimage import AoImage

    name = os.path.basename(path)
    if name not in _JPEGS:
        out = folder / "one.jpg"
        AoImage.new("RGBA", (256, 256), _colour_of(name)).write_jpg(str(out))
        _JPEGS[name] = out.read_bytes()
        out.unlink()
    return _JPEGS[name]


class _Store:
    """The chunk store: the world's imagery, consumptions recorded."""

    def __init__(self, image):
        self.consumed = []
        self.image = image

    def consume(self, maptype, zoom, keys, kind=None):
        self.consumed.append((zoom, kind))
        return 0

    def put(self, *args, **kwargs):
        return True

    def get_many(self, maptype, zoom, keys, no_imagery=None):
        found = {}
        for col, row in keys:
            data = self.image(f"{col}_{row}_{zoom}_{maptype}.jpg")
            if data is not None:
                found[(col, row)] = data
        return found

    def contains_many(self, maptype, zoom, keys):
        return set(self.get_many(maptype, zoom, keys))

    def get(self, col, row, zoom, maptype):
        return self.image(f"{col}_{row}_{zoom}_{maptype}.jpg")

    def legacy_pending(self):
        return False


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Imagery for every image but those of ``world.missing`` zooms."""
    native = getortho._get_native_dds()
    if native is None or not hasattr(native, "build_all_mipmaps_native"):
        pytest.skip("native level builder not available")
    monkeypatch.setattr(getortho.CFG.pydds, "format", "BC1")
    monkeypatch.setattr(getortho.CFG.pydds, "serve_from_disk", True, raising=False)
    monkeypatch.setattr(getortho.CFG.autoortho, "native_mipmap_enabled", True, raising=False)
    monkeypatch.setattr(getortho, "season_colour_table", lambda *a: None)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    monkeypatch.setattr(getortho, "_initial_load", lambda: False)
    monkeypatch.setattr(getortho, "_persist_partial_dds", True)
    monkeypatch.setattr(getortho, "tile_completion_tracker", None)
    monkeypatch.setattr(getortho, "prefetch_coordinator", None)
    monkeypatch.setattr(getortho, "tile_ledger", prefetch_ledger.PrefetchLedger())
    monkeypatch.setattr(getortho, "_is_base_zoom", lambda zoom: int(zoom) <= 12)
    monkeypatch.setattr(getortho, "_forget_saved_images", True)
    monkeypatch.setattr(getortho, "_consumed_levels", OrderedDict())
    downloads = []
    monkeypatch.setattr(
        getortho.chunk_getter, "submit", lambda chunk, *a, **k: downloads.append(chunk)
    )
    counted = {}

    def bump(key, n=1):
        counted[key] = counted.get(key, 0) + n

    def bump_many(items):
        for key, n in items.items():
            bump(key, n)

    monkeypatch.setattr(getortho, "bump", bump)
    monkeypatch.setattr(getortho, "bump_many", bump_many)
    images = tmp_path / "images"
    images.mkdir()
    missing = set()

    def image(name):
        if int(name.split("_")[2]) in missing:
            return None
        return _jpeg_for(name, images)

    store = _Store(image)
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: store)

    def read(paths):
        found = {p: image(os.path.basename(p)) for p in paths}
        return {p: data for p, data in found.items() if data is not None}

    monkeypatch.setattr(getortho, "_batch_read_cache_files", read)
    cache = DynamicDDSCache(cache_dir=str(tmp_path / "dds"), max_size_mb=0, enabled=True)
    monkeypatch.setattr(cache, "_submit_maintenance", lambda fn, *a, **k: False)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", cache)
    tiles = []

    def tile(name):
        t = getortho.Tile(COL, ROW, "BI", ZOOM, cache_dir=str(tmp_path / name), max_zoom=ZOOM)
        tiles.append(t)
        return t

    w = SimpleNamespace(cache=cache, tile=tile, store=store, downloads=downloads,
                        missing=missing, counted=counted)
    yield w
    for t in tiles:
        t.refs = 0
        t.close()
    cache.close()


def _file_level(world, tile, level):
    dds_path, _ddm = world.cache._paths_for(ROW, COL, "BI", ZOOM, ZOOM)
    mm = tile.dds.mipmap_list[level]
    with open(dds_path, "rb") as f:
        f.seek(mm.startpos)
        return f.read(mm.length)


def _tile_level(tile, level):
    mm = tile.dds.mipmap_list[level]
    return mm.buffer.read_at(0, mm.length)


def test_a_live_tile_reads_a_held_level_from_the_file(world):
    built = world.tile("a")
    assert built.build_level_in_background(2, thread_cap=2) == BUILT
    expected = {level: _tile_level(built, level) for level in range(2, 5)}
    # The images of levels 2 and coarser are gone (consumed).
    world.missing.update({14, 13, 12})
    tile = world.tile("b")
    assert tile.get_mipmap(2)
    for level in range(2, len(tile.dds.mipmap_list)):
        assert tile.dds.mipmap_list[level].retrieved
        assert _tile_level(tile, level) == _file_level(world, tile, level)
    # The bytes from the file are those the build made.
    for level, data in expected.items():
        assert _tile_level(tile, level) == data
    assert set(range(2, len(tile.dds.mipmap_list))) <= tile._file_levels
    assert not world.downloads
    assert world.counted["live_file_level_installs_read"] == 1
    assert world.counted["live_file_level_installs_l2"] == 1
    assert world.counted["live_file_level_bytes_l2"] == len(expected[2])


def test_a_read_of_part_of_a_held_level_serves_the_file_bytes(world):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    world.missing.update({14, 13, 12})
    tile = world.tile("b")
    mm = tile.dds.mipmap_list[2]
    data = tile.read_dds_bytes(mm.startpos + 8192, 16384)
    assert data == _file_level(world, tile, 2)[8192:8192 + 16384]
    # The level came in whole, not a few rows at a time.
    assert mm.retrieved and 2 in tile._file_levels
    assert not world.downloads


def test_a_level_read_from_the_file_is_never_rebuilt(world):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    tile = world.tile("b")
    assert tile.get_mipmap(3)
    from_file = {level: _tile_level(tile, level) for level in range(3, 5)}
    # Level 2 is read from the file too; build level 1 from its images.
    assert tile.build_level_in_background(1, thread_cap=2) == BUILT
    assert world.counted.get("native_mipmap_chain_ends_at_file_levels", 0) >= 1
    for level, data in from_file.items():
        assert _tile_level(tile, level) == data
        assert _tile_level(tile, level) == _file_level(world, tile, level)
    assert _tile_level(tile, 2) == _file_level(world, tile, 2)
    # A whole prebuilt texture installed later leaves them too.
    junk = b"\x01" * tile.dds.total_size
    with tile._dds_write_lock:
        tile._install_prebuilt_mipmaps(junk, None)
    for level, data in from_file.items():
        assert _tile_level(tile, level) == data
    assert world.counted["prebuilt_file_levels_kept"] >= 2


def test_a_level_left_out_of_the_file_is_built_from_its_images(world):
    built = world.tile("a")
    assert built.build_level_in_background(2, thread_cap=2) == BUILT
    # Rewrite the entry as if level 3 had been stretched and left out (R23).
    world.cache.invalidate(TILE_ID, ZOOM)
    offsets = {mm.idx: (mm.startpos, mm.length) for mm in built.dds.mipmap_list}
    levels = [2] + list(range(4, len(built.dds.mipmap_list)))
    world.cache.store_incremental(
        TILE_ID, ZOOM, ROW, COL, "BI", ZOOM, built.dds.header.getvalue(),
        built.dds.total_size, SIZE, SIZE, built.dds.mipMapCount,
        {level: _tile_level(built, level) for level in levels},
        {level: offsets[level] for level in levels},
    )
    tile = world.tile("b")
    assert tile.get_mipmap(3)
    assert 3 not in tile._file_levels
    assert world.counted.get("live_file_level_installs_l3", 0) == 0
    # Built from its images: the real level, not the file's zeros.
    assert _tile_level(tile, 3) == _tile_level(built, 3)
    assert tile.get_mipmap(2)
    assert 2 in tile._file_levels and 3 not in tile._file_levels


def test_a_file_being_healed_gives_no_level(world):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    _dds_path, ddm_path = world.cache._paths_for(ROW, COL, "BI", ZOOM, ZOOM)
    with open(ddm_path) as f:
        meta = json.load(f)
    meta["needs_healing"] = True
    with open(ddm_path, "w") as f:
        json.dump(meta, f)
    tile = world.tile("b")
    assert tile.get_mipmap(2)
    assert not tile._file_levels


def test_with_the_switch_off_a_live_tile_builds_the_level(world, monkeypatch):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    monkeypatch.setattr(getortho, "_file_levels_live", False)
    tile = world.tile("b")
    assert tile.get_mipmap(2)
    assert not tile._file_levels


# ------------------------------------------------------------------ fallbacks


def _resolver_image(tile, col, row):
    resolver = tile._new_fallback_resolver(1)
    try:
        img = resolver.lower_zoom_image(col, row, ZOOM, 0)
        return img.tobytes() if img is not None else None
    finally:
        resolver.close()


def _close(pixel, colour, tolerance=12):
    return all(abs(int(a) - int(b)) <= tolerance for a, b in zip(pixel, colour))


def test_level0_fallbacks_paint_from_the_file_level(world):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    # Level 1's images were never fetched, level 2's were consumed.
    world.missing.update({15, 14})
    tile = world.tile("b")
    col, row = COL + 5, ROW + 7
    rgba = _resolver_image(tile, col, row)
    assert rgba is not None and len(rgba) == 256 * 256 * 4
    colour = _colour_of(f"{col >> 2}_{row >> 2}_14_BI.jpg")
    for at in (0, 128 * 1024 + 512, len(rgba) - 4):
        assert _close(rgba[at:at + 3], colour)
    assert world.counted["fallback_painted_from_file_level"] == 1
    assert world.counted["fallback_painted_from_file_level_l2"] == 1
    assert world.counted["fallback_file_level_band_reads"] == 1
    # The tile did not take the level in: a fallback reads the rows it needs.
    assert not tile._file_levels


def test_fallbacks_of_one_row_read_the_file_once(world):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    world.missing.update({15, 14})
    tile = world.tile("b")
    resolver = tile._new_fallback_resolver(1)
    try:
        for col in range(COL, COL + 8):
            assert resolver.lower_zoom_image(col, ROW + 2, ZOOM, 0) is not None
    finally:
        resolver.close()
    assert world.counted["fallback_painted_from_file_level"] == 8
    assert world.counted["fallback_file_level_band_reads"] == 1


def test_a_fallback_paints_from_a_level_the_tile_holds(world):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    world.missing.update({15, 14})
    tile = world.tile("b")
    assert tile.get_mipmap(2)
    assert _resolver_image(tile, COL + 1, ROW + 1) is not None
    assert world.counted["fallback_painted_from_file_level_l2"] == 1
    assert "fallback_file_level_band_reads" not in world.counted


def test_a_painted_level_in_memory_is_never_a_fallback_source(world):
    # Level 2 built from images, then counted as painted (green: it holds
    # missing colour), as a build with holes leaves it; no cache file.
    tile = world.tile("b")
    assert tile.get_mipmap(2)
    world.cache.invalidate(TILE_ID, ZOOM)
    tile.imgs.clear()
    world.missing.update({15, 14, 13})
    # Real, it is a source.
    assert _resolver_image(tile, COL + 1, ROW + 1) is not None
    assert world.counted["fallback_painted_from_memory_level_l2"] == 1
    # Painted, it is not.
    tile._green_mipmaps.add(2)
    _resolver_image(tile, COL + 1, ROW + 1)
    assert world.counted["fallback_painted_from_memory_level_l2"] == 1
    assert "fallback_painted_from_file_level" not in world.counted


def test_with_the_switch_off_fallbacks_paint_from_images(world, monkeypatch):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    world.missing.update({15, 14})
    monkeypatch.setattr(getortho, "_file_level_fallbacks", False)
    tile = world.tile("b")
    col, row = COL + 5, ROW + 7
    rgba = _resolver_image(tile, col, row)
    colour = _colour_of(f"{col >> 3}_{row >> 3}_13_BI.jpg")
    assert rgba is not None and _close(rgba[0:3], colour)
    assert world.counted["fallback_painted_from_image_l3"] == 1
    assert "fallback_painted_from_file_level" not in world.counted


# ----------------------------------- consumed images, needed again downloaded


def test_a_level0_build_needs_no_image_of_the_levels_the_file_holds(world):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    world.missing.update({14, 13, 12})
    tile = world.tile("b")
    assert tile.get_mipmap(0)
    assert not [chunk for chunk in world.downloads if chunk.zoom <= 14]
    for level in range(2, len(tile.dds.mipmap_list)):
        assert _tile_level(tile, level) == _file_level(world, tile, level)
    assert world.counted["live_file_level_installs_build"] == 1
    assert world.counted["native_mipmap_chain_ends_at_file_levels"] == 1


def test_consumed_images_are_downloaded_again_only_without_the_file(world):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    assert [zoom for zoom, _kind in world.store.consumed] == [14, 13]
    world.missing.update({14, 13})
    # With the file: no image is needed.
    reader = world.tile("b")
    assert reader.get_mipmap(2) and not world.downloads
    # The file is dropped: the next live build of level 2 needs the images
    # consumed and downloads them (dl_redownload_* counts them, see
    # test_download_counters.py), and its level store keeps them now.
    world.cache.invalidate(TILE_ID, ZOOM)
    again = world.tile("c")
    again.get_mipmap(2, time_budget=getortho.TimeBudget(0.2))
    assert {chunk.zoom for chunk in world.downloads} >= {14}
    world.missing.clear()
    third = world.tile("d")
    assert third.build_level_in_background(2, thread_cap=2) == BUILT
    assert [zoom for zoom, _kind in world.store.consumed] == [14, 13]
    assert world.counted["saved_level_images_not_consumed_again"] == 16 + 4


# ------------------------------------------------- held images, at hold end


class _Cache:
    def __init__(self, first):
        self.first = first

    def held_levels(self, row, col, maptype, tilename_zoom, max_zoom, expected_size=None):
        if self.first is None:
            return frozenset(), None
        return frozenset(range(self.first, 13)), self.first

    def finest_level(self, row, col, maptype, tilename_zoom, max_zoom):
        return self.first


@pytest.fixture
def verdicts(monkeypatch):
    cacher = SimpleNamespace(
        tiles=OrderedDict(),
        _get_target_zoom_level=lambda zoom, row=None, col=None: ZOOM,
    )
    monkeypatch.setattr(getortho, "spatial_prefetcher", SimpleNamespace(_tile_cacher=cacher))
    monkeypatch.setattr(getortho, "tile_completion_tracker", None)
    monkeypatch.setattr(getortho, "background_dds_builder", None)
    monkeypatch.setattr(getortho, "level_build_queue", None)
    monkeypatch.setattr(getortho, "tile_ledger", prefetch_ledger.PrefetchLedger())
    monkeypatch.setattr(getortho, "_terrain_lookups", [])
    monkeypatch.setattr(getortho, "disk_budget_manager", None)
    monkeypatch.setattr(getortho, "_is_base_zoom", lambda zoom: int(zoom) <= 12)
    monkeypatch.setattr(getortho, "_forget_saved_images", True)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Cache(2))
    return cacher


def test_a_prefetched_image_of_a_level_the_file_holds_is_dropped(verdicts, monkeypatch):
    in_progress = getortho._texture_in_progress
    assert in_progress((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL
    # Level 1 is not in the file: the texture is partly built, kept.
    assert in_progress((TILE_ID, 15)) is True
    # The base zoom: never dropped this way.
    assert in_progress((TILE_ID, 12)) is True
    # Even while X-Plane has the texture open.
    verdicts.tiles[TILE_ID] = SimpleNamespace(refs=1)
    assert in_progress((TILE_ID, 13)) is chunk_store.DROP_SAVED_LEVEL
    assert in_progress(TILE_ID) is True  # an owner without its zoom


def test_protected_or_shared_images_of_a_held_level_stay(verdicts, monkeypatch):
    in_progress = getortho._texture_in_progress
    monkeypatch.setattr(getortho, "disk_budget_manager", SimpleNamespace(
        protect_jpeg=lambda name: name.startswith(f"{COL >> 2}_{ROW >> 2}_14_")))
    assert in_progress((TILE_ID, 14)) is True
    monkeypatch.setattr(getortho, "disk_budget_manager", None)
    monkeypatch.setattr(getortho, "_terrain_lookups", [SimpleNamespace(is_ready=False)])
    assert in_progress((TILE_ID, 14)) is True
    monkeypatch.setattr(getortho, "_terrain_lookups", [])
    monkeypatch.setattr(getortho.CFG.autoortho, "max_zoom_mode", "dynamic", raising=False)
    assert in_progress((TILE_ID, 14)) is True
    monkeypatch.setattr(getortho.CFG.autoortho, "max_zoom_mode", "fixed", raising=False)
    monkeypatch.setattr(getortho, "_consume_level_images", False)
    assert in_progress((TILE_ID, 14)) is True
    monkeypatch.setattr(getortho, "_consume_level_images", True)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Cache(None))
    assert in_progress((TILE_ID, 14)) is False  # no file: dropped as before


def test_the_store_counts_images_dropped_for_a_saved_level(tmp_path):
    now = [1000.0]
    store = ChunkStore(str(tmp_path), batch_seconds=0.01, clock=lambda: now[0])
    try:
        store.set_write_policy(
            delay_s=60.0, max_pending_bytes=1_000_000,
            keep_predicate=lambda owner: (
                chunk_store.DROP_SAVED_LEVEL if owner[1] == 14 else False
            ),
        )
        data = b"\xff\xd8\xff" + b"x" * 97
        store.put(1, 1, 14, "BI", data, hold=HOLD_DROP, owner=(TILE_ID, 14))
        store.put(2, 2, 15, "BI", data, hold=HOLD_DROP, owner=(TILE_ID, 15))
        now[0] += 61
        store.release_due()
        assert store.flush()
        assert store.stats["writes_dropped_unconsumed"] == 2
        assert store.stats["writes_dropped_saved_level"] == 1
        assert store.stats["bytes_dropped_saved_level"] == len(data)
        assert not list(store.iter_chunks())
    finally:
        store.close()


def test_level_store_consumes_are_counted_apart(tmp_path):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01)
    try:
        data = b"\xff\xd8\xff" + b"y" * 97
        store.put(1, 1, 14, "BI", data)
        store.put(2, 2, 14, "BI", data)
        assert store.flush()
        store.consume("BI", 14, [(1, 1)], kind="level")
        store.consume("BI", 14, [(2, 2)])
        assert store.flush()
        assert store.stats["rows_deleted_on_consume"] == 2
        assert store.stats["rows_deleted_on_consume_level"] == 1
        assert store.stats["bytes_deleted_on_consume_level"] == len(data)
        assert store.stats["consumes_level"] == 1
    finally:
        store.close()


def test_the_hold_owner_names_the_image_zoom():
    chunk = SimpleNamespace(tile_id=TILE_ID, zoom=14)
    assert getortho.Chunk._store_hold_owner(chunk) == (TILE_ID, 14)
    assert getortho.Chunk._store_hold_owner(SimpleNamespace(tile_id=None, zoom=14)) is None


def test_the_chunks_base_predicate_is_the_base_zoom(monkeypatch):
    """One rule for both (item 6 owns it): a chunk is a base image when its
    zoom is a base zoom, so consumption and the store never disagree."""
    monkeypatch.setattr(getortho, "_is_base_zoom", lambda zoom: int(zoom) == 11)

    class _Zoom:
        def __init__(self, zoom):
            self.zoom = zoom

    assert getortho.Chunk._is_base_chunk(_Zoom(11))
    assert not getortho.Chunk._is_base_chunk(_Zoom(13))


# ---------------------------------------------------------------- the switches

_SWITCHES = ("AO_FILE_LEVELS", "AO_FILE_LEVEL_FALLBACKS", "AO_CONSUME_LEVEL_IMAGES")


def _switch_state(tmp_path, **values):
    root = os.path.dirname(os.path.dirname(os.path.abspath(getortho.__file__)))
    env = dict(os.environ)
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    for name in _SWITCHES:
        env.pop(name, None)
    env.update(values)
    code = (
        "from autoortho import getortho as g\n"
        "print(g._file_levels_live, g._file_level_fallbacks, g._consume_level_images)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(tmp_path), env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip().splitlines()[-1]


def test_the_switches_are_on_by_default_and_each_turns_the_later_ones_off(tmp_path):
    assert _switch_state(tmp_path) == "True True True"
    assert _switch_state(tmp_path, AO_CONSUME_LEVEL_IMAGES="0") == "True True False"
    # Images are consumed only while something reads the file's levels.
    assert _switch_state(tmp_path, AO_FILE_LEVEL_FALLBACKS="0") == "True False False"
    assert _switch_state(tmp_path, AO_FILE_LEVELS="off") == "False False False"
