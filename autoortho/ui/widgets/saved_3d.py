"""Dialogs and numeric selection for the saved 3D layer. No filesystem access."""
from datetime import datetime
import re

from PySide6.QtCore import QAbstractListModel, QModelIndex, Qt, QSortFilterProxyModel
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox, QLabel, QLineEdit,
    QListView, QMessageBox, QVBoxLayout,
)

from ..readiness import format_iec_bytes
if __package__.startswith("autoortho."):
    from autoortho.photogrammetry.cache_index import bounds
else:
    from photogrammetry.cache_index import bounds


def wrap_path(value):
    """Allow Qt to wrap long folder names without changing the filesystem path."""
    return re.sub(r"(\S{22})(?=\S)", r"\1" + "\u200b", str(value))


def when(stamp):
    try:
        return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "unknown"


def area_label(key):
    if len(key) == 2:
        return f"{key[0]:+03d}{key[1]:+04d}"
    south, west, north, east = bounds(key)
    return f"{south:+.5f}° to {north:+.5f}°  ·  {west:+.5f}° to {east:+.5f}°"


def summary(usage):
    lo, hi = usage.photo_minimum, usage.photo_maximum
    levels = f"L{lo}" if lo == hi else f"L{lo}–L{hi}"
    return (f"{usage.photo_models:,} model{'s' if usage.photo_models != 1 else ''}  ·  "
            f"{format_iec_bytes(usage.photo_bytes)}  ·  {levels}")


class Areas(QAbstractListModel):
    """Format only visible rows, including polar areas outside Mercator."""

    def __init__(self, usage, parent):
        super().__init__(parent)
        self.usage = usage
        self.keys = sorted(k for k, u in usage.items() if u.has_photo)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.keys)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role == Qt.ItemDataRole.DisplayRole:
            key = self.keys[index.row()]
            item = self.usage[key]
            kept = "  ·  kept" if item.photo_protected_bytes else ""
            return f"{area_label(key)}    {summary(item)}{kept}"


def choose(parent, usage, *, smaller=False):
    dialog = QDialog(parent)
    dialog.setWindowTitle("Select saved 3D")
    form = QVBoxLayout(dialog)
    label = QLabel("Select one or more areas. Hold Ctrl or Shift to extend your selection.")
    form.addWidget(label)
    search = QLineEdit()
    search.setAccessibleName("Filter saved 3D by coordinates or detail level")
    search.setPlaceholderText("Filter by coordinates or detail level")
    form.addWidget(search)
    model = Areas(usage, dialog)
    proxy = QSortFilterProxyModel(dialog)
    proxy.setSourceModel(model)
    proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
    search.textChanged.connect(proxy.setFilterFixedString)
    view = QListView()
    view.setAccessibleName("Saved 3D areas")
    view.setUniformItemSizes(True)
    view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    view.setModel(proxy)
    form.addWidget(view)
    fine = QCheckBox("Choose smaller areas within the selected tiles")
    if not smaller:
        form.addWidget(fine)
    options = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    options.accepted.connect(dialog.accept)
    options.rejected.connect(dialog.reject)
    ok = options.button(QDialogButtonBox.StandardButton.Ok)
    ok.setEnabled(False)
    view.selectionModel().selectionChanged.connect(
        lambda *_: ok.setEnabled(bool(view.selectionModel().hasSelection())))
    form.addWidget(options)
    dialog.resize(680, 420)
    if dialog.exec() == QDialog.DialogCode.Accepted:
        return ({model.keys[proxy.mapToSource(i).row()] for i in view.selectedIndexes()},
                not smaller and fine.isChecked())
    return set(), False


def kept_label(preview):
    unit = "model" if preview.protected == 1 else "models"
    return f"{preview.protected:,} kept {unit} ({format_iec_bytes(preview.kept)})"


def confirm(parent, preview, action, *, other=""):
    """Return one of cancel, expand and confirm. Expansion requires a fresh preview."""
    verb = {"keep": "Keep saved 3D", "release": "Stop keeping 3D", "delete": "Delete saved 3D"}[action]
    n = preview.count
    size = preview.size
    if action == "release":
        n, size = preview.protected, preview.kept
    elif action == "keep":
        n, size = preview.eligible, preview.eligible_size
    lines = [f"{n:,} model{'s' if n != 1 else ''}  ·  {format_iec_bytes(size)}"]
    if preview.selection.minimum > 14:
        lines.append(f"Only L{preview.selection.minimum} and finer will be removed. "
                     f"{preview.remaining:,} coarser models will remain in the selection.")
    if action == "delete":
        if preview.reserved:
            lines.append(f"Unfinished writes reserve up to {format_iec_bytes(preview.reserved)}.")
        if preview.pending and preview.selection.cells is None:
            lines.append(f"{format_iec_bytes(preview.pending)} of earlier removals are still pending.")
        if other:
            lines.append(other)
        else:
            lines.append("Only saved 3D models will be deleted. Scenery tiles and satellite imagery will stay.")
        if preview.protected:
            lines.append(f"Includes {kept_label(preview)}.")
        if preview.outside:
            lines.append(f"The map selects by model centre. {preview.outside:,} models extend beyond "
                         "their selected area.")
        if preview.dependents:
            lines.append(f"{preview.dependents:,} related models outside the selection "
                         + ("will also be removed." if preview.selection.dependents else
                            "will stay on disk. They may need a new parent before reuse."))
        lines.append("Models may download again on a future flight.")
    elif action == "keep":
        lines.append("Keep eligible models on disk during automatic cleanup. Every flight still "
                     "checks the current source and terrain. Expired models cannot be kept.")
        if preview.expires:
            lines.append("Earliest expiry in this selection is " + when(preview.expires) + ".")
    else:
        lines.append("The files stay on disk until cleanup needs the space or the models expire.")
    box = QMessageBox(QMessageBox.Icon.Question, verb, "\n\n".join(lines),
                      QMessageBox.StandardButton.Cancel, parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    expand = None
    if action == "delete" and preview.dependents and not preview.selection.dependents:
        expand = box.addButton("Preview with related models", QMessageBox.ButtonRole.ActionRole)
    accept = box.addButton(verb, QMessageBox.ButtonRole.DestructiveRole if action == "delete"
                           else QMessageBox.ButtonRole.AcceptRole)
    accept.setEnabled(n > 0 or (action == "delete" and preview.removable and preview.selection.cells is None))
    box.setDefaultButton(QMessageBox.StandardButton.Cancel)
    box.exec()
    if expand and box.clickedButton() == expand:
        return "expand"
    if box.clickedButton() != accept:
        return "cancel"
    if action == "delete" and preview.protected and not confirm_kept(parent, preview):
        return "cancel"
    return "confirm"


def confirm_kept(parent, preview):
    return QMessageBox.warning(
        parent, "Delete kept 3D models?",
        f"Delete {kept_label(preview)} and remove protection? This cannot be undone.",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
        QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes
