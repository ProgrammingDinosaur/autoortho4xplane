"""OrthoStreamXP gap plan, A2: a row reload reads only the rows the tile lacks.

The cache reads only the wanted rows' records (the others are skipped by
their header, neither read nor hashed) and counts what it reads; the tile
asks only for rows it does not hold, and skips the reload when it holds
every row the file has.
"""

import hashlib
import os

import pytest

from autoortho import getortho, pydds
from autoortho.aopipeline import dynamic_dds_cache as ddc
from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
from autoortho.dds_manifest import (
    CompressedRowResult,
    RowBuildManifest,
    manifests_to_dict,
)

HEADER = ddc._ROW_RECORD_HEADER


@pytest.fixture
def counted(monkeypatch):
    counts = {}

    def bump(name, n=1):
        counts[name] = counts.get(name, 0) + n

    monkeypatch.setattr(ddc, "bump_stat", bump)
    return counts


def _record(row, revision, data):
    return HEADER.pack(ddc._ROW_RECORD_MAGIC, ddc._ROW_RECORD_SCHEMA, row,
                       revision, len(data), hashlib.sha256(data).digest()) + data


def _records_file(tmp_path):
    """Eight rows; rows 3 and 5 twice, the second revision newer."""
    records = [(row, 1, bytes([row]) * (100 + row)) for row in range(8)]
    records += [(3, 2, b"three-new" * 10), (5, 4, b"five-new" * 10)]
    path = tmp_path / "entry.ddm.rows"
    path.write_bytes(b"".join(_record(*record) for record in records))
    return str(path), records


# ------------------------------------------------------------------ the cache

def test_only_wanted_rows_are_read(tmp_path, counted):
    path, records = _records_file(tmp_path)

    rows = DynamicDDSCache._read_row_records(path, {3, 5})

    assert rows == {3: (2, b"three-new" * 10), 5: (4, b"five-new" * 10)}
    wanted_data = sum(len(data) for row, _rev, data in records if row in (3, 5))
    skipped = sum(len(data) for row, _rev, data in records if row not in (3, 5))
    assert counted["partial_rows_read_calls"] == 1
    # Every header, and the data of the wanted rows' records only.
    assert counted["partial_rows_read_bytes"] == HEADER.size * len(records) + wanted_data
    assert counted["partial_rows_read_skipped_bytes"] == skipped


def test_without_a_filter_every_row_is_read(tmp_path, counted):
    path, records = _records_file(tmp_path)

    rows = DynamicDDSCache._read_row_records(path)

    assert set(rows) == set(range(8))
    assert rows[3] == (2, b"three-new" * 10)
    assert rows[0] == (1, bytes([0]) * 100)
    assert counted["partial_rows_read_bytes"] == os.path.getsize(path)
    assert "partial_rows_read_skipped_bytes" not in counted


def test_a_truncated_record_of_a_skipped_row_ends_the_read(tmp_path, counted):
    path = tmp_path / "short.ddm.rows"
    good = _record(1, 1, b"good" * 10)
    path.write_bytes(good + _record(2, 1, b"lost" * 10)[:-5])
    assert DynamicDDSCache._read_row_records(str(path), {1}) == {1: (1, b"good" * 10)}
    assert DynamicDDSCache._read_row_records(str(path), {2}) == {}


def test_a_missing_file_reads_nothing(tmp_path, counted):
    assert DynamicDDSCache._read_row_records(str(tmp_path / "none.rows"), {1}) == {}
    assert counted["partial_rows_read_calls"] == 1
    assert "partial_rows_read_bytes" not in counted


# ------------------------------------------------------------------ the tile

def _tile(tmp_path):
    return getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=17)


def _manifest(tile, row, data, generation=3):
    return RowBuildManifest.create(
        tile_id=tile.id, target_zoom=tile.max_zoom, mipmap=0, row_index=row,
        build_generation=generation,
        sources=bytes([pydds.MipmapProvenance.EXACT_TARGET] * tile.chunks_per_row),
        compressed_data=data,
    )


def _metadata(tile, manifests):
    return {
        "mm0_manifest": manifests_to_dict(manifests, target_zoom=tile.max_zoom),
        "partial_mipmaps": {
            "0": {
                "unit": "chunk_row",
                "total": tile.chunks_per_col,
                "covered": sorted(manifests),
                "degraded": [],
                "revision": 3,
                "row_revisions": {str(row): 3 for row in manifests},
            }
        },
    }


def _hold(tile, row, data):
    """Row ``row`` built in this tile, exact, in memory."""
    manifest = _manifest(tile, row, data, generation=9)

    def install(committed):
        buffer = tile.dds.ensure_sparse_mipmap(0, len(data), tile.chunks_per_col)
        buffer.write_at(row * len(data), committed[0].data)

    assert tile._mm0_rows.commit((CompressedRowResult(data, manifest),), install)


class _Cache:
    """A cache whose rows are given; records what the tile asked for."""

    def __init__(self, rows, queued=None):
        self.rows = rows
        self.queued = queued or {}
        self.asked = []

    def load_partial_rows(self, tile_id, max_zoom, tile, rows=None, manifests_out=None):
        self.asked.append(None if rows is None else set(rows))
        found = {row: data for row, data in self.rows.items()
                 if rows is None or row in rows}
        for row, (data, manifest) in self.queued.items():
            if rows is None or row in rows:
                found[row] = data
                if manifests_out is not None:
                    manifests_out[row] = manifest
        return found


@pytest.fixture
def tile_env(monkeypatch, tmp_path):
    bumps = {}
    monkeypatch.setattr(getortho, "bump", lambda name, n=1: bumps.__setitem__(
        name, bumps.get(name, 0) + n))
    monkeypatch.setattr(getortho.CFG.autoortho, "persist_partial_dds_cache", True)
    return bumps


def test_rows_held_in_memory_are_not_reloaded(monkeypatch, tmp_path, tile_env):
    tile = _tile(tmp_path)
    size = tile.dds.mipmap_list[0].length // tile.chunks_per_col
    file_rows = {5: b"F" * size, 6: b"G" * size}
    manifests = {row: _manifest(tile, row, data) for row, data in file_rows.items()}
    cache = _Cache(file_rows)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", cache)
    metadata = _metadata(tile, manifests)
    tile._restore_provenance_from_metadata(metadata)
    _hold(tile, 5, b"M" * size)
    _hold(tile, 6, b"N" * size)

    assert not tile._load_partial_dds_rows(metadata)

    assert cache.asked == []
    assert tile_env["partial_dds_reload_skipped_held"] == 1
    # Held and in the file: the next look is the cheap one.
    assert tile._persisted_exact_rows == {5, 6}
    assert not tile._load_partial_dds_rows(metadata)
    assert tile_env["partial_dds_reload_skipped"] == 1


def test_only_the_rows_the_tile_lacks_are_asked_for(monkeypatch, tmp_path, tile_env):
    tile = _tile(tmp_path)
    size = tile.dds.mipmap_list[0].length // tile.chunks_per_col
    file_rows = {2: b"A" * size, 5: b"F" * size, 7: b"H" * size}
    manifests = {row: _manifest(tile, row, data) for row, data in file_rows.items()}
    cache = _Cache(file_rows)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", cache)
    metadata = _metadata(tile, manifests)
    tile._restore_provenance_from_metadata(metadata)
    _hold(tile, 5, b"M" * size)
    tile._persisted_exact_rows.add(7)

    assert tile._load_partial_dds_rows(metadata)

    expected = set(range(tile.chunks_per_col)) - {5, 7}
    assert cache.asked == [expected]
    mm = tile.dds.mipmap_list[0]
    assert mm.read_at(2 * size, size, tile.dds.blocksize) == b"A" * size
    # The held row keeps this tile's bytes.
    assert mm.read_at(5 * size, size, tile.dds.blocksize) == b"M" * size
    assert tile._persisted_exact_rows == {2, 5, 7}
    assert tile_env["partial_dds_cache_rows_loaded"] == 1


def test_rows_still_queued_are_installed_with_their_manifests(
        monkeypatch, tmp_path, tile_env):
    tile = _tile(tmp_path)
    size = tile.dds.mipmap_list[0].length // tile.chunks_per_col
    file_rows = {2: b"A" * size}
    manifests = {2: _manifest(tile, 2, file_rows[2])}
    queued = {3: (b"Q" * size, _manifest(tile, 3, b"Q" * size, generation=4))}
    cache = _Cache(file_rows, queued)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", cache)
    metadata = _metadata(tile, manifests)
    tile._restore_provenance_from_metadata(metadata)

    assert tile._load_partial_dds_rows(metadata)

    mm = tile.dds.mipmap_list[0]
    assert mm.read_at(3 * size, size, tile.dds.blocksize) == b"Q" * size
    assert tile._persisted_exact_rows == {2, 3}
    assert tile_env["partial_dds_cache_rows_loaded"] == 2


def test_a_cache_without_the_row_filter_still_works(monkeypatch, tmp_path, tile_env):
    tile = _tile(tmp_path)
    size = tile.dds.mipmap_list[0].length // tile.chunks_per_col
    file_rows = {4: b"D" * size}
    manifests = {4: _manifest(tile, 4, file_rows[4])}
    calls = []

    class OldCache:
        @staticmethod
        def load_partial_rows(tile_id, max_zoom, current_tile):
            calls.append(tile_id)
            return dict(file_rows)

    monkeypatch.setattr(getortho, "dynamic_dds_cache", OldCache())
    metadata = _metadata(tile, manifests)
    tile._restore_provenance_from_metadata(metadata)

    assert tile._load_partial_dds_rows(metadata)
    assert calls == [tile.id]
    assert tile._persisted_exact_rows == {4}


def test_the_tile_and_the_cache_together(monkeypatch, tmp_path, tile_env, counted):
    """End to end: rows in the file, one held; only the other is read."""
    cache = DynamicDDSCache(str(tmp_path / "cache"), max_size_mb=100,
                            partial_row_grace_s=60.0)
    try:
        tile = _tile(tmp_path)
        size = tile.dds.mipmap_list[0].length // tile.chunks_per_col
        rows = {1: b"B" * size, 9: b"J" * size}
        manifests = {row: _manifest(tile, row, data) for row, data in rows.items()}
        for row, data in rows.items():
            assert cache.append_partial_row(
                tile.id, tile.max_zoom, tile, row, data, tile.chunks_per_col,
                manifest=manifests[row])
        monkeypatch.setattr(getortho, "dynamic_dds_cache", cache)
        metadata = cache.load_metadata(tile.id, tile.max_zoom, tile)
        tile._restore_provenance_from_metadata(metadata)
        _hold(tile, 9, b"Z" * size)
        counted.clear()

        assert tile._load_partial_dds_rows(metadata)

        mm = tile.dds.mipmap_list[0]
        assert mm.read_at(1 * size, size, tile.dds.blocksize) == b"B" * size
        assert mm.read_at(9 * size, size, tile.dds.blocksize) == b"Z" * size
        # Row 9's record was skipped: one header each, one row's data.
        assert counted["partial_rows_read_bytes"] == 2 * HEADER.size + size
        assert counted["partial_rows_read_skipped_bytes"] == size
    finally:
        cache.close()
