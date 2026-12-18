"""A texture made whole by levels put in without a build is stored whole.

ref1, round 2 (2026-12-14): X-Plane reads level 0 of a texture before its
coarser levels. On every open after the first, level 0 was built row by row
and the coarser levels were then read from the texture's cache file (item 4)
or halved from the base. Neither path asked for the complete store, so the
texture was never stored whole: 255 textures ended the flight with every
level but 0 in their file and all of level 0 in row records (8.5 GB written),
their level-0 images were never consumed nor their sources let go, and the
worker's memory filled to its limit. A complete store in the middle of an
open then made each later read load the whole cache file again, to an
install that is refused once a row was served (229 loads, 9.7 GB).
"""

import os
import subprocess
import sys
import threading
import time

import pytest

from autoortho import getortho
from autoortho.aopipeline import dynamic_dds_cache as ddc
from autoortho.dds_manifest import (
    CompressedRowResult,
    MipmapSource,
    RowBuildManifest,
    RowStateCoordinator,
)
from autoortho.level_builder import BUILT
from autoortho.tests.test_file_levels_live import (  # noqa: F401 (fixture)
    COL,
    ROW,
    TILE_ID,
    ZOOM,
    _file_level,
    _tile_level,
    world,
)


def _inline(world, monkeypatch):
    """The cache's maintenance work (complete stores, level stores) runs
    on the caller's thread, so a test sees what it did at once."""
    monkeypatch.setattr(world.cache, "_submit_maintenance", lambda fn, *a, **k: fn(*a, **k) or True)


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _read_level(tile, level, piece=1 << 20):
    """``level`` read as X-Plane reads it: in pieces, front to back."""
    mm = tile.dds.mipmap_list[level]
    out = bytearray()
    for offset in range(mm.startpos, mm.endpos, piece):
        out += tile.read_dds_bytes(offset, min(piece, mm.endpos - offset))
    return bytes(out)


def _meta(world):
    return world.cache.load_metadata(TILE_ID, ZOOM, SimpleTile()) or {}


class SimpleTile:
    row, col, maptype, tilename_zoom = ROW, COL, "BI", ZOOM


def _rows_file(world):
    _dds, ddm = world.cache._paths_for(ROW, COL, "BI", ZOOM, ZOOM)
    return ddm + ".rows"


def _levels_in_file_then_level0(world, monkeypatch):
    """A second open: its file holds levels 1 and coarser (a first open
    built them), level 0 is read first and built row by row."""
    assert world.tile("a").build_level_in_background(1, thread_cap=2) == BUILT
    populated = _meta(world).get("populated_mipmaps")
    assert populated is not None and 0 not in populated and 1 in populated
    _inline(world, monkeypatch)
    tile = world.tile("b")
    tile.refs = 1
    _read_level(tile, 0)
    # The row-ahead build of the last rows makes level 0 whole as it ends,
    # just after the read it served returned.
    _wait_for(lambda: tile.dds.mipmap_list[0].retrieved)
    assert not tile.dds.mipmap_list[1].retrieved
    # Level 0 alone is not the texture: nothing is stored whole yet.
    assert not tile._dds_persistence_accepted
    return tile


def test_levels_read_from_the_file_after_level0_store_the_texture_whole(world, monkeypatch):
    tile = _levels_in_file_then_level0(world, monkeypatch)
    level0 = _tile_level(tile, 0)
    mm1 = tile.dds.mipmap_list[1]
    assert tile.read_dds_bytes(mm1.startpos, 65536)
    last = len(tile.dds.mipmap_list) - 1
    assert tile._file_levels == set(range(1, last + 1))
    assert tile._dds_persistence_accepted
    assert world.counted["dds_complete_store_after_file_levels"] == 1
    meta = _meta(world)
    assert meta.get("populated_mipmaps") is None or 0 in meta["populated_mipmaps"]
    # Level 0 went into the file as served; the levels it held are kept.
    assert _file_level(world, tile, 0) == level0
    for level in range(1, last + 1):
        assert _file_level(world, tile, level) == _tile_level(tile, level)
    # Its rows waiting for their grace are in the file: no row file.
    assert world.cache.flush_partial_rows(timeout=10)
    assert not os.path.exists(_rows_file(world))
    # Level 0's images were consumed with the store.
    assert any(zoom == ZOOM for zoom, _kind in world.store.consumed)


def test_with_the_switch_off_the_texture_stays_in_parts(world, monkeypatch):
    monkeypatch.setattr(getortho, "_complete_after_file_levels", False)
    # Row records, as round 2 wrote them (rows written into the file: below).
    monkeypatch.setattr(ddc, "ROWS_IN_PLACE", False)
    tile = _levels_in_file_then_level0(world, monkeypatch)
    mm1 = tile.dds.mipmap_list[1]
    assert tile.read_dds_bytes(mm1.startpos, 65536)
    assert all(mm.retrieved for mm in tile.dds.mipmap_list)
    # The round 2 behaviour: whole in memory, never stored whole.
    assert not tile._dds_persistence_accepted
    assert 0 not in _meta(world)["populated_mipmaps"]
    assert world.cache.flush_partial_rows(timeout=10)
    assert os.path.exists(_rows_file(world))


def test_level0_in_row_records_and_levels_in_the_file_are_stored_whole_next_open(
        world, monkeypatch):
    # The textures round 2 left in parts: level 0 in row records, the other
    # levels in the file. The next open stores them whole, from no image.
    monkeypatch.setattr(getortho, "_complete_after_file_levels", False)
    monkeypatch.setattr(ddc, "ROWS_IN_PLACE", False)
    tile = _levels_in_file_then_level0(world, monkeypatch)
    level0 = _tile_level(tile, 0)
    assert world.cache.flush_partial_rows(timeout=10)
    assert os.path.exists(_rows_file(world))
    tile.refs = 0
    tile.close()
    monkeypatch.setattr(getortho, "_complete_after_file_levels", True)
    world.missing.update({ZOOM, ZOOM - 1, ZOOM - 2, ZOOM - 3, ZOOM - 4})
    again = world.tile("c")
    again.refs = 1
    assert _read_level(again, 0) == level0
    mm1 = again.dds.mipmap_list[1]
    assert again.read_dds_bytes(mm1.startpos, 65536)
    assert again._dds_persistence_accepted
    assert 0 in _meta(world)["populated_mipmaps"]
    assert _file_level(world, again, 0) == level0
    assert not os.path.exists(_rows_file(world))
    assert not world.downloads


def test_level0_rows_in_the_file_and_levels_in_the_file_are_stored_whole_next_open(
        world, monkeypatch):
    # Write-once rows (item 8): the rows of a texture whose file holds its
    # other levels go into that file, not a row file. The next open reads
    # them from it, and its complete store keeps them there (they are not
    # written again), from no image.
    monkeypatch.setattr(ddc, "ROWS_IN_PLACE", True)
    monkeypatch.setattr(getortho, "_complete_after_file_levels", False)
    tile = _levels_in_file_then_level0(world, monkeypatch)
    level0 = _tile_level(tile, 0)
    assert world.cache.flush_partial_rows(timeout=10)
    assert not os.path.exists(_rows_file(world))
    entry = _meta(world)["partial_mipmaps"]["0"]
    assert entry["in_file"] == entry["covered"] == list(range(entry["total"]))
    # The rows are at their places in the file already.
    assert _file_level(world, tile, 0) == level0
    tile.refs = 0
    tile.close()
    monkeypatch.setattr(getortho, "_complete_after_file_levels", True)
    world.missing.update({ZOOM, ZOOM - 1, ZOOM - 2, ZOOM - 3, ZOOM - 4})
    kept = []
    real = ddc.DynamicDDSCache._write_level0_around_rows

    def around(*args):
        written, kept_bytes = real(*args)
        kept.append((written, kept_bytes))
        return written, kept_bytes

    monkeypatch.setattr(ddc.DynamicDDSCache, "_write_level0_around_rows",
                        staticmethod(around))
    again = world.tile("c")
    again.refs = 1
    assert _read_level(again, 0) == level0
    mm1 = again.dds.mipmap_list[1]
    assert again.read_dds_bytes(mm1.startpos, 65536)
    assert again._dds_persistence_accepted
    meta = _meta(world)
    assert 0 in meta["populated_mipmaps"]
    assert meta["partial_mipmaps"] == {}
    assert _file_level(world, again, 0) == level0
    # Level 0 was not written again: every row was kept.
    assert kept == [(0, again.dds.mipmap_list[0].length)]
    assert not os.path.exists(_rows_file(world))
    assert not world.downloads


def _base_and_level0_only(world, monkeypatch):
    """Level 0 built from its rows, levels 1 to the base put in, the levels
    after the base neither in the tile nor in a file."""
    built = world.tile("built")
    assert built.build_level_in_background(1, thread_cap=2) == BUILT
    world.cache.invalidate(TILE_ID, ZOOM)
    _inline(world, monkeypatch)
    tile = world.tile("b")
    tile.refs = 1
    _read_level(tile, 0)
    _wait_for(lambda: tile.dds.mipmap_list[0].retrieved)
    base = tile.base_mipmap
    with tile._dds_write_lock:
        for level in range(1, base + 1):
            tile.dds.replace_mipmap_dense(level, _tile_level(built, level))
    for level in range(1, base + 1):
        coordinator = tile._get_mipmap_build_coordinator(level)
        _action, revision = coordinator.begin_full(time.monotonic())
        coordinator.finish_full(revision, True)
    assert not tile._dds_persistence_accepted
    return tile


def test_levels_halved_from_the_base_that_complete_the_texture_store_it(world, monkeypatch):
    tile = _base_and_level0_only(world, monkeypatch)
    base = tile.base_mipmap
    assert tile.get_mipmap(base + 1)
    assert all(mm.retrieved for mm in tile.dds.mipmap_list)
    assert world.counted["coarser_levels_halved_from_base"] >= 1
    assert tile._dds_persistence_accepted
    assert world.counted["dds_complete_store_after_halved"] == 1
    assert 0 in (_meta(world).get("populated_mipmaps") or [0])
    assert _file_level(world, tile, 0) == _tile_level(tile, 0)


def test_a_failing_complete_store_never_fails_the_read(world, monkeypatch):
    tile = _levels_in_file_then_level0(world, monkeypatch)

    def boom():
        raise RuntimeError("store failed")

    monkeypatch.setattr(tile, "_maybe_persist_complete_dds", boom)
    mm1 = tile.dds.mipmap_list[1]
    assert tile.read_dds_bytes(mm1.startpos, 65536) == _file_level(world, tile, 1)[:65536]
    assert mm1.retrieved and not tile._dds_persistence_accepted


def test_a_tile_closed_meanwhile_is_not_stored(world, monkeypatch):
    tile = _levels_in_file_then_level0(world, monkeypatch)
    tile.refs = 0
    tile.close()
    assert not tile._store_if_complete("file_levels")
    assert not tile._install_file_levels(1)
    assert 0 not in _meta(world)["populated_mipmaps"]


def test_threads_finishing_the_texture_together_store_it_once(world, monkeypatch):
    monkeypatch.setattr(getortho, "_complete_after_file_levels", False)
    tile = _levels_in_file_then_level0(world, monkeypatch)
    mm1 = tile.dds.mipmap_list[1]
    assert tile.read_dds_bytes(mm1.startpos, 65536)
    assert all(mm.retrieved for mm in tile.dds.mipmap_list)
    assert not tile._dds_persistence_accepted
    stores = []

    def enqueue_store(*args, **kwargs):
        stores.append(args)
        time.sleep(0.05)  # the other threads arrive meanwhile
        return True

    monkeypatch.setattr(world.cache, "enqueue_store", enqueue_store)
    monkeypatch.setattr(getortho, "_complete_after_file_levels", True)
    start = threading.Barrier(4)
    results = []

    def finish(how):
        start.wait()
        if how == "build":
            results.append(tile._maybe_persist_complete_dds())
        else:
            results.append(tile._store_if_complete(how))

    threads = [
        threading.Thread(target=finish, args=(how,))
        for how in ("build", "file_levels", "halved", "build")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(stores) == 1
    assert sorted(results) == [False, False, False, True]
    assert tile._dds_persistence_accepted


# --------------------------------------------- loads of the whole cache file


def test_reads_after_a_complete_store_in_the_open_do_not_load_the_file(world, monkeypatch):
    tile = _levels_in_file_then_level0(world, monkeypatch)
    loads = []
    real = world.cache.load
    monkeypatch.setattr(
        world.cache, "load", lambda *a, **k: loads.append(1) or real(*a, **k)
    )
    mm1 = tile.dds.mipmap_list[1]
    # The first read of level 1 puts the file's levels in and stores the
    # texture whole; X-Plane reads on through level 1 and the coarser ones.
    for level in range(1, len(tile.dds.mipmap_list)):
        data = _read_level(tile, level, piece=65536)
        assert data == _file_level(world, tile, level)
    assert tile._dds_persistence_accepted
    assert 0 in _meta(world)["populated_mipmaps"]
    assert not loads
    assert world.counted["dynamic_dds_cache_load_skipped_rows_served"] >= 1
    assert not world.counted.get("dynamic_dds_cache_populate_fail")
    assert mm1.retrieved


def test_with_the_switch_off_each_read_loads_the_file_and_fails(world, monkeypatch):
    monkeypatch.setattr(getortho, "_skip_futile_cache_loads", False)
    tile = _levels_in_file_then_level0(world, monkeypatch)
    loads = []
    real = world.cache.load
    monkeypatch.setattr(
        world.cache, "load", lambda *a, **k: loads.append(1) or real(*a, **k)
    )
    mm2 = tile.dds.mipmap_list[2]
    assert tile.read_dds_bytes(tile.dds.mipmap_list[1].startpos, 65536)
    assert tile._dds_persistence_accepted
    for offset in range(mm2.startpos, mm2.endpos, 65536):
        tile.read_dds_bytes(offset, 65536)
    reads = len(range(mm2.startpos, mm2.endpos, 65536))
    assert len(loads) >= reads
    assert world.counted["dynamic_dds_cache_populate_fail"] >= reads


def test_a_new_open_loads_the_file_again(world, monkeypatch):
    tile = _levels_in_file_then_level0(world, monkeypatch)
    assert tile._cache_load_futile()
    tile._mm0_rows.unseal_for_reopen()
    assert not tile._cache_load_futile()


def _row(row, data=b"row bytes"):
    manifest = RowBuildManifest.create(
        tile_id=TILE_ID, target_zoom=ZOOM, mipmap=0, row_index=row,
        build_generation=1, sources=[MipmapSource.TARGET_PROVIDER] * 4,
        compressed_data=data,
    )
    return CompressedRowResult(data, manifest)


def test_any_served_follows_the_seals():
    rows = RowStateCoordinator(4)
    assert rows.commit([_row(1)], lambda committed: None)
    assert not rows.any_served()
    rows.seal_and_read([1], lambda: b"", lambda row: pytest.fail("row 1 was built"))
    assert rows.any_served()
    # The install of a whole level 0 is refused now, as any_served says.
    assert not rows.commit([_row(r) for r in range(4)], lambda committed: None)
    rows.unseal_for_reopen()
    assert not rows.any_served()
    assert rows.commit([_row(r) for r in range(4)], lambda committed: None)
    rows.close()
    assert rows.any_served()


# ---------------------------------------------------------------- the switches


def _switch_state(tmp_path, **values):
    root = os.path.dirname(os.path.dirname(os.path.abspath(getortho.__file__)))
    env = dict(os.environ)
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    for name in ("AO_COMPLETE_AFTER_FILE_LEVELS", "AO_SKIP_FUTILE_CACHE_LOADS"):
        env.pop(name, None)
    env.update(values)
    code = (
        "from autoortho import getortho as g\n"
        "print(g._complete_after_file_levels, g._skip_futile_cache_loads)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(tmp_path), env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip().splitlines()[-1]


def test_the_switches_are_on_by_default(tmp_path):
    assert _switch_state(tmp_path) == "True True"
    assert _switch_state(tmp_path, AO_COMPLETE_AFTER_FILE_LEVELS="0") == "False True"
    assert _switch_state(tmp_path, AO_SKIP_FUTILE_CACHE_LOADS="0") == "True False"
