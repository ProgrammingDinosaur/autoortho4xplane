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
import time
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

    def get_many(self, maptype, zoom, keys, no_imagery=None, trust_missed=False):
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
    # The shipped base: ZL13 and coarser kept (_is_base_zoom, item 6); the
    # base level of this 4096 px ZL16 texture is level 3 (four ZL13 images).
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

    def tile(name, target=ZOOM):
        t = getortho.Tile(COL, ROW, "BI", ZOOM, cache_dir=str(tmp_path / name), max_zoom=target)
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


# ------------------------------------------- the base and the levels after it


def _hold(tile, levels):
    """Claim ``levels`` as another whole build would."""
    held = []
    for level in levels:
        coordinator = tile._get_mipmap_build_coordinator(level)
        action, revision = coordinator.begin_full(time.monotonic())
        assert action == "build"
        held.append((coordinator, revision))
    return held


def _let_go(held):
    for coordinator, revision in held:
        coordinator.finish_full(revision, False)


def _rewrite_file(world, built, levels):
    """The texture's cache file, holding ``levels`` of ``built`` only."""
    world.cache.invalidate(TILE_ID, ZOOM)
    offsets = {mm.idx: (mm.startpos, mm.length) for mm in built.dds.mipmap_list}
    levels = list(levels)
    world.cache.store_incremental(
        TILE_ID, ZOOM, ROW, COL, "BI", ZOOM, built.dds.header.getvalue(),
        built.dds.total_size, SIZE, SIZE, built.dds.mipMapCount,
        {level: _tile_level(built, level) for level in levels},
        {level: offsets[level] for level in levels},
    )


def test_the_base_goes_in_only_with_the_levels_after_it(world):
    # From the reviewer's test_review_r2a.py: the base read from the file
    # alone left the levels after it unbuilt for the whole open.
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    world.missing.update({14, 13, 12})  # their images were consumed
    tile = world.tile("b")
    base = tile.base_mipmap
    last = len(tile.dds.mipmap_list) - 1
    assert base == 3
    held = _hold(tile, range(base + 1, last + 1))
    # Another build holds the levels after the base: the base stays out.
    assert not tile._install_file_levels(base)
    assert not tile.dds.mipmap_list[base].retrieved
    # A read of level 2 takes level 2 alone, which nothing else builds.
    assert tile._install_file_levels(2)
    assert tile._file_levels == {2}
    _let_go(held)
    assert world.counted["live_file_level_group_left_out"] >= 2
    # Let go: the whole group goes in.
    assert tile._install_file_levels(base)
    assert tile._file_levels == set(range(2, last + 1))
    for level in range(base, last + 1):
        assert _tile_level(tile, level) == _file_level(world, tile, level)
    assert not world.downloads


def test_a_level_after_the_base_taken_meanwhile_keeps_the_group_out(world, monkeypatch):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    tile = world.tile("b")
    base = tile.base_mipmap
    last = len(tile.dds.mipmap_list) - 1
    held = _hold(tile, [last])
    # The other build claims its level after the look at the coordinators.
    monkeypatch.setattr(tile, "_coordinator_busy", lambda level: False)
    assert not tile._install_file_levels(base)
    assert not any(tile.dds.mipmap_list[i].retrieved for i in range(base, last + 1))
    # The base's claim was let go: a build of it is not kept waiting.
    coordinator = tile._get_mipmap_build_coordinator(base)
    assert coordinator.state == getortho.MipmapBuildCoordinator.IDLE
    _let_go(held)
    assert tile._install_file_levels(base)


@pytest.mark.parametrize("damage", ["missing", "short"])
def test_a_group_the_file_read_does_not_give_whole_stays_out(world, monkeypatch, damage):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    tile = world.tile("b")
    last = len(tile.dds.mipmap_list) - 1
    real = world.cache.read_levels

    def read_levels(*args, **kwargs):
        data = real(*args, **kwargs)
        if damage == "missing":
            data.pop(last, None)
        else:
            data[tile.base_mipmap] = data[tile.base_mipmap][:-8]
        return data

    monkeypatch.setattr(world.cache, "read_levels", read_levels)
    assert tile._install_file_levels(2)
    # Level 2 goes in; the base and the levels after it all stay out.
    assert tile._file_levels == {2}
    assert not any(tile.dds.mipmap_list[i].retrieved for i in range(3, last + 1))
    for level in range(3, last + 1):
        coordinator = tile._get_mipmap_build_coordinator(level)
        assert coordinator.state == getortho.MipmapBuildCoordinator.IDLE
    monkeypatch.setattr(world.cache, "read_levels", real)
    assert tile.get_mipmap(3)
    assert tile._file_levels == set(range(2, last + 1))


def _base_alone(world, name):
    """A tile whose base level is there and the levels after it not, with
    no cache file and no images of the base: nothing would build them."""
    built = world.tile("built-" + name)
    assert built.build_level_in_background(2, thread_cap=2) == BUILT
    tile = world.tile(name)
    base = tile.base_mipmap
    last = len(tile.dds.mipmap_list) - 1
    expected = {level: _tile_level(built, level) for level in range(base, last + 1)}
    world.cache.invalidate(TILE_ID, ZOOM)
    world.missing.update({14, 13, 12})
    with tile._dds_write_lock:
        tile.dds.replace_mipmap_dense(base, expected[base])
    coordinator = tile._get_mipmap_build_coordinator(base)
    action, revision = coordinator.begin_full(time.monotonic())
    coordinator.finish_full(revision, True)
    return tile, expected


def _mean_colour(data, level):
    width = SIZE >> level
    rgba = dxt_upscale.decode_blocks_rgba(data, width // 4, width // 4, 8)
    pixels = len(rgba) // 4
    return [sum(rgba[channel::4]) / pixels for channel in range(3)]


@pytest.mark.parametrize("read", ["whole", "part"])
def test_levels_after_a_base_alone_are_halved_from_it(world, read):
    tile, expected = _base_alone(world, "b")
    base = tile.base_mipmap
    last = len(tile.dds.mipmap_list) - 1
    coarser = base + 1
    mm = tile.dds.mipmap_list[coarser]
    if read == "whole":
        assert tile.get_mipmap(coarser)
    else:
        assert tile.get_bytes(mm.startpos, mm.length // 2)
    assert all(tile.dds.mipmap_list[i].retrieved for i in range(base, last + 1))
    assert world.counted["coarser_levels_halved_from_base"] == last - base
    assert not world.downloads
    # The base's pixels, halved: not filler. (The built tile's own coarser
    # levels came from the ZL12 image on disk, a colour of its own here.)
    data = _tile_level(tile, coarser)
    assert len({data[i:i + 8] for i in range(0, len(data), 8)}) > 1
    for got, want in zip(_mean_colour(data, coarser), _mean_colour(expected[base], base)):
        assert abs(got - want) < 6
    # The base itself is left as it was.
    assert _tile_level(tile, base) == expected[base]


@pytest.mark.parametrize("native", [True, False])
def test_an_old_cache_file_is_read_from_its_one_image_level_on(world, monkeypatch, native):
    # A cache file of before 3.6.0 holds the levels from the one ZL12 image
    # (level 4 of this texture, under the base) to the last.
    built = world.tile("a")
    assert built.build_level_in_background(2, thread_cap=2) == BUILT
    last = len(built.dds.mipmap_list) - 1
    _rewrite_file(world, built, range(4, last + 1))
    world.missing.add(12)
    tile = world.tile("b")
    assert tile.base_mipmap == 3
    if not native:
        monkeypatch.setattr(tile, "_try_native_mipmap_build", lambda *a, **k: False)
    assert tile.get_mipmap(4)
    assert tile._file_levels == set(range(4, last + 1))
    assert world.counted["live_file_level_installs_l4"] == 1
    # A later build of the base leaves them.
    assert tile.get_mipmap(3)
    assert tile.dds.mipmap_list[3].retrieved
    for level in range(4, last + 1):
        assert _tile_level(tile, level) == _file_level(world, tile, level)
    assert not world.downloads


# --------------------------------------------- builds racing the file levels


def test_a_row_build_does_not_commit_over_a_level_from_the_file(world, monkeypatch):
    assert world.tile("a").build_level_in_background(1, thread_cap=2) == BUILT
    tile = world.tile("b")
    install = tile._install_file_levels
    # The read's own look at the file misses it (it came in just after).
    monkeypatch.setattr(tile, "_install_file_levels", lambda *a, **k: False)
    coordinator = tile._get_mipmap_build_coordinator(1)
    check = coordinator.can_commit_partial
    asked = []

    def can_commit_partial(revision):
        answer = check(revision)
        asked.append(answer)
        if len(asked) == 1:
            assert install(1)  # the file's level 1 goes in meanwhile
        return answer

    monkeypatch.setattr(coordinator, "can_commit_partial", can_commit_partial)
    mm = tile.dds.mipmap_list[1]
    assert not tile._whole_level_first_read(1)
    assert tile.get_bytes(mm.startpos, 65536)
    assert asked[0] is True and asked[1:] == [False]
    assert mm.retrieved and 1 in tile._file_levels
    assert _tile_level(tile, 1) == _file_level(world, tile, 1)
    assert world.counted["partial_rows_dropped_for_whole_level"] == 1


def test_a_background_build_takes_the_file_levels_not_their_images(world, monkeypatch):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    last = len(world.tile("a").dds.mipmap_list) - 1
    tile = world.tile("b")
    before = {level: _file_level(world, tile, level) for level in range(2, last + 1)}
    # The images of levels 2 and the base were consumed (the base's are
    # kept in a flight: gone here, to show neither is asked for).
    world.missing.update({14, 13})
    assert tile.get_img(0, maxwait=5) is not None  # the chunks of level 0
    asked = []
    get_img = tile.get_img
    monkeypatch.setattr(
        tile, "get_img", lambda mipmap, *a, **k: asked.append(mipmap) or get_img(mipmap, *a, **k)
    )
    monkeypatch.setattr(getortho, "get_pipeline_mode", lambda: getortho.PIPELINE_MODE_PYTHON)
    monkeypatch.setattr(getortho.CFG.autoortho, "streaming_builder_enabled", False, raising=False)
    monkeypatch.setattr(getortho, "_defer_background_build_if_live", lambda tile=None: None)
    builder = getortho.BackgroundDDSBuilder(dds_cache=world.cache)
    builder._build_tile_dds(tile)
    assert asked == [0, 1]
    assert not [chunk for chunk in world.downloads if chunk.zoom in (14, 13)]
    assert world.counted["prebuild_file_levels"] == last - 1
    assert world.counted["prebuilt_dds_builds"] == 1
    # The whole file now, its levels from the old one byte for byte.
    for level, data in before.items():
        assert _file_level(world, tile, level) == data


def test_the_levels_a_file_holds_are_looked_up_once_a_while(world, monkeypatch):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    tile = world.tile("b")
    lookups = []
    real = world.cache.held_levels
    monkeypatch.setattr(
        world.cache, "held_levels", lambda *a, **k: lookups.append(1) or real(*a, **k)
    )
    for _ in range(5):
        held, _first = tile._file_held_levels()
    assert 2 in held and len(lookups) == 1
    # A store writes the texture's file: looked up again.
    getortho._forget_file_held(tile)
    tile._file_held_levels()
    assert len(lookups) == 2
    # And once the time is up.
    levels, first, _until = tile._file_held_cache
    tile._file_held_cache = (levels, first, 0.0)
    tile._file_held_levels()
    assert len(lookups) == 3
    # An answer out of date reads nothing, and is dropped.
    world.cache.invalidate(TILE_ID, ZOOM)
    assert not tile._install_file_levels(2)
    assert tile._file_held_cache is None
    assert not tile.dds.mipmap_list[2].retrieved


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


# ------------------------------------- the fallback warm, with a level in hand
# A live level-0 read that must wait warms the fallback level (level 2, ZL14
# here). Its images were consumed by the level's store, so the warm fetched
# them again (ref1, round 2: 16,108 refetches, 311 MB). With a real level
# from 1 to 2 in the tile or its file, the fallbacks paint from that level.


def _warm(tile, monkeypatch):
    monkeypatch.setattr(tile, "get_fallback_level", lambda: 1)
    tile._is_live = True
    return tile._warm_fallback_mipmap_chunks()


def _fetched(world, zoom):
    return [chunk for chunk in world.downloads if chunk.zoom == zoom]


def test_the_fallback_warm_fetches_nothing_the_file_holds(world, monkeypatch):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    # Level 1's images were never fetched, level 2's were consumed by its store.
    world.missing.update({15, 14})
    tile = world.tile("b")
    _warm(tile, monkeypatch)
    assert not _fetched(world, 14)
    assert world.counted["fallback_warm_skipped_file"] == 1
    assert world.counted["fallback_warm_skipped_images"] == 16
    # Asked again: still nothing fetched, counted once per tile.
    _warm(tile, monkeypatch)
    assert not world.downloads
    assert world.counted["fallback_warm_skipped_file"] == 1
    # And a chunk that misses its deadline paints from the file's level 2.
    col, row = COL + 5, ROW + 7
    rgba = _resolver_image(tile, col, row)
    assert rgba is not None
    assert _close(rgba[0:3], _colour_of(f"{col >> 2}_{row >> 2}_14_BI.jpg"))
    assert world.counted["fallback_painted_from_file_level_l2"] == 1


def test_the_fallback_warm_runs_when_the_file_lost_the_level(world, monkeypatch):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    world.missing.update({14})
    world.cache.invalidate(TILE_ID, ZOOM)
    tile = world.tile("b")
    _warm(tile, monkeypatch)
    assert len(_fetched(world, 14)) == 16
    assert not any(k.startswith("fallback_warm_skipped") for k in world.counted)


@pytest.mark.parametrize("painted", [False, True])
def test_a_real_level_in_the_tile_leaves_the_warm_out(world, monkeypatch, painted):
    world.missing.update({14})
    tile = world.tile("b")
    # Level 1, finer than the warm's level 2, built (no cache file).
    level = tile.dds.mipmap_list[1]
    tile.dds.replace_mipmap_dense(1, b"\0" * level.length)
    if painted:
        tile._green_mipmaps.add(1)
    _warm(tile, monkeypatch)
    if painted:
        # A painted level is no fallback source: the warm runs.
        assert len(_fetched(world, 14)) == 16
        assert "fallback_warm_skipped_memory" not in world.counted
    else:
        assert not _fetched(world, 14)
        assert world.counted["fallback_warm_skipped_memory"] == 1


@pytest.mark.parametrize("switch", ["_skip_held_fallback_warm", "_file_level_fallbacks"])
def test_with_a_switch_off_the_warm_fetches_the_held_level(world, monkeypatch, switch):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    world.missing.update({14})
    monkeypatch.setattr(getortho, switch, False)
    tile = world.tile("b")
    _warm(tile, monkeypatch)
    assert len(_fetched(world, 14)) == 16
    assert not any(k.startswith("fallback_warm_skipped") for k in world.counted)


# A paging prefetch left level 1 to level 0 (item 10a, test_fewer_downloads.py)
# and X-Plane read level 1 first: the read fetches the images, counted.


@pytest.mark.parametrize("skipped", [True, False])
def test_a_level1_read_after_the_level1_skip_counts_its_downloads(world, skipped):
    world.missing.update({15})
    tile = world.tile("b")
    tile._level1_skipped = skipped
    tile._is_live = True
    tile.get_mipmap(1, time_budget=getortho.TimeBudget(0.2))
    assert _fetched(world, 15)
    if skipped:
        assert 1 <= world.counted["level1_skip_then_fetched"] <= len(_fetched(world, 15))
    else:
        assert "level1_skip_then_fetched" not in world.counted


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


def test_consumed_images_are_downloaded_again_only_without_the_file(world, monkeypatch):
    # The download-loop guard, with item 2 of the fewer-writes round off (on:
    # test_drop_held_level_images.py).
    monkeypatch.setattr(getortho, "_drop_held_level_images", False)
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    # ZL14 only: ZL13 is the base (the shipped default), kept for good.
    assert [zoom for zoom, _kind in world.store.consumed] == [14]
    world.missing.update({14})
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
    assert [zoom for zoom, _kind in world.store.consumed] == [14]
    # They are in the store again (fetched again), and stay.
    assert world.counted["saved_level_images_kept_fetched_again"] == 16
    assert "saved_level_images_consumed_before" not in world.counted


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
    # The shipped base (ZL13 and coarser), not a pinned one.
    monkeypatch.setattr(getortho, "_forget_saved_images", True)
    monkeypatch.setattr(getortho, "_consume_level_images", True)
    monkeypatch.setattr(getortho, "_consumed_levels", OrderedDict())
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Cache(2))
    return cacher


def test_a_prefetched_image_of_a_level_the_file_holds_is_dropped(verdicts, monkeypatch):
    assert getortho._is_base_zoom(13) and not getortho._is_base_zoom(14)
    in_progress = getortho._texture_in_progress
    assert in_progress((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL
    # Level 1 is not in the file: the texture is partly built, kept.
    assert in_progress((TILE_ID, 15)) is True
    # The base zooms (ZL13 by default): never dropped this way.
    assert in_progress((TILE_ID, 13)) is True
    assert in_progress((TILE_ID, 12)) is True
    # Even while X-Plane has the texture open.
    verdicts.tiles[TILE_ID] = SimpleNamespace(refs=1)
    assert in_progress((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL
    assert in_progress(TILE_ID) is True  # an owner without its zoom


def test_images_of_a_level_consumed_before_are_written_at_hold_end(verdicts, monkeypatch):
    # The download-loop guard: ZL14 was consumed once, its file dropped and
    # its images fetched again by the prefetcher. Though the file holds the
    # level again, they are written, so a third need finds them on disk
    # (item 2 of the fewer-writes round off; on: test_drop_held_level_images.py).
    monkeypatch.setattr(getortho, "_drop_held_level_images", False)
    counted = {}
    monkeypatch.setattr(getortho, "bump",
                        lambda key, n=1: counted.__setitem__(key, counted.get(key, 0) + n))
    getortho._consumed_levels[(TILE_ID, ZOOM, 14)] = True
    assert getortho._texture_in_progress((TILE_ID, 14)) is True
    assert counted["saved_image_hold_kept_consumed_before_verdicts"] == 1
    # Also with consumption by level stores off (complete stores consume).
    monkeypatch.setattr(getortho, "_consume_level_images", False)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Cache(None))
    assert getortho._texture_in_progress((TILE_ID, 14)) is True
    # Another zoom of the texture, never consumed: dropped as before.
    assert getortho._texture_in_progress((TILE_ID, 15)) is False


def test_the_guard_and_the_verdict_agree_through_a_store(verdicts, monkeypatch, tmp_path):
    # From the reviewer's test_guard_bypass.py: a level store consumed ZL14
    # once; built again from images fetched again, its store keeps them,
    # and their held copies are written at the end of their hold too (item
    # 2 of the fewer-writes round off).
    monkeypatch.setattr(getortho, "_drop_held_level_images", False)
    store = SimpleNamespace(consumed=[], contains_many=lambda maptype, zoom, keys: set(keys))
    store.consume = lambda maptype, zoom, keys, kind=None: store.consumed.append(zoom) or 0
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: store)
    tile = SimpleNamespace(
        id=TILE_ID, cache_dir="cache", max_zoom=ZOOM, max_mipmap=4, min_zoom=12,
        tilename_zoom=ZOOM, col=COL, row=ROW, width=16, height=16, maptype="BI",
        chunks_per_row=16, chunks_per_col=16, _standin_mipmaps=set(),
        dds=SimpleNamespace(total_size=None),
    )
    assert getortho._consume_saved_level_images(tile, (2, 3, 4)) == 16
    assert getortho._consume_saved_level_images(tile, (2, 3, 4)) == 0
    assert store.consumed == [14]
    assert getortho._texture_in_progress((TILE_ID, 14)) is True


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


@pytest.fixture
def large_prefetch(world, monkeypatch, tmp_path):
    """R7's 32 by 32 grid, all the full-detail images already downloaded."""
    native = getortho._get_native_dds()
    monkeypatch.setenv("AO_PAGING_LEVEL1_ONLY", "1")
    monkeypatch.setenv("AO_PAGING_TIGHT", "1")
    monkeypatch.setenv("AO_PAGING_ADAPTIVE", "1")
    monkeypatch.setattr(getortho, "_partial_direct_reads", lambda: True)
    monkeypatch.setattr(getortho, "_defer_background_build_if_live", lambda tile=None: None)
    monkeypatch.setattr(getortho, "is_shutdown_requested", lambda: False)
    monkeypatch.setattr(getortho.CFG.autoortho, "streaming_builder_enabled", True, raising=False)
    pool = native.DDSBufferPool(buffer_size=native.DDSBufferPool.SIZE_8192x8192_BC1, pool_size=1)
    monkeypatch.setattr(getortho, "_get_dds_buffer_pool", lambda: pool)
    tile = world.tile("large", ZOOM + 1)
    grid = tile._get_chunk_grid(tile.max_zoom)
    grid.ensure_all()
    images = [_jpeg_for(f"prefetch{i}.jpg", tmp_path) for i in range(4)]
    for i, chunk in enumerate(grid):
        chunk.data = images[i % len(images)]
        chunk.ready.set()
    dds = tile.dds
    assert len(grid) == 1024

    def store(first):
        levels = dds.mipmap_list[first:]
        data = {mm.idx: _level_bytes(mm.idx, mm.length) for mm in levels}
        assert world.cache.store_incremental(
            tile.id, tile.max_zoom, ROW, COL, "BI", ZOOM,
            dds.header.getvalue(), dds.total_size, dds.width, dds.height,
            dds.mipMapCount, data, {mm.idx: (mm.startpos, mm.length) for mm in levels},
        )
        return data

    return tile, getortho.BackgroundDDSBuilder(world.cache), store


@pytest.mark.parametrize("first", [1, 2])
def test_adaptive_prefetch_only_writes_missing_level1(world, large_prefetch, monkeypatch, first):
    tile, builder, store = large_prefetch
    before = store(first)
    writes, complete, consumed = [], [], []
    save = world.cache.store_incremental

    def counted(*args):
        writes.append(set(args[-2]))
        return save(*args)

    monkeypatch.setattr(world.cache, "store_incremental", counted)
    monkeypatch.setattr(getortho, "_consume_saved_level_images",
                        lambda tile, levels: consumed.append(levels))
    monkeypatch.setattr(builder, "_build_tile_dds", lambda tile: pytest.fail("whole build"))
    request = getortho._DDSBuildRequest(tile, (), 0, exact_target=True, callbacks=[complete.append])
    builder._build_tile_wrapper(request)
    assert complete == [True]
    assert tile._predictive_complete_at is None
    assert writes == ([] if first == 1 else [{1}])
    assert consumed == ([] if first == 1 else [(1,)])
    assert world.cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM + 1) == 1
    assert not world.cache.contains(tile.id, tile.max_zoom, tile)
    assert not world.downloads
    assert all(chunk.data for chunk in tile.chunks[tile.max_zoom])
    got = world.cache.read_levels(
        ROW, COL, "BI", ZOOM, ZOOM + 1, tile.dds.total_size,
        {i: None for i in range(1, len(tile.dds.mipmap_list))},
    )
    assert all(got[i] == data for i, data in before.items())
    assert len(got[1]) == tile.dds.mipmap_list[1].length and any(got[1])
    assert builder._try_prefetch_level1(tile)
    assert len(writes) == (first - 1)
    if first == 2:
        # Compare the bytes with the original full-file native build.
        monkeypatch.setattr(getortho, "_consume_saved_level_images", lambda *args: None)
        assert builder._try_streaming_prefetch_build(tile, tile.id, time.monotonic())
        assert world.cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM + 1) == 0
        path, _ = world.cache._paths_for(ROW, COL, "BI", ZOOM, ZOOM + 1)
        with open(path, "rb") as f:
            f.seek(tile.dds.mipmap_list[1].startpos)
            assert f.read(len(got[1])) == got[1]


def test_prefetch_level1_rejects_bad_decodes_and_returns_the_buffer(
    world, large_prefetch, monkeypatch
):
    tile, builder, store = large_prefetch
    store(2)
    bad = SimpleNamespace(
        finalize=lambda buffer, max_threads: SimpleNamespace(
            success=True, bytes_written=tile.dds.total_size - 16),
        get_status=lambda: dict(chunks_decoded=1023, chunks_failed=1,
                                chunks_fallback=0, chunks_missing=0),
    )
    assert not builder._store_prefetch_level1(tile, bad)
    assert world.counted["prefetch_level1_rejected"] == 1
    assert world.cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM + 1) == 2
    pool = getortho._get_dds_buffer_pool()
    _, slot = pool.acquire(timeout=0.1)
    pool.release(slot)


def test_level1_only_requires_the_coarser_run_and_adaptive_prefetch(
    world, large_prefetch, monkeypatch
):
    tile, builder, store = large_prefetch
    assert not builder._try_prefetch_level1(tile)
    store(3)
    assert not builder._try_prefetch_level1(tile)
    store(1)
    monkeypatch.delenv("AO_PAGING_ADAPTIVE")
    assert not builder._try_prefetch_level1(tile)
    monkeypatch.delenv("AO_PAGING_LEVEL1_ONLY")
    built = []
    monkeypatch.setattr(builder, "_build_tile_dds", built.append)
    builder._build_tile_wrapper(getortho._DDSBuildRequest(tile, (), 0, exact_target=True))
    assert built == [tile]


@pytest.mark.parametrize("end", ["adopted", "turn", "expired", "pressure", "target", "miss", "budget", "trim", "blocked"])
def test_imminent_rows_stay_exact_and_leave_the_saved_levels_alone(
    world, large_prefetch, monkeypatch, tmp_path, end
):
    import threading

    _, _, store = large_prefetch
    saved = store(1)
    if end == "miss":
        world.missing.add(ZOOM + 1)
    scheduler = getortho.RowAheadScheduler(workers=1)
    monkeypatch.setattr(getortho, "row_ahead_scheduler", scheduler)
    monkeypatch.setattr(getortho, "kept_built_tiles", getortho.level_builder.KeptTiles(
        max_bytes=1 if end == "budget" else 16 * 1024 * 1024, trim=True))
    monkeypatch.setattr(getortho, "ram_brake", SimpleNamespace(engaged=False))
    monkeypatch.setattr(getortho, "is_prefetch_runtime_allowed", lambda **k: True)
    monkeypatch.setattr(getortho, "_path_track", lambda: 0)
    tracker = SimpleNamespace(connected=True, data_valid=True, spd=200, turn_rate=0)
    monkeypatch.setattr(getortho, "datareftracker", tracker)
    cacher = getortho.TileCacher.__new__(getortho.TileCacher)
    cacher.cache_dir = str(tmp_path / "early")
    cacher.tiles, cacher.tc_lock, cacher.enable_cache = OrderedDict(), threading.RLock(), True
    cacher.min_zoom, cacher.max_zoom_mode, cacher.maptype_override = 0, "fixed", "BI"
    cacher._get_target_zoom_level = lambda *a, **k: ZOOM + 1
    cacher.hits = 0
    prefetch = getortho.SpatialPrefetcher.__new__(getortho.SpatialPrefetcher)
    prefetch._early, prefetch._tile_cacher, prefetch._corridor_track = None, cacher, 0
    prefetch._coordinator = SimpleNamespace(make_key=lambda *a: a, completed=lambda k: True)
    texture = (ROW, COL, "BI", ZOOM)
    if end in ("trim", "blocked"):
        older = getortho.Tile(COL + 16, ROW, "BI", ZOOM, cache_dir=str(tmp_path / "old"))
        cacher.tiles[older.id] = older
        older.refs = int(end == "blocked")
        getortho.kept_built_tiles.keep(older, 16 * 1024 * 1024)
        monkeypatch.setattr(getortho, "level_build_queue", None)
    try:
        prefetch._plan_early([(5, texture)], 10)
        if end == "blocked":
            assert prefetch._early is None and list(cacher.tiles.values()) == [older]
            assert not older._closed and not getortho.kept_built_tiles.excess()
            return
        if end == "trim":
            assert older._closed and not getortho.kept_built_tiles.excess()
        if end == "budget":
            assert not cacher.tiles and prefetch._early is None
            assert not world.downloads and not getortho.kept_built_tiles.excess()
            return
        assert prefetch._early is not None
        _, tile, job, _, _ = prefetch._early
        assert job.wait(10)
        assert tile._build_holds == 1
        assert getortho.level_builder.KeptTiles.is_kept(tile)
        assert not tile._read_ahead_zooms
        assert not world.downloads
        assert not world.counted.get("partial_dds_persistence_queue_bytes")
        assert len(tile.chunks[tile.max_zoom].materialized()) == 64
        if end == "miss":
            assert job.end_reason == "cache_miss"
            assert not tile._mm0_manifest_rows()
        else:
            rows = tile._mm0_manifest_rows()
            assert set(rows) == {0, 1}, job.outcome
            assert all(m.is_exact for m in rows.values())
            assert not tile.dds.mipmap_list[0].retrieved
        if end == "adopted":
            assert cacher._open_tile(*texture) is tile
            monkeypatch.setattr(getortho, "note_texture_wanted", lambda *args: None)
            tile._note_wanted_level(0)
            tile._note_wanted_level(0)
            assert world.counted["early_rows_ready_at_level0"] == 1
            for row, manifest in rows.items():
                mm = tile.dds.mipmap_list[0]
                size = mm.length // tile.chunks_per_col
                assert manifest.validate_data(tile.dds.read_at(mm.startpos + row * size, size))
            assert tile._get_mipmap_build_coordinator(0).uncovered_span(0, 1) is None
        elif end == "turn":
            tracker.turn_rate = 1
        elif end == "pressure":
            cacher._memory_tight = True
        elif end == "target":
            cacher._get_target_zoom_level = lambda *a, **k: ZOOM
        prefetch._check_early(18 if end in ("expired", "trim") else 11)
        assert prefetch._early is None and tile._build_holds == 0
        assert not getortho.level_builder.KeptTiles.is_kept(tile)
        assert bool(cacher.tiles) == (end == "adopted")
        assert not world.downloads
        assert world.cache.read_levels(
            ROW, COL, "BI", ZOOM, ZOOM + 1, large_prefetch[0].dds.total_size,
            {level: None for level in saved},
        ) == saved
    finally:
        if prefetch._early:
            prefetch._end_early("shutdown", wait=True)
        scheduler.stop()
        for tile in cacher.tiles.values():
            tile.refs = 0
            tile.close()


# Loading continuations use only the images already present in the grid.


def _start_tile(world, monkeypatch, level, name="start"):
    monkeypatch.setattr(getortho, "_start_rows_enabled", True)
    monkeypatch.setattr(getortho, "flight_is_starting", lambda **kw: True)
    monkeypatch.setattr(getortho, "note_texture_wanted", lambda *a, **kw: None)
    monkeypatch.setattr(getortho, "start_warm_state", SimpleNamespace(
        accepting=True, plans=1, on_level_read=lambda *a, **kw: None,
    ))
    tile = world.tile(name, target=17)
    tile.refs = 1
    tile._is_live = True
    grid = tile._get_chunk_grid(tile.max_zoom - level)
    grid.ensure_all()
    mm = tile.dds.mipmap_list[level]
    return tile, grid, mm, mm.length // grid.height


@pytest.mark.parametrize("level", [1, 2])
def test_start_rows_match_live_bytes_on_an_overlapping_read(world, monkeypatch, level):
    tile, grid, mm, stride = _start_tile(world, monkeypatch, level)
    # The first 64 KiB data read starts 128 bytes before the requested level.
    offset = mm.startpos - 128
    tile.read_dds_bytes(offset, 65536)
    assert tile._start_rows is not None
    assert tile._start_rows[-1].result(timeout=5)
    coord = tile._get_mipmap_build_coordinator(level)
    assert coord.covered_snapshot() == {0}
    # Do not take ownership of future rows until live demand arrives.
    start = mm.startpos + stride - 128
    actual = tile.read_dds_bytes(start, stride + 128)
    assert world.counted[f"start_rows_used_l{level}"] == 1
    assert coord.covered_snapshot() == {0, 1}
    tile._drop_start_rows()
    other, _, _, _ = _start_tile(world, monkeypatch, level, name="ordinary")
    monkeypatch.setattr(getortho, "_start_rows_enabled", False)
    other.read_dds_bytes(offset, 65536)
    assert actual == other.read_dds_bytes(start, stride + 128)
    assert not world.downloads


@pytest.mark.parametrize("case", ["pending", "corrupt", "failed"])
def test_start_rows_leave_unusable_images_to_live_reads(world, monkeypatch, case):
    tile, grid, mm, stride = _start_tile(world, monkeypatch, 1)
    chunk = grid.peek(grid.col, grid.row + 1)
    if case == "pending":
        chunk.ready.clear()
    elif case == "corrupt":
        chunk.data = b"broken jpeg"
    else:
        chunk.permanent_failure = True
    import threading

    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(getortho, "_start_row_slots", slots)
    future = tile._prepare_start_rows(1, mm.startpos + 1)
    assert future.result(timeout=5) is None
    assert slots.acquire(timeout=2)
    assert tile._start_rows is None
    assert not tile._get_mipmap_build_coordinator(1).covered_snapshot()
    assert not world.downloads
    assert world.counted.get("start_rows_failed", 0) == 0
    assert world.counted["start_rows_corrupt" if case == "corrupt"
                         else "start_rows_images_pending"] == 1


def test_start_rows_do_not_replace_file_levels(world, monkeypatch):
    tile, _, mm, stride = _start_tile(world, monkeypatch, 1)
    tile._prepare_start_rows(1, mm.startpos + 1)
    assert tile._start_rows[-1].result(timeout=5)
    saved = world.tile("saved", target=17)
    assert saved.build_level_in_background(1, thread_cap=2) == BUILT
    assert tile._install_file_levels(1)
    expected = _tile_level(tile, 1)
    tile.get_bytes(mm.startpos + stride, 65536)
    assert _tile_level(tile, 1) == expected
    assert 1 in tile._file_levels
    assert not world.counted.get("start_rows_used_l1")


def test_start_rows_busy_worker_never_blocks_reader_or_reopen(world, monkeypatch):
    from concurrent.futures import Future
    import threading

    tile, _, mm, stride = _start_tile(world, monkeypatch, 1)
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(getortho, "_start_row_slots", slots)
    pending = Future()
    assert pending.set_running_or_notify_cancel()
    executor = SimpleNamespace(submit=lambda *a: pending)
    monkeypatch.setattr(getortho, "_get_read_ahead_executor", lambda: executor)
    tile._prepare_start_rows(1, mm.startpos + 1)
    assert not slots.acquire(blocking=False)
    tile._last_wanted_mip, tile._read_starting = 1, True
    assert tile.get_bytes(mm.startpos + stride, 65536)
    assert tile._get_mipmap_build_coordinator(1).covered_snapshot() == {1}
    tile.prepare_for_reopen()
    assert tile._start_rows is None
    assert not slots.acquire(blocking=False)
    pending.set_result(b"x" * stride)
    assert slots.acquire(blocking=False)
    assert not tile._take_start_rows(1, 1, 1, stride)


def test_start_rows_skip_pressure_and_do_not_materialize_or_fetch(world, monkeypatch):
    tile, grid, mm, stride = _start_tile(world, monkeypatch, 2)
    monkeypatch.setattr(getortho, "ram_brake", SimpleNamespace(engaged=True))
    tile._prepare_start_rows(2, mm.startpos + 1)
    assert tile._start_rows is None
    monkeypatch.setattr(getortho.ram_brake, "engaged", False)
    tile.chunks.pop(grid.zoom)
    tile._prepare_start_rows(2, mm.startpos + 1)
    assert grid.zoom not in tile.chunks and not world.downloads
    assert tile._start_rows is None
    grid.close()


@pytest.mark.parametrize("level", [1, 2])
def test_start_rows_follow_growing_reads_and_the_level_boundary(world, monkeypatch, level):
    tile, _, mm, stride = _start_tile(world, monkeypatch, level)
    other, _, _, _ = _start_tile(world, monkeypatch, level, name="control")
    # The control must not populate the candidate's persistent cache.
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    if level == 1:
        for current in (tile, other):
            current._get_chunk_grid(current.max_zoom - 2).ensure_all()
    # Small reads grow into 1 MiB reads. The last one starts 128 bytes
    # before level 2. Leave the level-3 tail to the ordinary reader.
    lengths = [65536, 65536, 98304, 196608, 393216, 786432, 491520]
    if level == 1:
        lengths.extend([1 << 20] * 8)

    def read_sequence(t, enabled):
        monkeypatch.setattr(getortho, "_start_rows_enabled", enabled)
        offset = mm.startpos - 128
        result = []
        for size in lengths:
            data = t.read_dds_bytes(offset, size)
            assert len(data) == size
            result.append(data)
            offset += size
            if t._start_rows is not None:
                t._start_rows[-1].result(timeout=5)
        return result

    expected = read_sequence(other, False)
    assert other._start_rows is None
    actual = read_sequence(tile, True)
    assert [i for i, pair in enumerate(zip(actual, expected)) if pair[0] != pair[1]] == []
    assert world.counted[f"start_rows_used_l{level}"] > 0
    if level == 1:
        # The last 2 MiB span the 128-byte level-1 tail and all eight
        # rows of level 2. Both ranges were ready for the live read.
        assert world.counted["start_rows_used_l2"] == 8
    assert not world.downloads


def test_start_rows_cancel_queued_work_and_recover_after_submit_failure(world, monkeypatch):
    from concurrent.futures import Future
    import threading

    tile, grid, mm, stride = _start_tile(world, monkeypatch, 1)
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(getortho, "_start_row_slots", slots)
    pending = Future()
    executor = SimpleNamespace(submit=lambda *a: pending)
    monkeypatch.setattr(getortho, "_get_read_ahead_executor", lambda: executor)
    tile._prepare_start_rows(1, mm.startpos + 1)
    tile._drop_start_rows()
    assert pending.cancelled()

    def unavailable(*args):
        raise RuntimeError("executor stopped")

    monkeypatch.setattr(executor, "submit", unavailable)
    assert tile.read_dds_bytes(mm.startpos - 128, 65536)
    assert world.counted["start_rows_submit_failed"] == 1
    assert tile._start_rows is None and slots.acquire(blocking=False)


def test_start_rows_build_ready_prefix_without_short_live_data(world, monkeypatch):
    tile, grid, mm, stride = _start_tile(world, monkeypatch, 2)
    # Three rows fit after row zero. Only row one is ready.
    later = grid.peek(grid.col, grid.row + 2)
    later.ready.clear()
    job = tile._prepare_start_rows(2, mm.startpos + 1)
    data = job.result(timeout=5)
    assert len(data) == stride
    assert world.counted["start_rows_shortened"] == 1
    assert tile._take_start_rows(2, 1, 2, stride) is None
    assert tile._start_rows is None
    job = tile._prepare_start_rows(2, mm.startpos + 1)
    assert job.result(timeout=5) == data
    assert tile._take_start_rows(2, 1, 1, stride) == data
    assert tile._start_rows is None and not world.downloads
    later.ready.set()


@pytest.mark.parametrize("end", ["ready", "reopen", "pressure", "newer", "ended"])
def test_start_rows_retry_only_the_current_read(world, monkeypatch, end):
    from concurrent.futures import Future
    import threading

    tile, grid, mm, stride = _start_tile(world, monkeypatch, 2)
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(getortho, "_start_row_slots", slots)

    def submit(fn, *args):
        future = Future()
        future.set_result(fn(*args))
        return future

    monkeypatch.setattr(getortho, "_get_read_ahead_executor",
                        lambda: SimpleNamespace(submit=submit))
    monkeypatch.setattr(getortho, "ram_brake", SimpleNamespace(engaged=False))
    chunks = [grid.peek(grid.col + i, grid.row + 1) for i in (0, 1)]
    for chunk in chunks:
        chunk.ready.clear()
    tile._prepare_start_rows(2, mm.startpos + 1)
    assert tile._start_rows is None and tile._start_row_watch is not None
    assert slots.acquire(blocking=False)
    slots.release()
    chunks[0].ready.set()
    assert tile._start_rows is None
    newer = None
    if end == "reopen":
        tile.prepare_for_reopen()
    elif end == "pressure":
        getortho.ram_brake.engaged = True
    elif end == "newer":
        newer = tile._prepare_start_rows(2, mm.startpos + stride * 4)
    elif end == "ended":
        getortho.start_warm_state.accepting = False
    chunks[1].ready.set()
    if end == "ready":
        assert world.counted["start_rows_retried"] == 1
        assert len(tile._take_start_rows(2, 1, 3, stride)) == 3 * stride
    elif end == "newer":
        assert newer and tile._start_rows[-1] is newer
        tile._drop_start_rows()
    else:
        assert tile._start_rows is None
    assert not world.downloads
    assert slots.acquire(blocking=False)


def test_start_rows_do_not_stage_before_the_first_plan(world, monkeypatch):
    tile, grid, mm, stride = _start_tile(world, monkeypatch, 2)
    getortho.start_warm_state.plans = 0
    assert tile.read_dds_bytes(mm.startpos - 128, 65536)
    assert tile._start_rows is None and tile._start_row_watch is None
    assert not world.counted.get("start_rows_submitted_l2")


def test_start_rows_installed_tail_keeps_saved_bytes(world, monkeypatch):
    saved = world.tile("tail", target=17)
    assert saved.build_level_in_background(3, thread_cap=2) == BUILT
    tile, _, _, _ = _start_tile(world, monkeypatch, 2)
    assert tile._install_file_levels(3)
    mm = tile.dds.mipmap_list[3]
    size = tile.dds.total_size - mm.startpos
    expected = tile.dds.read_at(mm.startpos, size)
    assert tile.read_dds_bytes(mm.startpos, size) == expected
    assert world.counted["start_file_levels_ready"] == len(tile.dds.mipmap_list) - 3
    assert not world.downloads
