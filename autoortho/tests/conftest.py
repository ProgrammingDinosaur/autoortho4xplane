"""Shared test fixtures."""

import os
import sys

import pytest
from PySide6.QtWidgets import QApplication


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# The 3D worker runs numpy with one thread. Tests that call its code directly
# otherwise start a thread per core for every small system of equations.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


@pytest.fixture(scope="session")
def qt_app():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def whole_cells(monkeypatch):
    """3D scenery without quarters: one model per area, sharpened in place."""
    from autoortho.photogrammetry import detail
    monkeypatch.setattr(detail, "SPLITTING", False)
    monkeypatch.setenv("AO_PHOTO_SPLIT", "0")  # For a worker in its own process.


@pytest.fixture
def by_camera(monkeypatch):
    """3D scenery chosen by the picture, the way it was before zone.py."""
    from autoortho.photogrammetry import planner
    monkeypatch.setattr(planner, "ZONED", False)
    monkeypatch.setenv("AO_PHOTO_ZONE", "0")


@pytest.fixture(autouse=True)
def _forget_unanswered_images():
    """getortho.unanswered_chunks lives as long as the process: an image one
    test timed out must not settle another test's at once. Only when getortho
    is loaded already; this file does not import it."""
    yield
    for name in ("autoortho.getortho", "getortho"):
        registry = getattr(sys.modules.get(name), "unanswered_chunks", None)
        if registry is not None:
            registry.clear()
