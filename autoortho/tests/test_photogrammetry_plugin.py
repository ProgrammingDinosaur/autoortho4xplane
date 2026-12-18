"""Exercise the shipping .xpl against the SDK stub in a dedicated Python process."""
import os
import socket
from statistics import quantiles
import sys
import time

import pytest

from autoortho.photogrammetry import protocol as wire
from tools.photogrammetry.host import Host


pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or not os.getenv("AO_TEST_PHOTO_PLUGIN"),
    reason="Build with tools/photogrammetry/build_plugin.py --fake and set AO_TEST_PHOTO_PLUGIN",
)


class Peer:
    def __init__(self, host):
        self.host = host
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.setblocking(False)
        self.hello()
        self.allow = True
        self.last = None
        self.height = None
        self.target = None

    def hello(self):
        self.token = os.urandom(16)
        self.seq = 0
        wire.atomic(self.host.base / "endpoint.bin",
                    wire.ENDPOINT.pack(b"APE1", self.token, self.sock.getsockname()[1], os.getpid()))

    def tick(self):
        self.host.step()
        try:
            data, addr = self.sock.recvfrom(2048)
        except BlockingIOError:
            return
        if data[4:20] != self.token:
            return
        if data[:4] == b"APH1":
            self.height = wire.HEIGHTS.unpack(data)
            return
        self.target = addr
        self.last = v = wire.View.read(data, self.token)
        self.grant = wire.GRANT.pack(b"APG1", self.token, v.seq, v.epoch, self.seq,
                                     12000, 4 << 20, 1024, self.allow)
        self.sock.sendto(self.grant, addr)

    def until(self, check, seconds=4):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.tick()
            if check():
                return
            time.sleep(.004)
        pytest.fail(f"timed out {self.last} {self.host.stats}")

    def wait(self, duration):
        until = time.monotonic() + duration
        self.until(lambda: time.monotonic() > until, duration + 1)

    def publish(self, rows, mode=wire.SHOW, corrupt=False):
        self.seq += 1
        data = wire.catalog(self.token, self.seq, self.last.epoch, mode, rows)
        if corrupt:
            data = data[:-1] + bytes([data[-1] ^ 1])
        wire.atomic(self.host.base / "catalog.bin", data)


def row(idx, generation, lat=40.7484):
    return wire.Row(idx, (idx+10000*generation).to_bytes(16, "big"), lat, -73.9857,
                    15, 16, 1024, 1000, 100)


def test_instance_lifetime(tmp_path):
    with Host(tmp_path / "Scenery with spaces é") as h:
        p = Peer(h)
        p.until(lambda: p.last and p.last.moving)
        assert p.last.agl == 350 and p.last.aircraft_agl == 350
        probe = wire.PROBE.pack(b"APQ1", p.token, 1, p.last.epoch, 40.7484, -73.9857, .002, .002)
        p.sock.sendto(probe, p.target)
        p.until(lambda: p.height)
        assert p.height[4:] == (b"\1"*225, *([15.] * 225))
        p.until(lambda: p.last.frames > 0)
        assert p.last.frame_p95_ms == p.last.frame_p99_ms == 17
        assert p.last.frames*1e6/p.last.elapsed_us == pytest.approx(60, abs=.01)
        assert p.last.loop_p95_us <= p.last.loop_p99_us
        assert not p.last.covered
        p.publish([row(1, 1)], corrupt=True)
        p.wait(.6)
        assert not h.stats["loads"]
        p.publish([row(1, 1)])
        p.until(lambda: h.stats["pending"])
        assert h.path == f"Output/AutoOrthoPhoto/tiles/pg-{row(1, 1).asset.hex()}/mesh.obj"
        h.finish()
        p.tick()
        assert h.stats["instances"] == h.stats["credits"] == 1
        p.publish([row(1, 2)])
        p.until(lambda: h.stats["pending"])
        h.finish(0)
        p.tick()
        assert h.stats["instances"] == 1 and h.stats["drops"] == 0
        p.wait(.45)
        assert h.stats["loads"] == 2
        p.publish([row(1, 3)])
        p.until(lambda: h.stats["pending"])
        h.finish(2)
        p.tick()
        assert h.stats["instances"] == 1 and h.stats["objects"] == 0
        p.publish([row(1, 4)])
        p.until(lambda: h.stats["pending"])
        h.camera(flags=1)
        p.tick()
        h.finish()
        p.wait(.25)
        assert h.stats["instances"] == h.stats["objects"] == 1
        h.camera()
        p.tick()
        assert h.stats["peak"] == 2 and h.stats["drops"] == 1
        p.until(lambda: p.last.applied == p.seq and not p.last.pending)
        # A view advertises a revision before its independent disk write completes.
        p.until(lambda: wire.State.read(h.base / "state.bin", p.token).active.get(1)
                == row(1, 4).asset)
        epoch = p.last.epoch
        p.hello()
        p.until(lambda: p.last.epoch != epoch)
        p.publish([row(1, 4)])
        p.wait(.65)
        assert h.stats["loads"] == 4 and h.stats["drops"] == 1
        p.publish([row(1, 5)])
        p.until(lambda: h.stats["pending"])
        h.camera(lat=42)
        p.tick()
        h.finish()
        p.tick()
        assert h.stats["instances"] == h.stats["objects"] == 0 and h.stats["peak"] == 2
        p.publish([row(2, 1, 42)])
        p.until(lambda: h.stats["pending"])
        h.plugin.XPluginDisable()
        assert h.plugin.XPluginEnable()
        h.finish()
        assert h.stats["objects"] == 0
        p.wait(.4)
        p.allow = False
        p.publish([row(2, 2, 42)])
        p.wait(.65)
        assert h.stats["loads"] == 6
        p.allow = True
        h.step(.12)
        p.wait(.3)
        assert h.stats["loads"] == 6
        p.until(lambda: h.stats["pending"])
        h.finish()
        p.tick()
        assert h.stats["instances"] == 1
        p.publish([], wire.HOLD)
        p.wait(.5)
        assert h.stats["instances"] == 1
        p.publish([], wire.CLEAR)
        p.until(lambda: h.stats["instances"] == 0)
        p.sock.close()


@pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_STRESS"), reason="Explicit 200-swap test")
def test_two_hundred_swaps(tmp_path):
    with Host(tmp_path) as h:
        p = Peer(h)
        p.until(lambda: p.last and p.last.moving)
        rows = [row(i, 1) for i in range(200)]
        for generation in (1, 2):
            p.publish([row(i, generation) for i in range(200)])
            for i in range(200):
                p.until(lambda: h.stats["pending"])
                assert row(i, generation).asset.hex() in h.path
                if i % 10 == 0:
                    p.wait(.06)
                h.finish()
                p.tick()
                assert h.stats["instances"] == (200 if generation == 2 else i+1)
        assert h.stats["peak"] == 201 and h.stats["drops"] == len(rows)
        assert h.stats["objects"] == 0
        p.until(lambda: p.last.active == 200 and not p.last.pending)
        q = quantiles(h.times, n=100)
        print("SDK host", h.stats, "callback ms p95/p99", q[94], q[98])
        p.sock.close()
