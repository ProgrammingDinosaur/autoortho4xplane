"""A small level is built whole on its first partial read (OrthoStreamXP gap
plan, IN-2).

X-Plane reads a level in 64 KB pieces and on to the end of the file. A level
of 16 images or fewer (level 4 of an 8192 px texture is four) used to be
built row by row: the open's second read of a level that was not ready went
back to the network for the rest. Now the first partial read builds the whole
level, and the open's next read copies from memory. The internal flag
``small_level_whole_build`` (on) switched off restores the row path.
"""

import threading
import time

import pytest

from autoortho import getortho, streaming_options
from autoortho.aoimage import AoImage

CFG = streaming_options.CFG
READ = 65536


@pytest.fixture
def quiet(monkeypatch):
    """No DDS cache, no camera, no disk cache of images."""
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})


def _flag(monkeypatch, value):
    monkeypatch.setattr(CFG.streaming, "small_level_whole_build", value, raising=False)


def _jpeg(tmp_path, colour):
    path = tmp_path / f"src_{colour[0]}_{colour[1]}_{colour[2]}.jpg"
    AoImage.new("RGBA", (256, 256), colour).write_jpg(str(path), quality=95)
    data = path.read_bytes()
    path.unlink()
    return data


def _downloads(monkeypatch, tmp_path, delay=0.0, never=()):
    """Every submitted image arrives (after ``delay``), a colour of its own
    per position so a misplaced image shows; ``never``: (col, row, zoom)
    that never arrive. Returns the list of submitted (col, row, zoom)."""
    submitted = []
    cache = {}

    def data_for(chunk):
        key = (chunk.col, chunk.row, chunk.zoom)
        if key not in cache:
            colour = (
                40 + (chunk.col * 37) % 180,
                40 + (chunk.row * 53) % 180,
                40 + (chunk.zoom * 11) % 180,
            )
            cache[key] = _jpeg(tmp_path, colour)
        return cache[key]

    def land(chunk):
        chunk.data = data_for(chunk)
        chunk.ready.set()

    def submit(chunk, *args, **kwargs):
        key = (chunk.col, chunk.row, chunk.zoom)
        submitted.append(key)
        if key in never:
            return True
        if delay:
            threading.Timer(delay, land, (chunk,)).start()
        else:
            land(chunk)
        return True

    monkeypatch.setattr(getortho.chunk_getter, "submit", submit)
    return submitted


def _bumps(monkeypatch):
    bumps = []
    real = getortho.bump
    monkeypatch.setattr(
        getortho, "bump", lambda key, n=1: (bumps.append(key), real(key, n))
    )
    return bumps


def _tile_8k(tmp_path):
    # A ZL16 texture built at ZL17: 8192 px, level 4 is 512 px (128 KB, two
    # 64 KB reads) from 2 x 2 ZL13 images.
    return getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=17)


def _level_zoom_images(tile, level):
    col, row, width, height, zoom, _diff = tile._get_quick_zoom(tile.max_zoom - level)
    return {(col + c, row + r, zoom) for c in range(width) for r in range(height)}


# ------------------------------------------------------------------ which levels


@pytest.mark.parametrize(
    "tile_zoom, max_zoom, whole",
    [
        (16, 17, {3, 4, 5}),   # 8192 px: 64 images at level 2, 16 at level 3
        (16, 16, {2, 3, 4}),   # 4096 px
        (18, 17, {1, 2, 3, 4}),  # 2048 px: 16 images at level 1
    ],
)
def test_levels_of_sixteen_images_or_fewer_are_built_whole(
    quiet, tmp_path, tile_zoom, max_zoom, whole
):
    tile = getortho.Tile(0, 0, "BI", tile_zoom, cache_dir=str(tmp_path), max_zoom=max_zoom)
    try:
        chosen = {
            level for level in range(len(tile.dds.mipmap_list))
            if tile._whole_level_first_read(level)
        }
        # Mipmap 0 streams row by row; levels past the base are built with it.
        assert chosen == whole
        for level in whole:
            assert len(_level_zoom_images(tile, level)) <= 16
    finally:
        tile.close()


def test_a_level_already_built_is_not_built_again(quiet, tmp_path):
    tile = _tile_8k(tmp_path)
    try:
        mm = tile.dds.mipmap_list[4]
        tile.dds.replace_mipmap_dense(4, b"\x01" * mm.length)
        assert not tile._whole_level_first_read(4)
    finally:
        tile.close()


# ------------------------------------------------------------------ the reads


def test_first_read_of_level_four_fetches_all_its_images_once(
    quiet, monkeypatch, tmp_path
):
    _flag(monkeypatch, True)
    submitted = _downloads(monkeypatch, tmp_path)
    bumps = _bumps(monkeypatch)
    tile = _tile_8k(tmp_path)
    try:
        mm = tile.dds.mipmap_list[4]
        assert mm.length == 2 * READ
        built = []
        original = tile.get_mipmap
        monkeypatch.setattr(
            tile, "get_mipmap",
            lambda mipmap=0, time_budget=None: (built.append(mipmap), original(mipmap, time_budget))[1],
        )

        assert tile.get_bytes(mm.startpos, READ, time_budget=getortho.TimeBudget(5))

        level_images = _level_zoom_images(tile, 4)
        asked = [key for key in submitted if key[2] == tile.max_zoom - 4]
        assert sorted(asked) == sorted(level_images)  # all four, once each
        assert built == [4]
        assert mm.retrieved
        assert "small_level_whole_build_l4" in bumps
        assert "partial_rows_requested" not in bumps

        # The open's second read of the level is answered from memory.
        submitted.clear()
        bumps.clear()
        assert tile.get_bytes(mm.startpos + READ, READ, time_budget=getortho.TimeBudget(5))
        assert submitted == []
        assert built == [4]
        assert "small_level_whole_build_l4" not in bumps
    finally:
        tile.close()


def test_flag_off_restores_the_row_path(quiet, monkeypatch, tmp_path):
    _flag(monkeypatch, False)
    _downloads(monkeypatch, tmp_path)
    bumps = _bumps(monkeypatch)
    tile = _tile_8k(tmp_path)
    try:
        mm = tile.dds.mipmap_list[4]
        assert not tile._whole_level_first_read(4)
        assert tile.get_bytes(mm.startpos, READ, time_budget=getortho.TimeBudget(5))
        assert "partial_rows_requested" in bumps
        assert not any(key.startswith("small_level_whole_build") for key in bumps)
        assert not mm.retrieved  # only the first row
    finally:
        tile.close()


def test_finer_levels_of_a_large_texture_keep_the_row_path(
    quiet, monkeypatch, tmp_path
):
    _flag(monkeypatch, True)
    _downloads(monkeypatch, tmp_path)
    bumps = _bumps(monkeypatch)
    tile = _tile_8k(tmp_path)
    try:
        mm = tile.dds.mipmap_list[2]  # 64 images
        assert tile.get_bytes(mm.startpos, READ, time_budget=getortho.TimeBudget(5))
        assert "partial_rows_requested" in bumps
        assert not mm.retrieved
    finally:
        tile.close()


@pytest.mark.parametrize("native", [False, True])
def test_whole_build_serves_the_bytes_the_row_path_serves(
    quiet, monkeypatch, tmp_path, native
):
    if native:
        native_dds = getortho._get_native_dds()
        if native_dds is None or not hasattr(native_dds, "build_single_mipmap"):
            pytest.skip("native level builder not available")
    monkeypatch.setattr(CFG.autoortho, "native_mipmap_enabled", native, raising=False)
    _downloads(monkeypatch, tmp_path)
    served = {}
    for whole in (True, False):
        _flag(monkeypatch, whole)
        folder = tmp_path / ("whole" if whole else "rows")
        folder.mkdir()
        tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(folder), max_zoom=17)
        try:
            mm = tile.dds.mipmap_list[4]
            for offset in (mm.startpos, mm.startpos + READ):
                assert tile.get_bytes(offset, READ, time_budget=getortho.TimeBudget(5))
            served[whole] = tile.dds.read_at(mm.startpos, mm.length)
        finally:
            tile.close()
    assert len(served[True]) == len(served[False])
    assert served[True] == served[False]


def test_a_late_image_marks_the_level_as_the_row_path_does(
    quiet, monkeypatch, tmp_path
):
    """An image that does not come in time: the level is stretched from the
    coarser one and marked so, whole or by rows."""
    marks = {}
    for whole in (True, False):
        _flag(monkeypatch, whole)
        folder = tmp_path / ("whole" if whole else "rows")
        folder.mkdir()
        tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(folder), max_zoom=17)
        try:
            level_images = sorted(_level_zoom_images(tile, 4))
            _downloads(monkeypatch, folder, never={level_images[0]})
            mm = tile.dds.mipmap_list[4]
            budget = getortho.TimeBudget(0.3)
            assert tile.get_bytes(mm.startpos, READ, time_budget=budget)
            marks[whole] = (4 in tile._standin_mipmaps, 4 in tile._green_mipmaps)
        finally:
            tile.close()
    assert marks[True] == marks[False]
    assert marks[True] != (False, False)  # it is marked one way or the other


def test_part_of_the_base_level_built_whole_still_waits(quiet, monkeypatch, tmp_path):
    """The base level's wait (R18) holds for the whole build: in flight under
    ``smooth`` the base image lands 0.1 s later and the level is real."""
    _flag(monkeypatch, True)
    monkeypatch.setattr(CFG, "_explicit_options", {}, raising=False)
    monkeypatch.setattr(CFG.streaming, "texture_wait_policy", "smooth", raising=False)
    monkeypatch.setattr(CFG.streaming, "far_wait_seconds", "0.5", raising=False)
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    monkeypatch.setattr(getortho, "_initial_load", lambda: False)
    _downloads(monkeypatch, tmp_path, delay=0.1)
    bumps = _bumps(monkeypatch)
    tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    try:
        base = min(tile.max_mipmap, len(tile.dds.mipmap_list) - 1)
        mm = tile.dds.mipmap_list[base]
        started = time.monotonic()
        tile.get_bytes(mm.startpos, max(1, mm.length // 2),
                       time_budget=getortho.TimeBudget(0.0))
        assert time.monotonic() - started < 2.0
        assert f"small_level_whole_build_l{base}" in bumps
        assert "base_level_wait_floor" in bumps
        assert mm.retrieved
        assert tile._green_mipmaps == set()
    finally:
        tile.close()
