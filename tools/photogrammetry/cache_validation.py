"""Reproducible, offline saved-3D validation.

Run with python -m tools.photogrammetry.cache_validation. Each invocation
requires a new output directory. No real cache, credentials, mount, profile,
graphics window or provider is required. No generated cache is removed.
"""
import argparse
from collections import Counter
import csv
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[2]


def distribution(values):
    values = sorted(values)
    if not values:
        return {"n": 0}
    return dict(n=len(values), mean=round(statistics.fmean(values), 4),
                **{key: round(values[math.ceil(q*len(values))-1], 4)
                   for key, q in (("p50", .5), ("p95", .95), ("p99", .99), ("max", 1.))})


def measured(runs, operation):
    samples = []
    for _ in range(runs):
        start = time.perf_counter_ns()
        operation()
        samples.append((time.perf_counter_ns()-start)/1.e6)
    return distribution(samples)


def _lab():
    from .simulator import native
    native.LAB = Path(os.environ["AO_LAB_NATIVE_ROOT"])
    from .simulator.__main__ import main
    return main()


def _records(path):
    with path.open(encoding="utf-8", newline="") as f:
        yield from csv.DictReader(f)


def _targets(out, level):
    # Equal-sized, distinct grids placed at the target detail. Do not count a
    # superseded coarse predecessor as another region. Placement and visible
    # pixels are separate observations. Source LOD can differ across splits.
    result = {}
    for row in _records(out/"delivery.csv"):
        if row["level"] and int(row["level"]) == level and row["place_s"]:
            key = row["grid"]
            result.setdefault(key, row)
    return result


def _coverage(rows, target):
    """Fraction of a fixed, equal-footprint target, including unserved cells."""
    def series(field):
        arrivals = sorted(float(rows[g][field]) for g in target if g in rows and rows[g][field])
        return {"n": len(arrivals), "target": len(target),
                **{f"t{p}_s": arrivals[i-1] if 0 < i <= len(arrivals) else None
                   for p in (50, 90, 95) for i in [math.ceil(p*len(target)/100)]},
                "counts": {str(t): sum(x <= t for x in arrivals) for t in (5, 10, 25, 60)}}

    return {field: series(field+"_s") for field in ("ready", "place", "visible")}


def _frames(out):
    """Hash comparisons require a matched camera and style at each frame."""
    fields = ("t", "cam_lat", "cam_lon", "cam_alt", "heading", "pitch", "roll",
              "fov", "zoom", "width", "height", "style")
    return [(tuple(row[f] for f in fields), row["rgba_sha256"])
            for row in _records(out/"frames.csv")]


def _pixel_counts(out, level):
    from itertools import groupby
    for frame, rows in groupby(_records(out/"pixels.csv"), key=lambda r: int(r["frame"])):
        counts = Counter()
        for row in rows:
            if row["grid"]:
                counts[row["grid"]] += sum(int(row[f"pixels{lod}"]) for lod in range(level, 23))
        yield frame, counts


def _screen(out, level, reference, target):
    """One fixed camera. Cap each grid at its settled visible pixel count.

    A larger foreground facade cannot make up for a missing distant block.
    These are per-grid counts. RGBA hashes independently check the full image.
    """
    frames = _frames(out)
    same = 0
    for (camera, digest), (expected, wanted) in zip(reversed(frames), reversed(reference)):
        if camera != expected or not digest or digest != wanted:
            break
        same += 1
    result = dict(frames=len(frames), equal_tail=same, final_equal=bool(same))
    total = sum(target.values())
    if not total or len(frames) != len(reference) or any(
            a != b for (a, _), (b, _) in zip(frames, reference)):
        return result
    # Empty frames have no model rows. They still count, including a gap
    # between two otherwise complete views.
    scores = [(float(camera[0]), 0.) for camera, _ in frames]
    for frame, counts in _pixel_counts(out, level):
        visible = sum(min(counts[key], n) for key, n in target.items())
        scores[frame] = (scores[frame][0], visible/total)
    result.update(target_pixels=total, target_grids=sum(n > 0 for n in target.values()),
                  final_fraction=scores[-1][1],
                  samples={str(t): next((v for sec, v in scores if sec >= t), None) for t in (1, 2, 5, 10, 25, 60)})
    for p in (50, 90, 95):
        threshold = p/100
        first = next((t for t, fraction in scores if fraction >= threshold), None)
        last_below = max((i for i, (_, fraction) in enumerate(scores) if fraction < threshold), default=-1)
        result[f"t{p}_s"] = first
        result[f"stable{p}_s"] = scores[last_below+1][0] if last_below+1 < len(scores) else None
    return result


def _visuals(out, runs, baseline, level):
    reference = _frames(out/baseline)
    target = {}
    if reference and all(camera[1:] == reference[0][0][1:] for camera, _ in reference):
        for frame, counts in _pixel_counts(out/baseline, level):
            if frame == len(reference)-1:
                target = +counts
    return {key: _screen(out/key, level, reference, target) for key in runs}


def _proofs(out):
    result = {}
    with (out/"worker.jsonl").open(encoding="utf-8") as f:
        for line in f:
            e = json.loads(line)
            if e["kind"] == "proof":
                result[e["grid"], e["level"]] = e
    return result


def _match(old, new):
    common = old.keys() & new.keys()
    fields = ("exact", "rounded", "water", "airport", "fit", "context", "epoch", "obj", "day", "night", "asset")
    return dict(common=len(common), first_only=len(old)-len(common), second_only=len(new)-len(common),
                **{key: sum(old[g][key] == new[g][key] for g in common) for key in fields})


def _committed(out):
    from autoortho.photogrammetry.cache_index import Catalog
    with Catalog(out/"generated"/"photo-lab") as db, db.transaction():
        totals = db.totals()
        rows = db.db.execute("SELECT lod, atlas, lit, count(*), sum(allocated), sum(expanded) "
                             "FROM model WHERE state=0 GROUP BY lod, atlas, lit ORDER BY lod, atlas, lit")
        groups = [dict(level=level, side=atlas, lit=lit, models=count, physical=amount, expanded=size)
                  for level, atlas, lit, count, amount, size in rows]
    expanded = sum(g["expanded"] for g in groups)
    return dict(physical=totals.disk, catalog=totals.overhead, reserved=totals.reserved,
                retiring=totals.retiring, groups=groups, expanded=expanded,
                fraction=totals.disk/max(1, expanded))


def _launch(args, name, *, save=False, deny=False, cold=False):
    out = args.out/name
    cells = args.seed_cells if name == "seed" and args.seed_cells else args.cells
    env = dict(os.environ, AO_LAB_NATIVE_ROOT=str(args.out/"lab"), AO_LAB_CACHE_TRIAL="1",
               AO_LAB_SAVED_EXPERIMENT=args.trial, AO_LAB_OVERLAP=str(int(args.allow_misses)),
               AO_LAB_EXISTING_MIB=str(args.existing_mib if name == "existing" else 0))
    command = [sys.executable, "-B", "-c",
               "from tools.photogrammetry.cache_validation import _lab; raise SystemExit(_lab())",
               "--mode", "packets", "--require-active", "--route", args.route,
               "--test-cells", str(cells), "--level", str(args.level), "--graphics", str(args.graphics),
               "--near", str(args.near), "--far", str(args.far), "--mbps", str(args.mbps),
               "--packet-kib", str(args.packet_kib), "--loading", str(args.loading),
               "--seconds", str(args.seconds), "--latency-ms", str(args.delay),
               "--out", str(out), "--sdk", str(args.sdk)]
    if args.render:
        if os.name == "nt":
            # Desktop GL through a QOffscreenSurface. The offscreen QPA
            # plugin itself has no 3.3 context on Windows.
            env["QT_QPA_PLATFORM"] = "windows"
        command.extend(("--style", args.render, "--size", "960", "540", "--pixels",
                        "--hash-frames", "--cadence", "wall" if args.wall else "fixed"))
    else:
        command.append("--logic-only")
    command.extend(("--city-terrain", args.surface, "--floor", str(args.floor)))
    if args.centre:
        command.extend(("--centre", *(str(x) for x in args.centre)))
    if args.track:
        command.extend(("--track", str(args.track.resolve(strict=True)), "--start", str(args.start)))
    if args.pressure:
        command.extend(("--pressure", str(args.pressure.resolve(strict=True)), "--pressure-start",
                        str(args.pressure_start)))
    if args.busy:
        command.append("--busy")
    if not args.simple_city:
        command.extend(("--city-blocks", "--city-radius", str(args.radius)))
        if not args.shared_uv:
            command.append("--city-charts")
        if args.airport:
            command.append("--airport-layout")
    if args.ready_start:
        command.append("--ready-start")
    if save:
        command.extend(("--photo-cache", str(args.out/("empty-cache" if name == "empty" and cold else "generated"))))
    if deny:
        command.append("--deny-nodes")
    with (args.out/(name+".log")).open("x", encoding="utf-8") as log:
        root = args.control_tree if name == "before" else ROOT
        subprocess.run(command, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
                       timeout=120+args.seconds*2, check=True)
    run = json.loads((out/"summary.json").read_text(encoding="utf-8"))
    events = [json.loads(s) for s in (out/"worker.jsonl").read_text(encoding="utf-8").splitlines()]
    cache = next(e for e in reversed(events) if e["kind"] in ("saved_3d", "packet_cost"))
    jobs = [e for e in events if e["kind"] == "cache_job" and e["origin"] in ("persistent", "workspace")]
    ready = [e for e in events if e["kind"] == "ready"]
    assets = {(e["grid"], e["level"], e["asset"]) for e in ready if e["asset"]}
    costs = {field: distribution(e[field] for e in jobs)
             for field in ("queued_ms", "open_ms", "verify_write_ms", "local_ms")}
    published = {}
    sequences = [e for e in events if e["kind"] == "catalog"]
    for e in sequences:
        for asset in e["assets"]:
            published.setdefault(asset, e["at"])
    costs["publish_ms"] = distribution(1000*(published[e["asset"]]-e["at"]) for e in ready
                                        if published.get(e["asset"], -1) >= e["at"])
    sdk = run["sdk"]
    if sdk["errors"] or run["invalid_models"] or not sdk["shown"] or not assets:
        raise RuntimeError(f"{name} failed SDK validation")
    if save and cache.get("experiment") != args.trial:
        raise RuntimeError("Requested Photo Lab scheduling trial was not active")
    if name == "existing" and not cache.get("trim_delayed"):
        raise RuntimeError("Generated workspace was not present on first snapshot")
    if save and (cache.get("problem") or not cache.get("native_check")):
        raise RuntimeError(f"{name} did not use the native cache path")
    return dict(cache=cache, existing=run.get("existing"), first_s=run["first_s"], peaks=run["peaks"], sdk=sdk,
                delivery=run["delivery"], timings=run["timings"], code=run["code"],
                terrain=run["terrain_sha256"], pressure=run.get("pressure_digest"), setup_s=run.get("setup_s"),
                catalogs=len(sequences), early=sum(e["early"] for e in sequences),
                native=run["native"], by_origin=(Counter(legacy=len(ready)) if name == "before" else
                                                 Counter(e["origin"] for e in ready)),
                tried=Counter(e["error"] or e["origin"] for e in events if e["kind"] == "cache_job"),
                peaks_at=run.get("pixel_metrics"),
                by_level=Counter(e["level"] for e in ready), hit_ms=costs), assets


def _damage(out, mode):
    """Simulate one interrupted or outdated entry only in this fresh generated trial."""
    from autoortho.photogrammetry.cache_index import Catalog
    from autoortho.photogrammetry.cache_paths import checked_file
    from autoortho.photogrammetry.cache_policy import LAB

    with Catalog(out/"generated"/"photo-lab", write=True) as index:
        row = index.db.execute("SELECT id FROM model WHERE state=0 AND provider=? AND dataset=? "
                               "ORDER BY lod DESC, hits DESC, id LIMIT 1", (LAB.provider, LAB.dataset)).fetchone()
        if not row:
            raise ValueError("No generated entry for fault injection")
        entry = index.get(row[0])
        if mode == "corrupt":
            path = index.layout.path(entry.id)
            with path.open("r+b") as f:
                checked_file(path, f)
                f.seek(-1, os.SEEK_END)
                value = f.read(1)[0]
                f.seek(-1, os.SEEK_END)
                f.write(bytes([value ^ 1]))
        else:
            with index.transaction(write=True):
                now = int(time.time())
                index.db.execute("UPDATE model SET created=?, expires=? WHERE id=?",
                                 (now-3600, now-1, entry.id))
                index._change([(entry.lat, entry.lon, entry.sub)])
        return dict(mode=mode, level=entry.lod, cell=entry.cell)


def pair(args):
    """Check committed identities after a complete worker and workspace restart."""
    # Each reversal uses its own new seed. No cache cleanup, shared workspace,
    # hidden denominator changes or intentional OS file-cache manipulation.
    runs, assets = {}, {}

    def run(name, *, cold=False):
        runs[name], assets[name] = _launch(args, name, save=name not in ("before", "off"),
                                           deny=name in ("repeat", "existing") and not args.allow_misses, cold=cold)

    if args.control_tree and not args.reverse:
        run("before")
    if args.baseline and not args.reverse:
        run("off")
    run("seed", cold=True)
    committed = _committed(args.out)
    damage = _damage(args.out, args.fault) if args.fault else None
    if args.reverse and args.existing_mib:
        run("existing")
    run("repeat")
    if not args.reverse and args.existing_mib:
        run("existing")
    if args.reverse:
        # Reverse the measured order of repeat / empty / off. The preparatory
        # seed above is never treated as the new empty-store measurement.
        run("empty", cold=True)
        if args.baseline:
            run("off")
        if args.control_tree:
            run("before")
    cold = "empty" if args.reverse else "seed"
    before, after = assets["seed"], assets["repeat"]
    seed, repeat = (runs[name]["cache"] for name in ("seed", "repeat"))
    matches = before & after
    proofs = {key: _proofs(args.out/key) for key in runs}
    targets = {key: _targets(args.out/key, args.level) for key in runs}
    baseline = "off" if args.baseline else cold
    fixed = set(targets[baseline])
    seen = {grid for grid, row in targets[baseline].items() if row["visible_s"]}
    for key, run_data in runs.items():
        run_data["coverage"] = _coverage(targets[key], fixed)
        run_data["visible_reference"] = _coverage(targets[key], seen)["visible"]
    visuals = _visuals(args.out, runs, baseline, args.level) if args.render and not args.wall else {}
    errors = []
    if any(run["native"] != runs["seed"]["native"] or run["code"] != runs["seed"]["code"]
           for name, run in runs.items() if name != "before"):
        errors.append("Code or SDK host changed between trials")
    if len({(r["terrain"], r["pressure"]) for r in runs.values()}) != 1:
        errors.append("Terrain or recorded imagery pressure changed between trials")
    if not seed.get("saved") or not seed["nodes"] or not seed.get("original_bytes") or not committed["groups"]:
        errors.append("Seed did not build and save models")
    if not repeat.get("persistent") or not repeat.get("displayed_hits") or not matches:
        errors.append("No restored model reached a displayed SDK snapshot")
    comparison = _match(proofs["seed"], proofs["repeat"])
    if not comparison["common"]:
        errors.append("Missing matching terrain records")
    if damage:
        if not repeat["nodes"] or not repeat.get("saved") or not runs["repeat"]["by_origin"].get("build"):
            errors.append("Missing fallback conversion and repair")
        if damage["mode"] == "corrupt" and not repeat.get("corrupt"):
            errors.append("Corrupt fixture was not detected")
    if not args.allow_misses:
        if repeat["nodes"] or repeat["node_bytes"] or not repeat["roots"] or not repeat["bulk"]:
            errors.append("Repeat must use fresh metadata and zero geometry requests")
        if after-before or runs["repeat"]["by_origin"].get("build") or repeat.get("saved"):
            errors.append("Repeat contained a new revision or conversion")
        if {grid for grid, _, _ in before} != {grid for grid, _, _ in after}:
            errors.append("Repeat did not cover the same demanded grids")
        if not fixed or fixed - targets["repeat"].keys():
            errors.append("The SDK did not place the fixed target set")
        if comparison["common"] != comparison["asset"]:
            errors.append("A restored model changed")
        if args.render and not runs["repeat"]["delivery"]["visible"]:
            errors.append("No restored model contributed pixels")
        if visuals and visuals[baseline].get("target_pixels") and not visuals["repeat"]["final_equal"]:
            errors.append("Final camera image differs")
    if args.existing_mib:
        existing = runs["existing"]
        cache = existing["cache"]
        if (not existing["existing"] or cache["nodes"] or not cache.get("displayed_hits")
                or assets["existing"]-before or existing["by_origin"].get("build")
                or fixed-targets["existing"].keys()):
            errors.append("Existing workspace did not reproduce the requested models")
        if visuals and visuals[baseline].get("target_pixels") and not visuals["existing"]["final_equal"]:
            errors.append("Final workspace image differs")
    comparisons = {key: _match(proofs["seed"], group) for key, group in proofs.items() if key != "seed"}
    return dict(kinds=runs, order=list(runs), cold=cold, target_level=args.level, target_count=len(fixed),
                trial=args.trial, cap=args.cells, near_m=args.near, far_m=args.far, mbps=args.mbps,
                matched_revisions=len(matches), unseeded=sorted(after-before), input_matches=comparisons,
                committed=committed, fault=damage, visuals=visuals, saved_fraction=seed.get("saved_bytes", 0)/max(1, seed.get("original_bytes", 0)),
                errors=errors)


def map_metrics(args):
    """Exercise the same scan, signal delivery, layer switch and paint as Cache Map."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    import psutil
    from autoortho.ui.theme import apply_theme
    from autoortho.ui.widgets import cache_map_panel as view, custom_map_editor as editor

    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    canvas = editor.MapCanvas()
    canvas.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    canvas.resize(1100, 640)
    canvas.set_view(editor.CACHE_VIEW)
    canvas.show()
    panel = view.CachePanel(canvas, lambda: ("", str(args.out), ""))
    app.processEvents()
    memory = psutil.Process()
    start_size = memory.memory_info().rss
    ticks = []
    phases = {}
    start = time.perf_counter_ns()
    panel.activate()
    while panel._scanning:
        if time.perf_counter_ns()-start > 90_000_000_000:
            raise RuntimeError("Timed out reading the map")
        then = time.perf_counter_ns()
        app.processEvents()
        ticks.append((time.perf_counter_ns()-then)*1e-6)
        if panel.inventory and "preview" not in phases:
            phases["preview"] = (time.perf_counter_ns()-start)*1e-6
            phases["first_paint"] = measured(1, canvas.grab)["p50"]
        time.sleep(.001)
    phases["scan"] = (time.perf_counter_ns()-start)*1e-6
    if not panel.inventory or panel.inventory.photo_models != args.rows:
        raise RuntimeError("Map missed inventory")
    phases["scan_ticks"] = distribution(ticks)
    phases["switch"] = measured(1, lambda: panel.colour_combo.setCurrentIndex(
        panel.colour_combo.findData(view.BY_PHOTO)))
    phases["paint"] = measured(5, canvas.grab)
    phases["status"] = measured(5, panel._emit_status)
    phases["hover"] = measured(50, lambda: panel.hover_text((19, -100)))
    phases["select"] = measured(1, lambda: panel.set_selection({(19, -100)}))
    phases["rss_delta_bytes"] = memory.memory_info().rss - start_size
    panel.deactivate()
    canvas.close()
    app.processEvents()
    return phases


def scale(args):
    """Real WAL database, deterministic synthetic receipts, no payloads."""
    from autoortho.photogrammetry import cache_index as ci
    from autoortho.photogrammetry.cache_policy import LAB

    start = time.perf_counter()
    now = int(time.time())
    with ci.Catalog(args.out, create=True, write=True) as index:
        with index.transaction(write=True):
            index.db.execute("""
                WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<?),
                city AS (SELECT n, CAST(printf('%032x',n) AS BLOB) AS k,
                    CASE WHEN n%5<>0 THEN 19 ELSE (n/5)%150-75 END AS y,
                    CASE WHEN n%5<>0 THEN -100 ELSE (n/750)%340-170 END AS x,
                    (n*313)%1024 AS b FROM seq)
                INSERT INTO model
                SELECT k,k,?,?,?,71,n,18,1,zeroblob(32),zeroblob(32),1024,0,
                    y,x,b,y+(b/32)/32.,x+(b%32)/32.,y+(b/32+1)/32.,x+(b%32+1)/32.,
                    32000,32768,100000,?,?,'synthetic',?-n,1,0,0,zeroblob(32)
                FROM city""", (args.rows, LAB.provider, LAB.dataset, LAB.generation, now-1, now+3600, now))
            index.db.execute("""INSERT INTO overview SELECT lat,lon,sub,count(*),sum(allocated),0,
                             min(lod),max(lod),max(last_used),min(expires)
                             FROM model WHERE state=0 GROUP BY lat,lon,sub""")
            index.db.execute("INSERT INTO degree "+ci.DEGREE_SUMS+" GROUP BY lat,lon")
            index.db.execute("UPDATE meta SET revision=1, live=?", (args.rows*32768,))
    write_seconds = time.perf_counter()-start
    first = measured(1, lambda: ci.inspect(args.out))
    totals, overview, _ = ci.inspect(args.out)
    if sum(group.count for group in overview.values()) != args.rows:
        raise RuntimeError("Bad overview count")
    city = {(19, -100)}
    selection = ci.Selection(frozenset({(19, -100, 1), (19, -100, 2)}))
    runs = args.samples
    with ci.Catalog(args.out, write=True) as writer, ci.Catalog(args.out) as reader:
        query = ci._lookup_sql(64, True)
        params = (12, 18)*64+(LAB.provider, LAB.dataset, LAB.generation, now, now, bytes(32))
        plan = [r[-1] for r in reader.db.execute("EXPLAIN QUERY PLAN "+query, params)]
        at = 0

        def batch(hit):
            nonlocal at
            at += 179
            tags = [(1+(i*719+at)%args.rows + (0 if hit else args.rows), 18) for i in range(64)]
            with reader.transaction():
                result = reader.lookup(LAB, tags, product=bytes(32))
            if len(result) != 64 or any(bool(v) != hit for v in result.values()):
                raise RuntimeError("Lookup count mismatch")

        # Exercise the actual full-cache victim planner and stop at the lease
        # barrier. Synthetic rows have no files and must never be unlinked.
        victims = set()

        def hold(entry):
            victims.add(entry.id)
            return False

        writer.can_retire = hold

        def pressure():
            writer.trim(1, policy=LAB, product=bytes(32))

        statements = []
        writer.db.set_trace_callback(statements.append)
        pressure()
        writer.db.set_trace_callback(None)
        victim_plan = [[r[-1] for r in writer.db.execute("EXPLAIN QUERY PLAN "+statement)]
                       for statement in statements if "INDEXED BY parent" in statement]
        if len(victims) != 16 or writer.totals().live != totals.live:
            raise RuntimeError("Incorrect pressure selection")
        plan_time = measured(min(20, runs), pressure)
        writer.can_retire = None
        hits = measured(runs, lambda: batch(True))
        absent = measured(runs, lambda: batch(False))
        globe = measured(min(5, runs), lambda: ci.inspect(args.out))
        fine = measured(min(5, runs), lambda: ci.inspect(args.out, city))
        preview = measured(min(5, runs), lambda: ci.preview(args.out, selection))
        approved = ci.preview(args.out, selection)
        edit = measured(1, lambda: writer.edit(approved, "keep"))
        if writer.totals().protected != approved.size or not approved.count:
            raise RuntimeError("Protection or edit summary mismatch")
        checkpoint = measured(1, lambda: writer.db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall())
    results = map_metrics(args) if args.gui else {}
    return dict(rows=args.rows, area_count=len(overview), city_count=overview[19, -100].count, gui=results,
                create_s=round(write_seconds, 3), db_bytes=totals.overhead, lookup_plan=plan,
                trim_plan=victim_plan, trim_candidates_ms=plan_time, lookup64_hit_ms=hits, lookup64_miss_ms=absent,
                first_overview_ms=first, overview_ms=globe,
                city_bins_ms=fine, preview_ms=preview, edit_models=approved.count, edit_ms=edit,
                checkpoint_ms=checkpoint, errors=[])


def _fixtures(cache, count, budget=None):
    """Derive test inputs for this generated catalog only. Never used in a flight."""
    from autoortho.photogrammetry import cache_format as fmt, cache_index
    from autoortho.photogrammetry.cache_paths import read_file
    from autoortho.photogrammetry.cache_policy import LAB

    fixtures = []
    with cache_index.Catalog(cache/"photo-lab") as db:
        ids = db.db.execute("SELECT id FROM model WHERE state=0 AND provider=? AND dataset=? "
                            "ORDER BY expanded DESC LIMIT ?", (LAB.provider, LAB.dataset, count))
        for key, in ids:
            entry = db.get(key)
            if budget is not None:
                # Directory and at most four cluster roundings.
                charge = entry.expanded + 5*4096
                if charge > budget:
                    continue
                budget -= charge
            path = db.layout.path(entry.id)
            with read_file(path) as f:
                _, _, n, size, *_ = fmt.HEADER.unpack(f.read(fmt.HEADER.size))
                if n not in (2, 3) or size > fmt.MAX_META:
                    raise ValueError("Invalid test fixture")
                f.seek(n*fmt.MEMBER.size, 1)
                identity = fmt.BuildIdentity(**json.loads(f.read(size))["identity"])
                if identity.provider != LAB.provider or identity.dataset != LAB.dataset:
                    raise ValueError("Only generated data is accepted")
                f.seek(0)
                fmt.open_entry(f, entry, identity)
            fixtures.append((entry, path, identity))
    return fixtures


def existing_workspace(cache, root, helper, mib):
    """Optimistic upper bound for direct access. Populate a new private Lab
    workspace before starting the worker and host. Production still rechecks
    every requested entry after its real plugin snapshot.
    """
    from unittest.mock import patch
    from autoortho.photogrammetry import cache_format as fmt, night
    from autoortho.photogrammetry.cache_paths import read_file
    from autoortho.photogrammetry.protocol import State
    from autoortho.photogrammetry.store import Store

    if not 1 <= mib <= 128 or root.name != "xp" or not root.parent.name.startswith("session-"):
        raise ValueError("Expected a private Photo Lab session")
    started = time.perf_counter()
    limit = mib << 20
    fixtures = _fixtures(cache, 4096, limit)
    with patch.object(night, "helper_path", return_value=helper), Store(root, 3 << 30) as store:
        if store.records:
            raise ValueError("Expected an empty generated workspace")
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        initial = store.used
        fmt._scanner.cache_clear()
        try:
            for entry, path, identity in fixtures:
                with read_file(path) as f:
                    meta, descriptors = fmt.open_entry(f, entry, identity)
                    row, reused = store.restore(meta, fmt.members(f, meta, descriptors, lambda: None))
                if row != meta.row or reused:
                    raise RuntimeError("Could not prepare a matching model")
                store.release(row.asset)
            used = store.used - initial
            if not 0 < used <= limit:
                raise RuntimeError("Generated workspace outside requested bounds")
        finally:
            fmt._scanner.cache_clear()
    return dict(models=len(fixtures), occupied_bytes=used, seconds=time.perf_counter()-started)


def paths(args):
    """Separate materialization from provider, terrain and simulator latency.

    Use only a generated Photo Lab pair. The lab replays its own saved identity
    to measure file I/O. No identity derived this way is valid for live use.
    """
    from autoortho.photogrammetry import cache_format as fmt, night
    from autoortho.photogrammetry.cache_paths import read_file
    from autoortho.photogrammetry.protocol import State
    from autoortho.photogrammetry.store import Store

    if args.helper:
        night.helper_path = lambda: args.helper
        fmt._scanner.cache_clear()
    fixtures = _fixtures(args.source/"generated", args.cells)
    if not fixtures or sum(e.expanded for e, *_ in fixtures)*args.samples > 2 << 30:
        raise ValueError("Choose enough generated data and at most 2 GiB of trial workspaces")
    timings = {name: [] for name in ("expand", "workspace", "verify", "verified")}
    state = State(0, 1, 1, {}, {}, {})
    for sample in range(args.samples):
        base = args.out/f"session-{sample}"
        base.mkdir()
        with Store(base, 3 << 30) as store:
            store.reconcile(state)
            for entry, path, identity in fixtures:
                for direct in (False, True):
                    begin = time.perf_counter_ns()
                    with read_file(path) as f:
                        meta, descriptors = fmt.open_entry(f, entry, identity)
                        row, reused = store.restore(meta, fmt.members(f, meta, descriptors, lambda: None))
                    timings["workspace" if direct else "expand"].append((time.perf_counter_ns()-begin)*1e-6)
                    if row != meta.row or direct != reused:
                        raise RuntimeError("Unexpected workspace adoption")
                    store.release(row.asset)
                begin = time.perf_counter_ns()
                valid = store.verify(row.asset)
                timings["verify"].append((time.perf_counter_ns()-begin)*1e-6)
                if not valid:
                    raise RuntimeError("Changed workspace member")
                begin = time.perf_counter_ns()
                existing = store.protect(row.asset)
                timings["verified"].append((time.perf_counter_ns()-begin)*1e-6)
                if existing != row:
                    raise RuntimeError("Lost in-session reference")
                store.release(row.asset)
            expanded = store.used
    return dict(models=len(fixtures), native=bool(fmt._scanner()), workspace_bytes=expanded,
                allocated=sum(e.allocated for e, *_ in fixtures),
                ms={name: distribution(values) for name, values in timings.items()}, errors=[])


def formats(args):
    """Compare byte size and verified in-memory read cost on generated members."""
    from compression import zstd
    from io import BytesIO
    from types import SimpleNamespace
    import numpy as np
    from autoortho.photogrammetry import cache_format as fmt, scenery, bc1

    side = args.grid
    z, x = np.indices((side, side), dtype=float).reshape(2, -1)
    xyz = np.c_[x, (np.sin(x/7)*np.cos(z/12)), z]
    starts = np.arange(side*side).reshape(side, side)[:-1, :-1].reshape(-1, 1)
    faces = (starts + np.array([0, side, 1, 1, side, side+1])).reshape(-1, 3)
    model, count = scenery.obj8([SimpleNamespace(xyz=xyz, faces=faces)], np.c_[x, z]/(side-1))
    # Uniform and high-entropy controls bracket a real compressed atlas.
    atlas = bytes(bc1._header(512)[0])
    noisy = atlas[:128] + np.random.default_rng(333).bytes(len(atlas)-128)
    native = fmt._bind_scanner(args.helper) if args.helper else fmt._scanner()
    runs = args.samples

    def read(payload, expected, size, codec, verify=False, accelerator=None):
        parser = None
        if verify:
            parser = fmt.ObjectCheck(count, False)
            parser.scanner = accelerator
        for block in fmt._decode(BytesIO(payload), (codec, len(payload), size, expected), lambda: None):
            if parser:
                parser.feed(block)
        if parser:
            parser.finish()

    members = {}
    for label, data in (("obj8", model), ("uniform_bc1", atlas), ("noise_bc1", noisy)):
        expected = fmt.digest(data)
        results = {}
        for level in (0, 1, 3):
            name = f"zstd{level}" if level else "raw"
            codec = fmt.ZSTD if level else fmt.RAW
            payload = data
            row = {}
            if level:
                options = {zstd.CompressionParameter.compression_level: level,
                           zstd.CompressionParameter.window_log: 20}

                def compress():
                    encoder = zstd.ZstdCompressor(options=options)
                    return b"".join(encoder.compress(data[i:i+fmt.CHUNK])
                                    for i in range(0, len(data), fmt.CHUNK)) + encoder.flush()

                payload = compress()
                row["encode_ms"] = measured(runs, compress)
            row["bytes"] = len(payload)
            row["read_hash_ms"] = measured(runs, lambda: read(payload, expected, len(data), codec))
            if label == "obj8":
                row["checked_python_ms"] = measured(runs, lambda: read(payload, expected, len(data), codec, True))
                if native:
                    row["checked_native_ms"] = measured(
                        runs, lambda: read(payload, expected, len(data), codec, True, native))
            results[name] = row
        members[label] = results
    return dict(triangles=count, native=bool(native), members=members, errors=[])


def worker(args):
    """Start a real worker with a private coordinator. Never provide a camera or network grant."""
    import socket
    from autoortho.photogrammetry import coordination as wire, cache_index

    env = {k: v for k, v in os.environ.items() if not k.startswith("AO_")}
    command = [sys.executable, "-B", "-m", "autoortho"]
    if args.exe:
        command = [str(args.exe.resolve(strict=True))]
        env = {k: v for k, v in env.items() if not k.startswith(("CONDA", "VIRTUAL_ENV", "PYTHON"))}
        if sys.platform == "win32":
            root = os.environ["SystemRoot"]  # os.environ is case-insensitive on Windows.
            env["PATH"] = os.pathsep.join((root+"\\System32", root))
    cache, xp = args.out/"cache", args.out/"xp"
    cache.mkdir()
    xp.mkdir()

    def launch(name, enabled, rollback=False):
        key = os.urandom(16)
        home = args.out/name
        home.mkdir()
        started = time.monotonic()
        with wire.channel() as sock, (home/"worker.log").open("x", encoding="utf-8") as log:
            sock.settimeout(.1)
            settings = dict(env, HOME=str(home), USERPROFILE=str(home), TEMP=str(home), TMP=str(home),
                            AO_RUN_MODE="photogrammetry", AO_PHOTO_PPID=str(os.getpid()),
                            AO_PHOTO_XPLANE=str(xp), AO_PHOTO_MOUNTS="[]", AO_DISABLE_UPDATES="1",
                            AO_PHOTO_PARENT=f"{sock.getsockname()[1]}/{key.hex()}")
            if enabled:
                settings.update(AO_PHOTO_SAVED_ROOT=str(cache), AO_PHOTO_SAVED_BYTES=str(2 << 30),
                                AO_PHOTO_SAVED_GENERATION="trial")
            if rollback:
                settings["AO_PHOTO_CACHE_OFF"] = "1"
            process = subprocess.Popen(command, cwd=home if args.exe else ROOT, env=settings,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            try:
                confirmed = False
                seq = 0
                remote = None
                while process.poll() is None and time.monotonic()-started < 20:
                    try:
                        data, remote = sock.recvfrom(wire.MAX_PACKET+1)
                        report = wire.unpack(data, key)
                        status = report["status"]
                        saved = status.get("saved_3d")
                        if report.get("fatal") or status.get("source_bytes") or saved and saved.get("problem"):
                            raise RuntimeError(f"Unexpected worker status in {name}: {report.get('fatal') or saved}")
                        if saved is not None:
                            confirmed = (bool(saved.get("checked") and saved.get("limit") == 2 << 30
                                              and saved.get("generation") == "trial")
                                         if enabled and not rollback else not saved)
                    except socket.timeout:
                        pass
                    if remote:
                        seq += 1
                        control = wire.packet(key, "control", seq=seq, at=time.monotonic(), grant=0,
                                              blocks={"network": ["offline check"], "cpu": [], "disk": []},
                                              options={"enabled": False, "show_models": False},
                                              graphics=0, stop=confirmed)
                        sock.sendto(control, remote)
                    if confirmed:
                        break
                if not confirmed or process.wait(10) or (home/".autoortho").exists():
                    raise RuntimeError(f"Worker startup or shutdown failed in {name}")
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(10)
        usage = cache_index.summary(cache)
        if usage.live or usage.retiring or usage.reserved:
            raise RuntimeError("Idle worker changed model inventory")
        return dict(seconds=round(time.monotonic()-started, 4), disk=usage.disk, root=usage.root.hex())

    attempts = {"off": launch("off", False), "on": launch("on", True),
                "rollback": launch("rollback", True, True), "restart": launch("restart", True)}
    root = attempts["on"]["root"]
    if attempts["off"]["root"] or not root or not root == attempts["rollback"]["root"] == attempts["restart"]["root"]:
        raise RuntimeError("The disabled worker created or replaced storage")
    return dict(packaged=bool(args.exe), attempts=attempts, errors=[])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment", choices=("pair", "scale", "formats", "worker", "paths"))
    parser.add_argument("--out", type=Path, required=True, help="New scratch directory")
    parser.add_argument("--sdk", type=Path, default=ROOT/"build/photo-sim/sdk")
    parser.add_argument("--exe", type=Path, help="Exercise a packaged AutoOrtho executable in worker mode")
    parser.add_argument("--source", type=Path, help="Completed generated pair for the paths experiment")
    parser.add_argument("--helper", type=Path, help="Built worker DLL for the optional native validator")
    parser.add_argument("--level", type=int, default=18, choices=(16, 18, 19, 20, 21, 22))
    parser.add_argument("--cells", type=int, default=4, help="First-ranked test cap. Zero runs the full planner")
    parser.add_argument("--near", type=int, default=3000)
    parser.add_argument("--far", type=int, default=12000)
    parser.add_argument("--mbps", type=int, default=32)
    parser.add_argument("--seconds", type=float, default=5.)
    parser.add_argument("--delay", type=float, default=35., help="Loopback latency in milliseconds")
    parser.add_argument("--ready-start", action="store_true", help="Time from the SDK handshake")
    parser.add_argument("--airport", action="store_true", help="Clip the city to a generated airport")
    parser.add_argument("--radius", type=int, default=3, choices=range(3, 19), help="Generated city extent")
    parser.add_argument("--wall", action="store_true", help="Use wall-clock cadence for rendering")
    parser.add_argument("--shared-uv", action="store_true",
                        help="Keep the overdraw stress fixture. Failed lighting is ineligible for saving")
    parser.add_argument("--simple-city", action="store_true", help="Use low-complexity city geometry")
    parser.add_argument("--existing-mib", type=int, default=0,
                        help="Add a direct-access trial with up to 128 MiB of generated workspace files")
    parser.add_argument("--baseline", action="store_true", help="Add a cache-off run to the pair")
    parser.add_argument("--control-tree", type=Path,
                        help="Also run the same test harness in a trusted pre-change tree with --baseline")
    parser.add_argument("--fault", choices=("corrupt", "expired"), help="Damage one generated model after seeding")
    parser.add_argument("--allow-misses", action="store_true", help="Exercise partial reuse with ordinary fallback")
    parser.add_argument("--surface", choices=("flat", "ridge", "coast"), default="flat")
    parser.add_argument("--centre", nargs=2, type=float)
    parser.add_argument("--floor", type=float, default=2240.)
    parser.add_argument("--track", type=Path, help="Local Photo Lab view track, used with generated models")
    parser.add_argument("--start", type=float, default=0.)
    parser.add_argument("--pressure", type=Path, help="Local flight's recorded imagery-worker pressure gauges")
    parser.add_argument("--pressure-start", type=float, default=0.)
    parser.add_argument("--route", default="hotel", help="Photo Lab route, e.g. turn or flyin")
    parser.add_argument("--trial", choices=("normal", "first", "direct", "both"), default="normal",
                        help="Loopback only. Test the first acknowledged catalog or a larger direct-detail queue")
    parser.add_argument("--reverse", action="store_true", help="Measure repeat before a fresh empty trial")
    parser.add_argument("--seed-cells", type=int, default=0, help="Smaller seed for a partial-reuse run")
    parser.add_argument("--graphics", type=int, default=512, help="Lab mesh budget in MiB")
    parser.add_argument("--packet-kib", type=int, default=0, help="Minimum generated node bytes in KiB")
    parser.add_argument("--busy", action="store_true", help="Inject Photo Lab's usual imagery pressure")
    parser.add_argument("--loading", type=float, default=0., help="Seconds on the loading screen")
    parser.add_argument("--render", choices=("day", "dusk", "night"), help="Enable offscreen frame hashes and pixels")
    parser.add_argument("--gui", action="store_true", help="Include Cache Map timing in the scale experiment")
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--rows", type=int, default=10000)
    parser.add_argument("--grid", type=int, default=75)
    args = parser.parse_args()
    if (not 100 <= args.rows <= 1_000_000 or not 4 <= args.grid <= 320 or not 1 <= args.samples <= 1000
            or not 0 <= args.cells <= 500 or not 3 <= args.seconds <= 600 or not 0 <= args.delay <= 2000
            or not args.cells and args.experiment != "pair" or not 0 <= args.mbps <= 1000
            or not 500 <= args.near <= min(args.far, 6000) or args.far > 30000):
        parser.error("Invalid test bounds")
    if args.existing_mib and (args.experiment != "pair" or args.allow_misses or not 1 <= args.existing_mib <= 128):
        parser.error("--existing-mib requires a complete pair and 1 to 128 MiB")
    if args.control_tree:
        args.control_tree = args.control_tree.resolve(strict=True)
        if (args.experiment != "pair" or not args.baseline or args.control_tree == ROOT
                or not (args.control_tree/"tools"/"photogrammetry"/"cache_validation.py").is_file()):
            parser.error("--control-tree requires pair --baseline and another tree with this lab harness")
    if args.seed_cells and not (args.allow_misses and args.baseline and 1 <= args.seed_cells < args.cells):
        parser.error("--seed-cells needs --allow-misses, --baseline and a smaller cell count")
    if not 0 <= args.packet_kib <= 512 or not 0 <= args.loading <= 60 or not 128 <= args.graphics <= 8192:
        parser.error("Invalid packet, loading time or graphics budget")
    if args.fault and (args.experiment != "pair" or args.cells < 2 or not args.allow_misses):
        parser.error("Use --fault with pair --allow-misses and at least two cells")
    if args.simple_city and (args.airport or args.radius != 3 or args.shared_uv):
        parser.error("--airport, --shared-uv and --radius require city blocks")
    if (args.pressure and args.busy) or min(args.start, args.pressure_start) < 0:
        parser.error("Choose either busy or recorded pressure and nonnegative start times")
    if args.wall and not args.render:
        parser.error("--wall requires --render")
    if args.experiment == "paths" and not args.source:
        parser.error("paths requires --source with the results of a generated pair")
    args.out = args.out.absolute()
    args.sdk = args.sdk.absolute()
    args.out.mkdir(parents=True, exist_ok=False)
    home = args.out/"home"
    home.mkdir()
    os.environ.update(HOME=str(home), USERPROFILE=str(home), TMP=str(home), TEMP=str(home),
                      OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    result = {"pair": pair, "scale": scale, "formats": formats, "worker": worker, "paths": paths}[args.experiment](args)
    result.update(experiment=args.experiment, python=sys.version.split()[0], platform=sys.platform)
    message = json.dumps(result, indent=2, allow_nan=False)
    (args.out/"result.json").write_text(message+"\n", encoding="utf-8")
    print(message)
    return int(bool(result["errors"]))


if __name__ == "__main__":
    sys.exit(main())
