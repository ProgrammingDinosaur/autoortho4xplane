import os
import signal
import subprocess
import sys
import threading
from types import SimpleNamespace

sys.path.insert(
    0,
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
)

from process_supervisor import AOProcessSupervisor, WorkerHandle
from worker_modes import is_mount_worker_mode


class DummyProcess:
    def __init__(self, pid=1234, wait_timeout=False):
        self.pid = pid
        self._handle = 999
        self.returncode = None
        self.wait_timeout = wait_timeout
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.wait_timeout:
            raise subprocess.TimeoutExpired(["dummy"], timeout)
        self.returncode = 0
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self.returncode = -9


def test_mount_worker_command_and_env_non_frozen(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    import process_supervisor as ps

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return DummyProcess()

    monkeypatch.setattr(ps, "_is_frozen", lambda: False)
    monkeypatch.setattr(ps.subprocess, "Popen", fake_popen)

    supervisor = AOProcessSupervisor()
    handle = supervisor.start_mount_worker(
        "/ao/root",
        "/xp/Custom Scenery/z_autoortho",
        "z_autoortho",
        nothreads=True,
        stats_addr="127.0.0.1:1234",
        stats_auth=b"AUTH",
        log_addr="127.0.0.1:2345",
        loglevel="debug",
        extra_env={"AO_PROFILE_SESSION_ID": "test-profile"},
    )

    assert captured["cmd"][:3] == [sys.executable, "-m", "autoortho"]
    assert "--root" in captured["cmd"]
    assert "--mountpoint" in captured["cmd"]
    assert "--nothreads" in captured["cmd"]
    assert captured["kwargs"]["env"]["AO_RUN_MODE"] == "mount_worker"
    assert captured["kwargs"]["env"]["AO_STATS_ADDR"] == "127.0.0.1:1234"
    assert captured["kwargs"]["env"]["AO_STATS_AUTH"] == "AUTH"
    assert captured["kwargs"]["env"]["AO_LOG_ADDR"] == "127.0.0.1:2345"
    assert captured["kwargs"]["env"]["AO_PROFILE_SESSION_ID"] == "test-profile"
    assert captured["kwargs"]["start_new_session"] is True
    assert "creationflags" not in captured["kwargs"]

    handle.process.returncode = 0
    supervisor.stop_all(timeout=0)


def test_mount_worker_command_frozen(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    import process_supervisor as ps

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return DummyProcess()

    monkeypatch.setattr(ps, "_is_frozen", lambda: True)
    monkeypatch.setattr(ps.subprocess, "Popen", fake_popen)

    supervisor = AOProcessSupervisor()
    handle = supervisor.start_mount_worker("/ao/root", "/xp/z_autoortho", "z_autoortho", False)

    assert captured["cmd"][0] == sys.executable
    assert "-m" not in captured["cmd"]
    assert captured["kwargs"]["env"]["AO_RUN_MODE"] == "mount_worker"

    handle.process.returncode = 0
    supervisor.stop_all(timeout=0)


def test_worker_openmp_limit_respects_share_even_with_inherited_override(monkeypatch, tmp_path):
    import process_supervisor as ps

    monkeypatch.setattr(ps.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ps.os, "cpu_count", lambda: 32)
    monkeypatch.setenv("OMP_NUM_THREADS", "64")
    monkeypatch.setenv("OMP_THREAD_LIMIT", "99")
    captured = {}
    def fake_popen(cmd, **kwargs):
        captured.update(kwargs["env"])
        return DummyProcess()
    monkeypatch.setattr(ps.subprocess, "Popen", fake_popen)
    supervisor = AOProcessSupervisor()
    handle = supervisor.start_mount_worker(
        "/ao/root", "/xp/z_ao_na", "z_ao_na", False,
        extra_env={"AO_MOUNT_WORKER_COUNT": "6"},
    )
    assert captured["OMP_THREAD_LIMIT"] == "5"
    handle.process.returncode = 0
    supervisor.stop_all(timeout=0)


def test_posix_stop_retains_worker_stuck_after_sigkill(monkeypatch):
    import process_supervisor as ps

    process = DummyProcess(pid=4321, wait_timeout=True)
    handle = WorkerHandle(process, "/root", "/mount", "mount")
    supervisor = AOProcessSupervisor()
    supervisor.handles.append(handle)

    calls = []
    monkeypatch.setattr(ps.os, "getpgid", lambda pid: 9876)
    monkeypatch.setattr(ps.os, "killpg", lambda pgid, sig: calls.append((pgid, sig)))

    assert supervisor.stop_worker(handle, timeout=0.01) is False

    assert calls == [(9876, signal.SIGTERM), (9876, signal.SIGKILL)]
    assert handle in supervisor.handles


def test_windows_worker_uses_process_group_and_job_object(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    import process_supervisor as ps

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return DummyProcess()

    monkeypatch.setattr(ps.os, "name", "nt", raising=False)
    monkeypatch.setattr(ps.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ps, "_is_frozen", lambda: False)
    monkeypatch.setattr(ps.subprocess, "Popen", fake_popen)

    supervisor = AOProcessSupervisor()
    monkeypatch.setattr(supervisor, "_attach_windows_job", lambda process: 55)
    monkeypatch.setattr(supervisor, "_close_windows_handle", lambda handle: None)

    handle = supervisor.start_mount_worker(
        "/ao/root",
        "C:/X-Plane/Custom Scenery/z_autoortho",
        "z_autoortho",
        nothreads=False,
    )

    assert captured["kwargs"]["env"]["AO_RUN_MODE"] == "mount_worker"
    assert captured["kwargs"]["creationflags"] & getattr(ps.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    assert captured["kwargs"]["creationflags"] & getattr(ps.subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert handle.job_handle == 55

    handle.process.returncode = 0
    supervisor.stop_all(timeout=0)


def test_windows_force_kill_falls_back_to_taskkill(monkeypatch):
    import process_supervisor as ps

    process = DummyProcess(pid=2468)
    handle = WorkerHandle(process, "/root", "C:/mount", "mount")
    supervisor = AOProcessSupervisor()

    calls = []
    monkeypatch.setattr(ps.os, "name", "nt", raising=False)
    monkeypatch.setattr(
        ps.subprocess,
        "run",
        lambda cmd, **kwargs: calls.append(cmd),
    )

    supervisor.kill_worker_tree(handle)

    assert calls == [["taskkill", "/T", "/F", "/PID", "2468"]]
    assert process.killed is True


def test_windows_collector_gates_worker_and_closes_after_exit(monkeypatch, tmp_path):
    import process_supervisor as ps
    import windows_crash as wc

    calls = []
    worker = DummyProcess()

    class Collector:
        event_name = "Local\\AutoOrthoCrash-test"

        def __init__(self, directory):
            assert directory == tmp_path / ".autoortho-data" / "crashes"

        def start(self, pid, stderr):
            calls.append(("start", pid))

        def close(self):
            assert worker.poll() is not None
            calls.append(("close", worker.pid))

    def popen(cmd, **kwargs):
        assert kwargs["env"][wc.READY_ENV] == Collector.event_name
        return worker

    monkeypatch.setattr(wc, "WindowsCrashCollector", Collector)
    monkeypatch.setattr(ps.os, "name", "nt")
    monkeypatch.setattr(ps.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ps.subprocess, "Popen", popen)
    supervisor = AOProcessSupervisor()
    monkeypatch.setattr(supervisor, "_attach_windows_job", lambda process: None)
    handle = supervisor.start_mount_worker("/root", "C:/mount", "mount", False)
    assert calls == [("start", worker.pid)]
    worker.returncode = 0xC0000409
    supervisor.stop_worker(handle)
    assert calls == [("start", worker.pid), ("close", worker.pid)]


def test_posix_worker_fault_is_collected_before_handle_cleanup(monkeypatch, tmp_path):
    import json
    import process_supervisor as ps
    import posix_crash as pc

    worker = DummyProcess()
    original_collector = pc.PosixCrashCollector
    monkeypatch.setattr(pc, "PosixCrashCollector", lambda directory: original_collector(directory, collect_system=False))
    monkeypatch.setattr(ps.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ps.os, "name", "posix")
    captured = {}
    def popen(cmd, **kwargs):
        captured.update(kwargs["env"])
        return worker
    monkeypatch.setattr(ps.subprocess, "Popen", popen)
    supervisor = AOProcessSupervisor()
    handle = supervisor.start_mount_worker("/root", "/mount", "mount", False)
    collector = handle.crash_collector
    assert captured[pc.PREFIX_ENV] == str(collector.prefix)
    assert collector.pid == worker.pid
    worker.returncode = -signal.SIGSEGV
    supervisor.stop_worker(handle)
    report = json.loads(pc.Path(str(collector.prefix) + ".crash.json").read_text())
    assert report["signal"] == "SIGSEGV"
    assert not report["shutdown_requested"]
    assert not supervisor.handles


def test_worker_mode_aliases(monkeypatch):
    monkeypatch.delenv("AO_RUN_MODE", raising=False)
    assert is_mount_worker_mode("mount_worker")
    assert is_mount_worker_mode("macfuse_worker")
    assert not is_mount_worker_mode("gui")
    assert not is_mount_worker_mode(None)


def test_parent_broker_environment_is_forwarded(monkeypatch):
    import importlib

    autoortho_mod = importlib.import_module("autoortho")
    mount = autoortho_mod.AOMount.__new__(autoortho_mod.AOMount)
    mount.cfg = SimpleNamespace(
        autoortho=SimpleNamespace(
            http2_enabled=True,
            # One broker process: these tests follow its own start and fallback.
            provider_broker_processes=1,
            max_concurrent_downloads=32,
            http2_max_connections=8,
        )
    )
    mount._download_broker = None
    mount._download_broker_env = {}

    class FakeBroker:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.stopped = False

        def start(self):
            return None

        def client_environment(self):
            return {
                "AO_HTTP2_BROKER_ADDR": "tcp://127.0.0.1:1234",
                "AO_HTTP2_BROKER_TOKEN": "token",
            }

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(autoortho_mod, "HTTP2Broker", FakeBroker)
    mount.start_download_broker()

    assert mount._download_broker.kwargs["max_concurrency"] == 32
    assert mount._download_broker_env["AO_HTTP2_BROKER_TOKEN"] == "token"
    broker = mount._download_broker
    mount.stop_download_broker()
    assert broker.stopped is True


def test_parent_retries_broker_in_process_after_spawn_failure(monkeypatch):
    import importlib

    autoortho_mod = importlib.import_module("autoortho")
    mount = autoortho_mod.AOMount.__new__(autoortho_mod.AOMount)
    mount.cfg = SimpleNamespace(
        autoortho=SimpleNamespace(
            http2_enabled=True,
            # One broker process: these tests follow its own start and fallback.
            provider_broker_processes=1,
            max_concurrent_downloads=32,
            http2_max_connections=8,
        )
    )
    mount._download_broker = None
    mount._download_broker_env = {}
    created = []

    class FakeBroker:
        def __init__(self, in_process=False, **kwargs):
            self.in_process = in_process
            created.append(self)

        def start(self):
            if not self.in_process:
                raise autoortho_mod.HTTP2BrokerStartupError(
                    "spawn handshake failed"
                )

        def client_environment(self):
            return {
                "AO_HTTP2_BROKER_ADDR": "tcp://127.0.0.1:1234",
                "AO_HTTP2_BROKER_TOKEN": "token",
            }

        def stop(self):
            return None

    monkeypatch.setattr(autoortho_mod, "HTTP2Broker", FakeBroker)
    mount.start_download_broker()

    assert [broker.in_process for broker in created] == [False, True]
    assert mount._download_broker is created[1]


def test_windows_runtime_selects_fuse_library_before_import(
    monkeypatch, tmp_path
):
    import mount_worker

    libpath = tmp_path / "winfsp-x64.dll"
    libpath.touch()
    fake_mfusepy = SimpleNamespace(
        _libfuse_path=str(libpath),
        FUSE=object(),
    )
    fake_fuse_module = SimpleNamespace(
        AutoOrtho=object(),
        fuse_option_profiles_by_os=lambda *args: {},
    )
    monkeypatch.setattr(mount_worker, "system_type", "windows")
    autoortho_module = sys.modules.get("autoortho")
    if autoortho_module is not None:
        monkeypatch.setattr(
            autoortho_module,
            "winsetup",
            SimpleNamespace(
                find_win_libs=lambda: ("WinFSP", str(libpath))
            ),
            raising=False,
        )
    monkeypatch.setitem(
        sys.modules,
        "winsetup",
        SimpleNamespace(
            find_win_libs=lambda: ("WinFSP", str(libpath))
        ),
    )
    monkeypatch.setitem(sys.modules, "mfusepy", fake_mfusepy)
    monkeypatch.setitem(sys.modules, "autoortho_fuse", fake_fuse_module)

    _fuse, _ao, _options, systemtype = (
        mount_worker._runtime_for_platform()
    )

    assert systemtype == "WinFSP"
    assert os.environ["FUSE_LIBRARY_PATH"] == str(libpath.resolve())


def test_unmount_sceneries_unmounts_before_stopping_workers(monkeypatch):
    import importlib
    autoortho_mod = importlib.import_module("autoortho")
    monkeypatch.setattr(autoortho_mod, "system_type", "linux")

    aom = autoortho_mod.AOMount.__new__(autoortho_mod.AOMount)
    aom.cfg = SimpleNamespace(scenery_mounts=[])
    aom._active_mountpoints = ["/tmp/ao-mount"]
    aom.mounts_running = True

    calls = []

    def fake_unmount(mountpoint, force=False, wait_timeout=None):
        calls.append(("unmount", mountpoint, force, wait_timeout))
        return True

    def fake_stop_mount_workers(timeout=None):
        calls.append(("stop_workers", timeout))

    aom.unmount = fake_unmount
    aom.stop_mount_workers = fake_stop_mount_workers
    aom.stop_reporter = lambda: calls.append(("stop_reporter",))
    aom.stop_stats_manager = lambda: calls.append(("stop_stats",))
    aom.stop_log_server = lambda: calls.append(("stop_log",))

    assert autoortho_mod.AOMount.unmount_sceneries(aom) is True

    assert calls[0] == ("unmount", "/tmp/ao-mount", False, 8.0)
    assert calls[1] == ("stop_workers", 8.0)


def test_unmount_success_is_checked_after_workers_stop(monkeypatch):
    import importlib
    autoortho_mod = importlib.import_module("autoortho")
    monkeypatch.setattr(autoortho_mod, "system_type", "linux")

    aom = autoortho_mod.AOMount.__new__(autoortho_mod.AOMount)
    aom.cfg = SimpleNamespace(scenery_mounts=[])
    aom._active_mountpoints = ["/tmp/ao-mount"]
    aom.mounts_running = True
    mounted = {"value": True}

    aom.unmount = lambda *args, **kwargs: False
    aom.stop_mount_workers = lambda timeout=None: mounted.update(value=False)
    aom.stop_reporter = lambda: None
    aom.stop_stats_manager = lambda: None
    aom.stop_log_server = lambda: None
    aom._finish_performance_diagnostics = lambda: None
    monkeypatch.setattr(
        autoortho_mod,
        "safe_ismount",
        lambda path: mounted["value"],
    )

    assert autoortho_mod.AOMount.unmount_sceneries(aom) is True


def test_nonblocking_mount_reports_success(monkeypatch):
    import importlib
    autoortho_mod = importlib.import_module("autoortho")

    aom = autoortho_mod.AOMount.__new__(autoortho_mod.AOMount)
    aom.cfg = SimpleNamespace(
        scenery_mounts=[{"root": "/root", "mount": "/mount"}],
        fuse=SimpleNamespace(threading=True),
        xplane_custom_scenery_path="/xplane/Custom Scenery",
    )
    aom.mount_workers = []
    aom.mac_os_procs = []
    aom._active_mountpoints = []
    aom._ensure_parent_services = lambda: None
    handle = SimpleNamespace(process=SimpleNamespace(poll=lambda: None))
    aom._launch_scenery_worker = lambda *args: aom.mount_workers.append(handle)

    monkeypatch.setattr(
        autoortho_mod,
        "cleanup_stale_mount_folders",
        lambda path: None,
    )
    monkeypatch.setattr(autoortho_mod, "diagnose", lambda cfg: True)
    monkeypatch.setattr(autoortho_mod.time, "sleep", lambda seconds: None)

    assert aom.mount_sceneries(blocking=False) is True


def test_nonblocking_mount_cleans_up_failed_diagnostics(monkeypatch):
    import importlib
    autoortho_mod = importlib.import_module("autoortho")

    aom = autoortho_mod.AOMount.__new__(autoortho_mod.AOMount)
    aom.cfg = SimpleNamespace(
        scenery_mounts=[{"root": "/root", "mount": "/mount"}],
        fuse=SimpleNamespace(threading=True),
        xplane_custom_scenery_path="/xplane/Custom Scenery",
    )
    aom.mount_workers = []
    aom.mac_os_procs = []
    aom._active_mountpoints = []
    aom._ensure_parent_services = lambda: None
    handle = SimpleNamespace(process=SimpleNamespace(poll=lambda: None))
    aom._launch_scenery_worker = lambda *args: aom.mount_workers.append(handle)
    cleanup_calls = []
    aom.unmount_sceneries = (
        lambda force=False: cleanup_calls.append(force)
    )

    monkeypatch.setattr(
        autoortho_mod,
        "cleanup_stale_mount_folders",
        lambda path: None,
    )
    monkeypatch.setattr(autoortho_mod, "diagnose", lambda cfg: False)
    monkeypatch.setattr(autoortho_mod.time, "sleep", lambda seconds: None)

    assert aom.mount_sceneries(blocking=False) is False
    assert cleanup_calls == [True]


def test_provider_probe_failure_does_not_fail_healthy_mounts(monkeypatch):
    import importlib

    autoortho_mod = importlib.import_module("autoortho")
    cfg = SimpleNamespace(
        scenery_mounts=[{"root": "/root", "mount": "/mount"}]
    )
    monkeypatch.setattr(
        autoortho_mod.geocoder,
        "ip",
        lambda _value: SimpleNamespace(address="test"),
    )
    monkeypatch.setattr(
        autoortho_mod.os.path,
        "isdir",
        lambda path: path == "/mount/textures",
    )
    monkeypatch.setattr(autoortho_mod, "system_type", "windows")
    monkeypatch.setattr(autoortho_mod, "MAPTYPES", ["ARC"])
    monkeypatch.setattr(autoortho_mod.time, "sleep", lambda _seconds: None)

    class FailedProviderChunk:
        def __init__(self, *_args, **_kwargs):
            pass

        def get(self):
            return False

    monkeypatch.setitem(
        sys.modules,
        "getortho",
        SimpleNamespace(Chunk=FailedProviderChunk),
    )

    assert autoortho_mod.diagnose(cfg, mount_timeout=0.1) is True


def test_provider_probe_error_does_not_abort_start(monkeypatch):
    import importlib

    autoortho_mod = importlib.import_module("autoortho")
    cfg = SimpleNamespace(
        scenery_mounts=[{"root": "/root", "mount": "/mount"}]
    )
    monkeypatch.setattr(
        autoortho_mod.geocoder,
        "ip",
        lambda _value: SimpleNamespace(address="test"),
    )
    monkeypatch.setattr(
        autoortho_mod.os.path,
        "isdir",
        lambda path: path == "/mount/textures",
    )
    monkeypatch.setattr(autoortho_mod, "system_type", "windows")
    monkeypatch.setattr(
        autoortho_mod.os.path,
        "isdir",
        lambda path: path.replace("\\", "/") == "/mount/textures",
    )
    monkeypatch.setattr(autoortho_mod, "MAPTYPES", ["APPLE", "ARC"])
    monkeypatch.setattr(autoortho_mod.time, "sleep", lambda _seconds: None)
    checked = []

    class ProviderChunk:
        def __init__(self, _col, _row, maptype, *_args, **_kwargs):
            self.maptype = maptype

        def get(self):
            checked.append(self.maptype)
            if self.maptype == "APPLE":
                raise RuntimeError("Failed to retrieve Apple Maps token: 500")
            return True

    monkeypatch.setitem(
        sys.modules,
        "getortho",
        SimpleNamespace(Chunk=ProviderChunk),
    )

    assert autoortho_mod.diagnose(cfg, mount_timeout=0.1) is True
    assert checked == ["APPLE", "ARC"]


def test_mount_readiness_failure_remains_fatal(monkeypatch):
    import importlib

    autoortho_mod = importlib.import_module("autoortho")
    cfg = SimpleNamespace(
        scenery_mounts=[{"root": "/root", "mount": "/mount"}]
    )
    monkeypatch.setattr(
        autoortho_mod.geocoder,
        "ip",
        lambda _value: SimpleNamespace(address="test"),
    )
    monkeypatch.setattr(autoortho_mod.os.path, "isdir", lambda _path: False)
    monkeypatch.setattr(autoortho_mod, "system_type", "windows")
    monkeypatch.setattr(autoortho_mod, "MAPTYPES", [])
    monkeypatch.setattr(autoortho_mod.time, "sleep", lambda _seconds: None)

    assert autoortho_mod.diagnose(cfg, mount_timeout=0.01) is False


def test_hung_mount_probe_respects_global_deadline(monkeypatch):
    import importlib
    import time

    autoortho_mod = importlib.import_module("autoortho")
    cfg = SimpleNamespace(
        scenery_mounts=[{"root": "/root", "mount": "/mount"}]
    )
    release = threading.Event()
    monkeypatch.setattr(
        autoortho_mod.geocoder,
        "ip",
        lambda _value: SimpleNamespace(address="test"),
    )
    monkeypatch.setattr(
        autoortho_mod.os.path,
        "isdir",
        lambda _path: release.wait(5.0),
    )
    monkeypatch.setattr(autoortho_mod, "system_type", "windows")
    monkeypatch.setattr(autoortho_mod, "MAPTYPES", [])

    started = time.monotonic()
    try:
        assert autoortho_mod.diagnose(
            cfg, mount_timeout=0.05
        ) is False
        assert time.monotonic() - started < 0.5
    finally:
        release.set()


def test_sanitize_worker_pythonpath_removes_package_dir_and_keeps_others(tmp_path):
    import process_supervisor as ps

    repo = tmp_path / "repo"
    pkg = repo / "autoortho"
    other = tmp_path / "extra_libs"
    pkg.mkdir(parents=True)
    other.mkdir()

    env = {"PYTHONPATH": str(pkg)}
    ps.sanitize_worker_pythonpath(env, package_dir=pkg, cwd=repo)
    assert "PYTHONPATH" not in env

    env_multi = {"PYTHONPATH": os.pathsep.join([str(pkg), str(other), "autoortho"])}
    ps.sanitize_worker_pythonpath(env_multi, package_dir=pkg, cwd=repo)
    assert env_multi["PYTHONPATH"] == str(other)


def test_mount_worker_strips_shadowing_pythonpath_non_frozen(monkeypatch, tmp_path):
    import process_supervisor as ps

    monkeypatch.setattr(ps.Path, "home", classmethod(lambda cls: tmp_path))
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([str(ps._PACKAGE_DIR), str(other)]),
    )
    monkeypatch.setattr(ps, "_is_frozen", lambda: False)

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return DummyProcess()

    monkeypatch.setattr(ps.subprocess, "Popen", fake_popen)

    supervisor = AOProcessSupervisor()
    handle = supervisor.start_mount_worker("/ao/root", "/xp/z_ao", "z_ao", False)
    try:
        assert captured["cmd"][:3] == [sys.executable, "-m", "autoortho"]
        assert captured["kwargs"]["env"]["PYTHONPATH"] == str(other)
    finally:
        handle.process.returncode = 0
        supervisor.stop_all(timeout=0)


def test_mount_worker_subprocess_reaches_main_with_shadowing_pythonpath():
    import process_supervisor as ps

    env = os.environ.copy()
    env["AO_RUN_MODE"] = "mount_worker"
    env["PYTHONPATH"] = str(ps._PACKAGE_DIR)
    ps.sanitize_worker_pythonpath(env, package_dir=ps._PACKAGE_DIR, cwd=ps._REPO_ROOT)

    result = subprocess.run(
        [sys.executable, "-m", "autoortho", "--help"],
        cwd=str(ps._REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "--mountpoint" in result.stdout
    assert "--mounts-json" in result.stdout
    assert "autoortho.py was invoked directly" not in result.stderr


def test_dead_startup_worker_logs_exit_code_and_log_tail(caplog, tmp_path):
    import importlib
    import logging

    autoortho_mod = importlib.import_module("autoortho")
    log_file = tmp_path / "worker-z_ao.log"
    log_file.write_bytes(b"stale previous run output\n")
    offset = log_file.stat().st_size
    with open(log_file, "ab") as fp:
        fp.write(b"autoortho.py: error: unrecognized arguments: --root /x\n")

    proc = DummyProcess(pid=4242)
    proc.returncode = 2
    handle = WorkerHandle(
        process=proc,
        root="/ao/root",
        mountpoint="/xp/z_ao",
        volname="z_ao",
        log_path=log_file,
        log_start_offset=offset,
    )
    assert handle.read_log_tail() == "autoortho.py: error: unrecognized arguments: --root /x"

    mount = autoortho_mod.AOMount.__new__(autoortho_mod.AOMount)
    mount.mount_workers = [handle]

    with caplog.at_level(logging.ERROR):
        mount._log_dead_startup_workers()

    assert "exited during startup (code 2)" in caplog.text
    assert "unrecognized arguments: --root /x" in caplog.text
    assert "stale previous run output" not in caplog.text
