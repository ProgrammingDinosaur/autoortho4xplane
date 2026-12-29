"""Standalone SDK fixture plus real parent, shared broker, worker and disk publication."""
import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import time
from types import SimpleNamespace as NS

from autoortho.http2_broker import HTTP2Broker
from autoortho.limits import Limits
from autoortho.photogrammetry import protocol, supervisor
from autoortho.photogrammetry.admission import VETOES, Sample
from autoortho.photogrammetry.coordination import address, packet
from autoortho.photogrammetry.options import Options
from tools.photogrammetry.host import Host


def airport(root, real=None):
    packs = root / "Custom Scenery/scenery_packs.ini"
    packs.parent.mkdir(parents=True)
    apt = root / "Global Scenery/Global Airports/Earth nav data/apt.dat"
    apt.parent.mkdir(parents=True)
    if real:
        packs.write_text(f"SCENERY_PACK {Path(real).as_posix()}/Global Scenery/Global Airports/\n")
    else:
        packs.write_text("SCENERY_PACK *GLOBAL_AIRPORTS*\n")
        apt.write_bytes(b"I\n1200 Version\n1 0 0 0 TEST Test\n102 H1 41.9 -74.0 0 24 22 1 0 0 0.25 0\n99\n")
    binary = root / supervisor.install.EXECUTABLE
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.touch()
    (root / "Resources/plugins").mkdir(parents=True)


class Rig:
    def __init__(self, root, broker, count=4, live=False, database=None):
        self.root = Path(root)
        airport(self.root, database)
        self.host = Host(root)
        if live and database:
            from autoortho.photogrammetry.geo import Cell
            from .dem import probe_heights
            cell = Cell.at(40.7484, -73.9857)
            self.host.terrain(cell, probe_heights(database, cell))
        self.old_env = dict(os.environ)
        os.environ["AO_PHOTO_TEST_CELLS"] = str(count)
        os.environ["AO_PHOTO_TEST_SOURCE"] = "live" if live else "fixture"
        os.environ["AO_PHOTO_PLUGIN"] = os.environ["AO_TEST_PHOTO_PLUGIN"]
        self.settings = asdict(Options(enabled=True))
        cfg = NS(photogrammetry=self.settings, paths=NS(xplane_path=str(root)),
                 is_custom=lambda section, key: False)
        limits = Limits(ram_gb=5, vram_gb=8, bandwidth_mbps=None, cpu_cores=6)
        self.mount = NS(cfg=cfg, mount_workers=[NS(pid=os.getpid())], _active_mountpoints=[],
                        _download_broker=broker, _resource_limits=lambda: limits)
        self.control = supervisor.Supervisor(self.mount)
        self.dest, self.key = address(self.control.target)
        self.sensor = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.next_emit = self.seq = 0
        self.values = dict.fromkeys(VETOES, 0)
        self.row_queue_in_grace = False
        self.frozen = False
        self.seen = []
        self.control.start()

    def frame(self):
        now = time.monotonic()
        if now >= self.next_emit and not self.frozen:
            self.seq += 1
            sample = Sample(self.seq, 1, now, now, self.values, row_queue_in_grace=self.row_queue_in_grace)
            self.sensor.sendto(packet(self.key, "sample", pid=os.getpid(), sample=asdict(sample)), self.dest)
            self.next_emit = now+.19
        self.host.step()
        if self.host.stats["pending"]:
            obj = self.root / self.host.path
            dds = obj.with_name("texture.dds")
            assert obj.exists() and dds.exists(), obj
            with obj.open("rb") as f:
                assert f.read(25).startswith(b"I\n800\nOBJ")
            with dds.open("rb") as f:
                header = f.read(128)
            assert header[84:88] == b"DXT1"
            self.seen.append((obj.name, int.from_bytes(header[12:16], "little"), obj.stat().st_size))
            self.host.finish()

    def wait(self, check, timeout=10, verbose=False):
        start = time.monotonic()
        last = 0
        while time.monotonic()-start < timeout:
            self.frame()
            now = time.monotonic()
            if verbose and now-last > 1.:
                s = self.control.latest
                print(round(now-start, 2), self.host.stats["instances"],
                      s.get("message"), s.get("requests"), s.get("source_bytes"),
                      s.get("completed"), self.control.restarts, flush=True)
                last = now
            if check():
                return
            time.sleep(.014)
        age = f"last report {time.monotonic()-self.control.last:.1f} s ago"
        raise AssertionError((age, supervisor.status(), self.host.stats, self.seen))

    def delay(self, seconds):
        until = time.monotonic()+seconds
        self.wait(lambda: time.monotonic() >= until, seconds+1)

    def detailed(self, count):
        """Require a confirmed L18 instance per cell, even if a coarse offer was superseded.

        A coarse model whose finer one is ready first is loaded and never placed."""
        s, stats = self.control.latest, self.host.stats
        if (stats["instances"] != count or stats["pending"] or s.get("active") != count or
                s.get("loading") or s.get("completed", 0) < count*2 or
                s.get("placements", 0) != stats["instances"]+stats["drops"] or stats["objects"]):
            return False
        base = self.host.base
        try:
            token = protocol.ENDPOINT.unpack((base / "endpoint.bin").read_bytes())[1]
            state = protocol.State.read(base / "state.bin", token)
            if state.pending or state.failed or len(state.active) != count:
                return False
            for key, asset in state.active.items():
                manifest = base / "tiles" / ("pg-" + asset.hex()) / "manifest.json"
                row = json.loads(manifest.read_bytes())["row"]
                if row["key"] != key or row["level"] != 18:
                    return False
        except (OSError, struct.error, ValueError):
            return False
        return True

    def close(self):
        self.control.quit.set()
        try:
            self.wait(lambda: not self.control.thread.is_alive(), 6)
            self.control.stop()
        finally:
            self.host.close()
            self.sensor.close()
            for k in ("AO_PHOTO_TEST_CELLS", "AO_PHOTO_TEST_SOURCE", "AO_PHOTO_PLUGIN"):
                if k in self.old_env:
                    os.environ[k] = self.old_env[k]
                else:
                    os.environ.pop(k, None)


def run(live=False, database=None):
    count = 1 if live else 4
    with (tempfile.TemporaryDirectory(prefix="ao-photo-host-") as root,
          HTTP2Broker(in_process=True, max_bytes_per_second=12_500_000) as broker):
        rig = Rig(root, broker, count, live, database)
        try:
            rig.wait(lambda: rig.detailed(count), 65 if live else 18, verbose=True)
            assert not rig.host.stats["errors"] and not rig.control.latest["load_failures"]
            print(rig.seen, rig.control.latest, flush=True)
        finally:
            rig.close()
        assert not list((Path(root) / "Output/AutoOrthoPhoto/tiles").iterdir())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="One live Google cell")
    parser.add_argument("--packaged", type=Path, help="Path to the test build of autoortho.exe")
    args = parser.parse_args()
    if args.packaged:
        app = args.packaged.resolve(strict=True)
        plugin = app.parent / "ao_files/photogrammetry/AutoOrthoPhoto.xpl"
        assert plugin.read_bytes() == Path(os.environ["AO_TEST_PHOTO_PLUGIN"]).read_bytes()
        assert not list(app.parent.rglob("XPLM_64.dll"))
        supervisor.sys = NS(frozen=True, executable=str(app))
    run(args.live, os.environ.get("AO_PHOTO_TEST_DATABASE"))
