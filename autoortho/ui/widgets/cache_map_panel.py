"""Cache view of the map: what AutoOrtho has stored per 1x1 degree tile.

Shows streamed base mesh and cached imagery on the shared MapCanvas, lets
the user select tiles (one by one, by box, or a whole region of the scenery
set), delete what is stored, and download tiles to keep them (their
scenery is stored now and pinned, so it works offline and is never removed
to make room). This replaces installing regions. The scanning and
file work lives in :mod:`cache_inventory`; this module is the toolbar and
the glue.
"""

from __future__ import annotations

from copy import copy
import logging
import os
import threading
import time
from typing import Callable, Iterable, Optional

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QMenu,
    QInputDialog,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

if __package__ and __package__.startswith("autoortho."):
    from autoortho import cache_inventory as ci
    from autoortho import kept_imagery
    from autoortho.ui.readiness import format_bytes, format_iec_bytes
    from autoortho.ui.task_models import TaskType
    from autoortho.ui.widgets.custom_map_editor import (
        CACHE_VIEW, PINNED_COLOR, SELECT, cell_label)
else:
    import cache_inventory as ci
    import kept_imagery
    from ui.readiness import format_bytes, format_iec_bytes
    from ui.task_models import TaskType
    from ui.widgets.custom_map_editor import (
        CACHE_VIEW, PINNED_COLOR, SELECT, cell_label)

from . import saved_3d
from .custom_map_editor import cache_fills, cells_in_box

log = logging.getLogger(__name__)

STATE_COLORS = {
    "mesh": "#4c8df6",      # streamed scenery only
    "imagery": "#e8a33d",   # imagery only
    "both": "#3fb27f",
    "photo": "#b58cff",
}
STATE_LABELS = {
    "mesh": "Scenery",
    "imagery": "Imagery",
    "both": "Both",
    "photo": "Saved 3D",
}
# Upper bounds (bytes) and colours for "Colour by size", light to dark.
SIZE_BINS = [
    (100e6, "#fde79a", "Under 100 MB"),
    (500e6, "#fbb35a", "100–500 MB"),
    (2e9, "#f0743e", "0.5–2 GB"),
    (8e9, "#d43d51", "2–8 GB"),
    (float("inf"), "#8e1b5f", "Over 8 GB"),
]
BY_STATE, BY_SIZE, BY_SET, BY_PHOTO = "state", "size", "set", "photo"
PHOTO_BINS = (
    (1 << 20, "#e0cdff", "3D under 1 MiB"),
    (10 << 20, "#bd96ff", "3D 1–10 MiB"),
    (100 << 20, "#9161ec", "3D 10–100 MiB"),
    (1 << 30, "#7044cb", "3D 100 MiB–1 GiB"),
    (float("inf"), "#5029a0", "3D 1 GiB or more"),
)
# Colours for "Colour by: Scenery set", per set id; others get the last one.
SET_COLORS = {"xp12": "#3fa7d6", "xp11": "#c77dff"}
OTHER_SET_COLOR = "#9aa0a6"
ESTIMATE_ZOOMS = (16, 17, 18)
LOCKED_TIP = "Stop AutoOrtho and X-Plane to delete or download tiles."
RESCAN_AFTER = 30.0  # seconds before showing the view scans again


def size_color(total: int) -> tuple[str, str]:
    for limit, color, label in SIZE_BINS:
        if total < limit:
            return color, label
    return SIZE_BINS[-1][1], SIZE_BINS[-1][2]


def set_label(source: str) -> str:
    return f"{ci.tile_stream.short_label(source)} set" if source else ""


def describe_cell(cell, usage: Optional["ci.CellUsage | ci.PhotoCell"], current_set: str = "") -> str:
    """Hover text for one tile."""
    title = saved_3d.area_label(cell)
    if usage is None or (usage.total == 0 and not usage.pinned):
        return f"{title}\nNothing stored"
    lines = [title + ("  ·  downloaded (kept)" if usage.pinned else "")]
    if usage.has_mesh:
        parts = []
        if usage.dsf_bytes:
            parts.append(f"base mesh {format_bytes(usage.dsf_bytes)}")
        if usage.overlay_bytes:
            parts.append(f"overlay {format_bytes(usage.overlay_bytes)}")
        if usage.mask_files:
            parts.append(f"{usage.mask_files} water mask"
                         f"{'s' if usage.mask_files != 1 else ''} "
                         f"{format_bytes(usage.mask_bytes)}")
        scenery = f"Scenery: {format_bytes(usage.mesh_bytes)}"
        if usage.mesh_set:
            scenery += f"  ·  {set_label(usage.mesh_set)}"
            if current_set and usage.mesh_set != current_set:
                scenery += f" (you use the {set_label(current_set)})"
        lines.append(scenery)
        lines.append("  " + ", ".join(parts))
    elif usage.pinned:
        lines.append("Scenery: not downloaded yet")
    if usage.has_imagery:
        detail = []
        if usage.chunk_files:
            detail.append(f"{usage.chunk_files:,} image chunks")
        if usage.dds_files:
            detail.append(f"{usage.dds_files:,} texture files")
        if usage.zooms:
            lo, hi = min(usage.zooms), max(usage.zooms)
            detail.append(f"ZL{lo}" if lo == hi else f"ZL{lo}–{hi}")
        if usage.maptypes:
            detail.append(", ".join(sorted(usage.maptypes)))
        kept = f"  ·  kept up to ZL{usage.imagery_kept}" if usage.imagery_kept else ""
        lines.append(f"Imagery: {format_bytes(usage.imagery_bytes)}{kept}")
        lines.append("  " + " · ".join(detail))
    if usage.has_photo:
        lines.append("Saved 3D  ·  " + saved_3d.summary(usage))
        if usage.photo_protected_bytes:
            lines.append(f"Kept 3D  ·  {format_iec_bytes(usage.photo_protected_bytes)}")
        if usage.photo_used:
            lines.append("Last displayed  ·  " + saved_3d.when(usage.photo_used))
        if usage.photo_expired:
            lines.append(f"{usage.photo_expired:,} expired  ·  awaiting cleanup")
        lines.append("Selected by centre. Models are checked again before reuse.")
    if usage.last_used and usage.last_used != usage.photo_used:
        lines.append("Last used: " + saved_3d.when(usage.last_used))
    return "\n".join(lines)


class _MapLayers:
    """Build immutable drawing inputs and totals on the inventory worker.

    A refresh, a mode change, a selection and a hover can all use the same
    snapshot. Only viewport-sized queries need separate fine geometry.
    """

    def __init__(self, inventory, *, fine=False):
        self.inventory = inventory
        self.stored, self.photo, self.pinned = [], [], []
        self.mixed, self.kept = [], []
        self.mesh_bytes = self.imagery_bytes = self.photo_bytes = 0
        self.mesh_cells = self.imagery_cells = self.photo_models = self.protected = 0
        groups = {mode: {} for mode in (BY_STATE, BY_SIZE, BY_SET, BY_PHOTO)}
        labels = {}

        def add(mode, cell, color, label):
            groups[mode].setdefault(color, []).append(cell)
            labels[color] = label

        for cell, u in inventory.cells.items():
            mesh, imagery, photo = u.mesh_bytes, u.imagery_bytes, u.photo_bytes
            total = mesh + imagery + photo
            if total or u.pinned:
                self.stored.append(cell)
            if u.pinned:
                self.pinned.append(cell)
            if not total:
                continue
            if u.has_photo:
                self.photo.append(cell)
                self.photo_models += u.photo_models
                self.photo_bytes += photo
                if u.photo_protected_bytes:
                    self.kept.append(cell)
                    self.protected += u.photo_protected_bytes
                for limit, color, label in PHOTO_BINS:
                    if photo < limit:
                        add(BY_PHOTO, cell, color, label)
                        break
            if fine:
                continue
            if mesh:
                self.mesh_bytes += mesh
                self.mesh_cells += 1
            if imagery:
                self.imagery_bytes += imagery
                self.imagery_cells += 1
            state = u.state if mesh or imagery else "photo"
            add(BY_STATE, cell, STATE_COLORS[state], STATE_LABELS[state])
            add(BY_SIZE, cell, *size_color(total))
            if u.has_photo and (mesh or imagery):
                self.mixed.append(cell)
            if u.dsf_bytes:
                add(BY_SET, cell, SET_COLORS.get(u.mesh_set, OTHER_SET_COLOR),
                    set_label(u.mesh_set) or "Other")

        self.layers = {}
        for mode, order in (
            (BY_STATE, STATE_COLORS.values()),
            (BY_SIZE, [c for _, c, _ in SIZE_BINS]),
            (BY_SET, [*SET_COLORS.values(), OTHER_SET_COLOR]),
            (BY_PHOTO, [c for _, c, _ in PHOTO_BINS]),
        ):
            fills = [(c, cache_fills(groups[mode][c])) for c in order if c in groups[mode]]
            self.layers[mode] = fills, [(c, labels[c]) for c, _ in fills]


class CachePanel(QWidget):
    """Toolbar and logic of the map's Cache view."""

    statusChanged = Signal(str)
    cacheChanged = Signal()           # files were deleted or downloaded
    _preview_ready = Signal(int, object)
    _scanned = Signal(int, object)    # generation, prepared layers or Exception
    _finished = Signal(object, object)  # callback, result
    _progress = Signal(int, int, int)   # done, total, bytes
    _regions_read = Signal(object)      # (regions, covered tiles) or Exception
    _imagery_progress = Signal(int, int, int)  # chunks done, total, bytes

    def __init__(self, canvas, paths: Callable[[], tuple[str, str, str]],
                 task_manager=None, parent=None,
                 imagery_options: Optional[Callable[[], dict]] = None):
        super().__init__(parent)
        self.canvas = canvas
        self._paths = paths
        # {"override": maptype override, "custom_map": CustomMapConfig or None}
        self._imagery_options = imagery_options or (lambda: {})
        self.imagery_zoom: Optional[int] = None   # last choice in the dialog
        self.task_manager = task_manager
        self.inventory: Optional[ci.CacheInventory] = None
        self._overview = self._fine_layers = None
        self.selection: set[tuple[int, int]] = set()
        self.fine_selection: set[tuple[int, int, int]] = set()
        self._bins, self._selected_bins = {}, {}
        self._outlines = []
        self._fine_request, self._fine_serial = None, 0
        self._last_photo = 0.
        self._scan_paths = None
        self.can_edit = lambda: True  # The containing window checks the runtime and other tasks.
        self._fine_timer = QTimer(self, interval=65, singleShot=True)
        self._fine_timer.timeout.connect(self._load_bins)
        self.locked = False
        self.busy = ""
        self.active = False
        self._generation = 0
        self._scanning = False
        self._scanned_at = 0.0
        self._cancel = threading.Event()
        self._message = ""
        self.mode = SELECT

        # Keep the compact toolbar for imagery alone. Separate the view
        # controls when the extra actions would widen the settings window.
        self.rows = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setSpacing(6)
        bar, views = QHBoxLayout(), QHBoxLayout()
        for group in (bar, views):
            group.setSpacing(6)
            self.rows.addLayout(group)

        self.region_combo = QComboBox()
        self.region_combo.setAccessibleName("Select a whole region of the scenery set")
        self.region_combo.addItem("Select a region…", None)
        self.region_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.region_combo.activated.connect(self._region_picked)
        self.regions: list = []           # (region id, label, cells)
        # Tiles the scenery set has; None until read (or with no set).
        self.coverage: Optional[set] = None
        bar.addWidget(self.region_combo)

        self.keep_button = QPushButton("Download…")
        self.keep_button.setAccessibleName("Download the selected tiles and keep them")
        self.keep_button.clicked.connect(self.keep_selected)
        bar.addWidget(self.keep_button)

        self.delete_button = QPushButton("Delete…")
        self.delete_button.setAccessibleName("Delete what is stored for the selected tiles")
        self.delete_button.clicked.connect(lambda: self.delete_selected())
        bar.addWidget(self.delete_button)

        self.photo_button = QToolButton()
        self.photo_button.setText("Manage 3D")
        self.photo_button.setAccessibleName("Select, keep or remove saved 3D models")
        self.photo_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.photo_button)
        self.list_photo = menu.addAction("Select areas by coordinates…", self._list_photo)
        self.keep_photo = menu.addAction("Keep saved 3D…", lambda: self._edit_photo("keep"))
        self.release_photo = menu.addAction("Stop keeping 3D…", lambda: self._edit_photo("release"))
        self.remove_fine = menu.addAction("Remove finer models…", self._remove_fine)
        self.photo_button.setMenu(menu)

        self.unkeep_button = QPushButton("Stop Keeping")
        self.unkeep_button.setAccessibleName("Stop keeping the selected tiles")
        self.unkeep_button.setToolTip(
            "The tiles stay on disk, but may be removed to make room again")
        self.unkeep_button.clicked.connect(self.unkeep_selected)
        bar.addWidget(self.unkeep_button)

        self.switch_button = QPushButton()
        self.switch_button.setAccessibleName(
            "Replace the selected tiles with the scenery set in use")
        self.switch_button.clicked.connect(self.switch_selected)
        bar.addWidget(self.switch_button)

        self.clear_button = QPushButton("Clear")
        self.clear_button.setAccessibleName("Clear the selection")
        self.clear_button.setToolTip("Clear the selection (Esc)")
        self.clear_button.clicked.connect(self.clear_selection)
        bar.addWidget(self.clear_button)
        bar.addStretch(1)

        colour_label = QLabel("Colour by")
        colour_label.setProperty("textRole", "secondary")
        views.addWidget(colour_label)
        self.colour_combo = QComboBox()
        self.colour_combo.setAccessibleName("Colour tiles by")
        self.colour_combo.addItem("What's stored", BY_STATE)
        self.colour_combo.addItem("Size", BY_SIZE)
        self.colour_combo.addItem("Scenery set", BY_SET)
        self.colour_combo.addItem("Saved 3D", BY_PHOTO)
        self.colour_combo.currentIndexChanged.connect(self._mode_changed)
        colour_label.setBuddy(self.colour_combo)
        views.addWidget(self.colour_combo)
        self.smaller = QCheckBox("Smaller areas")
        self.smaller.setAccessibleName("Select smaller areas for saved 3D only")
        self.smaller.setToolTip("Zoom in until a 1/32° area is at least 10 pixels wide, "
                                "or select by coordinates in the Manage 3D menu.")
        self.smaller.toggled.connect(self._scope_changed)
        views.addWidget(self.smaller)
        views.addWidget(self.photo_button)
        views.addStretch(1)

        self.fit_button = QPushButton("Show Stored")
        self.fit_button.setAccessibleName("Zoom the map to the tiles that are stored")
        self.fit_button.setToolTip("Zoom the map to the tiles that are stored")
        self.fit_button.clicked.connect(self.fit_to_cache)
        views.addWidget(self.fit_button)

        escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), canvas)
        escape.setContext(Qt.ShortcutContext.WidgetShortcut)
        escape.activated.connect(lambda: self.active and self.clear_selection())

        self._regions_read.connect(self._on_regions)
        self._preview_ready.connect(self._on_preview)
        self._scanned.connect(self._on_scanned)
        canvas.viewChanged.connect(self._viewport_changed)
        self._finished.connect(self._call_back)
        self._progress.connect(self._on_progress)
        self._imagery_progress.connect(self._on_imagery_progress)
        canvas.cellsPicked.connect(self._on_picked)
        self._update_actions()

    # -- view ---------------------------------------------------------------
    def activate(self):
        """The Cache view was switched on."""
        self.active = True
        self.canvas.set_view(CACHE_VIEW)
        self.canvas.set_mode(self.mode)
        self.canvas.set_selection(self.fine_selection or self.selection)
        self._viewport_changed()
        self._paint_layer()
        self.refresh_if_stale()
        self._emit_status()

    def deactivate(self):
        self.active = False

    def show_saved_3d(self):
        self.colour_combo.setCurrentIndex(self.colour_combo.findData(BY_PHOTO))
        self.colour_combo.setFocus()

    def refresh_if_stale(self):
        if self._scanning:
            return
        if self.inventory is None or time.monotonic() - self._scanned_at > RESCAN_AFTER:
            self.refresh()

    def set_runtime_locked(self, locked: bool):
        self.locked = bool(locked)
        if self.locked and self.busy:
            self._cancel.set()
        self._update_actions()
        self._emit_status()

    # -- scanning -------------------------------------------------------------
    def paths(self) -> tuple[str, str, str]:
        try:
            ao_dir, cache_dir, custom = self._paths()
        except Exception:
            log.warning("Cache view: could not read the folders", exc_info=True)
            return "", "", ""
        return str(ao_dir or ""), str(cache_dir or ""), str(custom or "")

    def refresh(self):
        self._generation += 1
        generation = self._generation
        self._scanning = True
        self._emit_status()
        folders = self.paths()
        ao_dir, cache_dir, _ = folders
        if self._scan_paths and self._scan_paths != folders:
            self.inventory = None
            self._overview = self._fine_layers = None
            self._last_photo = 0.
            self._bins.clear()
            self._outlines.clear()
            self.clear_selection()
            self._paint_layer()
        self._scan_paths = folders
        self._fine_serial += 1
        self._fine_request = None

        def stale():
            return self._generation != generation

        prepared = None

        def preview(inv):
            nonlocal prepared
            if not stale():
                prepared = _MapLayers(inv)
                self._preview_ready.emit(generation, prepared)

        on_photo = preview if self.inventory is None else None

        def work():
            try:
                inv = ci.scan(ao_dir, cache_dir, stale, on_photo=on_photo)
                if stale():
                    return
                if prepared and inv.cells == prepared.inventory.cells:
                    # No scenery or imagery changed the degree cells. Reuse
                    # the immutable geometry and keep the full scan metadata.
                    result = copy(prepared)
                    result.inventory = inv
                else:
                    result = _MapLayers(inv)
            except Exception as exc:  # reported in the status line
                log.warning("Cache view: scan failed", exc_info=True)
                result = exc
            if not stale():
                self._scanned.emit(generation, result)
                self._read_regions(ao_dir, generation)

        threading.Thread(target=work, name="cache-map-scan", daemon=True).start()

    def _read_regions(self, ao_dir: str, generation=None):
        """Read the scenery set's regions (on the scan thread)."""
        try:
            result = ci.stream_coverage(ao_dir) if ao_dir else ([], None)
        except Exception as exc:
            log.warning("Cache view: could not read the regions", exc_info=True)
            result = exc
        self._regions_read.emit((generation, result))

    def _on_regions(self, response):
        generation, result = response
        if generation is not None and (generation != self._generation or self.paths() != self._scan_paths):
            return
        regions, coverage = ([], None) if isinstance(result, Exception) else result
        self.regions = regions
        self.coverage = set(coverage) if coverage is not None else None
        if self.selection:  # a set change may leave tiles it doesn't have
            self.set_selection(c for c in self.selection if self.selectable(c))
        combo = self.region_combo
        combo.blockSignals(True)
        combo.clear()
        if regions:
            combo.addItem("Select a region…", None)
            for rid, label, cells in regions:
                combo.addItem(f"{label} ({len(cells):,} tiles)", rid)
        else:
            combo.addItem("No scenery set", None)
        combo.setCurrentIndex(0)
        combo.blockSignals(False)
        self._update_actions()

    def _region_picked(self, index: int):
        region_id = self.region_combo.itemData(index)
        self.region_combo.setCurrentIndex(0)  # a picker, not a setting
        if region_id:
            self.select_region(region_id)

    def select_region(self, region_id: str):
        """Select every tile of a region and show it."""
        for rid, label, cells in self.regions:
            if rid == region_id:
                self.smaller.setChecked(False)
                self.set_selection(cells)
                self.canvas.fit_cells(cells)
                self._message = f"{label} selected"
                self._emit_status()
                return

    def _use_snapshot(self, result):
        self._overview = result if isinstance(result, _MapLayers) else _MapLayers(result)
        self.inventory = self._overview.inventory
        self._fine_layers = None

    def _on_preview(self, generation, result):
        if generation == self._generation and self.paths() == self._scan_paths and not self.inventory:
            self._use_snapshot(result)
            self._paint_layer()
            self._update_actions()
            self._emit_status()

    def _on_scanned(self, generation: int, result):
        if generation != self._generation:
            return
        if self._scan_paths and self.paths() != self._scan_paths:
            self.refresh()
            return
        self._scanning = False
        self._scanned_at = time.monotonic()
        if isinstance(result, Exception):
            self._message = f"Could not read the cache: {result}"
            self._emit_status()
            return
        self._use_snapshot(result)
        self._last_photo = self.inventory.photo_checked or self._last_photo
        self._fine_request = None
        self._bins.clear()
        self._outlines.clear()
        self._selected_bins.clear()
        if self.fine_selection:
            self.fine_selection.clear()
            self.canvas.set_selection(())
        self._viewport_changed()
        self._paint_layer()
        self._update_actions()
        self._emit_status()

    def _mode_changed(self):
        if self.colour_combo.currentData() != BY_PHOTO:
            self.smaller.setChecked(False)
        self._viewport_changed()
        self._paint_layer()
        self._update_actions()
        self._emit_status()

    def _scope_changed(self):
        self._fine_layers = None
        self._fine_serial += 1
        self._fine_request = None
        self._bins.clear()
        self._outlines.clear()
        self.clear_selection()
        self._viewport_changed()
        self._paint_layer()

    def _viewport_changed(self):
        if not self.active:
            return
        zoomed = self.canvas.photo_selectable
        # Never broaden a fine selection on zoom-out. A numeric selection
        # outside the projection is still editable from the keyboard.
        self.smaller.setEnabled((zoomed or self.smaller.isChecked()) and not self.busy)
        if self.smaller.isChecked():
            if zoomed:
                self._fine_timer.start()
            elif self.canvas.photo_fine:
                self._fine_serial += 1
                self._fine_request = None
                self._paint_layer()
                self._emit_status()

    def _load_bins(self, degrees=None, *, pick=False):
        if not self.inventory or self.inventory.photo_error or self.busy:
            return
        if degrees is None:
            if not self.active or not self.smaller.isChecked() or not self.canvas.photo_selectable:
                return
            degrees = set(cells_in_box(*self.canvas.visible_bounds()))
        degrees = frozenset(degrees)
        request = degrees, self._generation, self.paths()
        if not pick and request == self._fine_request:
            return
        self._fine_request = None if pick else request
        self._fine_serial += 1
        serial = self._fine_serial
        _, generation, paths = request
        root = self.inventory.photo_totals

        def stale():
            return self._fine_serial != serial or self._generation != generation

        def done(result):
            if stale() or paths != self.paths():
                return
            if isinstance(result, Exception):
                self.inventory.photo_error = "3D cache unavailable"
                self._update_actions()
                self._emit_status()
                return
            totals, groups, outlines, layers = result
            if (root.root, root.revision) != (totals.root, totals.revision):
                self._message = "Saved models changed. Refreshing the map…"
                self.refresh()
                return
            if pick:
                chosen, _ = saved_3d.choose(self, groups, smaller=True)
                if not chosen or stale():
                    return
                self.colour_combo.setCurrentIndex(self.colour_combo.findData(BY_PHOTO))
                self.canvas.fit_cells(degrees)
                self._select_bins(chosen, groups)
                return
            self._bins, self._outlines, self._fine_layers = groups, outlines, layers
            self._paint_layer()
            self._update_actions()
            self._emit_status()

        def read():
            totals, bins, outlines = ci.photo.inspect(paths[1], degrees, stale, outlines=not pick,
                                                      usage_type=ci.PhotoCell)
            layers = None if pick else _MapLayers(ci.CacheInventory(cells=bins), fine=True)
            return totals, bins, outlines, layers

        self._run(read, done)

    def _select_bins(self, chosen, groups):
        self.smaller.setChecked(True)
        self.fine_selection = set(chosen)
        self._selected_bins = {c: groups[c] for c in chosen}
        self.selection.clear()
        self.canvas.set_selection(chosen)
        self._message = ""
        self._viewport_changed()
        self._paint_layer()
        self._update_actions()
        self._emit_status()

    def _list_photo(self):
        if not self.inventory:
            return
        chosen, smaller = saved_3d.choose(self, self.inventory.cells)
        if not chosen:
            return
        if smaller:
            self._load_bins(chosen, pick=True)
        else:
            self.smaller.setChecked(False)
            self.set_selection(chosen)
            self.canvas.fit_cells(chosen)

    def _paint_layer(self, *_):
        inv = self.inventory
        if inv is None:
            self.canvas.set_photo_layer()
            self.canvas.set_cache_layer([], (), [])
            return
        by = self.colour_combo.currentData()
        fine = by == BY_PHOTO and self.smaller.isChecked() and self.canvas.photo_selectable
        data = self._fine_layers if fine else self._overview
        if data is None:
            self.canvas.set_photo_layer(fine=fine)
            self.canvas.set_cache_layer([], (), [])
            return
        groups, labels = data.layers[by]
        legend = list(labels)
        pinned = data.pinned if by != BY_PHOTO else ()
        kept = data.kept if by != BY_SET else ()
        mixed = data.mixed if by == BY_STATE else ()
        if mixed:
            legend.append(("pattern:#c6a1ff", "Also saved 3D"))
        if kept:
            legend.append(("outline:#f5b9ff", "Kept 3D"))
        if pinned:
            legend.append((f"outline:{PINNED_COLOR.name()}", "Downloaded (kept)"))
        self.canvas.set_photo_layer(mixed=mixed, kept=kept, fine=fine, keys=self._bins if fine else (),
                                    outlines=self._outlines if fine else ())
        self.canvas.set_cache_layer(groups, pinned, legend, prepared=True)

    def usage(self, cell) -> Optional["ci.CellUsage | ci.PhotoCell"]:
        if len(cell) == 3:
            return self._bins.get(cell) or self._selected_bins.get(cell)
        return self.inventory.cells.get(cell) if self.inventory else None

    def hover_text(self, cell) -> str:
        if self.inventory is None:
            return f"{saved_3d.area_label(cell)}\nReading the cache…"
        if len(cell) == 3:
            return describe_cell(cell, self.usage(cell))
        if not self.selectable(cell):
            return (f"{cell_label(*cell)}\nNot in the scenery set (open water "
                    "or not covered)")
        return describe_cell(cell, self.usage(cell), self.inventory.ortho_source)

    # -- selection ------------------------------------------------------------
    def covered(self, cell) -> bool:
        """Whether the scenery set has the tile (True while unknown)."""
        return self.coverage is None or cell in self.coverage

    def selectable(self, cell) -> bool:
        """Tiles of the scenery set, and tiles with something stored (so it
        can be deleted). Open water and areas the set doesn't cover can't
        be selected: there would be nothing to download."""
        if self.covered(cell):
            return True
        usage = self.usage(cell)
        return usage is not None and bool(usage.total or usage.pinned)

    def _on_picked(self, cells: list, additive: bool):
        if not self.active:
            return
        picked = set(cells)
        if self.smaller.isChecked():
            if not self.canvas.photo_selectable:
                self._message = "Zoom in to change the smaller areas selected."
                self._emit_status()
                return
            picked &= self._bins.keys()
            chosen = ((self.fine_selection ^ picked if len(picked) == 1 else self.fine_selection | picked)
                      if additive else picked)
            self._select_bins(chosen, self._selected_bins | self._bins)
            return
        cells = {c for c in picked if len(c) == 2 and self.selectable(c)}
        left_out = len(picked) - len(cells)
        if not additive:
            selection = cells
        elif len(cells) == 1:
            selection = self.selection ^ cells
        else:
            selection = self.selection | cells
        self.set_selection(selection)
        if left_out:
            if len(picked) == 1:
                self._message = (f"{cell_label(*next(iter(picked)))} has no scenery "
                                 "in the scenery set (open water or not covered)")
            else:
                self._message = (f"{left_out:,} tile{'s' if left_out != 1 else ''} "
                                 "without scenery in the set left out")
            self._emit_status()

    def set_selection(self, cells: Iterable[tuple[int, int]]):
        self.selection = set(cells)
        self.fine_selection.clear()
        self._selected_bins.clear()
        self.canvas.set_selection(self.selection)
        self._message = ""
        self._update_actions()
        self._emit_status()

    def clear_selection(self):
        self.set_selection(())

    def stored_cells(self) -> list:
        if self.inventory is None or not self._overview:
            return []
        if self.colour_combo.currentData() == BY_PHOTO:
            return self._overview.photo
        return self._overview.stored

    def fit_to_cache(self):
        self.canvas.fit_cells(self.stored_cells())

    def selection_bytes(self, kind) -> int:
        kind = ci.Kind.read(kind)
        total = 0
        for cell in self.fine_selection or self.selection:
            usage = self.usage(cell)
            if usage is None:
                continue
            if kind & ci.Kind.MESH:
                total += usage.mesh_bytes
            if kind & ci.Kind.IMAGERY:
                total += usage.imagery_bytes
            if kind & ci.Kind.PHOTO:
                total += usage.photo_bytes
        return total

    # -- actions --------------------------------------------------------------
    def _can_change(self) -> bool:
        return not self.locked and not self.busy and self.can_edit()

    def _update_actions(self):
        fine = self.smaller.isChecked()
        has_selection = bool(self.fine_selection or self.selection)
        can_change = self._can_change() and has_selection and not self._scanning
        usable = bool(self.inventory and not self.inventory.photo_error and self._overview and self._overview.photo)
        selected = self.fine_selection or self.selection
        photo_bytes = self.selection_bytes("photo") if usable else 0
        protected = sum(u.photo_protected_bytes for u in (self.usage(c) for c in selected) if u)
        stored = bool(self.selection_bytes("both") or photo_bytes)
        photo_view = self.colour_combo.currentData() == BY_PHOTO
        self.rows.setDirection(QBoxLayout.Direction.TopToBottom if usable or photo_view
                               else QBoxLayout.Direction.LeftToRight)
        self.smaller.setVisible(photo_view)
        self.smaller.setEnabled((fine or (usable and self.canvas.photo_selectable)) and not self.busy)
        self.photo_button.setVisible(usable)
        self.list_photo.setEnabled(usable and not self.busy)
        self.keep_photo.setEnabled(can_change and photo_bytes > protected)
        self.release_photo.setEnabled(can_change and protected > 0 and usable)
        self.remove_fine.setEnabled(can_change and photo_bytes > 0)
        self.keep_button.setVisible(not fine)
        self.region_combo.setVisible(not fine)
        kept = any(u.pinned for u in (self.usage(c) for c in self.selection) if u)
        locked = LOCKED_TIP if self.locked else ""
        count = len(self.selection)
        tiles = f" {count:,} tile{'s' if count != 1 else ''}" if count else ""
        self.keep_button.setText(f"Download{tiles}…")
        self.delete_button.setText("Delete saved 3D…" if fine else f"Delete{tiles if stored else ''}…")
        self.keep_button.setEnabled(can_change and not fine)
        self.keep_button.setToolTip(locked or (
            "Download the scenery of the selected tiles (and their imagery, if "
            "you like) and keep it: it works offline and is never removed to "
            "make room" if has_selection else
            "Select tiles on the map, or a region, first"))
        self.delete_button.setEnabled(can_change and stored)
        self.delete_button.setToolTip(locked or (
            "Choose which scenery, imagery or saved 3D models to delete"
            if stored else "Nothing is stored for the selected tiles"
            if has_selection else "Select stored tiles on the map first"))
        self.unkeep_button.setVisible(kept)
        other = (ci.other_set_cells(self.inventory, self.selection)
                 if self.inventory is not None else [])
        current = set_label(self.inventory.ortho_source) if self.inventory else ""
        self.switch_button.setVisible(bool(other))
        self.switch_button.setEnabled(self._can_change() and bool(other))
        if other:
            n = len(other)
            self.switch_button.setText(
                f"Use {ci.tile_stream.short_label(self.inventory.ortho_source)} "
                f"for {n:,} tile{'s' if n != 1 else ''}…")
            self.switch_button.setToolTip(locked or (
                f"Download the {current}'s version of the selected tiles that "
                "are from another set, and delete their old files"))
        self.unkeep_button.setEnabled(can_change and kept)
        self.clear_button.setVisible(has_selection)
        self.region_combo.setEnabled(bool(self.regions))
        self.region_combo.setToolTip("Select every tile of a region" if self.regions else
                                     "Choose an installed scenery set to select a region.")
        self.fit_button.setEnabled(bool(self.stored_cells()))

    def _emit_status(self):
        parts = []
        inv = self.inventory
        if self.busy:
            parts.append(self.busy)
        elif self._scanning and inv is None:
            parts.append("Reading the cache…")
        if inv is not None:
            data = self._overview
            mesh_tiles, images = data.mesh_cells, data.imagery_cells
            parts.append(f"Scenery {format_bytes(data.mesh_bytes)} in "
                         f"{mesh_tiles} tile{'s' if mesh_tiles != 1 else ''}"
                         + (f" ({len(data.pinned)} downloaded)" if data.pinned else ""))
            parts.append(f"imagery {format_bytes(data.imagery_bytes)} in "
                         f"{images} tile{'s' if images != 1 else ''}")
            if inv.photo_error:
                stamp = "  ·  last checked " + saved_3d.when(self._last_photo) if self._last_photo else ""
                parts.append(inv.photo_error + stamp)
            elif data.photo_models:
                parts.append(f"saved 3D {format_iec_bytes(data.photo_bytes)} in {data.photo_models:,} models")
                if data.protected:
                    parts.append(f"{format_iec_bytes(data.protected)} kept")
            if inv.photo_totals.retiring:
                parts.append(f"3D removal pending for {format_iec_bytes(inv.photo_totals.retiring)}")
        if self.selection or self.fine_selection:
            count = len(self.fine_selection or self.selection)
            units = ("smaller area " if count == 1 else "smaller areas ") if self.fine_selection else ""
            size = format_iec_bytes if self.selection_bytes("photo") else format_bytes
            parts.append(f"{count} {units}selected ({size(self.selection_bytes('all'))})")
            if self.fine_selection and not self.canvas.photo_selectable:
                parts.append("zoom in to change the selected small areas")
            if self.selection_bytes("photo"):
                parts.extend(f"{label} {format_iec_bytes(self.selection_bytes(kind))}" for kind, label in
                             (("mesh", "scenery"), ("imagery", "imagery"), ("photo", "3D"))
                             if self.selection_bytes(kind))
        elif self.colour_combo.currentData() == BY_PHOTO:
            if inv and not inv.photo_error and not self._overview.photo_models:
                parts.append("No saved 3D. Check Keep 3D scenery between flights in Settings > Photogrammetry.")
            elif inv and not inv.photo_error:
                parts.append("Select by model centre. Zoom in to choose smaller areas.")
        elif inv is not None and not self.busy:
            parts.append("click a tile or drag a box to select, or pick a region; "
                         "right-drag pans, the wheel zooms")
        if self.locked:
            parts.append("stop AutoOrtho to delete or download tiles")
        if self._message:
            parts.append(self._message)
        self.statusChanged.emit(" · ".join(parts))

    def _run(self, work: Callable[[], object], done: Callable[[object], None]):
        """Run ``work`` off the UI thread and pass its result (or the
        exception it raised) to ``done`` on the UI thread."""
        def target():
            try:
                result = work()
            except Exception as exc:
                log.warning("Cache view: job failed", exc_info=True)
                result = exc
            self._finished.emit(done, result)

        threading.Thread(target=target, name="cache-map-job", daemon=True).start()

    def _call_back(self, callback, result):
        callback(result)  # bound method: queued onto the UI thread

    def _set_busy(self, text: str):
        self.busy = text
        self._update_actions()
        self._emit_status()

    def _ask_delete(self):
        """Keep the old two-kind return values when saved models are excluded."""
        mesh, imagery = self.selection_bytes("mesh"), self.selection_bytes("imagery")
        selection = self.fine_selection or self.selection
        photo = self.selection_bytes("photo")
        count = len(selection)
        dialog = QDialog(self)
        unit = "area" if self.fine_selection else "tile"
        dialog.setWindowTitle(f"Delete from {count} {unit}{'s' if count != 1 else ''}")
        layout = QVBoxLayout(dialog)
        heading = QLabel("What do you want to delete?")
        layout.addWidget(heading)
        # In Saved 3D, never preselect another layer on a mixed tile.
        photo_view = self.colour_combo.currentData() == BY_PHOTO
        mesh_check = QCheckBox(f"&Scenery ({format_bytes(mesh)})")
        mesh_check.setEnabled(mesh > 0)
        mesh_check.setChecked(mesh > 0 and not photo_view)
        layout.addWidget(mesh_check)
        layout.addWidget(self._note(
            "Downloaded again the next time you fly there if downloading while "
            "flying is on. Downloaded tiles stop being kept."))
        imagery_check = QCheckBox(f"&Imagery ({format_bytes(imagery)})")
        imagery_check.setEnabled(imagery > 0)
        imagery_check.setChecked(imagery > 0 and mesh == 0 and not photo_view)
        layout.addWidget(imagery_check)
        layout.addWidget(self._note("Downloaded again when X-Plane needs it."))
        photo_check = None
        if photo:
            models = sum(u.photo_models for u in (self.usage(c) for c in selection) if u)
            unit = "model" if models == 1 else "models"
            photo_check = QCheckBox(f"Saved &3D ({models:,} {unit}, {format_iec_bytes(photo)})")
            photo_check.setChecked(photo_view or not (mesh or imagery))
            layout.addWidget(photo_check)
            layout.addWidget(self._note("Review the exact selection and any kept models before deleting."))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        ok = buttons.addButton("Delete", QDialogButtonBox.ButtonRole.DestructiveRole)
        ok.clicked.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        layout.addWidget(buttons)

        def update():
            size = ((mesh if mesh_check.isChecked() else 0)
                    + (imagery if imagery_check.isChecked() else 0)
                    + (photo if photo_check and photo_check.isChecked() else 0))
            ok.setEnabled(size > 0)
            verb = "Review" if photo_check and photo_check.isChecked() else "Delete"
            display = format_iec_bytes if photo_check and photo_check.isChecked() else format_bytes
            ok.setText(f"{verb} {display(size)}" if size else verb)

        mesh_check.toggled.connect(update)
        imagery_check.toggled.connect(update)
        if photo_check:
            photo_check.toggled.connect(update)
        update()
        self._delete_dialog = dialog  # for tests
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        m, i = mesh_check.isChecked(), imagery_check.isChecked()
        if photo_check and photo_check.isChecked():
            return ci.Kind.PHOTO | (ci.Kind.MESH if m else 0) | (ci.Kind.IMAGERY if i else 0)
        return "both" if m and i else "mesh" if m else "imagery" if i else None

    @staticmethod
    def _note(text: str) -> QLabel:
        label = QLabel(text)
        label.setWordWrap(True)
        label.setProperty("textRole", "secondary")
        label.setContentsMargins(22, 0, 0, 6)
        return label

    def delete_selected(self, kind: Optional[str] = None):
        """Delete what is stored for the selection; asks what (and to
        confirm) unless ``kind`` is given."""
        if not self._can_change() or not (self.selection or self.fine_selection) or self._scanning:
            return
        folders, selected = self.paths(), frozenset(self.fine_selection or self.selection)
        if kind is None:
            kind = self._ask_delete()
            if kind is None:
                return
        if not self._can_change() or folders != self.paths() or selected != self.fine_selection | self.selection:
            return
        flags = ci.Kind.read(kind)
        if flags & ci.Kind.PHOTO:
            self._edit_photo("delete", flags=flags)
            return
        if self.fine_selection:
            return
        kind = flags.name.lower()
        size = self.selection_bytes(kind)
        cells = sorted(self.selection)
        count = len(cells)
        tiles = f"{count} tile{'s' if count != 1 else ''}"
        if size == 0:
            self._message = "nothing of that kind is stored in the selection"
            self._emit_status()
            return
        what = {"mesh": "scenery", "imagery": "imagery",
                "both": "scenery and imagery"}[kind]
        ao_dir, cache_dir, _ = self.paths()
        mesh, imagery = kind in ("mesh", "both"), kind in ("imagery", "both")
        task_id = "cache-map-delete"
        if self.task_manager is not None:
            self.task_manager.create_task(task_id, TaskType.CACHE, f"Delete cached {what}",
                                          package=tiles, stage="Deleting files")
        self._set_busy(f"Deleting {what}…")

        def done(result):
            self.busy = ""
            if isinstance(result, Exception):
                self._message = f"Delete failed: {result}"
                if self.task_manager is not None:
                    self.task_manager.fail_task(task_id, str(result))
            else:
                self._message = f"deleted {format_bytes(result.bytes)} from {tiles}"
                if result.errors:
                    self._message += f" ({len(result.errors)} files could not be removed)"
                if self.task_manager is not None:
                    self.task_manager.complete_task(
                        task_id, stage=f"Deleted {format_bytes(result.bytes)}")
            self.cacheChanged.emit()
            self.refresh()
            self._update_actions()

        self._run(lambda: ci.delete_cells(ao_dir, cache_dir, cells,
                                          mesh=mesh, imagery=imagery), done)

    def _remove_fine(self):
        level, ok = QInputDialog.getInt(self, "Remove finer models", "Remove this source level and finer",
                                        19, 15, 22)
        if ok:
            self._edit_photo("delete", minimum=level)

    def _edit_photo(self, action, *, minimum=14, flags=ci.Kind.PHOTO):
        """Read → confirm exact models → revalidate under the single writer lease."""
        if (not self._can_change() or self._scanning or not self.inventory or self.inventory.photo_error
                or not self.selection_bytes("photo") or (self.fine_selection and flags != ci.Kind.PHOTO)):
            return
        folders, generation = self.paths(), self._generation
        if self._scan_paths and self._scan_paths != folders:
            self.refresh()
            return
        cells = frozenset(self.fine_selection or self.selection)
        totals = self.inventory.photo_totals
        title = {"keep": "Keep saved 3D", "release": "Stop keeping 3D", "delete": "Delete saved 3D"}[action]
        task_id = "cache-map-photo"
        self._cancel = cancel = threading.Event()
        self._set_busy("Checking saved 3D…")

        def current():
            return (not self.locked and not cancel.is_set() and self.can_edit()
                    and folders == self.paths() and generation == self._generation
                    and cells == self.fine_selection | self.selection)

        if __package__.startswith("autoortho."):
            from autoortho.utils.cache_cleanup import require_stopped
        else:
            from utils.cache_cleanup import require_stopped

        pending = ()
        other_failed = ci.Kind(0)

        def retry():
            if not self._can_change() or self._scanning or folders != self.paths():
                self._message = "Wait for the current cache task and review the selected folder."
                self._emit_status()
                return
            if pending:
                cancel.clear()
                self._cancel = cancel
                self.task_manager.create_task(task_id, TaskType.CACHE, title,
                                              stage="Retrying pending removals", cancellable=True,
                                              cancel_callback=cancel.set, retry_callback=retry)
                self._set_busy("Retrying pending removals…")

                def remove():
                    require_stopped()
                    return ci.photo.retry_pending(folders[1], totals.root, pending, cancel.is_set), {}

                self._run(remove, finish)
                return
            if other_failed:
                self.smaller.setChecked(False)
                self.set_selection(cells)
                label = {ci.Kind.IMAGERY: "imagery", ci.Kind.MESH: "scenery",
                         ci.Kind.BOTH: "scenery and imagery"}[other_failed]
                if QMessageBox.question(
                        self, "Retry deletion?",
                        f"Remove remaining {label} in these {len(cells):,} tiles? "
                        "Saved 3D will stay unchanged.",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                        QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes:
                    if self.paths() == folders and self.selection == cells:
                        self.delete_selected(other_failed)
                return
            if cells == self.fine_selection | self.selection:
                self._edit_photo(action, minimum=minimum, flags=flags)
            else:
                self._message = "Select the areas again to review the current saved models."
                self._emit_status()

        def finish(result):
            nonlocal pending, other_failed
            self.busy = ""
            failed = isinstance(result, Exception)
            if failed:
                self._message = f"{title} failed. {result}"
            else:
                report, other = result
                pending = tuple(report.retry)
                failed = bool(report.failed)
                parts = [f"{title} · {report.changed:,} changed of {report.attempted:,} checked"]
                if action == "delete":
                    parts.append(f"freed {format_iec_bytes(report.freed)}")
                if report.pending:
                    parts.append(f"{format_iec_bytes(report.pending)} pending removal")
                if report.skipped:
                    parts.append(f"{report.skipped:,} skipped")
                if report.failed:
                    parts.append(f"{report.failed:,} failed")
                if report.cancelled:
                    parts.append("stopped")
                for kind, label in ((ci.Kind.MESH, "scenery"), (ci.Kind.IMAGERY, "imagery")):
                    if not flags & kind:
                        continue
                    removed = other.get(kind)
                    if removed is None:
                        parts.append(f"{label} left unchanged")
                    elif isinstance(removed, Exception):
                        other_failed |= kind
                        parts.append(f"{label} removal failed. {removed}")
                    else:
                        parts.append(f"{label} removed {format_bytes(removed.bytes)}, {len(removed.errors)} failed")
                        if removed.errors:
                            other_failed |= kind
                failed |= bool(other_failed)
                self._message = " · ".join(parts)
            if self.task_manager is not None:
                if failed:
                    self.task_manager.fail_task(task_id, self._message)
                elif cancel.is_set():
                    self.task_manager.mark_cancelled(task_id)
                else:
                    self.task_manager.complete_task(task_id, stage=self._message)
            self.cacheChanged.emit()
            self.refresh()
            self._update_actions()

        def execute(preview):
            require_stopped()
            report = ci.photo.edit(folders[1], preview, action,
                                   allow_kept=action == "delete" and bool(preview.protected),
                                   cancel=cancel.is_set)
            other = {}
            for kind in (ci.Kind.MESH, ci.Kind.IMAGERY):
                if cancel.is_set() or report.failed or report.cancelled:
                    break
                if flags & kind:
                    try:
                        other[kind] = ci.delete_cells(folders[0], folders[1], cells,
                                                      mesh=kind == ci.Kind.MESH, imagery=kind == ci.Kind.IMAGERY)
                    except Exception as exc:
                        other[kind] = exc
            return report, other

        def review(preview):
            if (isinstance(preview, Exception) or not current()
                    or (preview.root, preview.revision) != (totals.root, totals.revision)):
                self.busy = ""
                self._message = ("Could not check saved 3D. " + str(preview) if isinstance(preview, Exception)
                                 else "Selection or cache changed. Review it again.")
                self.refresh()
                self._update_actions()
                return
            if not preview.count:
                self._message = "No saved models match that level."
                self._set_busy("")
                return
            extra = [f"{name} ({format_bytes(self.selection_bytes(kind))})"
                     for kind, name in ((ci.Kind.MESH, "scenery"), (ci.Kind.IMAGERY, "imagery")) if flags & kind]
            decision = saved_3d.confirm(self, preview, action,
                                        other="Also delete " + " and ".join(extra) + "." if extra else "")
            if not current() or decision == "cancel":
                self._set_busy("")
                return
            if decision == "expand":
                self._run(lambda: ci.photo.preview(folders[1], ci.photo.Selection(cells, minimum, True),
                                                   cancel=cancel.is_set), review)
                return
            if self.task_manager is not None:
                self.task_manager.create_task(task_id, TaskType.CACHE, title,
                                              stage="Updating saved models", cancellable=True,
                                              cancel_callback=cancel.set, retry_callback=retry)
            self._set_busy(title + "…")
            self._run(lambda: execute(preview), finish)

        self._run(lambda: ci.photo.preview(folders[1], ci.photo.Selection(cells, minimum),
                                           cancel=cancel.is_set), review)

    def switch_selected(self):
        """Replace selected tiles of another set with the set in use: their
        old files go (with the terrain only they used), they stay kept, and
        the set in use downloads its version."""
        if not self._can_change() or self.inventory is None:
            return
        cells = ci.other_set_cells(self.inventory, self.selection)
        if not cells:
            return
        current = self.inventory.ortho_source
        label = set_label(current)
        olds = sorted({set_label(self.usage(c).mesh_set) for c in cells})
        n = len(cells)
        tiles = f"{n:,} tile{'s' if n != 1 else ''}"
        tile_mb = ci.tile_stream.SOURCES.get(current, {}).get("tile_mb")
        size = f" (about {format_bytes(n * tile_mb * 1e6)})" if tile_mb else ""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(f"Use the {label}")
        box.setText(f"Use the {label} for {tiles}?")
        box.setInformativeText(
            f"Their {' and '.join(olds)} files are deleted and the {label}'s "
            f"version downloads{size}. They stay downloaded (kept). Until a "
            "tile is done, X-Plane shows its default scenery there if "
            "downloading while flying is off.")
        ok = box.addButton(f"Use {label}", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(ok)
        box.exec()
        if box.clickedButton() is not ok:
            return
        ao_dir, _cache, custom = self.paths()
        self._set_busy(f"Removing the old files of {tiles}…")

        def removed(result):
            self.busy = ""
            if isinstance(result, Exception):
                self._message = f"Could not switch the tiles: {result}"
                self._update_actions()
                self._emit_status()
                return
            # Imagery doesn't depend on the scenery set: it stays as it is.
            self._start_keep(ao_dir, custom, cells, int(n * (tile_mb or 0) * 1e6), None)

        self._run(lambda: ci.switch_to_current_set(ao_dir, cells), removed)

    def unkeep_selected(self):
        if not self._can_change() or not self.selection:
            return
        ao_dir, cache_dir, _ = self.paths()
        try:
            ci.pin_cells(ao_dir, self.selection, pinned=False)
            if cache_dir:
                kept_imagery.set_kept(cache_dir, self.selection, None)
        except OSError as exc:
            self._message = f"Could not change kept tiles: {exc}"
        else:
            self._message = "the tiles are no longer kept and may be removed to make room"
        self.refresh()

    def keep_selected(self):
        if not self._can_change() or not self.selection:
            return
        if self.inventory is not None and not self.inventory.streaming:
            QMessageBox.information(
                self, "Download Tiles",
                "Choose a scenery set in the Scenery Library first.")
            return
        ao_dir, _, custom = self.paths()
        cells = sorted(self.selection)
        inventory = self.inventory
        self._set_busy("Working out the download size…")

        def estimate():
            mesh = ci.mesh_download_estimate(ao_dir, cells)
            imagery = ci.estimate_imagery(cells, ESTIMATE_ZOOMS, inventory)
            return mesh, imagery

        def confirmed(result):
            self.busy = ""
            self._update_actions()
            if isinstance(result, Exception):
                self._message = f"Could not read the tile index: {result}"
                self._emit_status()
                return
            self._emit_status()
            (size, files, covered), imagery = result
            count = len(cells)
            tiles = f"{count} tile{'s' if count != 1 else ''}"
            if not covered:
                QMessageBox.information(
                    self, "Download Tiles",
                    f"None of the {tiles} have scenery in the scenery set (open "
                    "water, or not covered).")
                return
            text = (f"Download about {format_bytes(size)} of scenery now "
                    f"({files} DSF{'s' if files != 1 else ''} not stored yet)?"
                    if files else "The scenery of these tiles is already "
                    "stored. Keep it?")
            details = ["Downloaded tiles work offline, are never removed to make "
                       "room and don't count toward the disk limit. Water masks "
                       "add a little to the download."]
            if covered < count:
                details.append(f"{count - covered} of the {tiles} have no "
                               "scenery (open water or not covered) and are skipped.")
            ok, zoom = self._ask_download(
                f"Download {tiles}?", text, "\n\n".join(details),
                "Download and Keep" if files else "Keep", imagery)
            if ok:
                self._start_keep(ao_dir, custom, cells, size, zoom)

        self._run(estimate, confirmed)

    def _ask_download(self, title: str, text: str, detail: str, accept: str,
                      imagery: dict) -> tuple[bool, Optional[int]]:
        """The Download confirmation, with a choice of imagery to download
        too. Returns (accepted, zoom or None)."""
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        layout = QVBoxLayout(dialog)
        heading = QLabel(text)
        heading.setWordWrap(True)
        layout.addWidget(heading)
        info = QLabel(detail)
        info.setWordWrap(True)
        info.setProperty("textRole", "secondary")
        layout.addWidget(info)
        row = QHBoxLayout()
        label = QLabel("&Imagery")
        combo = QComboBox()
        combo.setAccessibleName("Imagery to download with the tiles")
        label.setBuddy(combo)
        combo.addItem("Don't download imagery", None)
        for zoom, (_count, size) in sorted(imagery.items()):
            combo.addItem(f"Up to ZL{zoom} (about {format_bytes(size)})", zoom)
        index = combo.findData(self.imagery_zoom)
        combo.setCurrentIndex(max(0, index))
        row.addWidget(label)
        row.addWidget(combo, 1)
        layout.addLayout(row)
        note = QLabel("Downloaded imagery is kept: the cache size limit doesn't "
                      "remove it. Use the zoom AutoOrtho flies with (Settings, "
                      "Max zoom); higher zooms are four times larger each.")
        note.setWordWrap(True)
        note.setProperty("textRole", "secondary")
        layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        ok = buttons.addButton(accept, QDialogButtonBox.ButtonRole.AcceptRole)
        ok.setDefault(True)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        self._download_dialog = dialog  # for tests
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False, None
        self.imagery_zoom = combo.currentData()
        return True, self.imagery_zoom

    def _start_keep(self, ao_dir: str, custom: str, cells: list, size: int,
                    imagery_zoom: Optional[int] = None):
        self._cancel = threading.Event()
        cancel = self._cancel
        count = len(cells)
        tiles = f"{count} tile{'s' if count != 1 else ''}"
        task_id = "cache-map-keep"
        self._keep_total = size
        if self.task_manager is not None:
            self.task_manager.create_task(
                task_id, TaskType.CACHE, "Download scenery tiles",
                package=tiles, stage="Downloading scenery",
                cancellable=True, cancel_callback=cancel.set)
            self.task_manager.update_task(task_id, progress=0.0, bytes_total=size)
        self._set_busy(f"Downloading scenery for {tiles}…")

        def done(result):
            self.busy = ""
            failed = isinstance(result, Exception)
            if failed:
                self._message = f"Download failed: {result}"
            else:
                self._message = (f"downloaded {count - len(result.missing)} tiles "
                                 f"({format_bytes(result.bytes)})")
                imagery = getattr(result, "imagery", None)
                if imagery is not None:
                    self._message += (f", imagery {format_bytes(imagery.bytes)} in "
                                      f"{imagery.files:,} chunks")
                    if imagery.throttled:
                        self._message += f" (stopped: {imagery.throttled}; try again later)"
                    if imagery.unsupported:
                        self._message += (" (" + ", ".join(sorted(imagery.unsupported))
                                          + " imagery can't be downloaded ahead)")
                if result.errors:
                    self._message += f", {len(result.errors)} failed (try again later)"
            if self.task_manager is not None:
                if failed:
                    self.task_manager.fail_task(task_id, str(result))
                elif result.cancelled and cancel.is_set():
                    self.task_manager.mark_cancelled(task_id)
                elif result.errors:
                    self.task_manager.fail_task(
                        task_id, f"{len(result.errors)} tiles could not be "
                        f"downloaded: {result.errors[0]}")
                else:
                    self.task_manager.complete_task(
                        task_id, stage=f"Downloaded {format_bytes(result.bytes)}")
            self.cacheChanged.emit()
            self.refresh()
            self._update_actions()

        _, cache_dir, _ = self.paths()
        options = dict(self._imagery_options() or {})

        def work():
            result = ci.keep_offline(
                ao_dir, cells, custom_scenery_dir=custom,
                progress=lambda d, t, b: self._progress.emit(d, t, b),
                cancelled=cancel.is_set)
            if imagery_zoom and cache_dir and not result.cancelled:
                result.imagery = download_imagery(
                    ao_dir, cache_dir, cells, imagery_zoom, options,
                    progress=lambda d, t, b: self._imagery_progress.emit(d, t, b),
                    cancelled=cancel.is_set)
            return result

        self._run(work, done)

    def _on_progress(self, done: int, total: int, size: int):
        self.busy = f"Downloading scenery: {done} of {total} tiles…"
        self._emit_status()
        if self.task_manager is not None:
            self.task_manager.update_task(
                "cache-map-keep", progress=100.0 * done / max(1, total),
                bytes_completed=size, stage=f"{done} of {total} tiles")

    def _on_imagery_progress(self, done: int, total: int, size: int):
        self.busy = f"Downloading imagery: {done:,} of {total:,} chunks…"
        self._emit_status()
        if self.task_manager is not None:
            self.task_manager.update_task(
                "cache-map-keep", progress=100.0 * done / max(1, total),
                bytes_completed=size, stage=f"Imagery: {done:,} of {total:,} chunks")

    def cancel(self):
        self._cancel.set()


def download_imagery(ao_dir: str, cache_dir: str, cells: list, zoom: int,
                     options: dict, progress=None, cancelled=lambda: False):
    """Download the imagery of downloaded tiles at ``zoom`` and keep it.
    Returns a kept_imagery.DownloadResult with ``unsupported`` added."""
    root = None
    for name, marker in ci.tile_stream.stream_packages(ao_dir).items():
        if marker.get("kind", "ortho") == "ortho":
            root = os.path.join(ao_dir, name)
    result = kept_imagery.DownloadResult()
    result.unsupported = set()
    if root is None:
        return result
    resolve = kept_imagery.maptype_resolver(options.get("override", ""),
                                            options.get("custom_map"))
    plan = kept_imagery.plan(root, cache_dir, cells, zoom, resolve, cancelled)
    result.unsupported = plan.unsupported
    if plan.chunks and not cancelled():
        result = kept_imagery.download(plan.chunks, cache_dir, progress=progress,
                                       cancelled=cancelled)
        result.unsupported = plan.unsupported
    if not result.cancelled and not result.throttled and plan.tiles:
        kept_imagery.set_kept(cache_dir, plan.tiles, zoom)
    return result
