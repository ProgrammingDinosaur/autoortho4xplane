"""Build the native XPLM plugin, worker libraries and optional private SDK host."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "autoortho" / "photogrammetry" / "plugin"
PLATFORMS = {"win32": ("win_x64", ".dll"), "linux": ("lin_x64", ".so"), "darwin": ("mac_x64", ".dylib")}
SUFFIX = PLATFORMS[sys.platform][1]
STUB = Path("fake") / ("XPLM_64" + SUFFIX)


def target(gcc):
    # The Windows diagnostics workflow also runs MinGW on Ubuntu.
    return "win32" if "mingw" in Path(gcc).name.lower() else sys.platform


def flags(gcc, *, plugin=False):
    system = target(gcc)
    common = [str(gcc), "-std=c11", "-Wall", "-Wextra", "-Werror"]
    if system == "win32":
        return [*common, "-shared", "-static", "-Wl,--no-insert-timestamp"]
    # Keep ARM from fusing operations that are rounded separately on x86.
    common.extend(["-fPIC", "-ffp-contract=off"])
    if plugin:
        common.append("-fvisibility=hidden")
    if system == "darwin":
        return [*common, "-arch", "arm64", "-arch", "x86_64", "-mmacosx-version-min=11.0",
                "-D_DARWIN_C_SOURCE", *(["-bundle", "-undefined", "dynamic_lookup"] if plugin else ["-dynamiclib"])]
    return [*common, "-shared", "-pthread", "-D_POSIX_C_SOURCE=200809L"]


def build_lighting(output, gcc="gcc", *, study=False):
    """The converter uses these helpers in the worker, never in X-Plane."""
    output.mkdir(parents=True, exist_ok=True)
    suffix = PLATFORMS[target(gcc)][1]
    for sources, library in ((("night.c", "cache_obj8.c"), "aophotonight"), (("mesh.c",), "aophotomesh")):
        subprocess.run([*flags(gcc), "-O3", "-fno-math-errno", *(["-DAO_NIGHT_STUDY=1"] if study else []),
                        *(SOURCE.parent/source for source in sources), "-lm", "-o", library + suffix],
                       cwd=output, check=True)


def build(sdk, output, gcc, fake, reference=False):
    if not (sdk / "CHeaders/XPLM/XPLMPlugin.h").is_file():
        raise FileNotFoundError("Pass --sdk pointing at the X-Plane SDK root (with CHeaders).")
    sdk = sdk.resolve()
    compiler = shutil.which(str(gcc))
    if not compiler:
        raise FileNotFoundError(f"Compiler not found: {gcc}")
    compiler = Path(compiler).absolute()
    system = target(compiler)
    platform, suffix = PLATFORMS[system]
    output.mkdir(parents=True, exist_ok=True)
    sdk_flags = [
        "-O2", f"-DIBM={int(system == 'win32')}", f"-DLIN={int(system == 'linux')}",
        f"-DAPL={int(system == 'darwin')}", "-DXPLM200=1", "-DXPLM210=1", "-DXPLM300=1",
        "-DXPLM301=1", "-DXPLM303=1", "-DXPLM400=1", "-I" + str(sdk / "CHeaders/XPLM"),
    ]
    if reference:
        sdk_flags.extend(["-DAO_LAB_REFERENCE=1", "-I" + str(Path(__file__).resolve().parent/"simulator")])
    # On Linux and macOS X-Plane supplies XPLM symbols at load time.
    libs = [sdk / "Libraries/Win/XPLM_64.lib", "-lws2_32"] if system == "win32" else ["-lm"]
    # MinGW derives its preferred image base from the linker output name.
    # A varying directory otherwise triggers needless checksum-based updates.
    plugin = output / "AutoOrthoPhoto.xpl"
    subprocess.run([*flags(compiler, plugin=True), *sdk_flags, SOURCE / "plugin.c", SOURCE / "io.c",
                    *libs, "-o", plugin.name], cwd=output, check=True)
    if fake:
        folder = output / "fake"
        folder.mkdir(exist_ok=True)
        subprocess.run([*flags(compiler), *sdk_flags, "-Wno-unused-parameter",
                        Path(__file__).resolve().with_name("fake_xplm.c"), "-lm", "-o", "XPLM_64" + suffix],
                       cwd=folder, check=True)
    build_lighting(output, compiler, study=fake)
    # Keep the flat bundle input and stage only the plugin in X-Plane's layout.
    (output / platform).mkdir(exist_ok=True)
    shutil.copyfile(plugin, output / platform / plugin.name)
    print(plugin)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--gcc", default=shutil.which("gcc") or "gcc")
    parser.add_argument("--output", type=Path, default=ROOT / "build" / "photogrammetry")
    parser.add_argument("--fake", action="store_true", help="Also build the private SDK test library.")
    parser.add_argument("--reference", action="store_true",
                        help="Developer calibration .xpl with the optional AO_PHOTO_REFERENCE_DIR recorder.")
    build(**vars(parser.parse_args()))
