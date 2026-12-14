"""Item 1: only the mipmap X-Plane wants triggers downloads."""

import types

import pytest

from autoortho import dds_manifest, getortho, read_pattern, streaming_options

HEADER = read_pattern.DDS_HEADER_SIZE
CHUNK = 65536


def _layout(size=4096, block=8):
    """Mipmaps of a square BC1 texture, as pydds lays them out."""
    mipmaps, pos, idx = [], HEADER, 0
    while size >= 4:
        length = (size // 4) * (size // 4) * block
        mipmaps.append(
            types.SimpleNamespace(
                idx=idx, startpos=pos, endpos=pos + length, length=length
            )
        )
        pos += length
        size //= 2
        idx += 1
    return mipmaps


def _aligned_read_for(mipmaps, level):
    """The 64 KB-aligned read X-Plane issues for ``level``."""
    start = mipmaps[level].startpos // CHUNK * CHUNK
    return start, CHUNK


def test_header_chunk_wants_nothing():
    mm = _layout()
    header, wanted, first_needed = read_pattern.classify(
        mm, read_pattern.ReadCursor(), 0, CHUNK
    )
    assert header is True
    assert wanted is None
    assert first_needed == 1  # mipmap 0 bytes are incidental


def test_reading_on_from_header_chunk_wants_level_zero():
    mm = _layout()
    cursor = read_pattern.ReadCursor()
    read_pattern.classify(mm, cursor, 0, CHUNK)
    header, wanted, first_needed = read_pattern.classify(mm, cursor, CHUNK, CHUNK)
    assert not header
    assert wanted == 0
    assert first_needed == 0


def test_read_for_coarser_level_skips_tail_of_finer_one():
    mm = _layout()
    cursor = read_pattern.ReadCursor()
    read_pattern.classify(mm, cursor, 0, CHUNK)
    offset, length = _aligned_read_for(mm, 2)
    assert mm[1].startpos < offset < mm[1].endpos  # starts in mipmap 1's tail
    header, wanted, first_needed = read_pattern.classify(mm, cursor, offset, length)
    assert not header
    assert wanted == 2
    assert first_needed == 2


def _last_pages_read(mipmaps):
    """The read of the file's last 16 pages that Windows does first."""
    size = mipmaps[-1].endpos
    offset = (size - 1) // 4096 * 4096 - 15 * 4096
    return offset, size - offset


@pytest.mark.parametrize("size", [4096, 8192])
@pytest.mark.parametrize("wanted_level", [0, 1, 2])
def test_read_of_the_last_pages_needs_the_level_it_starts_in(size, wanted_level):
    # Recorded 2026-12-08: X-Plane reads the first chunk of the level it wants,
    # then the last pages, then everything between. The last pages start
    # inside a level, and nothing reads those bytes again.
    mm = _layout(size)
    cursor = read_pattern.ReadCursor()
    read_pattern.classify(mm, cursor, 0, CHUNK)
    read_pattern.classify(mm, cursor, *_aligned_read_for(mm, wanted_level))
    offset, length = _last_pages_read(mm)
    level = read_pattern.mip_at(mm, offset)
    assert mm[level].startpos < offset < mm[level].endpos < offset + length
    header, wanted, first_needed = read_pattern.classify(mm, cursor, offset, length)
    assert (header, wanted, first_needed) == (False, None, level)
    # It builds that level, so it passes admission like any other such read.
    assert read_pattern.needs_build_slot(mm, offset, length, level + 1)


def test_continuation_of_level_zero_into_level_one_is_needed():
    mm = _layout(256)  # mipmap 0 is 32 KB: one read covers it and mipmap 1
    cursor = read_pattern.ReadCursor()
    read_pattern.classify(mm, cursor, 0, 1024)
    # Next piece starts where the last read ended: not a tail read.
    _header, _wanted, first_needed = read_pattern.classify(mm, cursor, 1024, CHUNK)
    assert first_needed == 0


def test_macfuse_split_header_chunk_stays_incidental():
    # macFUSE splits X-Plane's 64 KB reads into 32 KB pieces.
    mm = _layout()
    cursor = read_pattern.ReadCursor()
    half = CHUNK // 2
    assert read_pattern.classify(mm, cursor, 0, half)[2] == 1
    header, wanted, first_needed = read_pattern.classify(mm, cursor, half, half)
    assert header and wanted is None and first_needed == 1
    # Reading on past X-Plane's first chunk is a real request for level 0.
    header, wanted, first_needed = read_pattern.classify(mm, cursor, CHUNK, half)
    assert not header and wanted == 0 and first_needed == 0


def test_read_starting_exactly_at_a_level_wants_it():
    mm = _layout()
    _h, wanted, first_needed = read_pattern.classify(
        mm, read_pattern.ReadCursor(), mm[3].startpos, 4096
    )
    assert wanted == 3 and first_needed == 3


def test_read_inside_one_level_is_still_needed():
    # FUSE may split or read ahead: stay conservative and build it.
    mm = _layout()
    _h, _wanted, first_needed = read_pattern.classify(
        mm, read_pattern.ReadCursor(), mm[0].startpos + 3 * CHUNK, CHUNK
    )
    assert first_needed == 0


def test_whole_mipmap_zero_read_is_not_header_chunk():
    mm = _layout(256)
    header, wanted, _ = read_pattern.classify(
        mm, read_pattern.ReadCursor(), 0, mm[0].endpos
    )
    assert not header and wanted == 0


# ---------------------------------------------------------------- the tile


@pytest.fixture
def tile(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    t = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    calls = types.SimpleNamespace(bytes=[], mipmaps=[])

    def fake_get_bytes(offset, length, time_budget=None):
        calls.bytes.append((t.find_mipmap_pos(offset), offset, length))
        return True

    def fake_get_mipmap(mipmap=0, time_budget=None):
        calls.mipmaps.append(mipmap)
        return True

    monkeypatch.setattr(t, "get_bytes", fake_get_bytes)
    monkeypatch.setattr(t, "get_mipmap", fake_get_mipmap)
    t.calls = calls
    yield t
    t.close()


def _flag(monkeypatch, name, value):
    original = streaming_options.flag
    monkeypatch.setattr(
        streaming_options,
        "flag",
        lambda n: value if n == name else original(n),
    )


def test_header_chunk_downloads_no_level_zero_rows(tile):
    data = tile._read_dds_bytes_budgeted(0, CHUNK, getortho.TimeBudget(5))
    assert len(data) == CHUNK
    assert not any(level == 0 for level, _o, _l in tile.calls.bytes)
    # The base level only: level 3 of this 4096 px texture, its load level
    # (four ZL13 images); coarser levels are halved from it.
    assert tile.calls.mipmaps == [tile.base_mipmap] == [3]


def test_header_chunk_does_not_seal_level_zero(tile):
    tile._read_dds_bytes_budgeted(0, CHUNK, getortho.TimeBudget(5))
    assert tile._mm0_rows._states[0] not in dds_manifest._SERVED_STATES
    # Reading on into mipmap 0 now asks for its rows.
    tile._read_dds_bytes_budgeted(CHUNK, CHUNK, getortho.TimeBudget(5))
    assert any(level == 0 for level, _o, _l in tile.calls.bytes)


def test_tail_of_finer_level_is_not_built(tile):
    mm = tile.dds.mipmap_list
    tile._read_dds_bytes_budgeted(0, CHUNK, getortho.TimeBudget(5))
    offset, length = _aligned_read_for(mm, 2)
    tile._read_dds_bytes_budgeted(offset, length, getortho.TimeBudget(5))
    built = {level for level, _o, _l in tile.calls.bytes}
    assert 1 not in built


def test_last_pages_of_the_file_build_the_level_they_start_in(tile):
    mm = tile.dds.mipmap_list
    tile._read_dds_bytes_budgeted(*_aligned_read_for(mm, 1), getortho.TimeBudget(5))
    tile.calls.bytes.clear()
    offset, length = _last_pages_read(mm)
    tile._read_dds_bytes_budgeted(offset, length, getortho.TimeBudget(5))
    assert tile.find_mipmap_pos(offset) in {level for level, _o, _l in tile.calls.bytes}


def _record_budgets(tile, monkeypatch):
    budgets = []

    def get_bytes(offset, length, time_budget=None):
        budgets.append((tile.find_mipmap_pos(offset), time_budget.max_seconds))
        return True

    def get_mipmap(mipmap=0, time_budget=None):
        budgets.append((mipmap, time_budget.max_seconds))
        return True

    monkeypatch.setattr(tile, "get_bytes", get_bytes)
    monkeypatch.setattr(tile, "get_mipmap", get_mipmap)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: True)
    return budgets


def test_unplaced_read_does_not_inherit_the_base_levels_short_wait(tile, monkeypatch):
    # An earlier read of this tile wanted the base level (a far texture).
    # A later read inside mipmap 1 that the classifier cannot place (it is
    # not the start of the level and does not continue the last read) used
    # to wait by that far band: mipmap 1 was built on 0.5 s, filled with
    # coarser imagery and marked done, so X-Plane got a stand-in.
    budgets = _record_budgets(tile, monkeypatch)
    tile._last_wanted_mip = tile.max_mipmap
    mm1 = tile.dds.mipmap_list[1]
    offset = mm1.startpos + 3 * CHUNK
    assert offset + CHUNK <= mm1.endpos
    tile._read_dds_bytes_budgeted(offset, CHUNK, getortho.TimeBudget(600))
    level_one = [seconds for level, seconds in budgets if level == 1]
    assert level_one, budgets
    far_wait = getortho.wait_bands.wait_seconds(getortho.wait_bands.FAR, True)
    assert all(seconds > far_wait for seconds in level_one), budgets
    assert tile._read_band == getortho.wait_bands.NEAR


def test_unplaced_read_keeps_a_finer_inherited_level(tile, monkeypatch):
    # The correction only ever makes a read nearer.
    budgets = _record_budgets(tile, monkeypatch)
    tile._last_wanted_mip = 0
    mm2 = tile.dds.mipmap_list[2]
    offset = mm2.startpos + CHUNK
    tile._read_dds_bytes_budgeted(offset, CHUNK, getortho.TimeBudget(600))
    assert tile._read_band == getortho.wait_bands.NEAR


def test_read_statistics_use_the_reads_own_band(tile, monkeypatch):
    # A concurrent far read of the same tile moves the tile's latest band
    # while this near read waits: its statistics still count it as near.
    _record_budgets(tile, monkeypatch)
    bumps = []
    monkeypatch.setattr(getortho, "bump", lambda key, n=1: bumps.append(key))

    def concurrent_far_read(*_args, **_kwargs):
        tile._read_band = getortho.wait_bands.FAR
        return True

    monkeypatch.setattr(tile, "get_bytes", concurrent_far_read)
    monkeypatch.setattr(tile, "get_mipmap", concurrent_far_read)
    late = []
    monkeypatch.setattr(
        tile,
        "_note_late",
        lambda wanted, started, band=None, starting=None: late.append(band),
    )
    mm1 = tile.dds.mipmap_list[1]
    tile._read_dds_bytes_budgeted(mm1.startpos, CHUNK, getortho.TimeBudget(600))
    assert "near_reads_standin" in bumps
    assert late == [getortho.wait_bands.NEAR]


def _near_mm0_read(tile, monkeypatch, exact_rows):
    _record_budgets(tile, monkeypatch)
    bumps = []
    monkeypatch.setattr(
        getortho, "bump_many", lambda counters: bumps.extend(counters)
    )
    monkeypatch.setattr(getortho, "bump", lambda key, n=1: bumps.append(key))
    monkeypatch.setattr(tile, "_note_near_miss", lambda *a, **k: None)
    monkeypatch.setattr(tile, "_note_late", lambda *a, **k: None)
    source = (
        getortho.pydds.MipmapProvenance.EXACT_TARGET
        if exact_rows
        else getortho.pydds.MipmapProvenance.LOWER_ZL_CACHE
    )
    tile._mm0_provenance.set_row(0, [source] * tile.chunks_per_row)
    # Row 0 is built: reading it seals nothing (an unbuilt row would be
    # sealed as missing, replacing this provenance).
    monkeypatch.setattr(
        tile, "_read_with_mm0_sealing", lambda offset, length: bytes(length)
    )
    tile._read_dds_bytes_budgeted(0, CHUNK, getortho.TimeBudget(5))  # header
    tile._read_dds_bytes_budgeted(CHUNK, CHUNK, getortho.TimeBudget(600))
    return bumps


def test_streamed_mipmap_zero_read_of_exact_rows_counts_real(tile, monkeypatch):
    # Mipmap 0 streams row by row: a read whose rows are all exact imagery
    # is real even though later rows are not built yet.
    bumps = _near_mm0_read(tile, monkeypatch, exact_rows=True)
    assert "near_reads_real" in bumps and "near_reads_standin" not in bumps


def test_mipmap_zero_read_of_coarser_rows_stays_a_standin(tile, monkeypatch):
    bumps = _near_mm0_read(tile, monkeypatch, exact_rows=False)
    assert "near_reads_standin" in bumps and "near_reads_real" not in bumps


def test_classifier_off_restores_old_behavior(tile, monkeypatch):
    _flag(monkeypatch, "read_classifier", False)
    tile._read_dds_bytes_budgeted(0, CHUNK, getortho.TimeBudget(5))
    assert any(level == 0 for level, _o, _l in tile.calls.bytes)
