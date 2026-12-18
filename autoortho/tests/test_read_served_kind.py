"""What each live read was served as, in OrthoStreamXP's unit (OrthoStreamXP
gap plan, IN-3).

Every read but a header chunk is counted ``real``, ``standin`` (stretched
from a coarser zoom or level) or ``flat`` (missing colour), the worst over
the levels it covers: ``read_served_<kind>`` and ``read_served_<kind>_<band>``.
The read trace carries the same as ``served``, with ``built`` (its bytes were
all built when it arrived) and ``band``.
"""

import re
import threading
import types

import pytest

from autoortho import getortho, pydds
from autoortho import autoortho_fuse

CHUNK = 65536
Source = pydds.MipmapProvenance


@pytest.fixture
def tile(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    t = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    yield t
    t.close()


def _build(tile, level):
    mm = tile.dds.mipmap_list[level]
    tile.dds.replace_mipmap_dense(level, b"\x01" * mm.length)
    return mm


def _whole(mm):
    return mm.startpos, mm.endpos


# --------------------------------------------------------------- the kind


def test_a_built_clean_level_is_real(tile):
    mm = _build(tile, 2)
    assert tile._served_kind(*_whole(mm), 2) == "real"


def test_a_stretched_level_is_a_standin(tile):
    mm = _build(tile, 2)
    tile._note_mipmaps_built([2], set(), standin=True)
    assert tile._served_kind(*_whole(mm), 2) == "standin"


def test_a_level_with_missing_colour_is_flat(tile):
    mm = _build(tile, 2)
    tile._note_mipmaps_built([2], {2})
    assert tile._served_kind(*_whole(mm), 2) == "flat"


def test_bytes_not_built_are_a_standin(tile):
    mm = tile.dds.mipmap_list[2]
    assert tile._served_kind(mm.startpos, mm.startpos + 1024, 2) == "standin"


@pytest.mark.parametrize(
    "source, kind",
    [
        (Source.EXACT_TARGET, "real"),
        (Source.LOWER_ZL_CACHE, "standin"),
        (Source.LOWER_MIPMAP_MEMORY, "standin"),
        (Source.CASCADE_NETWORK_FALLBACK, "standin"),
        (Source.MISSING_COLOR, "flat"),
    ],
)
def test_mipmap_zero_by_its_rows_provenance(tile, source, kind):
    tile._mm0_provenance.set_row(0, [source] * tile.chunks_per_row)
    mm0 = tile.dds.mipmap_list[0]
    assert tile._served_kind(mm0.startpos, mm0.startpos + CHUNK, 0) == kind


def test_one_missing_image_in_a_row_makes_the_read_flat(tile):
    row = [Source.EXACT_TARGET] * tile.chunks_per_row
    row[-1] = Source.MISSING_COLOR
    tile._mm0_provenance.set_row(0, row)
    mm0 = tile.dds.mipmap_list[0]
    row_bytes = mm0.length // tile.chunks_per_col
    assert tile._served_kind(mm0.startpos, mm0.startpos + row_bytes, 0) == "flat"


def test_the_worst_level_a_read_covers_decides(tile):
    real = _build(tile, 3)
    stretched = _build(tile, 4)
    tile._note_mipmaps_built([4], set(), standin=True)
    assert tile._served_kind(real.startpos, stretched.endpos, 3) == "standin"


def test_levels_before_first_needed_do_not_count(tile):
    # The tail of a finer level read in passing is not what the read wanted.
    finer = tile.dds.mipmap_list[2]  # not built
    wanted = _build(tile, 3)
    assert tile._served_kind(finer.endpos - 512, wanted.endpos, 3) == "real"


def test_a_read_of_no_level_has_no_kind(tile):
    assert tile._served_kind(0, 128, len(tile.dds.mipmap_list)) is None
    assert tile._served_kind(500, 500, 0) is None


# ------------------------------------------------------- through the read


def _reading(tile, monkeypatch):
    """Reads without builds or waits, counters captured."""
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    monkeypatch.setattr(tile, "get_bytes", lambda *a, **k: True)
    monkeypatch.setattr(tile, "get_mipmap", lambda *a, **k: True)
    monkeypatch.setattr(tile, "_note_late", lambda *a, **k: None)
    monkeypatch.setattr(tile, "_note_near_miss", lambda *a, **k: None)
    bumps = []
    monkeypatch.setattr(getortho, "bump", lambda key, n=1: bumps.append(key))
    monkeypatch.setattr(getortho, "bump_many", lambda counters: None)
    getortho.read_outcome_pop()
    return bumps


def test_a_read_counts_its_kind_and_band(tile, monkeypatch):
    bumps = _reading(tile, monkeypatch)
    mm = _build(tile, 3)
    tile._note_mipmaps_built([3], set(), standin=True)

    tile._read_dds_bytes_budgeted(mm.startpos, 4096, getortho.TimeBudget(5))

    served = [key for key in bumps if key.startswith("read_served_")]
    band = tile._read_band
    assert served == ["read_served_standin", f"read_served_standin_{band}"]
    assert getortho.read_outcome_pop() == ("standin", True, band)
    assert getortho.read_outcome_pop() is None  # taken once


def test_a_header_chunk_is_not_counted_but_traced(tile, monkeypatch):
    bumps = _reading(tile, monkeypatch)
    tile._read_dds_bytes_budgeted(0, CHUNK, getortho.TimeBudget(5))
    assert not any(key.startswith("read_served_") for key in bumps)
    served, _built, band = getortho.read_outcome_pop()
    assert served == "header" and band is None


def test_a_real_read_of_built_bytes(tile, monkeypatch):
    bumps = _reading(tile, monkeypatch)
    mm = _build(tile, 2)
    tile._read_dds_bytes_budgeted(mm.startpos, CHUNK, getortho.TimeBudget(5))
    assert "read_served_real" in bumps
    assert getortho.read_outcome_pop()[:2] == ("real", True)


def test_statistics_never_break_the_read(tile, monkeypatch):
    _reading(tile, monkeypatch)
    mm = _build(tile, 2)

    def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(tile, "_served_kind", broken)
    monkeypatch.setattr(tile, "_note_live_wait", broken)
    monkeypatch.setattr(tile, "_note_mm0_open_time", broken)
    data = tile._read_dds_bytes_budgeted(mm.startpos, CHUNK, getortho.TimeBudget(5))
    assert len(data) == CHUNK
    served, built, _band = getortho.read_outcome_pop()
    assert served is None and built is True


def test_the_outcome_is_per_thread(tile, monkeypatch):
    _reading(tile, monkeypatch)
    mm = _build(tile, 2)
    tile._read_dds_bytes_budgeted(mm.startpos, CHUNK, getortho.TimeBudget(5))
    seen = []
    worker = threading.Thread(target=lambda: seen.append(getortho.read_outcome_pop()))
    worker.start()
    worker.join()
    assert seen == [None]
    assert getortho.read_outcome_pop() is not None


# ------------------------------------------------------- the read trace


DDS_RE = re.compile(r".*/(\d+)[-_](\d+)[-_]((?!ZL)\S*)(\d{2}).dds")
PATH = "/textures/24832_12416_BI16.dds"


def _traced_fuse(answer):
    events = []
    fake = types.SimpleNamespace(
        _read_trace=types.SimpleNamespace(
            event=lambda op, path, **fields: events.append((op, fields))
        ),
        dds_re=DDS_RE,
        _direct={},
        _read=answer,
    )
    return fake, events


def test_the_trace_event_carries_served_built_and_band():
    def live_read(path, length, offset, fh):
        getortho._read_outcome.v = ("standin", False, "near")
        return b"r" * length

    fake, events = _traced_fuse(live_read)
    assert autoortho_fuse.AutoOrtho.read(fake, PATH, 64, 0, 0) == b"r" * 64
    op, fields = events[-1]
    assert op == "read"
    assert fields["served"] == "standin"
    assert fields["built"] == 0
    assert fields["band"] == "near"
    assert getortho.read_outcome_pop() is None


def test_a_read_answered_elsewhere_carries_no_older_outcome():
    getortho._read_outcome.v = ("real", True, "far")  # left by an earlier read
    fake, events = _traced_fuse(lambda path, length, offset, fh: b"f" * length)
    autoortho_fuse.AutoOrtho.read(fake, PATH, 64, 0, 0)
    _op, fields = events[-1]
    assert fields["served"] is None and fields["built"] is None and fields["band"] is None
