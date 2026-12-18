"""Unit tests for download_ledger.py: refetch bits and use classes at settle."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import download_ledger as dl  # noqa: E402


# A ZL16 texture (4096 px: level 0 at ZL16) and an 8192 px one (level 0 at ZL17).
KEY = (22880, 34320, 16)


def _ledger(**kwargs):
    return dl.DownloadLedger(**kwargs)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def test_key_from_tile_id_parses_row_col_and_file_zoom():
    assert dl.key_from_tile_id("22880_34320_BI_16") == KEY
    assert dl.key_from_tile_id("1_2_GO2_17") == (1, 2, 17)
    assert dl.key_from_tile_id("tile-1") is None
    assert dl.key_from_tile_id(None) is None
    assert dl.key_from_tile_id("a_b_BI_c") is None


def test_top_zoom_from_width():
    assert dl.top_zoom_from_width(16, 4096) == 16
    assert dl.top_zoom_from_width(16, 8192) == 17
    assert dl.top_zoom_from_width(16, 2048) == 15
    assert dl.top_zoom_from_width(18, 1024) == 16


def test_url_host():
    assert dl.url_host(
        "https://t.ssl.ak.tiles.virtualearth.net/tiles/a120.jpeg?g=15312"
    ) == "t.ssl.ak.tiles.virtualearth.net"
    assert dl.url_host("http://mts1.google.com/vt/lyrs=s&x=1") == "mts1.google.com"
    assert dl.url_host("https://user@Host.Example:8443/x") == "host.example"
    assert dl.url_host(None) == "unknown"
    assert dl.url_host("") == "unknown"


@pytest.mark.parametrize(
    "ms, label",
    [(0, "le100"), (100, "le100"), (101, "le250"), (999, "le1000"),
     (12000, "le16000"), (32000, "le32000"), (39400, "gt32000")],
)
def test_latency_bucket(ms, label):
    assert dl.latency_bucket(ms) == label


def test_grid_index_at_and_above_the_file_zoom():
    trow, tcol, _ = KEY
    assert dl.grid_index(KEY, 16, tcol, trow) == (0, 16)
    assert dl.grid_index(KEY, 16, tcol + 15, trow + 15) == (255, 16)
    assert dl.grid_index(KEY, 16, tcol + 16, trow) is None
    # One zoom finer: 32 x 32 images from (col << 1, row << 1).
    assert dl.grid_index(KEY, 17, (tcol << 1) + 31, (trow << 1) + 1) == (63, 32)
    assert dl.grid_index(KEY, 17, (tcol << 1) - 1, trow << 1) is None


def test_grid_index_below_the_file_zoom():
    trow, tcol, _ = KEY
    # ZL14: 4 x 4 images; ZL12: one image; ZL10: still one (16 >> 6 is 0).
    assert dl.grid_index(KEY, 14, (tcol >> 2) + 3, (trow >> 2) + 3) == (15, 4)
    assert dl.grid_index(KEY, 12, tcol >> 4, trow >> 4) == (0, 1)
    assert dl.grid_index(KEY, 12, (tcol >> 4) + 1, trow >> 4) is None
    assert dl.grid_index(KEY, 10, tcol >> 6, trow >> 6) == (0, 1)


def test_grid_index_refuses_zooms_far_above_the_file_zoom():
    trow, tcol, _ = KEY
    assert dl.grid_index(KEY, 16 + dl.MAX_ZOOM_ABOVE_FILE + 1, tcol << 6, trow << 6) is None


@pytest.mark.parametrize(
    "top_zoom, zoom, wanted, expected",
    [
        (None, 16, 0b1, "no_level"),
        (17, 12, 0b10000, "below_base"),     # level 5, X-Plane read level 4 only
        (17, 12, 0b100000, "wanted"),        # level 5 read: not below_base
        (16, 14, 0, "unread"),
        (16, 14, 0b100, "wanted"),
        (16, 14, 0b10, "skipped"),           # level 2, finest read level 1
        (16, 16, 0b100, "too_fine"),         # level 0, finest read level 2
        (16, 17, 0b1, "too_fine"),           # finer than level 0 (top zoom moved)
    ],
)
def test_classify(top_zoom, zoom, wanted, expected):
    assert dl.classify(top_zoom, zoom, wanted) == expected


# ---------------------------------------------------------------------------
# note_downloaded: refetch detection
# ---------------------------------------------------------------------------

def test_second_download_of_an_image_is_a_refetch():
    ledger = _ledger()
    trow, tcol, _ = KEY
    assert ledger.note_downloaded(KEY, 16, 16, tcol, trow, 100, "live", 0.0) is False
    assert ledger.note_downloaded(KEY, 16, 16, tcol + 1, trow, 100, "live", 1.0) is False
    assert ledger.note_downloaded(KEY, 16, 16, tcol, trow, 100, "velocity", 2.0) is True
    # The same position at another zoom is another image.
    assert ledger.note_downloaded(KEY, 16, 15, tcol >> 1, trow >> 1, 50, "live", 3.0) is False
    assert ledger.pending_chunks() == 4


def test_image_outside_the_texture_is_not_counted():
    ledger = _ledger()
    trow, tcol, _ = KEY
    assert ledger.note_downloaded(KEY, 16, 16, tcol + 16, trow, 100, "live", 0.0) is None
    assert ledger.pending_chunks() == 0
    assert KEY not in ledger


def test_refetch_is_still_seen_after_a_settle():
    ledger = _ledger(idle_s=10.0)
    trow, tcol, _ = KEY
    ledger.note_downloaded(KEY, 16, 16, tcol, trow, 100, "live", 0.0)
    out = ledger.settle(100.0)
    assert out["dl_class_chunks:unread"] == 1
    assert ledger.pending_chunks() == 0
    assert ledger.note_downloaded(KEY, 16, 16, tcol, trow, 100, "live", 200.0) is True


# ---------------------------------------------------------------------------
# settle: classes
# ---------------------------------------------------------------------------

def test_settle_classifies_each_zoom_by_the_levels_read():
    ledger = _ledger(idle_s=60.0)
    trow, tcol, _ = KEY
    # An 8192 px texture: level 0 at ZL17.
    ledger.note_downloaded(KEY, 17, 17, tcol << 1, trow << 1, 1000, "live", 0.0)   # level 0
    ledger.note_downloaded(KEY, 17, 16, tcol, trow, 500, "velocity", 0.0)            # level 1
    ledger.note_downloaded(KEY, 17, 15, tcol >> 1, trow >> 1, 300, "velocity", 0.0)  # level 2
    ledger.note_downloaded(KEY, 17, 15, (tcol >> 1) + 1, trow >> 1, 300, "ter", 0.0)
    ledger.note_downloaded(KEY, 17, 12, tcol >> 4, trow >> 4, 50, "ter", 0.0)        # level 5
    ledger.note_wanted(KEY, 1, 17, 0.0)

    out = ledger.settle(100.0)

    assert out == {
        "dl_class_chunks:too_fine": 1,
        "dl_class_bytes:too_fine": 1000,
        "dl_class_chunks:too_fine:live": 1,
        "dl_class_chunks:wanted": 1,
        "dl_class_bytes:wanted": 500,
        "dl_class_chunks:wanted:velocity": 1,
        "dl_class_chunks:skipped": 2,
        "dl_class_bytes:skipped": 600,
        "dl_class_chunks:skipped:velocity": 1,
        "dl_class_chunks:skipped:ter": 1,
        "dl_class_chunks:below_base": 1,
        "dl_class_bytes:below_base": 50,
        "dl_class_chunks:below_base:ter": 1,
    }
    assert ledger.pending_chunks() == 0
    # Nothing is counted twice.
    assert ledger.settle(1000.0) == {}


def test_settle_waits_until_the_texture_is_idle():
    ledger = _ledger(idle_s=600.0)
    trow, tcol, _ = KEY
    ledger.note_downloaded(KEY, 16, 16, tcol, trow, 100, "live", 0.0)
    assert ledger.settle(599.0) == {}
    # A read keeps the texture busy.
    ledger.note_wanted(KEY, 0, 16, 500.0)
    assert ledger.settle(1000.0) == {}
    out = ledger.settle(1100.0)
    assert out["dl_class_chunks:wanted"] == 1
    assert out["dl_class_chunks:wanted:live"] == 1


def test_final_settle_counts_every_texture():
    ledger = _ledger(idle_s=600.0)
    trow, tcol, _ = KEY
    ledger.note_downloaded(KEY, 16, 16, tcol, trow, 100, "live", 0.0)
    assert ledger.settle(1.0) == {}
    out = ledger.settle(1.0, final=True)
    assert out["dl_class_chunks:unread"] == 1
    assert ledger.pending_chunks() == 0


def test_settle_stops_at_the_first_busy_texture_but_counts_the_older_ones():
    ledger = _ledger(idle_s=100.0)
    other = (KEY[0] + 16, KEY[1], 16)
    ledger.note_downloaded(KEY, 16, 16, KEY[1], KEY[0], 100, "live", 0.0)
    ledger.note_downloaded(other, 16, 16, other[1], other[0], 100, "live", 50.0)
    out = ledger.settle(120.0)
    assert out["dl_class_chunks:unread"] == 1
    assert ledger.pending_chunks() == 1


def test_reads_before_the_first_download_are_kept():
    ledger = _ledger(idle_s=10.0)
    trow, tcol, _ = KEY
    ledger.note_wanted(KEY, 2, 16, 0.0)
    ledger.note_downloaded(KEY, None, 14, tcol >> 2, trow >> 2, 100, "live", 1.0)
    out = ledger.settle(100.0)
    # The top zoom came with the read.
    assert out["dl_class_chunks:wanted"] == 1


def test_unknown_top_zoom_is_no_level():
    ledger = _ledger(idle_s=10.0)
    trow, tcol, _ = KEY
    ledger.note_downloaded(KEY, None, 16, tcol, trow, 100, "live", 0.0)
    out = ledger.settle(100.0)
    assert out["dl_class_chunks:no_level"] == 1


def test_evicted_texture_is_counted_by_the_next_settle():
    ledger = _ledger(max_keys=2, idle_s=1000.0)
    keys = [(KEY[0] + 16 * i, KEY[1], 16) for i in range(3)]
    for i, key in enumerate(keys):
        ledger.note_downloaded(key, 16, 16, key[1], key[0], 100, "live", float(i))
    assert len(ledger) == 2
    assert keys[0] not in ledger
    out = ledger.settle(3.0)
    assert out == {
        "dl_class_chunks:unread": 1,
        "dl_class_bytes:unread": 100,
        "dl_class_chunks:unread:live": 1,
        "dl_ledger_evicted_keys": 1,
    }
    assert ledger.pending_chunks() == 2


def test_read_only_textures_are_bounded():
    ledger = _ledger(max_read_keys=2)
    for i in range(5):
        ledger.note_wanted((i, 0, 16), 0, 16, float(i))
    assert len(ledger._reads) == 2
    assert len(ledger) == 0


def test_out_of_range_levels_are_ignored():
    ledger = _ledger()
    ledger.note_wanted(KEY, -1, 16, 0.0)
    ledger.note_wanted(KEY, 40, 16, 0.0)
    assert len(ledger._reads) == 0


def test_clear_forgets_everything():
    ledger = _ledger()
    ledger.note_downloaded(KEY, 16, 16, KEY[1], KEY[0], 100, "live", 0.0)
    ledger.note_wanted((1, 2, 16), 0, 16, 0.0)
    ledger.clear()
    assert len(ledger) == 0
    assert ledger.pending_chunks() == 0
    assert ledger.settle(1e9, final=True) == {}


def test_counter_buffer_hands_out_at_most_every_period():
    buf = dl.CounterBuffer(every_s=5.0)
    assert buf.add({"a": 1}, 100.0) == {"a": 1}       # the first at once
    assert buf.add({"a": 2, "b": 3}, 101.0) is None
    assert buf.add({"a": 1}, 104.9) is None
    assert buf.add({"b": 1}, 105.0) == {"a": 3, "b": 4}
    assert buf.add({"a": 1}, 106.0) is None
    assert buf.drain(107.0) == {"a": 1}
    assert buf.drain() == {}
    # The drain restarted the period.
    assert buf.add({"a": 1}, 111.0) is None
    assert buf.add({"a": 1}, 112.0) == {"a": 2}


def test_switch_reads_the_environment(monkeypatch):
    monkeypatch.setenv("AO_DOWNLOAD_LEDGER", "0")
    assert dl._env_flag("AO_DOWNLOAD_LEDGER", True) is False
    monkeypatch.setenv("AO_DOWNLOAD_LEDGER", "1")
    assert dl._env_flag("AO_DOWNLOAD_LEDGER", True) is True
    monkeypatch.delenv("AO_DOWNLOAD_LEDGER")
    assert dl._env_flag("AO_DOWNLOAD_LEDGER", True) is True


# ---------------------------------------------------------------------------
# the base level of each texture, tail reads (gap plan, item 7)
# ---------------------------------------------------------------------------

def _tail(level):
    return 1 << (dl.TAIL_SHIFT + level)


def test_finer_keys_are_the_four_images_one_zoom_finer():
    assert dl.finer_keys(3, 5) == ((6, 10), (7, 10), (6, 11), (7, 11))


def test_levels_read_are_the_placed_reads_else_the_tail_reads():
    assert dl.levels_read(0) == 0
    assert dl.levels_read(1 << 2) == 1 << 2
    assert dl.levels_read(_tail(4)) == 1 << 4
    assert dl.levels_read((1 << 1) | _tail(4)) == 1 << 1


@pytest.mark.parametrize(
    "level, wanted, base, expected",
    [
        (4, 1 << 5, 4, "wanted"),      # the base: a coarser level read is halved from it
        (3, 1 << 4, 3, "wanted"),
        (3, (1 << 4) | (1 << 5), 3, "wanted"),
        (3, 1 << 2, 3, "skipped"),     # a finer level read
        (2, 1 << 3, 3, "too_fine"),    # not the base: as before
        (4, 1 << 3, 3, "below_base"),  # ZL12 of a 4096 px texture with base 3
        (4, 1 << 4, 3, "wanted"),      # ... unless that level was read
    ],
)
def test_classify_the_base_level_by_the_coarser_reads(level, wanted, base, expected):
    assert dl.classify(16, 16 - level, wanted, base) == expected


def _four_zl13(ledger, key, base_level=None):
    trow, tcol, _ = key
    for dc in (0, 1):
        for dr in (0, 1):
            ledger.note_downloaded(
                key, 16, 13, (tcol >> 3) + dc, (trow >> 3) + dr, 100, "ter", 0.0,
                base_level=base_level,
            )


def test_a_tail_read_counts_when_no_level_read_was_placed():
    """A 4096 px texture read only at the file's end: its base images were
    ``unread``, they are ``wanted`` (the tail stands for level 4, halved from
    the base level 3)."""
    ledger = _ledger(idle_s=60.0)
    _four_zl13(ledger, KEY, base_level=3)
    ledger.note_wanted(KEY, 4, 16, 0.0, tail=True)
    out = ledger.settle(100.0)
    assert out["dl_class_chunks:wanted"] == 4
    assert "dl_class_chunks:unread" not in out

    other = (KEY[0] + 16, KEY[1], KEY[2])
    _four_zl13(ledger, other, base_level=3)
    out = ledger.settle(200.0)
    assert out["dl_class_chunks:unread"] == 4


def test_a_placed_read_outranks_the_tail():
    ledger = _ledger(idle_s=60.0)
    _four_zl13(ledger, KEY, base_level=3)
    ledger.note_wanted(KEY, 4, 16, 0.0, tail=True)
    ledger.note_wanted(KEY, 2, 16, 0.0)  # X-Plane read level 2 itself
    out = ledger.settle(100.0)
    assert out["dl_class_chunks:skipped"] == 4
    assert "dl_class_chunks:wanted" not in out


def test_a_tail_read_before_the_download_is_kept():
    ledger = _ledger(idle_s=60.0)
    ledger.note_wanted(KEY, 4, 16, 0.0, tail=True)
    _four_zl13(ledger, KEY, base_level=3)
    assert ledger.settle(100.0)["dl_class_chunks:wanted"] == 4


def test_the_textures_own_base_level_decides_below_base():
    trow, tcol, _ = KEY
    for base_level, expected in ((3, "below_base"), (None, "skipped")):
        ledger = _ledger(idle_s=60.0)
        # The ZL12 image of a 4096 px texture (level 4); X-Plane read level 3.
        ledger.note_downloaded(KEY, 16, 12, tcol >> 4, trow >> 4, 50, "ter", 0.0,
                               base_level=base_level)
        ledger.note_wanted(KEY, 3, 16, 0.0)
        assert ledger.settle(100.0) == {
            f"dl_class_chunks:{expected}": 1,
            f"dl_class_bytes:{expected}": 50,
            f"dl_class_chunks:{expected}:ter": 1,
        }


def test_unused_bytes_split_by_actual_level_and_source(monkeypatch):
    monkeypatch.setenv("AO_DL_LEVEL_STATS", "1")
    ledger = dl.DownloadLedger(idle_s=1)
    row, col, _ = KEY
    ledger.note_downloaded(KEY, 17, 16, col, row, 123, "paging", 0)
    ledger.note_downloaded(KEY, 17, 16, col + 1, row, 345, "start", 0)
    ledger.note_downloaded(KEY, 17, 16, col + 2, row, 222, "start", 0)
    ledger.note_downloaded(KEY, 17, 15, col >> 1, row >> 1, 50, "paging", 0)
    ledger.note_wanted(KEY, 2, 17, 0)
    out = ledger.settle(1)
    assert {k: v for k, v in out.items() if k.startswith("dl_unused_bytes:")} == {
        "dl_unused_bytes:too_fine:paging:l1": 123,
        "dl_unused_bytes:too_fine:start:l1": 567,
    }
    assert out["dl_class_bytes:too_fine"] == 690
    assert out["dl_class_chunks:too_fine:start"] == 2
    assert ledger.settle(2, final=True) == {}
