"""OrthoStreamXP gap plan, A3: the complete store writes only what the file lacks.

Over a partial, uncompressed entry (levels saved by ``store_incremental``) the
complete store writes the header (when it differs) and the levels the file
lacks into the file itself, syncs it, and only then writes the metadata. The
levels the file holds are kept. Anything else takes the whole-file path.
"""

import json
import os
import sys
import threading
import types
from io import BytesIO

import pytest

from autoortho.aopipeline import dynamic_dds_cache as ddc
from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
from autoortho.dds_manifest import MipmapSource, RowBuildManifest

TARGET = int(MipmapSource.TARGET_PROVIDER)
COARSE = 4  # the first level a far texture's file holds
PLAIN_HEADER = b"DDS " + b"\x00" * 124


class _DDS:
    def __init__(self, width, height):
        self.width, self.height = width, height
        self.mipmap_list = []
        position, w, h, idx = 128, width, height, 0
        while w >= 1 and h >= 1:
            length = max(1, (w * h) >> 4) * 8
            self.mipmap_list.append(types.SimpleNamespace(
                idx=idx, startpos=position, length=length,
                endpos=position + length, retrieved=False))
            position += length
            w, h, idx = w >> 1, h >> 1, idx + 1
        self.mipMapCount = idx
        self.total_size = position
        self.header = BytesIO(PLAIN_HEADER)


class _Tile:
    def __init__(self, row=21728, col=34432, size=1024):
        self.row, self.col, self.maptype = row, col, "BI"
        self.tilename_zoom, self.max_zoom = 12, 16
        self.id = f"{row}_{col}_BI_12"
        self.dds = _DDS(size, size)
        self.chunks_per_row = size // 256


class _CFG:
    class pydds:
        format = "BC1"
        compressor = "ISPC"
        dds_compression = "none"
        dds_compression_level = 3
        serve_from_disk = True


@pytest.fixture(autouse=True)
def cfg(monkeypatch):
    module = types.ModuleType("autoortho.aoconfig")
    module.CFG = _CFG()
    monkeypatch.setitem(sys.modules, "autoortho.aoconfig", module)
    monkeypatch.setattr(_CFG.pydds, "dds_compression", "none")
    monkeypatch.setattr(_CFG.pydds, "serve_from_disk", True)
    return module.CFG


@pytest.fixture
def counted(monkeypatch):
    counts = {}

    def bump(name, n=1):
        counts[name] = counts.get(name, 0) + n

    monkeypatch.setattr(ddc, "bump_stat", bump)
    return counts


@pytest.fixture
def cache(tmp_path):
    made = DynamicDDSCache(str(tmp_path), max_size_mb=100, partial_row_grace_s=60.0)
    yield made
    made.close()


@pytest.fixture
def tile():
    return _Tile()


def _levels(tile, first, last=None):
    return tile.dds.mipmap_list[first:last]


def _store_levels(cache, tile, first=COARSE, fill=0xEE, header=PLAIN_HEADER):
    levels = _levels(tile, first)
    assert cache.store_incremental(
        tile.id, tile.max_zoom, tile.row, tile.col, tile.maptype,
        tile.tilename_zoom, header, tile.dds.total_size, tile.dds.width,
        tile.dds.height, tile.dds.mipMapCount,
        {mm.idx: bytes([fill]) * mm.length for mm in levels},
        {mm.idx: (mm.startpos, mm.length) for mm in levels},
    )


def _whole(tile, base=0x40):
    data = bytearray(tile.dds.total_size)
    data[:128] = PLAIN_HEADER
    for mm in tile.dds.mipmap_list:
        data[mm.startpos:mm.endpos] = bytes([(base + mm.idx) & 0xFF]) * mm.length
    data = bytes(data)
    mm0 = tile.dds.mipmap_list[0]
    rows = tile.dds.height // 256
    row_bytes = mm0.length // rows
    manifests = {
        index: RowBuildManifest.create(
            tile_id=tile.id, target_zoom=tile.max_zoom, mipmap=0,
            row_index=index, build_generation=1,
            sources=bytes([TARGET] * tile.chunks_per_row),
            compressed_data=data[mm0.startpos + index * row_bytes:
                                 mm0.startpos + (index + 1) * row_bytes],
        )
        for index in range(rows)
    }
    return data, manifests


def _kept_levels(tile, data, first=COARSE, fill=0xEE):
    """``data`` with the file's own levels from ``first`` on."""
    expected = bytearray(data)
    for mm in _levels(tile, first):
        expected[mm.startpos:mm.endpos] = bytes([fill]) * mm.length
    return bytes(expected)


def _paths(cache, tile):
    return cache._paths_for(tile.row, tile.col, tile.maptype,
                            tile.tilename_zoom, tile.max_zoom)


def _entry(cache, tile):
    dds_path, ddm_path = _paths(cache, tile)
    with open(ddm_path, encoding="utf-8") as f:
        meta = json.load(f)
    with open(dds_path, "rb") as f:
        raw = f.read()
    return meta, raw


def _temp_files(root):
    return [name for _dir, _sub, names in os.walk(root)
            for name in names if ".tmp." in name]


def _replaced_textures(monkeypatch):
    real, targets = os.replace, []

    def replace(src, dst):
        if str(dst).endswith(".dds"):
            targets.append(dst)
        return real(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    return targets


def _store(cache, tile, data, manifests):
    return cache.store(tile.id, tile.max_zoom, data, tile, mm0_manifest=manifests)


# ------------------------------------------------------------------ in place

def test_complete_store_writes_only_the_levels_the_file_lacks(
        cache, tile, counted, monkeypatch, tmp_path):
    _store_levels(cache, tile)
    replaced = _replaced_textures(monkeypatch)
    counted.clear()
    data, manifests = _whole(tile)

    assert _store(cache, tile, data, manifests)

    meta, raw = _entry(cache, tile)
    assert raw == _kept_levels(tile, data)
    new = sum(mm.length for mm in _levels(tile, 0, COARSE))
    kept = sum(mm.length for mm in _levels(tile, COARSE))
    # The header is the file's already: not written again.
    assert counted["cache_write_bytes_complete"] == new
    assert counted["cache_write_bytes_complete_kept"] == kept
    assert counted["dds_cache_complete_in_place"] == 1
    assert "dds_cache_complete_in_place_failed" not in counted
    assert replaced == []
    assert _temp_files(str(tmp_path)) == []
    assert meta["populated_mipmaps"] == list(range(tile.dds.mipMapCount))
    assert meta["partial_mipmaps"] == {}
    assert cache.load(tile.id, tile.max_zoom, tile) == raw


def test_a_different_header_is_written_too(cache, tile, counted):
    _store_levels(cache, tile, header=b"DDS " + b"\x01" * 124)
    counted.clear()
    data, manifests = _whole(tile)
    assert _store(cache, tile, data, manifests)
    _meta, raw = _entry(cache, tile)
    assert raw[:128] == data[:128]
    new = sum(mm.length for mm in _levels(tile, 0, COARSE))
    assert counted["cache_write_bytes_complete"] == 128 + new


def test_rows_of_the_entry_are_retired(cache, tile, counted, monkeypatch):
    # Row records (rows written into the file: test_rows_in_place.py).
    monkeypatch.setattr(ddc, "ROWS_IN_PLACE", False)
    _store_levels(cache, tile)
    data, manifests = _whole(tile)
    mm0 = tile.dds.mipmap_list[0]
    row_bytes = mm0.length // 4
    assert cache.append_partial_row(
        tile.id, tile.max_zoom, tile, 0, data[mm0.startpos:mm0.startpos + row_bytes],
        4, manifest=manifests[0])
    _dds_path, ddm_path = _paths(cache, tile)
    assert os.path.exists(cache._row_records_path(ddm_path))
    queued = []
    second = data[mm0.startpos + row_bytes:mm0.startpos + 2 * row_bytes]
    assert cache.enqueue_partial_row(
        tile.id, tile.max_zoom, tile, 1, second, 4, manifest=manifests[1],
        completion_callback=lambda ok, row: queued.append((row, ok)))

    assert _store(cache, tile, data, manifests)

    assert counted["dds_cache_complete_in_place"] == 1
    assert not os.path.exists(cache._row_records_path(ddm_path))
    assert queued == [(1, True)]
    assert counted["partial_rows_superseded"] == 1
    meta, _raw = _entry(cache, tile)
    assert meta["partial_mipmaps"] == {}


def test_a_reader_holding_the_file_does_not_block_the_store(cache, tile, counted):
    """aofast.c opens cache files with share read, write and delete."""
    _store_levels(cache, tile)
    dds_path, _ddm = _paths(cache, tile)
    reader = _open_like_aofast(dds_path)
    data, manifests = _whole(tile)
    try:
        assert _store(cache, tile, data, manifests)
        level = tile.dds.mipmap_list[COARSE + 1]
        reader.seek(level.startpos)
        assert reader.read(level.length) == bytes([0xEE]) * level.length
        mm0 = tile.dds.mipmap_list[0]
        reader.seek(mm0.startpos)
        assert reader.read(mm0.length) == data[mm0.startpos:mm0.endpos]
    finally:
        reader.close()
    assert counted["dds_cache_complete_in_place"] == 1
    assert "dds_cache_replace_retried" not in counted
    assert "dds_cache_replace_refused" not in counted


def _open_like_aofast(path):
    if os.name != "nt":
        return open(path, "rb")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    generic_read, open_existing = 0x80000000, 3
    share_all = 0x1 | 0x2 | 0x4  # read | write | delete
    handle = kernel32.CreateFileW(path, generic_read, share_all, None,
                                  open_existing, 0x80, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    return os.fdopen(fd, "rb", buffering=0)


# ------------------------------------------------------------------ failures

def _old_entry_is_intact(cache, tile, before_meta, before_raw):
    meta, raw = _entry(cache, tile)
    assert meta == before_meta
    assert meta["populated_mipmaps"] == list(range(COARSE, tile.dds.mipMapCount))
    for mm in _levels(tile, COARSE):
        assert raw[mm.startpos:mm.endpos] == before_raw[mm.startpos:mm.endpos]
    assert cache.load_metadata(tile.id, tile.max_zoom, tile) is not None
    assert cache.finest_level(tile.row, tile.col, tile.maptype,
                              tile.tilename_zoom, tile.max_zoom) == COARSE


@pytest.mark.parametrize("where", ["metadata", "sync"])
def test_a_failure_midway_leaves_the_old_levels_valid(
        cache, tile, counted, monkeypatch, where):
    _store_levels(cache, tile)
    before_meta, before_raw = _entry(cache, tile)
    data, manifests = _whole(tile)
    meta = cache._build_ddm(tile, tile.max_zoom, "BC1", "ISPC",
                            mm0_manifest=manifests, disk_compression="none")

    def fail(*_args, **_kwargs):
        raise OSError("injected")

    dds_path, ddm_path = _paths(cache, tile)
    with monkeypatch.context() as patch:
        if where == "metadata":
            patch.setattr(cache, "_write_ddm", fail)
        else:
            patch.setattr(ddc.os, "fsync", fail)
        assert not cache._store_complete_in_place(
            tile.id, tile, tile.max_zoom, data, meta, manifests, dds_path, ddm_path)

    assert counted["dds_cache_complete_in_place_failed"] == 1
    assert "dds_cache_complete_in_place" not in counted
    _old_entry_is_intact(cache, tile, before_meta, before_raw)


def test_a_failed_in_place_store_falls_back_to_the_whole_file(
        cache, tile, counted, monkeypatch):
    _store_levels(cache, tile)
    data, manifests = _whole(tile)
    real_write = cache._write_ddm
    calls = []

    def write_once_failing(path, meta):
        calls.append(path)
        if len(calls) == 1:
            raise OSError("injected")
        return real_write(path, meta)

    monkeypatch.setattr(cache, "_write_ddm", write_once_failing)
    assert _store(cache, tile, data, manifests)

    assert counted["dds_cache_complete_in_place_failed"] == 1
    assert "dds_cache_complete_in_place" not in counted
    meta, raw = _entry(cache, tile)
    assert raw == data
    assert 0 in meta["populated_mipmaps"]


# ------------------------------------------------------------------ old path

def _assert_whole_file_path(cache, tile, counted, data, replaced):
    meta, raw = _entry(cache, tile)
    assert raw == data
    assert 0 in meta["populated_mipmaps"]
    assert "dds_cache_complete_in_place" not in counted
    assert replaced, "the whole file was moved into place"


def test_a_file_of_another_size_takes_the_whole_file_path(
        cache, tile, counted, monkeypatch):
    _store_levels(cache, tile)
    dds_path, _ddm = _paths(cache, tile)
    with open(dds_path, "r+b") as f:
        f.truncate(tile.dds.total_size - 16)
    replaced = _replaced_textures(monkeypatch)
    data, manifests = _whole(tile)
    assert _store(cache, tile, data, manifests)
    _assert_whole_file_path(cache, tile, counted, data, replaced)


def test_a_complete_entry_is_written_whole_again(cache, tile, counted, monkeypatch):
    first, first_manifests = _whole(tile, base=0x10)
    assert _store(cache, tile, first, first_manifests)
    replaced = _replaced_textures(monkeypatch)
    data, manifests = _whole(tile)
    assert _store(cache, tile, data, manifests)
    _assert_whole_file_path(cache, tile, counted, data, replaced)


def test_the_switch_turns_it_off(cache, tile, counted, monkeypatch):
    monkeypatch.setattr(ddc, "COMPLETE_IN_PLACE", False)
    _store_levels(cache, tile)
    replaced = _replaced_textures(monkeypatch)
    data, manifests = _whole(tile)
    assert _store(cache, tile, data, manifests)
    _assert_whole_file_path(cache, tile, counted, data, replaced)


def test_a_compressed_cache_takes_the_whole_file_path(tmp_path, tile, counted, monkeypatch):
    if not ddc._HAS_ZSTD:
        pytest.skip("zstandard not installed")
    monkeypatch.setattr(_CFG.pydds, "dds_compression", "zstd")
    monkeypatch.setattr(_CFG.pydds, "serve_from_disk", False)
    compressed = DynamicDDSCache(str(tmp_path), max_size_mb=100)
    try:
        assert compressed._compression == "zstd"
        _store_levels(compressed, tile)
        data, manifests = _whole(tile)
        meta = compressed._build_ddm(tile, tile.max_zoom, "BC1", "ISPC",
                                     mm0_manifest=manifests, disk_compression="none")
        dds_path, ddm_path = _paths(compressed, tile)
        assert not compressed._store_complete_in_place(
            tile.id, tile, tile.max_zoom, data, meta, manifests, dds_path, ddm_path)
        assert _store(compressed, tile, data, manifests)
        assert "dds_cache_complete_in_place" not in counted
        assert compressed.load(tile.id, tile.max_zoom, tile) == data
    finally:
        compressed.close()


def test_level_stores_after_an_in_place_store_find_it_complete(cache, tile, counted):
    _store_levels(cache, tile)
    data, manifests = _whole(tile)
    assert _store(cache, tile, data, manifests)
    # A late level store of the same texture changes nothing.
    _store_levels(cache, tile, first=2, fill=0x99)
    _meta, raw = _entry(cache, tile)
    assert raw == _kept_levels(tile, data)


def test_concurrent_level_store_and_in_place_store_serialize(cache, tile):
    """Both run under the texture's lock: the file and its metadata agree."""
    _store_levels(cache, tile)
    data, manifests = _whole(tile)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(_store(cache, tile, data, manifests))),
        threading.Thread(target=lambda: results.append(
            _store_levels(cache, tile, first=2, fill=0x77) is None)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert all(results)
    meta, raw = _entry(cache, tile)
    assert meta["populated_mipmaps"] == list(range(tile.dds.mipMapCount))
    assert cache.load(tile.id, tile.max_zoom, tile) == raw


def test_recent_tail_only_after_successful_publication(cache, tile, monkeypatch):
    from autoortho.aopipeline import AoFast
    native = AoFast.load()
    if not native or not native.recent_supported:
        pytest.skip("recent DDS native library unavailable")
    monkeypatch.setattr(ddc, "_recent_dds", True)
    native.configure_recent(32 << 20)
    try:
        _store_levels(cache, tile)
        assert native.recent_stats()["puts"] == 1
        _store_levels(cache, tile, first=3)
        assert native.recent_stats()["resident"] == 0

        def fail(*args):
            raise OSError("metadata failed")
        monkeypatch.setattr(cache, "_write_ddm", fail)
        with pytest.raises(AssertionError):
            _store_levels(cache, _Tile(row=22222))
        assert native.recent_stats()["puts"] == 1
    finally:
        native.configure_recent(0)


def test_recent_tail_respects_ram_brake(cache, tile, monkeypatch):
    from autoortho.aopipeline import AoFast
    native = AoFast.load()
    if not native or not native.recent_supported:
        pytest.skip("recent DDS native library unavailable")
    monkeypatch.setattr(ddc, "_recent_dds", True)
    native.configure_recent(32 << 20)
    try:
        _store_levels(cache, tile)
        assert native.stats()["recent_resident"] > 0
        monkeypatch.setattr(ddc, "memory_tight", lambda: True)
        assert native.stats()["recent_resident"] == 0
        _store_levels(cache, _Tile(row=22222))
        assert native.recent_stats()["puts"] == 1
        assert native.recent_stats()["resident"] == 0
        monkeypatch.setattr(ddc, "memory_tight", lambda: False)
        _store_levels(cache, _Tile(row=33333))
        assert native.stats()["recent_resident"] > 0
    finally:
        native.configure_recent(0)
