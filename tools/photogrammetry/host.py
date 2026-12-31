"""Run the actual .xpl in a small in-process SDK fixture. Never starts X-Plane."""
import ctypes as ct
import os
from pathlib import Path
import time

from tools.photogrammetry.build_plugin import STUB


class Host:
    def __init__(self, root, plugin=None, *, auto_shift=False, menu=False, scenery_loading=0):
        self.root = Path(root)
        self.base = self.root / "Output" / "AutoOrthoPhoto"
        self.base.mkdir(parents=True, exist_ok=True)
        plugin = Path(plugin or os.environ["AO_TEST_PHOTO_PLUGIN"]).resolve()
        # X-Plane supplies the SDK symbols to the plugin at load time.
        self.stub = f = ct.CDLL(str(plugin.parent / STUB), mode=ct.RTLD_GLOBAL)
        self.plugin = p = ct.CDLL(str(plugin))
        f.fake_view.argtypes = [ct.c_double, ct.c_double, ct.c_float, ct.c_float, ct.c_float, ct.c_int]
        f.fake_step.argtypes = [ct.c_float]
        f.fake_path.restype = ct.c_char_p
        f.fake_init((self.root.as_posix() + "/").encode("utf-8"))
        f.fake_scenery_state(scenery_loading)
        if auto_shift:
            f.fake_supports_shift(1)
        self.camera()
        args = [ct.create_string_buffer(256) for _ in range(3)]
        if not p.XPluginStart(*args):
            raise RuntimeError("XPluginStart failed")
        if b"photogrammetry" not in args[1].value or not p.XPluginEnable():
            p.XPluginStop()
            raise RuntimeError("Could not enable the photogrammetry plugin")
        if not menu:
            p.XPluginReceiveMessage(0, 104, None)
        self.times = []

    def camera(self, lat=40.7484, lon=-73.9857, agl=350, heading=30, speed=0, flags=0):
        self.stub.fake_view(lat, lon, agl, heading, speed, flags)

    @property
    def stats(self):
        names = ("loads", "objects", "instances", "positions", "peak", "errors",
                 "pending", "credits", "probes", "drops")
        stats = {name: self.stub.fake_read(i) for i, name in enumerate(names)}
        # Without the successors that still load their texture out of sight.
        stats["shown"] = stats["instances"] - self.stub.fake_hidden()
        return stats

    @property
    def path(self):
        return self.stub.fake_path().decode()

    def finish(self, result=1):
        self.stub.fake_finish(result)

    def terrain(self, cell, samples):
        from autoortho.photogrammetry.geo import STEP, cell_width
        self.stub.fake_dem.argtypes = [ct.c_double]*4+[ct.POINTER(ct.c_float)]
        assert len(samples) == 225
        self.stub.fake_dem(cell.lat, cell.lon, STEP, cell_width(cell.row),
                           (ct.c_float*225)(*samples))

    def step(self, dt=1/60):
        start = time.perf_counter()
        self.stub.fake_step(dt)
        self.times.append((time.perf_counter() - start) * 1000)
        if self.stub.fake_read(5):
            raise RuntimeError(f"SDK contract failed: {self.stats}")

    def close(self):
        while self.stats["pending"]:
            self.finish()
        self.plugin.XPluginStop()
        stats = self.stats
        if any(stats[k] for k in ("instances", "objects", "errors")):
            raise RuntimeError(f"SDK leak on shutdown: {stats}")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
