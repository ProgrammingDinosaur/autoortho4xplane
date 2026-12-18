"""Full process tests using the compiled simulator host and live pressure feed."""
import os
import sys
import time

import psutil
import pytest

from autoortho.http2_broker import HTTP2Broker
from tools.photogrammetry.check_host import Rig


pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or not os.environ.get("AO_TEST_PHOTO_PLUGIN"),
    reason="Requires the Windows XPLM plugin and an isolated SDK host",
)


@pytest.fixture
def rig(tmp_path):
    with HTTP2Broker(in_process=True, max_bytes_per_second=1_000_000) as broker:
        r = Rig(tmp_path, broker, count=3)
        try:
            yield r
        finally:
            r.close()


def settle(rig):
    rig.wait(lambda: rig.host.stats["instances"] == 3 and
             rig.control.latest.get("active") == 3 and rig.control.latest.get("loading") == 0
             and rig.control.latest.get("completed", 0) >= 6, 15)
    rig.delay(.75)


def test_pressure_pause_and_live_hide(rig):
    rig.values["warm_jobs"] = 2
    rig.delay(3.8)
    assert not rig.seen and rig.control.issued == 0
    rig.values["warm_jobs"] = 0
    rig.values["exact_rows"] = 1
    rig.delay(2.6)
    assert not rig.seen
    rig.values["exact_rows"] = 0
    rig.frozen = True
    rig.delay(2.1)
    assert not rig.seen
    rig.frozen = False
    settle(rig)
    before = rig.host.stats
    rig.host.camera(lat=42, flags=1)
    rig.delay(1.1)
    rig.host.camera(lat=42, flags=2)
    rig.delay(.6)
    assert rig.host.stats["instances"] == 3 and rig.host.stats["drops"] == before["drops"]
    rig.host.camera()
    rig.delay(.8)
    assert rig.host.stats["loads"] == before["loads"]
    rig.settings.update(show_models=False)
    rig.wait(lambda: rig.host.stats["instances"] == 0)
    rig.settings.update(show_models=True)
    rig.wait(lambda: rig.host.stats["instances"] == 3)
    assert rig.host.stats["errors"] == 0


def test_crashed_mesh_child_preserves_active_scenery(rig):
    settle(rig)
    stats = rig.host.stats
    old = rig.control.child
    old.terminate()
    rig.wait(lambda: rig.control.child is not old)
    rig.wait(lambda: rig.control.latest.get("active") == 3 and
             rig.control.latest.get("reused", 0) >= 3)
    after = rig.host.stats
    assert rig.control.restarts == 1
    assert stats["drops"] == after["drops"] and stats["loads"] == after["loads"]
    assert rig.mount._download_broker.server_stats()["entries"] == 0


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_STRESS"), reason="One-minute telemetry loss")
def test_lost_camera_and_idle_writes(rig):
    settle(rig)
    folder = rig.host.base
    stats = rig.host.stats
    files = {p: p.stat().st_mtime_ns for p in folder.rglob("*") if p.is_file()}
    proc = psutil.Process(rig.control.child.pid)
    started = time.monotonic()
    initial = proc.cpu_times()
    # Keep mount gauges current, withhold only the simulator's samples.
    while time.monotonic()-started < 60:
        rig.next_emit = 0
        # The symbols below are the same ones used by the real mount sensor.
        from autoortho.photogrammetry.coordination import packet
        from autoortho.photogrammetry.admission import Sample
        from dataclasses import asdict
        rig.seq += 1
        now = time.monotonic()
        sample = asdict(Sample(rig.seq, 1, now, now, rig.values))
        rig.sensor.sendto(packet(rig.key, "sample", pid=os.getpid(), sample=sample), rig.dest)
        time.sleep(.2)
    end = proc.cpu_times()
    usage = (end.user + end.system - initial.user - initial.system)/(time.monotonic()-started)
    print("Worker CPU during 60 s telemetry loss", round(usage*100, 3), "% of one core")
    assert not rig.control.latest["linked"]
    assert files == {p: p.stat().st_mtime_ns for p in folder.rglob("*") if p.is_file()}
    rig.delay(1.25)
    assert rig.host.stats["loads"] == stats["loads"]
    assert rig.host.stats["drops"] == stats["drops"]
    assert usage < .01
