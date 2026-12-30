from dataclasses import dataclass
import os
import sys
import threading

import pytest

from autoortho.photogrammetry import install
from autoortho.photogrammetry.protocol import State
from autoortho.photogrammetry.store import Full, Store


@dataclass
class Fixture:
    obj: bytes = b"OBJ8\nPOINT_COUNTS 3 0 0 3\n"
    dds: bytes = b"DDS "
    altitude: float = 21.
    triangles: int = 3


def mesh(text, points=3):
    """A file that starts as a real one does."""
    return Fixture(b"OBJ8\nPOINT_COUNTS %d 0 0 3\n" % points+text)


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
        second = tile(s, 1, mesh(b"replacement"))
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


def test_a_model_counts_as_much_as_it_takes_on_the_graphics_card(tmp_path):
    """The text file is twice as large. Counted like that, 8 GB were 5.5."""
    with Store(tmp_path, 64 << 20, free_space=0) as s:
        s.reconcile(state(0))
        row = tile(s, 1, mesh(b"text "*50000, points=2000))
        assert row.geometry == 32*2000+4*3 and row.weight == row.geometry+4
        s.release(row.asset)
    with Store(tmp_path, 64 << 20, free_space=0) as s:  # Also a file from an earlier session.
        assert s.records[row.asset].row == row


def test_two_threads_deleting_old_models_never_fail_a_new_one(tmp_path, monkeypatch):
    """The first ten seconds of a flight, with models left from the last one."""
    from autoortho.photogrammetry import store as module
    with Store(tmp_path, 256 << 20, free_space=0) as s:
        s.reconcile(state(0))
        for i in range(8):
            tile(s, i, mesh(b"old%d" % i))
    entered, go = threading.Event(), threading.Event()
    remove = module._remove

    def slow(folder):
        if threading.current_thread() is not threading.main_thread():
            entered.set()
            assert go.wait(10)
        remove(folder)

    monkeypatch.setattr(module, "_remove", slow)
    with Store(tmp_path, 256 << 20, free_space=0) as s:
        s.reconcile(state(0))
        thread = threading.Thread(target=s.trim)
        thread.start()
        try:
            assert entered.wait(10)
            # The folder of the first old model is gone, its record is not.
            fresh = tile(s, 100, mesh(b"hotel"))
            s.trim(1)
            assert s.verify(fresh.asset)
        finally:
            go.set()
            thread.join()
        s.trim()
        assert set(s.records) == {fresh.asset} and not s.removing and not s.retired
        assert s.used == module.CONTROL + s.records[fresh.asset].size


def test_partial_trim_stays_in_staging_and_does_not_block_restart(tmp_path, monkeypatch):
    from pathlib import Path
    from autoortho.photogrammetry.store import CONTROL
    unlink = Path.unlink

    def locked(path, *args, **kwargs):
        if path.name == "texture.dds" and path.parent.name.startswith(".work-"):
            assert not (path.parent/"mesh.obj").exists()
            raise PermissionError("read-only texture")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked)
        with Store(tmp_path, 64 << 20, free_space=0) as s:
            s.reconcile(state(0))
            old, good = tile(s), tile(s, 2)
            before = s.used
            s.release(old.asset)
            s.trim(all_unused=True)
            assert not s.folder(old.asset).exists() and old.asset not in s.records
            assert s.used == before and not s.removing and s.verify(good.asset)
            trash, = s.tiles.glob(".work-*")
        with Store(tmp_path, 64 << 20, free_space=0) as s:
            assert s.verify(good.asset) and trash.exists()
            assert s.used > CONTROL+s.records[good.asset].size
            s.reconcile(state(0, [good]))
            assert tile(s) == old  # Its old partial deletion cannot block publication.
    with Store(tmp_path, 64 << 20, free_space=0) as s:
        assert not trash.exists() and s.verify(good.asset) and s.verify(old.asset)
        assert s.used == before


@pytest.mark.parametrize("damage", ["short", "missing", "audit"])
def test_restart_keeps_bad_active_model_pinned_but_skips_its_row(tmp_path, monkeypatch, damage):
    from contextlib import closing
    from types import SimpleNamespace
    from autoortho.photogrammetry.session import Session

    with Store(tmp_path, 64 << 20, free_space=0) as s:
        s.reconcile(state(0))
        bad, good = tile(s), tile(s, 2)
        folder = s.folder(bad.asset)
        if damage == "missing":
            (folder/"mesh.obj").unlink()  # A partial trim left by an earlier version.
        else:
            (folder/"texture.dds").write_bytes(b"x")

    with closing(Session(tmp_path, ())) as session:
        if damage == "audit":
            session.builder.damaged.put(bad.asset)
            session._collect()
        snapshot = state(0, [bad, good])
        monkeypatch.setattr(State, "read", lambda *args: snapshot)
        session.view = SimpleNamespace(epoch=1, snapshot=1, applied=0, active=2, pending=0, failures=0)
        session._state(10.)
        assert session.joins.earned == good.weight
        assert session.demand.ready == {good.key: good}
        session.store.trim(all_unused=True)
        assert folder.exists() and session.store.verify(good.asset)
        session.store.reconcile(state(0, [good]))
        session.store.trim()
        assert not folder.exists() and session.store.verify(good.asset)


def test_unknown_file_in_an_old_model_does_not_fail_a_new_one(tmp_path):
    with Store(tmp_path, 64 << 20, free_space=0) as s:
        s.reconcile(state(0))
        old = tile(s)
        note = s.folder(old.asset) / "note.txt"
        note.write_text("private")
        s.release(old.asset)
        s.retired.add(old.asset)
        s.trim()
        s.draining = True
        assert s.verify(tile(s, 2).asset)
        assert note.read_text() == "private"


def test_locked_cancelled_staging_stays_charged_until_removed(tmp_path, monkeypatch):
    from pathlib import Path
    unlink = Path.unlink

    def locked(path, *args, **kwargs):
        if path.name == "mesh.obj" and path.parent.name.startswith(".work-"):
            raise PermissionError("busy")
        return unlink(path, *args, **kwargs)

    def cancel():
        raise InterruptedError("cancelled")

    with Store(tmp_path, 64 << 20, free_space=0) as s:
        s.reconcile(state(0))
        before = s.used
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", locked)
            with pytest.raises(InterruptedError, match="cancelled"):
                tile(s, check=cancel)
            assert not s.records and not s.reserved and s.used > before
        s.trim()
        assert s.used == before and not list(s.tiles.iterdir())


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


def test_incomplete_folder_without_an_identifiable_manifest_is_left_alone(tmp_path):
    with Store(tmp_path, 64 << 20, free_space=0) as s:
        folder = s.folder(bytes(16))
        folder.mkdir()
        unknown = folder/"texture.dds"
        unknown.write_bytes(b"private")
    with Store(tmp_path, 64 << 20, free_space=0) as s:
        s.reconcile(state(0))
        s.trim(all_unused=True)
        assert unknown.read_bytes() == b"private"
        assert s.verify(tile(s).asset)


def test_occupied_asset_after_restart_is_not_a_full_drive(tmp_path):
    with Store(tmp_path, 64 << 20, free_space=0) as s:
        s.reconcile(state(0))
        row = tile(s)
        s.release(row.asset)
        manifest = s.folder(row.asset) / "manifest.json"
        manifest.write_bytes(b"{}")
    with Store(tmp_path, 64 << 20, free_space=0) as s:
        s.reconcile(state(0))
        s.trim(all_unused=True)
        assert row.asset not in s.records
        with pytest.raises(FileExistsError, match=manifest.parent.name):
            tile(s)
        assert manifest.read_bytes() == b"{}"
        assert not s.reserved and not s.draining and not s._publishing
        assert s.verify(tile(s, key=2).asset)


def test_foreign_files_left_alone(tmp_path):
    folder = tmp_path / "Output/AutoOrthoPhoto"
    folder.mkdir(parents=True)
    path = folder / "README.txt"
    path.write_text("private")
    with pytest.raises(install.SetupError):
        Store(tmp_path, 64 << 20)
    assert list(folder.iterdir()) == [path]
    assert path.read_text() == "private"


@pytest.mark.skipif(not os.environ.get("AO_TEST_PHOTO_PLUGIN"),
                    reason="Plugin build needed")
def test_install_update_lock_and_uninstall(tmp_path, monkeypatch):
    import ctypes
    from ctypes import wintypes as w
    import subprocess

    root = tmp_path / "Sim ü"
    plugins = root / "Resources" / "plugins"
    plugins.mkdir(parents=True)
    (root / install.EXECUTABLE).parent.mkdir(parents=True, exist_ok=True)
    (root / install.EXECUTABLE).touch()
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
    if sys.platform == "win32":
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
    else:
        monkeypatch.setattr(install, "_running", lambda: True)
        with pytest.raises(install.SetupError, match="Close X-Plane"):
            install.change(root)
        assert path.read_bytes() == original
        monkeypatch.setattr(install, "_running", lambda: False)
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
    # A junction or symlink must not redirect the operation to another directory.
    dest = tmp_path / "other"
    dest.mkdir()
    if sys.platform == "win32":
        subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                        "New-Item -ItemType Junction -Path $env:AOP_LINK -Target $env:AOP_DEST"],
                       env=dict(os.environ, AOP_LINK=str(plugins / install.NAME), AOP_DEST=str(dest),
                                PSModuleAnalysisCachePath=str(tmp_path / "ps-modules")),
                       check=True, capture_output=True)
    else:
        (plugins / install.NAME).symlink_to(dest, target_is_directory=True)
    try:
        with pytest.raises(install.SetupError):
            install.change(root)
        assert not list(dest.iterdir())
    finally:
        if sys.platform == "win32":
            (plugins / install.NAME).rmdir()
        else:
            (plugins / install.NAME).unlink()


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
            r = tile(s, i, mesh(bytes(1 << 20)))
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


def test_restored_elevation_and_deep_revision_match_published_metadata(tmp_path):
    from autoortho.photogrammetry.builder import CONVERSION_VERSION
    from autoortho.photogrammetry.geo import Cell
    cell = Cell.at(19.43544, -99.08530)
    profile = bytes(i % 90 for i in range(225))
    info = dict(grid=cell.key, epoch=33, version=CONVERSION_VERSION, ground_dm=profile.hex(),
                level19_children=4, level20_children=3, level21_children=5, level22_children=2)
    with Store(tmp_path, 64 << 20, free_space=0) as s:
        s.reconcile(state(0))
        row = s.write(cell, int(cell.key, 16), 18, Fixture(), "test", info)
        assert s.records[row.asset].displayed_level == 22
        s.offer(1, [row])
        s.release(row.asset)
        assert s.verify(row.asset)
    with Store(tmp_path, 64 << 20, free_space=0) as restored:
        saved = restored.records[row.asset]
        assert saved.source_epoch == 33 and saved.lift == profile
        assert saved.version == CONVERSION_VERSION and saved.displayed_level == 22
        assert restored.verify(row.asset)


def test_a_write_can_use_the_space_reclaimed_by_one_bounded_pass(tmp_path):
    with Store(tmp_path, 32 << 20, free_space=0) as s:
        s.reconcile(state(0))
        live = tile(s, 1, mesh(bytes(12 << 20)))
        s.offer(1, [live])
        s.reconcile(state(1, [live]))
        s.release(live.asset)
        for i in range(2, 42):
            s.release(tile(s, i).asset)
        s.limit = int(s.used/.951)
        # The first 24 old files free less than five percent of the
        # workspace. The next model still fits while collection continues.
        s.reserve(4096)
        assert s.trimmed == 24 and s.draining
        assert s.used+s.reserved < .95*s.limit and s.verify(live.asset)
        s.release_space(4096)


def test_reclamation_begins_before_a_burst_can_reach_the_write_ceiling(tmp_path):
    with Store(tmp_path, 32 << 20, free_space=0) as s:
        s.reconcile(state(0))
        for i in range(5):
            s.release(tile(s, i, mesh(bytes(1 << 20))).asset)
        s.limit = int(s.used/.91)
        s.trim()
        assert s.trimmed and s.used <= .8*s.limit


def test_a_pinned_city_at_ninety_percent_can_still_stage_its_replacement(tmp_path):
    with Store(tmp_path, 32 << 20, free_space=0) as s:
        s.reconcile(state(0))
        live = tile(s, 1, mesh(bytes(9 << 20)))
        old = tile(s, 2, mesh(bytes(1 << 20)))
        s.release(old.asset)
        s.offer(1, [live])
        s.reconcile(state(1, [live]))
        s.release(live.asset)
        # At the high water mark trim every free file, leaving just below
        # 90 percent pinned. The 80 percent target can never be reached.
        s.limit = int((s.used-s.records[old.asset].size)/.899)
        s.trim()
        assert set(s.records) == {live.asset}
        successor = tile(s, 1, mesh(bytes(64 << 10)))
        s.offer(2, [successor])
        s.release(successor.asset)
        s.trim()
        assert s.verify(live.asset) and s.verify(successor.asset)
        s.reconcile(state(2, [successor]))
        s.trim(all_unused=True)
        assert set(s.records) == {successor.asset}


def test_an_exchange_alone_can_use_the_last_reservation(tmp_path):
    with Store(tmp_path, 32 << 20, free_space=0) as s:
        s.reconcile(state(0))
        live = tile(s, 1, mesh(bytes(10 << 20)))
        s.offer(1, [live])
        s.release(live.asset)
        s.reconcile(state(1, [live]))
        s.limit = int(s.used/.949)
        s.exchanges = {(1, 16)}
        s.reserve(96 << 10)  # The builder's check, before the publication.
        s.release_space(96 << 10)
        with pytest.raises(Full):
            tile(s, 2, mesh(bytes(96 << 10)))
        next_row = tile(s, 1, mesh(bytes(96 << 10)))
        assert s.used <= s.limit and s.verify(next_row.asset) and s.verify(live.asset)
        with pytest.raises(Full):
            tile(s, 1, mesh(bytes(2 << 20)))


def test_only_a_complete_ownership_report_can_release_earlier_offers(tmp_path):
    """A dropped failure notice cannot evict a model the plugin can still use."""
    from autoortho.photogrammetry import protocol as wire
    import zlib

    token = bytes(16)
    with Store(tmp_path, 64 << 20, free_space=0) as store:
        store.reconcile(state(0))
        rows = [tile(store, k, mesh(bytes([k]))) for k in range(1, 6)]
        store.offer(1, rows)
        for r in rows:
            store.release(r.asset)
        store.offer(2, [rows[-1]])  # Failed callback, still eligible for retry.
        path = tmp_path/"state.bin"
        statuses = wire.ACTIVE, wire.WAITING, wire.WARMING, wire.PENDING
        keys = (1, 2, 1, 3)
        body = b"".join(wire.STATE.pack(k, r.asset, s) for k, r, s in zip(keys, rows, statuses))
        packet = wire.HEADER.pack(b"APS1", token, 2, 1, 3, 4, zlib.crc32(body))+body
        path.write_bytes(packet[:-1])
        with pytest.raises(ValueError):
            wire.State.read(path, token)
        assert store.pins() == {r.asset for r in rows}
        path.write_bytes(packet)
        report = wire.State.read(path, token)
        assert not report.failed and report.waiting == {2}
        assert report.pinned == {r.asset for r in rows[:-1]}
        store.reconcile(report)
        store.trim(all_unused=True)
        assert set(store.records) == {r.asset for r in rows}
        store.offer(3, [])
        store.reconcile(state(3))
        store.trim(all_unused=True)
        assert not store.records
