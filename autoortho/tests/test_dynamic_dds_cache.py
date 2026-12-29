"""
test_dynamic_dds_cache.py - Unit tests for DynamicDDSCache and DiskBudgetManager

Tests the persistent DDS cache system:
- DynamicDDSCache: load/store/staleness/upgrade_zl/eviction/scan
- DiskBudgetManager: budget enforcement, eviction, cleanup
- Integration: get_bytes cache hit path
"""

import json
import os
import sys
import tempfile
import threading
import time
import pytest

# Add repository root to path for package-style imports.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


# ============================================================================
# Mock objects to avoid importing the full autoortho stack
# ============================================================================

class MockDDS:
    """Minimal mock of pydds.DDS for testing."""
    def __init__(self, width, height, dxt_format="BC1"):
        from io import BytesIO
        self.width = width
        self.height = height
        self.mipMapCount = 0
        self.mipmap_list = []
        self.blocksize = 8 if dxt_format == "BC1" else 16
        self.dxt_format = dxt_format
        
        # Build mipmap list (same logic as pydds.DDS.__init__)
        curbytes = 128
        w, h = width, height
        while w >= 1 and h >= 1:
            mm = type('MipMap', (), {
                'idx': self.mipMapCount,
                'startpos': curbytes,
                'length': 0,
                'endpos': 0,
                'retrieved': False,
                'databuffer': None,
            })()
            curbytes += max(1, (w * h >> 4)) * self.blocksize
            mm.length = curbytes - mm.startpos
            mm.endpos = mm.startpos + mm.length
            self.mipmap_list.append(mm)
            w >>= 1
            h >>= 1
            self.mipMapCount += 1
        
        self.total_size = curbytes
        
        # Build a fake 128-byte header
        self.header = BytesIO(b'DDS ' + b'\x00' * 124)


class MockTile:
    """Minimal mock of Tile for testing."""
    def __init__(self, row=21728, col=34432, maptype="BI",
                 tilename_zoom=12, max_zoom=16, dds_width=4096, dds_height=4096):
        self.row = row
        self.col = col
        self.maptype = maptype
        self.tilename_zoom = tilename_zoom
        self.max_zoom = max_zoom
        self.cache_dir = ""  # Set by test fixture
        self.id = f"{row}_{col}_{maptype}_{tilename_zoom}"
        self._prepopulated = False
        self._dds_upgrade_available = None
        self._dds_downgrade_available = None
        self._dds_needs_healing = False
        self._dds_missing_indices = []
        self._dds_fallback_indices = []
        self.chunks_per_row = 16
        self.dds = MockDDS(dds_width, dds_height)


class MockCFG:
    """Minimal mock of CFG for staleness checks."""
    class pydds:
        format = "BC1"
        compressor = "ISPC"
        dds_compression = "zstd"
        dds_compression_level = 3
    class paths:
        cache_dir = ""
    class autoortho:
        persistent_dds_cache_mb = 4096
        disk_budget_enabled = True
        dds_budget_pct = 40
    class cache:
        file_cache_size = 30


# Patch the CFG import used by DynamicDDSCache
import types
_mock_cfg_module = types.ModuleType('autoortho.aoconfig')
_mock_cfg_module.CFG = MockCFG()

# Store original module state
_original_modules = {}


@pytest.fixture(autouse=True)
def patch_cfg(monkeypatch):
    """Patch CFG for all tests."""
    monkeypatch.setitem(sys.modules, 'autoortho.aoconfig', _mock_cfg_module)
    monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'format', 'BC1')
    monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'compressor', 'ISPC')
    monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'dds_compression', 'zstd')
    monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'dds_compression_level', 3)
    # These tests cover the stored-compressed path; direct reads (which
    # force uncompressed storage) have their own tests in test_disk_texture.
    monkeypatch.setattr(
        _mock_cfg_module.CFG.pydds, 'serve_from_disk', False, raising=False
    )


# ============================================================================
# Test Fixtures
# ============================================================================

@pytest.fixture
def cache_dir():
    """Create a temporary cache directory."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield tmpdir


@pytest.fixture
def dds_cache(cache_dir):
    """Create a DynamicDDSCache for testing."""
    from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
    return DynamicDDSCache(cache_dir=cache_dir, max_size_mb=10, enabled=True)


@pytest.fixture
def mock_tile(cache_dir):
    """Create a mock tile for testing."""
    tile = MockTile()
    tile.cache_dir = cache_dir
    return tile


@pytest.fixture
def sample_dds_bytes():
    """Generate sample DDS bytes matching a 4096x4096 BC1 tile."""
    tile = MockTile()
    total_size = tile.dds.total_size
    # Header + mipmap data filled with a recognizable pattern
    data = bytearray(total_size)
    data[:4] = b'DDS '
    # Fill with recognizable pattern per mipmap
    for mm in tile.dds.mipmap_list:
        pattern = bytes([mm.idx & 0xFF]) * mm.length
        data[mm.startpos:mm.endpos] = pattern[:mm.length]
    return bytes(data)


def _manifest_rows(tile, max_zoom, dds_bytes, missing=(), fallback=()):
    from autoortho.dds_manifest import MipmapSource, RowBuildManifest

    missing = set(missing or ())
    fallback = set(fallback or ())
    mm0 = tile.dds.mipmap_list[0]
    row_count = max(1, (tile.dds.height + 255) // 256)
    chunks_per_row = max(1, (tile.dds.width + 255) // 256)
    row_bytes = mm0.length // row_count
    manifests = {}
    for row in range(row_count):
        sources = []
        for column in range(chunks_per_row):
            index = row * chunks_per_row + column
            if index in missing:
                source = MipmapSource.MISSING_COLOR
            elif index in fallback:
                source = MipmapSource.LOWER_ZL_CACHE
            else:
                source = MipmapSource.TARGET_PROVIDER
            sources.append(source)
        start = mm0.startpos + row * row_bytes
        row_data = dds_bytes[start:start + row_bytes]
        manifests[row] = RowBuildManifest.create(
            tile_id=tile.id,
            target_zoom=max_zoom,
            mipmap=0,
            row_index=row,
            build_generation=1,
            sources=sources,
            compressed_data=row_data,
        )
    return manifests


def _manifest_rows_from_mm0(tile, max_zoom, mm0_bytes):
    from autoortho.dds_manifest import MipmapSource, RowBuildManifest

    row_count = max(1, (tile.dds.height + 255) // 256)
    chunks_per_row = max(1, (tile.dds.width + 255) // 256)
    row_bytes = len(mm0_bytes) // row_count
    return {
        row: RowBuildManifest.create(
            tile_id=tile.id,
            target_zoom=max_zoom,
            mipmap=0,
            row_index=row,
            build_generation=1,
            sources=bytes(
                [int(MipmapSource.TARGET_PROVIDER)] * chunks_per_row
            ),
            compressed_data=mm0_bytes[
                row * row_bytes:(row + 1) * row_bytes
            ],
        )
        for row in range(row_count)
    }


@pytest.fixture(autouse=True)
def supply_immutable_manifests(monkeypatch):
    """Keep legacy cache-mechanics tests focused on their original concern."""
    from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
    from autoortho.dds_manifest import MipmapSource, RowBuildManifest

    original_store = DynamicDDSCache.store
    original_store_from_file = DynamicDDSCache.store_from_file
    original_append = DynamicDDSCache.append_partial_row
    original_enqueue = DynamicDDSCache.enqueue_partial_row

    def store(
        cache,
        tile_id,
        max_zoom,
        dds_bytes,
        tile,
        mm0_missing_indices=None,
        mm0_fallback_indices=None,
        mm0_manifest=None,
    ):
        if (
            mm0_manifest is None
            and dds_bytes
            and len(dds_bytes) >= 128
            and len(dds_bytes) >= tile.dds.mipmap_list[0].endpos
        ):
            mm0_manifest = _manifest_rows(
                tile,
                max_zoom,
                dds_bytes,
                mm0_missing_indices,
                mm0_fallback_indices,
            )
        return original_store(
            cache,
            tile_id,
            max_zoom,
            dds_bytes,
            tile,
            mm0_missing_indices,
            mm0_fallback_indices,
            mm0_manifest,
        )

    def store_from_file(
        cache,
        tile_id,
        max_zoom,
        source_path,
        tile,
        mm0_missing_indices=None,
        mm0_fallback_indices=None,
        mm0_manifest=None,
    ):
        if mm0_manifest is None and os.path.isfile(source_path):
            with open(source_path, "rb") as source_file:
                dds_bytes = source_file.read()
            mm0_manifest = _manifest_rows(
                tile,
                max_zoom,
                dds_bytes,
                mm0_missing_indices,
                mm0_fallback_indices,
            )
        return original_store_from_file(
            cache,
            tile_id,
            max_zoom,
            source_path,
            tile,
            mm0_missing_indices,
            mm0_fallback_indices,
            mm0_manifest,
        )

    def row_manifest(
        tile,
        tile_id,
        max_zoom,
        row_index,
        row_data,
        total,
        degraded,
        revision,
        provenance,
    ):
        if provenance is not None:
            sources = bytes(provenance)
        else:
            chunks_per_row = max(1, (tile.dds.width + 255) // 256)
            source = (
                MipmapSource.LOWER_ZL_CACHE
                if degraded
                else MipmapSource.TARGET_PROVIDER
            )
            sources = bytes([int(source)]) * chunks_per_row
        return RowBuildManifest.create(
            tile_id=tile_id,
            target_zoom=max_zoom,
            mipmap=0,
            row_index=row_index,
            build_generation=revision if revision is not None else 1,
            sources=sources,
            compressed_data=row_data,
        )

    def append(
        cache,
        tile_id,
        max_zoom,
        tile,
        row_index,
        data,
        total,
        *,
        manifest=None,
        degraded=False,
        revision=None,
        provenance=None,
    ):
        if manifest is None:
            manifest = row_manifest(
                tile,
                tile_id,
                max_zoom,
                row_index,
                bytes(data),
                total,
                degraded,
                revision,
                provenance,
            )
        return original_append(
            cache,
            tile_id,
            max_zoom,
            tile,
            row_index,
            data,
            total,
            manifest=manifest,
        )

    def enqueue(
        cache,
        tile_id,
        max_zoom,
        tile,
        row_index,
        data,
        total,
        *,
        manifest=None,
        degraded=False,
        revision=None,
        provenance=None,
        completion_callback=None,
    ):
        if manifest is None:
            manifest = row_manifest(
                tile,
                tile_id,
                max_zoom,
                row_index,
                bytes(data),
                total,
                degraded,
                revision,
                provenance,
            )
        return original_enqueue(
            cache,
            tile_id,
            max_zoom,
            tile,
            row_index,
            data,
            total,
            manifest=manifest,
            completion_callback=completion_callback,
        )

    monkeypatch.setattr(DynamicDDSCache, "store", store)
    monkeypatch.setattr(DynamicDDSCache, "store_from_file", store_from_file)
    monkeypatch.setattr(DynamicDDSCache, "append_partial_row", append)
    monkeypatch.setattr(DynamicDDSCache, "enqueue_partial_row", enqueue)


# ============================================================================
# DynamicDDSCache Tests
# ============================================================================

class TestDynamicDDSCache:
    """Tests for the persistent DDS cache."""

    def test_store_and_load(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test basic store and load cycle."""
        tile_id = mock_tile.id
        max_zoom = mock_tile.max_zoom
        
        # Store
        result = dds_cache.store(tile_id, max_zoom, sample_dds_bytes, mock_tile)
        assert result is True
        
        # Load
        loaded = dds_cache.load(tile_id, max_zoom, mock_tile)
        assert loaded is not None
        assert loaded == sample_dds_bytes

    def test_store_updates_disk_budget(
        self, dds_cache, mock_tile, sample_dds_bytes
    ):
        class Budget:
            def __init__(self):
                self.changes = []

            def account_dds(self, amount):
                self.changes.append(amount)

        budget = Budget()
        dds_cache._budget_manager = budget
        assert dds_cache.store(
            mock_tile.id,
            mock_tile.max_zoom,
            sample_dds_bytes,
            mock_tile,
        )

        assert budget.changes
        assert budget.changes[-1] > 0

    def test_maintenance_submit_is_safe_after_close(self, dds_cache):
        dds_cache.close()

        assert dds_cache._submit_maintenance(lambda: None) is False

    def test_cache_miss(self, dds_cache, mock_tile):
        """Test that load returns None on cache miss."""
        result = dds_cache.load("nonexistent_tile", 16, mock_tile)
        assert result is None

    def test_disabled_cache(self, cache_dir, mock_tile, sample_dds_bytes):
        """Test that disabled cache is a no-op."""
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
        cache = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=0, enabled=False)
        
        result = cache.store(mock_tile.id, 16, sample_dds_bytes, mock_tile)
        assert result is False
        
        loaded = cache.load(mock_tile.id, 16, mock_tile)
        assert loaded is None

    def test_store_too_small(self, dds_cache, mock_tile):
        """Test that storing tiny data (< 128 bytes) is rejected."""
        result = dds_cache.store(mock_tile.id, 16, b'too small', mock_tile)
        assert result is False

    def test_store_empty(self, dds_cache, mock_tile):
        """Test that storing empty data is rejected."""
        result = dds_cache.store(mock_tile.id, 16, b'', mock_tile)
        assert result is False
        result = dds_cache.store(mock_tile.id, 16, None, mock_tile)
        assert result is False

    def test_staleness_format_change(self, dds_cache, mock_tile, sample_dds_bytes, monkeypatch):
        """Test that format change invalidates cache."""
        tile_id = mock_tile.id
        max_zoom = mock_tile.max_zoom
        
        # Store with BC1
        dds_cache.store(tile_id, max_zoom, sample_dds_bytes, mock_tile)
        
        # Change format to BC3
        monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'format', 'BC3')
        
        # Load should miss (stale)
        loaded = dds_cache.load(tile_id, max_zoom, mock_tile)
        assert loaded is None

    def test_staleness_compressor_change(self, dds_cache, mock_tile, sample_dds_bytes, monkeypatch):
        """Test that compressor change invalidates cache."""
        tile_id = mock_tile.id
        max_zoom = mock_tile.max_zoom
        
        # Store with ISPC
        dds_cache.store(tile_id, max_zoom, sample_dds_bytes, mock_tile)
        
        # Change compressor to STB
        monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'compressor', 'STB')
        
        # Load should miss (stale)
        loaded = dds_cache.load(tile_id, max_zoom, mock_tile)
        assert loaded is None

    def test_size_mismatch_invalidates(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that corrupted DDS is detected.

        Truncation breaks both uncompressed (size mismatch) and compressed
        (zstd frame corruption) files, so this test works regardless of
        the disk_compression setting.
        """
        tile_id = mock_tile.id
        max_zoom = mock_tile.max_zoom
        
        # Store valid data
        dds_cache.store(tile_id, max_zoom, sample_dds_bytes, mock_tile)
        
        # Corrupt the file by truncating it
        dds_path, _ = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, max_zoom
        )
        with open(dds_path, 'r+b') as f:
            f.truncate(64)
        
        # Load should miss (size mismatch or decompression failure)
        loaded = dds_cache.load(tile_id, max_zoom, mock_tile)
        assert loaded is None

    def test_invalidate(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test explicit invalidation."""
        tile_id = mock_tile.id
        max_zoom = mock_tile.max_zoom
        
        # Store
        dds_cache.store(tile_id, max_zoom, sample_dds_bytes, mock_tile)
        
        # Verify it's there
        assert dds_cache.load(tile_id, max_zoom, mock_tile) is not None
        
        # Invalidate
        result = dds_cache.invalidate(tile_id, max_zoom)
        assert result is True
        
        # Verify it's gone
        assert dds_cache.load(tile_id, max_zoom, mock_tile) is None

    def test_lru_eviction(self, cache_dir):
        """Test that LRU eviction works when cache is full."""
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
        # Very small cache (64KB)
        cache = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=0.0625)
        
        tiles = []
        for i in range(5):
            tile = MockTile(
                row=21728 + i,
                col=34432,
                dds_width=128,
                dds_height=128,
            )
            tile.cache_dir = cache_dir
            tiles.append(tile)
        
        # Store 5 tiles (each ~5.3MB for 4096x4096 BC1... too big)
        # Use small fake data instead
        small_data = b'DDS ' + b'\x00' * (tiles[0].dds.total_size - 4)
        
        for tile in tiles:
            cache.store(tile.id, tile.max_zoom, small_data, tile)
        
        # Cache should have evicted some entries to stay within ~64KB budget
        stats = cache.stats
        assert stats['disk_usage_mb'] <= 0.0625 * 1.1  # Allow 10% overshoot

    def test_stats(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test statistics tracking."""
        tile_id = mock_tile.id
        max_zoom = mock_tile.max_zoom
        
        # Initial stats
        stats = dds_cache.stats
        assert stats['hits'] == 0
        assert stats['misses'] == 0
        assert stats['stores'] == 0
        
        # Miss
        dds_cache.load(tile_id, max_zoom, mock_tile)
        assert dds_cache.stats['misses'] == 1
        
        # Store
        dds_cache.store(tile_id, max_zoom, sample_dds_bytes, mock_tile)
        assert dds_cache.stats['stores'] == 1
        
        # Hit
        dds_cache.load(tile_id, max_zoom, mock_tile)
        assert dds_cache.stats['hits'] == 1

    def test_scan_existing(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that scan_existing discovers entries from previous sessions."""
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
        
        tile_id = mock_tile.id
        max_zoom = mock_tile.max_zoom
        
        # Store an entry
        dds_cache.store(tile_id, max_zoom, sample_dds_bytes, mock_tile)
        
        # Create a new cache instance (simulating new session)
        cache2 = DynamicDDSCache(
            cache_dir=dds_cache._cache_dir,
            max_size_mb=10,
            enabled=True
        )
        
        # Before scan: miss
        assert cache2.stats['entries'] == 0
        
        # Run scan
        count = cache2.scan_existing()
        assert count == 1
        assert cache2.stats['entries'] == 1
        
        # Now load should succeed
        loaded = cache2.load(tile_id, max_zoom, mock_tile)
        assert loaded is not None
        assert loaded == sample_dds_bytes

    def test_ddm_metadata_written(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that DDM sidecar metadata is correctly written."""
        tile_id = mock_tile.id
        max_zoom = mock_tile.max_zoom
        
        dds_cache.store(tile_id, max_zoom, sample_dds_bytes, mock_tile)
        
        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, max_zoom
        )
        
        assert os.path.exists(ddm_path)
        
        with open(ddm_path, 'r') as f:
            meta = json.load(f)
        
        assert meta['v'] == 5
        assert meta['w'] == 4096
        assert meta['h'] == 4096
        assert meta['max_zl'] == 16
        assert meta['fmt'] == 'BC1'
        assert meta['comp'] == 'ISPC'
        assert meta['map'] == 'BI'
        assert meta['tile_row'] == 21728
        assert meta['tile_col'] == 34432

    def test_store_from_file(self, dds_cache, mock_tile, sample_dds_bytes, cache_dir):
        """Test store_from_file copies an existing DDS into the persistent cache."""
        # Write a DDS file to a temporary location (simulating ephemeral cache)
        source_path = os.path.join(cache_dir, "ephemeral_tile.dds")
        with open(source_path, 'wb') as f:
            f.write(sample_dds_bytes)
        
        # Store from file
        result = dds_cache.store_from_file(
            mock_tile.id, mock_tile.max_zoom, source_path, mock_tile)
        assert result is True
        
        # Load should succeed
        loaded = dds_cache.load(mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert loaded is not None
        assert loaded == sample_dds_bytes
        
        # Stats should show a store
        assert dds_cache.stats['stores'] == 1

    @pytest.mark.parametrize("case", ["good", "wrong_hash", "changed"])
    def test_staging_callback_checks_the_single_read(
        self, dds_cache, mock_tile, sample_dds_bytes, monkeypatch, case
    ):
        import builtins
        source = dds_cache.get_staging_path(mock_tile.id, mock_tile.max_zoom, mock_tile)
        with open(source, "wb") as output:
            output.write(sample_dds_bytes)
        opens = []
        real_open = builtins.open

        def observe(path, mode="r", *args, **kwargs):
            if path == source and mode == "rb":
                opens.append(path)
            return real_open(path, mode, *args, **kwargs)

        def describe(data):
            assert data == sample_dds_bytes
            if case == "changed":
                with real_open(source, "ab") as output:
                    output.write(b"x")
            if case == "wrong_hash":
                data = data[:128] + b"x" + data[129:]
            return _manifest_rows(mock_tile, mock_tile.max_zoom, data)

        monkeypatch.setattr(builtins, "open", observe)
        stored = dds_cache.store_from_file(
            mock_tile.id, mock_tile.max_zoom, source, mock_tile, mm0_manifest=describe
        )
        assert stored == (case == "good")
        assert opens == [source]
        assert not os.path.exists(source)

    def test_store_from_file_missing_source(self, dds_cache, mock_tile):
        """Test store_from_file with non-existent source returns False."""
        result = dds_cache.store_from_file(
            mock_tile.id, 16, "/nonexistent/path.dds", mock_tile)
        assert result is False

    @pytest.mark.parametrize("placement", ["hardlink", "copy", "zstd"])
    def test_store_from_file_flushes_once_with_write_access(
        self, dds_cache, mock_tile, sample_dds_bytes, cache_dir,
        monkeypatch, placement,
    ):
        """Windows rejects flushing a read-only handle, even after a write."""
        import builtins
        import errno
        from autoortho.aopipeline import dynamic_dds_cache as module

        # An uncompressed 4K DDS exceeds the fixture's 10 MiB eviction budget.
        monkeypatch.setattr(dds_cache, "_max_size", 32 * 1024 * 1024)
        if placement == "zstd" and not module._HAS_ZSTD:
            pytest.skip("zstandard unavailable")
        monkeypatch.setattr(
            dds_cache, "_compression", "zstd" if placement == "zstd" else "none"
        )
        if placement == "copy":
            def no_hardlinks(*args):
                raise OSError(errno.EXDEV, "Cross-device link")
            monkeypatch.setattr(module.os, "link", no_hardlinks)

        source_path = os.path.join(cache_dir, "ephemeral_tile.dds")
        with open(source_path, "wb") as source:
            source.write(sample_dds_bytes)
        dds_path, _ = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom,
        )
        tmp_dds = dds_path + f".tmp.{os.getpid()}"
        handles, events = {}, []
        real_fsync, real_replace = os.fsync, os.replace

        def tracked_open(path, *args, **kwargs):
            handle = builtins.open(path, *args, **kwargs)
            handles[handle.fileno()] = (os.fspath(path), handle)
            return handle

        def windows_fsync(fd):
            path, handle = handles[fd]
            if not handle.writable():
                raise OSError(errno.EBADF, "Bad file descriptor")
            if path == tmp_dds:
                events.append("flush")
            real_fsync(fd)

        def replace(source, target):
            if target == dds_path:
                events.append("replace")
            return real_replace(source, target)

        monkeypatch.setattr(module, "open", tracked_open, raising=False)
        monkeypatch.setattr(module.os, "fsync", windows_fsync)
        monkeypatch.setattr(module.os, "replace", replace)

        assert dds_cache.store_from_file(
            mock_tile.id, mock_tile.max_zoom, source_path, mock_tile
        )
        assert events == ["flush", "replace"]
        assert dds_cache.load(
            mock_tile.id, mock_tile.max_zoom, mock_tile
        ) == sample_dds_bytes
        with open(source_path, "rb") as source:
            assert source.read() == sample_dds_bytes
        assert not os.path.exists(tmp_dds)

    @pytest.mark.parametrize("placement", ["staged", "hardlink", "copy", "zstd"])
    def test_store_from_file_completes_a_native_mip_chain(
        self, dds_cache, mock_tile, sample_dds_bytes, cache_dir,
        monkeypatch, placement,
    ):
        """The native builder stops at 4x4 (11 levels at 4096 px, 16 bytes
        short in BC1). The stored file is finished with the tile's header and
        the 4x4 block copied into 2x2 and 1x1, as a live tile serves them, so
        its size is the one an open expects."""
        import errno
        import struct
        from autoortho.aopipeline import dynamic_dds_cache as module

        monkeypatch.setattr(dds_cache, "_max_size", 32 * 1024 * 1024)
        if placement == "zstd" and not module._HAS_ZSTD:
            pytest.skip("zstandard unavailable")
        monkeypatch.setattr(
            dds_cache, "_compression", "zstd" if placement == "zstd" else "none"
        )
        if placement == "copy":
            def no_hardlinks(*args):
                raise OSError(errno.EXDEV, "Cross-device link")
            monkeypatch.setattr(module.os, "link", no_hardlinks)

        mipmaps = mock_tile.dds.mipmap_list
        smallest = len(mipmaps) - 3  # the 4x4 level
        native = bytearray(sample_dds_bytes[:mipmaps[smallest].endpos])
        native[0:4] = b"DDS "
        struct.pack_into("<I", native, 28, smallest + 1)
        struct.pack_into("<I", native, 108, 0x401008)
        block = bytes(native[mipmaps[smallest].startpos:mipmaps[smallest].endpos])
        expected = (
            mock_tile.dds.header.getvalue() + bytes(native[128:]) + block * 2
        )
        assert len(expected) == mock_tile.dds.total_size

        dds_path, _ = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom,
        )
        if placement == "staged":
            os.makedirs(os.path.dirname(dds_path), exist_ok=True)
            source_path = dds_path + f".tmp.{os.getpid()}"
        else:
            source_path = os.path.join(cache_dir, "native_tile.dds")
        with open(source_path, "wb") as source:
            source.write(native)

        assert dds_cache.store_from_file(
            mock_tile.id, mock_tile.max_zoom, source_path, mock_tile
        )
        assert dds_cache.load(mock_tile.id, mock_tile.max_zoom, mock_tile) == expected
        if placement != "staged":
            with open(source_path, "rb") as source:
                assert source.read() == bytes(native)  # the source is untouched
        if placement != "zstd":
            assert os.path.getsize(dds_path) == mock_tile.dds.total_size

    def test_store_from_file_keeps_a_whole_file_as_it_is(
        self, dds_cache, mock_tile, sample_dds_bytes, cache_dir,
    ):
        assert dds_cache._complete_mip_chain(mock_tile, sample_dds_bytes) is None
        truncated = sample_dds_bytes[:-5]  # not a level boundary
        assert dds_cache._complete_mip_chain(mock_tile, truncated) is None

    def test_store_from_file_flush_failure_preserves_sources(
        self, dds_cache, mock_tile, sample_dds_bytes, cache_dir, monkeypatch,
    ):
        import errno
        from autoortho.aopipeline import dynamic_dds_cache as module

        monkeypatch.setattr(dds_cache, "_compression", "none")
        cleaned = []
        monkeypatch.setattr(dds_cache, "_cleanup_jpegs_async", cleaned.append)
        source_path = os.path.join(cache_dir, "ephemeral_tile.dds")
        with open(source_path, "wb") as source:
            source.write(sample_dds_bytes)

        def failed_flush(fd):
            raise OSError(errno.EIO, "Simulated flush failure")

        monkeypatch.setattr(module.os, "fsync", failed_flush)
        assert not dds_cache.store_from_file(
            mock_tile.id, mock_tile.max_zoom, source_path, mock_tile
        )
        dds_path, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom,
        )
        assert not os.path.exists(dds_path)
        assert not os.path.exists(ddm_path)
        assert not os.path.exists(dds_path + f".tmp.{os.getpid()}")
        with open(source_path, "rb") as source:
            assert source.read() == sample_dds_bytes
        assert cleaned == []

    def test_atomic_write_no_partial_files(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that no .tmp files are left after successful store."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        
        dds_path, _ = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        parent_dir = os.path.dirname(dds_path)
        
        # Check no .tmp files remain
        for fname in os.listdir(parent_dir):
            assert not fname.endswith('.tmp'), f"Temp file left behind: {fname}"

    def test_concurrent_store_load(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test thread safety of concurrent store and load operations."""
        errors = []
        
        def store_worker():
            try:
                for i in range(10):
                    dds_cache.store(mock_tile.id, mock_tile.max_zoom,
                                   sample_dds_bytes, mock_tile)
            except Exception as e:
                errors.append(e)
        
        def load_worker():
            try:
                for i in range(10):
                    dds_cache.load(mock_tile.id, mock_tile.max_zoom, mock_tile)
            except Exception as e:
                errors.append(e)
        
        threads = [
            threading.Thread(target=store_worker),
            threading.Thread(target=store_worker),
            threading.Thread(target=load_worker),
            threading.Thread(target=load_worker),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        
        assert len(errors) == 0, f"Thread errors: {errors}"

    def test_zl_upgrade_hint(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that ZL upgrade hint is set when lower-ZL DDS exists."""
        # Store at ZL16
        dds_cache.store(mock_tile.id, 16, sample_dds_bytes, mock_tile)
        
        # Create a tile requesting ZL17 (dimensions change)
        tile_17 = MockTile(max_zoom=17, dds_width=8192, dds_height=8192)
        tile_17.cache_dir = mock_tile.cache_dir
        
        # Load at ZL17 should miss but set upgrade hint
        result = dds_cache.load(tile_17.id, 17, tile_17)
        assert result is None
        assert tile_17._dds_upgrade_available is not None
        old_path, old_meta = tile_17._dds_upgrade_available
        assert old_meta['max_zl'] == 16


class TestDynamicDDSCacheUpgrade:
    """Tests for ZL upgrade (mipmap shifting) functionality."""

    def test_upgrade_zl_basic(self, dds_cache, cache_dir, sample_dds_bytes):
        """Test basic ZL upgrade with mipmap shifting."""
        # Store at ZL16 (4096x4096)
        tile_16 = MockTile(max_zoom=16, dds_width=4096, dds_height=4096)
        tile_16.cache_dir = cache_dir
        dds_cache.store(tile_16.id, 16, sample_dds_bytes, tile_16)
        
        # Create tile at ZL17 (8192x8192)
        tile_17 = MockTile(max_zoom=17, dds_width=8192, dds_height=8192)
        tile_17.cache_dir = cache_dir
        
        # Create fake new mm0 bytes (sized for 8192x8192 BC1 mm0)
        new_mm0_size = tile_17.dds.mipmap_list[0].length
        new_mm0_bytes = bytes([0xAA]) * new_mm0_size
        
        # Perform upgrade
        result = dds_cache.upgrade_zl(
            tile_17.id, old_max_zoom=16, new_max_zoom=17,
            new_mm0_bytes=new_mm0_bytes, tile=tile_17,
            new_mm0_manifest=_manifest_rows_from_mm0(
                tile_17,
                17,
                new_mm0_bytes,
            ),
        )
        
        assert result is not None
        assert len(result) == tile_17.dds.total_size
        
        # Verify new mm0 was written
        mm0 = tile_17.dds.mipmap_list[0]
        assert result[mm0.startpos:mm0.startpos + 3] == b'\xAA\xAA\xAA'
        
        # Verify old mm0 was shifted to new mm1
        if len(tile_17.dds.mipmap_list) > 1:
            new_mm1 = tile_17.dds.mipmap_list[1]
            # Old mm0 was filled with pattern bytes([0])
            old_mm0 = tile_16.dds.mipmap_list[0]
            old_data = sample_dds_bytes[old_mm0.startpos:old_mm0.endpos]
            shifted_data = result[new_mm1.startpos:new_mm1.startpos + len(old_data)]
            assert shifted_data == old_data

    def test_upgrade_zl_rejects_multi_step(self, dds_cache, cache_dir, sample_dds_bytes):
        """Test that multi-step upgrades (ZL15->ZL17) are rejected."""
        tile = MockTile(max_zoom=17, dds_width=8192, dds_height=8192)
        tile.cache_dir = cache_dir
        
        result = dds_cache.upgrade_zl(
            tile.id, old_max_zoom=15, new_max_zoom=17,
            new_mm0_bytes=b'\x00' * 1000, tile=tile
        )
        assert result is None


# ============================================================================
# DiskBudgetManager Tests
# ============================================================================

class TestDiskBudgetManager:
    """Tests for the disk budget enforcement system."""

    def test_initialization(self, cache_dir):
        """Test manager initializes with correct budget splits."""
        from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
        
        mgr = DiskBudgetManager(
            cache_dir=cache_dir,
            total_budget_mb=1000,
            dds_budget_pct=80,
            jpeg_budget_pct=20
        )
        
        report = mgr.usage_report
        assert report['dds_budget_mb'] == pytest.approx(800)
        assert report['jpeg_budget_mb'] == pytest.approx(200)

    def test_dds_percentage_is_literal(self, cache_dir):
        """A configured DDS percentage must not be normalized as a weight."""
        from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager

        mgr = DiskBudgetManager(
            cache_dir=cache_dir,
            total_budget_mb=1000,
            dds_budget_pct=40,
        )

        report = mgr.usage_report
        assert report['dds_budget_mb'] == pytest.approx(400)
        assert report['jpeg_budget_mb'] == pytest.approx(600)

    def test_account_dds(self, cache_dir):
        """Test DDS accounting updates usage."""
        from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
        
        mgr = DiskBudgetManager(cache_dir=cache_dir, total_budget_mb=1000)
        
        mgr.account_dds(1024 * 1024)  # 1MB
        report = mgr.usage_report
        assert report['dds_usage_mb'] >= 0.9

    def test_scan_empty_dir(self, cache_dir):
        """Test scanning an empty cache directory."""
        from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
        
        mgr = DiskBudgetManager(cache_dir=cache_dir, total_budget_mb=1000)
        report = mgr.scan_disk_usage()
        
        assert report.dds_bytes == 0
        assert report.jpeg_bytes == 0
        assert report.scan_time_ms >= 0

    def test_scan_with_files(self, cache_dir):
        """Test scanning a cache directory with actual files."""
        from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
        
        dds_dir = os.path.join(cache_dir, "dds_cache", "+50+010", "+50+010", "BI")
        os.makedirs(dds_dir, exist_ok=True)
        base = os.path.join(dds_dir, "21728_34432_z16")
        with open(base + ".dds", 'wb') as f:
            f.write(b'\x00' * 20000)
        with open(base + ".ddm", 'wb') as f:
            f.write(b'\x00' * 300)
        with open(base + ".ddm.rows", 'wb') as f:
            f.write(b'\x00' * 500)
        
        mgr = DiskBudgetManager(cache_dir=cache_dir, total_budget_mb=1000)
        report = mgr.scan_disk_usage()
        
        assert report.dds_bytes == 20800

    def test_usage_report_format(self, cache_dir):
        """Test usage_report returns expected keys."""
        from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
        
        mgr = DiskBudgetManager(cache_dir=cache_dir, total_budget_mb=1000)
        report = mgr.usage_report
        
        expected_keys = [
            'dds_usage_mb', 'dds_budget_mb',
            'jpeg_usage_mb', 'jpeg_budget_mb',
            'total_usage_mb', 'total_budget_mb',
            'last_scan'
        ]
        for key in expected_keys:
            assert key in report, f"Missing key: {key}"

    def test_percentage_clamping(self, cache_dir):
        """Test that budget percentages are clamped to valid ranges."""
        from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
        
        # Pass extreme percentages
        mgr = DiskBudgetManager(
            cache_dir=cache_dir,
            total_budget_mb=1000,
            dds_budget_pct=100,     # Should be clamped to 90
            jpeg_budget_pct=0       # Should be clamped to 5
        )
        
        report = mgr.usage_report
        assert report['dds_budget_mb'] == pytest.approx(900)
        assert report['jpeg_budget_mb'] == pytest.approx(100)


# ============================================================================
# Cache Paths Tests
# ============================================================================

class TestDDSCachePaths:
    """Tests for the DDS cache path helpers."""

    def test_get_dds_cache_path(self):
        """Test DDS cache path generation."""
        from autoortho.utils.cache_paths import get_dds_cache_path
        
        base = get_dds_cache_path(
            cache_dir="/tmp/cache",
            row=21728, col=34432,
            maptype="BI", zoom=12, max_zoom=16
        )
        
        # Should contain dds_cache in the path
        assert "dds_cache" in base
        # Should contain the z suffix
        assert base.endswith("_z16")
        # Should contain maptype directory
        assert os.sep + "BI" + os.sep in base or "/BI/" in base

    def test_dds_cache_path_different_zooms(self):
        """Test that different max_zoom produces different paths."""
        from autoortho.utils.cache_paths import get_dds_cache_path
        
        path_z16 = get_dds_cache_path("/tmp/cache", 21728, 34432, "BI", 12, 16)
        path_z17 = get_dds_cache_path("/tmp/cache", 21728, 34432, "BI", 12, 17)
        
        assert path_z16 != path_z17
        assert "_z16" in path_z16
        assert "_z17" in path_z17

    def test_dds_cache_dir_structure(self):
        """Test DDS cache directory structure."""
        from autoortho.utils.cache_paths import get_dds_cache_dir
        
        dds_dir = get_dds_cache_dir(
            cache_dir="/tmp/cache",
            row=21728, col=34432,
            zoom=12, maptype="BI"
        )
        
        assert "dds_cache" in dds_dir


# ============================================================================
# Integration-style Tests (without full autoortho stack)
# ============================================================================

class TestIntegration:
    """Test interactions between DynamicDDSCache and DiskBudgetManager."""

    def test_cache_with_budget_manager(self, cache_dir):
        """Test that DDS cache and budget manager work together."""
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
        from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
        
        dds_cache = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=10)
        budget_mgr = DiskBudgetManager(
            cache_dir=cache_dir,
            total_budget_mb=100,
            dds_cache=dds_cache
        )
        
        tile = MockTile()
        tile.cache_dir = cache_dir
        
        # Create fake DDS data
        data = b'DDS ' + b'\x00' * (tile.dds.total_size - 4)
        assert len(data) == tile.dds.total_size
        
        # Store through cache
        dds_cache.store(tile.id, tile.max_zoom, data, tile)
        
        # Account in budget manager
        budget_mgr.account_dds(len(data))
        
        # Verify both track the size
        assert dds_cache.get_disk_usage() > 0
        assert budget_mgr.usage_report['dds_usage_mb'] > 0

    def test_initial_scan_thread_safe(self, cache_dir):
        """Test that initial_scan can run concurrently with stores."""
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
        
        cache = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=100)
        errors = []
        
        def scan_worker():
            try:
                cache.scan_existing()
            except Exception as e:
                errors.append(e)
        
        def store_worker():
            try:
                tile = MockTile()
                tile.cache_dir = cache_dir
                data = b'DDS ' + b'\x00' * (tile.dds.total_size - 4)
                for i in range(5):
                    t = MockTile(row=21728 + i)
                    t.cache_dir = cache_dir
                    cache.store(t.id, t.max_zoom, data, t)
            except Exception as e:
                errors.append(e)
        
        threads = [
            threading.Thread(target=scan_worker),
            threading.Thread(target=store_worker),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        
        assert len(errors) == 0, f"Thread errors: {errors}"


# ============================================================================
# DDM v2 Tests
# ============================================================================

class TestDDMv5:
    """Tests for DDM v5 healing fields."""

    def test_ddm_v2_complete_tile(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test DDM v2 for a fully complete tile (no missing chunks)."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)

        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        with open(ddm_path, 'r') as f:
            meta = json.load(f)

        assert meta['v'] == 5
        assert meta['needs_healing'] is False
        assert meta['healing_chunks'] == 0
        assert meta['missing_indices'] == []

    def test_ddm_v2_incomplete_tile(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test DDM v2 for a tile with missing chunks."""
        missing = [0, 3, 7]
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_missing_indices=missing)

        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        with open(ddm_path, 'r') as f:
            meta = json.load(f)

        assert meta['v'] == 5
        assert meta['needs_healing'] is True
        assert meta['healing_chunks'] == 3
        assert meta['missing_indices'] == [0, 3, 7]

    def test_ddm_v2_mipmap_completeness(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test DDM v2 mipmap completeness metadata for mm0."""
        missing = [2, 5]
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_missing_indices=missing)

        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        with open(ddm_path, 'r') as f:
            meta = json.load(f)

        mipmaps = meta.get('mipmaps', [])
        assert len(mipmaps) > 0
        mm0 = mipmaps[0]
        assert mm0.get('complete') is False
        total = mm0.get('total', 0)
        valid = mm0.get('valid', 0)
        assert total > 0
        assert valid == total - 2

    def test_load_rejects_missing_chunks_and_sets_healing_flags(self, dds_cache, mock_tile, sample_dds_bytes):
        """Incomplete DDS entries request healing but are not served as cache hits."""
        missing = [1, 4]
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_missing_indices=missing)

        tile2 = MockTile()
        tile2.cache_dir = mock_tile.cache_dir
        loaded = dds_cache.load(tile2.id, tile2.max_zoom, tile2)

        assert loaded is None
        assert tile2._dds_needs_healing is True
        assert tile2._dds_missing_indices == [1, 4]

    def test_load_complete_tile_no_healing(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that load() does not set healing flags for complete tiles."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)

        tile2 = MockTile()
        tile2.cache_dir = mock_tile.cache_dir
        loaded = dds_cache.load(tile2.id, tile2.max_zoom, tile2)

        assert loaded is not None
        assert tile2._dds_needs_healing is False
        assert tile2._dds_missing_indices == []

    def test_load_metadata(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test load_metadata() reads DDM without loading DDS bytes."""
        missing = [0]
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_missing_indices=missing)

        meta = dds_cache.load_metadata(mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert meta is not None
        assert meta['needs_healing'] is True
        assert meta['missing_indices'] == [0]

    def test_load_metadata_miss(self, dds_cache, mock_tile):
        """Test load_metadata() returns None on cache miss."""
        meta = dds_cache.load_metadata("nonexistent", 16, mock_tile)
        assert meta is None

    def test_contains(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test contains() for lightweight existence checks."""
        assert dds_cache.contains(mock_tile.id, mock_tile.max_zoom, mock_tile) is False
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        assert dds_cache.contains(mock_tile.id, mock_tile.max_zoom, mock_tile) is True

    def test_contains_rejects_incomplete_tile(self, dds_cache, mock_tile, sample_dds_bytes):
        """contains() should only accept full-quality mipmap-0 cache entries."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_missing_indices=[0])
        assert dds_cache.contains(mock_tile.id, mock_tile.max_zoom, mock_tile) is False

    def test_contains_rejects_fallback_tile(self, dds_cache, mock_tile, sample_dds_bytes):
        """Fallback/upscaled mipmap-0 entries are not complete cache hits."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_fallback_indices=[0])
        assert dds_cache.contains(mock_tile.id, mock_tile.max_zoom, mock_tile) is False


# ============================================================================
# Fallback Index Tracking Tests
# ============================================================================

class TestFallbackIndices:
    """Tests for fallback_indices DDM metadata and healing integration."""

    def test_ddm_fallback_indices_stored(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that fallback_indices are persisted in DDM metadata."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_fallback_indices=[2, 5])

        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        with open(ddm_path, 'r') as f:
            meta = json.load(f)

        assert meta['fallback_indices'] == [2, 5]
        assert meta['needs_healing'] is True
        assert meta['healing_chunks'] == 2
        assert meta['missing_indices'] == []

        mm0 = meta['mipmaps'][0]
        assert mm0['complete'] is False
        assert mm0['valid'] == mm0['total']  # fallbacks count as valid

    def test_ddm_fallback_only_no_missing(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test DDM when only fallbacks exist (no missing chunks)."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_fallback_indices=[1])

        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        with open(ddm_path, 'r') as f:
            meta = json.load(f)

        assert meta['needs_healing'] is True
        assert meta['missing_indices'] == []
        assert meta['fallback_indices'] == [1]

    def test_ddm_both_missing_and_fallback(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test DDM with both missing and fallback indices."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_missing_indices=[0],
                        mm0_fallback_indices=[3, 7])

        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        with open(ddm_path, 'r') as f:
            meta = json.load(f)

        assert meta['needs_healing'] is True
        assert meta['healing_chunks'] == 3
        assert meta['missing_indices'] == [0]
        assert meta['fallback_indices'] == [3, 7]

        mm0 = meta['mipmaps'][0]
        assert mm0['complete'] is False
        assert mm0['valid'] == mm0['total'] - 1  # only missing reduces valid

    def test_load_rejects_fallback_chunks_and_sets_flags(self, dds_cache, mock_tile, sample_dds_bytes):
        """Fallback DDS entries request healing but are not served as cache hits."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_fallback_indices=[2, 5])

        tile2 = MockTile()
        tile2.cache_dir = mock_tile.cache_dir
        loaded = dds_cache.load(tile2.id, tile2.max_zoom, tile2)

        assert loaded is None
        assert tile2._dds_needs_healing is True
        assert tile2._dds_missing_indices == []
        assert tile2._dds_fallback_indices == [2, 5]

    def test_load_rejects_missing_and_fallback_chunks(self, dds_cache, mock_tile, sample_dds_bytes):
        """Strict cache misses still expose both healing index lists."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_missing_indices=[1],
                        mm0_fallback_indices=[4, 9])

        tile2 = MockTile()
        tile2.cache_dir = mock_tile.cache_dir
        loaded = dds_cache.load(tile2.id, tile2.max_zoom, tile2)

        assert loaded is None
        assert tile2._dds_needs_healing is True
        assert tile2._dds_missing_indices == [1]
        assert tile2._dds_fallback_indices == [4, 9]

    def test_complete_tile_no_fallback_flags(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that load() does not set fallback flags for complete tiles."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)

        tile2 = MockTile()
        tile2.cache_dir = mock_tile.cache_dir
        loaded = dds_cache.load(tile2.id, tile2.max_zoom, tile2)

        assert loaded is not None
        assert tile2._dds_needs_healing is False
        assert tile2._dds_missing_indices == []
        assert tile2._dds_fallback_indices == []

    def test_backward_compat_old_ddm_no_fallback_field(self, dds_cache, mock_tile,
                                                        sample_dds_bytes):
        """Test that loading a DDM without fallback_indices defaults to []."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_missing_indices=[1])

        # Manually strip fallback_indices from the DDM to simulate old format
        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        with open(ddm_path, 'r') as f:
            meta = json.load(f)
        del meta['fallback_indices']
        with open(ddm_path, 'w') as f:
            json.dump(meta, f)

        tile2 = MockTile()
        tile2.cache_dir = mock_tile.cache_dir
        loaded = dds_cache.load(tile2.id, tile2.max_zoom, tile2)

        assert loaded is None
        assert tile2._dds_needs_healing is True
        assert tile2._dds_missing_indices == [1]
        assert tile2._dds_fallback_indices == []

    def test_store_from_file_with_fallback(self, dds_cache, mock_tile,
                                            sample_dds_bytes, cache_dir):
        """Test store_from_file preserves fallback_indices."""
        source_path = os.path.join(cache_dir, "ephemeral_tile.dds")
        with open(source_path, 'wb') as f:
            f.write(sample_dds_bytes)

        result = dds_cache.store_from_file(
            mock_tile.id, mock_tile.max_zoom, source_path, mock_tile,
            mm0_fallback_indices=[6, 8])
        assert result is True

        tile2 = MockTile()
        tile2.cache_dir = mock_tile.cache_dir
        loaded = dds_cache.load(tile2.id, tile2.max_zoom, tile2)
        assert loaded is None
        assert tile2._dds_fallback_indices == [6, 8]


# ============================================================================
# ZL Downgrade Tests
# ============================================================================

class TestDynamicDDSCacheDowngrade:
    """Tests for ZL downgrade (mipmap stripping) functionality."""

    def test_downgrade_zl_basic(self, dds_cache, cache_dir, sample_dds_bytes):
        """Test basic ZL downgrade with mipmap stripping."""
        tile_16 = MockTile(max_zoom=16, dds_width=4096, dds_height=4096)
        tile_16.cache_dir = cache_dir
        dds_cache.store(tile_16.id, 16, sample_dds_bytes, tile_16)

        tile_15 = MockTile(max_zoom=15, dds_width=2048, dds_height=2048)
        tile_15.cache_dir = cache_dir

        result = dds_cache.downgrade_zl(
            tile_15.id, old_max_zoom=16, new_max_zoom=15, tile=tile_15,
            new_mm0_manifest=_manifest_rows_from_mm0(
                tile_15,
                15,
                sample_dds_bytes[
                    tile_16.dds.mipmap_list[1].startpos:
                    tile_16.dds.mipmap_list[1].endpos
                ],
            ),
        )

        assert result is not None
        assert len(result) == tile_15.dds.total_size

        # old mm1 (2048x2048 data) becomes new mm0
        old_mm1 = tile_16.dds.mipmap_list[1]
        new_mm0 = tile_15.dds.mipmap_list[0]
        old_data = sample_dds_bytes[old_mm1.startpos:old_mm1.endpos]
        new_data = result[new_mm0.startpos:new_mm0.startpos + len(old_data)]
        assert new_data == old_data

    def test_downgrade_zl_rejects_multi_step(self, dds_cache, cache_dir, sample_dds_bytes):
        """Test that multi-step downgrades (ZL17->ZL15) are rejected."""
        tile = MockTile(max_zoom=15, dds_width=2048, dds_height=2048)
        tile.cache_dir = cache_dir

        result = dds_cache.downgrade_zl(
            tile.id, old_max_zoom=17, new_max_zoom=15, tile=tile
        )
        assert result is None

    def test_downgrade_zl_old_entry_deleted(self, dds_cache, cache_dir, sample_dds_bytes):
        """Test that old ZL entry is cleaned up after downgrade."""
        tile_16 = MockTile(max_zoom=16, dds_width=4096, dds_height=4096)
        tile_16.cache_dir = cache_dir
        dds_cache.store(tile_16.id, 16, sample_dds_bytes, tile_16)

        old_dds_path, old_ddm_path = dds_cache._paths_for(
            tile_16.row, tile_16.col, tile_16.maptype,
            tile_16.tilename_zoom, 16)
        assert os.path.exists(old_dds_path)

        tile_15 = MockTile(max_zoom=15, dds_width=2048, dds_height=2048)
        tile_15.cache_dir = cache_dir
        result = dds_cache.downgrade_zl(
            tile_15.id, old_max_zoom=16, new_max_zoom=15, tile=tile_15,
            new_mm0_manifest=_manifest_rows_from_mm0(
                tile_15,
                15,
                sample_dds_bytes[
                    tile_16.dds.mipmap_list[1].startpos:
                    tile_16.dds.mipmap_list[1].endpos
                ],
            ),
        )
        assert result is not None
        assert not os.path.exists(old_dds_path)
        assert not os.path.exists(old_ddm_path)

    def test_downgrade_zl_new_entry_loadable(self, dds_cache, cache_dir, sample_dds_bytes):
        """Test that the downgraded entry can be loaded at the new ZL."""
        tile_16 = MockTile(max_zoom=16, dds_width=4096, dds_height=4096)
        tile_16.cache_dir = cache_dir
        dds_cache.store(tile_16.id, 16, sample_dds_bytes, tile_16)

        tile_15 = MockTile(max_zoom=15, dds_width=2048, dds_height=2048)
        tile_15.cache_dir = cache_dir
        downgraded = dds_cache.downgrade_zl(
            tile_15.id, old_max_zoom=16, new_max_zoom=15, tile=tile_15,
            new_mm0_manifest=_manifest_rows_from_mm0(
                tile_15,
                15,
                sample_dds_bytes[
                    tile_16.dds.mipmap_list[1].startpos:
                    tile_16.dds.mipmap_list[1].endpos
                ],
            ),
        )
        assert downgraded is not None

        loaded = dds_cache.load(tile_15.id, 15, tile_15)
        assert loaded is not None
        assert loaded == downgraded

    def test_zl_downgrade_hint_in_load(self, dds_cache, cache_dir, sample_dds_bytes):
        """Test that load() sets _dds_downgrade_available when higher-ZL DDS exists."""
        tile_16 = MockTile(max_zoom=16, dds_width=4096, dds_height=4096)
        tile_16.cache_dir = cache_dir
        dds_cache.store(tile_16.id, 16, sample_dds_bytes, tile_16)

        tile_15 = MockTile(max_zoom=15, dds_width=2048, dds_height=2048)
        tile_15.cache_dir = cache_dir

        result = dds_cache.load(tile_15.id, 15, tile_15)
        assert result is None
        assert tile_15._dds_downgrade_available is not None
        old_path, old_meta = tile_15._dds_downgrade_available
        assert old_meta['max_zl'] == 16

    def test_downgrade_zl_disabled_cache(self, cache_dir):
        """Test that downgrade_zl returns None when cache is disabled."""
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
        cache = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=0, enabled=False)
        tile = MockTile(max_zoom=15, dds_width=2048, dds_height=2048)
        tile.cache_dir = cache_dir

        result = cache.downgrade_zl(tile.id, old_max_zoom=16, new_max_zoom=15, tile=tile)
        assert result is None


# ============================================================================
# JPEG Cleanup Tests
# ============================================================================

class TestJPEGCleanup:
    """Tests for JPEG cleanup after complete DDS store."""

    def test_cleanup_source_jpegs_basic(self, cache_dir):
        """Test that cleanup_source_jpegs deletes JPEG files."""
        from autoortho.aopipeline.dynamic_dds_cache import cleanup_source_jpegs

        for i in range(3):
            jpeg_path = os.path.join(cache_dir, f"{1600+i}_{3200}_{16}_BI.jpg")
            with open(jpeg_path, 'wb') as f:
                f.write(b'\xff\xd8\xff' + b'\x00' * 100)

        deleted = cleanup_source_jpegs(
            cache_dir=cache_dir,
            col=100, row=200,
            tilename_zoom=12, max_zoom=16, min_zoom=16,
            width=3, height=1, maptype="BI"
        )
        assert deleted == 3

        for i in range(3):
            assert not os.path.exists(
                os.path.join(cache_dir, f"{1600+i}_{3200}_{16}_BI.jpg"))

    def test_cleanup_source_jpegs_missing_files(self, cache_dir):
        """Test that cleanup handles missing JPEG files gracefully."""
        from autoortho.aopipeline.dynamic_dds_cache import cleanup_source_jpegs

        deleted = cleanup_source_jpegs(
            cache_dir=cache_dir,
            col=100, row=200,
            tilename_zoom=12, max_zoom=16, min_zoom=16,
            width=2, height=2, maptype="BI"
        )
        assert deleted == 0

    def test_cleanup_source_jpegs_partial(self, cache_dir):
        """Test cleanup deletes only existing files."""
        from autoortho.aopipeline.dynamic_dds_cache import cleanup_source_jpegs

        jpeg_path = os.path.join(cache_dir, f"1600_3200_16_BI.jpg")
        with open(jpeg_path, 'wb') as f:
            f.write(b'\xff\xd8\xff' + b'\x00' * 100)

        deleted = cleanup_source_jpegs(
            cache_dir=cache_dir,
            col=100, row=200,
            tilename_zoom=12, max_zoom=16, min_zoom=16,
            width=2, height=2, maptype="BI"
        )
        assert deleted == 1


# ============================================================================
# Get Staging Path Tests
# ============================================================================

class TestGetStagingPath:
    """Tests for get_staging_path used by native direct-to-disk writes."""

    def test_staging_path_format(self, dds_cache, mock_tile):
        """Test staging path has expected format."""
        path = dds_cache.get_staging_path(
            mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert path is not None
        assert path.endswith(f".tmp.{os.getpid()}")
        assert "dds_cache" in path

    def test_staging_path_disabled(self, cache_dir, mock_tile):
        """Test staging path returns None when cache is disabled."""
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
        cache = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=0, enabled=False)
        path = cache.get_staging_path(mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert path is None

    def test_staging_path_parent_dir_created(self, dds_cache, mock_tile):
        """Test that get_staging_path creates parent directories."""
        path = dds_cache.get_staging_path(
            mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert path is not None
        parent = os.path.dirname(path)
        assert os.path.isdir(parent)

    @pytest.mark.parametrize("compression", ["none", "zstd"])
    def test_build_staged_in_place_is_stored(
        self, dds_cache, mock_tile, sample_dds_bytes, monkeypatch, compression,
    ):
        """A build written to the staging path reaches the cache.

        The staging path is the store's own temp name. Stored uncompressed
        (direct reads on, the default), the store removed that temp file to
        make room for a link to the source, which was the same file: every
        background build failed with "file not found".
        """
        from autoortho.aopipeline import dynamic_dds_cache as module

        if compression == "zstd" and not module._HAS_ZSTD:
            pytest.skip("zstandard unavailable")
        monkeypatch.setattr(dds_cache, "_max_size", 32 * 1024 * 1024)
        monkeypatch.setattr(dds_cache, "_compression", compression)
        staging = dds_cache.get_staging_path(
            mock_tile.id, mock_tile.max_zoom, mock_tile)
        with open(staging, "wb") as staged:
            staged.write(sample_dds_bytes)

        assert dds_cache.store_from_file(
            mock_tile.id, mock_tile.max_zoom, staging, mock_tile
        ) is True

        assert not os.path.exists(staging)
        assert dds_cache.contains(mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert dds_cache.load(
            mock_tile.id, mock_tile.max_zoom, mock_tile
        ) == sample_dds_bytes

    def test_rejected_staged_build_leaves_no_temp_file(
        self, dds_cache, mock_tile, sample_dds_bytes, monkeypatch,
    ):
        """A staged build the cache does not take is not left on disk."""
        monkeypatch.setattr(dds_cache, "_compression", "none")
        staging = dds_cache.get_staging_path(
            mock_tile.id, mock_tile.max_zoom, mock_tile)
        with open(staging, "wb") as staged:
            staged.write(sample_dds_bytes)

        # No row manifest: the store is refused.
        assert dds_cache.store_from_file(
            mock_tile.id, mock_tile.max_zoom, staging, mock_tile,
            mm0_manifest={},
        ) is False

        assert not os.path.exists(staging)
        assert not dds_cache.contains(
            mock_tile.id, mock_tile.max_zoom, mock_tile)

    def test_rejected_source_elsewhere_is_kept(
        self, dds_cache, mock_tile, sample_dds_bytes, cache_dir,
    ):
        """Only the cache's own staging file is removed on a failed store."""
        source_path = os.path.join(cache_dir, "ephemeral_tile.dds")
        with open(source_path, "wb") as source:
            source.write(sample_dds_bytes)

        assert dds_cache.store_from_file(
            mock_tile.id, mock_tile.max_zoom, source_path, mock_tile,
            mm0_manifest={},
        ) is False

        assert os.path.exists(source_path)


# ============================================================================
# Zstd Compression Tests
# ============================================================================

class TestZstdCompression:
    """Tests for zstd disk compression of cached DDS files."""

    def test_compressed_round_trip(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test store + load round-trip returns identical bytes with compression."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        loaded = dds_cache.load(mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert loaded is not None
        assert loaded == sample_dds_bytes

    def test_compressed_file_is_smaller(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that the on-disk file is smaller than uncompressed DDS."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)

        dds_path, _ = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        disk_size = os.path.getsize(dds_path)
        assert disk_size < len(sample_dds_bytes)

    def test_ddm_records_compression(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that DDM metadata records disk_compression field."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)

        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        with open(ddm_path, 'r') as f:
            meta = json.load(f)

        assert meta.get('disk_compression') == 'zstd'

    def test_uncompressed_files_still_loadable(self, cache_dir, mock_tile, sample_dds_bytes, monkeypatch):
        """Test backwards compat: uncompressed files load when compression is now enabled."""
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache

        # Store with compression disabled
        monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'dds_compression', 'none')
        cache_none = DynamicDDSCache(
            cache_dir=cache_dir, max_size_mb=100, enabled=True
        )
        cache_none.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)

        # Load with compression enabled (new instance reads 'zstd' from config)
        monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'dds_compression', 'zstd')
        cache_zstd = DynamicDDSCache(
            cache_dir=cache_dir, max_size_mb=100, enabled=True
        )
        cache_zstd.scan_existing()

        loaded = cache_zstd.load(mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert loaded is not None
        assert loaded == sample_dds_bytes

    def test_no_compression_mode(self, cache_dir, mock_tile, sample_dds_bytes, monkeypatch):
        """Test dds_compression=none stores raw DDS data."""
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache

        monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'dds_compression', 'none')
        cache = DynamicDDSCache(
            cache_dir=cache_dir, max_size_mb=100, enabled=True
        )

        cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)

        dds_path, ddm_path = cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        assert os.path.getsize(dds_path) == len(sample_dds_bytes)

        with open(ddm_path, 'r') as f:
            meta = json.load(f)
        assert meta.get('disk_compression') == 'none'

    def test_lru_tracks_complete_compressed_entry(
        self, dds_cache, mock_tile, sample_dds_bytes
    ):
        """LRU usage includes compressed DDS data and its metadata sidecar."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)

        dds_path, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        disk_size = os.path.getsize(dds_path)

        disk_usage = dds_cache.get_disk_usage()
        assert disk_usage == dds_cache._entry_disk_size(dds_path, ddm_path)
        assert disk_usage > disk_size

    def test_store_from_file_compressed(self, dds_cache, mock_tile, sample_dds_bytes, cache_dir):
        """Test store_from_file compresses the source file."""
        source_path = os.path.join(cache_dir, "ephemeral_tile.dds")
        with open(source_path, 'wb') as f:
            f.write(sample_dds_bytes)

        dds_cache.store_from_file(
            mock_tile.id, mock_tile.max_zoom, source_path, mock_tile)

        loaded = dds_cache.load(mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert loaded is not None
        assert loaded == sample_dds_bytes

        # Verify the cached file is compressed (smaller than source)
        dds_path, _ = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        assert os.path.getsize(dds_path) < len(sample_dds_bytes)

    def test_compressed_staleness_not_false_positive(self, dds_cache, mock_tile, sample_dds_bytes):
        """Test that compressed files are not falsely flagged as stale."""
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)

        # Load twice -- if staleness check was wrong, second load would fail
        loaded1 = dds_cache.load(mock_tile.id, mock_tile.max_zoom, mock_tile)
        loaded2 = dds_cache.load(mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert loaded1 is not None
        assert loaded2 is not None
        assert loaded1 == loaded2 == sample_dds_bytes

    def test_incremental_store_compressed(self, dds_cache, mock_tile):
        """Test that incremental stores are compressed when zstd is enabled."""
        total_size = 128 + 8192 + 2048
        mm_data = {1: b'\xAA' * 2048}
        mm_offsets = {0: (128, 8192), 1: (128 + 8192, 2048)}

        dds_cache.store_incremental(
            mock_tile.id, mock_tile.max_zoom,
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom,
            b'DDS ' + b'\x00' * 124,
            total_size, 4096, 4096, 2,
            mm_data, mm_offsets
        )

        dds_path, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom
        )
        with open(ddm_path, 'r') as f:
            meta = json.load(f)

        assert meta.get('disk_compression') == 'zstd'

        # On-disk file should be smaller than the uncompressed total
        disk_size = os.path.getsize(dds_path)
        assert disk_size < total_size

    def test_upgrade_zl_with_compression(self, dds_cache, cache_dir, sample_dds_bytes):
        """Test ZL upgrade works with compressed source files."""
        tile_16 = MockTile(max_zoom=16, dds_width=4096, dds_height=4096)
        tile_16.cache_dir = cache_dir
        dds_cache.store(tile_16.id, 16, sample_dds_bytes, tile_16)

        tile_17 = MockTile(max_zoom=17, dds_width=8192, dds_height=8192)
        tile_17.cache_dir = cache_dir

        new_mm0_size = tile_17.dds.mipmap_list[0].length
        new_mm0_bytes = bytes([0xBB]) * new_mm0_size

        result = dds_cache.upgrade_zl(
            tile_17.id, old_max_zoom=16, new_max_zoom=17,
            new_mm0_bytes=new_mm0_bytes, tile=tile_17,
            new_mm0_manifest=_manifest_rows_from_mm0(
                tile_17,
                17,
                new_mm0_bytes,
            ),
        )
        assert result is not None
        assert len(result) == tile_17.dds.total_size

    def test_downgrade_zl_with_compression(self, dds_cache, cache_dir, sample_dds_bytes):
        """Test ZL downgrade works with compressed source files."""
        tile_16 = MockTile(max_zoom=16, dds_width=4096, dds_height=4096)
        tile_16.cache_dir = cache_dir
        dds_cache.store(tile_16.id, 16, sample_dds_bytes, tile_16)

        tile_15 = MockTile(max_zoom=15, dds_width=2048, dds_height=2048)
        tile_15.cache_dir = cache_dir

        result = dds_cache.downgrade_zl(
            tile_15.id, old_max_zoom=16, new_max_zoom=15, tile=tile_15,
            new_mm0_manifest=_manifest_rows_from_mm0(
                tile_15,
                15,
                sample_dds_bytes[
                    tile_16.dds.mipmap_list[1].startpos:
                    tile_16.dds.mipmap_list[1].endpos
                ],
            ),
        )
        assert result is not None
        assert len(result) == tile_15.dds.total_size

    def test_migrate_uncompressed(self, cache_dir, mock_tile, sample_dds_bytes, monkeypatch):
        """Test that migrate_uncompressed re-compresses old uncompressed files."""
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache

        # Store with compression disabled
        monkeypatch.setattr(MockCFG.pydds, 'dds_compression', 'none')
        cache_none = DynamicDDSCache(cache_dir, max_size_mb=512, enabled=True)
        cache_none.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)

        dds_path, ddm_path = cache_none._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom)
        original_size = os.path.getsize(dds_path)

        # Create a new cache instance with compression enabled
        monkeypatch.setattr(MockCFG.pydds, 'dds_compression', 'zstd')
        cache_zstd = DynamicDDSCache(cache_dir, max_size_mb=512, enabled=True)
        cache_zstd.scan_existing()

        migrated = cache_zstd.migrate_uncompressed()
        assert migrated == 1

        # File should now be smaller
        new_size = os.path.getsize(dds_path)
        assert new_size < original_size

        # DDM should record zstd compression
        with open(ddm_path, 'r') as f:
            meta = json.load(f)
        assert meta.get('disk_compression') == 'zstd'

        # Round-trip: loading should still return original data
        loaded = cache_zstd.load(mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert loaded == sample_dds_bytes

    def test_incremental_subsequent_writes_on_compressed(self, dds_cache, mock_tile):
        """Test that subsequent incremental writes work on already-compressed files."""
        total_size = 128 + 8192 + 2048
        header = b'DDS ' + b'\x00' * 124

        # First incremental write (mipmap 1)
        dds_cache.store_incremental(
            mock_tile.id, mock_tile.max_zoom,
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom,
            header, total_size, 4096, 4096, 2,
            {1: b'\xBB' * 2048}, {0: (128, 8192), 1: (128 + 8192, 2048)}
        )

        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom)
        with open(ddm_path, 'r') as f:
            meta1 = json.load(f)
        assert 1 in meta1['populated_mipmaps']
        assert 0 not in meta1['populated_mipmaps']

        # Mipmap zero cannot be committed without immutable row manifests.
        assert not dds_cache.store_incremental(
            mock_tile.id, mock_tile.max_zoom,
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom,
            header, total_size, 4096, 4096, 2,
            {0: b'\xAA' * 8192}, {0: (128, 8192), 1: (128 + 8192, 2048)}
        )

        with open(ddm_path, 'r') as f:
            meta2 = json.load(f)
        assert 0 not in meta2['populated_mipmaps']
        assert 1 in meta2['populated_mipmaps']
        assert meta2.get('disk_compression') == 'zstd'


# ============================================================================
# DDM v4 partial-row persistence tests
# ============================================================================

class TestDDMv5PartialRows:
    def test_v2_and_v3_metadata_are_invalidated(
        self, dds_cache, mock_tile, sample_dds_bytes
    ):
        """Old compiled entries are untrusted and removed."""
        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom)
        for version in (2, 3):
            assert dds_cache.store(
                mock_tile.id,
                mock_tile.max_zoom,
                sample_dds_bytes,
                mock_tile,
            )
            with open(ddm_path) as metadata_file:
                current = json.load(metadata_file)
            legacy = dict(current)
            legacy["v"] = version
            legacy.pop("partial_mipmaps", None)
            if version == 2:
                legacy.pop("populated_mipmaps", None)
            with open(ddm_path, "w") as metadata_file:
                json.dump(legacy, metadata_file)
            assert dds_cache.load_metadata(
                mock_tile.id, mock_tile.max_zoom, mock_tile) is None
            assert not os.path.exists(ddm_path)

    def test_future_metadata_is_a_cache_miss(
        self, dds_cache, mock_tile, sample_dds_bytes
    ):
        assert dds_cache.store(
            mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        dds_path, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom)
        with open(ddm_path) as metadata_file:
            metadata = json.load(metadata_file)
        metadata["v"] = 99
        with open(ddm_path, "w") as metadata_file:
            json.dump(metadata, metadata_file)

        assert os.path.exists(dds_path)
        assert dds_cache.load_metadata(
            mock_tile.id, mock_tile.max_zoom, mock_tile) is None
        assert dds_cache.load(mock_tile.id, mock_tile.max_zoom, mock_tile) is None
        assert not dds_cache.contains(mock_tile.id, mock_tile.max_zoom, mock_tile)

    def test_partial_rows_are_v5_and_manifest_backed(self, dds_cache, mock_tile):
        assert dds_cache.append_partial_row(
            mock_tile.id, mock_tile.max_zoom, mock_tile, 0, b"first", 2,
            revision=7)
        metadata = dds_cache.load_metadata(
            mock_tile.id, mock_tile.max_zoom, mock_tile)

        assert metadata["v"] == 5
        assert 0 not in metadata["populated_mipmaps"]
        assert metadata["partial_mipmaps"]["0"] == {
            "unit": "chunk_row",
            "total": 2,
            "covered": [0],
            "degraded": [],
            "revision": 7,
            "row_revisions": {"0": 7},
        }
        assert dds_cache.load_partial_rows(
            mock_tile.id, mock_tile.max_zoom, mock_tile) == {0: b"first"}
        assert dds_cache.append_partial_row(
            mock_tile.id, mock_tile.max_zoom, mock_tile, 1, b"second", 2)
        metadata = dds_cache.load_metadata(
            mock_tile.id, mock_tile.max_zoom, mock_tile)
        assert 0 not in metadata["populated_mipmaps"]
        assert metadata["partial_mipmaps"]["0"]["covered"] == [0, 1]
        assert dds_cache.load_partial_rows(
            mock_tile.id, mock_tile.max_zoom, mock_tile
        ) == {0: b"first", 1: b"second"}

    def test_partial_row_provenance_round_trips(self, dds_cache, mock_tile):
        from autoortho.dds_manifest import manifests_from_dict

        provenance = bytes([1] * 16)
        assert dds_cache.append_partial_row(
            mock_tile.id,
            mock_tile.max_zoom,
            mock_tile,
            0,
            b"row",
            2,
            provenance=provenance,
        )

        metadata = dds_cache.load_metadata(
            mock_tile.id,
            mock_tile.max_zoom,
            mock_tile,
        )

        manifests = manifests_from_dict(
            metadata["mm0_manifest"],
            tile_id=mock_tile.id,
        )
        assert manifests[0].sources == provenance

    def test_partial_row_completion_reports_persistence_result(
        self,
        dds_cache,
        mock_tile,
    ):
        completed = []
        assert dds_cache.enqueue_partial_row(
            mock_tile.id,
            mock_tile.max_zoom,
            mock_tile,
            0,
            b"row",
            2,
            provenance=bytes([1, 1]),
            completion_callback=lambda success, row: completed.append(
                (success, row)
            ),
        )
        assert dds_cache.flush_partial_rows(timeout=2)
        assert completed == [(True, 0)]

    def test_complete_store_serializes_against_partial_append(
        self,
        dds_cache,
        mock_tile,
        sample_dds_bytes,
        monkeypatch,
    ):
        entered = threading.Event()
        release = threading.Event()
        original_append = dds_cache._append_row_record

        def blocked_append(*args, **kwargs):
            entered.set()
            release.wait(1)
            return original_append(*args, **kwargs)

        monkeypatch.setattr(
            dds_cache,
            "_append_row_record",
            blocked_append,
        )
        append_result = []
        store_result = []
        append_thread = threading.Thread(
            target=lambda: append_result.append(
                dds_cache.append_partial_row(
                    mock_tile.id,
                    mock_tile.max_zoom,
                    mock_tile,
                    0,
                    b"row",
                    2,
                )
            )
        )
        append_thread.start()
        assert entered.wait(1)
        store_thread = threading.Thread(
            target=lambda: store_result.append(
                dds_cache.store(
                    mock_tile.id,
                    mock_tile.max_zoom,
                    sample_dds_bytes,
                    mock_tile,
                )
            )
        )
        store_thread.start()
        time.sleep(0.02)
        release.set()
        append_thread.join()
        store_thread.join()

        metadata = dds_cache.load_metadata(
            mock_tile.id,
            mock_tile.max_zoom,
            mock_tile,
        )
        assert append_result == [True]
        assert store_result == [True]
        assert 0 in metadata["populated_mipmaps"]
        assert metadata["partial_mipmaps"] == {}
        _dds_path, ddm_path = dds_cache._paths_for(
            mock_tile.row,
            mock_tile.col,
            mock_tile.maptype,
            mock_tile.tilename_zoom,
            mock_tile.max_zoom,
        )
        assert not os.path.exists(dds_cache._row_records_path(ddm_path))

    def test_enqueue_store_transfers_snapshot_without_blocking(
        self,
        dds_cache,
        mock_tile,
        sample_dds_bytes,
        monkeypatch,
    ):
        entered = threading.Event()
        release = threading.Event()
        original_store = dds_cache.store

        def blocked_store(*args, **kwargs):
            entered.set()
            release.wait(1)
            return original_store(*args, **kwargs)

        monkeypatch.setattr(dds_cache, "store", blocked_store)
        started = time.monotonic()
        assert dds_cache.enqueue_store(
            mock_tile.id,
            mock_tile.max_zoom,
            sample_dds_bytes,
            mock_tile,
        )
        elapsed = time.monotonic() - started

        assert elapsed < 0.1
        assert entered.wait(1)
        release.set()

    def test_partial_row_reader_ignores_corrupt_and_truncated_records(
        self, dds_cache, mock_tile
    ):
        from autoortho.aopipeline import dynamic_dds_cache as cache_module

        assert dds_cache.append_partial_row(
            mock_tile.id, mock_tile.max_zoom, mock_tile, 0, b"good", 2,
            revision=1)
        _, ddm_path = dds_cache._paths_for(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom)
        record_path = dds_cache._row_records_path(ddm_path)
        bad_header = cache_module._ROW_RECORD_HEADER.pack(
            cache_module._ROW_RECORD_MAGIC, cache_module._ROW_RECORD_SCHEMA,
            0, 2, 3, b"\0" * 32)
        with open(record_path, "ab") as records:
            records.write(bad_header + b"bad")
            records.write(b"truncated")

        assert dds_cache.load_partial_rows(
            mock_tile.id, mock_tile.max_zoom, mock_tile) == {0: b"good"}

    def test_newest_referenced_row_revision_wins(self, dds_cache, mock_tile):
        assert dds_cache.append_partial_row(
            mock_tile.id, mock_tile.max_zoom, mock_tile, 0, b"old", 2,
            revision=1)
        assert dds_cache.append_partial_row(
            mock_tile.id, mock_tile.max_zoom, mock_tile, 0, b"new", 2,
            revision=2)
        assert dds_cache.load_partial_rows(
            mock_tile.id, mock_tile.max_zoom, mock_tile) == {0: b"new"}

    def test_partial_rows_update_complete_entry_accounting(
        self, dds_cache, mock_tile
    ):
        class Budget:
            def __init__(self):
                self.changes = []

            def account_dds(self, amount):
                self.changes.append(amount)

        budget = Budget()
        dds_cache._budget_manager = budget

        assert dds_cache.append_partial_row(
            mock_tile.id,
            mock_tile.max_zoom,
            mock_tile,
            0,
            b"row-data",
            2,
        )
        dds_path, ddm_path = dds_cache._paths_for(
            mock_tile.row,
            mock_tile.col,
            mock_tile.maptype,
            mock_tile.tilename_zoom,
            mock_tile.max_zoom,
        )
        expected = dds_cache._entry_disk_size(dds_path, ddm_path)

        assert expected > len(b"row-data")
        assert dds_cache.get_disk_usage() == expected
        assert sum(budget.changes) == expected

    def test_scan_existing_discovers_partial_row_only_entry(
        self, cache_dir, mock_tile
    ):
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache

        writer = DynamicDDSCache(cache_dir, max_size_mb=10)
        assert writer.append_partial_row(
            mock_tile.id,
            mock_tile.max_zoom,
            mock_tile,
            0,
            b"row-data",
            2,
        )
        writer.close()

        reader = DynamicDDSCache(cache_dir, max_size_mb=10)
        try:
            assert reader.scan_existing() == 1
            dds_path, ddm_path = reader._paths_for(
                mock_tile.row,
                mock_tile.col,
                mock_tile.maptype,
                mock_tile.tilename_zoom,
                mock_tile.max_zoom,
            )
            assert reader.get_disk_usage() == reader._entry_disk_size(
                dds_path,
                ddm_path,
            )
        finally:
            reader.close()

    def test_partial_row_eviction_removes_and_counts_sidecars(
        self, cache_dir, mock_tile
    ):
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache

        cache = DynamicDDSCache(cache_dir, max_size_mb=10)
        try:
            assert cache.append_partial_row(
                mock_tile.id,
                mock_tile.max_zoom,
                mock_tile,
                0,
                b"row-data",
                2,
            )
            tracked = cache.get_disk_usage()
            assert tracked > 0

            assert cache.evict_lru(1) == tracked
            assert cache.get_disk_usage() == 0
            _dds_path, ddm_path = cache._paths_for(
                mock_tile.row,
                mock_tile.col,
                mock_tile.maptype,
                mock_tile.tilename_zoom,
                mock_tile.max_zoom,
            )
            assert not os.path.exists(ddm_path)
            assert not os.path.exists(cache._row_records_path(ddm_path))
        finally:
            cache.close()

    def test_async_partial_row_queue_coalesces_and_drops(self, cache_dir, mock_tile):
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache

        cache = DynamicDDSCache(
            cache_dir, max_size_mb=10, partial_row_queue_bytes=3)
        started = threading.Event()
        release = threading.Event()
        persisted = []

        def blocked_append(*args, **kwargs):
            started.set()
            release.wait(2)
            persisted.append((args[3], args[4]))
            return True

        cache.append_partial_row = blocked_append
        assert cache.enqueue_partial_row(
            mock_tile.id, mock_tile.max_zoom, mock_tile, 0, b"a", 3)
        assert started.wait(2)
        assert cache.enqueue_partial_row(
            mock_tile.id, mock_tile.max_zoom, mock_tile, 1, b"b", 3)
        assert cache.enqueue_partial_row(
            mock_tile.id, mock_tile.max_zoom, mock_tile, 1, b"cc", 3)
        assert not cache.enqueue_partial_row(
            mock_tile.id, mock_tile.max_zoom, mock_tile, 2, b"dd", 3)
        release.set()
        assert cache.flush_partial_rows(2)

        stats = cache.stats
        assert stats["partial_row_coalesced"] == 1
        assert stats["partial_row_dropped"] == 1
        assert sorted(persisted) == [(0, b"a"), (1, b"cc")]
        cache.close()

    def test_partial_row_worker_survives_an_unexpected_error(
        self, cache_dir, mock_tile,
    ):
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache

        cache = DynamicDDSCache(cache_dir, max_size_mb=10)
        completed = []

        def append(tile_id, max_zoom, tile, row_index, data, total, **kwargs):
            if row_index == 0:
                raise KeyError("row_revisions")
            return row_index == 2

        cache.append_partial_row = append
        try:
            for row in range(3):
                assert cache.enqueue_partial_row(
                    mock_tile.id, mock_tile.max_zoom, mock_tile, row, b"r", 3,
                    completion_callback=lambda ok, index: completed.append(
                        (index, ok)),
                )
                # One batch per row: the failing row must not take the
                # worker down for the batches that follow.
                assert cache.flush_partial_rows(2)

            assert completed == [(0, False), (1, False), (2, True)]
            assert cache._partial_row_worker.is_alive()
            stats = cache.stats
            assert stats["partial_row_worker_exceptions"] == 1
            assert stats["partial_row_not_persisted"] == 2
            assert stats["partial_row_persisted"] == 1
        finally:
            cache.close()


class TestHealingRestoresServableEntries:
    """Healing must update the row manifests that gate serving."""

    @staticmethod
    def _jpeg(directory):
        from autoortho.aoimage import AoImage

        path = os.path.join(directory, "heal_source.jpg")
        AoImage.new("RGBA", (256, 256), (90, 120, 60)).write_jpg(path)
        with open(path, "rb") as f:
            data = f.read()
        os.remove(path)
        return data

    def test_heal_rewrites_manifests_until_exact(
        self, dds_cache, mock_tile, sample_dds_bytes
    ):
        from autoortho.dds_manifest import MipmapSource, manifests_from_dict

        mock_tile.dds.compress = (
            lambda w, h, data: b"\x07" * (max(1, w * h >> 4) * 8)
        )
        missing = [1, 17]
        dds_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                        mock_tile, mm0_missing_indices=missing)
        tile = MockTile()
        tile.cache_dir = mock_tile.cache_dir
        tile.dds.compress = mock_tile.dds.compress
        for mm in tile.dds.mipmap_list:
            mm.buffer = None
        assert dds_cache.load(tile.id, tile.max_zoom, tile) is None
        jpeg = self._jpeg(mock_tile.cache_dir)

        # Chunk 1 gets real imagery, chunk 17 only an upscaled substitute.
        dds_cache.patch_missing_chunks(
            tile.id, tile.max_zoom, tile, {1: jpeg, 17: jpeg},
            {17: int(MipmapSource.LOWER_ZL_CACHE)},
        )
        meta = dds_cache.load_metadata(tile.id, tile.max_zoom, tile)
        manifests = manifests_from_dict(meta["mm0_manifest"], tile_id=tile.id)
        assert manifests[0].sources[1] == int(MipmapSource.TARGET_PROVIDER)
        assert manifests[1].sources[1] == int(MipmapSource.LOWER_ZL_CACHE)
        assert meta["missing_indices"] == []
        assert meta["fallback_indices"] == [17]
        reloaded = MockTile()
        reloaded.cache_dir = mock_tile.cache_dir
        assert dds_cache.load(reloaded.id, reloaded.max_zoom, reloaded) is None

        # The real chunk 17 arrives later: the entry becomes servable.
        dds_cache.patch_missing_chunks(tile.id, tile.max_zoom, tile, {17: jpeg})
        meta = dds_cache.load_metadata(tile.id, tile.max_zoom, tile)
        assert meta["fallback_indices"] == []
        assert not meta["needs_healing"]
        served = MockTile()
        served.cache_dir = mock_tile.cache_dir
        assert dds_cache.load(served.id, served.max_zoom, served) is not None


# ============================================================================
# Direct reads: finished textures served from their cache file
# ============================================================================

class TestDirectReads:
    """[pydds] serve_from_disk: open_direct, pins, promotion, DiskTexture."""

    @pytest.fixture
    def direct_cache(self, cache_dir, monkeypatch):
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
        monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'serve_from_disk', True)
        cache = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=100, enabled=True)
        yield cache
        cache.close()

    @staticmethod
    def _open(cache, tile, size=None):
        return cache.open_direct(
            tile.row, tile.col, tile.maptype, tile.tilename_zoom,
            tile.max_zoom, size if size is not None else tile.dds.total_size,
        )

    @staticmethod
    def _texture(cache, entry, **kwargs):
        from autoortho.disk_texture import DiskTexture
        return DiskTexture(entry, unpin=cache.unpin,
                           invalidate=cache.invalidate, **kwargs)

    def test_store_is_uncompressed_and_servable(self, direct_cache, mock_tile, sample_dds_bytes):
        assert direct_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        entry = self._open(direct_cache, mock_tile)
        assert entry is not None
        assert os.path.getsize(entry["dds_path"]) == len(sample_dds_bytes)
        assert direct_cache.is_pinned(entry["key"])
        direct_cache.unpin(entry["key"])
        assert not direct_cache.is_pinned(entry["key"])

    def test_wrong_size_or_zoom_is_not_servable(self, direct_cache, mock_tile, sample_dds_bytes):
        direct_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        assert self._open(direct_cache, mock_tile, size=len(sample_dds_bytes) + 8) is None
        assert direct_cache.open_direct(
            mock_tile.row, mock_tile.col, mock_tile.maptype,
            mock_tile.tilename_zoom, mock_tile.max_zoom + 1, len(sample_dds_bytes),
        ) is None

    def test_inexact_mipmap_zero_is_not_servable(self, direct_cache, mock_tile, sample_dds_bytes):
        manifests = _manifest_rows(mock_tile, mock_tile.max_zoom, sample_dds_bytes, fallback=[3])
        direct_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes,
                           mock_tile, mm0_manifest=manifests)
        assert self._open(direct_cache, mock_tile) is None

    def test_compressed_entry_is_promoted(self, cache_dir, mock_tile, sample_dds_bytes, monkeypatch):
        from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
        old = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=100, enabled=True)
        assert old.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        old.close()
        dds_path, _ = old._paths_for(mock_tile.row, mock_tile.col, mock_tile.maptype,
                                     mock_tile.tilename_zoom, mock_tile.max_zoom)
        assert os.path.getsize(dds_path) < len(sample_dds_bytes)

        monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'serve_from_disk', True)
        cache = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=100, enabled=True)
        try:
            assert self._open(cache, mock_tile) is None
            deadline = time.time() + 5
            entry = None
            while entry is None and time.time() < deadline:
                time.sleep(0.05)
                entry = self._open(cache, mock_tile)
            assert entry is not None
            with open(dds_path, "rb") as f:
                assert f.read() == sample_dds_bytes
            cache.unpin(entry["key"])
        finally:
            cache.close()

    def test_pinned_entries_survive_eviction(self, direct_cache, mock_tile, sample_dds_bytes):
        direct_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        entry = self._open(direct_cache, mock_tile)
        assert direct_cache.evict_lru(10 ** 12) == 0
        assert os.path.exists(entry["dds_path"])
        direct_cache.unpin(entry["key"])
        assert direct_cache.evict_lru(10 ** 12) > 0
        assert not os.path.exists(entry["dds_path"])

    def test_disk_texture_reads_match_the_file(self, direct_cache, mock_tile, sample_dds_bytes):
        direct_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        wanted = []
        texture = self._texture(direct_cache, self._open(direct_cache, mock_tile),
                                note_wanted=lambda mip, width: wanted.append(mip))
        try:
            assert texture.size == len(sample_dds_bytes)
            for offset, length in ((0, 65536), (128, 1 << 20), (5_000_000, 700_000),
                                   (len(sample_dds_bytes) - 100, 4096)):
                assert texture.read(offset, length) == sample_dds_bytes[offset:offset + length]
            assert texture.read(len(sample_dds_bytes), 10) == b""
            assert wanted, "reads feed the paging model"
        finally:
            texture.close()
        assert not direct_cache.is_pinned(texture.key)

    def test_disk_texture_recolours(self, direct_cache, mock_tile, sample_dds_bytes):
        direct_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        texture = self._texture(direct_cache, self._open(direct_cache, mock_tile),
                                recolour=lambda data, offset: b"x" * len(data))
        try:
            assert texture.read(1000, 10) == b"x" * 10
        finally:
            texture.close()

    def test_corrupt_row_fails_and_invalidates(self, direct_cache, mock_tile, sample_dds_bytes):
        from autoortho.disk_texture import DiskTextureFailed, forget_verified
        direct_cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        # A later session: this process did not write the file.
        forget_verified()
        entry = self._open(direct_cache, mock_tile)
        # Same size, same mtime: only the row checksum can tell.
        stat = os.stat(entry["dds_path"])
        with open(entry["dds_path"], "r+b") as f:
            f.seek(128 + 10)
            f.write(b"\xff\xff")
        os.utime(entry["dds_path"], ns=(stat.st_atime_ns, stat.st_mtime_ns))
        texture = self._texture(direct_cache, entry)
        assert texture.read(len(sample_dds_bytes) - 64, 64)  # lower levels: no check
        with pytest.raises(DiskTextureFailed):
            texture.read(128, 4096)
        texture.close()
        assert not os.path.exists(entry["dds_path"])


def _volume_supports_sparse(path):
    import ctypes
    from ctypes import wintypes
    root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
    flags = wintypes.DWORD()
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        root, None, 0, None, None, ctypes.byref(flags), None, 0
    )
    return bool(ok) and bool(flags.value & 0x40)  # FILE_SUPPORTS_SPARSE_FILES


def test_dds_skeleton_is_sized_without_writing_the_gap(dds_cache, cache_dir):
    """The skeleton has its full size and header, reads zeros past the header,
    and on Windows is sparse rather than 45 MB of written zeros."""
    import stat
    path = os.path.join(cache_dir, "skeleton.dds")
    header = b"DDS " + bytes(range(124))
    size = 8 * 1024 * 1024

    assert dds_cache._create_dds_skeleton(path, header, size)

    assert os.path.getsize(path) == size
    with open(path, "rb") as f:
        assert f.read(128) == header
        f.seek(size - 4096)
        assert f.read() == b"\x00" * 4096
    # A row written deep in the file lands where it should.
    with open(path, "r+b") as f:
        f.seek(size - 65536)
        f.write(b"\xab" * 1024)
    with open(path, "rb") as f:
        f.seek(size - 65536)
        assert f.read(1024) == b"\xab" * 1024

    if os.name == "nt" and _volume_supports_sparse(path):
        attrs = os.stat(path).st_file_attributes
        assert attrs & stat.FILE_ATTRIBUTE_SPARSE_FILE


def test_lru_eviction_skips_kept_tiles(cache_dir, monkeypatch):
    """Built textures of tiles whose imagery is kept (downloaded on the
    map) are never evicted to make room."""
    from autoortho.aopipeline import dynamic_dds_cache as ddc
    cache = ddc.DynamicDDSCache(cache_dir=cache_dir, max_size_mb=10, enabled=True)
    kept = os.path.join(cache_dir, "dds_cache", "+40-130", "+47-123", "BI", "1_2_z16.dds")
    other = os.path.join(cache_dir, "dds_cache", "+40-130", "+48-123", "BI", "2_2_z16.dds")
    for path in (kept, other):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(b"DDS " + b"\0" * 1000)
    with cache._lock:
        cache._entries["kept"] = (kept, kept[:-4] + ".ddm", 1004, 0)
        cache._entries["other"] = (other, other[:-4] + ".ddm", 1004, 0)
        cache._current_size += 2008
    monkeypatch.setattr(ddc, "protect_dds", lambda path: "+47-123" in path)
    freed = cache.evict_lru(5000)
    assert freed == 1004
    assert os.path.exists(kept) and not os.path.exists(other)
    assert list(cache._entries) == ["kept"]


# ============================================================================
# The budget counts disk space really used (ready share plan, K1)
# ============================================================================

MB = 1024 * 1024


def _sparse_files_here(folder):
    """Whether a file in ``folder`` can be sparse (NTFS, ext4, APFS: yes;
    FAT32, exFAT: no)."""
    from autoortho.aopipeline.disk_usage import allocated_size
    from autoortho.aopipeline.dynamic_dds_cache import _extend_sparse
    probe = os.path.join(str(folder), "sparse.probe")
    with open(probe, "wb") as f:
        _extend_sparse(f, 4 * MB)
    try:
        return allocated_size(probe) < 4 * MB
    finally:
        os.remove(probe)


def _uncompressed_cache(cache_dir, monkeypatch, max_size_mb=100):
    """A cache that stores textures as they are served (direct reads on)."""
    from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
    monkeypatch.setattr(_mock_cfg_module.CFG.pydds, 'serve_from_disk', True)
    return DynamicDDSCache(cache_dir=cache_dir, max_size_mb=max_size_mb, enabled=True)


def _store_coarse_levels(cache, tile, first_level=3):
    """A partial entry: levels ``first_level`` to the last, as a far texture
    gets them. Returns the bytes written."""
    levels = tile.dds.mipmap_list[first_level:]
    data = {mm.idx: bytes([mm.idx + 1]) * mm.length for mm in levels}
    offsets = {mm.idx: (mm.startpos, mm.length) for mm in levels}
    assert cache.store_incremental(
        tile.id, tile.max_zoom, tile.row, tile.col, tile.maptype,
        tile.tilename_zoom, b"DDS " + b"\x00" * 124, tile.dds.total_size,
        tile.dds.width, tile.dds.height, tile.dds.mipMapCount, data, offsets,
    )
    return sum(len(d) for d in data.values())


def _tile_at(cache_dir, i):
    tile = MockTile(row=21728 + 16 * i)
    tile.cache_dir = cache_dir
    return tile


def _settle(cache):
    """What a few seconds do in a flight: the textures' data leaves the
    system's write cache, and the cache measures its recent entries again."""
    for dirpath, _dirs, files in os.walk(cache._dds_root):
        for name in files:
            if name.endswith(".dds"):
                with open(os.path.join(dirpath, name), "r+b") as f:
                    os.fsync(f.fileno())
    return cache.remeasure_recent()


def test_finest_level_says_what_the_file_can_serve(
        cache_dir, mock_tile, sample_dds_bytes, monkeypatch):
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    far = _tile_at(cache_dir, 40)

    def finest(tile, zoom=None):
        return cache.finest_level(tile.row, tile.col, tile.maptype, tile.tilename_zoom,
                                  tile.max_zoom if zoom is None else zoom)

    try:
        assert finest(mock_tile) is None
        _store_coarse_levels(cache, far, first_level=3)
        assert finest(far) == 3
        assert cache.store(mock_tile.id, mock_tile.max_zoom, sample_dds_bytes, mock_tile)
        assert finest(mock_tile) == 0
        assert finest(mock_tile, mock_tile.max_zoom + 1) is None
        # Another texture format: the entry would be built again.
        monkeypatch.setattr(_mock_cfg_module.CFG.pydds, "format", "BC3")
        assert finest(mock_tile) is None
    finally:
        cache.close()


def test_allocated_size_of_a_plain_file_is_its_size(tmp_path):
    from autoortho.aopipeline.disk_usage import allocated_size
    path = str(tmp_path / "plain.dds")
    with open(path, "wb") as f:
        f.write(b"x" * 1000)

    assert allocated_size(path) == 1000
    assert allocated_size(path, os.stat(path)) == 1000
    entry = next(e for e in os.scandir(str(tmp_path)) if e.name == "plain.dds")
    assert allocated_size(entry.path, entry.stat()) == 1000
    with pytest.raises(OSError):
        allocated_size(str(tmp_path / "missing.dds"))


def test_allocated_size_of_a_sparse_file_is_what_was_written(tmp_path):
    from autoortho.aopipeline.disk_usage import allocated_size
    from autoortho.aopipeline.dynamic_dds_cache import _extend_sparse
    if not _sparse_files_here(tmp_path):
        pytest.skip("no sparse files on this volume")
    path = str(tmp_path / "partial.dds")
    with open(path, "wb") as f:
        _extend_sparse(f, 44 * MB)
        f.seek(30 * MB)
        f.write(b"\xab" * 100_000)
        f.flush()
        os.fsync(f.fileno())  # NTFS counts the data once it is on disk

    assert os.path.getsize(path) == 44 * MB
    assert 100_000 <= allocated_size(path) <= MB
    entry = next(e for e in os.scandir(str(tmp_path)) if e.name == "partial.dds")
    assert allocated_size(entry.path, entry.stat()) == allocated_size(path)


def test_partial_entry_counts_what_it_uses(cache_dir, monkeypatch):
    if not _sparse_files_here(cache_dir):
        pytest.skip("no sparse files on this volume")
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    try:
        tile = _tile_at(cache_dir, 0)
        written = _store_coarse_levels(cache, tile)
        dds_path, _ddm = cache._paths_for(
            tile.row, tile.col, tile.maptype, tile.tilename_zoom, tile.max_zoom)

        assert os.path.getsize(dds_path) == tile.dds.total_size > 10 * MB
        assert cache.get_disk_usage() < MB
        _settle(cache)
        assert written <= cache.get_disk_usage() < MB
    finally:
        cache.close()


def test_recent_entries_are_measured_again(cache_dir, monkeypatch):
    """The size taken at the store may miss what was just written; the count
    and the budget manager's follow once the file system reports it."""
    from autoortho.aopipeline import dynamic_dds_cache as ddc
    if not _sparse_files_here(cache_dir):
        pytest.skip("no sparse files on this volume")
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    accounted = []
    cache._budget_manager = types.SimpleNamespace(account_dds=accounted.append)
    try:
        tile = _tile_at(cache_dir, 0)
        key = cache._tile_key(tile.id, tile.max_zoom)
        written = _store_coarse_levels(cache, tile)
        # As NTFS answers right after a write: nothing allocated yet.
        with cache._lock:
            path, ddm, _size, used = cache._entries[key]
            cache._current_size -= _size
            cache._entries[key] = (path, ddm, 0, used)
        accounted.clear()

        changed = _settle(cache)

        assert changed == cache.get_disk_usage() >= written
        assert sum(accounted) == changed
        assert list(cache._entries) == [key]
        # Nothing new to count: the second look changes nothing, and after
        # a minute the entry is no longer looked at.
        assert cache.remeasure_recent() == 0
        assert key in cache._recent_stores
        monkeypatch.setattr(ddc, "_REMEASURE_SECONDS", 0.0)
        assert cache.remeasure_recent() == 0
        assert cache._recent_stores == {}
    finally:
        cache.close()


def test_entry_is_measured_again_when_levels_are_added(cache_dir, monkeypatch):
    if not _sparse_files_here(cache_dir):
        pytest.skip("no sparse files on this volume")
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    try:
        tile = _tile_at(cache_dir, 0)
        _store_coarse_levels(cache, tile, first_level=4)
        _settle(cache)
        coarse = cache.get_disk_usage()
        _store_coarse_levels(cache, tile, first_level=2)
        _settle(cache)

        # Level 2 of a 4096 px BC1 texture is 512 KB.
        assert cache.get_disk_usage() >= coarse + 512 * 1024
        assert cache.stats["entries"] == 1
    finally:
        cache.close()


def test_partial_entries_do_not_fill_the_budget(cache_dir, monkeypatch):
    """Thirty partial textures are 336 MB by their sizes and about 6 MB on
    disk: a 64 MB budget holds them all."""
    if not _sparse_files_here(cache_dir):
        pytest.skip("no sparse files on this volume")
    cache = _uncompressed_cache(cache_dir, monkeypatch, max_size_mb=64)
    try:
        written = 0
        for i in range(30):
            written += _store_coarse_levels(cache, _tile_at(cache_dir, i))
        _settle(cache)

        stats = cache.stats
        assert stats["entries"] == 30
        assert stats["evictions"] == 0
        assert written / MB <= stats["disk_usage_mb"] < 10
    finally:
        cache.close()


def test_complete_entry_counts_in_full(cache_dir, monkeypatch, sample_dds_bytes):
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    try:
        tile = _tile_at(cache_dir, 0)
        assert cache.store(tile.id, tile.max_zoom, sample_dds_bytes, tile)

        assert cache.get_disk_usage() >= len(sample_dds_bytes)
    finally:
        cache.close()


def test_budget_scan_agrees_with_the_cache(cache_dir, monkeypatch, sample_dds_bytes):
    from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    try:
        whole = _tile_at(cache_dir, 0)
        assert cache.store(whole.id, whole.max_zoom, sample_dds_bytes, whole)
        _store_coarse_levels(cache, _tile_at(cache_dir, 1))
        _settle(cache)

        scanned = DiskBudgetManager._scan_dir_size(
            cache._dds_root, (".dds", ".ddm", ".ddm.rows"))
        assert scanned == cache.get_disk_usage()
    finally:
        cache.close()


def test_eviction_takes_small_entries_last(cache_dir):
    """A partial entry frees nothing: it goes only when no larger entry is
    left to evict, however old it is."""
    from autoortho.aopipeline import dynamic_dds_cache as ddc
    cache = ddc.DynamicDDSCache(cache_dir=cache_dir, max_size_mb=10, enabled=True)
    root = os.path.join(cache_dir, "dds_cache", "+40-130", "+47-123", "BI")
    os.makedirs(root)
    sizes = {"old_small": 1000, "big": 2 * MB, "new_small": 1000, "newest_big": 3 * MB}
    with cache._lock:
        for age, (name, size) in enumerate(sizes.items()):
            path = os.path.join(root, f"{age}_2_z16.dds")
            with open(path, "wb") as fh:
                fh.write(b"DDS ")
            cache._entries[name] = (path, path[:-4] + ".ddm", size, age)
            cache._current_size += size
    try:
        assert cache.evict_lru(1) == 2 * MB
        assert list(cache._entries) == ["old_small", "new_small", "newest_big"]
        assert not os.path.exists(os.path.join(root, "1_2_z16.dds"))

        # More than the large entries hold: they go first, then the oldest
        # small one.
        assert cache.evict_lru(3 * MB + 1) == 3 * MB + 1000
        assert list(cache._entries) == ["new_small"]
        assert cache.get_disk_usage() == 1000
    finally:
        cache.close()


def _mexico_tile(cache_dir, i):
    """A tile whose row and column are real at its zoom (central Mexico)."""
    tile = MockTile(row=28720 + 16 * i, col=14256, tilename_zoom=16, max_zoom=17)
    tile.cache_dir = cache_dir
    return tile


def test_start_scan_takes_keys_from_paths(cache_dir, monkeypatch, sample_dds_bytes):
    """The scan finds every entry under the key it was stored with, and reads
    a .ddm only where the path does not settle the key."""
    from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    whole, part = _mexico_tile(cache_dir, 0), _mexico_tile(cache_dir, 1)
    odd = _tile_at(cache_dir, 0)  # row and column that fit no zoom
    assert cache.store(whole.id, whole.max_zoom, sample_dds_bytes, whole)
    _store_coarse_levels(cache, part)
    _store_coarse_levels(cache, odd)
    _settle(cache)
    stored = {key: entry[:3] for key, entry in cache._entries.items()}
    cache.close()
    assert len(stored) == 3

    read = []
    real_read = DynamicDDSCache._read_ddm
    monkeypatch.setattr(
        DynamicDDSCache, "_read_ddm",
        staticmethod(lambda path: read.append(path) or real_read(path)),
    )
    fresh = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=100, enabled=True)
    try:
        assert fresh.scan_existing() == 3
        assert {key: entry[:3] for key, entry in fresh._entries.items()} == stored
        assert fresh.get_disk_usage() == sum(entry[2] for entry in stored.values())
        assert [os.path.basename(path) for path in read] == [
            f"{odd.row}_{odd.col}_z{odd.max_zoom}.ddm"
        ]
    finally:
        fresh.close()


def test_key_from_path_needs_one_zoom_to_fit(dds_cache):
    # 28720_14256 lies in +21-102 at zoom 16 and nowhere near it at any other.
    assert dds_cache._key_from_path("28720_14256_z17.ddm", "BI", "+21-102") == (
        "28720_14256_BI_16_z17"
    )
    assert dds_cache._key_from_path("28720_14256_z17.ddm", "BI", "+47-123") is None
    assert dds_cache._key_from_path("28720_14256_z17.ddm", "", "+21-102") is None
    assert dds_cache._key_from_path("notes.ddm", "BI", "+21-102") is None
    # Near the corner of the map the same row and column fit several zooms.
    assert dds_cache._key_from_path("0_0_z17.ddm", "BI", "+85-180") is None


def test_start_scan_removes_what_is_left_over(cache_dir, monkeypatch):
    from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    tile = _mexico_tile(cache_dir, 0)
    _store_coarse_levels(cache, tile)
    dds_path, ddm_path = cache._paths_for(
        tile.row, tile.col, tile.maptype, tile.tilename_zoom, tile.max_zoom)
    cache.close()
    folder = os.path.dirname(dds_path)
    an_hour_ago = time.time() - 3600  # left over from an earlier session
    for name in ("1_2_z17.dds", "3_4_z17.ddm.rows", "5_6_z17.ddm"):
        with open(os.path.join(folder, name), "wb") as f:
            f.write(b"left over")
        os.utime(os.path.join(folder, name), (an_hour_ago, an_hour_ago))

    fresh = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=100, enabled=True)
    try:
        assert fresh.scan_existing() == 1
        assert sorted(os.listdir(folder)) == sorted(
            name for name in os.listdir(folder)
            if name.startswith(f"{tile.row}_{tile.col}_"))
        assert os.path.exists(dds_path) and os.path.exists(ddm_path)
    finally:
        fresh.close()


def test_cache_counts_go_through_the_batched_counter(cache_dir, monkeypatch):
    """open_direct counts on every texture open: with getortho's counter set,
    none of those is a call to the parent's statistics store."""
    from autoortho.aopipeline import dynamic_dds_cache as ddc
    counted = []
    monkeypatch.setattr(ddc, "bump_stat", lambda name, n=1: counted.append((name, n)))
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    try:
        tile = _tile_at(cache_dir, 0)
        assert cache.open_direct(
            tile.row, tile.col, tile.maptype, tile.tilename_zoom,
            tile.max_zoom, tile.dds.total_size) is None

        assert counted == [("dds_direct_skip_no_entry", 1)]
    finally:
        cache.close()


# ---------------------------------------------------------------------------
# Review of 2026-12-01 (ready share plan, R15)
# ---------------------------------------------------------------------------

def _pattern_dds(tile, base=0):
    """A whole texture whose every level holds its own byte."""
    data = bytearray(tile.dds.total_size)
    data[:4] = b"DDS "
    for mm in tile.dds.mipmap_list:
        data[mm.startpos:mm.endpos] = bytes([(base + mm.idx) & 0xFF]) * mm.length
    return bytes(data)


def _store_levels(cache, tile, levels, fill=0xEE, store=None):
    store = store or cache.store_incremental
    data = {i: bytes([fill]) * tile.dds.mipmap_list[i].length for i in levels}
    offsets = {i: (tile.dds.mipmap_list[i].startpos, tile.dds.mipmap_list[i].length)
               for i in levels}
    return store(
        tile.id, tile.max_zoom, tile.row, tile.col, tile.maptype,
        tile.tilename_zoom, b"DDS " + b"\x00" * 124, tile.dds.total_size,
        tile.dds.width, tile.dds.height, tile.dds.mipMapCount, data, offsets,
    )


def _entry(cache, tile):
    dds_path, ddm_path = cache._paths_for(
        tile.row, tile.col, tile.maptype, tile.tilename_zoom, tile.max_zoom)
    with open(ddm_path, "r") as f:
        meta = json.load(f)
    with open(dds_path, "rb") as f:
        raw = f.read()
    if meta.get("disk_compression") == "zstd":
        raw = cache._decompress_dds(raw, meta)
    return meta, raw


def test_level_store_and_whole_store_of_one_texture_do_not_mix(dds_cache, cache_dir,
                                                               monkeypatch):
    """A level store merges into the texture file it read. Run outside the
    texture's lock, a whole-texture store landing in between was replaced by
    the level store's older copy, under metadata naming levels the file no
    longer held. Under the lock the two run one after the other."""
    from autoortho.aopipeline import dynamic_dds_cache as ddc
    if not ddc._HAS_ZSTD:
        pytest.skip("zstandard not installed")
    tile = MockTile(dds_width=1024, dds_height=1024)
    tile.cache_dir = cache_dir
    whole = _pattern_dds(tile)
    levels = range(1, tile.dds.mipMapCount)

    inside, go = threading.Event(), threading.Event()
    compress = dds_cache._compress_dds
    level_thread = {}

    def paused_compress(data):
        if threading.current_thread() is level_thread.get("t"):
            inside.set()
            assert go.wait(10)
        return compress(data)

    monkeypatch.setattr(dds_cache, "_compress_dds", paused_compress)
    results = {}
    level_thread["t"] = threading.Thread(
        target=lambda: results.setdefault("level", _store_levels(dds_cache, tile, levels)))
    whole_thread = threading.Thread(
        target=lambda: results.setdefault("whole", dds_cache.store(
            tile.id, tile.max_zoom, whole, tile)))

    level_thread["t"].start()
    assert inside.wait(10), "the level store never reached its merge"
    whole_thread.start()
    whole_thread.join(1.0)
    still_waiting = whole_thread.is_alive()
    go.set()
    level_thread["t"].join(10)
    whole_thread.join(10)

    assert still_waiting, "the whole store ran while a level store held the texture"
    assert results == {"level": True, "whole": True}
    meta, raw = _entry(dds_cache, tile)
    assert meta["populated_mipmaps"] == list(range(tile.dds.mipMapCount))
    assert raw == whole


def test_whole_store_then_level_store_keeps_the_whole_texture(dds_cache, cache_dir):
    tile = MockTile(dds_width=1024, dds_height=1024)
    tile.cache_dir = cache_dir
    whole = _pattern_dds(tile)
    assert dds_cache.store(tile.id, tile.max_zoom, whole, tile)

    assert _store_levels(dds_cache, tile, range(1, tile.dds.mipMapCount))

    meta, raw = _entry(dds_cache, tile)
    assert meta["populated_mipmaps"] == list(range(tile.dds.mipMapCount))
    assert raw == whole


def test_level_with_wrong_length_is_not_named_populated(dds_cache, mock_tile):
    """A level whose bytes do not fit its place is skipped; it used to be
    named populated anyway, so its zeros were served as real."""
    mm1, mm2 = mock_tile.dds.mipmap_list[1], mock_tile.dds.mipmap_list[2]
    assert dds_cache.store_incremental(
        mock_tile.id, mock_tile.max_zoom, mock_tile.row, mock_tile.col,
        mock_tile.maptype, mock_tile.tilename_zoom, b"DDS " + b"\x00" * 124,
        mock_tile.dds.total_size, mock_tile.dds.width, mock_tile.dds.height,
        mock_tile.dds.mipMapCount,
        {1: b"\x11" * mm1.length, 2: b"\x22" * (mm2.length - 8)},
        {1: (mm1.startpos, mm1.length), 2: (mm2.startpos, mm2.length)},
    )
    meta, raw = _entry(dds_cache, mock_tile)
    assert 1 in meta["populated_mipmaps"]
    assert 2 not in meta["populated_mipmaps"]
    assert raw[mm1.startpos:mm1.endpos] == b"\x11" * mm1.length


def test_level_store_on_the_pool_lands_by_close(dds_cache, mock_tile):
    """The level store leaves the read that completed the level; closing the
    cache waits for it."""
    levels = range(3, mock_tile.dds.mipMapCount)
    assert _store_levels(dds_cache, mock_tile, levels, store=dds_cache.enqueue_incremental)
    dds_cache.close()

    meta, raw = _entry(dds_cache, mock_tile)
    assert set(levels) <= set(meta["populated_mipmaps"])
    mm = mock_tile.dds.mipmap_list[3]
    assert raw[mm.startpos:mm.endpos] == b"\xEE" * mm.length
    assert dds_cache._incremental_pending_bytes == 0


def test_level_store_runs_here_past_the_pending_limit(dds_cache, mock_tile, monkeypatch):
    """With too many level bytes already waiting, the store runs on the
    caller's thread: the level is kept, and memory stays bounded."""
    from autoortho.aopipeline import dynamic_dds_cache as ddc
    monkeypatch.setattr(ddc, "INCREMENTAL_PENDING_LIMIT", 0)
    levels = range(3, mock_tile.dds.mipMapCount)

    assert _store_levels(dds_cache, mock_tile, levels, store=dds_cache.enqueue_incremental)

    meta, _raw = _entry(dds_cache, mock_tile)  # already there, no close needed
    assert set(levels) <= set(meta["populated_mipmaps"])


def test_start_scan_keeps_a_texture_a_store_is_still_writing(cache_dir, monkeypatch):
    """A store writes the texture, then its metadata. The scan runs while
    stores already do, so a texture without metadata that is a few seconds
    old is left for its store to finish."""
    from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    tile = _mexico_tile(cache_dir, 0)
    _store_coarse_levels(cache, tile)
    dds_path, _ddm_path = cache._paths_for(
        tile.row, tile.col, tile.maptype, tile.tilename_zoom, tile.max_zoom)
    cache.close()
    in_progress = os.path.join(os.path.dirname(dds_path), "1_2_z17.dds")
    with open(in_progress, "wb") as f:
        f.write(b"being stored")

    fresh = DynamicDDSCache(cache_dir=cache_dir, max_size_mb=100, enabled=True)
    try:
        fresh.scan_existing()
        assert os.path.exists(in_progress)
    finally:
        fresh.close()


# ---------------------------------------------------------------------------
# Prediction plan, P0 (the in-place texture plan's gate W): writes by kind
# ---------------------------------------------------------------------------

def _counting(monkeypatch):
    from autoortho.aopipeline import dynamic_dds_cache as ddc
    counted = {}

    def bump(name, n=1):
        counted[name] = counted.get(name, 0) + n

    monkeypatch.setattr(ddc, "bump_stat", bump)
    return counted


def test_stores_count_their_writes_by_kind(cache_dir, monkeypatch, sample_dds_bytes):
    counted = _counting(monkeypatch)
    cache = _uncompressed_cache(cache_dir, monkeypatch)
    try:
        partial = _tile_at(cache_dir, 0)
        written = _store_coarse_levels(cache, partial)
        # The levels, and the new file's header.
        assert counted["cache_write_bytes_level"] == written + 128
        assert counted["cache_write_bytes_sidecar"] > 0
        assert counted["cache_writes_sidecar"] >= 1

        whole = _tile_at(cache_dir, 1)
        assert cache.store(whole.id, whole.max_zoom, sample_dds_bytes, whole)
        assert counted["cache_write_bytes_complete"] == len(sample_dds_bytes)
        assert counted["cache_writes_complete"] == 1
        assert "cache_write_bytes_staging" not in counted
        # The texture and its metadata each reach the disk with an fsync.
        assert counted["cache_fsyncs"] >= 2
    finally:
        cache.close()


def test_rows_are_timed_from_built_to_servable(dds_cache, mock_tile, monkeypatch):
    counted = _counting(monkeypatch)
    assert dds_cache.enqueue_partial_row(
        mock_tile.id, mock_tile.max_zoom, mock_tile, 0, b"row", 2,
        provenance=bytes([1, 1]),
    )
    assert dds_cache.flush_partial_rows(timeout=2)
    assert counted["row_servable_count"] == 1
    assert counted["row_servable_ms_total"] >= 0
    assert counted["cache_write_bytes_rows"] > 0


# ---------------------------------------------------------------------------
# A finished texture whose older file is open (ready share plan, R21)
# ---------------------------------------------------------------------------

def _refuse_replace(monkeypatch, suffix, times):
    """``os.replace`` onto ``*suffix`` fails ``times`` times, as on Windows
    while the file is open. Returns the attempts made."""
    real, attempts = os.replace, []

    def replace(src, dst):
        if str(dst).endswith(suffix):
            attempts.append(dst)
            if len(attempts) <= times:
                raise PermissionError(13, "Access is denied", str(src), None, str(dst))
        return real(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    return attempts


def _temp_files(cache_dir):
    return [name for _root, _dirs, names in os.walk(cache_dir)
            for name in names if ".tmp." in name]


def _whole_store(cache, cache_dir, tile, data, kind):
    if kind == "store":
        return cache.store(tile.id, tile.max_zoom, data, tile)
    staging = cache.get_staging_path(tile.id, tile.max_zoom, tile)
    with open(staging, "wb") as f:
        f.write(data)
    return cache.store_from_file(tile.id, tile.max_zoom, staging, tile)


@pytest.mark.parametrize("kind", ["store", "store_from_file"])
def test_whole_store_lands_once_the_older_file_is_closed(
    dds_cache, cache_dir, mock_tile, monkeypatch, kind
):
    """With a real open file: Windows refuses the move until it is closed
    (elsewhere the store just succeeds)."""
    counted = _counting(monkeypatch)
    assert _store_levels(dds_cache, mock_tile, range(3, mock_tile.dds.mipMapCount))
    dds_path, _ = dds_cache._paths_for(
        mock_tile.row, mock_tile.col, mock_tile.maptype,
        mock_tile.tilename_zoom, mock_tile.max_zoom)
    reader = open(dds_path, "rb")
    closer = threading.Timer(0.3, reader.close)
    closer.start()
    try:
        data = _pattern_dds(mock_tile)
        assert _whole_store(dds_cache, cache_dir, mock_tile, data, kind)
    finally:
        closer.join()

    meta, raw = _entry(dds_cache, mock_tile)
    assert raw == data
    assert 0 in meta["populated_mipmaps"]
    assert _temp_files(cache_dir) == []
    if os.name == "nt":
        assert counted["dds_cache_replace_retried"] == 1


@pytest.mark.parametrize("kind", ["store", "store_from_file"])
def test_whole_store_gives_up_and_leaves_the_older_texture(
    dds_cache, cache_dir, mock_tile, monkeypatch, kind
):
    from autoortho.aopipeline import dynamic_dds_cache as ddc
    counted = _counting(monkeypatch)
    levels = range(3, mock_tile.dds.mipMapCount)
    assert _store_levels(dds_cache, mock_tile, levels)
    before = _entry(dds_cache, mock_tile)
    monkeypatch.setattr(ddc, "REPLACE_WAIT_S", 0.12)
    attempts = _refuse_replace(monkeypatch, ".dds", times=10 ** 6)

    assert not _whole_store(
        dds_cache, cache_dir, mock_tile, _pattern_dds(mock_tile), kind)

    assert len(attempts) >= 2
    assert counted["dds_cache_replace_refused"] == 1
    assert _entry(dds_cache, mock_tile) == before
    assert _temp_files(cache_dir) == []


def test_waiting_store_leaves_the_texture_lock_free(dds_cache, mock_tile, monkeypatch):
    """Rows and levels of the same texture are stored while a whole store
    waits for the older file."""
    from autoortho.aopipeline import dynamic_dds_cache as ddc
    monkeypatch.setattr(ddc, "REPLACE_WAIT_S", 30.0)
    _, ddm_path = dds_cache._paths_for(
        mock_tile.row, mock_tile.col, mock_tile.maptype,
        mock_tile.tilename_zoom, mock_tile.max_zoom)
    waiting, go_on = threading.Event(), threading.Event()
    real_sleep = time.sleep

    def sleep(seconds):
        if seconds == ddc.REPLACE_RETRY_S:
            waiting.set()
            assert go_on.wait(10)
        else:
            real_sleep(seconds)

    _refuse_replace(monkeypatch, ".dds", times=1)
    monkeypatch.setattr(ddc.time, "sleep", sleep)
    result = []
    store = threading.Thread(target=lambda: result.append(dds_cache.store(
        mock_tile.id, mock_tile.max_zoom, _pattern_dds(mock_tile), mock_tile)))
    store.start()
    try:
        assert waiting.wait(10)
        entered = threading.Event()

        def take_lock():
            with dds_cache._tile_file_lock(ddm_path):
                entered.set()

        other = threading.Thread(target=take_lock, daemon=True)
        other.start()
        assert entered.wait(5)
    finally:
        go_on.set()
        store.join()
    assert result == [True]


def test_metadata_is_written_when_a_reader_closes_it(dds_cache, mock_tile, monkeypatch):
    attempts = _refuse_replace(monkeypatch, ".ddm", times=2)
    assert dds_cache.store(
        mock_tile.id, mock_tile.max_zoom, _pattern_dds(mock_tile), mock_tile)
    assert len(attempts) == 3
    meta, _raw = _entry(dds_cache, mock_tile)
    assert 0 in meta["populated_mipmaps"]


def test_dds_scan_only_evicts_orphans_in_the_texture_layout(tmp_path):
    from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache

    def _write(path, size, mtime):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(b"x" * size)
        os.utime(path, (mtime, mtime))
        return path

    from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
    root = tmp_path / "dds_cache"
    folder = root / "+20+040/+24+049/BI"
    foreign = [root / "essay.dds", root / "Camera/1_2_z16.dds",
               folder / "private.ddm", folder / "private.dds",
               folder / "private.ddm.rows", folder.parent / "unknown/1_2_z16.dds"]
    for path in foreign:
        _write(str(path), 20, mtime=1000)
    orphan = _write(str(folder / "1_2_z16.dds"), 10, mtime=1000)
    cache = DynamicDDSCache(cache_dir=str(tmp_path), max_size_mb=10, enabled=True)
    try:
        before = DiskBudgetManager(str(tmp_path), 10).scan_disk_usage()
        assert cache.scan_existing() == 0
        assert not os.path.exists(orphan)
        assert all(path.is_file() for path in foreign)
        assert before.dds_bytes == 10
    finally:
        cache.close()
