"""The options new in 3.5.0 have their own controls, not only a config key.

Cached Textures (Settings > Advanced): native reads, native opens and partly
filled cache files. Packed imagery (Settings > Setup & Storage). Download
processes started as needed (Advanced, Engine, Network and Memory).
"""

import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_essentials import config_ui, isolated  # noqa: E402,F401

# attribute, config section, key
OPTIONS = (
    ("native_direct_reads_check", "streaming", "native_direct_reads"),
    ("native_open_check", "streaming", "native_open"),
    ("partial_direct_reads_check", "streaming", "partial_direct_reads"),
    ("chunk_store_check", "cache", "chunk_store"),
    ("provider_broker_autoscale_check", "autoortho", "provider_broker_autoscale"),
)


def _category(ui, name):
    return next(e for e in ui.categorized_settings_page.entries if e.name == name)


def test_each_option_has_a_control_on_by_default(qt_app, config_ui):
    for attr, section, key in OPTIONS:
        box = getattr(config_ui, attr)
        assert box.isChecked(), attr
        assert box.objectName() == key
        assert box.toolTip()
        # Screen readers say what the box says, not the config key.
        assert box.accessibleName().lower() in box.text().lower(), attr
        assert attr in config_ui.SETTINGS_WIDGET_ATTRS
        assert attr in config_ui.RESTART_REQUIRED_SETTINGS
        # The Expert table shows it read-only, so two controls never disagree.
        assert f"{section}.{key}" in config_ui.WIDGET_BOUND_SETTINGS


def test_the_controls_sit_where_the_notes_say(qt_app, config_ui):
    advanced = _category(config_ui, "Advanced").page
    group = config_ui.cached_textures_group
    assert group.title() == "Cached Textures"
    assert advanced.isAncestorOf(group)
    for attr in ("native_direct_reads_check", "native_open_check",
                 "partial_direct_reads_check"):
        assert group.isAncestorOf(getattr(config_ui, attr))
    assert advanced.isAncestorOf(config_ui.provider_broker_autoscale_check)
    storage = _category(config_ui, "Setup & Storage").page
    assert config_ui.cache_settings_group.isAncestorOf(config_ui.chunk_store_check)
    assert storage.isAncestorOf(config_ui.chunk_store_check)


def test_search_finds_them_by_their_text(qt_app, config_ui):
    page = config_ui.categorized_settings_page
    for query, category in (
        ("native code", "Advanced"),
        ("partly filled", "Advanced"),
        ("download processes", "Advanced"),
        ("pack downloaded imagery", "Setup & Storage"),
    ):
        page.search_edit.setText(query)
        qt_app.processEvents()
        names = [page.category_list.item(i).text()
                 for i in range(page.category_list.count())]
        assert category in names, (query, names)
    page.search_edit.clear()


def test_road_and_lamp_choice_is_searchable_and_needs_a_restart(qt_app, config_ui, tmp_path):
    from aoconfig import AOConfig

    ui = config_ui
    page = ui.categorized_settings_page
    photo = ui.photo_settings
    check = photo.hide_roads
    assert not check.isChecked() and not check.isEnabled()
    assert "photogrammetry.hide_roads" in ui.WIDGET_BOUND_SETTINGS
    for term in ("roads", "street lamps", "traffic"):
        assert term in check.text().lower()
        page.search_edit.setText(term)
        assert "Advanced" in page.visible_category_names()
    page.search_edit.clear()
    assert _category(ui, "Advanced").page.isAncestorOf(check)
    photo.enabled.setChecked(True)
    assert check.isEnabled()
    ui.settings_session.mark_applied(ui._snapshot_settings())
    check.setChecked(True)
    qt_app.processEvents()
    assert ui.settings_session.restart_required
    ui.on_revert()
    assert not check.isChecked()
    check.setChecked(True)
    ui.save_config(persist=True, refresh_scenery=False)
    saved = AOConfig(str(tmp_path / ".autoortho")).photogrammetry
    assert saved.hide_roads is True and saved.auto_buildings is True
    page.restore_defaults_requested.emit("Advanced")
    assert not check.isChecked()
    photo.restore(saved)
    assert check.isChecked()


def test_apply_rebuilds_inactive_layer_when_only_roads_change(config_ui, tmp_path, monkeypatch):
    from photogrammetry import building_pack, exclusion_layer, install
    from ui import main_window

    ui = config_ui
    photo = ui.photo_settings
    root = tmp_path / "X-Plane"
    (root / "Custom Scenery").mkdir()
    (root / "Output").mkdir()
    ini = root / "Custom Scenery" / "scenery_packs.ini"
    ini.write_bytes(b"I\n1000 Version\nSCENERY\nSCENERY_PACK *GLOBAL_AIRPORTS*\n")
    monkeypatch.setattr(install, "xplane_root", lambda path: root)
    monkeypatch.setattr(install, "_running", lambda: False)
    monkeypatch.setattr(install, "status", lambda path: "ready")
    monkeypatch.setattr(main_window, "validate_configuration", lambda *a, **kw: [])
    monkeypatch.setattr(ui, "_prepare_runtime_directories", lambda: [])
    # A source checkout has no coverage map. AutoOrtho downloads it on first use.
    monkeypatch.setattr(exclusion_layer, "coverage", lambda: [SimpleNamespace(_data=b"map")])
    monkeypatch.setattr(exclusion_layer, "rectangles", lambda *_: ({(0, 0): [(0, 0, .1, .1)]}, 1))
    photo.refresh_path()
    photo.enabled.setChecked(True)
    assert ui.on_save()
    folder = root / "Custom Scenery" / building_pack.NAME
    tile, = (folder / exclusion_layer.OFF).glob("*/*.dsf")
    before = tile.read_bytes()
    assert b"sim/exclude_net" not in before
    photo.hide_roads.setChecked(True)
    assert tile.read_bytes() == before and ui.on_save()
    assert b"sim/exclude_net" in tile.read_bytes() and not (folder / exclusion_layer.NAV).exists()
    photo.hide_roads.setChecked(False)
    assert ui.on_save() and tile.read_bytes() == before


def test_native_opens_need_native_reads(qt_app, config_ui):
    config_ui.native_direct_reads_check.setChecked(False)
    assert not config_ui.native_open_check.isEnabled()
    config_ui.native_direct_reads_check.setChecked(True)
    assert config_ui.native_open_check.isEnabled()
    # Revert sets the boxes with signals blocked; the state still follows.
    config_ui.native_direct_reads_check.setChecked(False)
    qt_app.processEvents()
    assert config_ui.settings_session.dirty
    config_ui.on_revert()
    assert config_ui.native_direct_reads_check.isChecked()
    assert config_ui.native_open_check.isEnabled()


def test_turning_them_off_is_saved_and_asks_for_a_restart(qt_app, config_ui, monkeypatch):
    monkeypatch.setattr(config_ui, "_chunk_store_setting_changed", lambda: None)
    for attr, _section, _key in OPTIONS:
        getattr(config_ui, attr).setChecked(False)
    qt_app.processEvents()
    assert config_ui.settings_session.dirty
    assert config_ui.settings_session.restart_required
    config_ui.save_config(persist=False, refresh_scenery=False)
    for attr, section, key in OPTIONS:
        assert getattr(getattr(config_ui.cfg, section), key) is False, key
    config_ui.on_revert()


def test_turning_packed_imagery_off_stops_the_conversion(qt_app, config_ui, monkeypatch):
    calls = []
    monkeypatch.setattr(config_ui, "_stop_chunk_converter", lambda: calls.append("stop"), raising=False)
    monkeypatch.setattr(config_ui, "_start_chunk_converter", lambda: calls.append("start"), raising=False)
    config_ui.chunk_store_check.setChecked(False)
    config_ui.save_config(persist=False, refresh_scenery=False)
    # Stopped, then started again: the start configures the store from the
    # config and returns at once while the store is off.
    assert calls == ["stop", "start"]
    calls.clear()
    config_ui.save_config(persist=False, refresh_scenery=False)
    assert calls == []          # nothing changed


def test_no_conversion_change_during_a_flight(qt_app, config_ui, monkeypatch):
    calls = []
    monkeypatch.setattr(config_ui, "_stop_chunk_converter", lambda: calls.append("stop"), raising=False)
    monkeypatch.setattr(config_ui, "_start_chunk_converter", lambda: calls.append("start"), raising=False)
    monkeypatch.setattr(config_ui, "running", True, raising=False)
    config_ui.chunk_store_check.setChecked(False)
    config_ui.save_config(persist=False, refresh_scenery=False)
    assert calls == []          # paused anyway; set up again after the flight


def test_values_kept_as_text_are_read(qt_app, config_ui):
    class Section:
        on, off, odd = "True", "false", " yes "
    flag = config_ui._config_flag
    assert flag(Section, "on", False) is True
    assert flag(Section, "off", True) is False
    assert flag(Section, "odd", False) is True
    assert flag(Section, "missing", True) is True
