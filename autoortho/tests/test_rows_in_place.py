"""Write-once rows, part 2 (OrthoStreamXP gap plan, item 8): rows written into
the texture's cache file.

A row of an entry the in-place complete store (A3) writes into goes to its
place in that file instead of a row record: written, synced, and only then
named in the metadata (``partial_mipmaps["0"]["in_file"]``). Reads check
every such row against its manifest. The complete store reads them back and
keeps those equal to its own bytes, so level 0 is written once.
"""

import json
import os

import pytest

from autoortho.aopipeline import dynamic_dds_cache as ddc
from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
from autoortho.dds_manifest import RowBuildManifest
from autoortho.tests.test_dynamic_dds_cache_in_place import (  # noqa: F401 (fixtures)
    COARSE,
    PLAIN_HEADER,
    TARGET,
    _entry,
    _kept_levels,
    _levels,
    _paths,
    _store,
    _store_levels,
    _whole,
    cache,
    cfg,
    counted,
    tile,
)

ROWS = 4  # a 1024 px texture: four rows of 256 px


def _row_bytes(tile):
    return tile.dds.mipmap_list[0].length // ROWS


def _row_of(tile, data, index):
    start = tile.dds.mipmap_list[0].startpos + index * _row_bytes(tile)
    return data[start:start + _row_bytes(tile)]


def _manifest(tile, index, data, generation=1):
    return RowBuildManifest.create(
        tile_id=tile.id, target_zoom=tile.max_zoom, mipmap=0, row_index=index,
        build_generation=generation, sources=bytes([TARGET] * tile.chunks_per_row),
        compressed_data=data,
    )


def _append(cache, tile, index, data, generation=1):
    return cache.append_partial_row(
        tile.id, tile.max_zoom, tile, index, data, ROWS,
        manifest=_manifest(tile, index, data, generation))


def _rows_path(cache, tile):
    _dds, ddm = _paths(cache, tile)
    return cache._row_records_path(ddm)


def _meta(cache, tile):
    _dds, ddm = _paths(cache, tile)
    with open(ddm, encoding="utf-8") as f:
        return json.load(f)


def _file_row(cache, tile, index):
    dds_path, _ddm = _paths(cache, tile)
    with open(dds_path, "rb") as f:
        f.seek(tile.dds.mipmap_list[0].startpos + index * _row_bytes(tile))
        return f.read(_row_bytes(tile))


def _corrupt_row(cache, tile, index):
    dds_path, _ddm = _paths(cache, tile)
    with open(dds_path, "r+b") as f:
        f.seek(tile.dds.mipmap_list[0].startpos + index * _row_bytes(tile) + 100)
        f.write(b"\x99" * 64)


# ------------------------------------------------------------------ defaults

def test_the_switch_is_on_by_default(monkeypatch):
    monkeypatch.delenv("AO_DDS_ROWS_IN_PLACE", raising=False)
    assert ddc.ROWS_IN_PLACE is True
    assert ddc._env_flag("AO_DDS_ROWS_IN_PLACE", True) is True
    monkeypatch.setenv("AO_DDS_ROWS_IN_PLACE", "0")
    assert ddc._env_flag("AO_DDS_ROWS_IN_PLACE", True) is False


# ------------------------------------------------------------ the row write

def test_a_row_goes_into_the_file_of_an_entry_with_levels(cache, tile, counted):
    _store_levels(cache, tile)
    data, _manifests = _whole(tile)
    counted.clear()
    row = _row_of(tile, data, 1)

    assert _append(cache, tile, 1, row)

    assert not os.path.exists(_rows_path(cache, tile))
    assert _file_row(cache, tile, 1) == row
    entry = _meta(cache, tile)["partial_mipmaps"]["0"]
    assert entry["in_file"] == [1]
    assert entry["covered"] == [1]
    assert entry["row_revisions"] == {"1": 1}
    assert counted["partial_rows_written_in_place"] == 1
    assert counted["partial_rows_written_in_place_bytes"] == len(row)
    # Counted with the row records: exactly the row, no record header.
    assert counted["cache_write_bytes_rows"] == len(row)
    # The row and then the metadata, each synced.
    assert counted["cache_fsyncs"] >= 2
    # The levels the file holds are untouched; level 0 is not advertised.
    meta, raw = _entry(cache, tile)
    assert 0 not in meta["populated_mipmaps"]
    for mm in _levels(tile, COARSE):
        assert raw[mm.startpos:mm.endpos] == bytes([0xEE]) * mm.length
    assert cache.load_metadata(tile.id, tile.max_zoom, tile) is not None


def test_rows_in_the_file_are_loaded_and_checked(cache, tile, counted):
    _store_levels(cache, tile)
    data, _manifests = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, data, 0))
    assert _append(cache, tile, 2, _row_of(tile, data, 2))
    counted.clear()

    loaded = cache.load_partial_rows(tile.id, tile.max_zoom, tile)
    assert loaded == {0: _row_of(tile, data, 0), 2: _row_of(tile, data, 2)}
    assert counted["partial_rows_loaded_in_file"] == 2
    # No row records to read.
    assert "partial_rows_read_calls" not in counted

    counted.clear()
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile, rows={2, 3}) == {
        2: _row_of(tile, data, 2)}
    # Only the row asked for was read; row 3 is not covered: no records read.
    assert counted["partial_rows_in_file_read_bytes"] == _row_bytes(tile)
    assert "partial_rows_read_calls" not in counted


def test_a_torn_row_is_refused(cache, tile, counted):
    _store_levels(cache, tile)
    data, _manifests = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, data, 0))
    assert _append(cache, tile, 1, _row_of(tile, data, 1))
    # A crash while a newer revision of row 0 was written: bytes the
    # metadata's checksum does not match.
    _corrupt_row(cache, tile, 0)
    counted.clear()
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile) == {
        1: _row_of(tile, data, 1)}
    assert counted["partial_rows_in_file_refused"] == 1


def test_a_crash_before_the_metadata_names_the_row_leaves_no_row(
        cache, tile, counted):
    _store_levels(cache, tile)
    data, manifests = _whole(tile)
    before = _meta(cache, tile)

    def crash(path, meta):
        raise OSError("power cut")

    cache._write_ddm = crash
    try:
        assert not _append(cache, tile, 0, _row_of(tile, data, 0))
    finally:
        del cache._write_ddm
    # The row's bytes are in the file, but nothing names them.
    assert _file_row(cache, tile, 0) == _row_of(tile, data, 0)
    assert _meta(cache, tile) == before
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile) == {}
    # The complete store writes level 0 whole: it keeps no row unnamed.
    counted.clear()
    assert _store(cache, tile, data, manifests)
    assert "dds_cache_complete_rows_in_file_read_bytes" not in counted
    _meta_after, raw = _entry(cache, tile)
    assert raw == _kept_levels(tile, data)


def test_a_newer_revision_written_in_place_replaces_the_row(cache, tile):
    _store_levels(cache, tile)
    old, _ = _whole(tile, base=0x50)
    new, _ = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, old, 0), generation=1)
    assert _append(cache, tile, 0, _row_of(tile, new, 0), generation=2)
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile) == {
        0: _row_of(tile, new, 0)}
    entry = _meta(cache, tile)["partial_mipmaps"]["0"]
    assert entry["in_file"] == [0] and entry["row_revisions"] == {"0": 2}
    # An older revision is not written over it.
    assert _append(cache, tile, 0, _row_of(tile, old, 0), generation=1)
    assert _file_row(cache, tile, 0) == _row_of(tile, new, 0)


def test_a_row_that_goes_to_the_records_leaves_the_file(cache, tile, monkeypatch):
    _store_levels(cache, tile)
    old, _ = _whole(tile, base=0x50)
    new, _ = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, old, 0), generation=1)
    monkeypatch.setattr(ddc, "ROWS_IN_PLACE", False)
    assert _append(cache, tile, 0, _row_of(tile, new, 0), generation=2)
    assert os.path.exists(_rows_path(cache, tile))
    entry = _meta(cache, tile)["partial_mipmaps"]["0"]
    assert "in_file" not in entry
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile) == {
        0: _row_of(tile, new, 0)}


def test_rows_in_the_file_and_in_records_are_both_loaded(cache, tile, monkeypatch):
    _store_levels(cache, tile)
    data, _ = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, data, 0))
    monkeypatch.setattr(ddc, "ROWS_IN_PLACE", False)
    assert _append(cache, tile, 3, _row_of(tile, data, 3))
    entry = _meta(cache, tile)["partial_mipmaps"]["0"]
    assert entry["in_file"] == [0] and entry["covered"] == [0, 3]
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile) == {
        0: _row_of(tile, data, 0), 3: _row_of(tile, data, 3)}
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile, rows={3}) == {
        3: _row_of(tile, data, 3)}


def test_the_queue_writes_rows_into_the_file(cache, tile, counted):
    _store_levels(cache, tile)
    data, manifests = _whole(tile)
    done = []
    assert cache.enqueue_partial_row(
        tile.id, tile.max_zoom, tile, 2, _row_of(tile, data, 2), ROWS,
        manifest=manifests[2], completion_callback=lambda ok, row: done.append((row, ok)))
    assert cache.flush_partial_rows(timeout=5)
    assert done == [(2, True)]
    assert not os.path.exists(_rows_path(cache, tile))
    assert _meta(cache, tile)["partial_mipmaps"]["0"]["in_file"] == [2]


# ------------------------------------------------------------ when it is not

def test_an_entry_without_levels_takes_row_records(cache, tile):
    data, _ = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, data, 0))
    assert os.path.exists(_rows_path(cache, tile))
    entry = _meta(cache, tile)["partial_mipmaps"]["0"]
    # The metadata of round 2, key for key.
    assert entry == {
        "unit": "chunk_row", "total": ROWS, "covered": [0], "degraded": [],
        "revision": 1, "row_revisions": {"0": 1},
    }


def test_the_switch_turns_it_off(cache, tile, monkeypatch):
    monkeypatch.setattr(ddc, "ROWS_IN_PLACE", False)
    _store_levels(cache, tile)
    data, _ = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, data, 0))
    assert os.path.exists(_rows_path(cache, tile))
    assert "in_file" not in _meta(cache, tile)["partial_mipmaps"]["0"]


def test_without_the_in_place_complete_store_rows_take_records(cache, tile, monkeypatch):
    monkeypatch.setattr(ddc, "COMPLETE_IN_PLACE", False)
    _store_levels(cache, tile)
    data, _ = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, data, 0))
    assert os.path.exists(_rows_path(cache, tile))


def test_a_compressed_cache_takes_row_records(cache, tile):
    _store_levels(cache, tile)
    cache._compression = "zstd"
    data, _ = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, data, 0))
    assert os.path.exists(_rows_path(cache, tile))


def test_a_file_of_another_size_takes_row_records(cache, tile):
    _store_levels(cache, tile)
    dds_path, _ddm = _paths(cache, tile)
    with open(dds_path, "ab") as f:
        f.write(b"\x00")
    data, _ = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, data, 0))
    assert os.path.exists(_rows_path(cache, tile))


def test_an_entry_being_healed_takes_row_records(cache, tile):
    _store_levels(cache, tile)
    _dds_path, ddm_path = _paths(cache, tile)
    meta = _meta(cache, tile)
    meta["needs_healing"] = True
    with open(ddm_path, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    data, _ = _whole(tile)
    _append(cache, tile, 0, _row_of(tile, data, 0))
    assert "in_file" not in ((_meta(cache, tile).get("partial_mipmaps") or {}).get("0") or {})


# ------------------------------------------------------- the complete store

def test_the_complete_store_keeps_the_rows_the_file_holds(cache, tile, counted):
    _store_levels(cache, tile)
    data, manifests = _whole(tile)
    for index in (0, 1):
        assert _append(cache, tile, index, _row_of(tile, data, index))
    counted.clear()

    assert _store(cache, tile, data, manifests)

    meta, raw = _entry(cache, tile)
    assert raw == _kept_levels(tile, data)
    assert meta["populated_mipmaps"] == list(range(tile.dds.mipMapCount))
    assert meta["partial_mipmaps"] == {}
    row = _row_bytes(tile)
    new = sum(mm.length for mm in _levels(tile, 0, COARSE))
    kept = sum(mm.length for mm in _levels(tile, COARSE))
    assert counted["dds_cache_complete_in_place"] == 1
    assert counted["dds_cache_complete_rows_in_file_kept"] == 2
    assert counted["dds_cache_complete_rows_in_file_read_bytes"] == 2 * row
    assert "dds_cache_complete_rows_in_file_differed" not in counted
    assert counted["cache_write_bytes_complete"] == new - 2 * row
    assert counted["cache_write_bytes_complete_kept"] == kept + 2 * row
    assert cache.load(tile.id, tile.max_zoom, tile) == raw


def test_a_row_in_the_file_that_differs_is_written(cache, tile, counted):
    _store_levels(cache, tile)
    old, _ = _whole(tile, base=0x50)
    data, manifests = _whole(tile)
    assert _append(cache, tile, 1, _row_of(tile, old, 1))
    assert _append(cache, tile, 2, _row_of(tile, data, 2))
    # And a crash tore row 2 after its metadata was written.
    _corrupt_row(cache, tile, 2)
    counted.clear()

    assert _store(cache, tile, data, manifests)

    _meta_after, raw = _entry(cache, tile)
    assert raw == _kept_levels(tile, data)
    assert "dds_cache_complete_rows_in_file_kept" not in counted
    assert counted["dds_cache_complete_rows_in_file_differed"] == 2
    new = sum(mm.length for mm in _levels(tile, 0, COARSE))
    assert counted["cache_write_bytes_complete"] == new


def test_rows_between_kept_rows_are_written(cache, tile, counted):
    _store_levels(cache, tile)
    data, manifests = _whole(tile)
    for index in (0, 2):
        assert _append(cache, tile, index, _row_of(tile, data, index))
    counted.clear()
    assert _store(cache, tile, data, manifests)
    _meta_after, raw = _entry(cache, tile)
    assert raw == _kept_levels(tile, data)
    assert counted["dds_cache_complete_rows_in_file_kept"] == 2


def test_rows_in_the_file_survive_a_level_store(cache, tile):
    _store_levels(cache, tile)
    data, _ = _whole(tile)
    assert _append(cache, tile, 3, _row_of(tile, data, 3))
    _store_levels(cache, tile, first=2, fill=0xDD)
    entry = _meta(cache, tile)["partial_mipmaps"]["0"]
    assert entry["in_file"] == [3]
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile) == {
        3: _row_of(tile, data, 3)}


def test_a_level_store_into_a_new_file_forgets_rows_in_the_file(cache, tile, counted):
    _store_levels(cache, tile)
    data, _ = _whole(tile)
    assert _append(cache, tile, 3, _row_of(tile, data, 3))
    dds_path, _ddm = _paths(cache, tile)
    os.remove(dds_path)
    counted.clear()
    _store_levels(cache, tile, first=2, fill=0xDD)
    meta = _meta(cache, tile)
    assert meta["partial_mipmaps"] == {}
    assert meta["mm0_manifest"]["rows"] == {}
    assert counted["partial_rows_in_file_dropped"] == 1
    assert cache.load_metadata(tile.id, tile.max_zoom, tile) is not None
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile) == {}


# ------------------------------------------------------------- the metadata

def _partial_meta(in_file, covered=(0, 1)):
    tile_id = "21728_34432_BI_12"
    manifests = {
        str(row): RowBuildManifest.create(
            tile_id=tile_id, target_zoom=16, mipmap=0, row_index=row,
            build_generation=1, sources=bytes([TARGET] * 4),
            compressed_data=b"r" * 16,
        ).to_dict()
        for row in covered
    }
    entry = {
        "unit": "chunk_row", "total": 4, "covered": list(covered), "degraded": [],
        "revision": 1, "row_revisions": {str(row): 1 for row in covered},
    }
    if in_file is not None:
        entry["in_file"] = in_file
    return {
        "v": ddc.DDM_VERSION, "tile_row": 21728, "tile_col": 34432, "map": "BI",
        "zl": 12, "max_zl": 16, "w": 1024, "h": 1024, "mm": 11,
        "populated_mipmaps": [4, 5, 6, 7, 8, 9, 10],
        "partial_mipmaps": {"0": entry},
        "mm0_manifest": {"target_zoom": 16, "rows": manifests},
    }


@pytest.mark.parametrize("in_file, valid", [
    (None, True),
    ([], True),
    ([1], True),
    ([0, 1], True),
    ([2], False),       # not covered
    ([1, 1], False),    # twice
    (["1"], False),
    ("1", False),
])
def test_the_metadata_names_only_covered_rows_in_the_file(in_file, valid):
    assert DynamicDDSCache._validate_ddm(_partial_meta(in_file)) is valid


def test_forgetting_rows_in_the_file_keeps_the_metadata_valid():
    meta = _partial_meta([1])
    assert DynamicDDSCache._drop_rows_in_file(meta) == 1
    entry = meta["partial_mipmaps"]["0"]
    assert entry["covered"] == [0] and entry["row_revisions"] == {"0": 1}
    assert set(meta["mm0_manifest"]["rows"]) == {"0"}
    assert "in_file" not in entry
    assert DynamicDDSCache._validate_ddm(meta)

    meta = _partial_meta([0, 1])
    assert DynamicDDSCache._drop_rows_in_file(meta) == 2
    assert meta["partial_mipmaps"] == {}
    assert meta["mm0_manifest"]["rows"] == {}
    assert DynamicDDSCache._validate_ddm(meta)
    assert DynamicDDSCache._drop_rows_in_file(_partial_meta(None)) == 0


# ----------------------------------------- metadata whose file is gone (review)

def _store_level(cache, tile, level, fill):
    mm = tile.dds.mipmap_list[level]
    return cache.store_incremental(
        tile.id, tile.max_zoom, tile.row, tile.col, tile.maptype,
        tile.tilename_zoom, PLAIN_HEADER, tile.dds.total_size, tile.dds.width,
        tile.dds.height, tile.dds.mipMapCount,
        {level: bytes([fill]) * mm.length}, {level: (mm.startpos, mm.length)},
    )


def test_a_level_store_without_the_file_names_only_its_own_levels(cache, tile, counted):
    _store_levels(cache, tile)
    dds_path, _ddm = _paths(cache, tile)
    os.remove(dds_path)  # deleted under its metadata
    assert _store_level(cache, tile, 2, 0x22)
    meta, raw = _entry(cache, tile)
    # The new file holds level 2 alone: the levels the old file held are not
    # named (its zeros were served as black levels).
    assert meta["populated_mipmaps"] == [2]
    mm = tile.dds.mipmap_list[2]
    assert raw[mm.startpos:mm.endpos] == bytes([0x22]) * mm.length
    assert counted["dds_cache_store_levels_without_file"] == 1
    # The levels it named are stored again when they come, not skipped as
    # saved already.
    _store_levels(cache, tile)
    meta, raw = _entry(cache, tile)
    assert meta["populated_mipmaps"] == [2] + [mm.idx for mm in _levels(tile, COARSE)]
    for mm in _levels(tile, COARSE):
        assert raw[mm.startpos:mm.endpos] == bytes([0xEE]) * mm.length


def test_rows_in_a_file_that_is_gone_are_dropped_and_records_kept(cache, tile, counted):
    _store_levels(cache, tile)
    data, _manifests = _whole(tile)
    assert _append(cache, tile, 1, _row_of(tile, data, 1))  # into the file
    assert _meta(cache, tile)["partial_mipmaps"]["0"]["in_file"] == [1]
    dds_path, _ddm = _paths(cache, tile)
    os.remove(dds_path)
    assert _store_level(cache, tile, 2, 0x22)
    meta = _meta(cache, tile)
    assert meta["populated_mipmaps"] == [2]
    # The row was in the file that is gone.
    assert "0" not in meta.get("partial_mipmaps", {})
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile) == {}


def test_a_rows_only_entry_keeps_its_records_at_its_first_level_store(cache, tile, counted):
    # No .dds by design: its row records are kept, its level goes in.
    data, _manifests = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, data, 0))
    dds_path, _ddm = _paths(cache, tile)
    assert not os.path.exists(dds_path)
    assert os.path.exists(_rows_path(cache, tile))
    assert _store_level(cache, tile, 2, 0x22)
    assert _meta(cache, tile)["populated_mipmaps"] == [2]
    assert "dds_cache_store_levels_without_file" not in counted
    assert cache.load_partial_rows(tile.id, tile.max_zoom, tile) == {0: _row_of(tile, data, 0)}


def _evict_before_metadata(cache, monkeypatch):
    """The eviction deletes the entry (it takes no texture lock) just before
    the writer writes its metadata."""
    real = cache._write_ddm
    seen = []

    def write(ddm_path, meta):
        if not seen:
            seen.append(ddm_path)
            dds_path = ddm_path[:-len(".ddm")] + ".dds"
            cache._delete_pair(dds_path, ddm_path)
        return real(ddm_path, meta)

    monkeypatch.setattr(cache, "_write_ddm", write)
    return seen


def test_a_row_written_while_the_entry_is_evicted_leaves_no_metadata(
        cache, tile, counted, monkeypatch):
    _store_levels(cache, tile)
    data, _manifests = _whole(tile)
    dds_path, ddm_path = _paths(cache, tile)
    assert ddm_path.endswith(".ddm") and dds_path == ddm_path[:-4] + ".dds"
    seen = _evict_before_metadata(cache, monkeypatch)
    assert not _append(cache, tile, 1, _row_of(tile, data, 1))
    assert seen
    # Neither a .ddm without its .dds nor row records are left.
    assert not os.path.exists(ddm_path)
    assert not os.path.exists(dds_path)
    assert not os.path.exists(_rows_path(cache, tile))
    assert counted["partial_rows_entry_gone_while_written"] == 1
    assert counted["dds_cache_entry_gone_under_write"] == 1


def test_a_level_store_while_the_entry_is_evicted_fails(cache, tile, counted, monkeypatch):
    _store_levels(cache, tile)
    dds_path, ddm_path = _paths(cache, tile)
    _evict_before_metadata(cache, monkeypatch)
    # Its images must not be let go: the store did not land.
    assert not _store_level(cache, tile, 2, 0x22)
    assert not os.path.exists(ddm_path)
    assert not os.path.exists(dds_path)
    assert counted["dds_cache_entry_gone_under_write"] == 1


def test_a_rows_only_row_needs_no_file(cache, tile, counted):
    data, _manifests = _whole(tile)
    assert _append(cache, tile, 0, _row_of(tile, data, 0))
    _dds_path, ddm_path = _paths(cache, tile)
    assert os.path.exists(ddm_path)
    assert "dds_cache_entry_gone_under_write" not in counted


# --------------------------------------- level reads and rows in place (review)

def _read_coarse(cache, tile):
    return cache.read_levels(
        tile.row, tile.col, tile.maptype, tile.tilename_zoom, tile.max_zoom,
        tile.dds.total_size, {COARSE: None})


def _age(path, ns=1_600_000_000 * 10 ** 9):
    """An old modification time: the next write changes it for sure."""
    os.utime(path, ns=(ns, ns))


def test_a_level_read_passes_a_row_written_into_the_file_meanwhile(
        cache, tile, counted, monkeypatch):
    _store_levels(cache, tile)
    data, _manifests = _whole(tile)
    dds_path, _ddm = _paths(cache, tile)
    _age(dds_path)
    real = cache._level_read_info
    rows = []

    def info_then_row(*args):
        found = real(*args)
        if not rows:
            # A row of level 0 goes into the file between the look at the
            # entry and the read.
            rows.append(_append(cache, tile, 1, _row_of(tile, data, 1)))
        return found

    monkeypatch.setattr(cache, "_level_read_info", info_then_row)
    out = _read_coarse(cache, tile)
    assert rows == [True]
    assert _meta(cache, tile)["partial_mipmaps"]["0"]["in_file"] == [1]
    mm = tile.dds.mipmap_list[COARSE]
    assert out == {COARSE: bytes([0xEE]) * mm.length}
    assert counted["dds_file_level_row_writes_passed"] >= 1
    assert "dds_file_level_changed_while_read" not in counted


def test_a_level_read_still_refuses_a_write_to_its_levels(cache, tile, counted, monkeypatch):
    _store_levels(cache, tile)
    dds_path, _ddm = _paths(cache, tile)
    mm = tile.dds.mipmap_list[COARSE]
    real = cache._level_read_info
    times = []

    def info_then_level_write(*args):
        found = real(*args)
        # Another store rewrites the level each time (not a row write).
        times.append(1)
        with open(dds_path, "r+b") as f:
            f.seek(mm.startpos)
            f.write(bytes([0x10 + len(times)]) * 16)
        # Whole seconds: NTFS keeps 100 ns steps, so 1 ns apart would look
        # like no change on Windows.
        _age(dds_path, ns=(1_600_000_000 + len(times)) * 10 ** 9)
        return found

    monkeypatch.setattr(cache, "_level_read_info", info_then_level_write)
    assert _read_coarse(cache, tile) == {}
    assert counted["dds_file_level_changed_while_read"] == 1
    assert "dds_file_level_row_writes_passed" not in counted


def test_row_write_signatures_lead_back_to_the_last_other_change(cache):
    path = "x.dds"
    a, b, c, d = (100, 1), (100, 2), (100, 3), (100, 9)
    cache._note_row_write(path, (a, b))
    cache._note_row_write(path, (b, c))
    assert cache._levels_sig(path, c) == a
    assert not cache._levels_changed(path, a, c)
    assert not cache._levels_changed(path, b, c)
    # Anything else is a change.
    assert cache._levels_changed(path, a, d)
    assert cache._levels_changed("y.dds", a, c)
    # A write that changed the size is not a row write alone.
    cache._note_row_write(path, ((100, 3), (200, 4)))
    assert cache._levels_changed(path, a, (200, 4))
    # Bounded.
    for n in range(cache._ROW_WRITE_SIGS_PER_FILE + 10):
        cache._note_row_write(path, ((100, 10 + n), (100, 11 + n)))
    assert len(cache._row_write_sigs[path]) == cache._ROW_WRITE_SIGS_PER_FILE


def test_late_probe_only_fills_an_existing_empty_row(cache, tile):
    original = b"a" * _row_bytes(tile)
    repaired = b"b" * len(original)

    def fill(index):
        return cache.append_partial_row(
            tile.id, tile.max_zoom, tile, index, repaired, ROWS,
            manifest=_manifest(tile, index, repaired), fill_missing_only=True,
        )

    assert not fill(0)
    assert not os.path.exists(_paths(cache, tile)[1])
    _store_levels(cache, tile)
    assert _append(cache, tile, 1, original)
    assert fill(2)
    after = _meta(cache, tile)
    assert not fill(1) and not fill(2)
    assert _meta(cache, tile) == after
    assert _file_row(cache, tile, 1) == original
    assert _file_row(cache, tile, 2) == repaired
    assert after["partial_mipmaps"]["0"]["covered"] == [1, 2]
    assert 0 not in after["populated_mipmaps"]
