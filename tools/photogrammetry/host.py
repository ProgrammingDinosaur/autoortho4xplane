"""Run the actual .xpl in a small in-process SDK fixture. Never starts X-Plane."""
import ctypes as ct
import os
from pathlib import Path
import time


class Host:
    def __init__(self, root, plugin=None):
        self.root = Path(root)
        self.base = self.root / "Output" / "AutoOrthoPhoto"
        self.base.mkdir(parents=True, exist_ok=True)
        plugin = Path(plugin or os.environ["AO_TEST_PHOTO_PLUGIN"]).resolve()
        self.stub = f = ct.CDLL(str(plugin.parent / "fake" / "XPLM_64.dll"))
        self.plugin = p = ct.CDLL(str(plugin))
        f.fake_view.argtypes = [ct.c_double, ct.c_double, ct.c_float, ct.c_float, ct.c_float, ct.c_int]
        f.fake_step.argtypes = [ct.c_float]
        f.fake_path.restype = ct.c_char_p
        f.fake_init((self.root.as_posix() + "/").encode("utf-8"))
        self.camera()
        args = [ct.create_string_buffer(256) for _ in range(3)]
        assert p.XPluginStart(*args) and p.XPluginEnable()
        assert b"photogrammetry" in args[1].value
        p.XPluginReceiveMessage(0, 104, None)
        self.times = []

    def camera(self, lat=40.7484, lon=-73.9857, agl=350, heading=30, speed=0, flags=0):
        self.stub.fake_view(lat, lon, agl, heading, speed, flags)

    @property
    def stats(self):
        names = ("loads", "objects", "instances", "positions", "peak", "errors",
                 "pending", "credits", "probes", "drops")
        return {name: self.stub.fake_read(i) for i, name in enumerate(names)}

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
        assert not self.stub.fake_read(5), self.stats

    def close(self):
        if self.stats["pending"]:
            self.finish()
        self.plugin.XPluginStop()
        stats = self.stats
        assert stats["instances"] == stats["objects"] == stats["errors"] == 0, stats

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
