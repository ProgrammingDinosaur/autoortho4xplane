"""The Windows opt-in, installation and live diagnostics in Settings."""
from dataclasses import asdict
from pathlib import Path
import sys

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget,
)

from .styled_controls import StyledButton, ModernSpinBox
if __package__.startswith("autoortho."):
    from autoortho.photogrammetry import install
    from autoortho.photogrammetry.options import Options, LIMITS
else:
    from photogrammetry import install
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

    def __init__(self, section, path, streaming):
        super().__init__()
        self._path = path
        self._streaming = streaming
        self._plugin = ""
        self._loading = True
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        group = QGroupBox("X-Plane plugin")
        layout = QVBoxLayout(group)
        self.plugin_note = text()
        layout.addWidget(self.plugin_note)
        buttons = QHBoxLayout()
        self.install_button = StyledButton("Install plugin", primary=True)
        self.remove_button = StyledButton("Remove plugin")
        self.install_button.clicked.connect(lambda: self._change_plugin(False))
        self.remove_button.clicked.connect(lambda: self._change_plugin(True))
        buttons.addWidget(self.install_button)
        buttons.addWidget(self.remove_button)
        buttons.addStretch()
        layout.addLayout(buttons)
        layout.addWidget(text("Close X-Plane and stop streaming before changing the plugin. "
                              "AutoOrthoPhoto uses its own folder under Resources/plugins."))
        outer.addWidget(group)

        group = QGroupBox("3D scenery")
        layout = QVBoxLayout(group)
        self.enabled = QCheckBox("Enable photogrammetry on the next streaming start")
        self.show_models = QCheckBox("Show models while flying")
        layout.addWidget(self.enabled)
        layout.addWidget(text("When enabled, the camera area is sent to Google Earth to request 3D "
                              "data. No API key is used. The source may change or become unavailable. "
                              "Use only where permitted."))
        layout.addWidget(self.show_models)
        layout.addWidget(text("Clear Show models and select Apply to hide 3D scenery and pause downloads."))
        self.quality = QComboBox()
        for name in ("Low", "Medium", "High", "Custom"):
            self.quality.addItem(name, name.lower())
        form = QFormLayout()
        form.addRow("Quality", self.quality)
        self.storage = spin("storage_gb", "GiB", 1)
        self.speed = spin("max_mbps", "Mbit/s", 1)
        self.speed.setSpecialValueText(f"Automatic (up to {self.speed.maximum()} Mbit/s)")
        self.speed.setToolTip("Only unused bandwidth is available. The satellite imagery limit still applies.")
        form.addRow("Session storage", self.storage)
        form.addRow("Download ceiling", self.speed)
        layout.addLayout(form)
        self.description = text()
        layout.addWidget(self.description)
        self.custom = QWidget()
        custom = QFormLayout(self.custom)
        custom.setContentsMargins(0, 4, 0, 0)
        self.level = QComboBox()
        self.level.addItems(["16", "18"])
        self.near = spin("near_m", "m", 500)
        self.far = spin("far_m", "m", 500)
        self.cells = spin("max_cells", "cells", 50)
        self.graphics = spin("vram_budget_mb", "MiB", 64)
        for label, control in (
            ("Near detail", self.near), ("Outer radius", self.far), ("Detail level", self.level),
            ("Visible cells", self.cells), ("Graphics ceiling", self.graphics),
        ):
            custom.addRow(label, control)
        layout.addWidget(self.custom)
        outer.addWidget(group)

        group = QGroupBox("Live status")
        layout = QVBoxLayout(group)
        self.summary = text()
        self.details = text()
        layout.addWidget(self.summary)
        layout.addWidget(self.details)
        outer.addWidget(group)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._status)
        self.restore(section)
        self.enabled.toggled.connect(self._edited)
        self.show_models.toggled.connect(self._edited)
        for box in (self.quality, self.level):
            box.currentIndexChanged.connect(self._edited)
        for box in (self.storage, self.speed, self.near, self.far, self.cells, self.graphics):
            box.valueChanged.connect(self._edited)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_path()
        self.timer.start()

    def refresh_path(self):
        self._check_plugin()
        self._status()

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
            self.plugin_note.setText(f"{line}  ·  {Path(path)}")
        except (OSError, install.SetupError, ValueError) as exc:
            self._plugin = ""
            self.plugin_note.setText(str(exc))
        self.install_button.setText("Update plugin" if self._plugin == "update" else "Install plugin")

    def _change_plugin(self, remove):
        try:
            if self._streaming():
                return
            install.change(self._path(), remove)
            self._check_plugin()
            if remove:
                self.enabled.setChecked(False)
        except (OSError, ValueError, install.SetupError) as exc:
            self.plugin_note.setText(f"Plugin change failed. {exc}")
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
        if self._plugin != "ready":
            message = "Install the matching plugin before starting photogrammetry."
        elif not running:
            message = ("Ready for the next streaming start." if self.enabled.isChecked()
                       else "Photogrammetry is off.")
        elif not self.enabled.isChecked() and not info.get("protocol"):
            message = "Photogrammetry is off."
        else:
            message = info.get("message", "Start streaming again to enable photogrammetry.")
        self.summary.setText(message)
        if info.get("protocol") and running and self._plugin == "ready":
            link = "Connected" if info.get("linked") else "Waiting for X-Plane"
            performance = ""
            if info.get("frames"):
                performance = (
                    f"\n{info['fps']:.1f} FPS  ·  p95 {info['frame_p95_ms']} ms  ·  "
                    f"Last placement {info['load_ms']} ms"
                )
            self.details.setText(
                f"{link}  ·  Plugin protocol {info['protocol']}  ·  {info['source']}\n"
                f"{info['active']} visible  ·  {info['loading']} loading  ·  "
                f"{info['load_failures']} load failures\n"
                f"{info['source_bytes']/1_000_000:.1f} MB received  ·  "
                f"{info['disk_mb']:.1f} MiB stored  ·  {info['protected_mb']:.1f} MiB in use\n"
                f"Worker {info.get('worker_mb', 0):.0f} MiB  ·  "
                f"Estimated graphics {info['graphics_mb']} / {info['graphics_limit_mb']} MiB  ·  "
                f"{info['frame_over_50']} frames over 50 ms\n"
                f"{info.get('completed', 0)} models ready  ·  {info.get('reused', 0)} reused  ·  "
                f"{info.get('skipped', 0)} skipped  ·  {info.get('errors', 0)} errors{performance}"
            )
        else:
            self.details.setText("Working files stay under Output/AutoOrthoPhoto. "
                                 "The satellite cache is separate.")

    def snapshot(self):
        return tuple(asdict(Options(
            enabled=self.enabled.isChecked(), show_models=self.show_models.isChecked(),
            quality=self.quality.currentData(), near_m=self.near.value(), far_m=self.far.value(),
            max_level=int(self.level.currentText()), max_cells=self.cells.value(),
            storage_gb=self.storage.value(), max_mbps=self.speed.value(),
            vram_budget_mb=self.graphics.value(),
        )).items())

    def restore(self, section):
        self._loading = True
        values = Options.read(section)
        self.enabled.setChecked(values.enabled)
        self.show_models.setChecked(values.show_models)
        self.quality.setCurrentIndex(self.quality.findData(values.quality))
        self.level.setCurrentText(str(values.max_level))
        self.near.setValue(values.near_m)
        self.far.setMinimum(values.near_m)
        self.far.setValue(values.far_m)
        self.cells.setValue(values.max_cells)
        self.graphics.setValue(values.vram_budget_mb)
        self.storage.setValue(values.storage_gb)
        self.speed.setValue(values.max_mbps)
        self._loading = False
        self._describe()

    def _describe(self):
        values = Options.read(dict(self.snapshot())).effective()
        self.custom.setVisible(values.quality == "custom")
        self.description.setText(
            f"Up to {values.far_m/1000:g} km out, level {values.max_level} near the camera. "
            f"At most {values.max_cells} cells and {values.vram_budget_mb:,} MiB of estimated graphics "
            "memory. AutoOrtho can reduce detail to protect the simulator."
        )
        self.show_models.setEnabled(self.enabled.isChecked())
        self._status()

    def _edited(self, *_):
        if self._loading:
            return
        self.far.setMinimum(self.near.value())
        self._describe()
        self.changed.emit()
