"""Shared test fixtures."""

import os
import sys

import pytest
from PySide6.QtWidgets import QApplication


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="session")
def qt_app():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    yield app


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
