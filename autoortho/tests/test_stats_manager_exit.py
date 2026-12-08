"""The stats process must not outlive an AutoOrtho that crashed (issue 531)."""

import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

SCRIPT = """
import os, sys
from types import SimpleNamespace

if __name__ == "__main__":
    from autoortho import autoortho

    mount = SimpleNamespace()
    autoortho.AOMount.start_stats_manager(mount)
    mount._shared_store.set("alive", 1)
    assert mount._shared_store.get("alive", 0) == 1
    with open(sys.argv[1], "w") as handle:
        handle.write(str(mount.stats_manager._process.pid))
    os._exit(7)  # no atexit, no manager shutdown: what a crash looks like
"""


def test_stats_process_ends_when_autoortho_dies(tmp_path):
    script = tmp_path / "crash.py"
    script.write_text(SCRIPT)
    pid_file = tmp_path / "pid.txt"
    env = dict(os.environ)
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        PYTHONPATH=str(REPO_ROOT),
        QT_QPA_PLATFORM="offscreen",
    )
    # No pipes: a leftover stats process would keep them open.
    code = subprocess.run(
        [sys.executable, str(script), str(pid_file)],
        env=env,
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=120,
    ).returncode
    assert code == 7

    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return
        except psutil.NoSuchProcess:
            return
        time.sleep(0.2)
    psutil.Process(pid).kill()
    pytest.fail("the stats process kept running after AutoOrtho was gone")
