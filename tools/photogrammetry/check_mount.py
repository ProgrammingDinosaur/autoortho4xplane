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


def seed_texture(scratch, src):
    """One fully local satellite tile pyramid to exercise the native path."""
    from PIL import Image
    cache = scratch / "cache"
    cache.mkdir()
    pix = Image.effect_noise((256, 256), 28).convert("RGB")
    jpeg = io.BytesIO()
    pix.save(jpeg, format="JPEG", quality=87)
    x = int((-73.9857+180)/360*65536) & ~15
    y = int((1-math.asinh(math.tan(math.radians(40.7484)))/math.pi)*32768) & ~15
    for zoom in range(12, 17):
        stride = 1 << (16-zoom)
        for c in range(x//stride, (x+16)//stride):
            for r in range(y//stride, (y+16)//stride):
                (cache / f"{c}_{r}_{zoom}_GO2.jpg").write_bytes(jpeg.getvalue())
    (src / "textures").mkdir()
    terrain = src / "terrain"
    terrain.mkdir()
    (terrain / f"{y}_{x}_GO216.ter").write_text(
        f"A\n800\nTERRAIN\nBASE_TEX_NOWRAP ../textures/{y}_{x}_GO216.dds\n")
    return f"textures/{y}_{x}_GO216.dds"


def check(app, plugin, enabled=True, warm=True, imagery=False, parked=False):
    if sys.platform != "win32":
        raise RuntimeError("Windows with WinFsp is required")
    scratch = Path(tempfile.mkdtemp(prefix="ao-photo-mount-"))
    print(f"Test profile {scratch}", flush=True)
    os.environ.update(USERPROFILE=str(scratch), HOME=str(scratch), AO_PHOTO_PLUGIN=str(plugin))
    # Keep even incidental imports away from the user's aoconfig.
    from tools.bench.fake_xplane import FakeXPlane
    root = scratch / "Simulator"
    airport(root)
    install.change(root)
    assert install.status(root) == "ready"
    mnt = root / "Custom Scenery" / "z_ao_photo_test"
    src = scratch / "ortho"
    src.mkdir()
    mnt.mkdir()
    (src / "check.txt").write_text("mounted")
    texture = seed_texture(scratch, src) if imagery else None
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
[photogrammetry]
enabled = {enabled}
show_models = True
quality = medium
"""
    (scratch / ".autoortho").write_text(config, encoding="utf-8")
    (scratch / "trace").mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AO_", "PYTHON"))}
    env.update(AO_PHOTO_TEST_SOURCE="fixture", AO_PHOTO_TEST_CELLS="2")
    if enabled:
        env["AO_PHOTOGRAMMETRY_TRACE"] = str(scratch / "trace")
    if not warm:
        env["AO_START_WARM"] = "0"
    position = dict(lat=40.7484, lon=-73.9857, agl_m=2 if parked else 350,
                    hdg=30, gs=0 if parked else 52)
    fake = FakeXPlane(udp, lambda: position, rate_hz=2).start()
    process = None
    try:
        with Host(root, plugin) as host:
            host.camera(speed=position["gs"], agl=position["agl_m"])
            cmd = [str(app)]
            base = app.parent
            if app.name.lower() == "python.exe":
                cmd.extend(("-m", "autoortho"))
                base = Path(__file__).resolve().parents[2]
                env["AO_PHOTO_PLUGIN"] = str(plugin)
                env["PYTHONPATH"] = os.environ.get("PYTHONPATH", str(base))
            process = subprocess.Popen([*cmd, str(src), str(mnt), "--headless"], env=env,
                                       cwd=base, creationflags=subprocess.CREATE_NO_WINDOW)
            start = time.monotonic()
            last = 0
            ready = False
            try:
                while time.monotonic()-start < (32 if enabled else 12):
                    if process.poll() is not None:
                        raise RuntimeError(f"AO exited early ({process.returncode})")
                    now = time.monotonic()
                    if now-last > 2:
                        last = now
                        try:
                            ready = (mnt/"check.txt").read_text() == "mounted"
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
                    if host.stats["pending"]:
                        assert (root/host.path).is_file()
                        host.finish()
                    if ready and (not enabled and now-start > 8 or host.stats["instances"] >= 2):
                        break
                    time.sleep(.015)
                print("Host", host.stats, flush=True)
                assert ready
                if enabled:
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
    finally:
        fake.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("plugin", type=Path)
    parser.add_argument("--off", action="store_true")
    parser.add_argument("--no-warm", action="store_true")
    parser.add_argument("--imagery", action="store_true")
    parser.add_argument("--parked", action="store_true")
    args = parser.parse_args()
    check(args.app.resolve(), args.plugin.resolve(), not args.off, not args.no_warm,
          args.imagery, args.parked)
