"""Isolated packaged app + real WinFsp + SDK fixture. Never mounts user scenery."""
import argparse
import hashlib
import io
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

from tools.photogrammetry.check_host import airport
from tools.photogrammetry.host import Host
from autoortho.photogrammetry import install


def free_port(proto):
    with socket.socket(socket.AF_INET, proto) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _sample_jpeg():
    """Generate the same satellite input for adjacent checks in one process."""
    import numpy as np
    from PIL import Image
    # Image.effect_noise advances a process-wide sequence on every call.
    values = np.random.default_rng(81).normal(128, 28, size=(256, 256))
    pix = Image.fromarray(values.clip(0, 255).astype(np.uint8)).convert("RGB")
    jpeg = io.BytesIO()
    pix.save(jpeg, format="JPEG", quality=87)
    return jpeg.getvalue()


def seed_texture(scratch, src):
    """One fully local satellite tile pyramid to exercise the native path."""
    cache = scratch / "cache"
    cache.mkdir()
    jpeg = _sample_jpeg()
    x = int((-73.9857+180)/360*65536) & ~15
    y = int((1-math.asinh(math.tan(math.radians(40.7484)))/math.pi)*32768) & ~15
    for zoom in range(12, 17):
        stride = 1 << (16-zoom)
        for c in range(x//stride, (x+16)//stride):
            for r in range(y//stride, (y+16)//stride):
                (cache / f"{c}_{r}_{zoom}_GO2.jpg").write_bytes(jpeg)
    (src / "textures").mkdir()
    terrain = src / "terrain"
    terrain.mkdir()
    (terrain / f"{y}_{x}_GO216.ter").write_text(
        f"A\n800\nTERRAIN\nBASE_TEX_NOWRAP ../textures/{y}_{x}_GO216.dds\n")
    return f"textures/{y}_{x}_GO216.dds"


def local_mount_main():
    """Replace the unrelated geolocation/provider probe for source tests."""
    from autoortho import autoortho as app
    root = Path(os.environ["USERPROFILE"])
    assert (root / "photo-fixture").is_file()
    assert Path(app.aoconfig.CFG.paths.xplane_path) == root / "Simulator"
    app.diagnose = lambda cfg: all(Path(m["mount"]).is_relative_to(root) for m in cfg.scenery_mounts)
    app.main()


def whole_dds(path):
    """Read every BC1 mip through WinFsp and reject truncated or malformed streams."""
    with path.open("rb", buffering=0) as f:
        header = f.read(128)
        assert header[:4] == b"DDS " and header[84:88] == b"DXT1"
        size = int.from_bytes(header[12:16], "little")
        assert size == int.from_bytes(header[16:20], "little") == 4096
        levels = int.from_bytes(header[28:32], "little")
        assert levels == size.bit_length()
        digest = hashlib.sha256(header)
        total = len(header)
        for _ in range(levels):
            remaining = ((size + 3) // 4)**2 * 8
            while remaining:
                data = f.read(min(65536, remaining))
                assert data, f"Truncated imagery after {total} bytes"
                digest.update(data)
                total += len(data)
                remaining -= len(data)
            size //= 2
        assert not f.read(1)
    return total, digest.hexdigest()


def check(app, plugin, enabled=True, warm=True, imagery=False, parked=False, live_database=None,
          layout="single", complete=False):
    if sys.platform != "win32":
        raise RuntimeError("Windows with WinFsp is required")
    scratch = Path(tempfile.mkdtemp(prefix="ao-photo-mount-"))
    print(f"Test profile {scratch}", flush=True)
    os.environ.update(USERPROFILE=str(scratch), HOME=str(scratch), AO_PHOTO_PLUGIN=str(plugin))
    # Keep even incidental imports away from the user's aoconfig.
    from tools.bench.fake_xplane import FakeXPlane
    root = scratch / "Simulator"
    if live_database and not enabled:
        raise ValueError("Live source requires an enabled worker")
    airport(root, live_database)
    install.change(root)
    assert install.status(root) == "ready"
    mnt = root / "Custom Scenery" / "z_ao_photo_test"
    if layout != "single":
        if app.name.lower() != "python.exe" or live_database:
            raise ValueError("The two-mount test uses the source application and local fixtures")
        (scratch / "photo-fixture").touch()
        src = root / "Custom Scenery/z_autoortho/scenery" / mnt.name
        other = src.with_name("z_ao_photo_dormant")
        other.mkdir(parents=True)
        (other / "check.txt").write_text("dormant")
        (other / "textures").mkdir()
        (other / "terrain").mkdir()
        extra = mnt.with_name(other.name)
        extra.mkdir()
    else:
        src = scratch / "ortho"
        extra = None
    src.mkdir(parents=True)
    mnt.mkdir()
    (src / "check.txt").write_text("mounted")
    texture = seed_texture(scratch, src) if imagery or complete else None
    revisit = texture if complete else None
    udp = free_port(socket.SOCK_DGRAM)
    config = f"""[general]
config_revision = 3
showconfig = False
update_check = False
[paths]
xplane_path = {root.as_posix()}
scenery_path = {(root / 'Custom Scenery').as_posix()}
cache_dir = {(scratch / 'cache').as_posix()}
[autoortho]
maptype_override = GO2
max_zoom = 16
http2_enabled = True
provider_broker_processes = 1
persistent_dds_cache_mb = 512
[cache]
chunk_store = False
[flightdata]
xplane_udp_port = {udp}
webui_port = {free_port(socket.SOCK_STREAM)}
[windows]
prefer_winfsp = True
[fuse]
shared_worker = {layout != "separate"}
[photogrammetry]
enabled = {enabled}
show_models = True
quality = medium
"""
    (scratch / ".autoortho").write_text(config, encoding="utf-8")
    (scratch / "trace").mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AO_", "PYTHON"))}
    env.update(AO_PHOTO_TEST_SOURCE="live" if live_database else "fixture",
               AO_PHOTO_TEST_CELLS="1" if live_database else "2")
    if enabled and (extra or not complete):
        env["AO_PHOTOGRAMMETRY_TRACE"] = str(scratch / "trace")
    if not warm:
        env["AO_START_WARM"] = "0"
    position = dict(lat=40.7484, lon=-73.9857, agl_m=2 if parked else 350,
                    hdg=30, gs=0 if parked else 52)
    fake = FakeXPlane(udp, lambda: position, rate_hz=2).start()
    process = None
    shown = []
    high = 0
    try:
        with Host(root, plugin) as host:
            host.camera(speed=position["gs"], agl=position["agl_m"])
            if live_database:
                from autoortho.photogrammetry.geo import Cell
                from .dem import probe_heights
                center = Cell.at(position["lat"], position["lon"])
                host.terrain(center, probe_heights(live_database, center))
            cmd = [str(app)]
            base = app.parent
            arguments = [str(src), str(mnt)]
            if app.name.lower() == "python.exe":
                if extra:
                    arguments = []
                    cmd.extend(("-c", "from tools.photogrammetry.check_mount import local_mount_main; local_mount_main()"))
                else:
                    cmd.extend(("-m", "autoortho"))
                base = Path(__file__).resolve().parents[2]
                env["AO_PHOTO_PLUGIN"] = str(plugin)
                env["PYTHONPATH"] = os.environ.get("PYTHONPATH", str(base))
            process = subprocess.Popen([*cmd, *arguments, "--headless"], env=env,
                                       cwd=base, creationflags=subprocess.CREATE_NO_WINDOW)
            start = time.monotonic()
            last = 0
            ready = False
            try:
                timeout = 75 if live_database else 32 if enabled else 12
                while time.monotonic()-start < timeout:
                    if process.poll() is not None:
                        raise RuntimeError(f"AO exited early ({process.returncode})")
                    now = time.monotonic()
                    if now-last > 2:
                        last = now
                        try:
                            ready = (mnt/"check.txt").read_text() == "mounted"
                            if extra:
                                ready = ready and (extra/"check.txt").read_text() == "dormant"
                        except OSError:
                            ready = False
                        print(round(now-start, 2), "ready", ready, "subscribers", len(fake._subscribers),
                              "objects", host.stats["instances"], flush=True)
                        if texture and ready:
                            with (mnt / texture).open("rb", buffering=0) as f:
                                data = f.read(128 + 65536)
                            assert data.startswith(b"DDS ") and len(data) == 65664
                            print("Native DDS", hashlib.sha256(data).hexdigest(), flush=True)
                            texture = None
                    host.step()
                    if ready and revisit and (host.stats["instances"] if enabled else now-start > 6):
                        print("Whole mounted DDS (instances, bytes, SHA-256)", host.stats["instances"],
                              *whole_dds(mnt / revisit), flush=True)
                        revisit = None
                    if host.stats["pending"]:
                        mesh = root / host.path
                        dds = mesh.with_name("texture.dds")
                        with dds.open("rb") as handle:
                            header = handle.read(128)
                        assert header[:4] == b"DDS " and header[84:88] == b"DXT1"
                        side = int.from_bytes(header[12:16], "little")
                        assert side in (512, 1024, 2048)
                        shown.append((round(now-start, 3), side, mesh.stat().st_size, dds.stat().st_size))
                        print("Offered (s, pixels, OBJ, DDS)", shown[-1], flush=True)
                        host.finish()
                    if live_database:
                        if (len(shown) >= 2 and shown[-1][1] > 512
                                and host.stats["instances"] == 1 and host.stats["drops"] == 1):
                            high = high or now
                            if now-high > 6:
                                break
                        time.sleep(.015)
                        continue
                    if ready and (not enabled and now-start > 8 or host.stats["instances"] >= 2):
                        break
                    time.sleep(.015)
                print("Host", host.stats, flush=True)
                assert ready and texture is None and revisit is None
                if live_database:
                    assert high and host.stats["credits"] == 0 and host.stats["errors"] == 0
                    assert len(shown) == 2 and shown[0][1] == 512
                elif enabled:
                    assert host.stats["instances"] == 2
                else:
                    assert not host.stats["loads"] and not (host.base / "endpoint.bin").exists()
            finally:
                if process.poll() is None:
                    try:
                        os.stat(mnt / ".poison")
                    except OSError:
                        pass
                    deadline = time.monotonic()+12
                    while process.poll() is None and time.monotonic() < deadline:
                        host.step()
                        if host.stats["pending"]:
                            host.finish()
                        time.sleep(.015)
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                print("Exit", process.returncode, "remaining instances", host.stats["instances"])
                assert process.returncode == 0 and host.stats["instances"] == 0
                if enabled:
                    assert not list((host.base/"tiles").iterdir())
                    if extra:
                        traces = list((scratch / "trace").glob("*.jsonl"))
                        print("Mount process traces", len(traces))
                        assert len(traces) == (1 if layout == "shared" else 2)
    finally:
        fake.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("plugin", type=Path)
    parser.add_argument("--off", action="store_true")
    parser.add_argument("--no-warm", action="store_true")
    parser.add_argument("--imagery", action="store_true")
    parser.add_argument("--whole-dds", action="store_true",
                        help="Reopen the complete satellite texture with active scenery or in the off control")
    parser.add_argument("--parked", action="store_true")
    parser.add_argument("--layout", choices=("single", "shared", "separate"), default="single")
    parser.add_argument("--live-database", type=Path, metavar="XPLANE_ROOT",
                        help="Use a single live Google cell with read-only default New York terrain")
    args = parser.parse_args()
    check(args.app.resolve(), args.plugin.resolve(), not args.off, not args.no_warm,
          args.imagery, args.parked, args.live_database, args.layout, args.whole_dds)
