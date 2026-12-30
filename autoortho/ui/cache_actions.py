"""Stopped-boundary checks shared by Apply and cache maintenance.

The settings controller returns a decision synchronously. All filesystem work
runs in a separate thread while a modal progress dialog processes Qt events.
"""
import os
from pathlib import Path

from PySide6.QtCore import QThread, Qt
from PySide6.QtWidgets import QCheckBox, QDialog, QDialogButtonBox, QLabel, QMessageBox, QProgressBar, QVBoxLayout

from .readiness import format_iec_bytes
from .widgets import saved_3d
if __package__.startswith("autoortho."):
    from autoortho.cache_budget import GIB, from_config, split_budget
    from autoortho.photogrammetry import cache_index as photo, cache_repair
    from autoortho.photogrammetry.cache_paths import local_directory, plain
    from autoortho.utils.cache_cleanup import Scope, require_stopped
else:
    from cache_budget import GIB, from_config, split_budget
    from photogrammetry import cache_index as photo, cache_repair
    from photogrammetry.cache_paths import local_directory, plain
    from utils.cache_cleanup import Scope, require_stopped


class _Check(QThread):
    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.error = self.value = None

    def run(self):
        try:
            self.value = self.operation()
        except Exception as exc:
            self.error = exc


class _Progress(QDialog):
    def reject(self):
        # Never release the controller or claim cancellation mid-transaction.
        if not self.job.isRunning():
            super().reject()


def background(window, operation, label="Checking saved 3D scenery…"):
    dialog = _Progress(window)
    dialog.setWindowTitle("Disk cache")
    dialog.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel(label))
    bar = QProgressBar()
    bar.setRange(0, 0)
    layout.addWidget(bar)
    job = dialog.job = _Check(operation)
    job.finished.connect(dialog.accept)
    job.start()
    dialog.exec()
    job.wait()
    dialog.deleteLater()
    if job.error:
        raise job.error
    return job.value


def available(window):
    return (not getattr(window, "_runtime_locked", False) and not window.running
            and not window._thread_running(getattr(window, "cache_thread", None))
            and not getattr(window, "_applying_cache", False))


def map_busy(window):
    editor = getattr(window, "custom_map_editor", None)
    panel = getattr(editor, "cache_panel", None)
    return bool(panel and panel.busy)


def updated(window, *, refresh_map=True):
    """One rescan feeds Home, Settings and the cost guard after every edit."""
    if getattr(window, "_closing", False):
        return
    scan = getattr(window, "storage_scan_worker", None)
    if scan and scan.isRunning():
        window._rescan_cache = True
        scan.requestInterruption()
    else:
        window._start_storage_scan()
    editor = getattr(window, "custom_map_editor", None)
    if editor and editor.cache_panel and refresh_map:
        editor.cache_panel.refresh()
    if getattr(window, "phase3_active", False):
        window._refresh_stream_panel()


def _validate_folder(parent, xplane, mounts):
    # Cache paths come only from Settings. Never derive a deletion path from a catalog.
    root = Path(parent).expanduser().absolute()
    avoid = [Path(xplane)/"Output"/"AutoOrthoPhoto"] if xplane else []
    avoid.extend(mounts)
    local_directory(root/photo.ROOT, avoid)
    plain(root)
    return photo.summary(root)


def apply_budget(window):
    """A cancelled or incomplete clear keeps the applied allocation unchanged."""
    controls = getattr(window, "photo_settings", None)
    if controls is None:
        return True
    if getattr(window, "_applying_cache", False):
        return False
    cfg = window.cfg
    previous = from_config(cfg)
    parent = window.cache_dir_edit.text().strip()
    old_parent = str(cfg.paths.cache_dir)
    path_change = os.path.normcase(os.path.abspath(parent)) != os.path.normcase(os.path.abspath(old_parent))
    total = window.file_cache_slider.value()
    amount = controls.cache_gb
    if not (amount or previous.photo or previous.problem):
        return True
    if (not path_change and not previous.problem and previous.photo == amount*GIB
            and previous.total == total*GIB):
        return True
    try:
        target = split_budget(total * GIB, amount * GIB, previous.dds_pct)
        if not available(window) or map_busy(window):
            raise RuntimeError("Stop streaming, close X-Plane and finish cache tasks before changing the 3D allowance.")
        window._applying_cache = True
        if amount:
            xp = window.xplane_path_edit.text().strip()
            mounts = tuple(str(m["mountpoint"]) for m in getattr(cfg, "scenery_mounts", ())
                           if isinstance(m, dict) and m.get("mountpoint"))
            saved = background(window, lambda: _validate_folder(parent, xp, mounts))
            if saved.protected > target.photo:
                raise ValueError(f"Kept 3D models use {format_iec_bytes(saved.protected)}. Increase the "
                                 "3D allowance or stop keeping some areas in Flight Plan & Map under Scenery & Cache.")
            if (target.imagery < previous.imagery and previous.managed) or path_change:
                lines = [f"{total} GiB total  ·  {target.imagery >> 30} GiB imagery  ·  {amount} GiB saved 3D."]
                if target.imagery < previous.imagery and previous.managed:
                    lines.append("Older imagery may be removed to meet the new target.")
                if path_change:
                    lines.append("Files in the previous cache folder will stay there.")
                box = QMessageBox(QMessageBox.Icon.Question, "Apply disk cache sizes?",
                                  "\n\n".join(lines), QMessageBox.StandardButton.Cancel, window)
                use = box.addButton("Use these sizes", QMessageBox.ButtonRole.AcceptRole)
                raise_to = (previous.imagery >> 30) + amount
                enlarge = None
                if total < raise_to <= window.file_cache_slider.maximum() and previous.managed:
                    enlarge = box.addButton(f"Keep imagery space · {raise_to} GiB total",
                                            QMessageBox.ButtonRole.ActionRole)
                box.setDefaultButton(QMessageBox.StandardButton.Cancel)
                box.exec()
                if enlarge and box.clickedButton() == enlarge:
                    window.file_cache_slider.setValue(raise_to)
                elif box.clickedButton() != use:
                    return False
        elif path_change:
            return QMessageBox.question(
                window, "Change the cache folder?",
                "Saving 3D will stop. Files in the previous cache folder will stay there.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes
        else:
            preview = background(window, lambda: photo.review_all(old_parent))
            if preview and preview.removable:
                if saved_3d.confirm(window, preview, "delete") != "confirm":
                    return False
                if (window.running or getattr(window, "_runtime_locked", False) or map_busy(window)
                        or str(cfg.paths.cache_dir) != old_parent):
                    return False

                def clear():
                    require_stopped()
                    return photo.purge(old_parent, preview, allow_kept=bool(preview.protected))

                try:
                    report = background(window, clear, "Clearing saved 3D models…")
                finally:
                    updated(window)
                if report.failed or report.pending or report.cancelled:
                    raise RuntimeError("Some models could not be removed. The previous allowance was retained.")
        return True
    except Exception as exc:
        QMessageBox.warning(window, "Check disk cache settings", str(exc))
        return False
    finally:
        window._applying_cache = False


def _reset(window, parent):
    if not available(window) or map_busy(window) or parent != str(window.cfg.paths.cache_dir):
        return

    def inspect():
        require_stopped()
        return cache_repair.review(parent)

    try:
        window._applying_cache = True
        reviewed = background(window, inspect, "Looking for a damaged 3D catalog…")
        buttons = QMessageBox.StandardButton
        if QMessageBox.warning(
                window, "Reset damaged saved 3D?",
                f"This removes {reviewed.files:,} recognized files ({format_iec_bytes(reviewed.size)}). "
                "The catalog is damaged, so kept models cannot be identified. "
                "This reset removes them too. Imagery and simulator files will stay in place.",
                buttons.Yes | buttons.Cancel, buttons.Cancel) != buttons.Yes:
            return
        if QMessageBox.warning(
                window, "Remove all saved 3D, including kept models?",
                "This cannot be undone. The next flight will rebuild the models.",
                buttons.Yes | buttons.Cancel, buttons.Cancel) != buttons.Yes:
            return
        if (window.running or getattr(window, "_runtime_locked", False) or map_busy(window)
                or parent != str(window.cfg.paths.cache_dir)):
            return

        def reset():
            require_stopped()
            return cache_repair.reset(parent, reviewed)

        try:
            report = background(window, reset, "Resetting saved 3D…")
        finally:
            updated(window)
        window.update_status_bar(f"Saved 3D reset. Freed {format_iec_bytes(report.freed)}.")
    except Exception as exc:
        QMessageBox.warning(window, "Saved 3D reset stopped", str(exc))
    finally:
        window._applying_cache = False


def delete_choice(window, suggested=Scope.IMAGERY):
    """Separate, named choices. Even a total of zero conveys no deletion authority."""
    if not available(window) or map_busy(window):
        window.update_status_bar("Stop streaming and finish cache tasks before deleting data.")
        return
    parent = str(window.cfg.paths.cache_dir)
    problem = ""
    try:
        preview = background(window, lambda: photo.review_all(parent))
    except Exception:
        preview = None
        problem = "3D cache unavailable. Saved models will be left alone."
    dialog = QDialog(window)
    dialog.setWindowTitle("Delete cache data?")
    layout = QVBoxLayout(dialog)
    location = QLabel(saved_3d.wrap_path(parent))
    location.setAccessibleName(parent)
    location.setTextFormat(Qt.TextFormat.PlainText)
    location.setWordWrap(True)
    layout.addWidget(location)
    imagery = QCheckBox("Delete satellite imagery and its cache files")
    imagery.setChecked(suggested in (Scope.IMAGERY, Scope.ALL))
    layout.addWidget(imagery)
    saved = QCheckBox("Delete saved 3D scenery")
    saved.setEnabled(bool(preview and preview.removable))
    if saved.isEnabled():
        saved.setChecked(suggested in (Scope.PHOTO, Scope.ALL))
        unit = "model" if preview.count == 1 else "models"
        saved.setText(f"Delete saved 3D · {preview.count:,} {unit} · {format_iec_bytes(preview.size)} "
                      f"({format_iec_bytes(preview.kept)} kept)")
    layout.addWidget(saved)
    if preview and (preview.pending or preview.reserved):
        layout.addWidget(QLabel(f"{format_iec_bytes(preview.pending)} pending removal  ·  "
                                f"{format_iec_bytes(preview.reserved)} reserved by unfinished writes"))
    if problem:
        layout.addWidget(QLabel(problem))
    layout.addWidget(QLabel("You may need to download these files again on your next flight."))
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    reset = None
    if problem:
        reset = buttons.addButton("Check for damage…", QDialogButtonBox.ButtonRole.ActionRole)
        reset.clicked.connect(lambda: dialog.done(2))
    ok = buttons.addButton("Delete imagery", QDialogButtonBox.ButtonRole.DestructiveRole)
    ok.clicked.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
    layout.addWidget(buttons)

    def changed():
        ok.setEnabled(imagery.isChecked() or saved.isChecked())
        ok.setText("Delete all" if imagery.isChecked() and saved.isChecked() else
                   "Delete saved 3D" if saved.isChecked() else "Delete imagery")

    imagery.toggled.connect(changed)
    saved.toggled.connect(changed)
    changed()
    result = dialog.exec()
    if reset and result == 2:
        return _reset(window, parent)
    if result != QDialog.DialogCode.Accepted:
        return
    if saved.isChecked():
        if preview.protected and not saved_3d.confirm_kept(window, preview):
            return
        scope = Scope.ALL if imagery.isChecked() else Scope.PHOTO
    elif imagery.isChecked():
        scope = Scope.IMAGERY
    else:
        return
    if available(window) and not map_busy(window) and parent == str(window.cfg.paths.cache_dir):
        window.on_clean_cache(scope=scope, reviewed=preview, allow_kept=saved.isChecked())
