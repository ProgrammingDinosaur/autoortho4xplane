"""Small Windows experiment launcher. Every run starts a fresh interpreter."""
from datetime import datetime
import json
import math
from pathlib import Path
import sys
import uuid

from PySide6.QtCore import QProcess, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from .native import LAB, ROOT

QSS = """
QWidget { background:#0e1725; color:#e6eef7; font:14px 'Segoe UI'; }
QLabel#title { font-size:29px; font-weight:600; }
QLabel#badge { color:#64e2c5; font-size:12px; font-weight:650; }
QLabel#caption { color:#a2b7cf; font-size:13px; }
QLabel#progress { background:#192837; padding:12px; border-radius:8px; }
QLabel#warning { color:#efc481; }
QComboBox,QSpinBox,QPushButton { background:#1b2b40; border:1px solid #324762;
    border-radius:6px; padding:6px 12px; min-height:19px; }
QComboBox:hover,QPushButton:hover { background:#243d53; border-color:#50718c; }
QComboBox:disabled,QSpinBox:disabled,QPushButton:disabled,QCheckBox:disabled { color:#718499; }
QComboBox QAbstractItemView { background:#172537; selection-background-color:#265359; }
QPushButton#run { background:#67e2ca; color:#0d2b2b; font-weight:650; min-width:135px; }
QPushButton#run:disabled { background:#447971; }
QCheckBox { spacing:7px; }
QCheckBox::indicator { width:13px; height:13px; border:1px solid #70859f; border-radius:4px; background:#162337; }
QCheckBox::indicator:checked { border:2px solid #183548; background:#67e2ca; }
QCheckBox::indicator:disabled { background:#0d1720; border-color:#253744; }
"""


def combo(*entries):
    widget = QComboBox()
    for label, value in entries:
        widget.addItem(label, value)
    return widget


def button(text, callback):
    b = QPushButton(text)
    b.clicked.connect(callback)
    return b


def line(*widgets):
    row = QHBoxLayout()
    row.setSpacing(10)
    for widget in widgets:
        row.addWidget(widget)
    return row


def label(text, name):
    widget = QLabel(text)
    widget.setObjectName(name)
    widget.setWordWrap(True)
    return widget


class Studio(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("AutoOrtho   /   Photo Lab")
        self.setStyleSheet(QSS)
        self.setMinimumWidth(665)
        self.resize(752, 752)
        self.child, self.out, self.track = None, None, None
        self.track_shots = []
        self.closing = False
        self.gauges = None
        self.can_lock = False
        self.tiles = ROOT.parent.parent/"Output/AutoOrthoPhoto/tiles"
        self.chunks = ROOT.parent/"temp/chunks"
        self.has_data = self.tiles.is_dir() and next(self.tiles.glob("pg-*/manifest.json"), None) is not None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(29, 24, 29, 24)
        layout.setSpacing(12)
        layout.addWidget(label("AUTOORTHO    /    WINDOWS    +    XPLM", "badge"))
        layout.addWidget(label("Photo Lab", "title"))
        layout.addWidget(label("Run the current checkout with a controlled flight. X-Plane stays closed.", "caption"))
        form = QFormLayout()
        form.setHorizontalSpacing(24)
        form.setVerticalSpacing(10)
        self.source = combo(("Saved MMMX flight    /    offline", "recorded"),
                            ("Generated HTTP/2 city    /    loopback", "packets"),
                            ("Procedural buildings    /    offline", "fixture"),
                            ("Google Earth    /    live requests", "live"),
                            ("Generated district    /    local airport layout", "airport"))
        if not self.has_data:
            self.source.setCurrentIndex(2)
        self.source.model().item(0).setEnabled(self.has_data)
        self.route = combo(("Airport tour", "tour"), ("Camino Real close-up", "hotel"),
                           ("Hotel frontage", "frontage"), ("District overview", "district"),
                           ("Fly into the district", "flyin"), ("Refocus on the hotel", "refocus"),
                           ("Chase aircraft", "chase"), ("Hotel orbit", "orbit"), ("Camera turn", "turn"),
                           ("Zoom", "zoom"), ("Pause and replay", "pause"), ("Low approach", "approach"),
                           ("Single-cell detail test", "detail"))
        self.replay = button("Load track…", self.load_track)
        self.repeat = button("Reuse latest", self.reuse)
        self.repeat.setToolTip("Restore the latest camera path, size, frame rate, detail limit and captures. Choose scenery separately.")
        self.gauge_button = button("Load pressure…", self.load_pressure)
        self.gauge_button.setToolTip("Select a flight's pressure folder with one .jsonl per imagery worker.")
        self.output = combo(("Interactive flight    /    Esc to finish", "window"),
                            ("Timing run    /    offscreen", "profile"),
                            ("Frame inspection    /    pixel log + screenshots", "frames"),
                            ("Video inspection    /    pixel log + video", "video"),
                            ("Logic only    /    no GPU", "logic"),
                            ("Frame verification    /    pixel log + color hashes", "verify"))
        self.resolution = combo(("2560 × 1440", (2560, 1440)), ("1920 × 1080", (1920, 1080)),
                                ("1600 × 900", (1600, 900)), ("1280 × 720", (1280, 720)))
        self.level = combo(("Maximum L22", 22), ("Maximum L21", 21),
                           ("Maximum L20", 20), ("Maximum L19", 19), ("Maximum L18", 18), ("Maximum L16", 16))
        self.level.setCurrentIndex(self.level.findData(20))
        self.rate = combo(("60 Hz", 60), ("30 Hz", 30), ("90 Hz", 90), ("120 Hz", 120))
        self.seconds = QSpinBox()
        self.seconds.setRange(3, 3600)
        self.seconds.setValue(25)
        self.seconds.setSuffix(" s")
        self.baseline = QCheckBox("Hide meshes")
        self.baseline.setToolTip("Still run the worker and load objects, but omit the mesh draw calls.")
        self.lock = QCheckBox("Compare placements")
        self.lock.setToolTip("Load frames.csv or .aoref, select saved scenery, and use a timing or visual run.")
        self.readiness = QCheckBox("Measure late scenery")
        self.readiness.setToolTip("Compare each frame against all saved cells or fixed test buildings (84 KiB packets, 85 ms latency). Use a frame or video run.")
        self.ready = QCheckBox("Wait for worker")
        self.ready.setToolTip("Exclude worker startup and begin with a connected plugin. Keep off for cold starts.")
        self.match = QCheckBox("Replay load callbacks")
        self.match.setToolTip("Reproduce each matching asset’s SDK callback delay in frames and any recorded failure.")
        self.pressure = QCheckBox("Inject contention")
        self.ortho = QCheckBox("Local ground imagery")
        self.ortho.setChecked(self.chunks.is_dir())
        form.addRow("Scenery source", self.source)
        form.addRow("Camera route", line(self.route, self.replay, self.repeat))
        form.addRow("Experiment", self.output)
        form.addRow("Projection", line(self.resolution, self.level))
        form.addRow("Rate and duration", line(self.rate, self.seconds))
        form.addRow("Scene", line(self.ortho, self.baseline, self.lock))
        form.addRow("Imagery pressure", line(self.pressure, self.gauge_button))
        form.addRow("Flight start", line(self.ready, self.match, self.readiness))
        layout.addLayout(form)
        self.note = label("", "caption")
        self.note.setMinimumHeight(46)
        layout.addWidget(self.note)
        layout.addStretch()
        self.status = label("Ready. Press F1 in the flight window for controls.", "progress")
        self.status.setMinimumHeight(56)
        layout.addWidget(self.status)
        self.start = button("Run flight", self.launch)
        self.start.setObjectName("run")
        self.end = button("Stop", self.stop)
        self.open = button("Open report", self.open_report)
        self.folder = button("Runs folder", self.open_folder)
        layout.addLayout(line(self.start, self.end, self.open, self.folder))
        self.end.setEnabled(False)
        self.open.setEnabled(False)
        self.reference = combo(("Choose a previous run", ""))
        self.compare = button("Compare with latest", self.compare_runs)
        layout.addWidget(label("REFERENCE RUN", "badge"))
        layout.addLayout(line(self.reference, self.compare))
        for option in (self.output, self.source, self.route):
            option.currentIndexChanged.connect(self.refresh)
        for option in (self.lock, self.baseline):
            option.toggled.connect(self.refresh)
        self.refresh()
        self.history()

    def refresh(self, *unused):
        busy = bool(self.child)
        src = self.source.currentData()
        win = self.output.currentData() == "window"
        for widget in (self.source, self.route, self.output, self.resolution, self.replay,
                       self.level, self.rate, self.pressure):
            widget.setEnabled(not busy)
        self.seconds.setEnabled(not busy and not win)
        self.match.setVisible(bool(self.track and self.track.suffix.lower() == ".aoref"))
        self.match.setEnabled(not busy and not win)
        replay_sdk = self.track and self.track.suffix.lower() == ".aoref" and not win
        if replay_sdk:
            self.ready.setChecked(True)
        self.ready.setEnabled(not busy and not replay_sdk)
        self.repeat.setEnabled(not busy and bool(self.out and (self.out/"frames.csv").is_file()))
        self.gauge_button.setEnabled(not busy)
        self.pressure.setEnabled(not busy and self.gauges is None)
        self.baseline.setEnabled(not busy and self.output.currentData() != "logic")
        self.ortho.setEnabled(not busy and src in ("live", "recorded") and self.chunks.is_dir())
        self.route.setEnabled(not busy and self.track is None)
        self.lock.setEnabled(not busy and src == "recorded" and self.can_lock
                             and self.output.currentData() in ("profile", "video", "frames", "verify"))
        can_measure = (src in ("packets", "airport", "recorded")
                       and self.output.currentData() in ("frames", "video", "verify")
                       and not self.baseline.isChecked()
                       and not (self.lock.isEnabled() and self.lock.isChecked())
                       and (self.track or self.route.currentData() != "detail"))
        self.readiness.setEnabled(not busy and bool(can_measure))
        self.start.setEnabled(not busy)
        self.end.setEnabled(busy)
        self.compare.setEnabled(not busy and bool(self.out))
        if src == "live":
            message = "This run contacts the real provider through AutoOrtho. A refusal stops downloads. Use an approved data source and a location with saved terrain."
        elif src == "airport":
            message = ("Generated 15 × 15 district with installed airport boundaries. Select District overview "
                       "and Measure late scenery for a full view and distant building scores.")
        elif src == "packets":
            message = "Generated data through local TLS and curl-cffi. Choose Single-cell detail to isolate the full refinement sequence."
        elif src == "recorded":
            message = "Read-only flight exports. This checks what was saved, including the original level ceiling. No mesh downloads."
        else:
            message = "Build local geometry without a provider. The coarse and fine fixture models use levels 16 and 18."
        self.note.setObjectName("warning" if src == "live" else "caption")
        self.note.style().polish(self.note)
        self.note.setText(message)

    def history(self):
        old = self.reference.currentData()
        self.reference.clear()
        for folder in sorted((LAB/"runs").glob("*"), reverse=True):
            if (folder/"summary.json").is_file():
                if not self.out:
                    self.out = folder
                if folder != self.out:
                    self.reference.addItem(folder.name, str(folder))
        self.reference.setCurrentIndex(max(0, self.reference.findData(old)))
        self.open.setEnabled(bool(self.out and (self.out/"index.html").is_file()))
        self.compare.setEnabled(self.open.isEnabled() and self.reference.count() > 0)
        self.reference.setMaximumWidth(460)
        self.repeat.setEnabled(bool(self.out and (self.out/"frames.csv").is_file() and not self.child))

    def load_pressure(self):
        if self.gauges:
            self.gauges = None
        else:
            name = QFileDialog.getExistingDirectory(self, "Recorded imagery pressure", str(ROOT/"build"))
            if name:
                self.gauges = Path(name)
                self.pressure.setChecked(False)
        self.gauge_button.setText("Clear recorded pressure" if self.gauges else "Load pressure…")
        self.refresh()

    def reuse(self):
        if self.out:
            self.track = self.out/"frames.csv"
            self.select_track()

    def load_track(self):
        if self.track:
            self.track = None
        else:
            name, _ = QFileDialog.getOpenFileName(self, "Replay a flight track", str(LAB/"runs"),
                                                  "Flight input (frames.csv views*.csv *.trace *.aoref)")
            if name:
                self.track = Path(name)
        self.select_track()

    def select_track(self):
        self.can_lock = bool(self.track and self.track.suffix.lower() == ".aoref")
        self.track_shots = []
        self.match.setChecked(self.can_lock)
        if self.track:
            try:
                from .__main__ import parse
                settings = parse(["--track", str(self.track)])
                self.ready.setChecked(settings.ready_start)
                for widget, val in ((self.resolution, tuple(settings.size)), (self.rate, settings.fps)):
                    i = next((i for i in range(widget.count()) if widget.itemData(i) == val), -1)
                    if i == -1:
                        widget.addItem(" × ".join(map(str, val)) if isinstance(val, tuple) else f"{val} Hz", val)
                        i = widget.count()-1
                    widget.setCurrentIndex(i)
                if self.can_lock:
                    from .reference import Reference
                    self.seconds.setValue(math.floor(Reference(self.track).times[-1])+1)
                previous = self.track.parent/"summary.json"
                if self.track.name == "frames.csv" and previous.is_file():
                    meta = json.loads(previous.read_text(encoding="utf-8"))
                    self.can_lock = (meta["mode"] in ("recorded", "locked")
                                     and (self.track.parent/"objects.jsonl").is_file())
                    self.track_shots = [float(c["t"]) for c in meta.get("captures", [])]
                    self.level.setCurrentIndex(self.level.findData(meta["settings"]["max_level"]))
                    if "last_frame_s" in meta:
                        self.seconds.setValue(math.floor(meta["last_frame_s"])+1)
                    else:
                        self.seconds.setValue(math.ceil(meta["target_seconds"] or meta["frames"]/meta["fps"]))
            except (ValueError, TypeError, KeyError, OSError, SystemExit):
                self.can_lock = False
                self.status.setText("Could not read the selected track or viewport.")
                self.track = None
        self.replay.setText("Clear track" if self.track else "Load track…")
        self.refresh()
        if self.track:
            self.status.setText(f"Replay   /   {self.track.parent.name}   /   {self.track.name}")

    def command(self):
        src, route, experiment = self.source.currentData(), self.route.currentData(), self.output.currentData()
        mode = "packets" if src == "airport" else src
        cmd = ["-m", "tools.photogrammetry.simulator", "--mode", mode, "--route", route,
               "--size", *map(str, self.resolution.currentData()), "--fps", str(self.rate.currentData()),
               "--level", str(self.level.currentData()), "--out", str(self.out)]
        if self.track:
            cmd.extend(("--track", str(self.track)))
            if self.track.suffix.lower() == ".aoref" and experiment != "window" and self.match.isChecked():
                cmd.append("--match-loads")
            if (self.can_lock and src == "recorded" and self.lock.isChecked()
                    and experiment in ("profile", "video", "frames", "verify")):
                cmd.append("--lock-scene")
        cmd.append("--ready-start" if self.ready.isChecked() else "--no-ready-start")
        measure = self.readiness.isEnabled() and self.readiness.isChecked()
        if measure:
            cmd.append("--readiness")
        if src == "airport" or (src == "packets" and measure):
            cmd.extend(("--city-blocks", "--packet-kib", "84", "--latency-ms", "85"))
        if src == "airport":
            cmd.extend(("--city-radius", "7", "--airport-layout"))
        if route == "detail" and self.track is None:
            cmd.extend(("--test-cells", "1"))
        if self.ortho.isChecked() and src in ("live", "recorded"):
            cmd.extend(("--chunks", str(self.chunks)))
        if self.gauges:
            cmd.extend(("--pressure", str(self.gauges)))
        elif self.pressure.isChecked():
            cmd.append("--busy")
        if self.baseline.isChecked() and experiment != "logic":
            cmd.append("--baseline")
        if experiment == "window":
            cmd.append("--window")
        else:
            duration = self.seconds.value()
            cmd.extend(("--seconds", str(duration)))
            if experiment == "profile":
                cmd.append("--shots")
            elif experiment in ("frames", "video", "verify"):
                if experiment == "verify":
                    cmd.append("--hash-frames")
                if experiment == "video":
                    cmd.append("--video")
                shots = [t for t in self.track_shots if 0 <= t < duration]
                if not shots:
                    shots = [round(duration*f, 3) for f in (.2, .5, .8, .97)]
                cmd.extend(("--pixels", "--shots", *map(str, shots)))
            else:
                cmd.append("--logic-only")
        return cmd

    def launch(self):
        if self.child:
            return
        if self.out and (self.out/"summary.json").is_file():
            self.reference.insertItem(0, self.out.name, str(self.out))
            self.reference.setCurrentIndex(0)
        tag = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.out = LAB/"runs"/f"{tag}-{self.source.currentData()}-{self.route.currentData()}-{uuid.uuid4().hex[:6]}"
        command = self.command()
        child = self.child = QProcess(self)
        child.setProcessChannelMode(QProcess.MergedChannels)
        child.setWorkingDirectory(str(ROOT))
        child.readyReadStandardOutput.connect(self.progress)
        child.finished.connect(self.finished)
        child.errorOccurred.connect(self.problem)
        self.last = ""
        self.refresh()
        self.open.setEnabled(False)
        self.status.setText("Preparing the worker, terrain and native plugin…")
        child.start(sys.executable, command)

    def progress(self):
        if self.child:
            text = bytes(self.child.readAllStandardOutput()).decode("utf-8", errors="replace").strip()
            if text:
                self.last = text.splitlines()[-1]
                self.status.setText(self.last[-150:])

    def problem(self, value):
        if value == QProcess.FailedToStart:
            self.finished(-1)

    def finished(self, code, *args):
        if self.child:
            self.progress()
            self.child.deleteLater()
            self.child = None
        msg = "Report ready" if not code else "Run stopped"
        self.status.setText(f"{msg}   /   {self.out.name}" if (self.out/"index.html").is_file() else
                            f"Check failed   /   {self.last[-130:]}")
        self.refresh()
        self.history()
        if self.closing:
            self.close()

    def stop(self):
        if self.child:
            if self.out.is_dir():
                (self.out/"STOP").touch()
            else:
                from PySide6.QtCore import QTimer
                QTimer.singleShot(200, self.stop)
            self.end.setEnabled(False)
            self.status.setText("Finishing the current frame and saving the report…")

    def closeEvent(self, event):
        if self.child:
            event.ignore()
            self.closing = True
            self.stop()

    def open_report(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.out/"index.html")))

    def open_folder(self):
        path = LAB/"runs"
        path.mkdir(exist_ok=True, parents=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def compare_runs(self):
        from .compare import build
        ref = self.reference.currentData()
        if ref and self.out:
            out = LAB/"comparisons"/f"{self.out.name}-{uuid.uuid4().hex[:6]}"
            try:
                build(Path(ref), self.out, out)
            except (OSError, ValueError, KeyError) as exc:
                self.status.setText(f"Could not compare   /   {exc}")
                return
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(out/"index.html")))


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = Studio()
    window.show()
    sys.exit(app.exec())
