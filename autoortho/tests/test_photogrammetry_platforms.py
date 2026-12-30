"""Install and start contracts with a scratch simulator root and no provider."""
import os
import struct
from types import SimpleNamespace
import subprocess
import sys

import pytest

from autoortho.photogrammetry import buildings, install


@pytest.mark.skipif(os.name != "posix", reason="POSIX plugin uses flock, Windows uses kernel events")
def test_only_an_exclusive_live_start_signal_is_accepted(tmp_path):
    import fcntl

    token = bytes(range(16))
    directory = tmp_path/"Output"/install.NAME
    directory.mkdir(parents=True)
    path = directory/f"start-{token.hex()}.lock"

    def phase():
        return buildings.phase(token, tmp_path)

    assert phase() == buildings.OFF
    path.write_bytes(b"S")
    assert phase() == buildings.OFF
    with path.open("rb") as reader:
        fcntl.flock(reader, fcntl.LOCK_SH)
        assert phase() == buildings.OFF
    # A separate process owns the lock. Exit without removing the signal.
    script = """
import fcntl, sys
with open(sys.argv[1], "r+b", buffering=0) as out:
    fcntl.flock(out, fcntl.LOCK_EX | fcntl.LOCK_NB)
    for value in (b"S", b"L", b"?", b"", b"S"):
        out.seek(0)
        out.write(value)
        out.truncate()
        print("ready", flush=True)
        if not sys.stdin.readline():
            break
"""
    with subprocess.Popen([sys.executable, "-c", script, path], text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        for expected in (buildings.STARTING, buildings.LOCKED, buildings.OFF, buildings.OFF, buildings.STARTING):
            assert child.stdout.readline().strip() == "ready"
            assert phase() == expected
            assert buildings.phase(b"x"*16, tmp_path) == buildings.OFF
            print("next", file=child.stdin, flush=True)
        assert child.wait(5) == 0
    assert phase() == buildings.OFF

    other = path.rename(directory/"other")
    with other.open("rb") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        path.symlink_to(other)
        assert phase() == buildings.OFF
        path.unlink()
        path.hardlink_to(other)
        assert phase() == buildings.OFF
        path.unlink()
    os.mkfifo(path)
    assert phase() == buildings.OFF


def _image(platform):
    data = bytearray(2048)
    if platform == "win32":
        data[:2] = b"MZ"
        struct.pack_into("<I", data, 60, 128)
        data[128:134] = b"PE\0\0\x64\x86"
    elif platform == "linux":
        data[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<HH", data, 16, 3, 62)
    else:
        struct.pack_into(">II", data, 0, 0xcafebabe, 2)
        for i, cpu in enumerate((0x01000007, 0x0100000c)):
            offset = 512*(i+1)
            struct.pack_into(">5I", data, 8+20*i, cpu, 0, offset, 512, 9)
            struct.pack_into("<4I", data, offset, 0xfeedfacf, cpu, 0, 8)
    return data + install.OWNER.encode() + b"XPluginStart"


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_plugin_matches_platform_and_architecture(platform):
    assert install._matches_platform(_image(platform), platform)
    for other in {"win32", "linux", "darwin"}-{platform}:
        assert not install._matches_platform(_image(other), platform)
    bad = _image(platform)
    if platform == "win32":
        bad[132] = 0
    elif platform == "linux":
        bad[18] = 3
    else:
        bad[31] = 7  # Duplicate Intel slice.
    assert not install._matches_platform(bad, platform)


@pytest.mark.parametrize("name", ["X-Plane.exe", "X-Plane", "X-Plane-x86_64", "X-Plane-ARM64"])
def test_running_simulator_blocks_changes(tmp_path, monkeypatch, name):
    import psutil
    monkeypatch.setattr(psutil, "process_iter", lambda *a, **kw: [SimpleNamespace(info={"name": name})])
    assert install._running()
    root = tmp_path/"Mixed CASE"
    (root/"Resources/plugins").mkdir(parents=True)
    binary = root/{"win32": "X-Plane.exe", "linux": "X-Plane-x86_64",
                   "darwin": "X-Plane.app/Contents/MacOS/X-Plane"}[sys.platform]
    binary.parent.mkdir(exist_ok=True, parents=True)
    binary.touch()
    with pytest.raises(install.SetupError, match="Close X-Plane"):
        install.change(root)
    assert not list((root/"Resources/plugins").iterdir())


def test_catalog_endpoint_and_installer_advance_together(tmp_path, monkeypatch):
    from autoortho.photogrammetry import protocol, supervisor

    root = tmp_path/"sim"
    (root/"Resources/plugins").mkdir(parents=True)
    executable = root/install.EXECUTABLE
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.touch()
    source = tmp_path/"plugin.xpl"
    monkeypatch.setenv("AO_PHOTO_PLUGIN", str(source))
    monkeypatch.setattr(install, "_running", lambda: False)
    source.write_bytes(_image(sys.platform))
    with monkeypatch.context() as old:
        old.setattr(install, "VERSION", 1)
        install.change(root)
    assert install.status(root) == "update"  # Same hash, incompatible marker.
    assert protocol.VERSION == install.VERSION == 2
    assert protocol.ENDPOINT_MAGIC == b"APE2"
    assert protocol.catalog(bytes(16), 1, 1, protocol.HOLD, ())[:4] == b"APC2"

    cfg = SimpleNamespace(paths=SimpleNamespace(xplane_path=str(root)),
                          photogrammetry=supervisor.Options(enabled=True))
    mount = SimpleNamespace(cfg=cfg, mount_workers=())

    def refused():
        assert supervisor.prepare(mount) is None
        assert supervisor.status()["message"] == "Install or update the X-Plane plugin in Settings."

    refused()
    source.write_bytes(_image(sys.platform)+b"new")
    install.change(root)
    assert (root/"Resources/plugins"/install.NAME/install.LIB).read_bytes() == source.read_bytes()
    assert install.status(root) == "ready"
    with monkeypatch.context() as old:
        old.setattr(install, "VERSION", 1)
        refused()


def test_native_install_rejects_wrong_plugin_and_modified_contents(tmp_path, monkeypatch):
    root = tmp_path/"Sim ü"
    plugins = root/"Resources/plugins"
    plugins.mkdir(parents=True)
    binary = root/{"win32": "X-Plane.exe", "linux": "X-Plane-x86_64",
                   "darwin": "X-Plane.app/Contents/MacOS/X-Plane"}[sys.platform]
    binary.parent.mkdir(exist_ok=True, parents=True)
    binary.touch()
    source = tmp_path/"local.xpl"
    monkeypatch.setenv("AO_PHOTO_PLUGIN", str(source))
    monkeypatch.setattr(install, "_running", lambda: False)
    assert install.xplane_root(root) == root.resolve()
    source.write_bytes(_image("win32" if sys.platform != "win32" else "linux"))
    with pytest.raises(install.SetupError):
        install.change(root)
    assert not list(plugins.iterdir())
    source.write_bytes(_image(sys.platform))
    install.change(root)
    assert install.status(root) == "ready"
    folder = {"win32": "win_x64", "linux": "lin_x64", "darwin": "mac_x64"}[sys.platform]
    plugin = plugins/"AutoOrthoPhoto"/folder/"AutoOrthoPhoto.xpl"
    assert plugin.read_bytes() == source.read_bytes()
    if os.name == "posix":
        assert os.access(plugin, os.X_OK)
    source.write_bytes(source.read_bytes()+b"update")
    assert install.status(root) == "update"
    install.change(root)
    assert plugin.read_bytes() == source.read_bytes()
    plugin.write_bytes(plugin.read_bytes()+b"foreign")
    with pytest.raises(install.SetupError, match="modified"):
        install.change(root, remove=True)
    assert plugin.read_bytes().endswith(b"foreign")
    plugin.write_bytes(source.read_bytes())
    install.change(root, remove=True)
    assert install.status(root) == "missing"


def test_exclusive_workspace_lease_and_release(tmp_path):
    from autoortho.photogrammetry.cache_paths import lock_file
    path = tmp_path/"worker.lock"
    with lock_file(path):
        with pytest.raises(install.SetupError, match="Another worker"):
            lock_file(path, create=False)
    with lock_file(path, create=False):
        assert path.is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX mount table, Windows checks GetDriveTypeW")
@pytest.mark.parametrize("kind", ["nfs4", "cifs", "fuse.sshfs", "smbfs", "afpfs", "webdav"])
def test_network_drive_inside_a_local_volume(tmp_path, monkeypatch, kind):
    import psutil
    from autoortho.photogrammetry.cache_paths import local_directory

    local = SimpleNamespace(mountpoint="/", fstype="ext4", device="/dev/root")
    remote = SimpleNamespace(mountpoint=str(tmp_path/"Remote"), fstype=kind, device="server")
    monkeypatch.setattr(psutil, "disk_partitions", lambda all: [remote, local])
    (tmp_path/"Remote").mkdir()
    with pytest.raises(install.SetupError, match="local drive"):
        local_directory(tmp_path/"Remote"/"photogrammetry")
    assert local_directory(tmp_path/"RemoteTwo") == tmp_path/"RemoteTwo"


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"), reason="Requires the compiled SDK host")
def test_installed_plugin_and_reader_agree_on_startup(tmp_path, monkeypatch):
    import time
    from autoortho.photogrammetry import protocol
    from tools.photogrammetry.host import Host

    root = tmp_path/"Mixed Case ü"
    (root/"Resources/plugins").mkdir(parents=True)
    executable = root/install.EXECUTABLE
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.touch()
    monkeypatch.setattr(install, "_running", lambda: False)
    monkeypatch.setenv("AO_PHOTO_PLUGIN", os.environ["AO_TEST_PHOTO_PLUGIN"])
    install.change(root)
    assert install.status(root) == "ready"

    token = os.urandom(16)

    def expect(value):
        deadline = time.monotonic()+3
        while buildings.phase(token, root) != value:
            assert time.monotonic() < deadline
            time.sleep(.01)

    with Host(root, menu=True) as host:
        protocol.atomic(host.base/"endpoint.bin", protocol.ENDPOINT.pack(protocol.ENDPOINT_MAGIC, token, 27000, os.getpid()))
        expect(buildings.STARTING)
        host.plugin.XPluginReceiveMessage(0, 102, None)
        expect(buildings.LOCKED)
    expect(buildings.OFF)
    install.change(root, remove=True)
    assert install.status(root) == "missing"


@pytest.mark.parametrize("frozen", [False, True])
def test_children_always_enter_worker_mode(monkeypatch, frozen):
    from autoortho.photogrammetry import workshop
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: (args, kw))
    args, kwargs = workshop.launch({"PYTHONPATH": "Mixed Case", "AO_PHOTO_XPLANE": "Sim Ü"})
    assert args == ([sys.executable] if frozen else
                    [sys.executable, "-m", "autoortho.photogrammetry.worker"])
    assert kwargs["env"]["AO_RUN_MODE"] == "photogrammetry"
    assert kwargs["env"]["PYTHONPATH"].split(os.pathsep)[-1] == "Mixed Case"
    assert kwargs["env"]["AO_PHOTO_XPLANE"] == "Sim Ü"
    assert kwargs["close_fds"]
    if os.name == "nt":
        assert kwargs["creationflags"] & subprocess.BELOW_NORMAL_PRIORITY_CLASS
    else:
        assert not kwargs["creationflags"]
