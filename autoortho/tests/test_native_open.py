"""The native open (ready share plan, step 1c).

Like test_native_reads.py these need the aofast code in the aopipeline
library, 1.3.0 or newer; set AO_TEST_AOFAST_LIB to a build of
``aopipeline/aofast.c`` to run them against it. With AO_REQUIRE_NATIVE=1 (set
in CI, which builds the file first) a library without it fails them instead of
skipping them. The tests of ``ReadyTable`` need no library.
"""
import ctypes
import os
import random
import threading
from types import SimpleNamespace

import pytest

from autoortho import native_open, streaming_options
from autoortho.aoconfig import AOConfig
from autoortho.aopipeline import AoFast
from autoortho.tests import test_disk_texture_open as disk
from autoortho.tests.test_disk_texture_open import cache  # noqa: F401 (fixture)

ROW, COL, ZOOM = disk.ROW, disk.COL, disk.ZOOM
PATH = f"/textures/{ROW}_{COL}_BI{ZOOM}.dds"


@pytest.fixture(scope="module")
def native():
    lib = AoFast.load(os.environ.get(AoFast.ENV_LIB) or None)
    if lib is None or not lib.opens_supported:
        reason = "aopipeline library without the native open (aofast 1.3.0)"
        if os.environ.get("AO_REQUIRE_NATIVE") == "1":
            pytest.fail(f"{reason}, and AO_REQUIRE_NATIVE=1 requires it", pytrace=False)
        pytest.skip(reason)
    return lib


@pytest.fixture
def table(native):
    native.ready_clear()
    yield native
    native.ready_clear()


# ------------------------------------------------------------ the native table

def test_table_put_find_drop(table):
    assert table.ready_find(PATH) is None
    assert table.ready_put(PATH, 1000, 7)
    assert table.ready_find(PATH) == (1000, 7)
    assert table.ready_put(PATH, 2000, 8)  # the same row
    assert table.ready_find(PATH) == (2000, 8)
    assert table.open_stats()["rows"] == 1
    assert table.ready_drop(PATH)
    assert not table.ready_drop(PATH)
    assert table.ready_find(PATH) is None
    table.ready_put(PATH, 1000, 7)
    table.ready_clear()
    assert table.ready_find(PATH) is None and table.open_stats()["rows"] == 0


def test_table_refuses_long_paths_and_empty_sizes(table):
    assert table.ready_put("/" + "a" * 126, 10, 1)
    assert not table.ready_put("/" + "a" * 127, 10, 1)
    assert table.ready_find("/" + "a" * 127) is None
    assert not table.ready_put("/b.dds", 0, 1)
    assert not table.ready_put("", 10, 1)


def test_table_agrees_with_a_dict_when_full_and_after_drops(table):
    """Half the index in use makes long runs: a drop must close its gap."""
    rng = random.Random(3)
    paths = [f"/textures/{i}_{i * 7}_BI16.dds" for i in range(native_open.ROWS_MAX + 50)]
    expected = {}
    for i, path in enumerate(paths):
        fits = len(expected) < native_open.ROWS_MAX
        assert table.ready_put(path, 100 + i, i + 1) == fits
        if fits:
            expected[path] = (100 + i, i + 1)
    for path in rng.sample(sorted(expected), 40000):
        assert table.ready_drop(path)
        del expected[path]
    for path in paths:
        assert table.ready_find(path) == expected.get(path), path
    assert table.open_stats()["rows"] == len(expected)


# ------------------------------------------------------------ ReadyTable

class _Native:
    def __init__(self):
        self.rows = {}

    def ready_put(self, path, size, row_id):
        self.rows[path] = (size, row_id)
        return True

    def ready_drop(self, path):
        return self.rows.pop(path, None) is not None

    def ready_clear(self):
        self.rows.clear()


def _texture(n=1):
    return native_open.Texture(f"/textures/{n}_2_BI16.dds", n, 2, "BI", 16, 16, f"{n}_2_BI_16_z16")


def _ready(probe=lambda texture: (500, "direct"), **kwargs):
    native = _Native()
    ready = native_open.ReadyTable(native, probe, **kwargs)
    ready.use_settings("a")
    return native, ready


def test_native_reads_and_opens_are_on_by_default():
    """On every system (decided 2026-12-07); the native open needs the reads."""
    lines = AOConfig._defaults.splitlines()
    for name in ("native_direct_reads", "native_open"):
        assert streaming_options.DEFAULTS[name] is True
        assert f"{name} = True" in lines


def test_a_served_open_makes_a_row_only_under_its_settings():
    native, ready = _ready()
    assert ready.note_served(_texture(), 500, "direct", "a")
    assert native.rows[_texture().path][0] == 500
    # The size was read under settings that are gone by now.
    assert not ready.note_served(_texture(2), 500, "direct", "before")
    assert _texture(2).path not in native.rows
    assert ready.use_settings("b") and not native.rows
    assert not ready.use_settings("b")


def test_a_stored_entry_becomes_a_row_only_when_x_plane_asked_for_it():
    native, ready = _ready()
    ready.entry_stored(_texture(1).key)
    assert ready.take_stored() == 0
    ready.note_asked(_texture(1))
    ready.entry_stored(_texture(1).key)
    assert ready.take_stored() == 1 and _texture(1).path in native.rows
    ready.entry_gone(_texture(1).key)
    assert not native.rows
    ready.entry_stored(_texture(1).key)  # built again
    assert ready.take_stored() == 1


def test_a_stored_entry_that_cannot_be_served_makes_no_row():
    native, ready = _ready(probe=lambda texture: None)
    ready.note_asked(_texture())
    ready.entry_stored(_texture().key)
    assert ready.take_stored() == 0 and not native.rows


def test_a_dropped_row_is_known_until_its_notes_were_read():
    native, ready = _ready()
    ready.note_served(_texture(), 500, "partial", "a")
    row_id = native.rows[_texture().path][1]
    ready.note_unservable(_texture().path)
    assert not native.rows and ready.row(row_id).tier == "partial"
    ready.notes_drained()
    assert ready.row(row_id) is not None  # a note may have been on its way
    ready.notes_drained()
    assert ready.row(row_id) is None


def test_known_paths_are_bounded():
    _native_rows, ready = _ready(known_max=3)
    for n in range(10):
        ready.note_asked(_texture(n))
    assert len(ready._known) == 3


# ------------------------------------------------------------ the cache's side

def test_the_cache_tells_of_stores_and_deletions(cache):  # noqa: F811
    told = []
    cache.entry_listener = SimpleNamespace(
        entry_stored=lambda key: told.append(("stored", key)),
        entry_gone=lambda key: told.append(("gone", key)),
    )
    key = cache._tile_key(f"{ROW}_{COL}_BI_{ZOOM}", ZOOM)
    disk._store(cache, disk._dds_bytes())
    assert ("stored", key) in told
    cache.touch([key, "unknown"])
    assert cache._entries[key][3] > 0 and "unknown" not in cache._entries
    del told[:]
    assert cache.evict_lru(1) > 0
    assert told == [("gone", key)]


def test_a_failing_listener_fails_no_store(cache):  # noqa: F811
    cache.entry_listener = object()
    disk._store(cache, disk._dds_bytes())


# ------------------------------------------------------------ a whole mount

class _LiveTile:
    """A live tile that serves fixed bytes."""

    def __init__(self, data):
        self.data = data
        self.dds = SimpleNamespace(total_size=len(data))

    def needs_live_slot(self, offset, length):
        return False

    def read_dds_bytes(self, offset, length):
        return self.data[offset:offset + length]


class _Cacher(disk._Cacher):
    max_zoom_mode = "fixed"
    target_zoom_level = 16
    target_zoom_level_near_airports = 18
    maptype_override = ""

    def __init__(self, dds):
        super().__init__()
        self.live = _LiveTile(dds)
        self.opened = self.closed = 0

    def _open_tile(self, row, col, maptype, zoom):
        self.opened += 1
        return self.live

    def _get_tile(self, *args):
        return self.live

    def _close_tile(self, row, col, maptype, zoom):
        self.closed += 1


class _Trace:
    def __init__(self):
        self.events = []

    def event(self, op, path, **fields):
        self.events.append((op, path, fields))

    def event_at(self, when, op, path, **fields):
        self.events.append((op, path, fields))


class Harness:
    """An AutoOrtho behind mfusepy's own callbacks, with no FUSE driver."""

    def __init__(self, native, module, fuse, ao, ops, asked):
        self.native, self.module, self.fuse = native, module, fuse
        self.ao, self.ops, self.asked = ao, ops, asked
        self.python = []  # calls that reached AutoOrtho

    def stat(self, path=PATH, fi=None):
        st = self.fuse.c_stat()
        if fi is not None and hasattr(self.ops, "fgetattr"):
            assert self.ops.fgetattr(path.encode(), ctypes.pointer(st), ctypes.pointer(fi)) == 0
        elif hasattr(self.ops, "fgetattr"):
            assert self.ops.getattr(path.encode(), ctypes.pointer(st)) == 0
        else:
            pointer = ctypes.pointer(fi) if fi is not None else None
            assert self.ops.getattr(path.encode(), ctypes.pointer(st), pointer) == 0
        return st

    def open(self, path=PATH, flags=0):
        fi = self.fuse.fuse_file_info()
        fi.flags = flags
        assert self.ops.open(path.encode(), ctypes.pointer(fi)) == 0
        return fi

    def read(self, fi, offset, size, path=PATH):
        buf = ctypes.create_string_buffer(size)
        field = self.ops.read
        n = field(path.encode(), ctypes.cast(buf, field.argtypes[1]), size, offset, ctypes.pointer(fi))
        assert n >= 0
        return buf.raw[:n]

    def release(self, fi, path=PATH):
        assert self.ops.release(path.encode(), ctypes.pointer(fi)) == 0

    def tick(self):
        self.module._native_opens.tick()

    def warm(self):
        """Make PATH a row, as an open in Python does."""
        self.tick()
        fi = self.open()
        self.release(fi)
        assert self.native.ready_find(PATH) is not None
        del self.python[:], self.asked[:]


@pytest.fixture
def mounted(native, cache, monkeypatch, tmp_path):  # noqa: F811
    """``mounted(body, **options)`` runs ``body(harness)`` inside FUSE()."""
    module = pytest.importorskip("autoortho.autoortho_fuse")
    import sys
    fuse = sys.modules[module.FUSE.__module__]
    getortho = module.getortho
    asked = []
    monkeypatch.setattr(getortho, "dynamic_dds_cache", cache)
    monkeypatch.setattr(getortho, "note_texture_requested", lambda *tile: asked.append(tile))
    monkeypatch.setattr(module, "_native_hooked", set())
    monkeypatch.setattr(module, "_native_opens", None)
    monkeypatch.setattr(module, "_native_drain_started", True)  # tick() by hand
    monkeypatch.setattr(module, "_native_reads_setting", lambda: True)
    monkeypatch.setattr(module.CFG.autoortho, "max_zoom_mode", "fixed", raising=False)
    native.ready_clear()
    while native.notes():
        pass
    native.trace_opens(False)
    dds = disk._dds_bytes()

    def run(body, on=True, trace=None, store=True):
        flag = module.streaming_options.flag
        monkeypatch.setattr(
            module.streaming_options, "flag",
            lambda name: on if name == "native_open" else flag(name),
        )
        if store:
            disk._store(cache, dds)
        root = tmp_path / "scenery"
        root.mkdir(exist_ok=True)
        cacher = _Cacher(dds)
        ao = module.AutoOrtho(str(root), cache_dir=str(tmp_path / "cache"), tile_cacher=cacher)
        ao._read_trace = trace
        ao._ensure_runtime_services = lambda: None
        ao._ensure_flighttrack_started = lambda *a, **k: None
        ao._ft_started = ao._runtime_services_started = True
        ran = []
        seen = []

        def watch(name):
            real = getattr(ao, name)

            def call(*args, **kwargs):
                seen.append(name)
                return real(*args, **kwargs)
            setattr(ao, name, call)

        for name in ("getattr", "open", "read", "release", "_bind_late"):
            watch(name)

        def main(argc, argv, ops_pointer, size, ctx):
            harness = Harness(native, module, fuse, ao, ops_pointer.contents, asked)
            harness.python = seen
            harness.cacher, harness.dds, harness.cache = cacher, dds, cache
            body(harness)
            ran.append(True)
            return 0

        monkeypatch.setattr(fuse, "fuse_main_real", main)
        with module.native_reads_for(ao):
            module.FUSE(ao, str(tmp_path / "mnt"), foreground=True)
        assert ran and not ao._direct
        return ao

    yield run
    native.ready_clear()


def test_an_unread_open_never_calls_python(mounted):
    def body(h):
        h.warm()
        for _ in range(7):
            assert h.stat().st_size == len(h.dds)
            fi = h.open()
            assert h.stat(fi=fi).st_size == len(h.dds)
            h.release(fi)
        assert h.python == []
        h.tick()
        # The load-ahead hears of the texture once per tick.
        assert h.asked == [(ROW, COL, ZOOM)]

    mounted(body)


def test_a_read_open_calls_python_once(mounted):
    def body(h):
        h.warm()
        fi = h.open()
        assert h.python == []
        assert h.read(fi, 0, 65536) == h.dds[:65536]
        assert h.read(fi, 65536, 65536) == h.dds[65536:131072]
        tail = len(h.dds) - 1000
        assert h.read(fi, tail, 65536) == h.dds[tail:]
        h.release(fi)
        assert h.python == ["_bind_late"]
        assert len(h.ao._direct) == 1  # until the next tick
        h.tick()
        assert not h.ao._direct and h.native.slot_size(fi.fh) == -1
        assert h.cacher.opened == h.cacher.closed == 0

    mounted(body)


def test_two_first_reads_at_once_bind_once(mounted):
    def body(h):
        h.warm()
        opened = []
        real = h.module.getortho.open_disk_texture

        def slow(*args):
            opened.append(args)
            threading.Event().wait(0.1)
            return real(*args)

        h.module.getortho.open_disk_texture = slow
        try:
            fi = h.open()
            got = {}
            gate = threading.Barrier(4)

            def reader(i):
                gate.wait()
                got[i] = h.read(fi, i * 65536, 65536)

            threads = [threading.Thread(target=reader, args=(i,)) for i in range(4)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        finally:
            h.module.getortho.open_disk_texture = real
        assert len(opened) == 1
        assert all(got[i] == h.dds[i * 65536:(i + 1) * 65536] for i in range(4))
        h.release(fi)
        h.tick()

    mounted(body)


def test_an_entry_gone_after_the_open_is_served_live(mounted):
    def body(h):
        h.warm()
        fi = h.open()
        h.cache.entry_listener = None  # the row stays: the read must notice
        h.cache.invalidate(f"{ROW}_{COL}_BI_{ZOOM}", ZOOM)
        assert h.native.ready_find(PATH) is not None
        assert h.read(fi, 0, 65536) == h.dds[:65536]
        assert h.read(fi, 65536, 4096) == h.dds[65536:69632]
        assert h.cacher.opened == 1 and h.cacher.closed == 0
        assert h.native.ready_find(PATH) is None  # the next open asks Python
        assert h.stat(fi=fi).st_size == len(h.dds)
        h.release(fi)
        assert h.cacher.closed == 1 and h.native.slot_size(fi.fh) == -1

    mounted(body)


def test_a_failing_late_open_serves_a_placeholder_and_frees_the_slot(mounted):
    def body(h):
        h.warm()
        fi = h.open()

        def broken(*args):
            raise RuntimeError("boom")

        h.module.getortho.open_disk_texture, real = broken, h.module.getortho.open_disk_texture
        try:
            assert h.read(fi, 0, 128)[:4] == b"DDS "
        finally:
            h.module.getortho.open_disk_texture = real
        h.release(fi)
        assert h.native.slot_size(fi.fh) == -1
        assert h.cacher.closed == 0  # no tile was opened

    mounted(body)


def test_a_texture_larger_than_x_plane_was_told_gets_a_placeholder(mounted):
    def body(h):
        h.warm()
        told = h.module.getortho._expected_dds_size(2048, 2048)
        h.native.ready_put(PATH, told, h.native.ready_find(PATH)[1])
        fi = h.open()
        assert h.stat(fi=fi).st_size == told
        head = h.read(fi, 0, 65536)
        assert head[:4] == b"DDS "
        assert int.from_bytes(head[16:20], "little") == 2048
        assert len(h.read(fi, told - 100, 65536)) == 100
        assert h.read(fi, told, 65536) == b""
        h.release(fi)
        assert h.native.slot_size(fi.fh) == -1 and h.cacher.closed == 0

    mounted(body)


def test_the_cache_drops_and_puts_rows(mounted):
    def body(h):
        h.warm()
        fi = h.open()
        h.cache.invalidate(f"{ROW}_{COL}_BI_{ZOOM}", ZOOM)
        assert h.native.ready_find(PATH) is None
        assert h.stat(fi=fi).st_size == len(h.dds)  # the open keeps its size
        h.release(fi)
        assert h.python == []
        disk._store(h.cache, h.dds)
        h.tick()
        assert h.native.ready_find(PATH)[0] == len(h.dds)

    mounted(body)


def test_stat_equals_what_mfusepy_fills(mounted):
    def body(h):
        h.warm()
        from_c = h.stat()
        assert h.python == []
        h.native.enable_opens(h.ao._native_mount, False)
        from_python = h.stat()
        assert h.python == ["getattr"]
        for st in (from_c, from_python):
            for name in ("st_atimespec", "st_mtimespec", "st_ctimespec"):
                assert abs(getattr(st, name).tv_sec - h.module.time.time()) < 5
                getattr(st, name).tv_sec = 0
        assert bytes(from_c) == bytes(from_python)

    mounted(body)


def test_a_settings_change_empties_the_table(mounted):
    def body(h):
        h.warm()
        h.cacher.target_zoom_level = 17
        h.tick()
        assert h.native.ready_find(PATH) is None
        h.cacher.max_zoom_mode = "dynamic"
        h.tick()
        fi = h.open()
        assert "open" in h.python
        h.release(fi)
        assert h.native.ready_find(PATH) is None

    mounted(body)


def test_nothing_is_answered_before_the_first_textures_started_the_services(mounted):
    def body(h):
        h.ao._runtime_services_started = False
        h.tick()
        h.release(h.open())
        del h.python[:]
        h.release(h.open())
        assert "open" in h.python
        h.ao._runtime_services_started = True
        h.tick()
        del h.python[:]
        h.release(h.open())
        assert h.python == []

    mounted(body)


def test_writing_opens_go_to_python(mounted):
    def body(h):
        h.warm()
        fi = h.open(flags=os.O_RDWR)
        assert h.python == ["open"]
        h.release(fi)

    mounted(body)


def test_a_full_ring_releases_through_python(mounted):
    def body(h):
        h.warm()
        fi = h.open()
        assert h.read(fi, 0, 4096) == h.dds[:4096]
        before = h.native.open_stats()
        for _ in range(65536):
            h.release(h.open())  # a hint each, until hints find no room
        assert h.native.open_stats()["notes_dropped"] > before["notes_dropped"]
        h.release(fi)  # places are kept for releases
        assert "release" not in h.python
        while "release" not in h.python:
            fi = h.open()
            assert h.read(fi, 0, 128) == h.dds[:128]
            h.release(fi)
        queued = h.native.open_stats()["releases_queued"] - before["releases_queued"]
        assert queued == 4096
        assert h.native.slot_size(fi.fh) == -1 and len(h.ao._direct) == queued
        h.tick()
        assert not h.ao._direct

    mounted(body)


def test_the_trace_has_every_open_and_release(mounted):
    trace = _Trace()

    def body(h):
        h.warm()
        del trace.events[:]
        h.stat()
        h.release(h.open())
        fi = h.open()
        h.read(fi, 0, 65536)
        h.release(fi)
        h.tick()

    mounted(body, trace=trace)
    assert [op for op, _p, _f in trace.events] == [
        "getattr", "open", "release", "open", "release",
    ]
    assert {path for _op, path, _f in trace.events} == {PATH}
    assert all(fields["native_open"] for _op, _p, fields in trace.events)
    _getattr, opened, unread, opened2, read = [fields for _o, _p, fields in trace.events]
    assert opened["tier"] == "direct" and opened["native"] and opened["fh"] == unread["fh"]
    assert unread["native_reads"] == 0
    assert opened2["fh"] == read["fh"] and read["native_reads"] == 1


def test_an_unmount_finishes_queued_releases(mounted):
    def body(h):
        h.warm()
        fi = h.open()
        h.read(fi, 0, 4096)
        h.release(fi)
        assert h.ao._direct  # the note is still queued; _detach_native reads it

    mounted(body)


def test_switched_off_nothing_is_installed(mounted):
    def body(h):
        assert h.module._native_opens is None
        for _ in range(2):
            h.stat()
            fi = h.open()
            assert h.read(fi, 0, 4096) == h.dds[:4096]
            h.release(fi)
        assert h.python.count("open") == h.python.count("release") == 2
        assert h.python.count("getattr") == 2
        assert "_bind_late" not in h.python

    mounted(body, on=False)


# ------------------------------------------------------------ folders (aofast 1.4.0)
#
# A filter on some Windows volumes opens the folder of every file opened
# through the mount point (round 2, segment A). A folder Python answered as a
# folder is kept in the mount's native table with the struct stat mfusepy
# filled, and the mount's getattr answers it without Python.

FOLDER_MOUNT = AoFast.MOUNTS - 1  # no harness attaches this many mounts


@pytest.fixture
def folders(native):
    if not native.folders_supported:
        reason = "aopipeline library without native folder getattrs (aofast 1.4.0)"
        if os.environ.get("AO_REQUIRE_NATIVE") == "1":
            pytest.fail(f"{reason}, and AO_REQUIRE_NATIVE=1 requires it", pytrace=False)
        pytest.skip(reason)
    native.folder_clear(FOLDER_MOUNT)
    yield native
    native.folder_clear(FOLDER_MOUNT)


def test_folder_put_find_clear(folders):
    st = bytes(range(200))
    assert folders.folder_find(FOLDER_MOUNT, "/textures") is None
    kept = folders.folder_stats()["folders"]
    assert folders.folder_put(FOLDER_MOUNT, "/textures", st, 10.0)
    assert folders.folder_find(FOLDER_MOUNT, "/textures") == st
    assert folders.folder_find(FOLDER_MOUNT - 1, "/textures") is None  # its own mount only
    assert folders.folder_find(FOLDER_MOUNT, "/Textures") is None  # the path as put
    assert folders.folder_put(FOLDER_MOUNT, "/textures", b"\x01" * 200, 10.0)  # the same entry
    assert folders.folder_find(FOLDER_MOUNT, "/textures") == b"\x01" * 200
    assert folders.folder_stats()["folders"] == kept + 1
    folders.folder_clear(FOLDER_MOUNT)
    assert folders.folder_find(FOLDER_MOUNT, "/textures") is None
    assert folders.folder_stats()["folders"] == kept


def test_folder_expires(folders):
    import time
    assert folders.folder_put(FOLDER_MOUNT, "/terrain", b"x" * 64, 0.05)
    assert folders.folder_find(FOLDER_MOUNT, "/terrain") == b"x" * 64
    time.sleep(0.1)
    assert folders.folder_find(FOLDER_MOUNT, "/terrain") is None
    assert folders.folder_put(FOLDER_MOUNT, "/terrain", b"y" * 64, 10.0)  # put again: back
    assert folders.folder_find(FOLDER_MOUNT, "/terrain") == b"y" * 64


def test_folder_put_refuses_what_it_cannot_keep(folders):
    st = b"s" * 64
    assert not folders.folder_put(FOLDER_MOUNT, "/a", b"s" * (AoFast.STAT_MAX + 1), 10.0)
    assert not folders.folder_put(FOLDER_MOUNT, "/a", b"", 10.0)
    assert not folders.folder_put(FOLDER_MOUNT, "/a", st, 0.0)
    assert not folders.folder_put(FOLDER_MOUNT, "", st, 10.0)
    assert not folders.folder_put(FOLDER_MOUNT, "/" + "a" * 127, st, 10.0)
    assert folders.folder_put(FOLDER_MOUNT, "/" + "a" * 126, st, 10.0)
    assert not folders.folder_put(AoFast.MOUNTS, "/a", st, 10.0)
    assert not folders.folder_put(-1, "/a", st, 10.0)
    assert folders.folder_find(FOLDER_MOUNT, "/a") is None
    # No room for the answer: nothing copied.
    assert folders.folder_put(FOLDER_MOUNT, "/b", st, 10.0)
    assert folders.folder_find(FOLDER_MOUNT, "/b", size=63) is None
    assert folders.folder_find(FOLDER_MOUNT, "/b", size=64) == st


def test_a_full_folder_table_starts_over(folders):
    for i in range(AoFast.FOLDERS):
        assert folders.folder_put(FOLDER_MOUNT, f"/f{i}", b"%d" % i, 10.0)
    for i in range(AoFast.FOLDERS):
        assert folders.folder_find(FOLDER_MOUNT, f"/f{i}") == b"%d" % i, i
    assert folders.folder_put(FOLDER_MOUNT, "/f0", b"again", 10.0)  # kept: no room needed
    assert folders.folder_find(FOLDER_MOUNT, f"/f{AoFast.FOLDERS - 1}") is not None
    assert folders.folder_put(FOLDER_MOUNT, "/one-more", b"new", 10.0)
    assert folders.folder_find(FOLDER_MOUNT, "/one-more") == b"new"
    assert folders.folder_find(FOLDER_MOUNT, "/f0") is None
    assert folders.folder_find(FOLDER_MOUNT, "/f1") is None


def test_folders_from_many_threads(folders):
    errors = []

    def work(k):
        try:
            for i in range(2000):
                path = f"/t{k}/{i % 50}"
                st = b"%d-%d" % (k, i % 50)
                assert folders.folder_put(FOLDER_MOUNT, path, st, 10.0)
                found = folders.folder_find(FOLDER_MOUNT, path)
                assert found in (None, st)  # None only after a start-over
                if i % 500 == 499:
                    folders.folder_clear(FOLDER_MOUNT)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(k,)) for k in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors


def _native_folders_on(monkeypatch, module, on=True):
    monkeypatch.setattr(module, "_NATIVE_FOLDER_GETATTR", on)
    calls = module._PythonCalls(publish=lambda counts: None)
    monkeypatch.setattr(module, "_PY_CALLS", calls)
    return calls


def _getattr_rc(h, path):
    """What the mount's getattr returns for ``path`` (0 or -errno)."""
    st = h.fuse.c_stat()
    if hasattr(h.ops, "fgetattr"):
        return h.ops.getattr(path.encode(), ctypes.pointer(st))
    return h.ops.getattr(path.encode(), ctypes.pointer(st), None)


def _textures_folder(h, name="textures"):
    import pathlib
    folder = pathlib.Path(h.ao.root) / name
    folder.mkdir(exist_ok=True)
    return "/" + name


def test_a_folder_python_answered_is_answered_natively(mounted, folders, monkeypatch):
    import stat
    module = pytest.importorskip("autoortho.autoortho_fuse")
    calls = _native_folders_on(monkeypatch, module)

    def body(h):
        path = _textures_folder(h)
        assert h.ao._native_folders
        before = h.native.folder_stats()["folder_getattrs"]
        first = h.stat(path)
        assert h.python == ["getattr"]  # Python answered it once ...
        assert stat.S_ISDIR(first.st_mode)
        for _ in range(3):
            assert bytes(h.stat(path)) == bytes(first)  # ... then native code
        fi = h.fuse.fuse_file_info()  # a folder handle: fh 0
        assert bytes(h.stat(path, fi=fi)) == bytes(first)
        assert h.python == ["getattr"]
        assert h.native.folder_stats()["folder_getattrs"] - before == 4
        assert calls.totals()["getattr_folder"] == 1
        bumped = {}
        monkeypatch.setattr(module, "_bump_stat",
                            lambda name, n=1: bumped.__setitem__(name, bumped.get(name, 0) + n))
        h.module._native_opens._counted["folder_getattrs"] = before
        h.module._native_opens.count()
        assert bumped["native_folder_getattr"] == 4

    mounted(body)


def test_only_folders_python_answered_are_answered_natively(mounted, folders, monkeypatch):
    module = pytest.importorskip("autoortho.autoortho_fuse")
    _native_folders_on(monkeypatch, module)

    def body(h):
        import pathlib
        (pathlib.Path(h.ao.root) / "plain.txt").write_bytes(b"x")
        _textures_folder(h, "terrain")
        for _ in range(2):
            h.stat("/plain.txt")
            assert _getattr_rc(h, "/missing") < 0  # from Python, both times
        assert h.python == ["getattr"] * 4
        assert h.native.folder_find(h.ao._native_mount, "/plain.txt") is None
        assert h.native.folder_find(h.ao._native_mount, "/terrain") is None  # not asked yet

    mounted(body)


@pytest.mark.parametrize("change", ["mkdir", "rmdir", "rename"])
def test_changes_through_the_mount_drop_native_folders(mounted, folders, monkeypatch, change):
    module = pytest.importorskip("autoortho.autoortho_fuse")
    _native_folders_on(monkeypatch, module)

    def body(h):
        import pathlib
        path = _textures_folder(h)
        (pathlib.Path(h.ao.root) / "old").mkdir()
        h.stat(path)
        h.stat(path)
        assert h.python == ["getattr"]
        if change == "mkdir":
            h.ao.mkdir("/new", 0o755)
        elif change == "rmdir":
            h.ao.rmdir("/old")
        else:
            h.ao.rename("/old", "/older")
        assert h.native.folder_find(h.ao._native_mount, path) is None
        h.stat(path)
        assert h.python == ["getattr", "getattr"]  # Python again, then native
        h.stat(path)
        assert h.python == ["getattr", "getattr"]

    mounted(body)


def test_a_change_during_the_stat_keeps_nothing(mounted, folders, monkeypatch):
    module = pytest.importorskip("autoortho.autoortho_fuse")
    _native_folders_on(monkeypatch, module)

    def body(h):
        path = _textures_folder(h)
        real_stat, real_lstat = os.stat, os.lstat

        def changing(real):
            def call(p, *args, **kwargs):
                h.ao._forget_folders()  # as a mkdir through the mount meanwhile
                return real(p, *args, **kwargs)
            return call

        monkeypatch.setattr(module.os, "stat", changing(real_stat))
        monkeypatch.setattr(module.os, "lstat", changing(real_lstat))
        h.stat(path)
        monkeypatch.setattr(module.os, "stat", real_stat)
        monkeypatch.setattr(module.os, "lstat", real_lstat)
        assert h.native.folder_find(h.ao._native_mount, path) is None
        assert not h.ao._folder_attrs
        h.stat(path)
        h.stat(path)
        assert h.python == ["getattr", "getattr"]

    mounted(body)


def test_switched_off_folders_stay_in_python(mounted, folders, monkeypatch):
    module = pytest.importorskip("autoortho.autoortho_fuse")
    _native_folders_on(monkeypatch, module, on=False)

    def body(h):
        path = _textures_folder(h)
        assert not h.ao._native_folders
        for _ in range(3):
            h.stat(path)
        assert h.python == ["getattr"] * 3
        assert h.native.folder_find(h.ao._native_mount, path) is None

    mounted(body)


def test_an_unmount_drops_native_folders(mounted, folders, monkeypatch):
    module = pytest.importorskip("autoortho.autoortho_fuse")
    _native_folders_on(monkeypatch, module)
    seen = {}

    def body(h):
        path = _textures_folder(h)
        h.stat(path)
        seen["mount"] = h.ao._native_mount
        assert h.native.folder_find(seen["mount"], path) is not None

    ao = mounted(body)
    assert not ao._native_folders
    assert folders.folder_find(seen["mount"], "/textures") is None
