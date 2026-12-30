"""Build and host the working tree plugin privately. Nothing goes in Resources/plugins."""
import ctypes as ct
from hashlib import sha256
import os
from pathlib import Path
import shutil
import sys

from tools.photogrammetry.build_plugin import ROOT, SOURCE, STUB, SUFFIX, build
from tools.photogrammetry.host import Host
from autoortho.photogrammetry.geo import STEP, cell_width


HERE = Path(__file__).resolve().parent
LAB = ROOT / "build" / "photo-sim"


def digest(paths):
    value = sha256()
    for path in sorted(paths):
        value.update(path.name.encode() + b"\0")
        value.update(sha256(path.read_bytes()).digest())
    return value.hexdigest()


def checkout():
    code = list(SOURCE.parent.glob("*.py")) + list(SOURCE.glob("*.[ch]"))
    code.extend((SOURCE.parent/"mesh.c", SOURCE.parent/"night.c", SOURCE.parent/"cache_obj8.c", *SOURCE.parent.glob("night*.h"), SOURCE.parent/"night-brightness-v1.bin",
                 SOURCE.parent/"night-landmarks-v1.bin"))
    tools = [HERE.parent/name for name in ("host.py", "build_plugin.py", "fake_xplm.c", "fake_flight.h",
                                           "check_host.py", "packet_fixture.py", "loopback.py")]
    tools.extend(HERE.parent.glob("*night*.py"))
    return {"photogrammetry": digest(code), "lab": digest(tools + list(HERE.glob("*.py")) + [HERE/"reference.h"])}


def compile_host(sdk=None, compiler=None, *, reference=False):
    sdk = Path(sdk or os.environ.get("XPLANE_SDK") or LAB / "sdk").resolve()
    if not (sdk / "CHeaders/XPLM/XPLMPlugin.h").is_file():
        raise FileNotFoundError("Supply the X-Plane SDK root via --sdk or XPLANE_SDK")
    compiler = compiler or os.environ.get("CC")
    gcc = shutil.which(compiler or "gcc")
    if not gcc:
        raise FileNotFoundError("Install a native C compiler or specify --gcc")
    sources = [*SOURCE.glob("*.[ch]"), SOURCE.parent/"mesh.c", SOURCE.parent/"night.c", SOURCE.parent/"cache_obj8.c",
               *SOURCE.parent.glob("night*.h"),
               HERE.parent / "fake_xplm.c", HERE.parent / "fake_flight.h",
               HERE.parent / "build_plugin.py", *sdk.glob("CHeaders/XPLM/*.h"),
               Path(gcc)]
    if sys.platform == "win32":
        sources.append(sdk / "Libraries/Win/XPLM_64.lib")
    if reference:
        sources.append(HERE/"reference.h")
    folder = LAB / "native" / digest(sources)[:20]
    plugin = folder / "AutoOrthoPhoto.xpl"
    seal = folder / "build.sha256"
    artifacts = [plugin, folder/STUB, folder/("aophotonight"+SUFFIX), folder/("aophotomesh"+SUFFIX)]
    if not (all(p.is_file() for p in artifacts) and seal.is_file()
            and seal.read_text() == digest(artifacts)):
        old = os.environ["PATH"]
        try:
            os.environ["PATH"] = str(Path(gcc).parent) + os.pathsep + old
            build(sdk, folder, gcc, fake=True, reference=reference)
        finally:
            os.environ["PATH"] = old
        seal.write_text(digest(artifacts))
    return plugin


class Pose(ct.Structure):
    _fields_ = [("id", ct.c_int)] + [(s, ct.c_float) for s in "x y z heading pitch roll".split()]


class FlightHost(Host):
    def __init__(self, root, plugin, origin, ground, patches, probe_us=0.):
        if len(root.as_posix().encode("utf-8")) > 380:
            raise ValueError("Use a shorter scratch directory")
        super().__init__(root, plugin, auto_shift=True)
        f = self.stub
        double = ct.c_double
        f.fake_obj8.argtypes = [ct.c_void_p, ct.c_longlong, ct.c_int, ct.c_int, ct.c_void_p, ct.c_void_p]
        f.fake_pixels22.argtypes = [ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_int]
        f.fake_frame.argtypes = [ct.POINTER(double)]
        f.fake_origin.argtypes = [double, double]
        f.fake_ground.argtypes = [double]
        f.fake_patch.argtypes = [double]*4 + [ct.POINTER(ct.c_float), ct.POINTER(ct.c_ubyte)]
        f.fake_poses.argtypes = [ct.POINTER(Pose), ct.c_int]
        f.XPLMWorldToLocal.argtypes = [double]*3 + [ct.POINTER(double)]*3
        f.XPLMLocalToWorld.argtypes = f.XPLMWorldToLocal.argtypes
        f.fake_origin(*origin)
        f.fake_ground(ground)
        f.fake_probe_cost.argtypes = [double]
        f.fake_probe_cost(probe_us)
        for cell, terrain in patches.items():
            wet = [(terrain.water >> i) & 1 for i in range(225)]
            if not f.fake_patch(cell.lat, cell.lon, STEP, cell_width(cell.row),
                                (ct.c_float*225)(*terrain.heights), (ct.c_ubyte*225)(*wet)):
                raise ValueError("Too many terrain patches")
        self._poses = (Pose*3501)()
        self._version = None
        self._active = {}

    def frame(self, frame, size, dt):
        self.stub.fake_frame((ct.c_double*24)(
            frame.lat, frame.lon, frame.alt, frame.agl, frame.speed, frame.track,
            frame.cam_lat, frame.cam_lon, frame.cam_alt, frame.heading, frame.pitch, frame.roll,
            frame.zoom, frame.fov, *size, frame.clock, frame.flags, frame.bank, frame.climb,
            frame.sx, frame.sy, frame.dx, frame.dy))
        self.step(dt)

    def active(self, stats):
        version = stats["positions"], stats["drops"]
        if self._version != version:
            n = self.stub.fake_poses(self._poses, len(self._poses))
            # A successor waits below the terrain until its texture had time to load.
            if n + self.stub.fake_hidden() != stats["instances"]:
                raise RuntimeError("SDK instance inventory inconsistent")
            self._active = {p.id: (p.x, p.y, p.z, p.heading, p.pitch, p.roll) for p in self._poses[:n]}
            self._version = version
        return self._active

    def pixel_counts(self, rgba, capacity):
        import numpy as np
        bins = np.zeros((capacity, 11), dtype="u8")
        h, w, _ = rgba.shape
        data = rgba[::-1]  # Readback is a top-down view over bottom-up GL rows.
        if (not data.flags.c_contiguous or data.nbytes != h*w*4 or
                not self.stub.fake_pixels22(data.ctypes.data, h*w, bins.ctypes.data, capacity)):
            raise ValueError("Invalid diagnostic buffer or instance id")
        return bins

    def local(self, lat, lon, alt):
        x, y, z = (ct.c_double() for _ in range(3))
        self.stub.XPLMWorldToLocal(lat, lon, alt, ct.byref(x), ct.byref(y), ct.byref(z))
        return x.value, y.value, z.value
