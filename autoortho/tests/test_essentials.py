"""Essentials view, mirrored controls, Home notices and the phase 1-3 gaps."""

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from PySide6.QtWidgets import QCheckBox, QComboBox, QLabel, QLineEdit, QSlider, QSpinBox  # noqa: E402

import aoconfig  # noqa: E402
import connection_test  # noqa: E402
import guards  # noqa: E402
import hardware  # noqa: E402
import limits  # noqa: E402
import target_cost as tc  # noqa: E402
from aoconfig import AOConfig  # noqa: E402
from connection_test import Result, Round  # noqa: E402
from guards import GB, Level  # noqa: E402
from hardware import HardwareInfo  # noqa: E402
from ram_brake import DiskBrake  # noqa: E402
from ui.widgets.mirror import mirror  # noqa: E402
from ui.widgets.notice_bar import Notice, NoticeBar  # noqa: E402

PC = HardwareInfo(16, 8, 32 * GB, 12 * GB, "Test GPU", "registry")


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(
        connection_test, "RESULT_PATH", str(tmp_path / "connection.json")
    )
    hardware.set_for_tests(PC)
    yield
    hardware.set_for_tests(None)


def _result(provider="BI", mbits=90.0, suggested=64, seconds=0.13):
    return Result(
        "2026-11-12T10:00:00+00:00", provider,
        [Round(suggested, 256, 0, 256 * 16_000, 1.0, seconds, mbits)],
        suggested,
    )


# -- mirror -----------------------------------------------------------------


def test_mirror_both_ways(qt_app):
    owner, proxy = QSlider(), QSpinBox()
    owner.setRange(12, 17)
    owner.setValue(16)
    seen = []
    owner.valueChanged.connect(seen.append)
    mirror(owner, proxy)
    assert (proxy.minimum(), proxy.maximum(), proxy.value()) == (12, 17, 16)
    proxy.setValue(14)                  # the user edits the mirror
    assert owner.value() == 14 and seen == [14]
    owner.setValue(13)                  # Revert or another page
    assert proxy.value() == 13


def test_mirror_kinds(qt_app):
    pairs = [
        (QLineEdit("a"), QLineEdit(), "setText", "b", "text"),
        (QCheckBox(), QCheckBox(), "setChecked", True, "isChecked"),
    ]
    for owner, proxy, setter, value, getter in pairs:
        mirror(owner, proxy)
        getattr(proxy, setter)(value)
        assert getattr(owner, getter)() == value
    owner, proxy = QComboBox(), QComboBox()
    owner.addItems(["BI", "EOX"])
    mirror(owner, proxy)
    assert proxy.count() == 2
    proxy.setCurrentIndex(1)
    assert owner.currentText() == "EOX"
    with pytest.raises(TypeError):
        mirror(QCheckBox(), QLineEdit())


# -- notice bar -------------------------------------------------------------


def test_notice_bar_orders_and_limits(qt_app):
    bar = NoticeBar()
    assert bar.isHidden()
    actions, dismissed = [], []
    bar.action_triggered.connect(lambda n, a: actions.append((n, a)))
    bar.dismissed.connect(dismissed.append)
    bar.set_notices([
        Notice("a", "info", "Info"),
        Notice("b", "error", "Broken", (("fix", "Fix"),)),
        Notice("c", "warning", "Careful"),
        Notice("d", "info", "Extra"),
    ])
    assert [n.id for n in bar.notices] == ["b", "c", "a"]
    assert not bar.isHidden()
    from PySide6.QtWidgets import QPushButton

    buttons = bar.findChildren(QPushButton)
    next(b for b in buttons if b.text() == "Fix").click()
    assert actions == [("b", "fix")]
    next(b for b in buttons if b.text() == "×").click()
    assert dismissed
    bar.set_notices([])
    assert bar.isHidden()
    # No parent owns this stand-alone bar. Drain its old frames while the
    # bar is still alive, before a later modal dialog starts the Qt loop.
    from PySide6.QtCore import QEvent
    qt_app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


# -- config: kept values, owners, warm start, ceilings ------------------------


def test_old_config_records_kept_engine_values(tmp_path):
    path = tmp_path / ".autoortho"
    path.write_text(
        "[general]\nconfig_revision = 1\n"
        "[autoortho]\nprefetch_interval = 4.0\nmax_zoom = 17\nusing_custom_tiles = True\n"
        "[paths]\ndownload_dir = D:/elsewhere\n",
        encoding="utf-8",
    )
    cfg = AOConfig(str(path))
    # Engine values only: the target, paths and custom tiles are intent.
    assert cfg.general.kept_values == "autoortho.prefetch_interval"
    again = AOConfig(str(path))
    assert again.general.kept_values == "autoortho.prefetch_interval"


def test_registry_owners():
    registry = aoconfig.settings_registry()
    owners = {
        "autoortho.max_zoom": "target",
        "limits.ram_gb": "limit",
        "cache.file_cache_size": "limit",
        "cache.cache_mem_limit": "governed",
        "streaming.paging_k": "measured",
        "streaming.paging_lead_seconds": "governed",
        "paths.cache_dir": "user",
        "seasons.enabled": "user",
        "general.window_x": "internal",
        "pydds.compressor": "fixed",
    }
    for name, owner in owners.items():
        assert registry.get(*name.split(".", 1)).owner == owner, name
    assert registry.get("streaming", "paging_k").live is True
    assert registry.get("streaming", "paging_lead_seconds").live is True
    assert registry.get("autoortho", "prefetch_pipeline_v2").retire_after
    assert all(s.tier.value == "tuning" for s in registry.by_owner("governed"))


def test_warm_start_only_for_the_tested_provider(tmp_path):
    connection_test.save_result(_result(provider="EOX", suggested=256))
    cfg = AOConfig(str(tmp_path / ".autoortho"))
    assert cfg.source("autoortho", "provider_origin_initial_concurrency") == "default"


def test_bandwidth_limit_sets_a_concurrency_ceiling(tmp_path):
    path = tmp_path / ".autoortho"
    path.write_text(
        "[general]\nconfig_revision = 2\n[limits]\nbandwidth_mbps = 20\n",
        encoding="utf-8",
    )
    connection_test.save_result(_result())
    cfg = AOConfig(str(path))
    # 2.5 MB/s at 16 KB per 0.13 s, half again: 31, raised to the floor (64).
    assert cfg.autoortho.provider_origin_max_concurrency == 64
    assert cfg.source("autoortho", "provider_origin_max_concurrency") == "limit"

    path.write_text(
        "[general]\nconfig_revision = 2\n[limits]\nbandwidth_mbps = 400\n",
        encoding="utf-8",
    )
    cfg = AOConfig(str(path))
    # The 90 Mbit/s line is the tighter cap now: 11.25 MB/s at 16 KB per
    # 0.13 s, half again: 138, sized from the line (the tuning plan).
    assert cfg.autoortho.provider_origin_max_concurrency == 138
    assert cfg.source("autoortho", "provider_origin_max_concurrency") == "planned"

    connection_test.save_result(_result(mbits=900.0))
    cfg = AOConfig(str(path))
    # 610 needed for the 400 Mbit/s limit, capped at the requests in flight.
    assert cfg.autoortho.provider_origin_max_concurrency == 320
    assert cfg.source("autoortho", "provider_origin_max_concurrency") == "limit"


# -- guards: disk and limit fixes --------------------------------------------


def test_disk_guard_counts_what_the_cache_may_still_take(monkeypatch):
    cost = tc.target_cost("fixed", 16, 18)
    monkeypatch.setattr(guards, "free_bytes", lambda _p: 40 * GB)
    ok = guards.check_disk("C:/c", cost, cache_limit_gb=50, cache_used_bytes=20 * GB)
    assert ok.level is Level.OK
    tight = guards.check_disk("C:/c", cost, cache_limit_gb=100, cache_used_bytes=10 * GB)
    assert tight.level is Level.WARN
    assert "may still grow by 90 GB" in tight.message
    assert tight.fix.changes == {"cache.file_cache_size": "48"}
    monkeypatch.setattr(guards, "free_bytes", lambda _p: 1 * GB)
    assert guards.check_disk("C:/c", cost, 30).level is Level.BAD


def test_vram_fix_offers_the_automatic_limit():
    results = guards.check_target(
        "fixed", 16, 18, [], PC,
        limits=limits.resolve({"vram_gb": "2"}, PC),
    )
    vram = next(r for r in results if r.resource == "vram")
    assert vram.fix.changes == {"limits.vram_gb": "auto"}


def test_download_fix_raises_a_custom_limit():
    cost = tc.target_cost("fixed", 17, 18)
    result = guards.check_download(
        cost, limits.resolve({"bandwidth_mbps": "8"}, PC), _result(mbits=200)
    )
    assert result.level is Level.WARN
    raised = int(result.fix.changes["limits.bandwidth_mbps"])
    assert cost.peak_rate.mbit_per_s / 0.8 <= raised <= 200


# -- disk brake --------------------------------------------------------------


def test_disk_brake_engages_and_releases():
    now = [0.0]
    free = [10 * GB]
    events = []
    brake = DiskBrake(
        "C:/cache", 2 * GB, reader=lambda _p: free[0], clock=lambda: now[0],
        on_change=lambda engaged, _f: events.append(engaged),
    )
    assert brake.writes_allowed() is True
    free[0] = 1 * GB
    now[0] += 1                      # within 5 s: not sampled again
    assert brake.writes_allowed() is True
    now[0] += 5
    assert brake.writes_allowed() is False
    free[0] = int(2.5 * GB)          # above the margin, not by 1 GB
    now[0] += 6
    assert brake.writes_allowed() is False
    free[0] = 4 * GB
    now[0] += 6
    assert brake.writes_allowed() is True
    assert events == [True, False]
    assert DiskBrake("", 1).writes_allowed() is True


def test_dds_cache_store_respects_the_disk_brake(monkeypatch, tmp_path):
    from aopipeline import dynamic_dds_cache as ddc

    cache = ddc.DynamicDDSCache(cache_dir=str(tmp_path), max_size_mb=64)
    monkeypatch.setattr(ddc, "writes_allowed", lambda: False)
    assert cache.store("1_2_BI_16", 16, b"x" * 4096, None, mm0_manifest={"a": 1}) is False


# -- settings window ----------------------------------------------------------


@pytest.fixture
def config_ui(qt_app, monkeypatch, tmp_path):
    from config_ui_qt import ConfigUI
    from ui.runtime_state import RuntimeState

    monkeypatch.setattr(
        ConfigUI, "refresh_scenery_list",
        lambda self: self.scenery_layout.addStretch(),
    )
    monkeypatch.setattr(ConfigUI, "start_update_check", lambda self: None)
    for name in ("scenery", "cache", "downloads", "X-Plane"):
        (tmp_path / name).mkdir()
    path = tmp_path / ".autoortho"
    path.write_text(
        "[general]\nconfig_revision = 1\n[autoortho]\nprefetch_interval = 4.0\n"
        "live_builder_concurrency = 6\n",
        encoding="utf-8",
    )
    config = AOConfig(str(path))
    config.paths.scenery_path = str(tmp_path / "scenery")
    config.paths.cache_dir = str(tmp_path / "cache")
    config.paths.download_dir = str(tmp_path / "downloads")
    config.paths.xplane_path = str(tmp_path / "X-Plane")
    config.save()
    config.get_config()
    ui = ConfigUI(config)
    for worker in (ui.readiness_worker, ui.storage_scan_worker):
        if worker is not None and worker.isRunning():
            worker.wait(2000)
    qt_app.processEvents()
    yield ui
    ui.mount_monitor_timer.stop()
    ui._set_runtime_state(RuntimeState.STOPPED)
    ui.settings_session.mark_applied(ui._snapshot_settings())
    ui.close()
    ui.deleteLater()
    qt_app.processEvents()


def test_simple_view_shows_essentials_and_limits(qt_app, config_ui):
    page = config_ui.categorized_settings_page
    assert page.show_all is False
    expected = ["Essentials", "Limits", "Photogrammetry"]
    assert page.visible_category_names() == expected
    page.set_show_all(True)
    assert config_ui.cfg.general.show_all_settings is True
    assert "Advanced" in page.visible_category_names()


def test_photogrammetry_recovery_is_searchable_only_in_advanced(qt_app, config_ui):
    ui = config_ui
    page = ui.categorized_settings_page
    photo = ui.photo_settings
    check = photo.keep_original_buildings
    assert check.text() == "Keep original buildings"
    assert not photo.isAncestorOf(check)
    assert "Advanced" not in page.visible_category_names()
    assert not photo.isAncestorOf(photo.show_models)
    page.search_edit.setText("Show models while flying")
    assert page.visible_category_names() == ["Advanced"]
    assert page.stack.currentWidget().isAncestorOf(photo.show_models)
    page.search_edit.setText(check.text())
    assert page.visible_category_names() == ["Advanced"]
    assert page.stack.currentWidget().isAncestorOf(check)
    page.search_edit.clear()
    page.set_show_all(True)
    page.select_category("Advanced")
    assert page.stack.currentWidget().isAncestorOf(check)
    photo.enabled.setChecked(True)
    check.setChecked(True)
    photo.show_models.setChecked(False)
    page.restore_defaults_requested.emit("Advanced")
    assert photo.show_models.isChecked()
    assert not check.isChecked() and dict(photo.snapshot())["auto_buildings"]
    assert photo.enabled.isChecked()
    page.select_category("Photogrammetry")
    assert not page.stack.currentWidget().isAncestorOf(check)


def test_photogrammetry_index_details_do_not_imply_coverage_or_approval(config_ui):
    details = config_ui.photo_settings._index_details
    assert not details(None) and not details({})
    assert not details({"revision": 1, "update": "unavailable"})
    counts = dict(revision=1, reused=2, shared=3, decoded=4, area="unknown")
    text = details(counts)
    assert all(label in text for label in ("2 cached", "3 downloaded", "4 scanned"))
    assert "Index 1" not in text and "exclusion" not in text.lower()
    assert "Index 1" in details(dict(counts, area="interior"))
    offline = details({"built_in": True, "area": "unknown", "revision": 1})
    assert "Built-in 3D map" in offline and "checked locally" in offline and "Index 1" not in offline
    staged = details(dict(counts, staged=2))
    assert "next start" in staged
    assert "Close X-Plane and restart AutoOrtho" in staged
    for kind, label in [("unknown", "Coverage unknown"), ("mixed", "Partial coverage"),
                        ("interior", "Coverage nearby")]:
        live = details(dict(counts, map_source="github", revision=2, area=kind, staged=3))
        assert all(t in live for t in ("GitHub index 2", label, "checked locally", "Google Maps", "next start"))
        assert "Built-in" not in live and "index 3" not in live.lower()
    local = details(dict(counts, map_source="bundled", update="unavailable"))
    assert "Built-in 3D map" in local and "unknown" in local and "GitHub" not in local


def test_photogrammetry_live_building_notice_clears_and_respects_worker_warnings(config_ui, monkeypatch):
    from ui.runtime_state import RuntimeState
    from photogrammetry import supervisor

    ui = config_ui
    page = ui.photo_settings
    live = {"building_status": "Outside the area checked at departure."}
    monkeypatch.setattr(supervisor, "status", lambda: live)
    page._plugin = "ready"
    page.enabled.setChecked(True)
    assert "before X-Plane" in page.building_status.text()
    assert "coverage map" in page.building_status.text() and "overlap" in page.building_status.text()
    ui.runtime_state = RuntimeState.RUNNING
    page._status()
    assert not page.building_status.isHidden()
    assert page.building_status.text() == live["building_status"]
    page.keep_original_buildings.setChecked(True)
    assert page.building_status.text() == live["building_status"]
    page.enabled.setChecked(False)
    live["building_status"] = "Could not empty building exclusions."
    page._status()
    assert page.building_status.text() == live["building_status"]
    ui.runtime_state = RuntimeState.STOPPED
    page._status()
    assert page.building_status.isHidden() and not page.building_status.text()


def test_photo_controls_round_trip_with_advanced_and_custom_values(config_ui, qt_app, tmp_path):
    from photogrammetry.options import Options

    ui, page = config_ui, config_ui.photo_settings
    old = page.snapshot()
    page.enabled.setChecked(True)
    page.show_models.setChecked(False)
    assert not page.hide_roads.isEnabled() and not page.keep_original_buildings.isEnabled()
    page.show_models.setChecked(True)
    page.quality.setCurrentText("Custom")
    page.keep_original_buildings.setChecked(True)
    page.hide_roads.setChecked(True)
    page.near.setValue(4200)
    page.far.setValue(17000)
    page.level.setCurrentText("21")
    page.cells.setValue(735)
    page.graphics.setValue(1024)
    page.storage.setValue(16)
    page.speed.setValue(42)
    qt_app.processEvents()
    expected = Options(enabled=True, quality="custom", near_m=4200, far_m=17000, max_level=21,
                       max_cells=735, graphics_budget_mb=1024, storage_gb=16, max_mbps=42,
                       auto_buildings=False, hide_roads=True)
    assert Options.read(dict(page.snapshot())) == expected
    assert ui.on_revert() and page.snapshot() == old
    page.restore(expected)
    ui.save_config(persist=True, refresh_scenery=False)
    assert Options.read(AOConfig(str(tmp_path / ".autoortho")).photogrammetry) == expected


def test_photo_graphics_ceiling_matches_preview_and_model(config_ui):
    from photogrammetry.options import LIMITS, Options

    page = config_ui.photo_settings
    page.quality.setCurrentText("Custom")
    for control, key in ((page.graphics, "graphics_budget_mb"), (page.cells, "max_cells"),
                         (page.near, "near_m"), (page.storage, "storage_gb"), (page.speed, "max_mbps")):
        assert (control.minimum(), control.maximum()) == LIMITS[key]
    for value in (21, 127, 128, 0):
        page.graphics.setValue(value)
        assert page.graphics.value() == Options.read(dict(page.snapshot())).graphics_budget_mb


def test_photo_plugin_position_and_tab_order(qt_app, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QStackedWidget, QWidget
    from ui.widgets.photogrammetry import PhotoSettings, install

    state = "ready"

    def change(path, remove):
        nonlocal state
        state = "missing" if remove else "ready"

    monkeypatch.setattr(install, "status", lambda path: state)
    monkeypatch.setattr(install, "change", change)
    p = PhotoSettings({"cache_gb": 2}, lambda: "test", lambda: False)
    tabs = QStackedWidget()
    tabs.addWidget(p)
    tabs.addWidget(QWidget())

    def check(plugin_first):
        qt_app.processEvents()
        titles = [p.layout().itemAt(i).widget().title() for i in range(p.layout().count())]
        groups = ["X-Plane plugin", "3D scenery"]
        assert titles == (groups if plugin_first else groups[::-1]) + ["Saved 3D scenery", "Live status"]
        scenery = [p.enabled, p.quality, p.storage, p.speed]
        plugin = [p.install_button, p.remove_button]
        saved = [p.save_models, p.cache_size, p.open_cache_map]
        controls = (plugin + scenery if plugin_first else scenery + plugin) + saved
        active = [w for w in controls if w.isEnabled()]
        active[0].setFocus()
        for current, following in zip(active, active[1:]):
            QTest.keyClick(current, Qt.Key.Key_Tab)
            assert qt_app.focusWidget() is following

    try:
        tabs.show()
        check(False)
        assert p.enabled.y() < p.quality.y() < p.storage.y()
        state = "update"
        p.refresh_path()
        p.enabled.setChecked(True)
        p._status()
        check(False)  # A path refresh and live changes must not move the controls.
        tabs.setCurrentIndex(1)
        tabs.setCurrentIndex(0)
        check(True)
        p.install_button.click()  # Update
        check(False)
        p.remove_button.click()
        check(True)
        p.install_button.click()  # Install
        check(False)
    finally:
        tabs.close()
        tabs.deleteLater()


def test_photo_path_and_keyboard_access(config_ui, qt_app, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QAccessible
    from PySide6.QtTest import QTest
    from ui.widgets.photogrammetry import install

    ui, p = config_ui, config_ui.photo_settings
    ui._setup_wizard_checked = True
    monkeypatch.setattr(install, "status", lambda path: "ready")
    ui.resize(820, 620)
    ui.navigate_to("settings", "Photogrammetry")
    ui.show()
    qt_app.processEvents()
    initial = p.minimumSizeHint().width()
    monkeypatch.setattr(p, "_path", lambda: "C:/" + "simulator" * 20 + "/X-Plane 12")
    p.refresh_path()
    qt_app.processEvents()
    assert p.minimumSizeHint().width() <= initial
    assert "\u200b" in p.plugin_note.text()
    assert p.plugin_note.text().replace("\u200b", "").endswith("X-Plane 12")
    p.enabled.setFocus()
    QTest.keyClick(p.enabled, Qt.Key.Key_Space)
    assert p.enabled.isChecked()
    p.quality.setCurrentText("Custom")
    qt_app.processEvents()
    for control in (p.quality, p.storage, p.speed, p.near, p.far,
                    p.level, p.cells, p.graphics, p.remove_button, p.save_models):
        QTest.keyClick(qt_app.focusWidget(), Qt.Key.Key_Tab)
        assert qt_app.focusWidget() is control
        assert QAccessible.queryAccessibleInterface(control).text(QAccessible.Text.Name)


def test_photo_refusal_stays_visible_during_pending_edits(config_ui, monkeypatch):
    from photogrammetry import supervisor
    from ui.runtime_state import RuntimeState

    page = config_ui.photo_settings
    config_ui.runtime_state = RuntimeState.RUNNING
    message = "Google HTTP 403. 3D downloads stopped for this session."
    monkeypatch.setattr(supervisor, "status", lambda: {"message": message, "denied": True})
    page._plugin = "update"
    page._status()
    assert not page.install_button.isEnabled() and not page.remove_button.isEnabled()
    assert not page.live_group.isHidden()
    assert page.summary.text() == message


def test_photo_inactive_sections_and_storage_warnings(config_ui):
    p = config_ui.photo_settings
    assert p.live_group.isHidden() and p.cache_size.isHidden() and p.cache_split.isHidden()
    assert not p.open_cache_map.isHidden()
    p.enabled.setChecked(True)
    assert not p.live_group.isHidden() and p.hidden_notice.isHidden()
    p.show_models.setChecked(False)
    assert not p.hidden_notice.isHidden()
    p.save_models.setChecked(True)
    assert not p.cache_size.isHidden() and not p.cache_split.isHidden()
    p.save_models.setChecked(False)
    p.set_cache_total(1)
    assert p.cache_size.isHidden() and not p.cache_split.isHidden()
    assert "at least 2 GiB" in p.cache_split.text()


def test_photo_storage_units_and_narrow_settings(config_ui, qt_app):
    from PySide6.QtWidgets import QScrollArea

    ui = config_ui
    ui._setup_wizard_checked = True
    ui.resize(820, 620)
    ui.show()
    ui.categorized_settings_page.set_show_all(True)
    ui.file_cache_slider.setValue(42)
    assert "saved 3D" in ui.delete_cache_btn.toolTip()
    assert ui.file_cache_label.text() == "42 GiB"
    assert ui.essentials_page.disk_cache_spin.suffix() == " GiB"
    for name, child in (("Advanced", ui.photo_settings.hide_roads), ("Setup & Storage", ui.file_cache_slider)):
        ui.navigate_to("settings", name)
        qt_app.processEvents()
        while not isinstance(child, QScrollArea):
            child = child.parentWidget()
        assert not child.horizontalScrollBar().maximum() or child.horizontalScrollBar().isVisible()
    header = ui.shell.header
    assert header.brand_image_label.isHidden() or header.start_stop_button.width() >= header.start_stop_button.sizeHint().width()


def test_photogrammetry_apply_revert_and_live_changes(qt_app, config_ui, tmp_path):
    ui = config_ui
    page = ui.photo_settings
    original = page.snapshot()
    assert not page.enabled.isChecked() and page.show_models.isChecked()
    assert not page.show_models.isEnabled()
    assert page.building_status.isHidden()
    assert not page.keep_original_buildings.isChecked() and not page.keep_original_buildings.isEnabled()
    page.enabled.setChecked(True)
    assert page.keep_original_buildings.isEnabled()
    page.keep_original_buildings.setChecked(True)
    page.quality.setCurrentIndex(page.quality.findData("custom"))
    page.near.setValue(5000)
    page.far.setValue(2000)
    page.speed.setValue(7)
    qt_app.processEvents()
    assert page.far.value() == 5000 and page.show_models.isEnabled()
    assert ui.settings_session.dirty and ui.settings_session.restart_required
    ui.on_revert()
    assert page.snapshot() == original
    page.enabled.setChecked(True)
    page.quality.setCurrentIndex(page.quality.findData("high"))
    page.speed.setValue(6)
    ui.save_config(persist=True, refresh_scenery=False)
    saved = AOConfig(str(tmp_path / ".autoortho")).photogrammetry
    assert saved.enabled and saved.quality == "high" and saved.max_mbps == 6
    assert saved.auto_buildings
    ui.settings_session.mark_applied(ui._snapshot_settings())
    page.keep_original_buildings.setChecked(True)
    qt_app.processEvents()
    assert ui.settings_session.dirty and ui.settings_session.restart_required
    assert "overlap" in page.building_status.text()
    page.quality.setCurrentIndex(page.quality.findData("custom"))
    page.level.setCurrentText("22")
    ui.save_config(persist=True, refresh_scenery=False)
    saved = AOConfig(str(tmp_path / ".autoortho")).photogrammetry
    assert saved.quality == "custom" and saved.max_level == 22
    assert not saved.auto_buildings
    page.restore(saved)
    assert page.keep_original_buildings.isChecked()
    ui.settings_session.mark_applied(ui._snapshot_settings())
    page.show_models.setChecked(False)
    qt_app.processEvents()
    assert ui.settings_session.dirty and not ui.settings_session.restart_required
    ui.save_config(persist=True, refresh_scenery=False)
    assert not ui.cfg.photogrammetry.show_models


def test_open_cache_map_preserves_edits_and_reuses_scan(config_ui, qt_app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QScrollArea
    from ui import main_window
    from ui.widgets import cache_map_panel, custom_map_editor

    ui = config_ui
    ui._setup_wizard_checked = True
    editor = ui.custom_map_editor
    panel = editor.cache_panel
    page = ui.photo_settings
    monkeypatch.setattr(main_window, "validate_configuration", lambda *a, **kw: [])
    monkeypatch.setattr(ui, "_prepare_runtime_directories", lambda: [])
    monkeypatch.setattr(editor, "_tiles_loaded", True)
    scans = []

    def start_scan():
        scans.append(panel.paths())
        panel._scanning = True

    monkeypatch.setattr(panel, "refresh", start_scan)
    ui.resize(820, 620)
    ui.navigate_to("settings", "Photogrammetry")
    ui.show()
    qt_app.processEvents()
    assert not page.save_models.isChecked()
    assert page.open_cache_map.isEnabled() and page.open_cache_map.accessibleName()
    original = int(ui.cfg.photogrammetry.max_mbps)
    page.speed.setValue(37)
    qt_app.processEvents()
    assert ui.settings_session.dirty
    page.open_cache_map.click()
    qt_app.processEvents()
    assert ui.shell.current_page() is ui.flight_plan_page
    assert editor.view == custom_map_editor.CACHE_VIEW
    assert panel.colour_combo.currentData() == cache_map_panel.BY_PHOTO
    viewport = ui.flight_plan_page.findChild(QScrollArea).viewport()
    combo = panel.colour_combo
    assert viewport.rect().contains(combo.mapTo(viewport, combo.rect().center()))

    # Reopening during the initial scan and after it finishes should both reuse it.
    for finished in (False, True):
        if finished:
            panel._on_scanned(panel._generation, cache_map_panel.ci.CacheInventory())
        combo.setCurrentIndex(0)
        ui.navigate_to("settings", "Photogrammetry")
        page.open_cache_map.click()
        qt_app.processEvents()
        assert combo.currentData() == cache_map_panel.BY_PHOTO
        assert len(scans) == 1

    ui.navigate_to("settings", "Photogrammetry")
    assert ui.settings_session.dirty and page.speed.value() == 37
    assert int(ui.cfg.photogrammetry.max_mbps) == original
    assert ui.on_save()
    assert int(AOConfig(str(tmp_path / ".autoortho")).photogrammetry.max_mbps) == 37


def test_open_cache_map_while_streaming_keeps_actions_locked(config_ui, qt_app):
    import cache_inventory as ci
    from ui.runtime_state import RuntimeState

    ui = config_ui
    ui._setup_wizard_checked = True
    ui.navigate_to("settings", "Photogrammetry")
    ui.show()
    qt_app.processEvents()
    panel = ui.custom_map_editor.cache_panel
    key = (19, -100)
    cell = ci.PhotoCell(1, 1024, 0, 16, 20, 1, 2)
    panel._on_scanned(panel._generation, ci.CacheInventory(cells={key: cell}))
    ui._set_runtime_state(RuntimeState.RUNNING)
    button = ui.photo_settings.open_cache_map
    assert button.isEnabled()
    button.click()
    qt_app.processEvents()
    panel.set_selection([key])
    assert ui.shell.current_page() is ui.flight_plan_page
    assert panel.locked and panel.photo_button.isVisible()
    assert not panel.keep_photo.isEnabled()
    assert not panel.remove_fine.isEnabled()
    assert not panel.delete_button.isEnabled()


def test_saved_models_apply_revert_and_stop(config_ui, qt_app, tmp_path, monkeypatch):
    from ui import main_window, cache_actions
    from ui.widgets.photogrammetry import install
    from photogrammetry.cache_policy import LAB
    from time import time

    ui = config_ui
    page = ui.photo_settings
    folder = tmp_path / "cache"
    path = str(tmp_path / ".autoortho")
    refreshed = []
    monkeypatch.setattr(install, "_running", lambda: False)
    monkeypatch.setattr(main_window, "validate_configuration", lambda *a, **kw: [])
    monkeypatch.setattr(ui, "_prepare_runtime_directories", lambda: [])
    monkeypatch.setattr(cache_actions, "updated", lambda *a: refreshed.append(True))
    monkeypatch.setattr(cache_actions, "require_stopped", lambda: None)
    monkeypatch.setattr(cache_actions.QMessageBox, "warning", lambda _, title, message, *a: pytest.fail(message))
    initial = ui.file_cache_slider.value()
    assert initial >= 6 and page.cache_gb == 0 and not page.cache_size.isEnabled()
    page.save_models.setChecked(True)
    page.cache_size.setValue(5)
    qt_app.processEvents()
    assert ui.settings_session.dirty and ui.settings_session.restart_required
    assert f"{initial - 5} GiB imagery" in page.cache_split.text()
    assert ui.on_revert() and page.cache_gb == 0

    choice = "Cancel"

    def answer(box):
        next(button for button in box.buttons() if button.text().startswith(choice)).click()

    monkeypatch.setattr(cache_actions.QMessageBox, "exec", answer)
    page.save_models.setChecked(True)
    page.cache_size.setValue(5)
    assert not ui.on_save() and not refreshed
    assert int(AOConfig(path).photogrammetry.cache_gb) == 0
    choice = "Keep imagery space"
    assert ui.on_save() and refreshed
    saved = AOConfig(path)
    assert int(saved.photogrammetry.cache_gb) == 5
    assert int(saved.cache.file_cache_size) == initial + 5
    assert not (folder / cache_actions.photo.ROOT).exists()

    photo = cache_actions.photo
    key, now = b"x" * 32, int(time())
    entry = photo.Entry(key, key, LAB.provider, LAB.dataset, LAB.generation, 7, 1, 18, 1,
                        key, key, 512, 0, *photo.area(19.41, -99.12),
                        19.409, -99.121, 19.411, -99.119, 8192, 0, 18000, now, now+1800)
    with photo.Catalog(folder, write=True, create=True) as writer:
        with writer.start(key, 65536).open("r+b") as f:
            f.write(key * 256)
        writer.publish(entry)
    imagery = folder / "1_2_BI_16_16.dds"
    imagery.write_bytes(b"imagery")
    page.save_models.setChecked(False)
    choice = "Cancel"
    assert not ui.on_save()
    assert cache_actions.photo.review_all(folder).count == 1
    assert int(AOConfig(path).photogrammetry.cache_gb) == 5
    choice = "Delete saved 3D"
    assert ui.on_save() and not ui.settings_session.dirty
    assert int(AOConfig(path).photogrammetry.cache_gb) == 0
    assert cache_actions.photo.summary(folder).live == 0
    assert imagery.read_bytes() == b"imagery"


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"),
                    reason="Requires the plugin build")
def test_photogrammetry_plugin_actions_in_settings(config_ui, tmp_path, monkeypatch):
    from ui.runtime_state import RuntimeState
    from ui.widgets.photogrammetry import install

    monkeypatch.setenv("AO_PHOTO_PLUGIN", os.environ["AO_TEST_PHOTO_PLUGIN"])
    monkeypatch.setattr(install, "_running", lambda: False)
    ui = config_ui
    page = ui.photo_settings
    root = tmp_path / "X-Plane"
    (root / "Resources/plugins").mkdir(parents=True)
    (root / install.EXECUTABLE).parent.mkdir(exist_ok=True, parents=True)
    (root / install.EXECUTABLE).touch()
    page.refresh_path()
    assert page.install_button.isEnabled() and not page.remove_button.isEnabled()
    page.install_button.click()
    assert install.status(root) == "ready" and page.remove_button.isEnabled()
    for state in (RuntimeState.STARTING, RuntimeState.RUNNING, RuntimeState.STOPPING):
        ui.runtime_state = state
        page._status()
        assert not page.remove_button.isEnabled() and not page.install_button.isEnabled()
    ui.runtime_state = RuntimeState.STOPPED
    page._status()
    page.enabled.setChecked(True)
    page.remove_button.click()
    assert install.status(root) == "missing" and not page.enabled.isChecked()


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"),
                    reason="Requires the plugin build")
def test_apply_registers_an_inert_layer_and_advanced_restores_order(config_ui, tmp_path, monkeypatch):
    from ui.widgets.photogrammetry import install
    from photogrammetry import building_pack as pack, exclusion_layer
    from photogrammetry.surface_index import SurfaceIndex
    from ui import main_window
    if SurfaceIndex.bundled() is None:
        pytest.skip("Needs the coverage map")
    ui, root = config_ui, tmp_path / "X-Plane"
    page = ui.photo_settings
    monkeypatch.setenv("AO_PHOTO_PLUGIN", os.environ["AO_TEST_PHOTO_PLUGIN"])
    monkeypatch.setattr(install, "_running", lambda: False)
    monkeypatch.setattr(main_window, "validate_configuration", lambda *a, **kw: [])
    monkeypatch.setattr(ui, "_prepare_runtime_directories", lambda: [])
    for name in ("Resources/plugins", "Custom Scenery", "Output"):
        (root/name).mkdir(parents=True)
    (root/install.EXECUTABLE).parent.mkdir(exist_ok=True, parents=True)
    (root/install.EXECUTABLE).touch()
    ini = root/"Custom Scenery/scenery_packs.ini"
    original = b"I\n1000 Version\nSCENERY\nSCENERY_PACK *GLOBAL_AIRPORTS*\n"
    ini.write_bytes(original)
    page.refresh_path()
    page.install_button.click()
    assert install.status(root) == "ready"
    page.enabled.setChecked(True)
    assert ini.read_bytes() == original
    ui.on_revert()
    assert ini.read_bytes() == original
    page.enabled.setChecked(True)
    assert ui.on_save()
    assert pack.ENTRY.encode() in ini.read_bytes()
    assert "Start streaming before X-Plane" in page.building_status.text()
    # Settings alone must not hide anything. Only streaming brings the models.
    assert (root/"Custom Scenery"/pack.NAME/exclusion_layer.OFF).is_dir()
    assert not (root/"Custom Scenery"/pack.NAME/exclusion_layer.NAV).exists()
    # On reopening a saved profile there is nothing to Apply.
    page._layer_path = None
    page._status()
    assert "Apply" not in page.building_status.text() and "hidden" in page.building_status.text()
    page.keep_original_buildings.setChecked(True)
    assert pack.ENTRY.encode() in ini.read_bytes()
    assert ui.on_save()
    assert ini.read_bytes() == original
    assert not (root/"Custom Scenery"/pack.NAME).exists()

    # A failed cleanup must not be hidden by the more general opt-out notice.
    page.keep_original_buildings.setChecked(False)
    assert ui.on_save()
    foreign = root/"Custom Scenery"/pack.NAME/"other.txt"
    foreign.write_bytes(b"do not edit")
    page.keep_original_buildings.setChecked(True)
    assert ui.on_save()
    assert "Could not remove the building layer" in page.building_status.text()
    assert foreign.read_bytes() == b"do not edit" and pack.ENTRY.encode() in ini.read_bytes()
    monkeypatch.setattr(page, "_path", lambda: str(tmp_path / "Other X-Plane"))
    page._status()
    assert "Could not remove" not in page.building_status.text()


def test_essentials_edits_drive_the_full_controls(qt_app, config_ui):
    ess = config_ui.essentials_page
    ess.zoom_spin.setValue(15)
    assert config_ui.max_zoom_slider.value() == 15
    ess.maptype_combo.setCurrentText("EOX")
    assert config_ui.maptype_combo.currentText() == "EOX"
    ess.hide_check.setChecked(not config_ui.hide_check.isChecked())
    qt_app.processEvents()
    assert config_ui.settings_session.dirty is True

    config_ui.on_revert()
    assert ess.zoom_spin.value() == config_ui.max_zoom_slider.value()
    assert ess.maptype_combo.currentText() == config_ui.maptype_combo.currentText()


def test_essentials_profile_and_seasons(qt_app, config_ui):
    ess = config_ui.essentials_page
    ess.mode_combo.setCurrentIndex(1)
    assert config_ui.max_zoom_mode_combo.currentText() == "Dynamic"
    ess.profile_combo.setCurrentText("Airliner")
    steps = config_ui._dynamic_zoom_manager.save_to_config()
    ground = next(s for s in steps if s["altitude_ft"] == 0)
    assert ground["zoom_level"] == 16
    assert ess.profile_combo.currentText() == "Airliner"

    ess.seasons_strength.setValue(40)
    assert config_ui.spr_sat_slider.value() == 40
    assert config_ui.win_sat_slider.value() == 40
    config_ui.sum_sat_slider.setValue(80)
    assert ess.seasons_strength.value() == 50


def test_essentials_cost_panel_follows(qt_app, config_ui):
    config_ui._update_target_cost()
    assert config_ui.essentials_page.cost_panel.result("vram") is not None
    assert "AutoOrtho may use" in config_ui.essentials_page.limits_label.text()


def test_min_zoom_is_an_expert_setting(qt_app, config_ui):
    assert config_ui.min_zoom_widget.isHidden()
    page = config_ui.expert_settings_page
    row = next(
        r for r in range(page.model.rowCount())
        if page.model.spec(r).name == "autoortho.min_zoom"
    )
    assert page.model.is_editable(page.model.spec(row))


def test_kept_values_notice_and_automatic_values(qt_app, config_ui):
    notice = config_ui._notices.get("kept_values")
    assert notice is not None
    assert "2 of your own values were kept" in notice.text
    config_ui._on_notice_action("kept_values", "automatic")
    qt_app.processEvents()
    # The live builders control goes back to this PC's value (pending).
    assert config_ui.live_concurrency_slider.value() == int(
        config_ui.cfg.automatic_text("autoortho", "live_builder_concurrency")
    )
    # The prefetch interval's slider holds tenths of a second: back to 1.0 s.
    assert config_ui._control_for("autoortho", "prefetch_interval").value() == 10
    assert "kept_values" not in config_ui._notices
    assert config_ui.settings_session.dirty is True


def test_dismissed_notice_stays_away(qt_app, config_ui):
    config_ui._dismiss_notice("kept_values")
    assert "kept_values" not in config_ui._notices
    reloaded = AOConfig(config_ui.cfg.conf_file)
    assert not str(reloaded.general.kept_values or "")


def test_fix_can_change_limits(qt_app, config_ui):
    config_ui._apply_guard_fix(guards.Fix("x", {"limits.bandwidth_mbps": "40"}))
    assert config_ui.limits_editor.values()["bandwidth_mbps"] == "40"
    config_ui._apply_guard_fix(guards.Fix("y", {"cache.file_cache_size": "55"}))
    assert config_ui.file_cache_slider.value() == 55


def test_wait_policy_choice_is_mirrored_described_and_saved(qt_app, config_ui):
    """"When scenery is not ready" (hybrid read path plan, N5)."""
    import wait_policy

    ess = config_ui.essentials_page
    owner = config_ui.texture_wait_policy_combo
    assert [owner.itemData(i) for i in range(owner.count())] == list(wait_policy.POLICIES)
    assert owner.currentData() == "balanced"
    assert ess.wait_policy_combo.count() == owner.count()
    assert ess.wait_policy_label.text() == wait_policy.DESCRIPTIONS["balanced"]

    ess.wait_policy_combo.setCurrentIndex(ess.wait_policy_combo.findData("smooth"))
    qt_app.processEvents()
    assert owner.currentData() == "smooth"
    assert config_ui.texture_wait_policy_label.text() == wait_policy.DESCRIPTIONS["smooth"]
    assert ess.wait_policy_label.text() == wait_policy.DESCRIPTIONS["smooth"]
    assert not config_ui.band_wait_slider.isEnabled()
    assert config_ui.settings_session.dirty is True

    config_ui.save_config(persist=False, refresh_scenery=False)
    assert config_ui.cfg.streaming.texture_wait_policy == "smooth"
    assert "streaming.texture_wait_policy" in config_ui._changed_live_waits

    config_ui.on_revert()
    assert ess.wait_policy_combo.currentIndex() == owner.currentIndex()
