"""Importing getortho installs the keep predicate for imported legacy images.

``_configure_chunk_store`` runs while getortho is still being imported, so
everything it calls has to be defined above it. From e92cc947 until this test
it called a function defined further down: the NameError went to a debug line,
and kept imagery and the low-zoom base imported from the old one-file-per-image
cache lost their keep flag, leaving them open to eviction.
"""

import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CODE = """
from autoortho import chunk_store, getortho
keep = chunk_store._legacy_keep
assert keep is not None, "no keep predicate after the import"
zoom = getortho._base_max_zoom()
assert chunk_store._keep_legacy(f"100_200_{zoom}_BI.jpg") is True
assert chunk_store._keep_legacy(f"100_200_{zoom + 3}_BI.jpg") is False
print("KEEP-OK")
"""


def test_the_import_installs_the_legacy_keep_predicate(tmp_path):
    # A process of its own: the order of definitions only shows on a first
    # import, and the test must not read the user's config.
    env = dict(os.environ, USERPROFILE=str(tmp_path), HOME=str(tmp_path))
    done = subprocess.run([sys.executable, "-c", CODE], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=120)
    assert "KEEP-OK" in done.stdout, done.stdout + done.stderr
