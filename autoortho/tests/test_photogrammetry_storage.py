from dataclasses import dataclass
import os
import sys

import pytest

from autoortho.photogrammetry import install
from autoortho.photogrammetry.protocol import State
from autoortho.photogrammetry.store import Full, Store


@dataclass
class Fixture:
    obj: bytes = b"OBJ8"
    dds: bytes = b"DDS "
    altitude: float = 21.
    triangles: int = 3


def tile(store, key=1, job=Fixture(), check=lambda: None):
    return store.write(type("Cell", (), {"lat": 10., "lon": 30.})(), key, 16, job,
                       "apt_rev", {"grid": [21]*9}, check)


def state(seq, active=(), pending=()):
    return State(seq, 1, seq+1, {r.key: r.asset for r in active}, {r.key: r.asset for r in pending}, {})


def test_ownership_across_two_catalogs_and_restart(tmp_path):
    with Store(tmp_path, 64 << 20, free_space=0) as s:
        with pytest.raises(install.SetupError):
            Store(tmp_path, 64 << 20)
        with pytest.raises(Full):
            tile(s)
        s.reconcile(state(0))
        first = tile(s)
        assert first == tile(s)
        assert s.verify(first.asset)
        s.offer(1, [first])
        s.release(first.asset)
        second = tile(s, 1, Fixture(b"replacement"))
        s.offer(2, [second])
        s.release(second.asset)
        s.trim(all_unused=True)
        assert len(s.records) == 2
        s.reconcile(state(2, [first], [second]))
        s.trim(all_unused=True)
        assert len(s.records) == 2
        s.reconcile(state(2, [first]))  # failed but still offered for retry
        s.trim(all_unused=True)
        assert len(s.records) == 2
        s.offer(3, [first])
        s.trim(all_unused=True)
        assert len(s.records) == 2
        s.reconcile(state(3, [first]))
        s.trim(all_unused=True)
        assert set(s.records) == {first.asset}
        other = tile(s, 4)
        s.release(other.asset)
    with Store(tmp_path, 128, free_space=0) as s:
        assert not s.reconciled
        s.trim(all_unused=True)
        assert len(s.records) == 2
        s.reconcile(state(0, [first]))
        s.trim()
        assert s.verify(first.asset) and not s.verify(other.asset)
        with pytest.raises(Full):
            tile(s, 5)
        s.reconcile(state(0))
        s.trim()
        assert not s.records


def test_staging_cancel_and_corruption(tmp_path):
    with Store(tmp_path, 32 << 20, free_space=0) as s:
        s.reconcile(state(0))
        used = s.used

        def cancel():
            raise InterruptedError()

        with pytest.raises(InterruptedError):
            tile(s, check=cancel)
        assert s.used == used and s.reserved == 0 and not list(s.tiles.iterdir())
        first = tile(s)
        p = s.folder(first.asset)
        (p / "mesh.obj").write_bytes(b"bad!")
        assert not s.verify(first.asset)
        with pytest.raises(Full):
            tile(s)
        assert p.is_dir()
        s.release(first.asset)
        s.trim()
        assert not p.exists()
        assert s.used == used
        s.free_space = 2**63
        with pytest.raises(Full):
            tile(s)


def test_foreign_files_left_alone(tmp_path):
    folder = tmp_path / "Output/AutoOrthoPhoto"
    folder.mkdir(parents=True)
    path = folder / "README.txt"
    path.write_text("private")
    with pytest.raises(install.SetupError):
        Store(tmp_path, 64 << 20)
    assert list(folder.iterdir()) == [path]
    assert path.read_text() == "private"


@pytest.mark.skipif(sys.platform != "win32" or not os.environ.get("AO_TEST_PHOTO_PLUGIN"),
                    reason="Windows plugin build needed")
def test_install_update_lock_and_uninstall(tmp_path, monkeypatch):
    import ctypes
    from ctypes import wintypes as w
    import subprocess

    root = tmp_path / "Sim ü"
    plugins = root / "Resources" / "plugins"
    plugins.mkdir(parents=True)
    (root / "X-Plane.exe").touch()
    other = plugins / "AutoOrtho"
    other.mkdir()
    (other / "existing.xpl").write_bytes(b"unrelated")
    monkeypatch.setenv("AO_PHOTO_PLUGIN", os.environ["AO_TEST_PHOTO_PLUGIN"])
    monkeypatch.setattr(install, "_running", lambda: False)
    assert install.status(root) == "missing"
    install.change(root)
    assert install.status(root) == "ready"
    path = plugins / install.NAME / install.LIB
    original = path.read_bytes()
    newer = tmp_path / "update.xpl"
    newer.write_bytes(original+b"next")
    monkeypatch.setenv("AO_PHOTO_PLUGIN", str(newer))
    assert install.status(root) == "update"
    create = ctypes.windll.kernel32.CreateFileW
    create.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    create.restype = w.HANDLE
    handle = create(str(path), 0x80000000, 1, None, 3, 128, None)
    assert handle != w.HANDLE(-1).value
    try:
        with pytest.raises(OSError):
            install.change(root)
        assert path.read_bytes() == original
    finally:
        ctypes.windll.kernel32.CloseHandle(w.HANDLE(handle))
    install.change(root)
    assert path.read_bytes() == newer.read_bytes()
    rogue = path.parent / "extra"
    rogue.touch()
    with pytest.raises(install.SetupError):
        install.change(root, remove=True)
    rogue.unlink()
    install.change(root, remove=True)
    assert install.status(root) == "missing"
    assert (other / "existing.xpl").read_bytes() == b"unrelated"
    # A junction must not redirect the operation to someone else's directory.
    dest = tmp_path / "other"
    dest.mkdir()
    subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                    "New-Item -ItemType Junction -Path $env:AOP_LINK -Target $env:AOP_DEST"],
                   env=dict(os.environ, AOP_LINK=str(plugins / install.NAME), AOP_DEST=str(dest),
                            PSModuleAnalysisCachePath=str(tmp_path / "ps-modules")),
                   check=True, capture_output=True)
    try:
        with pytest.raises(install.SetupError):
            install.change(root)
        assert not list(dest.iterdir())
    finally:
        (plugins / install.NAME).rmdir()


def test_staged_tamper_is_not_published(tmp_path):
    with Store(tmp_path, 16 << 20, free_space=0) as s:
        s.reconcile(state(0))
        def change_staged_output():
            for manifest in s.tiles.glob(".work-*/manifest.json"):
                if manifest.stat().st_size:
                    manifest.with_name("mesh.obj").write_bytes(b"replaced content")
        with pytest.raises(OSError, match="Staged mesh"):
            tile(s, check=change_staged_output)
        assert s.reserved == 0 and not s.records and not list(s.tiles.iterdir())


def test_high_water_reclaims_unprotected_revisions_only(tmp_path):
    with Store(tmp_path, 20 << 20, free_space=0) as s:
        s.reconcile(state(0))
        entries = []
        for i in range(12):
            r = tile(s, i, Fixture(bytes(1 << 20)))
            entries.append(r)
            s.release(r.asset)
        s.offer(1, entries[:3])
        s.reconcile(state(1, entries[:3]))
        s.limit = s.used
        before = s.used
        s.trim()
        assert s.used <= before*.8 and not s.draining
        assert all(s.verify(r.asset) for r in entries[:3])
        assert not s.verify(entries[3].asset)
        assert s.verify(entries[-1].asset)
        s.limit = 4 << 20
        with pytest.raises(Full):
            s.reserve(4096)
        assert s.draining and s.trimmed == 9
        assert all(s.verify(r.asset) for r in entries[:3])
        s.offer(2, [])
        s.reconcile(state(2))
        s.trim()
        assert not s.draining and s.used <= s.limit*.8 and len(s.records) == 1
        s.trim(all_unused=True)
        assert not s.draining and not s.records
