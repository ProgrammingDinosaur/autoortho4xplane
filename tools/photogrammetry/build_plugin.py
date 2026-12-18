"""Build the Windows XPLM plugin and optionally its private test host."""
import argparse
from pathlib import Path
import subprocess
import shutil


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "autoortho" / "photogrammetry" / "plugin"


def build(sdk, output, gcc, fake):
    if not (sdk / "CHeaders/XPLM/XPLMPlugin.h").is_file():
        raise FileNotFoundError("Pass --sdk pointing at the X-Plane SDK root (with CHeaders).")
    output.mkdir(parents=True, exist_ok=True)
    flags = [
        gcc, "-std=c11", "-O2", "-shared", "-static", "-Wall", "-Wextra", "-Werror",
        "-DIBM=1", "-DLIN=0", "-DAPL=0", "-DXPLM200=1", "-DXPLM210=1", "-DXPLM300=1",
        "-DXPLM301=1", "-DXPLM303=1", "-DXPLM400=1", "-I" + str(sdk / "CHeaders/XPLM"),
        "-Wl,--no-insert-timestamp",
    ]
    plugin = output / "AutoOrthoPhoto.xpl"
    subprocess.run([*flags, SOURCE / "plugin.c", SOURCE / "io.c",
                    sdk / "Libraries/Win/XPLM_64.lib", "-lws2_32", "-o", plugin], check=True)
    if fake:
        folder = output / "fake"
        folder.mkdir(exist_ok=True)
        subprocess.run([*flags, "-Wno-unused-parameter", Path(__file__).with_name("fake_xplm.c"),
                        "-o", folder / "XPLM_64.dll"], check=True)
    print(plugin)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--gcc", default=shutil.which("gcc") or "gcc")
    parser.add_argument("--output", type=Path, default=ROOT / "build" / "photogrammetry")
    parser.add_argument("--fake", action="store_true", help="Also build the private test DLL.")
    build(**vars(parser.parse_args()))
