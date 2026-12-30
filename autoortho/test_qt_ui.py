#!/usr/bin/env python
"""Settings and Cache Map smoke test. Run as a script for an interactive preview."""

import os
import sys

if __name__ != "__main__":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from aoconfig import AOConfig
from cache_budget import GIB, from_config
from config_ui_qt import ConfigUI


def test_ui(tmp_path, monkeypatch):
    """Exercise the real Qt path controls and the saved 3D allocation together."""
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    monkeypatch.setattr(ConfigUI, "refresh_scenery_list", lambda self: self.scenery_layout.addStretch())
    monkeypatch.setattr(ConfigUI, "start_update_check", lambda self: None)
    path = tmp_path / ".autoortho"
    cfg = AOConfig(str(path))
    xp = tmp_path / "X-Plane"
    (xp / "Custom Scenery").mkdir(parents=True)
    cfg.paths.xplane_path = str(xp)
    locations = {"scenery_path": "scenery", "cache_dir": "cache", "download_dir": "downloads"}
    for key, folder in locations.items():
        setattr(cfg.paths, key, str(tmp_path / ("old-" + folder)))
        (tmp_path / folder).mkdir()
    cfg.save()
    cfg.get_config()
    ui = ConfigUI(cfg)

    def settle():
        for worker in (ui.readiness_worker, ui.storage_scan_worker):
            if worker and worker.isRunning():
                assert worker.wait(5000)
        app.processEvents()

    try:
        settle()
        ui.tabs.setCurrentWidget(ui.settings_widget)
        assert ui.tabs.currentWidget() is ui.settings_widget
        assert ui.custom_map_editor.cache_panel is not None
        ui.maptype_combo.setCurrentText("USGS")
        for key, folder in locations.items():
            getattr(ui, key + "_edit").setText(str(tmp_path / folder))
        ui.file_cache_slider.setValue(35)
        photo = ui.photo_settings
        assert not photo.save_models.isChecked()
        photo.save_models.setChecked(True)
        photo.cache_size.setValue(5)
        assert "30 GiB imagery" in photo.cache_split.text()
        assert ui.save_config(refresh_scenery=False)
        assert ui.cfg.autoortho.maptype_override == "USGS"
        saved = AOConfig(str(path))
        assert saved.autoortho.maptype_override == "USGS"
        for key, folder in locations.items():
            assert getattr(saved.paths, key) == str(tmp_path / folder)
        budget = from_config(saved)
        assert not budget.problem and budget.total == 35 * GIB
        assert budget.photo == 5 * GIB
        assert budget.imagery == budget.total - budget.photo
    finally:
        settle()
        ui.mount_monitor_timer.stop()
        ui.cfg.cache.auto_clean_cache = False
        ui.settings_session.mark_applied(ui._snapshot_settings())
        ui.close()
        ui.deleteLater()
        app.processEvents()


def main():
    app = QApplication(sys.argv)

    # Load config
    cfg = AOConfig()

    # Create and show UI
    ui = ConfigUI(cfg)
    ui.show()

    # Test Settings tab by switching to it
    ui.tabs.setCurrentIndex(1)  # Settings is the second tab

    print("UI loaded successfully with Settings tab!")
    tabs = [ui.tabs.tabText(i) for i in range(ui.tabs.count())]
    print(f"Available tabs: {tabs}")
    print(f"CPU threads available: {os.cpu_count()}")

    # Test fetch threads spinbox
    if hasattr(ui, 'fetch_threads_spinbox'):
        spinbox = ui.fetch_threads_spinbox
        print(f"Fetch threads range: {spinbox.minimum()}-{spinbox.maximum()}")
        print(f"Current value: {spinbox.value()}")

    # Run the application
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
