"""Cold rows in the native open's ready table (OrthoStreamXP gap plan, opens).

A texture a ``.ter`` names, or one an open in Python found nothing cached for,
gets a row with the size its name and the settings give, before anything is
cached: its opens are answered in C and its first read opens a live tile. The
tests of ``ReadyTable`` need no library; the mounted ones need the native open,
as in test_native_open.py, whose harness they use.
"""
import os
import threading
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoortho import native_open
from autoortho.tests import test_disk_texture_open as disk
from autoortho.tests.test_disk_texture_open import cache  # noqa: F401 (fixture)
from autoortho.tests.test_native_open import (  # noqa: F401 (fixtures)
    COL, PATH, ROW, ZOOM, _LiveTile, _Native, _texture, mounted, native,
)

TER = f"/terrain/{ROW}_{COL}_BI{ZOOM}.ter"


# ------------------------------------------------------------ ReadyTable

class _Recorder(_Native):
    """A native table that keeps the calls, and refuses new paths when full."""

    def __init__(self, cap=None):
        super().__init__()
        self.ops = []
        self.cap = cap

    def ready_put(self, path, size, row_id):
        self.ops.append(("put", path, size, row_id))
        if self.cap is not None and path not in self.rows and len(self.rows) >= self.cap:
            return False
        return super().ready_put(path, size, row_id)

    def ready_drop(self, path):
        self.ops.append(("drop", path))
        return super().ready_drop(path)


def _ready(probe=lambda texture: (500, "direct"), fake=None, **kwargs):
    fake = fake if fake is not None else _Recorder()
    ready = native_open.ReadyTable(fake, probe, cold_rows=kwargs.pop("cold_rows", True), **kwargs)
    ready.use_settings("a")
    return fake, ready


def test_the_switch_is_on_unless_the_environment_says_0():
    assert native_open._cold_rows_from({})
    assert native_open._cold_rows_from({"AO_NATIVE_COLD_ROWS": "1"})
    assert not native_open._cold_rows_from({"AO_NATIVE_COLD_ROWS": "0"})
    assert not native_open._cold_rows_from({"AO_NATIVE_COLD_ROWS": " 0 "})


def test_the_texture_a_ter_names_is_beside_its_terrain_folder():
    assert native_open.texture_of_terrain("/terrain/1_2_BI16.ter", "1_2_BI16") == "/textures/1_2_BI16.dds"
    assert (native_open.texture_of_terrain("/a/terrain/b/terrain/1_2_BI16.ter", "1_2_BI16")
            == "/a/terrain/b/textures/1_2_BI16.dds")
    assert native_open.texture_of_terrain("/elsewhere/1_2_BI16.ter", "1_2_BI16") is None


def test_a_cold_row_is_put_only_under_its_settings_and_never_over_a_served_one():
    fake, ready = _ready()
    assert ready.note_cold(_texture(1), 700, "a")
    assert fake.rows[_texture(1).path][0] == 700 and ready.is_cold(_texture(1).path)
    assert ready.row(fake.rows[_texture(1).path][1]).tier == native_open.COLD_TIER
    assert _texture(1).key in ready._known  # what a store may make ready
    assert not ready.note_cold(_texture(2), 700, "before")
    assert _texture(2).path not in fake.rows
    ready.note_served(_texture(3), 500, "partial", "a")
    assert ready.note_cold(_texture(3), 700, "a")  # it has a row: left as it is
    assert fake.rows[_texture(3).path][0] == 500 and not ready.is_cold(_texture(3).path)
    assert ready.counts() == {"cold_puts": 1, "cold_refused": 1, "cold_upgrades": 0,
                              "cold_downgrades": 0, "cold_evicted": 0}
    assert ready.cold_count() == 1


def test_switched_off_no_cold_row_is_put():
    fake, ready = _ready(cold_rows=False)
    assert not ready.note_cold(_texture(), 700, "a")
    assert not fake.rows and ready.counts()["cold_refused"] == 0


def test_a_row_put_over_another_leaves_no_window_where_native_code_misses():
    fake, ready = _ready()
    ready.note_cold(_texture(), 700, "a")
    cold_id = fake.rows[_texture().path][1]
    ready.note_served(_texture(), 700, "direct", "a")
    served_id = fake.rows[_texture().path][1]
    assert [op[0] for op in fake.ops] == ["put", "put"]  # no drop between
    assert served_id != cold_id and not ready.is_cold(_texture().path)
    # A note may still name the cold row: it is known until two drains.
    assert ready.row(cold_id).tier == native_open.COLD_TIER
    ready.notes_drained()
    ready.notes_drained()
    assert ready.row(cold_id) is None and ready.row(served_id).tier == "direct"


def test_a_row_native_code_refuses_over_another_drops_the_old_one():
    fake, ready = _ready()
    ready.note_cold(_texture(), 700, "a")
    fake.ready_put = lambda path, size, row_id: False
    assert not ready.note_served(_texture(), 700, "direct", "a")
    assert not fake.rows and not ready.has_row(_texture().path)
    assert not ready.is_cold(_texture().path)


def test_a_stored_entry_upgrades_a_cold_row():
    fake, ready = _ready(probe=lambda texture: (700, "partial"))
    ready.note_cold(_texture(), 700, "a")
    ready.entry_stored(_texture().key)
    assert ready.take_stored() == 1
    assert [op[0] for op in fake.ops] == ["put", "put"]
    assert ready.row(fake.rows[_texture().path][1]).tier == "partial"
    assert not ready.is_cold(_texture().path) and ready.counts()["cold_upgrades"] == 1


def test_a_stored_entry_the_cache_cannot_serve_leaves_the_cold_row():
    fake, ready = _ready(probe=lambda texture: None)
    ready.note_cold(_texture(), 700, "a")
    ready.entry_stored(_texture().key)
    assert ready.take_stored() == 0 and ready.is_cold(_texture().path)
    assert ready.counts()["cold_upgrades"] == 0


def test_an_entry_gone_puts_its_row_back_cold_on_the_drain():
    fake, ready = _ready()
    ready.note_served(_texture(), 700, "direct", "a")
    ready.entry_gone(_texture().key)
    assert not fake.rows  # at once, as before
    assert ready.take_gone() == 1
    assert fake.rows[_texture().path][0] == 700 and ready.is_cold(_texture().path)
    assert ready.counts()["cold_downgrades"] == 1 and ready.counts()["cold_puts"] == 1
    # A cold row stays when its entry goes: it promised only its size.
    del fake.ops[:]
    ready.entry_gone(_texture().key)
    assert fake.ops == [] and ready.take_gone() == 0 and ready.is_cold(_texture().path)


def test_an_entry_gone_puts_nothing_back_after_a_settings_change_or_switched_off():
    fake, ready = _ready()
    ready.note_served(_texture(), 700, "direct", "a")
    ready.entry_gone(_texture().key)
    ready.use_settings("b")
    assert ready.take_gone() == 0 and not fake.rows
    fake, ready = _ready(cold_rows=False)
    ready.note_served(_texture(), 700, "direct", "a")
    ready.entry_gone(_texture().key)
    assert ready.take_gone() == 0 and not fake.rows


def test_an_entry_gone_then_stored_again_is_served():
    fake, ready = _ready()
    ready.note_served(_texture(), 700, "direct", "a")
    ready.entry_gone(_texture().key)
    ready.entry_stored(_texture().key)
    assert ready.take_stored() == 1 and ready.take_gone() == 0
    assert ready.row(fake.rows[_texture().path][1]).tier == "direct"


def test_a_settings_change_clears_cold_rows():
    fake, ready = _ready()
    ready.note_cold(_texture(), 700, "a")
    assert ready.use_settings("b")
    assert not fake.rows and ready.cold_count() == 0 and not ready.is_cold(_texture().path)
    assert not ready.note_cold(_texture(), 700, "a")


def test_cold_rows_stay_bounded_oldest_first():
    fake, ready = _ready(rows_max=20)  # cold rows keep the table under 10
    for n in range(30):
        assert ready.note_cold(_texture(n), 500, "a")
    assert ready.cold_count() == len(fake.rows) == 10
    assert set(fake.rows) == {_texture(n).path for n in range(20, 30)}
    assert ready.counts()["cold_puts"] == 30 and ready.counts()["cold_evicted"] == 20


def test_the_real_bound_leaves_room_below_the_native_table():
    _native, ready = _ready()
    assert ready._cold_max == native_open.ROWS_MAX - native_open.COLD_HEADROOM


def test_cold_rows_give_way_to_served_ones():
    fake, ready = _ready(fake=_Recorder(cap=20), rows_max=20)
    for n in range(10):
        ready.note_cold(_texture(n), 500, "a")
    for n in range(100, 105):
        assert ready.note_served(_texture(n), 500, "direct", "a")
    assert ready.cold_count() == 10 and len(fake.rows) == 15  # none dropped yet
    # A new cold row keeps the table under the bound: older cold rows go.
    assert ready.note_cold(_texture(50), 500, "a")
    assert ready.cold_count() == 5 and len(fake.rows) == 10
    assert all(_texture(n).path in fake.rows for n in range(100, 105))
    # Served rows fill the table; at its size each takes a cold row's place.
    for n in range(105, 120):
        assert ready.note_served(_texture(n), 500, "direct", "a"), n
    assert ready.cold_count() == 0 and len(fake.rows) == 20
    assert all(_texture(n).path in fake.rows for n in range(100, 120))
    # With no cold row left, a cold row is refused rather than a served one dropped.
    assert not ready.note_cold(_texture(60), 500, "a")
    assert len(fake.rows) == 20 and ready.counts()["cold_refused"] == 1


def test_a_row_flipped_between_cold_and_served_is_always_found(native):
    """Native code changes the row in place: a lookup meanwhile never misses."""
    native.ready_clear()
    ready = native_open.ReadyTable(native, lambda texture: None, cold_rows=True)
    ready.use_settings("a")
    texture = _texture()
    ready.note_cold(texture, 700, "a")
    missed = []
    done = threading.Event()

    def look():
        while not done.is_set():
            if native.ready_find(texture.path) is None:
                missed.append(True)

    reader = threading.Thread(target=look)
    reader.start()
    try:
        for i in range(5000):
            ready.note_served(texture, 700, "partial" if i % 2 else "direct", "a")
            ready._put(texture, 700, native_open.COLD_TIER)
    finally:
        done.set()
        reader.join()
        native.ready_clear()
    assert not missed


# ------------------------------------------------------------ a whole mount

@pytest.fixture
def bumped(monkeypatch):
    """The counters bumped and the gauges set, by name."""
    from autoortho import autoortho_fuse
    counts, gauges = Counter(), {}
    monkeypatch.setattr(autoortho_fuse.getortho, "bump",
                        lambda name, n=1: counts.update({name: n}))
    monkeypatch.setattr(autoortho_fuse.getortho, "set_stat",
                        lambda name, value: gauges.__setitem__(name, value))
    return SimpleNamespace(counts=counts, gauges=gauges)


def _open_ter(h, ter=TER):
    """X-Plane opens a .ter: Python serves it from the scenery's file."""
    folder = Path(h.ao.root) / "terrain"
    folder.mkdir(exist_ok=True)
    (folder / ter.rsplit("/", 1)[1]).write_bytes(b"A\n800\nTERRAIN\n")
    h.release(h.open(ter), ter)


def _cold(h, ter=TER):
    """A cold row for PATH, put from a .ter open; Python's calls forgotten."""
    h.tick()
    _open_ter(h, ter)
    assert h.native.ready_find(PATH) is None  # until the drain's next tick
    h.tick()
    assert h.native.ready_find(PATH)[0] == len(h.dds)
    del h.python[:], h.asked[:]


def _table(h):
    return h.module._native_opens.table


def test_a_texture_a_ter_names_is_answered_in_c_before_it_is_cached(mounted):
    def body(h):
        h.tick()
        _open_ter(h)
        h.tick()
        assert h.native.ready_find(PATH)[0] == len(h.dds)
        for _ in range(7):
            assert h.stat().st_size == len(h.dds)
            fi = h.open()
            assert h.stat(fi=fi).st_size == len(h.dds)
            h.release(fi)
        assert h.python == ["open", "release"]  # the .ter's
        h.tick()
        assert h.asked == [(ROW, COL, ZOOM)]
        assert h.cacher.opened == 0  # an unread open touches no tile
        assert _table(h).is_cold(PATH) and _table(h).counts()["cold_puts"] == 1

    mounted(body, store=False)


def test_an_overlay_ter_names_the_same_texture(mounted):
    def body(h):
        _cold(h, f"/terrain/{ROW}_{COL}_BI{ZOOM}_sea_overlay.ter")
        _open_ter(h)  # the base .ter as well: one row
        h.tick()
        assert h.native.open_stats()["rows"] == 1
        assert _table(h).counts()["cold_puts"] == 1

    mounted(body, store=False)


def test_a_cold_read_opens_a_live_tile_and_keeps_the_row(mounted, bumped):
    def body(h):
        _cold(h)
        fi = h.open()
        assert h.read(fi, 0, 65536) == h.dds[:65536]
        tail = len(h.dds) - 1000
        assert h.read(fi, tail, 65536) == h.dds[tail:]
        assert "_bind_late" in h.python and "open" not in h.python
        h.release(fi)
        h.tick()
        assert h.cacher.opened == h.cacher.closed == 1
        assert h.native.slot_size(fi.fh) == -1
        assert h.native.ready_find(PATH) is not None and _table(h).is_cold(PATH)
        assert bumped.counts["native_late_live"] == bumped.counts["native_late_live_cold"] == 1
        assert bumped.counts["native_late_size_mismatch"] == 0

    mounted(body, store=False)


def test_a_cold_row_becomes_direct_when_the_cache_stores_the_texture(mounted):
    def body(h):
        _cold(h)
        cold_id = h.native.ready_find(PATH)[1]
        disk._store(h.cache, h.dds)
        h.tick()
        size, row_id = h.native.ready_find(PATH)
        assert size == len(h.dds) and row_id != cold_id
        assert _table(h).row(row_id).tier == "direct" and not _table(h).is_cold(PATH)
        assert _table(h).counts()["cold_upgrades"] == 1
        fi = h.open()
        assert h.read(fi, 0, 65536) == h.dds[:65536]
        assert h.cacher.opened == 0  # served from the cache file
        h.release(fi)
        h.tick()

    mounted(body, store=False)


def test_a_ter_naming_a_cached_texture_puts_a_served_row(mounted, bumped):
    """A warm area: the row says how the open will be served, so the trace
    and the scorecard tell its native reads."""
    def body(h):
        h.tick()
        _open_ter(h)
        h.tick()
        size, row_id = h.native.ready_find(PATH)
        assert size == len(h.dds) and _table(h).row(row_id).tier == "direct"
        assert not _table(h).is_cold(PATH) and _table(h).counts()["cold_puts"] == 0
        assert bumped.counts["native_ter_rows_served"] == 1
        del h.python[:]
        fi = h.open()
        assert h.read(fi, 0, 65536) == h.dds[:65536]
        assert h.python == ["_bind_late"] and h.cacher.opened == 0
        h.release(fi)
        h.tick()

    mounted(body)


def test_an_evicted_entry_leaves_a_cold_row(mounted):
    def body(h):
        h.warm()
        served_id = h.native.ready_find(PATH)[1]
        assert h.cache.evict_lru(1) > 0
        assert h.native.ready_find(PATH) is None  # dropped at once, as before
        h.tick()
        size, row_id = h.native.ready_find(PATH)
        assert size == len(h.dds) and row_id != served_id and _table(h).is_cold(PATH)
        assert _table(h).counts()["cold_downgrades"] == 1
        fi = h.open()
        assert h.read(fi, 0, 4096) == h.dds[:4096]
        assert "open" not in h.python and h.cacher.opened == 1
        h.release(fi)
        h.tick()
        assert h.cacher.closed == 1 and h.native.ready_find(PATH) is not None

    mounted(body)


def test_a_python_open_with_nothing_cached_leaves_a_cold_row(mounted):
    def body(h):
        h.tick()
        fi = h.open()
        assert h.python == ["open"] and h.cacher.opened == 1
        h.release(fi)
        assert h.native.ready_find(PATH)[0] == len(h.dds)
        del h.python[:]
        h.release(h.open())
        assert h.python == [] and h.cacher.opened == h.cacher.closed == 1

    mounted(body, store=False)


def _tile_of_another_size(h):
    h.cacher._to_tile_id = lambda row, col, maptype, zoom: f"{row}_{col}_{maptype}_{zoom}"
    h.cacher.tiles[f"{ROW}_{COL}_BI_{ZOOM}"] = SimpleNamespace(
        refs=0, dds=SimpleNamespace(total_size=len(disk._dds_bytes(2048)))
    )


def test_a_live_tile_of_another_size_gets_no_cold_row(mounted, bumped):
    def body(h):
        _tile_of_another_size(h)
        h.tick()
        _open_ter(h)
        h.tick()
        assert h.native.ready_find(PATH) is None
        assert bumped.counts["native_cold_skipped"] == 1
        h.release(h.open())  # in Python, which makes none either
        assert h.native.ready_find(PATH) is None
        assert bumped.counts["native_cold_skipped"] == 2

    mounted(body, store=False)


def test_a_live_tile_of_another_size_at_the_read_gets_a_placeholder(mounted, bumped):
    def body(h):
        _cold(h)
        told = len(h.dds)
        other = disk._dds_bytes(2048)
        h.cacher.live = _LiveTile(other)
        fi = h.open()
        head = h.read(fi, 0, 65536)
        assert head[:4] == b"DDS " and int.from_bytes(head[16:20], "little") == 4096
        assert head != other[:65536]
        assert len(h.read(fi, told - 100, 65536)) == 100
        assert h.cacher.opened == h.cacher.closed == 1
        assert h.native.ready_find(PATH) is None  # the next open asks Python
        assert bumped.counts["native_late_size_mismatch"] == 1
        assert bumped.counts["native_late_live"] == 0
        h.release(fi)
        h.tick()
        assert h.cacher.closed == 1 and h.native.slot_size(fi.fh) == -1

    mounted(body, store=False)


def test_a_served_row_whose_tile_has_another_size_gets_a_placeholder(mounted, bumped):
    def body(h):
        h.warm()
        h.cache.entry_listener = None  # the served row stays
        h.cache.invalidate(f"{ROW}_{COL}_BI_{ZOOM}", ZOOM)
        h.cacher.live = _LiveTile(disk._dds_bytes(2048))
        fi = h.open()
        assert int.from_bytes(h.read(fi, 0, 128)[16:20], "little") == 4096
        assert h.cacher.opened == h.cacher.closed == 1
        assert bumped.counts["native_late_size_mismatch"] == 1
        h.release(fi)

    mounted(body)


def test_a_zl_ter_makes_no_row(mounted):
    def body(h):
        h.tick()
        _open_ter(h, f"/terrain/{ROW}_{COL}_ZL{ZOOM}.ter")
        h.tick()
        assert h.native.open_stats()["rows"] == 0
        assert _table(h).counts()["cold_puts"] == 0 and not h.ao._cold_pending

    mounted(body, store=False)


def test_a_settings_change_clears_cold_rows_and_dynamic_zoom_makes_none(mounted):
    def body(h):
        _cold(h)
        h.cacher.target_zoom_level = 17
        h.tick()
        assert h.native.ready_find(PATH) is None and _table(h).cold_count() == 0
        h.cacher.max_zoom_mode = "dynamic"
        h.tick()
        _open_ter(h)
        h.tick()
        assert h.native.ready_find(PATH) is None and not h.ao._cold_pending
        del h.python[:]
        fi = h.open()
        assert h.python == ["open"]
        h.release(fi)
        assert h.native.ready_find(PATH) is None

    mounted(body, store=False)


def test_the_counters_reach_stats(mounted, bumped):
    def body(h):
        _cold(h)
        h.module._native_opens.count()
        assert bumped.counts["native_cold_puts"] == 1
        assert bumped.gauges[f"native_ready_rows_cold:{os.getpid()}"] == 1
        h.module._native_opens.count()  # deltas: nothing new
        assert bumped.counts["native_cold_puts"] == 1

    mounted(body, store=False)


def test_switched_off_by_the_environment_nothing_changes(mounted, monkeypatch):
    monkeypatch.setattr(native_open, "COLD_ROWS", False)

    def body(h):
        assert not _table(h).cold_rows
        h.tick()
        _open_ter(h)
        assert not h.ao._cold_pending
        h.tick()
        assert h.native.ready_find(PATH) is None
        h.release(h.open())
        del h.python[:]
        h.release(h.open())
        assert h.python == ["open", "release"]  # every open in Python, as before
        assert h.native.ready_find(PATH) is None

    mounted(body, store=False)


def test_without_the_native_open_a_ter_open_queues_nothing(mounted):
    def body(h):
        assert h.module._native_opens is None
        _open_ter(h)
        assert not h.ao._cold_pending

    mounted(body, on=False)
