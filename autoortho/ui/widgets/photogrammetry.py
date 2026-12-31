"""3D scenery options, installation and live diagnostics in Settings."""
from dataclasses import asdict
from pathlib import Path
import shutil
import sys

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget,
)

from .saved_3d import wrap_path
from .styled_controls import StyledButton, ModernSpinBox
from ..readiness import format_iec_bytes
if __package__.startswith("autoortho."):
    from autoortho import cache_budget
    from autoortho.photogrammetry import install
    from autoortho.photogrammetry.cache_policy import EARTH
    from autoortho.photogrammetry.options import Options, LIMITS
else:
    import cache_budget
    from photogrammetry import install
    from photogrammetry.cache_policy import EARTH
    from photogrammetry.options import Options, LIMITS


def text(value=""):
    label = QLabel(value)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def spin(name, suffix, step):
    control = ModernSpinBox()
    control.setRange(*LIMITS[name])
    control.setSuffix(" " + suffix)
    control.setSingleStep(step)
    return control


class PhotoSettings(QWidget):
    changed = Signal()
    open_map_requested = Signal()

    def __init__(self, section, path, streaming):
        super().__init__()
        self._path = path
        self._streaming = streaming
        self._plugin = ""
        self._saved = Options.read(section)
        self._total_gb = 30
        self._managed = True
        self._cache_summary = None
        self.session_bytes = self.expanding_bytes = 0
        self._layer_notice = ""
        self._layer_path = None
        self._layer_problem = False
        self._loading = True
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.plugin_group = QGroupBox("X-Plane plugin")
        layout = QVBoxLayout(self.plugin_group)
        self.plugin_note = text()
        self.plugin_note.setMinimumWidth(1)
        buttons = QHBoxLayout()
        buttons.addWidget(self.plugin_note, 1)
        self.install_button = StyledButton("Install plugin", primary=True)
        self.remove_button = StyledButton("Remove plugin")
        self.install_button.clicked.connect(lambda: self._change_plugin(False))
        self.remove_button.clicked.connect(lambda: self._change_plugin(True))
        buttons.addWidget(self.install_button)
        buttons.addWidget(self.remove_button)
        layout.addLayout(buttons)
        self.plugin_help = text("Close X-Plane and stop streaming before changing the plugin.")
        self.plugin_help.setToolTip("AutoOrthoPhoto uses its own folder under Resources/plugins.")
        layout.addWidget(self.plugin_help)
        outer.addWidget(self.plugin_group)

        group = QGroupBox("3D scenery")
        layout = QVBoxLayout(group)
        self.enabled = QCheckBox("Enable photogrammetry on the next streaming start")
        layout.addWidget(self.enabled)
        self.hidden_notice = text("Models are turned off in Advanced. Select Apply after changing this setting.")
        layout.addWidget(self.hidden_notice)
        if sys.platform != "win32":
            layout.addWidget(text("Flight testing so far has been on Windows only."))

        form = QFormLayout()
        self.quality = QComboBox()
        for name in ("Low", "Medium", "High", "Custom"):
            self.quality.addItem(name, name.lower())
        form.addRow("Quality", self.quality)
        self.storage = spin("storage_gb", "GiB", 1)
        self.storage.setSpecialValueText("Automatic")
        self.storage.setToolTip("Working files in Output/AutoOrthoPhoto on X-Plane's drive. Automatic takes a fifth of its free "
                                "space, from 8 to 28 GiB. More room allows more detail, and places you return to appear at once.")
        self.speed = spin("max_mbps", "Mbit/s", 1)
        self.speed.setSpecialValueText("Automatic (no limit)")
        self.speed.setToolTip("Automatic uses the whole connection. 3D scenery slows down in steps when satellite "
                              "images arrive late because of it, or when the processor is more than 80% busy. "
                              "Your download limit for all of AutoOrtho still applies.")
        form.addRow("Session storage", self.storage)
        form.addRow("Download ceiling", self.speed)
        layout.addLayout(form)
        self.custom = QWidget()
        custom = QFormLayout(self.custom)
        custom.setContentsMargins(0, 4, 0, 0)
        self.level = QComboBox()
        self.level.addItems(["16", "18", "19", "20", "21", "22"])
        self.level.setToolTip("Sharpest level for the buildings around the camera. Level 20 covers about "
                              "450 m. Levels 21 and 22 are for the closest streets at low speed.")
        self.near = spin("near_m", "m", 500)
        self.near.setToolTip("Sharp buildings reach this far from the aircraft first, and further ahead than "
                             "behind in flight. They go up to four times as far once everything inside is done.")
        self.far = spin("far_m", "m", 500)
        self.cells = spin("max_cells", "cells", 50)
        self.cells.setToolTip("The starting target can grow when more graphics memory is available.")
        self.graphics = spin("graphics_budget_mb", "MiB", 128)
        self.graphics.setSpecialValueText("Automatic")
        self.graphics.setKeyboardTracking(False)  # Validate after typing the whole number.
        self.graphics.setToolTip("Automatic aims to keep one sixteenth of graphics memory free "
                                 "(512 to 1,024 MiB). It adds detail only with twice that much to spare. "
                                 "On systems with shared memory it also protects free RAM. "
                                 "Choose a ceiling of at least 128 MiB or set 0 for Automatic.")
        for label, control in (
            ("Near detail", self.near), ("Outer radius", self.far), ("Detail level", self.level),
            ("Visible cells", self.cells), ("Graphics ceiling", self.graphics),
        ):
            custom.addRow(label, control)
        layout.addWidget(self.custom)
        outer.addWidget(group)

        group = QGroupBox("Saved 3D scenery")
        layout = QVBoxLayout(group)
        self.save_models = QCheckBox("&Keep 3D scenery between flights")
        self.save_models.setToolTip("Use a share of the disk cache starting with the next flight. "
                                    "Saved models still expire and require an internet connection. "
                                    "Turning this off offers to clear saved models when you apply settings.")
        layout.addWidget(self.save_models)
        self.cache_size = spin("cache_gb", "GiB", 1)
        self.cache_size.setMinimum(1)
        self.cache_size.setAccessibleName("Space for saved 3D scenery")
        self.cache_form = QFormLayout()
        self.cache_form.addRow("Cache limit", self.cache_size)
        layout.addLayout(self.cache_form)
        self.cache_split = text()
        self.cache_usage = text()
        layout.addWidget(self.cache_split)
        layout.addWidget(self.cache_usage)
        self.open_cache_map = StyledButton("Open Cache Map")
        self.open_cache_map.setAccessibleName("Open Cache Map for saved 3D scenery")
        self.open_cache_map.clicked.connect(self.open_map_requested)
        layout.addWidget(self.open_cache_map, alignment=Qt.AlignmentFlag.AlignLeft)
        outer.addWidget(group)

        # The settings window places this group in Advanced. Keep one owner
        # for all 3D edits, including Apply, Revert and restart detection.
        self.building_options = QGroupBox("Photogrammetry")
        layout = QVBoxLayout(self.building_options)
        self.show_models = QCheckBox("Show models while flying")
        layout.addWidget(self.show_models)
        layout.addWidget(text(
            "Uncheck and select Apply to hide models and pause 3D downloads during a flight. "
            "You may need to restart X-Plane to restore its original scenery."))
        self.keep_original_buildings = QCheckBox("Keep original buildings")
        layout.addWidget(self.keep_original_buildings)
        layout.addWidget(text(
            "Keep X-Plane's buildings and trees alongside the 3D models. They may overlap."))
        self.hide_roads = QCheckBox("Hide roads, street lamps and traffic")
        self.hide_roads.setObjectName("hide_roads")
        self.hide_roads.setAccessibleName(self.hide_roads.text())
        self.hide_roads.setToolTip("Leave this off to keep X-Plane's roads, street lamps and moving cars.")
        layout.addWidget(self.hide_roads)
        layout.addWidget(text(
            "X-Plane places street lamps and cars on its roads, so all three disappear together. "
            "Parks and buildings may look darker at night. Bridges, railways and power lines can also disappear."))
        layout.addWidget(text(
            "Building and road settings apply in mapped 3D areas, even beyond the visible models. "
            "Stop streaming and close X-Plane. Select Apply, start streaming, then open X-Plane."))

        self.live_group = QGroupBox("Live status")
        layout = QVBoxLayout(self.live_group)
        self.summary = text()
        self.details = text()
        self.details.setToolTip(
            "Each count includes models with any area at that level or higher. "
            "A model may contain several detail levels and may be outside the camera view.")
        layout.addWidget(self.summary)
        self.building_status = text()
        self.building_status.setToolTip(
            "X-Plane reads this while it loads scenery, so start streaming before X-Plane. "
            "It covers the mapped 3D areas, including places beyond the visible models. "
            "Scenery packs above the AutoOrtho layer keep their original scenery. "
            "To change what AutoOrtho hides, see Photogrammetry in Advanced. "
            "AutoOrtho backs up scenery_packs.ini "
            "under Output/AutoOrtho Building Backups before it changes the order.")
        layout.addWidget(self.building_status)
        layout.addWidget(self.details)
        outer.addWidget(self.live_group)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._status)
        self.restore(section)
        self.enabled.toggled.connect(self._edited)
        self.show_models.toggled.connect(self._edited)
        self.save_models.toggled.connect(self._edited)
        self.cache_size.valueChanged.connect(self._edited)
        self.keep_original_buildings.toggled.connect(self._edited)
        self.hide_roads.toggled.connect(self._edited)
        for box in (self.quality, self.level):
            box.currentIndexChanged.connect(self._edited)
        for box in (self.storage, self.speed, self.near, self.far, self.cells, self.graphics):
            box.valueChanged.connect(self._edited)

    @property
    def cache_gb(self):
        return self.cache_size.value() if self.save_models.isChecked() else 0

    def set_cache_total(self, total, managed=True):
        self._total_gb = int(total)
        self._managed = managed
        if not self.save_models.isChecked():
            self.cache_size.blockSignals(True)
            self.cache_size.setValue(max(1, min(5, self._total_gb-1)))
            self.cache_size.blockSignals(False)
        self._describe_cache()

    def set_cache_summary(self, summary):
        self._cache_summary = summary
        self._describe_cache()

    def _describe_cache(self, live=None):
        total, amount = self._total_gb, self.cache_gb
        enabled = self.save_models.isChecked()
        self.save_models.setEnabled(enabled or (EARTH.enabled and total >= 2))
        self.cache_size.setEnabled(enabled and EARTH.enabled and total >= 2)
        self.cache_form.setRowVisible(self.cache_size, enabled)
        try:
            split = cache_budget.split_budget(total << 30, amount << 30)
            note = f"{total} GiB total  ·  {split.imagery >> 30} GiB imagery  ·  {amount} GiB saved 3D."
            if enabled:
                note += f" Models expire after at most {EARTH.lifetime // 86400} days."
            if total < 2:
                note += " Set a disk cache of at least 2 GiB to keep models."
        except ValueError as exc:
            note = f"{total} GiB total. {exc} Change the total in Setup & Storage or reduce saved 3D."
        if not EARTH.enabled:
            note = "Saving is unavailable for this source."
        if not self._managed:
            note += " Automatic imagery cleanup is off. The 3D limit still applies."
        self.cache_split.setText(note)
        self.cache_split.setVisible(enabled or total < 2 or not EARTH.enabled)
        usage = ""
        summary = self._cache_summary
        if live and (enabled or live.get("disk") or live.get("problem") or live.get("quota")):
            usage = live.get("problem") or (
                f"Saved 3D uses {format_iec_bytes(live.get('disk'))}  ·  "
                f"{format_iec_bytes(live.get('protected'))} kept  ·  "
                f"{live.get('persistent', 0)+live.get('workspace', 0):,} restored this flight")
            if live.get("quota"):
                usage += "  ·  Saving limited by available space"
        elif summary and (enabled or summary.problem or summary.saved.disk or summary.saved.retiring):
            saved = summary.saved
            usage = summary.problem or (
                f"Saved 3D uses {format_iec_bytes(saved.disk)}  ·  {format_iec_bytes(saved.protected)} kept")
            if saved.retiring:
                usage += f"  ·  {format_iec_bytes(saved.retiring)} awaiting removal"
            if amount and saved.protected >= amount << 30:
                usage += "  ·  Kept models fill the allowance"
        self.cache_usage.setText(usage)
        self.cache_usage.setVisible(bool(usage))

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_path()
        self._position_plugin()
        self.timer.start()

    def _position_plugin(self):
        # Move only on entry or after a plugin action, never during a live refresh.
        ready = self._plugin == "ready"
        layout = self.layout()
        index = 1 if ready else 0
        if layout.indexOf(self.plugin_group) == index:
            return
        layout.removeWidget(self.plugin_group)
        layout.insertWidget(index, self.plugin_group)

        # Moving a group in a layout does not update Qt's keyboard focus chain.
        plugin = (self.install_button, self.remove_button)
        scenery = (self.enabled, self.quality, self.storage, self.speed,
                   self.near, self.far, self.level, self.cells, self.graphics)
        order = scenery + plugin if ready else plugin + scenery
        for first, second in zip(order, order[1:]):
            QWidget.setTabOrder(first, second)

    def refresh_path(self):
        self._check_plugin()
        self._describe()  # Also refreshes the live status.

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def _check_plugin(self):
        try:
            path = self._path()
            state = install.status(path)
            self._plugin = state
            line = {"ready": "Plugin installed", "missing": "Plugin required",
                    "update": "Plugin update required"}[state]
            self.plugin_note.setText(wrap_path(f"{line}  ·  {Path(path)}"))
        except (OSError, install.SetupError, ValueError) as exc:
            self._plugin = ""
            self.plugin_note.setText(wrap_path(exc))
        self.install_button.setText("Update plugin" if self._plugin == "update" else "Install plugin")
        self.install_button.setVisible(self._plugin in ("missing", "update"))
        self.remove_button.setVisible(self._plugin in ("ready", "update"))
        self.plugin_help.setVisible(bool(self._plugin))

    def _change_plugin(self, remove):
        try:
            if self._streaming():
                return
            install.change(self._path(), remove)
            self._check_plugin()
            self._position_plugin()
            if remove:
                self._layer_notice = ""
                self._layer_path = None
                self._layer_problem = False
                self.enabled.setChecked(False)
            elif self._saved.enabled:
                self._layer_path = None
                self.apply_building_layer(self._saved)
        except (OSError, ValueError, install.SetupError) as exc:
            self.plugin_note.setText(wrap_path(f"Plugin change failed. {exc}"))
        self._status()

    def apply_building_layer(self, section):
        """Only after a successful Apply or plugin installation. Never write on Preview or Revert."""
        previous = self._saved
        self._saved = options = Options.read(section)
        buildings, roads = options.exclusions
        enabled = buildings or roads
        path = self._path()
        if self._streaming():
            self._layer_path = None
            return
        if (options.exclusions == previous.exclusions and self._layer_path == path
                and not self._layer_problem and self._plugin == "ready"):
            return  # Changing quality alone does not need another registration.
        self._layer_path = path
        self._layer_notice = ""
        self._layer_problem = False
        try:
            if __package__.startswith("autoortho."):
                from autoortho.photogrammetry import exclusion_layer
            else:
                from photogrammetry import exclusion_layer
            if install.status(path) != "ready":
                self._layer_path = None
                return
            # Registered but switched off. Only streaming provides the models.
            layer = exclusion_layer.arm(install.xplane_root(path), enabled, active=False,
                                        auto_buildings=buildings, hide_roads=roads)
            if enabled:
                self._layer_problem = layer is None
                self._layer_notice = ("Ready to hide the selected scenery in mapped 3D areas."
                                      if layer is not None else "Building layer unavailable. Originals kept.")
        except (OSError, install.SetupError, ValueError, RuntimeError) as exc:
            self._layer_problem = True
            action = "Building layer unavailable" if enabled else "Could not remove the building layer"
            self._layer_notice = f"{action}. {exc}"
        self._status()

    def _status(self):
        running = self._streaming()
        self.install_button.setEnabled(not running and self._plugin in ("missing", "update"))
        self.remove_button.setEnabled(not running and self._plugin in ("ready", "update"))
        info = {}
        for module in ("autoortho.photogrammetry.supervisor", "photogrammetry.supervisor"):
            if module in sys.modules:
                info = sys.modules[module].status()
                if info:
                    break
        self.session_bytes = int((info.get("disk_mb") or 0)*(1 << 20)) if running else 0
        self.expanding_bytes = int((info.get("reserved_mb") or 0)*(1 << 20)) if running else 0
        self._describe_cache(info.get("saved_3d") if running else None)
        if running and info.get("denied") and info.get("message"):
            message = info["message"]
        elif self._plugin != "ready":
            message = "Install the matching plugin before starting photogrammetry."
        elif not running:
            message = ("Ready for the next streaming start." if self.enabled.isChecked()
                       else "Photogrammetry is off.")
        elif not self.enabled.isChecked() and not info.get("protocol"):
            message = "Photogrammetry is off."
        else:
            message = info.get("message", "Start streaming again to enable photogrammetry.")
        notice = self._building_notice(running, info)
        self.building_status.setText(notice)
        self.building_status.setVisible(bool(notice))
        self.summary.setText(message)
        active = running and bool(info.get("protocol")) and self._plugin == "ready"
        self.live_group.setVisible(bool(notice or active or self.enabled.isChecked()
                                        or (running and info.get("message"))))
        self.details.setVisible(active)
        if active:
            link = "Connected" if info.get("linked") else "Waiting for X-Plane"
            performance = ""
            if info.get("frames"):
                performance = (
                    f"\n{info['fps']:.1f} FPS  ·  p95 {info['frame_p95_ms']} ms  ·  "
                    f"Last placement {info['load_ms']} ms"
                )
            inventory = self._index_details(info.get("photo_index"))
            self.details.setText(
                f"{link}  ·  Plugin protocol {info['protocol']}  ·  {info['source']}\n"
                f"{info['active']} active  ·  {info['loading']} loading  ·  {info['load_failures']} load failures\n"
                f"{info.get('active_refined', 0)} at level 19+  ·  {info.get('active_deep', 0)} at level 20+  ·  "
                f"{info.get('active_l21', 0)} at level 21+  ·  {info.get('active_l22', 0)} at level 22\n"
                f"{info['source_bytes']/1_000_000:.1f} MB received  ·  "
                f"{info['disk_mb']:.1f} MiB stored  ·  {info['protected_mb']:.1f} MiB in use\n"
                f"Worker {info.get('worker_mb', 0):.0f} MiB  ·  "
                f"Estimated graphics {info['graphics_mb']} / {info['graphics_limit_mb']} MiB  ·  "
                f"{info['frame_over_50']} frames over 50 ms\n"
                f"{info.get('completed', 0)} models ready  ·  {info.get('reused', 0)} reused  ·  "
                f"{info.get('skipped', 0)} skipped  ·  {info.get('errors', 0)} errors{performance}{inventory}"
            )
        else:
            self.details.clear()

    @staticmethod
    def _index_details(status):
        if not status:
            return ""
        local, shared = status.get("reused", 0), status.get("shared", 0)
        scanned, revision = status.get("decoded", 0), status.get("revision", 0)
        text = ""
        if local or shared or scanned:
            text = f"\nBuilding layers  ·  {local} cached  ·  {shared} downloaded  ·  {scanned} scanned"
        source = status.get("map_source")
        if source == "github" and revision:
            area = {"interior": "Coverage nearby", "mixed": "Partial coverage",
                    "outside": "Outside mapped area"}.get(status.get("area"), "Coverage unknown")
            text += f"\nGitHub index {revision}  ·  {area}  ·  Buildings checked locally"
        elif status.get("built_in"):
            text += "\nBuilt-in 3D map suggests coverage nearby. Buildings are checked locally."
        elif source == "bundled":
            text += "\nBuilt-in 3D map  ·  Coverage unknown  ·  Buildings checked locally"
        elif text and revision and status.get("area") in ("interior", "mixed", "outside"):
            text += f"  ·  Index {revision}"
        if status.get("staged"):
            text += ("\nCoverage map ready for the next start. Close X-Plane and restart AutoOrtho. "
                     "Start streaming before reopening X-Plane.")
        if source in ("github", "bundled"):
            text += "\n3D coverage data © Google Maps"
        return text

    def _building_notice(self, running, info):
        # Live evidence takes precedence over edits for the next start.
        if running and info.get("building_status"):
            return info["building_status"]
        current = self._layer_path == self._path()
        if current and self._layer_problem and not running:
            return self._layer_notice
        if not self.enabled.isChecked() or not self.show_models.isChecked():
            return ""
        buildings = not self.keep_original_buildings.isChecked()
        roads = self.hide_roads.isChecked()
        if not buildings and not roads:
            return "Keep original buildings is on in Advanced. Buildings may overlap 3D models."
        if self._plugin != "ready" or running:
            return ""
        if self._saved.exclusions == (buildings, roads):
            notice = (self._layer_notice if current and self._layer_notice else
                      "Selected scenery can be hidden in mapped 3D areas.")
        else:
            notice = "Select Apply to hide the selected scenery. AutoOrtho backs up scenery_packs.ini first."
        return (notice + " Buildings may overlap on first use. Once the coverage map arrives, "
                "close X-Plane and restart AutoOrtho. Start streaming before X-Plane.")

    def snapshot(self):
        return tuple(asdict(Options(
            enabled=self.enabled.isChecked(), show_models=self.show_models.isChecked(),
            auto_buildings=not self.keep_original_buildings.isChecked(), hide_roads=self.hide_roads.isChecked(),
            quality=self.quality.currentData(), near_m=self.near.value(), far_m=self.far.value(),
            max_level=int(self.level.currentText()), max_cells=self.cells.value(),
            storage_gb=self.storage.value(), max_mbps=self.speed.value(), cache_gb=self.cache_gb,
            graphics_budget_mb=self.graphics.value(),
        )).items())

    def restore(self, section):
        self._loading = True
        values = Options.read(section)
        self.enabled.setChecked(values.enabled)
        self.show_models.setChecked(values.show_models)
        self.keep_original_buildings.setChecked(not values.auto_buildings)
        self.hide_roads.setChecked(values.hide_roads)
        self.quality.setCurrentIndex(self.quality.findData(values.quality))
        self.level.setCurrentText(str(values.max_level))
        self.near.setValue(values.near_m)
        self.far.setMinimum(values.near_m)
        self.far.setValue(values.far_m)
        self.cells.setValue(values.max_cells)
        self.graphics.setValue(values.graphics_budget_mb)
        self.storage.setValue(values.storage_gb)
        self.save_models.setChecked(values.cache_gb > 0)
        self.cache_size.setValue(values.cache_gb or max(1, min(5, self._total_gb-1)))
        self.speed.setValue(values.max_mbps)
        self._loading = False
        self._describe()

    def _describe(self):
        values = Options.read(dict(self.snapshot())).effective()
        self.custom.setVisible(values.quality == "custom")
        detail = (f"Level 18 nearby, rising to level {values.max_level} around the camera."
                  if values.max_level >= 19 else f"Level {values.max_level} near the camera.")
        limits = (f"The graphics ceiling is {values.graphics_budget_mb:,} MiB."
                  if values.graphics_budget_mb else
                  "Automatic aims to keep 512 to 1,024 MiB of graphics memory free.")
        if not values.storage_gb:
            self.storage.setSpecialValueText(self._automatic_storage(values))
        self.quality.setToolTip(
            f"Up to {values.far_m/1000:g} km out. {detail} "
            f"The starting target of {values.max_cells} areas can grow with available graphics memory. "
            f"{limits} If X-Plane slows down, the most distant detail goes first."
        )
        self.show_models.setEnabled(self.enabled.isChecked())
        self.hidden_notice.setVisible(self.enabled.isChecked() and not self.show_models.isChecked())
        visible = self.enabled.isChecked() and self.show_models.isChecked()
        self.keep_original_buildings.setEnabled(visible)
        self.hide_roads.setEnabled(visible)
        self._status()

    def _automatic_storage(self, values):
        """Show the current budget when the drive is available."""
        try:
            free = shutil.disk_usage(self._path()).free
        except (OSError, TypeError, ValueError):
            return "Automatic"
        return f"Automatic ({values.storage(free)/(1 << 30):.0f} GiB)"

    def _edited(self, *_):
        if self._loading:
            return
        self.far.setMinimum(self.near.value())
        if 0 < self.graphics.value() < 128:
            self.graphics.setValue(128)
            return
        self._describe()
        self.changed.emit()
