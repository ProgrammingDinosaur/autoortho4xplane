"""The FUSE callbacks that reach Python, and readlink on Windows
(OrthoStreamXP gap plan, round 2, item 2).

mfusepy lays out struct fuse_operations in libfuse 2's order (getattr,
readlink, getdir); WinFsp's header has getattr, getdir, readlink. On Windows
the mount offers no readlink, so neither slot holds one, and getattr follows
links. The callbacks left in Python are counted by kind for STATS.

On Windows the mount also offers no opendir or releasedir and keeps a
folder's attributes for a second: a filter on some volumes opens the folder
of every file opened through the mount point (segment A of texture opens).
"""
import ctypes
import importlib.util
import os
import re
import stat
import sys
import threading
import warnings
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

import pytest

# autoortho_fuse's own imports, loaded for this system before copies of it are
# run as another system's (AoImage, for one, picks its library by system_type).
from autoortho import (  # noqa: F401
    aoconfig, dds_fallback, debug_faults, diagnostics, disk_texture, flighttrack, getortho,
    native_open, read_trace, streaming_options, texture_plan, tile_stream, time_exclusion,
    wait_bands,
)

FUSE_PY = Path(__file__).resolve().parents[1] / "autoortho_fuse.py"
WINFSP_DLL = r"C:\Program Files (x86)\WinFsp\bin\winfsp-x64.dll"


class _FuseOSError(OSError):
    def __init__(self, number):  # as mfusepy's
        super().__init__(number, os.strerror(number))


def _load(monkeypatch, system, env=None, library=WINFSP_DLL, stub=True):
    """A fresh copy of autoortho_fuse as it imports on ``system``."""
    from autoortho.utils import constants

    if stub:
        monkeypatch.setitem(sys.modules, "autoortho.mfusepy", SimpleNamespace(
            FUSE=object, Operations=object, FuseOSError=_FuseOSError,
            fuse_get_context=lambda: (0, 0, 0), _libfuse=SimpleNamespace(_name=library),
        ))
    monkeypatch.setattr(constants, "system_type", system)
    for name in ("AO_FUSE_READLINK", "AO_FUSE_THREAD_COUNT", "AO_FUSE_FILE_INFO_TIMEOUT_MS",
                 "AO_FUSE_FOLDER_CALLBACKS", "AO_TRACE_READS", "AO_NATIVE_FOLDER_GETATTR"):
        monkeypatch.delenv(name, raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location(f"_test_fuse_py_calls_{system}", FUSE_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def windows(monkeypatch):
    return _load(monkeypatch, "windows")


def _registered(ops, name):
    """mfusepy's rule: a method marked libfuse_ignore is left out."""
    value = getattr(ops, name, None)
    return value is not None and not getattr(value, "libfuse_ignore", False)


def _bare(module, root):
    """An AutoOrtho with what getattr and open need, without __init__."""
    ao = module.AutoOrtho.__new__(module.AutoOrtho)
    ao.root = os.path.abspath(root)
    ao.dds_re = re.compile(r".*/(\d+)[-_](\d+)[-_]((?!ZL)\S*)(\d{2}).dds")
    ao.dsf_re = re.compile(r".*/[-+]\d+[-+]\d+.dsf")
    ao._negative_getattr_cache = OrderedDict()
    ao._negative_getattr_cache_max = 16384
    ao._negative_getattr_cache_lock = threading.Lock()
    ao._stream = None
    ao._read_trace = None
    return ao


def _counting(monkeypatch, module):
    calls = module._PythonCalls(publish=lambda counts: None)
    monkeypatch.setattr(module, "_PY_CALLS", calls)
    return calls


def _nonzero(totals):
    return {kind: n for kind, n in totals.items() if n}


# -- readlink and links ---------------------------------------------------------


@pytest.mark.parametrize("system, env, offered", [
    ("linux", {}, True),
    ("darwin", {}, True),
    ("windows", {}, False),
    ("windows", {"AO_FUSE_READLINK": "1"}, True),
    ("windows", {"AO_FUSE_READLINK": "0"}, False),
])
def test_readlink_offered_everywhere_but_windows(windows, system, env, offered):
    assert windows._readlink_offered(system, env) is offered


def test_windows_mount_leaves_readlink_out_and_follows_links(windows):
    ao = windows.AutoOrtho.__new__(windows.AutoOrtho)
    assert not _registered(ao, "readlink")
    assert ao._follow_links is True
    assert _registered(ao, "getattr") and _registered(ao, "open")


@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_linux_and_macos_mounts_keep_readlink_and_links(monkeypatch, system):
    module = _load(monkeypatch, system)
    ao = module.AutoOrtho.__new__(module.AutoOrtho)
    assert _registered(ao, "readlink")
    assert ao._follow_links is False


def test_switch_offers_readlink_on_windows_again(monkeypatch):
    module = _load(monkeypatch, "windows", {"AO_FUSE_READLINK": "1"})
    ao = module.AutoOrtho.__new__(module.AutoOrtho)
    assert _registered(ao, "readlink")
    assert ao._follow_links is False


def _links(root):
    (root / "folder").mkdir()
    (root / "folder" / "f.txt").write_bytes(b"12345")
    try:
        os.symlink(root / "folder", root / "link_dir", target_is_directory=True)
        os.symlink(root / "folder" / "f.txt", root / "link_file")
        os.symlink(root / "gone", root / "dangling")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"no symbolic links here: {exc}")


def test_getattr_follows_links_inside_the_root(windows, tmp_path):
    _links(tmp_path)
    ao = _bare(windows, tmp_path)
    ao._follow_links = True
    assert stat.S_ISDIR(ao.getattr("/link_dir")["st_mode"])
    attrs = ao.getattr("/link_file")
    assert stat.S_ISREG(attrs["st_mode"]) and attrs["st_size"] == 5
    with pytest.raises(OSError) as err:
        ao.getattr("/dangling")
    assert err.value.errno == 2


def test_redirected_dsf_follows_a_link_too(windows, tmp_path):
    _links(tmp_path)
    ao = _bare(windows, tmp_path)
    ao._follow_links = True
    assert ao._getattr_redirected_dsf(str(tmp_path / "link_file"))["st_size"] == 5
    ao._follow_links = False
    assert stat.S_ISLNK(ao._getattr_redirected_dsf(str(tmp_path / "link_file"))["st_mode"])


def test_getattr_reports_links_as_links_with_readlink(windows, tmp_path):
    _links(tmp_path)
    ao = _bare(windows, tmp_path)
    ao._follow_links = False
    for path in ("/link_dir", "/link_file", "/dangling"):
        assert stat.S_ISLNK(ao.getattr(path)["st_mode"])


# -- the negative cache ---------------------------------------------------------


class _NoLock:
    def __enter__(self):
        raise AssertionError("the lock was taken")

    def __exit__(self, *exc):
        return False


def test_cache_hits_and_existing_paths_take_no_lock(windows, tmp_path, monkeypatch):
    (tmp_path / "plain.txt").write_bytes(b"x")
    ao = _bare(windows, tmp_path)
    with pytest.raises(OSError):
        ao.getattr("/missing.png")  # remembered, under the lock
    ao._negative_getattr_cache_lock = _NoLock()
    stats = []
    real_stat, real_lstat = os.stat, os.lstat
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: (stats.append(p), real_stat(p, *a, **k))[1])
    monkeypatch.setattr(os, "lstat", lambda p, *a, **k: (stats.append(p), real_lstat(p, *a, **k))[1])
    with pytest.raises(OSError) as err:
        ao.getattr("/missing.png")
    assert err.value.errno == 2
    assert not any("missing.png" in str(p) for p in stats)  # answered from the cache
    assert ao.getattr("/plain.txt")["st_size"] == 1


def test_cache_keeps_the_most_recently_asked(windows, tmp_path):
    ao = _bare(windows, tmp_path)
    ao._negative_getattr_cache_max = 2
    for name in ("a", "b"):
        with pytest.raises(OSError):
            ao.getattr(f"/{name}.png")
    with pytest.raises(OSError):
        ao.getattr("/a.png")  # a hit: now the newest
    with pytest.raises(OSError):
        ao.getattr("/c.png")  # evicts b
    keys = [os.path.basename(k) for k in ao._negative_getattr_cache]
    assert keys == ["a.png", "c.png"]


# -- the counts -----------------------------------------------------------------


def test_python_getattrs_are_counted_by_kind(windows, tmp_path, monkeypatch):
    calls = _counting(monkeypatch, windows)
    (tmp_path / "terrain").mkdir()
    (tmp_path / "plain.txt").write_bytes(b"x")
    ao = _bare(windows, tmp_path)
    ao._getattr_dds = lambda path, match, now: {"st_mode": 0o100666, "st_size": 1}
    ao.getattr("/terrain")
    ao.getattr("/plain.txt")
    ao.getattr("/textures/24000_16000_BI16.dds")
    ao.getattr("/textures/AOISWORKING")
    for _ in range(2):  # the second from the negative cache
        with pytest.raises(OSError):
            ao.getattr("/nope.png")
    assert _nonzero(calls.totals()) == {
        "getattr_folder": 1, "getattr_file": 1, "getattr_dds": 1,
        "getattr_other": 1, "getattr_missing": 2,
    }


def test_python_opens_are_counted_by_kind(windows, tmp_path, monkeypatch):
    calls = _counting(monkeypatch, windows)
    ao = _bare(windows, tmp_path)
    ao._open_path = lambda path, flags: 7
    for path in ("/textures/1_2_BI16.dds", "/textures/3_4_BI16.DDS", "/terrain/1_2_BI16.ter",
                 "/Earth nav data/+40-080/+41-080.dsf", "/terrain/x.png", "/AOISWORKING"):
        assert ao.open(path, 0) == 7
    assert _nonzero(calls.totals()) == {
        "open_dds": 2, "open_ter": 1, "open_dsf": 1, "open_other": 2,
    }


def test_counts_reach_stats_as_changes_at_most_once_a_second(windows):
    sent, now = [], [100.0]
    calls = windows._PythonCalls(publish=sent.append, clock=lambda: now[0])
    calls.count("getattr_folder")
    assert sent == [{"fuse_py_getattr_folder": 1}]
    calls.count("getattr_folder")
    calls.count("open_dds")
    now[0] += 0.5
    calls.count("open_dds")
    assert len(sent) == 1  # not yet a second
    now[0] += 0.6
    calls.count("getattr_missing")
    assert sent[1] == {"fuse_py_getattr_folder": 1, "fuse_py_open_dds": 2,
                       "fuse_py_getattr_missing": 1}
    calls.publish(force=True)  # nothing new
    assert len(sent) == 2
    calls.count("open_ter")  # counted, published on shutdown
    calls.publish(force=True)
    assert sent[2] == {"fuse_py_open_ter": 1}
    assert _nonzero(calls.totals()) == {"getattr_folder": 2, "getattr_missing": 1,
                                        "open_dds": 2, "open_ter": 1}


def test_counting_from_many_threads_loses_nothing(windows):
    sent = []
    calls = windows._PythonCalls(publish=sent.append)
    threads = [threading.Thread(target=lambda: [calls.count("getattr_folder") for _ in range(20000)])
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    calls.publish(force=True)
    assert calls.totals()["getattr_folder"] == 160000
    assert sum(d.get("fuse_py_getattr_folder", 0) for d in sent) == 160000


def test_shutdown_publishes_what_is_left(windows, monkeypatch):
    sent = []
    calls = windows._PythonCalls(publish=sent.append, clock=lambda: 0.0)
    calls._next_publish = 10.0
    monkeypatch.setattr(windows, "_PY_CALLS", calls)
    calls.count("open_dsf")
    ao = windows.AutoOrtho.__new__(windows.AutoOrtho)
    ao._dsf_prefetch_scheduler = SimpleNamespace(shutdown=lambda: None)
    ao._stream = None
    ao.shutdown()
    assert sent == [{"fuse_py_open_dsf": 1}]


# -- folders on Windows -----------------------------------------------------------


@pytest.mark.parametrize("system, env, trace_reads, offered", [
    ("linux", {}, False, True),
    ("darwin", {}, False, True),
    ("windows", {}, False, False),
    ("windows", {"AO_FUSE_FOLDER_CALLBACKS": "1"}, False, True),
    ("windows", {"AO_FUSE_FOLDER_CALLBACKS": "0"}, False, False),
    ("windows", {}, True, True),  # they log under AO_TRACE_READS
])
def test_folder_callbacks_offered_everywhere_but_windows(windows, system, env, trace_reads,
                                                         offered):
    assert windows._folder_callbacks_offered(system, env, trace_reads) is offered
    assert windows._folder_attrs_seconds(offered) == (0.0 if offered else 1.0)


def test_windows_mount_leaves_opendir_and_releasedir_out(windows):
    ao = windows.AutoOrtho.__new__(windows.AutoOrtho)
    assert not _registered(ao, "opendir") and not _registered(ao, "releasedir")
    assert _registered(ao, "readdir")
    assert windows._folder_attrs_seconds() == 1.0
    # They still answer as before when called.
    assert ao.opendir("/textures") == 0 and ao.releasedir("/textures", 0) == 0


@pytest.mark.parametrize("system, env", [
    ("linux", {}), ("darwin", {}), ("windows", {"AO_FUSE_FOLDER_CALLBACKS": "1"}),
    ("windows", {"AO_TRACE_READS": "1"}),
])
def test_folder_callbacks_kept_off_windows_or_when_asked(monkeypatch, system, env):
    module = _load(monkeypatch, system, env)
    ao = module.AutoOrtho.__new__(module.AutoOrtho)
    assert _registered(ao, "opendir") and _registered(ao, "releasedir")
    assert module._folder_attrs_seconds() == 0.0


def _stats_counted(monkeypatch):
    stats = []
    real_stat, real_lstat = os.stat, os.lstat
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: (stats.append(p), real_stat(p, *a, **k))[1])
    monkeypatch.setattr(os, "lstat", lambda p, *a, **k: (stats.append(p), real_lstat(p, *a, **k))[1])
    return stats


def _keeping(module, root):
    ao = _bare(module, root)
    ao._folder_attrs_s = 1.0
    ao._folder_attrs = {}
    return ao


def test_folder_attributes_are_kept_for_a_second(windows, tmp_path, monkeypatch):
    calls = _counting(monkeypatch, windows)
    (tmp_path / "textures").mkdir()
    ao = _keeping(windows, tmp_path)
    stats = _stats_counted(monkeypatch)
    first = ao.getattr("/textures")
    assert stat.S_ISDIR(first["st_mode"])
    assert ao.getattr("/textures") == first and ao.getattr("/textures") == first
    assert len(stats) == 1  # one stat, the rest from memory
    assert _nonzero(calls.totals()) == {"getattr_folder": 3}
    deadline, attrs = ao._folder_attrs["/textures"]
    ao._folder_attrs["/textures"] = (deadline - 1.0, attrs)  # a second later
    ao.getattr("/textures")
    assert len(stats) == 2


def test_files_and_missing_paths_are_not_kept(windows, tmp_path, monkeypatch):
    (tmp_path / "plain.txt").write_bytes(b"x")
    ao = _keeping(windows, tmp_path)
    stats = _stats_counted(monkeypatch)
    for _ in range(2):
        assert ao.getattr("/plain.txt")["st_size"] == 1
    assert len(stats) == 2
    with pytest.raises(OSError):
        ao.getattr("/gone")
    assert set(ao._folder_attrs) == set()


def test_without_keeping_every_folder_getattr_stats(windows, tmp_path, monkeypatch):
    (tmp_path / "terrain").mkdir()
    ao = _bare(windows, tmp_path)  # as a mount that offers the folder callbacks
    stats = _stats_counted(monkeypatch)
    for _ in range(3):
        ao.getattr("/terrain")
    assert len(stats) == 3


def test_changes_through_the_mount_forget_kept_folders(windows, tmp_path):
    (tmp_path / "a").mkdir()
    ao = _keeping(windows, tmp_path)

    ao.getattr("/a")
    ao.mkdir("/b", 0o755)
    assert ao._folder_attrs == {}
    ao.getattr("/b")
    ao.rename("/b", "/c")
    assert ao._folder_attrs == {}
    ao.getattr("/c")
    ao.rmdir("/c")
    assert ao._folder_attrs == {}
    with pytest.raises(OSError):
        ao.getattr("/c")


def test_kept_folders_are_bounded(windows, tmp_path, monkeypatch):
    monkeypatch.setattr(windows, "FOLDER_ATTRS_MAX", 3)
    for name in "abcd":
        (tmp_path / name).mkdir()
    ao = _keeping(windows, tmp_path)
    for name in "abc":
        ao.getattr(f"/{name}")
    assert len(ao._folder_attrs) == 3
    ao.getattr("/d")  # full: starts over
    assert list(ao._folder_attrs) == ["/d"]


def test_kept_folder_answers_from_many_threads(windows, tmp_path):
    (tmp_path / "textures").mkdir()
    ao = _keeping(windows, tmp_path)
    seen, errors = [], []

    def ask():
        try:
            for _ in range(2000):
                seen.append(stat.S_ISDIR(ao.getattr("/textures")["st_mode"]))
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=ask) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors and len(seen) == 16000 and all(seen)


# -- folders answered natively (lever 2) -----------------------------------------


@pytest.mark.parametrize("env, offered, on", [
    ({}, False, True),
    ({"AO_NATIVE_FOLDER_GETATTR": "0"}, False, False),
    ({"AO_NATIVE_FOLDER_GETATTR": "1"}, False, True),
    ({}, True, False),  # folder callbacks offered: Python answers every folder
])
def test_native_folder_getattr_switch(windows, env, offered, on):
    assert windows._native_folder_getattr_on(env, offered) is on


@pytest.mark.parametrize("system, env, on", [
    ("windows", {}, True),
    ("windows", {"AO_NATIVE_FOLDER_GETATTR": "0"}, False),
    ("windows", {"AO_FUSE_FOLDER_CALLBACKS": "1"}, False),
    ("windows", {"AO_TRACE_READS": "1"}, False),
    ("linux", {}, False),
    ("darwin", {}, False),
])
def test_native_folder_getattr_only_on_windows_by_default(monkeypatch, system, env, on):
    module = _load(monkeypatch, system, env)
    assert module._NATIVE_FOLDER_GETATTR is on


class _Stat(ctypes.Structure):
    _fields_ = [("st_mode", ctypes.c_uint32), ("st_size", ctypes.c_int64)]


def _fill(st, attrs, use_ns=False):
    for key in ("st_mode", "st_size"):
        if key in attrs:
            setattr(st, key, attrs[key])


class _FolderNative:
    def __init__(self, fail=False):
        self.put, self.cleared, self.fail = [], [], fail

    def folder_put(self, mount, path, st, keep_s):
        if self.fail:
            raise OSError("no library")
        self.put.append((mount, path, st, keep_s))
        return True

    def folder_clear(self, mount):
        self.cleared.append(mount)


def _native_folders(module, root, native=None):
    ao = _keeping(module, root)
    ao._native_folders = True
    ao._native = native or _FolderNative()
    ao._native_mount = 5
    ao._fuse_module = SimpleNamespace(c_stat=_Stat, set_st_attrs=_fill)
    return ao


def test_folders_python_answered_go_to_native_getattr(windows, tmp_path):
    (tmp_path / "textures").mkdir()
    (tmp_path / "plain.txt").write_bytes(b"x")
    ao = _native_folders(windows, tmp_path)
    attrs = ao.getattr("/textures")
    ao.getattr("/plain.txt")
    with pytest.raises(OSError):
        ao.getattr("/gone")
    [(mount, path, st, keep_s)] = ao._native.put
    assert (mount, path, keep_s) == (5, "/textures", windows.NATIVE_FOLDER_S)
    expected = _Stat()
    _fill(expected, attrs)
    assert st == bytes(expected)


def test_changes_through_the_mount_clear_native_folders(windows, tmp_path):
    (tmp_path / "a").mkdir()
    ao = _native_folders(windows, tmp_path)
    ao.getattr("/a")
    ao.mkdir("/b", 0o755)
    ao.rename("/b", "/c")
    ao.rmdir("/c")
    assert ao._native.cleared == [5, 5, 5]


def test_a_change_during_the_stat_keeps_no_folder(windows, tmp_path, monkeypatch):
    (tmp_path / "textures").mkdir()
    ao = _native_folders(windows, tmp_path)
    real_stat, real_lstat = os.stat, os.lstat

    def changing(real):
        def call(p, *args, **kwargs):
            ao._forget_folders()
            return real(p, *args, **kwargs)
        return call

    monkeypatch.setattr(os, "stat", changing(real_stat))
    monkeypatch.setattr(os, "lstat", changing(real_lstat))
    assert stat.S_ISDIR(ao.getattr("/textures")["st_mode"])
    assert ao._native.put == [] and ao._folder_attrs == {}


def test_a_native_folder_that_cannot_be_kept_fails_no_getattr(windows, tmp_path):
    (tmp_path / "textures").mkdir()
    ao = _native_folders(windows, tmp_path, _FolderNative(fail=True))
    assert stat.S_ISDIR(ao.getattr("/textures")["st_mode"])
    assert "/textures" in ao._folder_attrs  # the memory still answers


def test_without_native_folders_nothing_is_put(windows, tmp_path):
    (tmp_path / "textures").mkdir()
    ao = _native_folders(windows, tmp_path)
    ao._native_folders = False
    ao.getattr("/textures")
    ao.mkdir("/b", 0o755)
    assert ao._native.put == [] and ao._native.cleared == []


# -- WinFsp's options for an A/B replay -----------------------------------------


def test_windows_options_are_unchanged_by_default(windows):
    options = windows.fuse_option_profiles_by_os(False, "z_ao")
    assert set(options) == {"nothreads", "foreground", "allow_other",
                            "VolumeName", "FileSystemName"}


def test_switches_set_winfsp_threads_and_file_info_timeout(monkeypatch):
    module = _load(monkeypatch, "windows", {
        "AO_FUSE_THREAD_COUNT": "96", "AO_FUSE_FILE_INFO_TIMEOUT_MS": "1000",
    })
    options = module.fuse_option_profiles_by_os(False, "z_ao")
    assert options["ThreadCount"] == 96 and options["FileInfoTimeout"] == 1000


@pytest.mark.parametrize("env", [
    {"AO_FUSE_THREAD_COUNT": "lots"}, {"AO_FUSE_THREAD_COUNT": "0"},
    {"AO_FUSE_THREAD_COUNT": "5000"}, {"AO_FUSE_FILE_INFO_TIMEOUT_MS": "-2"},
])
def test_bad_switch_values_are_ignored(windows, env):
    assert windows._winfsp_ab_options(env, WINFSP_DLL) == {}


def test_switches_need_winfsp(windows):
    env = {"AO_FUSE_THREAD_COUNT": "96"}
    assert windows._winfsp_ab_options(env, r"C:\Program Files\Dokan\dokanfuse2.dll") == {}
    assert windows._winfsp_ab_options(env, WINFSP_DLL) == {"ThreadCount": 96}
    assert windows._winfsp_ab_options({"AO_FUSE_FILE_INFO_TIMEOUT_MS": "-1"}, WINFSP_DLL) == {
        "FileInfoTimeout": -1}


@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_switches_do_nothing_off_windows(monkeypatch, system):
    module = _load(monkeypatch, system, {"AO_FUSE_THREAD_COUNT": "96"})
    options = module.fuse_option_profiles_by_os(False, "z_ao")
    assert "ThreadCount" not in options and "FileInfoTimeout" not in options


# -- what mfusepy hands WinFsp ----------------------------------------------------


def _operations_slots(module, ops):
    """The non-empty fields of the fuse_operations mfusepy builds for ``ops``."""
    import ctypes

    mfusepy = sys.modules[module.FUSE.__module__]
    seen = set()

    def fake_main(argc, argv, pointer, size, ctx):
        struct = pointer.contents
        for name, *_ in mfusepy.fuse_operations._fields_:
            value = getattr(struct, name)
            if value and ctypes.cast(value, ctypes.c_void_p).value:
                seen.add(name)
        return 0

    real = mfusepy.fuse_main_real
    mfusepy.fuse_main_real = fake_main
    try:
        mfusepy.FUSE(ops, "Z:\\not-mounted", foreground=True)
    finally:
        mfusepy.fuse_main_real = real
    return seen


@pytest.mark.skipif(sys.platform != "win32", reason="WinFsp's layout")
@pytest.mark.parametrize("env, readlink", [({}, False), ({"AO_FUSE_READLINK": "1"}, True)])
def test_mfusepy_gives_winfsp_no_readlink(monkeypatch, env, readlink):
    try:
        module = _load(monkeypatch, "windows", env, stub=False)
    except (ImportError, OSError, EnvironmentError) as exc:
        pytest.skip(f"mfusepy does not load here: {exc}")
    ao = module.AutoOrtho.__new__(module.AutoOrtho)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # use_ns, on a bare instance
        slots = _operations_slots(module, ao)
    assert {"getattr", "open", "read", "readdir"} <= slots
    # mfusepy's readlink field is WinFsp's getdir slot, and its getdir field
    # WinFsp's readlink slot: neither may hold a readlink unless asked for.
    assert ("readlink" in slots) is readlink
    assert "getdir" not in slots


@pytest.mark.skipif(sys.platform != "win32", reason="WinFsp's layout")
@pytest.mark.parametrize("env, folders", [({}, False), ({"AO_FUSE_FOLDER_CALLBACKS": "1"}, True)])
def test_mfusepy_gives_winfsp_no_folder_callbacks(monkeypatch, env, folders):
    try:
        module = _load(monkeypatch, "windows", env, stub=False)
    except (ImportError, OSError, EnvironmentError) as exc:
        pytest.skip(f"mfusepy does not load here: {exc}")
    ao = module.AutoOrtho.__new__(module.AutoOrtho)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # use_ns, on a bare instance
        slots = _operations_slots(module, ao)
    assert {"getattr", "open", "read", "readdir", "release"} <= slots
    assert ("opendir" in slots) is folders
    assert ("releasedir" in slots) is folders
