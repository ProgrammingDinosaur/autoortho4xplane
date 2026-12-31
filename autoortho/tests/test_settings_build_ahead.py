"""Step 6's setting: levels built ahead of the aircraft, in the settings window.

One switch stays the main one ("Build textures ahead of the aircraft", the
predictive build of 3.5.0 under a plainer name); the new option sits under
it, indented, and follows it.
"""

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_essentials import config_ui, isolated  # noqa: E402,F401


def test_the_option_has_a_control_on_by_default(qt_app, config_ui):
    box = config_ui.build_ahead_levels_check
    assert box.isChecked()
    assert box.objectName() == "build_ahead_levels"
    assert box.text() == "Also build the distant, less detailed levels"
    assert box.toolTip()
    assert box.accessibleName() == box.text()
    assert "build_ahead_levels_check" in config_ui.SETTINGS_WIDGET_ATTRS
    assert "build_ahead_levels_check" in config_ui.RESTART_REQUIRED_SETTINGS
    assert "streaming.build_ahead_levels" in config_ui.WIDGET_BOUND_SETTINGS


def test_the_main_switch_says_what_it_does(qt_app, config_ui):
    main = config_ui.predictive_dds_enabled_check
    assert main.text() == "Build textures ahead of the aircraft"
    assert main.accessibleName() == main.text()
    assert "DDS" not in main.text()


def test_it_sits_under_the_main_switch_and_follows_it(qt_app, config_ui):
    main = config_ui.predictive_dds_enabled_check
    box = config_ui.build_ahead_levels_check
    assert main.parentWidget() is box.parentWidget()
    config_ui.prefetch_enabled_check.setChecked(True)
    main.setChecked(True)
    assert box.isEnabled()
    main.setChecked(False)
    assert not box.isEnabled()
    # Revert sets the boxes with signals blocked; the state still follows.
    qt_app.processEvents()
    assert config_ui.settings_session.dirty
    config_ui.on_revert()
    assert main.isChecked() and box.isEnabled()


def test_turning_it_off_is_saved_and_asks_for_a_restart(qt_app, config_ui):
    config_ui.build_ahead_levels_check.setChecked(False)
    qt_app.processEvents()
    assert config_ui.settings_session.dirty
    assert config_ui.settings_session.restart_required
    config_ui.save_config(persist=False, refresh_scenery=False)
    assert config_ui.cfg.streaming.build_ahead_levels is False
    config_ui.on_revert()


def test_search_finds_both(qt_app, config_ui):
    page = config_ui.categorized_settings_page
    found = {}
    for query in ("ahead of the aircraft", "less detailed levels"):
        page.search_edit.setText(query)
        qt_app.processEvents()
        found[query] = [page.category_list.item(i).text()
                        for i in range(page.category_list.count())]
    page.search_edit.clear()
    assert all(found.values()), found
    assert found["ahead of the aircraft"] == found["less detailed levels"]
