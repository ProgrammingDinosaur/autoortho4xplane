"""One real-time flight. Each invocation has a fresh worker, catalog and SDK host."""
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import sys
import tempfile
import time
import uuid

from autoortho.photogrammetry.options import Options
from .capture import Inspection, Recorder, save_json
from .control import Parent, Pressure
from .data import District, base_image
from .flight import COLUMNS, Pilot, Track
from .loader import Loader
from ..build_plugin import STUB, SUFFIX
from .native import LAB, FlightHost, checkout, compile_host, digest
from .verify import contract, input_errors, verify


def settings(args):
    return Options.read(dict(enabled=True, quality="custom", max_level=args.level,
                             near_m=args.near, far_m=args.far, max_cells=args.cells,
                             graphics_budget_mb=args.graphics, max_mbps=args.mbps)).effective()


def output(args):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = (args.out or LAB/"runs"/f"{stamp}-{args.mode}-{args.route}-{uuid.uuid4().hex[:6]}").resolve()
    out.mkdir(parents=True, exist_ok=False)
    return out


def prepare_view(stack, args, pilot, district, meta):
    if args.logic_only:
        return None, None, None, ""
    from PySide6.QtGui import QGuiApplication
    from .display import Window
    from .gl import context
    from .renderer import Renderer
    app = QGuiApplication.instance() or QGuiApplication(["Photo Lab"])
    window = Window(pilot) if args.window else None
    app, ctx, surface = context(window)
    stack.callback(ctx.doneCurrent)
    satellite = None
    credit = ""
    if args.chunks and args.mode in ("recorded", "live"):
        if args.ortho_zoom is None:
            satellite = base_image(district.centre, args.chunks, 17, side=24, provider=args.maptype)
            if not satellite or satellite[3] != 24*24:
                satellite = base_image(district.centre, args.chunks, 16, provider=args.maptype)
        else:
            satellite = base_image(district.centre, args.chunks, args.ortho_zoom,
                                   side=24 if args.ortho_zoom >= 17 else 12, provider=args.maptype)
        if satellite:
            pixels, region, provider, count = satellite
            meta["ortho"] = dict(provider=provider, chunks=count, region=region,
                                 sha256=sha256(pixels).hexdigest())
            credit = "Ground • "+("Microsoft Bing" if provider == "BI" else provider)
    renderer = Renderer(ctx, args.size, district, satellite, args.style, args.aniso, args.samples)
    stack.callback(renderer.close)
    renderer.enabled = not args.baseline
    if args.verify_coverage:
        renderer.plane = False
    meta["gpu"] = dict(device=renderer.gl.gpu, gl=renderer.gl.version, timer_bits=renderer.timers.bits,
                       samples=renderer.samples, anisotropy=renderer.aniso)
    if window:
        window.renderer = renderer
        width = min(args.size[0], round(app.primaryScreen().availableGeometry().width()*.85))
        window.resize(width, round(width*args.size[1]/args.size[0]))
        window.show()
        app.processEvents()
        ctx.makeCurrent(window)
    return renderer, (app, ctx, surface), window, credit


def run_loop(args, host, control, pilot, loader, renderer, graphics, window, credit, rec, inspection):
    shots = sorted(args.shots)
    dt = 1./args.fps
    latest = {}
    index = 0
    previous = began = target = time.perf_counter()
    rec.began = time.monotonic()
    if args.ready_start:
        control.observer.began = rec.began
    last_print = -10.
    last_credits = 0
    denied = long = False
    tape = pilot.tape.timeline(args.seconds) if args.cadence == "replay" else None
    while True:
        if tape is not None:
            item = next(tape, None)
            if item is None:
                break
            t, step, f = item
            target = began+t
        elif args.cadence == "fixed" and args.seconds and index >= round(args.seconds*args.fps):
            break
        if index % args.fps == 0 and (rec.out/"STOP").is_file():
            break
        if window:
            graphics[0].processEvents()
            if window.exit:
                break
        left = target-time.perf_counter()
        if left > 0:
            time.sleep(left)
        start = time.perf_counter()
        elapsed = start-previous if index else dt
        previous = start
        last, long = long, bool(args.beat) and (start-began) % 10 < .8
        target = max(start, target+(args.beat/1000 if long else dt))
        if tape is None:
            step = (args.beat/1000 if last else dt) if args.cadence == "fixed" else max(.0001, elapsed)
            t = index*dt if args.cadence == "fixed" else start-began
            if args.seconds and args.cadence == "wall" and t > args.seconds:
                break
            f = pilot.frame(step if index else 0., window.keys if window else (), window.mouse if window else (0, 0))
        if window:
            window.mouse = [0., 0.]
        if args.miss and args.miss[0] <= t < args.miss[1]:
            from dataclasses import replace
            f = replace(f, flags=f.flags | 8)
        row = dict(frame=index, t=round(t, 7), wall_s=round(start-began, 7), dt=round(step, 7),
                   width=args.size[0], height=args.size[1], capture=0, frame_ms=round(1000*elapsed, 5),
                   **{k: getattr(f, k) for k in COLUMNS})
        loader.complete(row)
        host.frame(f, args.size, step)
        row["loop_ms"] = round(host.times.pop(), 6)
        poses = loader.update(row)
        latest = control.poll()
        for key in ("stage", "requests", "source_bytes", "admission"):
            row[key] = latest.get(key)
        row.update(guard=latest.get("limiting"), turn=int(bool(latest.get("starts_paused"))))
        if latest.get("denied") and not denied:
            denied = True
            print("Local test refusal." if args.mode == "packets" else "Provider stopped.",
                  latest.get("message", ""), flush=True)
        if renderer:
            due = bool(window and window.snap)
            while shots and (shots[0] <= t+.000001 or
                             (args.seconds and t >= args.seconds-dt-.000001)):
                shots.pop(0)
                due = True
            row.update(capture=int(due), style=renderer.style if renderer.enabled else "hidden",
                       plane=int(renderer.plane))
            renderer.draw(host, f, poses, row, diagnostic=due or args.pixels)
            row["draw_ids"] = " ".join(str(k) for k, _, _ in renderer.visible)
            label = credit
            if args.mode == "packets":
                label = "Generated geometry   |   Local HTTP/2"
            elif row["credits"] > last_credits or (args.mode != "fixture" and poses):
                label = "   |   ".join(filter(None, ("3D imagery: Google Earth", credit)))
            last_credits = row["credits"]
            if due or args.pixels or args.video or args.hash_frames:
                before = time.perf_counter()
                buffers = renderer.snapshot(due or args.video or args.hash_frames, due or args.pixels)
                row["readback_ms"] = round(1000*(time.perf_counter()-before), 4)
                inspection.frame(row, buffers, host, loader.assets)
                if due:
                    rec.snapshot(row, buffers, loader.assets.copy(), label)
            if window:
                window.snap = False
                if rec.last_gpu is not None and row["submitted"]:
                    window.gpu = f"{rec.last_gpu:.3f} ms"
                else:
                    window.gpu = "—"
                window.present(graphics[1], args.mode, row, latest, label)
        rec.frame(row, renderer.timers if renderer else None)
        if t-last_print >= 5:
            print(f'{t:6.1f}s   {len(poses):3d} active   {row.get("submitted", "-")} submitted   '
                  f'{row["requests"] or 0} source requests   {row["stage"] or "starting"}', flush=True)
            last_print = t
        index += 1
    return latest


def simulate(args):
    out = output(args)
    print("Photo Lab   /  ", out, flush=True)
    opt = settings(args)
    meta = dict(schema=1, mode=args.mode, route=args.route, centre=args.centre, fps=args.fps, size=args.size,
                cadence=args.cadence, warmup=args.warmup, settings=asdict(opt), target_seconds=args.seconds,
                style=args.style, logic_only=args.logic_only, baseline=args.baseline,
                pressure="recording" if args.pressure else "busy" if args.busy else "quiet",
                start=args.start, simulated_load_floor_ms=args.load_ms, probe_us=args.probe_us, code=checkout(), python=sys.version.split()[0])
    plugin = compile_host(args.sdk, args.gcc, reference=args.reference)
    meta.update(mesh_audit=args.mesh_audit, repair_recorded=args.repair_recorded)
    meta["reference_build"] = args.reference
    meta["match_loads"] = args.match_loads
    meta["ready_start"] = args.ready_start
    meta["loading_s"] = args.loading
    meta["native"] = digest([plugin, plugin.parent/STUB])
    xp = args.xplane.resolve()
    meta["datarefs"] = contract(xp, args.reference)
    district = District(tuple(args.centre), args.floor)
    tiles = args.tiles or xp/"Output/AutoOrthoPhoto/tiles"
    if args.mode in ("live", "recorded") and tiles.is_dir():
        district.scan(tiles, opt.max_level, args.inventory)
    if getattr(args, "city_terrain", "flat") != "flat":
        district.generate_terrain(args.city_terrain, args.city_radius)
        meta["city_terrain"] = args.city_terrain
    meta["terrain_sha256"] = district.fingerprint()
    if args.mode == "live" and not district.has_centre and not args.flat:
        raise RuntimeError("No local terrain. Choose --flat explicitly to supply a modelled surface.")
    track = Track(args.track, args.start) if args.track else None
    if track:
        if args.cadence == "replay" and not args.seconds:
            args.seconds = track.duration+1/args.fps
            meta["target_seconds"] = args.seconds
        meta["track"] = dict(aircraft_only=track.aircraft_only, camera_packets=track.views,
                             packet_gaps=track.gaps, dropped=track.dropped, input_size=track.size,
                             digest=digest([args.track]),
                             duration=track.duration, start=track.start)
    pressure = Pressure(args.pressure, args.pressure_start, args.busy)
    pressure.waiting = args.ready_start
    if args.pressure:
        meta["pressure_digest"] = digest(args.pressure.glob("*.jsonl") if args.pressure.is_dir() else [args.pressure])
        meta["pressure_start"] = args.pressure_start
    meta["injections"] = dict(busy=args.busy, miss=args.miss, fail_load=args.fail_load,
                              test_cells=args.test_cells)
    pilot = Pilot(args.route, tuple(args.centre), district.ground, track)
    locked = None
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=out, prefix="session-")))
        root = work/"xp"
        repairs = [] if args.repair_recorded else None
        mode = "layout" if args.airport_layout else args.mode
        exports = district.prepare(root, xp, mode, repairs=repairs)
        if args.leftovers:
            from .data import leave_models
            meta["leftovers"] = leave_models(root, args.leftovers)
        if repairs is not None:
            from .quality import totals
            save_json(out/"repairs.json", repairs)
            meta["repair_summary"] = totals(repairs)
        if args.mode == "packets":
            local = dict(centre=args.centre, msl=district.floor, latency_ms=args.latency_ms, refuse=args.refuse)
            if args.city_blocks or args.packet_kib:
                local.update(blocks=args.city_blocks, packet_kib=args.packet_kib, closeup=args.level > 20)
            if args.city_radius != 3:
                local["radius"] = args.city_radius
            if args.airport_layout:
                local["airport_layout"] = True
            if getattr(args, "city_charts", False):
                local["city_charts"] = True
            if getattr(args, "night_study", None):
                from .night_study import prepare
                local["charts"] = True
                meta["night_study"] = prepare(root, args, plugin.parent)
            meta["loopback"] = local.copy()
            if getattr(args, "photo_cache", None):
                # A fixed lab namespace isolates test catalogs from production.
                local["saved_models"] = str(args.photo_cache.absolute()/"photo-lab")
                local["deny_nodes"] = args.deny_nodes
                meta["loopback"].update(saved_models=True, deny_nodes=args.deny_nodes)
                if os.environ.get("AO_LAB_CACHE_TRIAL") == "1":
                    local["cache_experiment"] = os.environ.get("AO_LAB_SAVED_EXPERIMENT", "normal")
                    local["measure_overlap"] = os.environ.get("AO_LAB_OVERLAP") == "1"
                    cap = int(os.environ.get("AO_LAB_EXISTING_MIB", 0))
                    if cap:
                        from ..cache_validation import existing_workspace
                        meta["existing"] = existing_workspace(args.photo_cache, root,
                                                             plugin.parent/("aophotonight"+SUFFIX), cap)
            if "saved_models" in local or os.environ.get("AO_LAB_CACHE_TRIAL") == "1":
                local["cache_helper"] = str(plugin.parent/("aophotonight"+SUFFIX))
            save_json(root/"local.json", local)
        meta.update(terrain_cells=len(district.patches), floor=district.floor, rejected=dict(district.rejected),
                    exports=len(exports))
        save_json(out/"inventory.json", exports)
        meta["exports_sha256"] = digest([out/"inventory.json"])
        renderer, graphics, window, credit = prepare_view(stack, args, pilot, district, meta)
        inspection = Inspection(out, args, credit)
        stack.callback(inspection.close)
        meta.update(instrumented=args.pixels or args.video or args.hash_frames, pixel_log=args.pixels,
                    video=args.video, frame_hashes=args.hash_frames)
        rec = Recorder(out, args.warmup)
        save_json(out/"run.json", meta)
        try:
            if args.reference:
                os.environ["AO_PHOTO_REFERENCE_DIR"] = str(out)
            with FlightHost(root, plugin, district.centre, district.floor, district.patches,
                            args.probe_us) as host:
                delays = track.reference if args.match_loads else None
                loader = Loader(host, renderer, rec, args.load_ms, args.fail_load, delays, args.start)
                try:
                    with Parent(root, xp, args.mode, opt, pressure, args.test_cells,
                                mesh_audit=args.mesh_audit, centre=args.centre,
                                processor=args.processor, threads=args.threads,
                                card=args.card) as control:
                        if args.ready_start:
                            if args.loading:
                                parked = pilot.frame(0.)
                                control.start_at = parked.lat, parked.lon
                            control.settle_endpoint()
                            control.quit.wait(args.loading)
                            meta["setup_s"] = round(time.monotonic()-control.started, 5)
                        last = run_loop(args, host, control, pilot, loader, renderer, graphics, window, credit,
                                        rec, inspection)
                        if args.pixels:
                            meta["pixel_metrics"] = dict(first_s=inspection.first, peak=inspection.peak_pixels,
                                                         frames=inspection.nonempty)
                        if inspection.silhouette:
                            meta["silhouette"] = inspection.silhouette.summary()
                        meta.update(worker=last, issued=control.issued, sdk=host.stats,
                                    swaps=loader.replaced, invalid_models=loader.failed,
                                    matched_loads=loader.matched_delays, late_loads=loader.late,
                                    reference_failures=loader.replayed_failures,
                                    duplicate_frames=loader.duplicates)
                finally:
                    loader.close()
                if renderer:
                    renderer.timers.collect(wait=True)
                    meta["gpu"]["skipped"] = renderer.timers.dropped
                if args.transitions:
                    from .transitions import run as compare_swaps
                    print("Comparing scenery at the same camera poses…", flush=True)
                    label = ("Generated geometry" if args.mode in ("fixture", "packets") else
                             "   |   ".join(filter(None, ("3D imagery: Google Earth", credit))))
                    meta["transitions"] = compare_swaps(out, root, host, renderer, rec, label)
                if args.readiness:
                    from .readiness import run
                    print("Measuring against the complete test district…", flush=True)
                    meta["readiness"] = run(out, args, root, district, repairs, host, renderer, rec, inspection)
                if args.lock_scene:
                    from .locked import render
                    print("Replaying the recorded SDK placements separately…", flush=True)
                    inspection.close()
                    try:
                        locked = render(out/"locked", args, track, tiles, host, renderer, credit,
                                        rec.frames, rec.shot_ids)
                    except (OSError, ValueError, RuntimeError, KeyError) as exc:
                        meta["lock_error"] = str(exc)
                        print("Locked placement replay unavailable.", exc, flush=True)
                    meta["locked"] = locked is not None
        finally:
            rec.close()
            for view_file in work.glob("views-*.csv"):
                view_file.replace(out/"views.csv")
            for name in ("status.jsonl", "worker.jsonl", "worker.log", "mesh-audit.jsonl",
                         "lighting.csv", "lighting-result.json"):
                if (work/name).is_file():
                    (work/name).replace(out/name)
    from .delivery import profile
    meta.update(rec.summary())
    meta["delivery"] = profile(out, rec.began)
    if args.reference:
        from .reference import Reference
        path = next(out.glob("flight-*.aoref"), None)
        if not path:
            raise RuntimeError("SDK reference file not created")
        if meta["sdk"]["probes"]:
            meta["reference_file"] = path.name
            meta["recorded_reference"] = Reference(path).summary()
    if track and track.reference and args.cadence == "replay":
        meta["calibration"] = track.reference.measure(out, track.start)
    meta["wire_check"] = check = verify(out)
    if "night_study" in meta:
        import json
        material = json.loads((out/"lighting-result.json").read_bytes())
        if (material["arm"] != args.night_study or not material["conversions"] or material["invalid"]
                or (args.night_study != "off" and not material["emitted"])
                or (args.night_study in ("C", "D") and not material["matched"])):
            raise RuntimeError(f"Material controls did not run as intended: {material}")
        meta["night_result"] = material
    save_json(out/"summary.json", meta)
    from .report import report
    if locked is not None:
        from .compare import build
        info = dict(meta, **locked)
        info.update(mode="locked", locked=False, instrumented=True, worker={},
                    sdk=dict(errors=0, loads=locked["loads"]), gpu=dict(meta["gpu"], skipped=locked["skipped_queries"]),
                    wire_check={}, invalid_models=0, duplicate_frames=0)
        for key in ("calibration", "recorded_reference", "pixel_metrics", "issued", "delivery"):
            info.pop(key, None)
        save_json(out/"locked/summary.json", info)
        report(out/"locked", info)
        build(out/"locked", out, out/"placement-comparison")
        # One click should answer both questions. The worker and locked
        # passes diverge normally. Only the source vs locked pair isolates
        # the renderer, and only a complete original can prove a match.
        if (args.hash_frames and args.track.name == "frames.csv" and not args.start
                and (args.track.parent/"summary.json").is_file()):
            try:
                check_result = build(args.track.parent, out/"locked", out/"renderer-comparison")
                meta["image_check"] = {k: check_result[k] for k in ("identical", "counts", "first_image_change")}
            except (OSError, ValueError, KeyError) as exc:
                meta["image_check_error"] = str(exc)
            save_json(out/"summary.json", meta)
    report(out, meta)
    print("Report  ", out/"index.html", flush=True)
    if (check.get("failures") or check.get("unmatched") or check.get("dropped") or check.get("sequence_gaps")
            or not check.get("samples") and meta["frames"] >= 3*args.fps
            or (args.ready_start and meta["frames"] and check.get("first_frame") != 0)
            or input_errors(meta["datarefs"])):
        print("Check SDK and telemetry.", {k: v for k, v in check.items() if k != "max_error"},
              "Dataref errors", input_errors(meta["datarefs"]))
        return 4
    if meta.get("lock_error"):
        return 4
    if meta.get("calibration", {}).get("invalid_inventory"):
        print("Calibration inventory could not be verified.")
        return 4
    if meta["invalid_models"] or meta["duplicate_frames"] or last.get("errors") or last.get("denied"):
        return 2
    if any(row["collapsed"] or row["flipped"] or row["stretched"] for row in meta.get("repair_summary", ())):
        print("Repair deformed a surviving face. Check repairs.json.")
        return 4
    if args.readiness and not meta["readiness"]["frames"]:
        print("Reference did not contribute any pixels.")
        return 4
    if args.verify_coverage and not meta["silhouette"]["passed"]:
        print("Coverage error or no visible swaps.", meta["silhouette"])
        return 4
    if args.require_active and not meta["peaks"].get("active"):
        print("Check failed. No active instances.")
        return 3
    return 0
