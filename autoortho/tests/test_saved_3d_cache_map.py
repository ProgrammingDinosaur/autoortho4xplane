"""Isolated Cache Map and maintenance checks. All catalog files are synthetic."""
import hashlib
import time

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication, QCheckBox, QDialog

from autoortho import cache_inventory as ci
from autoortho.photogrammetry import cache_index as db
from autoortho.photogrammetry.cache_policy import LAB
from autoortho.ui.task_manager import TaskManager
from autoortho.ui.widgets import cache_map_panel as panel_ui, custom_map_editor as canvas_ui
from autoortho.ui.widgets import saved_3d


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def panel(app, tmp_path, monkeypatch):
    monkeypatch.setattr("autoortho.photogrammetry.install._running", lambda: False)
    canvas = canvas_ui.MapCanvas()
    canvas.resize(800, 450)
    tasks = TaskManager()
    item = panel_ui.CachePanel(canvas, lambda: ("", str(tmp_path), ""), task_manager=tasks)
    item.refresh = lambda: item._on_scanned(item._generation, ci.scan("", str(tmp_path)))

    def run(work, done):
        try:
            value = work()
        except Exception as exc:
            value = exc
        done(value)

    item._run = run
    monkeypatch.setattr(saved_3d, "confirm", lambda *a, **kw: "confirm")
    item.activate()
    yield item
    item._fine_timer.stop()
    item.deleteLater()
    canvas.deleteLater()
    app.processEvents()


def place(writer, n, lat=19.41, lon=-99.12, lod=18):
    """Known-size files for map queries only. No encoder is used by inventory or edits."""
    tag = hashlib.sha256(str(n).encode()).digest()
    now = int(time.time())
    item = db.Entry(tag, tag, LAB.provider, LAB.dataset, LAB.generation, 7, n, lod, 1,
                    tag, tag, 512, 0, *db.area(lat, lon),
                    lat-.002, lon-.002, lat+.002, lon+.002, 8192, 0, 18000, now, now+1800)
    part = writer.start(tag, 65536)
    with part.open("r+b") as f:
        f.write(tag * 256)
    return writer.publish(item)


@pytest.mark.parametrize("flags", range(8))
def test_three_independent_layers_and_legacy_both(panel, flags):
    item = ci.CellUsage(dsf_bytes=100 if flags & 1 else 0, chunk_bytes=50 if flags & 2 else 0)
    if flags & 4:
        item.set_photo(db.Usage(2, 1024, 512, 14, 22, 77, 1000, 1))
    key = (19, -100)
    panel._on_scanned(panel._generation, ci.CacheInventory(cells={key: item}))
    panel.coverage = set()
    panel.set_selection([key])
    assert item.kinds == flags
    assert panel.selectable(key) == bool(flags)
    assert panel.selection_bytes("both") == item.mesh_bytes+item.imagery_bytes
    assert panel.selection_bytes("all") == item.total
    assert panel.selection_bytes("photo") == item.photo_bytes
    assert panel.delete_button.isEnabled() == bool(flags)
    if flags & 4:
        assert item.last_used == 77
        assert "L14–L22" in panel.hover_text(key)
        assert "expired" in panel.hover_text(key)
        assert panel.keep_photo.isEnabled() and panel.release_photo.isEnabled()
        assert bool(panel.canvas._photo_mixed) == bool(flags & 3)
    for mode in (panel_ui.BY_SIZE, panel_ui.BY_SET, panel_ui.BY_PHOTO, panel_ui.BY_STATE):
        panel.colour_combo.setCurrentIndex(panel.colour_combo.findData(mode))
        assert not panel.canvas.grab().isNull()
        if mode == panel_ui.BY_PHOTO:
            assert bool(panel.canvas._cache_rects) == bool(flags & 4)
        if mode == panel_ui.BY_SET:
            assert bool(panel.canvas._cache_rects) == bool(flags & 1)


def test_inventory_and_narrow_edits(panel, tmp_path):
    with db.Catalog(tmp_path, create=True, write=True) as writer:
        first = place(writer, 1)
        second = place(writer, 2, lod=21)
        third = place(writer, 3, lat=19.5)
    (tmp_path/"foreign.bmp").write_bytes(b"keep")
    panel.refresh()
    inv = panel.inventory
    assert inv.photo_models == 3 and inv.photo_cells == 1 and inv.photo_bytes == inv.photo_totals.live
    assert inv.files == 0 and inv.chunk_zooms == {}
    key = (first.lat, first.lon, first.sub)
    panel.coverage = set()
    panel._on_picked([key[:2]], False)
    panel.delete_selected("both")
    assert db.preview(tmp_path).count == 3
    panel.colour_combo.setCurrentIndex(panel.colour_combo.findData(panel_ui.BY_PHOTO))
    panel.canvas.center = QPointF(canvas_ui.lon_to_x(-99.12), canvas_ui.lat_to_y(19.41))
    panel.canvas.set_zoom(10)
    panel.smaller.setChecked(True)
    panel._load_bins()
    assert not panel.selection and len(panel._bins) == 2
    assert panel.canvas.photo_fine
    assert panel.canvas.cell_at(400, 225) == key
    assert len(panel.canvas._photo_outlines) == 3
    panel._on_picked([key], False)
    assert panel.selection_bytes("all") == first.allocated+second.allocated
    assert panel.fine_selection == {key} and not panel.keep_button.isEnabled()
    assert "19." in saved_3d.area_label(key)
    assert "Saved 3D" in panel.hover_text(key)
    panel.canvas.set_zoom(3)
    assert not panel.selection and panel.fine_selection == {key}
    panel._on_picked([key[:2]], False)
    assert not panel.selection and panel.fine_selection == {key}
    panel._edit_photo("delete", minimum=19)
    assert db.summary(tmp_path).live == first.allocated + third.allocated
    assert (tmp_path/"foreign.bmp").read_bytes() == b"keep"
    assert panel.inventory.photo_models == 2
    assert not panel.fine_selection and not panel.selection


def test_keep_release_and_independent_confirmation(panel, tmp_path, monkeypatch):
    with db.Catalog(tmp_path, create=True, write=True) as writer:
        model = place(writer, 1)
    key = (model.lat, model.lon)
    panel.refresh()
    panel.set_selection([key])
    panel.set_runtime_locked(True)
    panel._edit_photo("keep")
    assert db.summary(tmp_path).protected == 0
    panel.set_runtime_locked(False)
    panel._edit_photo("keep")
    assert db.summary(tmp_path).protected == model.allocated and not panel.usage(key).pinned
    assert panel.release_photo.isEnabled()
    panel._edit_photo("release")
    assert db.summary(tmp_path).protected == 0 and db.preview(tmp_path).count == 1

    def stale(*args, **kwargs):
        with db.Catalog(tmp_path, write=True) as writer:
            place(writer, 2)
        return "confirm"

    monkeypatch.setattr(saved_3d, "confirm", stale)
    panel.delete_selected("photo")
    assert db.preview(tmp_path).count == 2
    monkeypatch.setattr(saved_3d, "confirm", lambda *_a, **_kw: panel.set_runtime_locked(True) or "confirm")
    panel.delete_selected("photo")
    assert db.preview(tmp_path).count == 2


def test_mixed_delete_defaults_to_no_photo(panel, tmp_path, monkeypatch):
    with db.Catalog(tmp_path, create=True, write=True) as writer:
        model = place(writer, 1)
    panel.refresh()
    key = model.lat, model.lon
    panel.set_selection([key])
    choices = []

    def check(dialog):
        boxes = dialog.findChildren(QCheckBox)
        assert len(boxes) == 3
        choices.append(tuple(b.isChecked() for b in boxes))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", check)
    assert panel._ask_delete() == ci.Kind.PHOTO
    panel.inventory.cell(key).dsf_bytes = 99
    panel._on_scanned(panel._generation, panel.inventory)
    assert panel._ask_delete() == "mesh"
    assert choices == [(False, False, True), (True, False, False)]


def test_longitude_wrapping_polar_list_and_ownership():
    assert db.area(-.01, -.01) == (-1, -1, 1023)
    assert db.area(90, 180) == (89, -180, 992)
    assert db.area(-90, -180) == (-90, -180, 0)
    keys = {db.area(1, 179.99), db.area(1, -179.99)}
    assert set(canvas_ui.photo_box(keys, .99, 1.01, 179.98, 180.02)) == keys
    assert len(list(canvas_ui.photo_rects(.9, 179.9, 1.1, 180.01))) == 2
    assert len(list(canvas_ui.photo_rects(.9, -180.01, 1.1, -179.9))) == 2
    assert "89.96875" in saved_3d.area_label(db.area(90, 180))


def test_missing_catalog_unavailable_does_not_break_other_views(panel, tmp_path):
    with db.Catalog(tmp_path, create=True, write=True) as writer:
        place(writer, 1)
        path = writer.layout.db
    panel.refresh()
    old = panel.inventory
    path.write_bytes(b"not a catalog")
    panel.refresh()
    assert panel.inventory.photo_error and not panel.keep_photo.isEnabled()
    panel._on_scanned(panel._generation-1, old)
    assert panel.inventory.photo_error
    assert path.read_bytes() == b"not a catalog"


def test_date_line_fit_and_invalid_photo_extent(panel):
    panel.canvas.fit_cells([(10, 179), (10, -180)])
    assert panel.canvas.zoom >= 7
    assert abs(abs(canvas_ui.x_to_lon(panel.canvas.center.x()))-180) < .001
    assert not list(canvas_ui.photo_rects(0, 1., 1., float("inf")))
    assert not list(canvas_ui.photo_rects(0, -1.e8, 1., 5.e12))


def test_partial_delete_retry_cannot_remove_a_new_model(panel, tmp_path):
    import os

    with db.Catalog(tmp_path, create=True, write=True) as writer:
        first = place(writer, 1)
        path = writer.layout.path(first.id)
        lock = tmp_path/"other"
        os.link(path, lock)
    panel.refresh()
    panel.set_selection([(first.lat, first.lon)])
    panel.delete_selected(ci.Kind.PHOTO)
    assert db.summary(tmp_path).retiring == first.allocated
    assert lock.exists() and path.exists()
    with db.Catalog(tmp_path, write=True) as writer:
        later = place(writer, 2)
    lock.unlink()
    assert panel.task_manager.retry_task("cache-map-photo")
    assert not path.exists() and not db.summary(tmp_path).retiring
    assert db.summary(tmp_path).live == later.allocated
    with db.Catalog(tmp_path) as reader:
        assert reader.get(later.id).state == db.LIVE


def test_mixed_retry_never_reselects_successful_categories(panel, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    with db.Catalog(tmp_path, create=True, write=True) as writer:
        first = place(writer, 1)
    key = first.lat, first.lon
    panel.refresh()
    panel.set_selection([key])
    item = panel.inventory.cell(key)
    item.dsf_bytes, item.chunk_bytes = 1, 2
    panel._on_scanned(panel._generation, panel.inventory)
    calls = []

    def remove(_ao, _cache, chosen, mesh=True, imagery=True):
        calls.append((mesh, imagery))
        if imagery and len(calls) == 2:
            raise PermissionError("in use")
        return ci.ChangeResult(bytes=1, files=1)

    monkeypatch.setattr(ci, "delete_cells", remove)
    panel.delete_selected(ci.Kind.ALL)
    assert calls == [(True, False), (False, True)]
    assert not db.summary(tmp_path).live
    with db.Catalog(tmp_path, write=True) as writer:
        later = place(writer, 2)
    panel.refresh()
    panel.inventory.cell(key).chunk_bytes = 2
    panel._on_scanned(panel._generation, panel.inventory)
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.Yes)
    assert panel.task_manager.retry_task("cache-map-photo")
    assert calls == [(True, False), (False, True), (False, True)]
    assert db.summary(tmp_path).live == later.allocated


def test_expansion_requires_the_last_compatible_parent(tmp_path):
    from dataclasses import replace

    with db.Catalog(tmp_path, create=True, write=True) as writer:
        parent = place(writer, 1, lon=-99.999)
        # A synthetic child, on the other side of the meridian, and one
        # different fitted revision of the same child.
        child = place(writer, (1 << 40)+1, lon=-100.001, lod=19)
        other = place(writer, (2 << 40)+1, lon=-100.001, lod=19)
        for item, fit in ((child, parent.fit), (other, b"q"*32)):
            writer.db.execute("UPDATE model SET product=?,fit=? WHERE id=?", (parent.product, fit, item.id))
        selected = db.Selection(frozenset({(parent.lat, parent.lon)}))
        original = writer.preview(selected)
        assert (original.count, original.dependents, original.outside) == (1, 1, 1)
        expanded = writer.preview(replace(selected, dependents=True))
        assert expanded.count == 2 and expanded.size == parent.allocated+child.allocated
        assert writer.edit(expanded, "delete").changed == 2
        assert writer.get(other.id).state == db.LIVE


def test_snapshot_can_paint_without_waiting_for_legacy_scan(tmp_path, monkeypatch):
    with db.Catalog(tmp_path, create=True, write=True) as writer:
        place(writer, 1)
    early = []
    cell = 19, -100

    def chunks(inv, *args):
        assert len(early) == 1
        inv.cell(cell).chunk_bytes = 79
        inv.cell(cell).zooms.add(18)

    monkeypatch.setattr(ci, "_scan_chunks", chunks)
    settled = ci.scan("", str(tmp_path), on_photo=early.append)
    preview = early[0].cell(cell)
    assert not preview.zooms and not preview.chunk_bytes
    assert settled.cell(cell).zooms == {18} and settled.cell(cell).chunk_bytes == 79
    assert settled.photo_bytes == early[0].photo_bytes > 0


def test_background_layers_coalesce_fills_but_not_selections(panel, monkeypatch):
    inv = ci.CacheInventory()
    for lat in (19, 20):
        for lon in range(-180, 180):
            if lon:
                inv.cell((lat, lon)).set_photo(db.Usage(1, 1024, 0, 16, 18))
    inv.cell((19, 0)).chunk_bytes = 32
    inv.cell((19, 1)).pinned = True
    prepared = panel_ui._MapLayers(inv)

    def unexpected(*args):
        raise AssertionError("Rebuilding geometry or totals on the GUI thread")

    monkeypatch.setattr(panel_ui, "cache_fills", unexpected)
    monkeypatch.setattr(ci.CacheInventory, "photo_models", property(unexpected))
    panel._on_scanned(panel._generation, prepared)
    panel.colour_combo.setCurrentIndex(panel.colour_combo.findData(panel_ui.BY_PHOTO))
    panel.set_selection({(19, 2), (19, 3)})
    panel._emit_status()
    assert panel.selection_bytes("photo") == 2048
    assert len(panel.stored_cells()) == 718
    rects = panel.canvas._cache_rects[0][1]
    assert len(rects) == 4
    for lat in (19, 20):
        for lon in range(-180, 180):
            centre = canvas_ui.cell_rect(lat, lon).center()
            assert sum(r.contains(centre) for r in rects) == int(lon != 0)
    assert len(panel.canvas._selection_rects) == 2
    assert len(canvas_ui.cache_fills([(19, 0, i) for i in range(1024)])) == 1024


def test_immutable_catalog_and_copy_on_write_for_expired_models(tmp_path):
    with db.Catalog(tmp_path, create=True, write=True) as writer:
        saved = place(writer, 1)
        with writer.transaction(write=True):
            writer.db.execute("UPDATE model SET expires=1 WHERE id=?", (saved.id,))
            writer._change([(saved.lat, saved.lon, saved.sub)])
        early = []
        final = ci.scan("", str(tmp_path), on_photo=early.append)
        key = (saved.lat, saved.lon)
        original = early[0].cells[key]
        assert original is final.cells[key] and isinstance(original, ci.PhotoCell)
        assert original.photo_expired == 1
        assert original.total == original.photo_bytes == saved.allocated
        assert original.kinds == ci.Kind.PHOTO and original.photo_models == 1
        for field in ci.CellUsage.__dataclass_fields__:
            assert getattr(original, field) == getattr(final.cell(key), field)
        final.cell(key).zooms.add(18)
        final.cell(key).maptypes.add("BI")
        assert not original.zooms and not original.maptypes
        assert not early[0].cell(key).zooms and not early[0].cell(key).maptypes
