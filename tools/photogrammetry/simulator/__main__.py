"""Run a Windows photogrammetry experiment from the working tree."""
import argparse
import csv
import json
import os
from pathlib import Path
import sys
import tempfile


def parse(argv=None):
    from .native import ROOT
    from .flight import HOTEL
    from autoortho.photogrammetry.options import MAX_MESH_MBPS, MOST_GRAPHICS_MB

    p = argparse.ArgumentParser(prog="python -m tools.photogrammetry.simulator", description=__doc__)
    p.add_argument("--mode", choices=("recorded", "fixture", "packets", "live"), default="recorded",
                   help="Flight exports, procedural boxes, loopback HTTP/2, or an explicit provider session")
    p.add_argument("--route", default="tour",
                   choices=("tour", "flyin", "inbound", "refocus", "hotel", "frontage", "district", "chase", "orbit", "turn", "zoom", "pause", "approach", "detail"))
    p.add_argument("--window", action="store_true", help="Interactive viewer. F1 for keys, Esc ends the run")
    p.add_argument("--logic-only", action="store_true", help="Run SDK, worker and OBJ8 parsing without graphics")
    p.add_argument("--seconds", type=float, help="Default 25 seconds offscreen, unlimited in windowed mode")
    p.add_argument("--fps", type=int)
    p.add_argument("--beat", type=float, default=0.,
                   help="Milliseconds per frame during most of a second out of ten, as X-Plane has them")
    p.add_argument("--size", nargs=2, type=int, metavar=("WIDTH", "HEIGHT"))
    p.add_argument("--cadence", choices=("fixed", "wall", "replay"),
                   help="Prescribed, measured or recorded callback delta. Transport and plugin timers use real time")
    p.add_argument("--centre", nargs=2, type=float, metavar=("LAT", "LON"))
    p.add_argument("--track", type=Path,
                   help="Prior frames.csv, views-*.csv, calibration .aoref or an aircraft position .trace")
    p.add_argument("--start", type=float, default=0., help="Timestamp in track seconds")
    p.add_argument("--pressure", type=Path, help="Recorded imagery-pressure directory")
    p.add_argument("--pressure-start", type=float)
    p.add_argument("--busy", action="store_true", help="Inject network, CPU and disk waits")
    p.add_argument("--video", action="store_true", help="Write a review MP4 with FFmpeg (adds readback cost)")
    p.add_argument("--hash-frames", action="store_true", help="Hash every resolved RGBA frame before the overlay")
    p.add_argument("--pixels", action="store_true", help="Record per-model pixel counts on every frame")
    p.add_argument("--repair-recorded", action="store_true",
                   help="Apply the checkout's surface repairs to private copies of saved models before replay")
    p.add_argument("--transitions", action="store_true",
                   help="After flight, render the old and new scenery at identical camera poses for each change")
    p.add_argument("--mesh-audit", action="store_true",
                   help="Measure geometry before and after airport cuts during conversion (adds CPU work)")
    p.add_argument("--baseline", action="store_true", help="Keep placement and uploads, omit photo draw calls")
    p.add_argument("--shots", nargs="*", type=float, help="Capture requested seconds. Empty list disables captures")
    p.add_argument("--style", choices=("day", "unlit", "levels", "density", "normals",
                                       "ambient", "dusk", "night"), default="day")
    p.add_argument("--night-study", choices=("off", "A", "B", "C", "D"),
                   help="Private material experiment on generated blocks only")
    p.add_argument("--night-reference", type=Path,
                   help="Trusted local directory of the preserved v5 DLL, A control only")
    p.add_argument("--samples", type=int, choices=(1, 2, 4, 8), default=2)
    p.add_argument("--aniso", type=int, choices=(1, 2, 4, 8, 16), default=16)
    p.add_argument("--warmup", type=float, default=2., help="Minimum elapsed time for continuous timing statistics")
    p.add_argument("--ready-start", action=argparse.BooleanOptionalAction, default=None,
                   help="Wait for the worker endpoint before advancing the flight and pressure clocks")
    p.add_argument("--loading", type=float, default=0.,
                   help="Seconds of X-Plane loading screen before the first camera, with the start position known")
    p.add_argument("--reference", action="store_true", help="Exercise the separate SDK reference recorder")
    p.add_argument("--lock-scene", action="store_true",
                   help="Also render the recorded SDK placements after the current-code replay")
    p.add_argument("--match-loads", action="store_true", help="Use .aoref same-asset callback spans and failures")
    p.add_argument("--load-ms", type=float, default=0., help="Optional minimum async load duration")
    p.add_argument("--probe-us", type=float, default=0., help="Time that one terrain probe takes")
    p.add_argument("--latency-ms", type=float, default=35., help="Loopback response delay")
    p.add_argument("--city-blocks", action="store_true",
                   help="Keep generated buildings fixed through all packet LODs")
    p.add_argument("--city-terrain", choices=("flat", "ridge", "coast"), default="flat",
                   help="Apply synthetic terrain and wet masks through SDK probes in packets mode")
    p.add_argument("--city-charts", action="store_true",
                   help="Use a distinct UV chart for each generated facade with production lighting")
    p.add_argument("--city-radius", type=int, choices=range(3, 19), default=3,
                   help="Half-width in cells of the loopback city (3 gives 7 by 7)")
    p.add_argument("--airport-layout", action="store_true",
                   help="Apply the selected X-Plane installation's airport protection to generated blocks")
    p.add_argument("--readiness", action="store_true",
                   help="After streaming, render all registered blocks or saved cells to measure late coverage")
    p.add_argument("--verify-coverage", action="store_true",
                   help="Compare fixed city silhouettes at every frame with the aircraft hidden")
    p.add_argument("--photo-cache", type=Path, metavar="DIRECTORY",
                   help="Keep generated packet models in DIRECTORY/photo-lab between fresh runs")
    p.add_argument("--deny-nodes", action="store_true",
                   help="Record and reject NodeData in a packet repeat while retaining metadata service")
    p.add_argument("--packet-kib", type=int, default=0, help="Minimum loopback mesh size in KiB, up to 512")
    p.add_argument("--refuse", type=int, default=0, help="Loopback request number to reject with HTTP 403")
    p.add_argument("--fail-load", type=int, default=0, help="Fail one numbered object request")
    p.add_argument("--leftovers", type=int, default=0,
                   help="Start with this many old models on disk, as after an earlier flight")
    p.add_argument("--miss", nargs=2, type=float, metavar=("START", "END"), help="Fail probes in this interval")
    p.add_argument("--floor", type=float, default=2240., help="Fallback ground in MSL metres")
    p.add_argument("--flat", action="store_true", help="Allow a live test without any recorded elevation grids")
    p.add_argument("--level", type=int, choices=(16, 18, 19, 20, 21, 22), default=20)
    p.add_argument("--near", type=int, default=3000)
    p.add_argument("--far", type=int, default=12000)
    p.add_argument("--cells", type=int, default=400)
    p.add_argument("--inventory", type=int, default=60, help="Maximum number of recorded cells staged locally")
    p.add_argument("--test-cells", type=int, default=0, help="Production test cap on first ranked cells")
    p.add_argument("--graphics", type=int, default=512, help="Mesh budget in MiB")
    p.add_argument("--mbps", type=int, default=32, help="Speed of the downloads, 0 without a limit")
    p.add_argument("--processor", help="Load of other programs in percent from given seconds on, as 0:40,15:85,30:55. "
                   "The worker's own share is measured and added. 'measured' takes the load of this PC")
    p.add_argument("--card", help="Graphics card in MiB and what everything else uses of it at given seconds, "
                   "as 8188=0:4000,60:7000. With --graphics 0 the share of 3D scenery follows it")
    p.add_argument("--threads", type=int, default=32, help="Of the processor assumed with --processor")
    p.add_argument("--require-active", action="store_true", help="Fail if the plugin never creates an instance")
    p.add_argument("--xplane", type=Path, default=ROOT.parent.parent)
    p.add_argument("--tiles", type=Path, help="Override the flight tiles folder")
    p.add_argument("--chunks", type=Path, help="Optional read-only satellite chunks directory")
    p.add_argument("--ortho-zoom", type=int, choices=range(13, 19),
                   help="Local ground zoom. Defaults to the prior view or a complete Z17, then Z16.")
    p.add_argument("--maptype", help="Optional existing local satellite provider code")
    p.add_argument("--sdk", type=Path)
    p.add_argument("--gcc")
    p.add_argument("--out", type=Path, help="New output directory (must not exist)")
    args = p.parse_args(argv)
    if args.photo_cache and (args.mode != "packets" or args.night_study or args.leftovers):
        p.error("--photo-cache requires --mode packets without --leftovers or --night-study")
    if args.deny_nodes and not args.photo_cache:
        p.error("--deny-nodes requires --photo-cache")
    if args.city_terrain != "flat" and args.mode != "packets":
        p.error("--city-terrain requires --mode packets")
    if args.city_charts and (not args.city_blocks or args.night_study):
        p.error("--city-charts needs generated --city-blocks without --night-study")
    if args.night_study and (args.mode != "packets" or not args.city_blocks or args.mesh_audit
                             or args.repair_recorded or args.leftovers):
        p.error("--night-study needs clean loopback --mode packets --city-blocks without a mesh audit")
    if args.night_reference and (args.night_study != "A" or
                                 not (args.night_reference/"aophotonight.dll").is_file()):
        p.error("--night-reference requires --night-study A and a local lighting helper")
    prior, first = {}, {}
    if args.track and args.track.suffix.lower() == ".csv":
        with args.track.open(encoding="utf-8-sig") as tape:
            first = next(csv.DictReader(tape), {})
        info = args.track.parent/"summary.json"
        if info.is_file() and args.track.name == "frames.csv":
            prior = json.loads(info.read_text(encoding="utf-8"))
    if args.track and args.track.suffix.lower() == ".aoref":
        from .reference import first as first_sample
        first = first_sample(args.track)._asdict()
        # A moving camera can start far from the inventory centre. Retain
        # the original ground grid for recordings produced by this host.
        info = args.track.parent/"summary.json"
        if info.is_file():
            run = json.loads(info.read_text(encoding="utf-8"))
            if (run.get("reference_build") and run.get("recorded_reference")
                    and run.get("reference_file", args.track.name) == args.track.name):
                for name in ("centre", "ortho", "fps"):
                    if name in run:
                        prior[name] = run[name]
        prior.setdefault("centre", (first["cam_lat"], first["cam_lon"]))
    elif args.match_loads:
        p.error("--match-loads needs a calibration .aoref track")
    if args.cadence is None:
        args.cadence = "wall" if args.window else "replay" if "dt" in first else "fixed"
    if args.track and args.track.suffix.lower() == ".aoref" and args.cadence == "replay":
        args.ready_start = True
    if args.ready_start is None:
        args.ready_start = bool(prior.get("ready_start"))
    if args.match_loads and args.cadence != "replay":
        p.error("--match-loads requires offscreen callback replay")
    if args.cadence == "replay" and ("dt" not in first or args.window):
        p.error("Replay cadence requires an offscreen run with a per-frame track")
    if args.lock_scene and (args.mode != "recorded" or args.cadence != "replay" or args.logic_only):
        p.error("--lock-scene needs a saved flight with offscreen --track frames.csv or .aoref")
    if args.lock_scene and args.track.suffix.lower() != ".aoref":
        if prior.get("mode") in ("fixture", "packets", "live"):
            p.error("Locked replay requires persistent saved flight exports. These were temporary models.")
        if not (args.track.parent/"objects.jsonl").is_file():
            p.error("Locked frame replay requires the original objects.jsonl beside frames.csv")
        if args.centre and "centre" in prior and tuple(args.centre) != tuple(prior["centre"]):
            p.error("A locked frames.csv uses the original tangent origin")
    if args.size is None:
        args.size = (int(first["width"]), int(first["height"])) if "width" in first else (2560, 1440)
    if args.centre is None:
        args.centre = tuple(prior.get("centre", HOTEL))
    if args.ortho_zoom is None and prior.get("ortho"):
        z = prior["ortho"]["region"][2]
        if z in range(13, 19):
            args.ortho_zoom = z
    if args.fps is None:
        args.fps = prior.get("fps", 60)
    if args.pressure_start is None:
        args.pressure_start = args.start if args.track and args.track.suffix == ".trace" else 0.
    if args.transitions and (args.window or args.logic_only or args.baseline or args.lock_scene):
        p.error("--transitions needs offscreen rendering of the active flight")
    if args.readiness:
        if (not (args.city_blocks or args.mode == "recorded") or args.test_cells
                or args.baseline or args.logic_only or args.window or args.lock_scene):
            p.error("--readiness needs offscreen saved scenery or --city-blocks, with no artificial cell cap")
        args.pixels = True
    if (args.city_radius != 3 or args.airport_layout) and not args.city_blocks:
        p.error("--city-radius and --airport-layout need --city-blocks")
    if args.verify_coverage:
        if (not args.city_blocks or args.route not in ("hotel", "frontage", "detail", "district")
                or args.level < 18 or args.track or args.window or args.logic_only or args.baseline
                or args.airport_layout):
            p.error("--verify-coverage needs --city-blocks without airport clipping, "
                    "a fixed camera, L18+ and offscreen rendering")
        args.pixels = True
    if not 0 <= args.packet_kib <= 512 or ((args.packet_kib or args.city_blocks) and args.mode != "packets"):
        p.error("--packet-kib (0–512) and --city-blocks require --mode packets")
    if args.refuse and args.mode != "packets":
        p.error("--refuse is for --mode packets only")
    if not 0 <= args.latency_ms <= 5000 or not 0 <= args.refuse <= 100000:
        p.error("Invalid loopback parameters")
    if args.seconds is None:
        args.seconds = 0 if args.window or args.cadence == "replay" else 25.
    if args.shots is None:
        if args.logic_only or args.window:
            args.shots = []
        elif args.cadence == "replay":
            args.shots = [s["t"]-args.start for s in prior.get("captures", [])
                          if 0 <= s["t"]-args.start < (args.seconds or 7200)]
        else:
            args.shots = [args.seconds-1/max(1, args.fps)]
    if args.video and (args.size[0]%2 or args.size[1]%2):
        p.error("Video dimensions must be even")
    if args.repair_recorded and (args.mode != "recorded" or args.lock_scene):
        p.error("--repair-recorded requires saved exports and an unlocked run")
    if args.lock_scene and prior.get("repair_recorded"):
        p.error("Cannot lock ephemeral repaired models. Replay their camera with --repair-recorded.")
    if args.mesh_audit and args.mode == "recorded":
        p.error("--mesh-audit requires new conversions. Saved exports already include the airport cut.")
    if args.logic_only and (args.window or args.shots or args.baseline or args.pixels or args.video or args.hash_frames):
        p.error("--logic-only cannot be combined with rendering options")
    if (not 10 <= args.fps <= 240 or not 320 <= args.size[0] <= 7680 or not 180 <= args.size[1] <= 4320
            or not (1/args.fps <= args.seconds <= 7200
                    or args.seconds == 0 and (args.window or args.cadence == "replay"))
            or not 0 <= args.load_ms <= 10000 or not 0 <= args.fail_load <= 65535
            or not 0 <= args.leftovers <= 2000
            or not 0 <= args.test_cells <= 2000 or not 1 <= args.inventory <= 1000
            or not -1000 < args.floor < 10000 or not -85 <= args.centre[0] <= 85
            or not -180 <= args.centre[1] <= 180 or not 0 <= args.warmup <= 7200
            or not 0 <= args.loading <= 120 or (args.loading and not args.ready_start)
            or not 0 <= args.start <= 1e7 or not 0 <= args.pressure_start <= 1e7
            or not 500 <= args.near <= 6000 or not args.near <= args.far <= 30000
            or not 50 <= args.cells <= 2000 or not (0 if args.card else 128) <= args.graphics <= MOST_GRAPHICS_MB
            or not 0 <= args.mbps <= MAX_MESH_MBPS):
        p.error("Out-of-range flight or resource settings")
    if args.miss and not 0 <= args.miss[0] < args.miss[1] <= 7200:
        p.error("Expected a finite, positive probe failure interval")
    if any(not 0 <= t <= (args.seconds or 7200) for t in args.shots):
        p.error("Capture times must fall inside the run")
    return args


def main():
    with tempfile.TemporaryDirectory(prefix="ao-lab-profile-") as profile:
        os.environ.update(HOME=profile, USERPROFILE=profile)
        from .runner import simulate
        return simulate(parse())


if __name__ == "__main__":
    sys.exit(main())
