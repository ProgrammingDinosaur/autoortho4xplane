"""A saved 3D allowance shares the persistent target, never the session quota."""
import os
from types import SimpleNamespace
import threading

import pytest

from autoortho import cache_budget as budget, guards
from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
from autoortho.photogrammetry import cache_index as db
from autoortho.photogrammetry.options import Options
from autoortho.ui.services.storage_service import StorageService
from autoortho.utils import cache_cleanup as cleanup

GIB = budget.GIB


@pytest.mark.parametrize("total,photo", [(0, 0), (1, 0), (30, 0), (30, 5), (35, 5), (2, 1), (500, 499)])
@pytest.mark.parametrize("pct", (0, 10, 80, 90, 100))
def test_budget_matches_manager_without_double_reservation(tmp_path, total, photo, pct):
    split = budget.split_budget(total*GIB, photo*GIB, pct)
    assert split.dds+split.jpeg+split.photo == total*GIB
    assert split.dds == (total-photo)*GIB*min(90, max(10, pct))//100
    manager = DiskBudgetManager(str(tmp_path), split.imagery >> 20, dds_budget_pct=pct)
    assert manager._dds_budget == split.dds and manager._jpeg_budget == split.jpeg
    assert not list(tmp_path.iterdir())


def test_configuration_migration_does_not_borrow_or_change_workspace(tmp_path):
    legacy = {"cache": {"file_cache_size": "30"}}
    assert budget.from_config(legacy) == budget.split_budget(30*GIB)
    legacy["photogrammetry"] = {"cache_gb": 5, "storage_gb": 12, "quality": "high"}
    legacy["autoortho"] = {"disk_budget_enabled": "False"}
    reserved = budget.from_config(legacy)
    assert reserved.imagery == 25*GIB and reserved.photo == 5*GIB and not reserved.managed
    options = Options.read(legacy["photogrammetry"]).effective()
    assert options.storage_gb == 12 and options.cache_gb == 5
    assert reserved.generation(tmp_path) == budget.from_config(legacy).generation(tmp_path)
    assert reserved.generation(tmp_path) != reserved.generation(tmp_path/"other")
    for value in ("junk", 30, 31, -1, 2.5):
        legacy["photogrammetry"]["cache_gb"] = value
        invalid = budget.from_config(legacy)
        assert invalid.problem and not invalid.photo and invalid.imagery == 30*GIB
    with pytest.raises(ValueError):
        budget.split_budget(GIB, GIB)
    assert not list(tmp_path.iterdir())


def test_guards_charge_devices_and_reservations_once(tmp_path, monkeypatch):
    cost = SimpleNamespace(cache_bytes_per_hour=GIB)
    work = guards.PhotoDisk(5*GIB, disk=GIB, reserved=GIB, output="sim", limit=8*GIB, used=3*GIB)
    # 25 - 10 imagery, 5 - 1 saved 3D, 8 - 3 session.
    assert work.growth(30*GIB, 11*GIB, True) == (24*GIB, 0)
    assert work.growth(30*GIB, 11*GIB, False) == (19*GIB, 5*GIB)
    free = {str(tmp_path): 22*GIB, "sim": 9*GIB}
    monkeypatch.setattr(guards, "free_bytes", lambda p: free[str(p)])
    monkeypatch.setattr(guards, "_device", lambda p: 1)
    assert guards.check_disk(tmp_path, cost, 30, 11*GIB, photo=work).level == guards.Level.WARN
    monkeypatch.setattr(guards, "_device", lambda p: 1 if p == "sim" else 2)
    assert guards.check_disk(tmp_path, cost, 30, 11*GIB, photo=work).level == guards.Level.OK
    free["sim"] = GIB
    failed = guards.check_disk(tmp_path, cost, 30, 11*GIB, photo=work)
    assert failed.level == guards.Level.BAD and "session" in failed.message
    assert failed.fix is None


def test_storage_and_clean_jpeg_leave_private_namespace_alone(tmp_path, monkeypatch):
    calls = []
    controller = SimpleNamespace(
        clean_jpegs_only=lambda path, **kw: (True, "jpeg", False),
        clean_cache=lambda path, amount, **kw: (calls.append((amount, kw["delete_imagery"])) or True, "ok", False))
    split = budget.split_budget(30*GIB, 5*GIB)
    cache = str(tmp_path)
    options = dict(cancel_event=threading.Event(), progress=lambda message: None)
    assert not StorageService().inspect(cache).value.used_bytes
    assert not os.listdir(cache)
    with db.Catalog(tmp_path, create=True, write=True) as index:
        dbpath = index.layout.db
        overhead = index.totals().overhead
        assert dbpath.exists() and overhead > 0
        (tmp_path/"own.txt").write_bytes(b"other")
        (index.layout.root/"not-a-model.jpg").write_bytes(b"foreign")
        dds = tmp_path/"dds_cache"/"+20+040"/"+24+049"/"BI"
        dds.mkdir(parents=True)
        (dds/"1_2_z16.dds").write_bytes(b"texture")
        (tmp_path/"chunks").mkdir()
        (tmp_path/"chunks"/"+20+040.sqlite").write_bytes(b"1234")
        summary = StorageService().inspect(cache).value
        assert (summary.dds, summary.jpeg, summary.other) == (7, 4, 5)
        assert summary.used_bytes == summary.saved.disk+16 == summary.managed+5
        assert summary.saved.root == index.layout.identity
        assert cleanup.maintain(controller, cache, cleanup.Scope.JPEG, split, **options)[0]
        assert cleanup.maintain(controller, cache, cleanup.Scope.IMAGERY, split, **options)[0]
        cleanup.delete_all_cache_contents(cache)
        assert dbpath.exists() and (index.layout.root/"not-a-model.jpg").is_file()
        assert (tmp_path/"own.txt").read_bytes() == b"other"
        assert calls == [(25, True)]
    monkeypatch.setattr(cleanup, "require_stopped", lambda: None)
    assert cleanup.maintain(controller, cache, cleanup.Scope.TRIM, split, **options)[0]
    assert calls[-1] == (25, False)
    assert cleanup.maintain(controller, cache, "trim", budget.split_budget(0), **options)[0]
    assert calls[-1] == (0, False)
    with pytest.raises(ValueError):
        cleanup.maintain(controller, cache, cleanup.Scope.ALL, split, **options)
    assert dbpath.exists()
    monkeypatch.setattr(cleanup, "require_stopped", lambda: (_ for _ in ()).throw(RuntimeError("Still running")))
    with pytest.raises(RuntimeError, match="Still running"):
        cleanup.maintain(controller, cache, cleanup.Scope.PHOTO, split, reviewed=db.preview(cache), **options)


def test_camera_session_budget_and_saved_toggle_are_independent():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from autoortho.ui.widgets.photogrammetry import PhotoSettings
    app = QApplication.instance() or QApplication([])
    widget = PhotoSettings({"storage_gb": 9}, lambda: "", lambda: False)
    widget.set_cache_total(30)
    initial = dict(widget.snapshot())
    assert not initial["cache_gb"] and initial["storage_gb"] == 9
    widget.save_models.setChecked(True)
    assert dict(widget.snapshot())["cache_gb"] == 5
    assert "25 GiB imagery" in widget.cache_split.text()
    widget.quality.setCurrentIndex(2)
    widget.enabled.setChecked(False)
    assert widget.cache_gb == 5 and widget.storage.value() == 9
    widget.set_cache_total(5)
    assert "Leave at least" in widget.cache_split.text()
    widget.restore(initial)
    assert dict(widget.snapshot()) == initial
    widget.set_cache_total(1)
    assert not widget.save_models.isEnabled()
    widget.set_cache_total(2, False)
    assert widget.save_models.isEnabled() and widget.cache_size.value() == 1
    assert "cleanup is off" in widget.cache_split.text()
    widget.deleteLater()
    app.processEvents()


@pytest.mark.parametrize("migration", ("normal", "off", "rollback", "invalid", "lab"))
def test_two_imagery_mounts_and_restarted_mesh_worker_share_one_budget(tmp_path, monkeypatch, migration):
    import json
    from autoortho.photogrammetry import supervisor

    xp = tmp_path/"sim"
    (xp/"Resources"/"plugins").mkdir(parents=True)
    (xp/"X-Plane.exe").touch()
    cache = tmp_path/"cache"
    points = [tmp_path/"one", tmp_path/"two"]
    cfg = SimpleNamespace(paths=SimpleNamespace(xplane_path=str(xp), cache_dir=str(cache)),
                          cache=SimpleNamespace(file_cache_size=35),
                          photogrammetry=SimpleNamespace(cache_gb={"off": 0, "invalid": 40}.get(migration, 5)))
    mount = SimpleNamespace(cfg=cfg, mount_workers=[SimpleNamespace(pid=n) for n in (101, 102)],
                            _resource_limits=lambda: None, _active_mountpoints=points)
    for name in ("AO_PHOTO_CACHE_OFF", "AO_TEST_PHOTO_LAB", "AO_PHOTO_TEST_SOURCE", "AO_PHOTO_TEST_CELLS"):
        monkeypatch.delenv(name, raising=False)
    for name in ("ROOT", "BYTES", "GENERATION"):
        monkeypatch.setenv("AO_PHOTO_SAVED_"+name, "ignore-inherited-value")
    if migration == "rollback":
        monkeypatch.setenv("AO_PHOTO_CACHE_OFF", "1")
    elif migration == "lab":
        monkeypatch.setenv("AO_TEST_PHOTO_LAB", "1")
    launched = []

    def spawn(*args, **kwargs):
        launched.append(kwargs["env"])
        return SimpleNamespace(pid=300 + len(launched))

    monkeypatch.setattr(supervisor, "publish", lambda **kwargs: None)
    monkeypatch.setattr(supervisor.subprocess, "Popen", spawn)
    owner = supervisor.Supervisor(mount)
    original = budget.from_config(cfg)
    monkeypatch.setattr(owner, "_run", lambda: None)
    with owner.sock:
        owner.start()
        assert owner.slots == {101: 0, 102: 1}
        owner._spawn()
        cfg.photogrammetry.cache_gb = 12
        cfg.paths.cache_dir = str(tmp_path/"new-folder")
        owner._spawn()
        owner.stop()
    assert len(launched) == 2 and launched[0]["AO_PHOTO_PARENT"] != launched[1]["AO_PHOTO_PARENT"]
    assert owner.cache_budget == original
    assert original.imagery == (35 if migration in ("invalid", "off") else 30)*GIB
    for env in launched:
        assert json.loads(env["AO_PHOTO_MOUNTS"]) == list(map(str, points))
        if migration == "normal":
            assert env["AO_PHOTO_SAVED_ROOT"] == str(cache)
            assert env["AO_PHOTO_SAVED_GENERATION"] == original.generation(cache)
            assert int(env["AO_PHOTO_SAVED_BYTES"]) == 5*GIB
        else:
            assert not any(k.startswith("AO_PHOTO_SAVED_") for k in env)
    assert not cache.exists() and not (tmp_path/"new-folder").exists()

def test_settings_excludes_foreign_files_from_managed_imagery(tmp_path):
    for name in ("my.jpeg", "1_2_16_trip.jpg", "Camera/1_2_16_BI.jpg",
                 "chunks/my.db", "dds_cache/photo.dds"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"personal")
    (tmp_path / "1_2_16_BI.jpg").write_bytes(b"tile")
    summary = StorageService().inspect(str(tmp_path)).value
    assert summary.managed == summary.imagery == summary.jpeg == 4
    assert not summary.dds
