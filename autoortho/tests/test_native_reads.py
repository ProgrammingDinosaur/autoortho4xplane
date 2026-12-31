"""Native reads of textures served from disk (hybrid read path plan, N7 / S2).

Needs the aofast code in the aopipeline library. A library built before it
(or a machine without one) skips these tests; set AO_TEST_AOFAST_LIB to a
build of ``aopipeline/aofast.c`` to run them against it. With
AO_REQUIRE_NATIVE=1 (set in CI, where the repository ships the library) a
library that will not load fails the tests instead of skipping them.
"""
import ctypes
import os
import random
import threading

import pytest

from autoortho import read_pattern
from autoortho.aopipeline import AoFast
from autoortho.disk_texture import mip_layout


def _native():
    path = os.environ.get(AoFast.ENV_LIB) or None
    native = AoFast.load(path) if path else AoFast.load()
    if native is None:
        reason = "aopipeline library without native reads (aofast)"
        if os.environ.get("AO_REQUIRE_NATIVE") == "1":
            pytest.fail(f"{reason}, and AO_REQUIRE_NATIVE=1 requires them", pytrace=False)
        pytest.skip(reason)
    return native


@pytest.fixture(scope="module")
def native():
    return _native()


FH_OFFSET = 8


class FileInfo(ctypes.Structure):
    """Enough of fuse_file_info: fh at FH_OFFSET."""
    _fields_ = [("flags", ctypes.c_int64), ("fh", ctypes.c_uint64), ("pad", ctypes.c_uint64 * 4)]


class Mount:
    """One attached mount whose Python side records what it is handed."""

    PY_BYTE = 0x5A

    def __init__(self, native):
        self.native = native
        self.calls = []
        self.lock = threading.Lock()

        def python_read(path, buf, size, offset, fi):
            with self.lock:
                self.calls.append((offset, size))
            ctypes.memset(buf, self.PY_BYTE, size)
            return size

        native.set_fh_offset(FH_OFFSET)
        native.set_enabled(True)
        self.index = native.attach_callback(python_read)
        assert self.index >= 0

    def read(self, handle, offset, size):
        fi = FileInfo(fh=handle)
        buf = ctypes.create_string_buffer(size)
        n = self.native.read_mount(self.index, b"/textures/x.dds", buf, size, offset,
                                   ctypes.addressof(fi))
        return buf.raw[:n]

    def close(self):
        self.native.uninstall(self.index)


@pytest.fixture
def mount(native):
    m = Mount(native)
    yield m
    m.close()


def _texture_file(tmp_path, px=1024, fmt="BC1", seed=7, name="t.dds"):
    levels = mip_layout(px, px, fmt)
    size = levels[-1].endpos
    rng = random.Random(seed)
    data = bytearray(rng.getrandbits(8) for _ in range(size))
    data[:4] = b"DDS "
    path = tmp_path / name
    path.write_bytes(bytes(data))
    rows = max(1, px // 256)
    row_bytes = levels[0].length // rows
    return str(path), bytes(data), levels, rows, row_bytes


def _register(native, path, data, levels, rows, row_bytes, verified=None, **kwargs):
    st = os.stat(path)
    handle, _table = native.register(
        path, len(data), st.st_mtime_ns, levels, levels[0].startpos, row_bytes, rows,
        range(rows) if verified is None else verified, **kwargs,
    )
    return handle


def _xplane_reads(levels, size, level):
    reads = [(0, 65536)]
    pos = (levels[level].startpos // 65536) * 65536
    while pos < size:
        reads.append((pos, min(65536, size - pos)))
        pos += 65536
    return reads


# ------------------------------------------------------------ classify parity

@pytest.mark.parametrize("px,fmt", [(4096, "BC1"), (8192, "BC3"), (1024, "BC1"), (256, "BC3")])
def test_classify_matches_python(native, px, fmt):
    levels = mip_layout(px, px, fmt)
    size = levels[-1].endpos
    rng = random.Random(px)
    sequences = [
        _xplane_reads(levels, size, level) for level in range(len(levels))
    ] + [
        [(rng.randrange(0, size), rng.choice((1, 128, 32768, 65536))) for _ in range(40)]
        for _ in range(30)
    ] + [
        # Windows reads the file's last 16 pages ahead of the rest.
        [(0, 65536), (65536, 65536), ((size - 1) // 4096 * 4096 - 15 * 4096, 65536)],
        # macFUSE splits each 64 KB read in two.
        [(o + h, 32768) for o, _ in _xplane_reads(levels, size, 0) for h in (0, 32768)],
    ]
    for reads in sequences:
        py_cursor = read_pattern.ReadCursor()
        c_cursor = [-1, -1]
        for offset, length in reads:
            expected = read_pattern.classify(levels, py_cursor, offset, length)
            got = native.classify(levels, c_cursor, offset, length)
            assert got == expected, (px, fmt, offset, length)


# ------------------------------------------------------------ byte equality

@pytest.mark.parametrize("px,fmt", [(1024, "BC1"), (2048, "BC3")])
def test_native_bytes_equal_the_file(native, mount, tmp_path, px, fmt):
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, px, fmt)
    handle = _register(native, path, data, levels, rows, row_bytes)
    assert handle & AoFast.TAG
    try:
        for level in range(len(levels)):
            for offset, size in _xplane_reads(levels, len(data), level):
                assert mount.read(handle, offset, size) == data[offset:offset + size]
        assert mount.calls == [], "nothing handed to Python"
        # Past the end: nothing; straddling: cut at the end.
        assert mount.read(handle, len(data), 65536) == b""
        assert mount.read(handle, len(data) - 10, 65536) == data[-10:]
    finally:
        native.unregister(handle)


def test_unchecked_rows_go_to_python_until_marked(native, mount, tmp_path):
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, 1024)
    handle = _register(native, path, data, levels, rows, row_bytes, verified=[0])
    try:
        row2 = levels[0].startpos + 2 * row_bytes
        assert mount.read(handle, row2, 4096) == bytes([Mount.PY_BYTE]) * 4096
        assert mount.calls == [(row2, 4096)]
        # Levels below mipmap 0 never need a check.
        tail = levels[1].startpos
        assert mount.read(handle, tail, 4096) == data[tail:tail + 4096]
        assert native.mark_verified(handle, [2])
        assert mount.read(handle, row2, 4096) == data[row2:row2 + 4096]
        assert len(mount.calls) == 1
    finally:
        native.unregister(handle)


def test_untagged_released_and_disabled_handles_go_to_python(native, mount, tmp_path):
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, 1024)
    assert mount.read(1234, 0, 16) == bytes([Mount.PY_BYTE]) * 16
    handle = _register(native, path, data, levels, rows, row_bytes)
    assert native.disable(handle)
    assert mount.read(handle, 0, 16) == bytes([Mount.PY_BYTE]) * 16
    native.unregister(handle)
    assert mount.read(handle, 0, 16) == bytes([Mount.PY_BYTE]) * 16
    assert native.unregister(handle) == []  # twice: harmless


def test_a_changed_file_is_not_registered(native, tmp_path):
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, 1024)
    st = os.stat(path)
    args = (levels[0].startpos, row_bytes, rows)
    assert native.register(path, len(data) + 8, st.st_mtime_ns, levels, *args)[0] == 0
    assert native.register(path, len(data), st.st_mtime_ns + 1, levels, *args)[0] == 0
    assert native.register(path + ".missing", len(data), st.st_mtime_ns, levels, *args)[0] == 0
    bad_levels = mip_layout(2048, 2048, "BC1")  # does not match the size
    assert native.register(path, len(data), st.st_mtime_ns, bad_levels, *args)[0] == 0
    # A finest level outside the texture, or an odd block size.
    assert native.register(path, len(data), st.st_mtime_ns, levels, *args,
                           finest_level=len(levels))[0] == 0
    assert native.register(path, len(data), st.st_mtime_ns, levels, *args,
                           block_size=12)[0] == 0


def test_a_file_truncated_under_the_slot_goes_to_python(native, mount, tmp_path):
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, 1024)
    handle = _register(native, path, data, levels, rows, row_bytes)
    try:
        with open(path, "r+b") as f:
            f.truncate(1000)
        assert mount.read(handle, 900, 4096) == bytes([Mount.PY_BYTE]) * 4096
        assert native.stats()["deferred_io"] >= 1
    finally:
        native.unregister(handle)


def test_unregister_counts_the_reads_answered_natively(native, mount, tmp_path):
    """Ready share plan, R15: the read trace learns at release how many reads
    native code answered for the open. Reads handed to Python are not
    counted (they have trace events of their own); past-end reads are."""
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, 1024)
    if native._unregister_counted is None:
        pytest.skip("library before aofast 1.2.0")
    handle = _register(native, path, data, levels, rows, row_bytes, verified=[0])
    row2 = levels[0].startpos + 2 * row_bytes
    tail = levels[1].startpos
    assert mount.read(handle, tail, 4096) == data[tail:tail + 4096]
    assert mount.read(handle, 0, 128) == data[:128]
    assert mount.read(handle, row2, 4096) == bytes([Mount.PY_BYTE]) * 4096  # Python
    assert mount.read(handle, len(data), 4096) == b""  # past the end
    samples, reads = native.unregister_counted(handle)
    assert reads == 3
    assert isinstance(samples, list)
    # A handle no longer registered says so.
    assert native.unregister_counted(handle) == ([], None)
    # A new open of the slot starts from zero.
    handle = _register(native, path, data, levels, rows, row_bytes)
    assert native.unregister_counted(handle)[1] == 0


def test_wanted_levels_are_drained_once(native, mount, tmp_path):
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, 1024)
    handle = _register(native, path, data, levels, rows, row_bytes)
    try:
        native.drain()
        for offset, size in _xplane_reads(levels, len(data), 2):
            mount.read(handle, offset, size)
        samples = [s for s in native.drain() if s[0] == handle]
        assert samples == [(handle, 2, 1)]
        assert [s for s in native.drain() if s[0] == handle] == []
        for offset, size in _xplane_reads(levels, len(data), 1):
            mount.read(handle, offset, size)
    finally:
        assert native.unregister(handle) == [(1, 1)]


def test_concurrent_reads_while_released_never_cross_textures(native, mount, tmp_path):
    files = [_texture_file(tmp_path, 1024, seed=s, name=f"t{s}.dds") for s in (1, 2)]
    py_block = bytes([Mount.PY_BYTE]) * 4096
    errors = []
    for _round in range(20):
        handles = [_register(native, *f) for f in files]
        start = threading.Barrier(17)

        def reader(handle=handles[0], data=files[0][1]):
            start.wait()
            for _ in range(200):
                offset = random.randrange(0, len(data) - 4096)
                got = mount.read(handle, offset, 4096)
                if got != data[offset:offset + 4096] and got != py_block:
                    errors.append(offset)

        threads = [threading.Thread(target=reader) for _ in range(16)]
        for t in threads:
            t.start()
        start.wait()
        native.unregister(handles[0])  # while the readers run
        for t in threads:
            t.join()
        native.unregister(handles[1])
    assert not errors
    assert native.stats()["active_slots"] == 0


def test_install_swaps_a_struct_read_and_keeps_the_python_one(native):
    seen = []
    prototype = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p,
                                 ctypes.c_size_t, ctypes.c_int64, ctypes.c_void_p)

    class Ops(ctypes.Structure):
        _fields_ = [("read", prototype)]

    ops = Ops()
    ops.read = prototype(lambda path, buf, size, offset, fi: seen.append(offset) or 0)
    native.set_fh_offset(FH_OFFSET)
    mount = native.install(ops)
    assert mount >= 0
    try:
        fi = FileInfo(fh=42)  # untagged: Python answers
        buf = ctypes.create_string_buffer(16)
        assert ops.read(b"/x", buf, 16, 7, ctypes.addressof(fi)) == 0
        assert seen == [7]
    finally:
        native.uninstall(mount)


# ------------------------------------------------------------ S3: partial entries

def _python_texture(path, data, px, fmt, finest_level, recolour=None):
    """The Python direct read (tier 2) of the same file."""
    from autoortho.disk_texture import DiskTexture
    texture = DiskTexture(
        {"key": "k", "tile_id": "t", "max_zoom": 16, "size": len(data), "width": px,
         "height": px, "fmt": fmt, "manifests": {}, "finest_level": finest_level,
         "dds_path": path, "mtime_ns": os.stat(path).st_mtime_ns},
        unpin=lambda key: None, invalidate=lambda *a: None, recolour=recolour,
    )
    texture._file.verified_rows.update(range(64))  # the native side was told they are
    return texture


def _python_answer(texture, offset, size):
    """What tier 2 answers, or None where it hands the open to a live tile."""
    from autoortho.disk_texture import DiskTextureLevelMissing
    try:
        return texture.read(offset, size)
    except DiskTextureLevelMissing:
        return None


@pytest.mark.parametrize("px,fmt,finest", [(1024, "BC1", 2), (2048, "BC3", 1), (1024, "BC1", 4)])
def test_partial_entries_answer_like_python(native, mount, tmp_path, px, fmt, finest):
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, px, fmt)
    block = 16 if fmt == "BC3" else 8
    for level in range(len(levels)):
        python = _python_texture(path, data, px, fmt, finest)
        handle = _register(native, path, data, levels, rows, row_bytes, verified=[],
                           finest_level=finest, block_size=block)
        assert handle
        try:
            for offset, size in _xplane_reads(levels, len(data), level):
                expected = _python_answer(python, offset, size)
                calls = len(mount.calls)
                got = mount.read(handle, offset, size)
                if expected is None:
                    # A finer level than the file holds: Python decides.
                    assert len(mount.calls) == calls + 1
                    break
                assert got == expected, (level, offset)
                assert len(mount.calls) == calls, "answered natively"
        finally:
            native.unregister(handle)
            python.close()
    assert native.stats()["deferred_level"] >= 1


# ------------------------------------------------------------ S3: season colours

def _table(saturation):
    np = pytest.importorskip("numpy")
    from autoortho import colour_table
    return colour_table.saturation_table(saturation), np


@pytest.mark.parametrize("block", [8, 16])
def test_recolour_matches_python(native, block):
    table, np = _table(0.35)
    from autoortho import colour_table
    rng = random.Random(block)
    for _ in range(200):
        offset = rng.randrange(0, 4096)
        data = bytes(rng.getrandbits(8) for _ in range(rng.randrange(1, 700)))
        expected = colour_table.apply(data, offset, block, table)
        assert native.recolour(table, data, offset, block) == expected, offset


@pytest.mark.parametrize("finest", [0, 2])
def test_season_colours_answer_like_python(native, mount, tmp_path, finest):
    table, _np = _table(0.6)
    from autoortho import colour_table
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, 1024, "BC1")
    python = _python_texture(
        path, data, 1024, "BC1", finest,
        recolour=lambda d, off: colour_table.apply(d, off, 8, table),
    )
    handle, entry = native.register(
        path, len(data), os.stat(path).st_mtime_ns, levels, levels[0].startpos, row_bytes,
        rows, range(rows), finest_level=finest, block_size=8, table=table,
    )
    assert handle and entry >= 0
    try:
        for offset, size in _xplane_reads(levels, len(data), 3):
            assert mount.read(handle, offset, size) == _python_answer(python, offset, size)
        assert mount.calls == []
    finally:
        native.unregister(handle)
        native.release_table(entry)
        python.close()


def test_table_entries_are_reused_only_when_idle(native, tmp_path):
    np = pytest.importorskip("numpy")
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, 1024)
    tables = [np.full(65536, i, dtype=np.uint16) for i in range(AoFast.TABLES + 1)]
    held = [native.acquire_table(t) for t in tables[:AoFast.TABLES]]
    assert sorted(held) == list(range(AoFast.TABLES)) or len(set(held)) == AoFast.TABLES
    assert native.acquire_table(tables[-1]) == -1, "every entry in use"
    native.release_table(held[0])
    assert native.acquire_table(tables[-1]) == held[0]
    for entry in held[1:]:
        native.release_table(entry)
    native.release_table(held[0])


def test_native_reads_stay_on_with_a_read_trace(monkeypatch):
    """AO_READ_TRACE no longer turns native reads off: a flight can be
    traced (opens, for gate C) with native reads answering."""
    import sys
    import types

    from autoortho import autoortho_fuse

    fake_module = types.ModuleType("fake_fuse_for_native_test")
    fake_module.fuse_main_real = lambda *a: 0
    fake_module.fuse_file_info = FileInfo
    sys.modules[fake_module.__name__] = fake_module

    class FakeFUSE:
        pass

    FakeFUSE.__module__ = fake_module.__name__

    class FakeNative:
        def set_fh_offset(self, offset):
            self.offset = offset

    fake_native = FakeNative()
    monkeypatch.setattr(autoortho_fuse, "_native_reads_setting", lambda: True)
    monkeypatch.setattr(
        autoortho_fuse, "_aofast", lambda: types.SimpleNamespace(load=lambda: fake_native)
    )
    ao = types.SimpleNamespace(_read_trace=object())
    try:
        with autoortho_fuse.native_reads_for(ao, FakeFUSE):
            assert autoortho_fuse._native_pending.ao is ao
        assert ao._native_candidate is fake_native
        assert fake_native.offset == FileInfo.fh.offset
        assert autoortho_fuse._native_pending.ao is None
    finally:
        sys.modules.pop(fake_module.__name__, None)


def test_a_traced_release_carries_the_levels_native_reads_wanted(monkeypatch):
    """Prediction plan, P0: with a read trace, the levels the native reads
    of one open wanted (drained once a second, the rest at release) reach
    its release, so the scorecard knows what a ready texture was read for."""
    from autoortho import autoortho_fuse

    class Texture:
        def __init__(self):
            self.wanted = []

        def note_wanted_level(self, level):
            self.wanted.append(level)

    class FakeNative:
        def __init__(self):
            self.pending = [(7, 3, 2), (8, 1, 1)]

        def drain(self):
            pending, self.pending = self.pending, []
            return pending

        def stats(self):
            return {}

        def unregister_counted(self, handle):
            return [(1, 1)], 5

        def release_table(self, table):
            pass

    texture = Texture()
    monkeypatch.setattr(autoortho_fuse, "_native_registry", {7: texture})
    monkeypatch.setattr(autoortho_fuse, "_native_trace_levels", {})
    native = FakeNative()
    autoortho_fuse._drain_native_once(native, {})
    # Handle 8 is not registered (released meanwhile): nothing kept for it.
    assert autoortho_fuse._native_trace_levels == {7: {3}}
    direct = autoortho_fuse._DirectHandle(texture, native=7, native_reads=native)
    autoortho_fuse.AutoOrtho._unregister_native(None, direct)
    assert direct.native_levels == [1, 3]
    assert direct.native_served == 5
    assert autoortho_fuse._native_trace_levels == {}
    assert texture.wanted  # the paging model still gets its samples


def test_untraced_releases_keep_no_levels(monkeypatch):
    from autoortho import autoortho_fuse

    class FakeNative:
        def unregister_counted(self, handle):
            return [(2, 1)], 1

        def release_table(self, table):
            pass

    class Texture:
        def note_wanted_level(self, level):
            pass

    monkeypatch.setattr(autoortho_fuse, "_native_registry", {})
    monkeypatch.setattr(autoortho_fuse, "_native_trace_levels", None)
    direct = autoortho_fuse._DirectHandle(Texture(), native=7, native_reads=FakeNative())
    autoortho_fuse.AutoOrtho._unregister_native(None, direct)
    assert direct.native_levels is None


@pytest.fixture
def recent(native):
    if not native.recent_supported:
        pytest.skip("build aofast 1.5.0 for the recent DDS tests")
    native.configure_recent(32 << 20)
    try:
        yield native
    finally:
        native.configure_recent(0)


def _save_tail(native, path, data, levels):
    with open(path, "rb") as f:
        return native.remember_tail(f, levels[4].startpos,
                                    [data[m.startpos:m.endpos] for m in levels[4:]])


@pytest.mark.parametrize("verify,corrupt", [(False, False), (True, False), (True, True)])
def test_recent_tail_uses_only_verified_ranges(recent, mount, tmp_path, verify, corrupt):
    recent.configure_recent(32 << 20, verify)
    path, data, levels, rows, row_bytes = _texture_file(tmp_path, 2048)
    pos = levels[4].startpos
    size = len(data) - pos
    candidate = data[:-1] + bytes([data[-1] ^ 1]) if corrupt else data
    assert _save_tail(recent, path, candidate, levels)
    handle = _register(recent, path, data, levels, rows, row_bytes, finest_level=4)
    try:
        assert mount.read(handle, 0, 128) == data[:128]
        assert mount.read(handle, pos, size) == data[pos:]
        stats = recent.recent_stats()
        assert stats["checked"] == (size if verify else 0)
        assert stats["served"] == (0 if verify else size)
        assert stats["mismatches"] == int(corrupt)
        assert bool(stats["resident"]) != corrupt
        assert mount.read(handle, levels[1].startpos, 512) == bytes([mount.PY_BYTE]) * 512
    finally:
        recent.unregister(handle)


@pytest.mark.parametrize("mutation", ["rewrite", "replace", "heal"])
def test_recent_generation_and_patch_invalidation(recent, mount, tmp_path, mutation):
    path, data, levels, rows, row_bytes = _texture_file(tmp_path)
    pos = levels[4].startpos
    assert _save_tail(recent, path, data, levels)
    patch = bytes([data[pos] ^ 1]) * 128
    st = os.stat(path)
    if mutation == "replace":
        new = tmp_path / "new.dds"
        new.write_bytes(data[:pos] + patch + data[pos + len(patch):])
        os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(new, path)
    else:
        with open(path, "r+b") as f:
            if mutation == "heal":
                recent.forget_tail(f)
                assert recent.recent_stats()["resident"] == 0
            f.seek(pos)
            f.write(patch)
        if mutation == "rewrite":
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000000))
    handle = _register(recent, path, data, levels, rows, row_bytes, finest_level=4)
    try:
        assert mount.read(handle, pos, len(patch)) == patch
        assert recent.recent_stats()["served"] == 0
    finally:
        recent.unregister(handle)


def test_recent_expiry_pressure_and_concurrent_eviction(recent, mount, tmp_path):
    import time
    from concurrent.futures import ThreadPoolExecutor

    path, data, levels, rows, row_bytes = _texture_file(tmp_path)
    pos = levels[4].startpos
    assert _save_tail(recent, path, data, levels)
    page = recent.recent_stats(clear=True)["peak"]
    assert recent.recent_stats()["resident"] == 0
    recent.configure_recent(page - 1)
    assert not _save_tail(recent, path, data, levels)
    recent.configure_recent(page, ttl_ms=20)
    assert _save_tail(recent, path, data, levels)
    time.sleep(.05)
    assert recent.recent_stats()["resident"] == 0

    recent.configure_recent(page)
    other = tmp_path / "other.dds"
    other_data = data[:pos] + bytes([data[pos] ^ 1]) * (len(data) - pos)
    other.write_bytes(other_data)
    handle = _register(recent, path, data, levels, rows, row_bytes, finest_level=4)
    def reader():
        for _ in range(200):
            assert mount.read(handle, pos, len(data) - pos) == data[pos:]

    try:
        with ThreadPoolExecutor(5) as pool:
            tasks = [pool.submit(reader) for _ in range(4)]
            for _ in range(45):
                assert _save_tail(recent, path, data, levels)
                assert _save_tail(recent, other, other_data, levels)
            for task in tasks:
                task.result()
        stats = recent.recent_stats(clear=True)
        assert stats["peak"] == page and stats["evictions"] > 0
        assert stats["resident"] == 0 and not mount.calls
    finally:
        recent.unregister(handle)
