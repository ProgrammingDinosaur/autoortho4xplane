"""Exercise the shipping .xpl against the SDK stub in a dedicated Python process."""
from contextlib import suppress
from dataclasses import replace
import itertools
import os
from pathlib import Path
import shutil
import socket
import subprocess
from statistics import quantiles
import sys
import time

import pytest

from autoortho.photogrammetry import protocol as wire
from autoortho.photogrammetry.geo import Cell, below
from tools.photogrammetry.host import Host


pytestmark = pytest.mark.skipif(
    not os.getenv("AO_TEST_PHOTO_PLUGIN"),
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
                    wire.ENDPOINT.pack(wire.ENDPOINT_MAGIC, self.token, self.sock.getsockname()[1], os.getpid()))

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
            try:
                if check():
                    return
            except (PermissionError, FileNotFoundError):
                pass  # The plugin is replacing state.bin, or has not written it yet. The worker reads again too.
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
        for attempt in range(20):
            try:
                return wire.atomic(self.host.base / "catalog.bin", data)
            except PermissionError:  # The plugin is reading the last one.
                if attempt == 19:
                    raise
                time.sleep(.01)


def row(idx, generation, lat=40.7484):
    return wire.Row(idx, (idx+10000*generation).to_bytes(16, "big"), lat, -73.9857,
                    15, 16, 1024, 1000, 100)


@pytest.mark.skipif(os.name != "posix", reason="Windows uses a named kernel event")
def test_start_signal_follows_the_endpoint_without_flight_callbacks(tmp_path):
    import fcntl
    import stat

    def expect(token, value):
        path = h.base / f"start-{token.hex()}.lock"
        deadline = time.monotonic()+3
        while time.monotonic() < deadline:
            try:
                if path.read_bytes() == value:
                    break
            except FileNotFoundError:
                pass
            time.sleep(.01)
        assert path.read_bytes() == value
        assert stat.S_ISREG(path.lstat().st_mode)
        assert stat.S_IMODE(path.stat().st_mode) == private_mode
        with path.open("rb") as reader, pytest.raises(BlockingIOError):
            fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return path

    with Host(tmp_path / "Départ", menu=True) as h:
        # Compare against the filesystem's representation of a private file.
        private = h.base / "private"
        os.close(os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        private_mode = stat.S_IMODE(private.stat().st_mode)
        peer = Peer(h)
        try:
            first = expect(peer.token, b"S")
            h.plugin.XPluginReceiveMessage(0, 102, None)
            expect(peer.token, b"L")
            peer.hello()
            second = expect(peer.token, b"L")
            assert not first.exists()
            h.plugin.XPluginDisable()
            deadline = time.monotonic()+3
            while second.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            assert not second.exists()
            assert h.plugin.XPluginEnable()
            expect(peer.token, b"L")
        finally:
            peer.sock.close()
    assert not second.exists()


def test_plugin_ignores_old_endpoint_and_catalog(tmp_path):
    from autoortho.photogrammetry import buildings

    with Host(tmp_path/"versions") as h:
        old = os.urandom(16)
        wire.atomic(h.base/"endpoint.bin", wire.ENDPOINT.pack(b"APE1", old, 27000, os.getpid()))
        time.sleep(1.25)  # The I/O thread checks the endpoint once per second.
        assert buildings.phase(old, h.root) == buildings.OFF
        peer = Peer(h)
        try:
            peer.until(lambda: peer.last)
            peer.seq = 1
            data = wire.catalog(peer.token, 1, peer.last.epoch, wire.HOLD, ())
            wire.atomic(h.base/"catalog.bin", b"APC1"+data[4:])
            peer.wait(1.)
            assert not peer.last.applied
            peer.publish([], wire.HOLD)
            peer.until(lambda: peer.last.applied == 2)
        finally:
            peer.sock.close()


def test_plugin_reload_keeps_view_numbers_increasing_on_a_reused_port(tmp_path):
    views = []
    for i in range(2):
        with Host(tmp_path/str(i)) as h:
            p = Peer(h)
            try:
                p.until(lambda: p.last and p.last.moving)
                if not i:
                    p.wait(.55)
                views.append(p.last)
            finally:
                p.sock.close()
    # The same loopback address has to clear both worker checks.
    assert views[1].epoch != views[0].epoch
    assert views[1].seq > views[0].seq


def test_low_sun_over_a_bare_valley(tmp_path):
    import ctypes as ct

    with Host(tmp_path/"ridge", auto_shift=True) as h:
        p = Peer(h)
        lat, lon = 19.43, -99.08
        frames = 13*13

        def camera(alt=2540, flags=0):
            h.camera(lat, lon, alt-15, heading=0, flags=flags)

        def terrain(height, valley=None):
            dem = [height]*225
            if valley is not None:
                dem[6*15+7] = valley  # One low sample 3 km north of the camera.
            h.stub.fake_dem.argtypes = [ct.c_double]*4+[ct.POINTER(ct.c_float)]
            h.stub.fake_dem(lat, lon, 42000/111195, 42000/84000, (ct.c_float*225)(*dem))

        try:
            camera()
            terrain(2240)
            h.stub.fake_sun(180, 5)
            p.until(lambda: p.last and p.last.moving)
            # The nearest roof shades the bare valley ahead of the camera.
            # Seven identical houses farther south cannot reach the view.
            rows = [replace(row(i, 1), lat=lat-d/111195, lon=lon, altitude=2470, low=-2, high=12)
                    for i, d in enumerate((2000, 5000, 6000, 7000, 8000, 9000, 10000, 11000), 1)]
            p.publish(rows)
            for _ in rows:
                p.until(lambda: h.stats["pending"])
                h.finish()
            p.wait(.55)
            h.stub.fake_view_flags(0)
            h.stub.fake_protect(frames-1)
            assert h.stats["shown"] == len(rows)
            assert h.stub.fake_protect(1) == 1
            assert h.stats["shown"] == 1
            assert h.stub.fake_held(1) == 0
            for angle in (10, 15):
                h.stub.fake_sun(180, angle)
                assert h.stub.fake_protect(1) == 1
                assert h.stats["shown"] < len(rows)/2
            h.stub.fake_sun(180, 5)
            # Failed probes are repeated. The last complete pass stays valid,
            # because showing everything for a moment costs a stutter.
            camera(flags=8)
            for _ in range(3):
                assert h.stub.fake_protect(1) == 1
                assert h.stats["shown"] == 1
            camera()
            assert h.stub.fake_protect(frames) == frames
            assert h.stats["shown"] == 1

            # Two rows of points without ground must not hold up the others.
            # The pass that has begun still knows two samples of the valley.
            terrain(2470)
            for left in (117, 119):
                camera(flags=8)
                h.stub.fake_protect(60+50)
                camera()
                h.stub.fake_protect(left-1)
                assert h.stats["shown"] == 1
                h.stub.fake_protect(1)
            assert h.stats["shown"] == 0
            terrain(2240)
            h.stub.fake_protect(2*frames)
            assert h.stats["shown"] == 1

            camera(2750)
            p.tick()
            assert h.stats["shown"] == len(rows)
            p.wait(.35)
            assert h.stats["shown"] == 1
            # New local axes. The old floor counts with a wide margin, never less.
            h.stub.fake_axes((ct.c_double*9)(1, 0, 0, 0, 1, 0, 0, 0, 1))
            p.tick()
            h.stub.fake_protect(1)
            assert 1 < h.stats["shown"] < len(rows)
            h.stub.fake_protect(frames)
            assert h.stats["shown"] == 1
            terrain(2470)
            h.stub.fake_protect(2*frames)
            assert h.stats["shown"] == 0
            terrain(2470, valley=2240)
            h.stub.fake_protect(frames)
            assert h.stats["shown"] == 1

            # Include the full callback with a simulated 5 us terrain query.
            samples = []
            h.stub.fake_probe_cost(ct.c_double(5.))
            try:
                for _ in range(10000):
                    start = time.perf_counter_ns()
                    calls = h.stub.fake_protect(1)
                    samples.append(time.perf_counter_ns()-start)
                    assert calls == 1
            finally:
                h.stub.fake_probe_cost(ct.c_double(0.))
            print("Shadow callback, 10000 frames and probes, mean/p99 us",
                  sum(samples)/len(samples)/1000, quantiles(samples, n=100)[98]/1000)
        finally:
            p.sock.close()


def test_protect_the_view_without_retiring_objects(tmp_path):
    with Host(tmp_path / "view", auto_shift=True) as h:
        p = Peer(h)
        h.camera(heading=0)
        p.until(lambda: p.last and p.last.moving)
        p.publish([row(2, 1, lat=40.70)])  # far behind
        p.until(lambda: h.stats["pending"])
        h.finish()
        p.wait(.4)
        assert h.stats["shown"] == h.stats["instances"] == 1  # add-on camera
        h.stub.fake_view_flags(0)
        p.until(lambda: h.stats["shown"] == 0, 1.)
        assert h.stats["instances"] == h.stats["loads"] == 1
        for mode in (1, 2, 4, 8, 16):  # controlled, multiple windows, VR, stretch, shift
            h.stub.fake_view_flags(mode)
            p.tick()
            assert h.stats["shown"] == 1
            h.stub.fake_view_flags(0)
            p.until(lambda: not h.stats["shown"], 1.)
        for name, phase in ((b"sim/view/back", 0), (b"sim/view/quick_look_19", 2),
                            (b"sim/general/hat_switch_right", 0)):
            assert h.stub.fake_command(name, phase) == 1
            p.tick()
            assert h.stats["shown"] == 1
            p.until(lambda: not h.stats["shown"], 1.)
        h.camera(heading=180)
        p.tick()
        assert h.stats["shown"] == 1
        p.wait(.3)
        assert h.stats["shown"] == h.stats["loads"] == 1
        assert h.stats["drops"] == 0
        assert h.stub.fake_watchers() > 0
    assert h.stub.fake_watchers() == 0


def test_camera_plugin_gets_the_short_scenery_pass_after_smooth_seconds(tmp_path):
    """Camera plugins hold the camera for whole flights. Their cuts are not announced."""
    with Host(tmp_path / "camera", auto_shift=True) as h:
        p = Peer(h)
        h.camera(heading=0)
        p.until(lambda: p.last and p.last.moving)
        p.publish([row(2, 1, lat=40.70)])  # far behind
        p.until(lambda: h.stats["pending"])
        h.finish()
        h.stub.fake_view_flags(1)
        p.wait(1.5)
        assert h.stats["shown"] == h.stats["instances"] == 1
        p.until(lambda: not h.stats["shown"], 2.)
        for _ in range(2):  # A cut shows everything at once, for two more seconds.
            h.camera(heading=90)
            p.tick()
            assert h.stats["shown"] == 1
            p.wait(1.5)
            assert h.stats["shown"] == 1
            h.camera(heading=0)
            p.tick()
            p.until(lambda: not h.stats["shown"], 4.)
        assert h.stats["loads"] == 1 and h.stats["drops"] == 0


@pytest.mark.parametrize("missing", [32, 128])
def test_missing_view_command_keeps_all_visible(tmp_path, missing):
    with Host(tmp_path / "older") as h:
        h.plugin.XPluginDisable()
        h.stub.fake_view_flags(missing)
        assert h.plugin.XPluginEnable()
        p = Peer(h)
        p.until(lambda: p.last and p.last.moving)
        p.publish([row(1, 1, lat=40.70)])
        p.until(lambda: h.stats["pending"])
        h.finish()
        p.wait(.5)
        assert h.stats["shown"] == h.stats["instances"] == 1
    assert h.stub.fake_watchers() == 0


def test_missing_optional_view_commands_still_allows_hiding(tmp_path):
    with Host(tmp_path / "legacy") as h:
        h.plugin.XPluginDisable()
        h.stub.fake_view_flags(64)
        assert h.plugin.XPluginEnable()
        p = Peer(h)
        p.until(lambda: p.last and p.last.moving)
        p.publish([row(1, 1, lat=40.70)])
        p.until(lambda: h.stats["pending"])
        h.finish()
        p.until(lambda: h.stats["instances"] and not h.stats["shown"], 1.)
        assert h.stub.fake_watchers() == 9
        messages = h.stub.fake_view_messages()
        p.wait(.15)
        assert messages and h.stub.fake_view_messages() == messages
        assert h.stub.fake_command(b"sim/view/back", 0) == 1
        p.tick()
        assert h.stats["shown"] == 1
    assert h.stub.fake_watchers() == 0


def test_view_control_pair_can_keep_the_complete_scene(tmp_path):
    # MinGW and CPython can use different C runtimes. Set the environment
    # before the plugin process starts, exactly as in the flight harness.
    subprocess.run([sys.executable, "-c",
                    "import runpy,sys; from pathlib import Path; "
                    "runpy.run_path(sys.argv[1])['_complete_view'](Path(sys.argv[2]))",
                    __file__, str(tmp_path)], check=True, timeout=30,
                   env=dict(os.environ, AO_PHOTO_VIEWS="0"))


def _complete_view(tmp_path):
    with Host(tmp_path / "complete") as h:
        h.stub.fake_view_flags(0)
        p = Peer(h)
        p.until(lambda: p.last and p.last.moving)
        p.publish([row(1, 1, lat=40.70)])
        p.until(lambda: h.stats["pending"])
        h.finish()
        p.wait(.75)
        assert h.stats["shown"] == h.stats["instances"] == 1
        assert h.stub.fake_watchers() == 0


def test_bad_catalog_lengths_do_not_displace_owners_or_block_a_repair(tmp_path):
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            p.publish([row(1, 1)])
            p.until(lambda: h.stats["pending"])
            h.finish()
            p.until(lambda: h.stats["shown"] == 1)
            p.seq += 1
            path = h.base/"catalog.bin"
            data = wire.catalog(p.token, p.seq, p.last.epoch, wire.SHOW, [row(2, 1)])
            head = wire.HEADER.unpack_from(data)
            for bad in (data[:1], data[:-1], data + bytes(wire.ROW.size*wire.MAX_ROWS),
                        *(wire.HEADER.pack(*head[:-2], n, head[-1])+data[wire.HEADER.size:]
                          for n in (0, 2, wire.MAX_ROWS+1, 0xffffffff))):
                wire.atomic(path, bad)
                p.wait(.32)
                assert h.stats["loads"] == h.stats["shown"] == 1
                assert not h.stats["drops"] and p.last.applied == p.seq-1
            # Even the same sequence must recover when the file is complete.
            wire.atomic(path, data)
            p.until(lambda: h.stats["pending"])
            h.finish()
            p.until(lambda: p.last.applied == p.seq and h.stats["shown"] == 1)
            assert h.stats["loads"] == 2 and h.stats["drops"] == 1
        finally:
            p.sock.close()


def test_instance_lifetime(tmp_path):
    with Host(tmp_path / "Scenery with spaces é") as h:
        p = Peer(h)
        p.until(lambda: p.last and p.last.moving)
        assert p.last.agl == 350 and p.last.aircraft_agl == 350
        probe = wire.probes(p.token, p.last.epoch, [(1, 40.7484, -73.9857, .002, .002)])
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
        assert h.stats["instances"] == 1 and not h.stats["credits"]  # No text over the view.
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
        h.camera(flags=1)  # A pause is the best time to load, not a reason to stop.
        p.tick()
        assert p.last.moving
        h.finish()
        p.tick()
        # The successor gets its texture out of sight before the exchange.
        assert h.stats["instances"] == 2 and h.stats["drops"] == h.stats["objects"] == 0
        p.until(lambda: p.last.applied == p.seq and not p.last.pending)
        state = []

        def warming():
            try:
                state[:] = [wire.State.read(h.base / "state.bin", p.token)]
            except (OSError, ValueError):
                return False
            return state[0].warming
        p.until(warming)
        assert state[0].active == {1: row(1, 1).asset} and state[0].warming == {1: row(1, 4).asset}
        assert state[0].displayed(1, row(1, 1).asset) and state[0].pinned == {row(1, 1).asset, row(1, 4).asset}
        p.until(lambda: h.stats["drops"] == 1)
        assert h.stats["peak"] == 2 and h.stats["instances"] == 1
        h.camera()
        p.tick()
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
        epoch = p.last.epoch
        h.camera(lat=42)
        p.tick()
        h.finish()
        p.tick()
        assert h.stats["instances"] == h.stats["objects"] == 0 and h.stats["peak"] == 2
        # Publish against the new epoch even when loopback delivery is deferred.
        p.until(lambda: p.last.epoch != epoch and p.last.lat == 42)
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


@pytest.mark.parametrize("approved", (1, 2))
def test_epoch_reset_during_warmup_requires_fresh_approval(tmp_path, approved):
    """A delayed worker cannot reveal a previous epoch's replacement."""
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            for revision in (1, 2):
                p.publish([row(1, revision)])
                p.until(lambda: h.stats["pending"])
                h.finish()
                p.tick()
            original, coming = row(1, 1).asset, row(1, 2).asset
            assert h.stats["instances"] == 2 and h.stats["shown"] == 1
            old = p.last.epoch
            h.plugin.XPluginReceiveMessage(0, 104, None)
            p.until(lambda: p.last.epoch != old)
            p.wait(.68)
            state = wire.State.read(h.base/"state.bin", p.token)
            assert state.active == {1: original}
            assert state.warming == {1: coming}
            assert state.pinned == {original, coming}
            assert h.stats["instances"] == 2 and h.stats["shown"] == 1
            p.publish([row(1, approved)])
            p.until(lambda: h.stats["instances"] == 1)
            p.until(lambda: wire.State.read(h.base/"state.bin", p.token).pinned == {row(1, approved).asset})
            assert h.stats["loads"] == 2 and h.stats["drops"] == 1
        finally:
            p.sock.close()


def test_unwanted_successor_never_becomes_visible(tmp_path):
    """A replacement loads its texture 600 m down. The view can change its mind meanwhile."""
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)

            def load(asset):
                p.publish([row(1, asset)])
                p.until(lambda: h.stats["pending"])
                h.finish()
                p.tick()
            load(1)
            assert h.stats["shown"] == h.stats["instances"] == 1  # Bare ground gets it at once.
            load(2)
            assert h.stats["instances"] == 2 and h.stats["shown"] == 1
            p.publish([row(1, 1)])
            p.until(lambda: h.stats["instances"] == 1)
            p.wait(.8)
            assert h.stats["shown"] == 1 and h.stats["drops"] == 1
            assert wire.State.read(h.base/"state.bin", p.token).active == {1: row(1, 1).asset}
            # A third version replaces the second before that one was ever seen.
            load(3)
            load(4)
            shown = []
            tick = p.tick
            p.tick = lambda: (tick(), shown.append(h.stats["shown"]))
            p.until(lambda: h.stats["instances"] == 1)
            p.until(lambda: wire.State.read(h.base/"state.bin", p.token).active == {1: row(1, 4).asset})
            assert set(shown) == {1} and h.stats["objects"] == 0
        finally:
            p.sock.close()


def test_the_last_models_of_a_large_city_are_exchanged_while_lists_keep_coming(tmp_path):
    """Each list once restarted the pass, so the newest models stayed hidden for the rest of a flight."""
    area = Cell.at(40.7484, -73.9857)
    city = [row(i, 1) for i in range(1, 240)]
    quarters = [replace(row(key, 1), level=18) for key in below(area.ident)]
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            p.allow = 8

            def load(rows, count):
                p.publish(rows)

                def there():
                    while h.stats["pending"]:
                        h.finish()
                    return h.stats["instances"] == count
                p.until(there, 20)
            load([*city, row(area.ident, 1)], 240)
            assert h.stats["shown"] == 240
            load([*city, *quarters], 244)
            tick, turn = p.tick, itertools.count()

            def busy():
                # Always one more change somewhere else, as in flight.
                with suppress(PermissionError):  # The plugin is reading or writing.
                    if wire.State.read(h.base/"state.bin", p.token).applied == p.seq:
                        p.publish([*city[:-1], replace(city[-1], altitude=15.+next(turn) % 2), *quarters])
                time.sleep(.05)  # A few frames for each list, or a larger city for more.
                tick()
            p.tick = busy
            p.until(lambda: h.stats["instances"] == 243)
            assert h.stats["shown"] == 243
        finally:
            p.sock.close()


def test_full_slots_cannot_strand_partial_splits_or_merges(tmp_path):
    """Three quarters of each parent fill the planner's 60 spare slots."""
    fixed = [row(i, 1) for i in range(1, wire.MAX_ACTIVE-159)]
    parents = [row(i, 1) for i in range(4000, 4040)]
    parts = [[replace(row(key, 1), level=18) for key in below(r.key)] for r in parents]
    first = parents[:20] + [r for group in parts[20:] for r in group]
    second = [group[i] for i in range(4) for group in parts[:20]] + parents[20:]
    with Host(tmp_path) as h:
        p = Peer(h)
        p.allow = wire.MAX_LOADS
        try:
            p.until(lambda: p.last and p.last.moving)

            def show(rows, swapping=False):
                p.publish(rows)
                expected = {r.key: r.asset for r in rows}

                def there():
                    while h.stats["pending"]:
                        h.finish()
                    if swapping:
                        # Each complete exchange changes the picture by three.
                        shown = h.stats["shown"]
                        assert len(fixed)+40 <= shown <= wire.MAX_ACTIVE
                        assert (shown-len(fixed)-40) % 3 == 0
                    if not swapping and h.stats["instances"] != len(rows):
                        return False
                    state = wire.State.read(h.base/"state.bin", p.token)
                    if swapping and state.applied == p.seq:
                        for parent, group in zip(parents, parts):
                            whole = state.displayed(parent.key, parent.asset)
                            assert all(state.displayed(r.key, r.asset) != whole for r in group)
                    return not state.waiting and state.active == expected
                p.until(there, 20 if swapping else 120)

            show(first + fixed)
            show(second + fixed, swapping=True)
            # Also exercise a full plugin without any planner reserve.
            fixed.extend(row(i, 1) for i in range(3500, 3560))
            show(second + fixed)
            show(first + fixed, swapping=True)
            assert h.stats["shown"] == h.stats["instances"] == wire.MAX_ACTIVE
        finally:
            p.sock.close()


@pytest.mark.parametrize("conflict", ["retained", "parent_first", "parent_last"])
def test_exchange_waits_for_a_non_overlapping_catalog(tmp_path, conflict):
    """Do not uncover three siblings or one missing quarter while a join changes."""
    area = Cell.at(40.7484, -73.9857).parent(15)
    cells = [Cell(area.row*2+i, area.col*2+j) for i in range(2) for j in range(2)]
    parts = [replace(row(c.ident, 1), lat=c.lat, lon=c.lon, level=18) for c in cells]
    block = wire.WholeRow(area.ident, bytes([7]*16), area.lat, area.lon, 15, 18, 1024, 1000, 100)
    quarters = [replace(row(k, 1), level=19) for k in below(parts[0].key)]
    if conflict == "retained":
        # A new join would cover the fourth cell which still has its own row.
        before, mixed, after = parts, [block, parts[-1]], [block]
    else:
        # A split of a join includes a full cell alongside three of its quarters.
        before = [block]
        mixed = parts + quarters[:3] if conflict == "parent_first" else quarters[:3] + parts
        after = quarters + parts[1:]

    with Host(tmp_path) as h:
        p = Peer(h)
        p.allow = wire.MAX_LOADS
        try:
            p.until(lambda: p.last and p.last.moving)

            def poll():
                while h.stats["pending"]:
                    h.finish()
                return wire.State.read(h.base/"state.bin", p.token)

            def complete(rows):
                s = poll()
                return (s.applied == p.seq and not s.waiting and not s.pending
                        and s.active == {r.key: r.asset for r in rows})

            p.publish(before)
            p.until(lambda: complete(before))
            p.publish(mixed)

            def loaded():
                state = poll()
                return state.applied == p.seq and all(state.active.get(r.key) == r.asset for r in mixed)
            p.until(loaded)
            # The wait must last beyond the half-second below ground.
            p.wait(.8)
            state = poll()
            # A block opens into its complete parts. The three quarters stay beneath one of them.
            now = before if len(before) > 1 else parts
            assert all(state.displayed(r.key, r.asset) for r in now)
            assert h.stats["shown"] == len(now)
            p.publish(after)

            def exchanged():
                assert h.stats["shown"] in {len(now), len(after)}
                return complete(after)
            p.until(exchanged)
            assert h.stats["shown"] == h.stats["instances"] == len(after)
        finally:
            p.sock.close()


def test_permanent_overlap_settles_on_the_whole_area(tmp_path):
    """A continuing series of mixed catalogs must not restart the wait."""
    parent = row(Cell.at(40.7484, -73.9857).ident, 1)
    children = [replace(row(k, 1), level=18) for k in below(parent.key)]
    with Host(tmp_path) as h:
        p = Peer(h)
        p.allow = wire.MAX_LOADS
        try:
            def settled(rows):
                while h.stats["pending"]:
                    h.finish()
                s = wire.State.read(h.base/"state.bin", p.token)
                return (s.applied == p.seq and not s.waiting and not s.pending
                        and s.active == {r.key: r.asset for r in rows})

            p.until(lambda: p.last and p.last.moving)
            p.publish(children)
            p.until(lambda: settled(children))
            for _ in range(12):
                p.publish([children[-1], parent])
                p.wait(.25)
                while h.stats["pending"]:
                    h.finish()
            # The part that is still listed waits again, beneath the whole.
            p.until(lambda: h.stats["shown"] == 1, 1.)
            state = wire.State.read(h.base/"state.bin", p.token)
            assert state.displayed(parent.key, parent.asset)
            p.publish(children)
            p.until(lambda: settled(children))
        finally:
            p.sock.close()


def test_parts_wait_beneath_a_listed_area_for_as_long_as_it_takes(tmp_path):
    """This is how each area gets its detail. Nothing may be loaded twice."""
    parent = row(Cell.at(40.7484, -73.9857).ident, 1)
    children = [replace(row(k, 1), level=18) for k in below(parent.key)]
    with Host(tmp_path) as h:
        p = Peer(h)
        p.allow = wire.MAX_LOADS
        try:
            def poll():
                while h.stats["pending"]:
                    h.finish()
                return wire.State.read(h.base/"state.bin", p.token)

            p.until(lambda: p.last and p.last.moving)
            p.publish([parent])
            p.until(lambda: poll().displayed(parent.key, parent.asset))
            for _ in range(14):
                p.publish([parent, *children[:3]])
                p.wait(.25)
                poll()
            assert (h.stats["loads"], h.stats["shown"], h.stats["instances"]) == (4, 1, 4)
            p.publish(children)
            p.until(lambda: poll().active == {r.key: r.asset for r in children} and h.stats["shown"] == 4)
            assert h.stats["loads"] == 5
        finally:
            p.sock.close()


def test_a_joined_model_and_its_parts_change_places_in_one_frame(tmp_path):
    """Sixteen models become one and the other way round, without a gap and without both."""
    area = Cell.at(40.7484, -73.9857).parent(14)
    cells = [Cell(area.row*4+i, area.col*4+j) for i in range(4) for j in range(4)]
    parts = [replace(row(i, 1), key=c.ident, lat=c.lat, lon=c.lon) for i, c in enumerate(cells, 1)]
    whole = wire.WholeRow(area.ident, bytes([7]*16), area.lat, area.lon, 15, 16, 4 << 20, 3_000_000, 32_000)
    with Host(tmp_path) as h:
        p = Peer(h)
        p.allow = wire.MAX_LOADS
        p.until(lambda: p.last and p.last.moving)

        def show(rows):
            """How many models were on display, over all frames until only these are."""
            p.publish(rows)
            seen = set()

            def there():
                while h.stats["pending"]:
                    h.finish()
                seen.add(h.stats["shown"])
                active = wire.State.read(h.base/"state.bin", p.token).active
                return active == {r.key: r.asset for r in rows} and h.stats["instances"] == len(rows)
            p.until(there, 12)
            return seen
        try:
            show(parts)
            for _ in range(2):
                assert show([whole]) == {16, 1}
                assert show(parts) == {16, 1}
            assert h.stats["errors"] == 0
        finally:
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
                if generation == 1:
                    assert h.stats["instances"] == i+1
                else:  # Successors wait their half second next to the shown ones.
                    assert 200 <= h.stats["instances"] <= 400
        p.until(lambda: h.stats["instances"] == 200)
        assert h.stats["drops"] == len(rows)
        assert h.stats["objects"] == 0
        p.until(lambda: p.last.active == 200 and not p.last.pending)
        q = quantiles(h.times, n=100)
        print("SDK host", h.stats, "callback ms p95/p99", q[94], q[98])
        p.sock.close()


@pytest.mark.parametrize("auto_shift", [False, True])
def test_local_tangent_frame_and_origin_shift(tmp_path, auto_shift):
    import ctypes as ct
    import numpy as np

    def basis(lat, lon):
        # Independent ECEF unit vectors for local east, up and south.
        phi, lam = np.radians([lat, lon])
        s, c = np.sin(phi), np.cos(phi)
        u, v = np.sin(lam), np.cos(lam)
        return np.array([[-u, v, 0], [c*v, c*u, s], [s*v, s*u, -c]])

    def rotation(angles):
        h, p, r = np.radians(angles)
        a, b, c = np.cos([h, p, r])
        x, y, z = np.sin([h, p, r])
        return (np.array([[a, 0, -x], [0, 1, 0], [x, 0, a]]) @
                np.array([[1, 0, 0], [0, b, -y], [0, y, b]]) @
                np.array([[c, z, 0], [-z, c, 0], [0, 0, 1]]))

    with Host(tmp_path, auto_shift=auto_shift) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            p.publish([row(1, 1)])
            p.until(lambda: h.stats["pending"])
            h.finish()
            p.tick()
            assert h.stub.fake_read(10) == int(auto_shift)
            assert h.stats["positions"] == 1
            for origin, center in [
                    ((19.5, -99), (19.43207, -99.08844)), ((-27., 153.), (-27.3, 153.4)),
                    ((67., 179.9), (67.4, -179.9)), ((0., 0.), (0., 0.))]:
                expected = basis(*origin) @ basis(*center).T
                count = h.stats["positions"]
                h.stub.fake_axes((ct.c_double*9)(*expected.ravel()))
                p.until(lambda: h.stats["positions"] > count)
                angles = (ct.c_float*3)()
                h.stub.fake_angles(angles)
                np.testing.assert_allclose(rotation(list(angles)), expected, atol=1e-7)
                p.tick()
                assert h.stats["positions"] == count+1 and h.stats["loads"] == 1
        finally:
            p.sock.close()


def test_without_auto_shift_all_models_follow_the_origin_in_one_frame(tmp_path):
    import ctypes as ct
    with Host(tmp_path, auto_shift=False) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            p.publish([row(i, 1) for i in range(1, 131)])
            for _ in range(130):
                p.until(lambda: h.stats["pending"])
                h.finish()
                p.tick()
            before = h.stats["positions"]
            h.stub.fake_axes((ct.c_double*9)(1, 0, 0, 0, 1, 0, 0, 0, 1))
            p.tick()
            assert h.stats["positions"] == before+130
            p.tick()
            assert h.stats["positions"] == before+130
        finally:
            p.sock.close()


def test_a_new_size_of_a_shown_model_keeps_the_memory_count_right(tmp_path):
    small = row(1, 1)
    large = replace(small, geometry=2 << 20, altitude=16)
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            p.publish([small])
            p.until(lambda: h.stats["pending"])
            h.finish()
            p.until(lambda: p.last.active == 1 and not p.last.pending)
            p.publish([large])
            p.until(lambda: p.last.used_mb == 3)  # Rounded up
            p.publish([], wire.CLEAR)
            p.until(lambda: not h.stats["instances"])
            p.until(lambda: p.last.used_mb == 0)
            p.publish([row(2, 1)])
            p.until(lambda: h.stats["pending"])
            h.finish()
            p.until(lambda: h.stats["instances"] == 1)
        finally:
            p.sock.close()


def test_reload_mid_relocation_restarts_at_first_slot(tmp_path):
    import ctypes as ct
    with Host(tmp_path, auto_shift=True) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            p.publish([row(i, 1) for i in range(1, 98)])
            for _ in range(97):
                p.until(lambda: h.stats["pending"])
                h.finish()
                p.tick()
            assert h.stats["instances"] == 97
            before = h.stats["positions"]
            h.stub.fake_axes((ct.c_double*9)(1, 0, 0, 0, 1, 0, 0, 0, 1))
            p.tick()
            assert h.stats["positions"] == before+96
            h.plugin.XPluginReceiveMessage(0, 104, None)
            p.tick()
            assert h.stats["positions"] == before+192
            p.tick()
            assert h.stats["positions"] == before+193
            assert h.stats["loads"] == 97 and h.stats["drops"] == 0
        finally:
            p.sock.close()


def test_terrain_sampling_tracks_frame_headroom(tmp_path):
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            step = h.step
            for i, hz in enumerate((60, 30, 30, 20, 60, 60), 1):
                h.step = lambda: step(1/hz)
                p.height = None
                p.sock.sendto(wire.probes(p.token, p.last.epoch,
                                          [(i, 40.7484, -73.9857, .002, .002)]), p.target)
                start = len(h.times)
                for _ in range(100):
                    p.tick()
                    if p.height:
                        break
                    # Leave time for both UDP queues between simulated frames.
                    time.sleep(.001)
                assert p.height and p.height[2] == i
                assert p.height[4:] == (b"\1"*225, *([15.] * 225))
                frames = len(h.times) - start
                # A share of the frame, whatever its rate. Half of it while uneven.
                assert 4 <= frames < 29
        finally:
            p.sock.close()


def _sample(peer, serial, cell):
    from autoortho.photogrammetry.geo import STEP, cell_width

    before = peer.host.stats["probes"]
    peer.height = None
    peer.sock.sendto(wire.probes(peer.token, peer.last.epoch, [
        (serial, cell.lat, cell.lon, STEP/2, cell_width(cell.row)/2)]), peer.target)
    peer.until(lambda: peer.height)
    assert peer.height[2:4] == (serial, peer.last.epoch)
    return peer.host.stats["probes"] - before, peer.height[4], peer.height[5:]


def test_adjacent_grids_share_only_the_identical_edge(tmp_path):
    from autoortho.photogrammetry.geo import Cell

    centre = Cell.at(40.7484, -73.9857)
    dem = tuple(17 + i/4 for i in range(225))
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            h.terrain(centre, dem)
            h.camera(flags=4)
            calls, flags, heights = _sample(p, 1, centre)
            # The height of the neighbouring sample makes a second call unnecessary.
            assert 225 <= calls < 240 and flags == b"\2"*225 and heights == dem
            h.terrain(centre, [15.]*225)
            h.camera()
            for serial, (dr, dc, dest, src, stride) in enumerate((
                    (1, 0, 210, 0, 1), (-1, 0, 0, 210, 1),
                    (0, 1, 0, 14, 15), (0, -1, 14, 0, 15)), 2):
                calls, flags, heights = _sample(p, serial, Cell(centre.row+dr, centre.col+dc))
                # One SDK call per unshared height, plus the periodic camera probe.
                assert 210 <= calls < 225
                expected = [15.]*225
                water = bytearray(b"\1"*225)
                for i in range(15):
                    expected[dest+stride*i] = dem[src+stride*i]
                    water[dest+stride*i] = 2
                assert flags == water and heights == tuple(expected)
            # Adjacent copies cannot propagate a stale edge back to the source.
            calls, flags, heights = _sample(p, 6, centre)
            assert 225 <= calls < 240 and flags == b"\1"*225 and heights == (15.,)*225
        finally:
            p.sock.close()


def test_probe_cache_rejects_misses_expired_samples_and_new_scenery(tmp_path):
    from autoortho.photogrammetry.geo import Cell

    a = Cell.at(40.7484, -73.9857)
    b = Cell(a.row, a.col+1)
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            h.camera(flags=8)
            assert _sample(p, 1, a)[1] == bytes(225)
            h.camera(flags=4)
            calls, flags, _ = _sample(p, 2, b)
            assert calls >= 225 and flags == b"\2"*225
            h.camera()
            old = p.last.epoch
            h.plugin.XPluginReceiveMessage(0, 104, None)
            p.until(lambda: p.last.epoch != old)
            calls, flags, _ = _sample(p, 3, a)
            assert calls >= 225 and flags == b"\1"*225
            p.wait(2.1)
            h.camera(flags=4)
            calls, flags, _ = _sample(p, 4, b)
            assert calls >= 225 and flags == b"\2"*225
        finally:
            p.sock.close()


@pytest.fixture(scope="module")
def capacity(tmp_path_factory):
    from tools.photogrammetry.build_plugin import STUB

    root = Path(__file__).resolve().parents[2]
    sdk = Path(os.environ.get("XPLANE_SDK", root/"build/xpsdk"))/"CHeaders/XPLM"
    cc = os.getenv("CC") or shutil.which("gcc") or shutil.which("cc")
    if not cc or not (sdk/"XPLMPlugin.h").is_file():
        pytest.skip("Set XPLANE_SDK and CC for the native catalog stress tests")
    src = root/"autoortho/photogrammetry/plugin"
    stub = Path(os.environ["AO_TEST_PHOTO_PLUGIN"]).resolve().parent/STUB
    exe = tmp_path_factory.mktemp("capacity")/("stress.exe" if os.name == "nt" else "stress")
    flags = (["-lws2_32"] if os.name == "nt" else
             ["-D_DARWIN_C_SOURCE", "-lm"] if sys.platform == "darwin" else
             ["-D_POSIX_C_SOURCE=200809L", "-pthread", "-lm"])
    system = "IBM" if os.name == "nt" else "APL" if sys.platform == "darwin" else "LIN"
    subprocess.run([cc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-D{system}=1",
                    *(f"-DXPLM{i}=1" for i in (200, 210, 300, 301, 303, 400)),
                    "-I", str(sdk), "-I", str(src), str(Path(__file__).with_name("plugin_capacity.c")),
                    str(src/"io.c"), str(stub), *flags, "-o", str(exe)], check=True)
    return exe, dict(os.environ, PATH=str(stub.parent)+os.pathsep+os.environ["PATH"],
                     DYLD_LIBRARY_PATH=str(stub.parent), LD_LIBRARY_PATH=str(stub.parent))


@pytest.mark.parametrize("case", ["partial", "full", "all", "warm", "random", "refusals", "churn", "mixed"])
def test_catalog_transitions(capacity, case):
    exe, env = capacity
    subprocess.run([exe, case], env=env, check=True, timeout=90)


def test_state_limit_matches_both_ends(capacity, tmp_path):
    import zlib

    exe, env = capacity
    limit = int(subprocess.check_output([exe, "bounds"], env=env, timeout=10))
    assert limit == wire.MAX_REFERENCES
    path, token = tmp_path/"state.bin", bytes(16)
    for count in (limit, limit+1):
        body = b"".join(wire.STATE.pack(i, i.to_bytes(16, "big"), wire.ACTIVE if i <= wire.MAX_ROWS
                                        else wire.PENDING) for i in range(1, count+1))
        path.write_bytes(wire.HEADER.pack(b"APS1", token, 1, 1, 1, count, zlib.crc32(body))+body)
        if count == limit:
            assert len(wire.State.read(path, token).pinned) == count
        else:
            with pytest.raises(ValueError):
                wire.State.read(path, token)
