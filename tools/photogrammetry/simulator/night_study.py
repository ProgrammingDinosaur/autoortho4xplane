"""Private instrumentation for generated blocks only. No app flags or remote data."""
import csv
import hashlib
import json
import threading
from time import perf_counter_ns, thread_time_ns
from unittest.mock import patch

from autoortho.photogrammetry import night_context as nc
from autoortho.photogrammetry.geo import axes, Cell, wrap
from .. import night_experiment as exp


class Generated:
    """A repeatable range of synthetic district intensities, not radiometry."""
    product, year = "fixture", 0

    @staticmethod
    def sample(cell):
        return (10.+17*((cell.col*7 + cell.row*5) % 13), .9)


def generated(centre, radius):
    """One typed building in four. Keys follow the generated city's 16 by 16 towers."""
    from ..build_night_context import pack
    if not 0 <= radius <= 18:
        raise ValueError("Invalid generated extent")
    origin = Cell.at(*centre)
    cells, uses = [], {}
    for i in range(-radius, radius+1):
        for j in range(-radius, radius+1):
            cell = Cell(origin.row+i, origin.col+j)
            if Cell.at(cell.lat, cell.lon) != cell:
                raise ValueError("Choose a fixture away from the date line and poles")
            cells.append(cell)
            width, height = cell.size
            east, north = axes(cell.lat)
            records = uses[cell.ident] = []
            for row in range(0, 16, 2):
                for col in range(1, 16, 2):
                    x = ((col+.5)/16-.5)*width
                    z = ((row+.5)/16-.5)*height
                    lat = round((cell.lat-z/north)*1e7)
                    lon = round(wrap(cell.lon+x/east)*1e7)
                    metres = 10+(col*5+row*7) % 19
                    k = 1+(row*7+col//2+cell.col) % 10
                    key = f"{cell.key}-{row}-{col}".encode()
                    ident = int.from_bytes(hashlib.sha256(key).digest()[:3], "little") or 1
                    records.append((lat, lon, round(10*width/32), round(10*height/32),
                                    0, 10*metres, k, 250, ident))
    return pack(cells, [Generated()], uses, generation=1,
                source=hashlib.sha256(b"city-blocks-v1").digest())


def prepare(root, args, helpers):
    """Put exactly the same fixture on disk for each arm, before starting the worker."""
    if args.mode != "packets" or not args.city_blocks or args.night_study not in exp.ARMS:
        raise ValueError("Night comparison requires generated blocks")
    folder = (args.night_reference or helpers).resolve()
    helper = folder/"aophotonight.dll"
    data = generated(args.centre, args.city_radius)
    (root/"lighting.nlx").write_bytes(data)
    info = dict(arm=args.night_study, helper=exp.digest(helper.read_bytes()),
                reference=bool(args.night_reference), context=exp.digest(data))
    (root/"lighting.json").write_text(json.dumps(dict(info, folder=str(folder))), encoding="utf8")
    return info


def read(root):
    info = json.loads((root/"lighting.json").read_bytes())
    arm = info["arm"]
    if arm not in exp.ARMS or (info["reference"] and arm != "A"):
        raise ValueError("Invalid material experiment")
    if exp.bind(info["folder"], extended=arm in ("C", "D")) != info["helper"]:
        raise ValueError("Changed lighting helper")
    if arm in ("off", "A"):
        return arm, None
    data = (root/"lighting.nlx").read_bytes()
    if exp.digest(data) != info["context"]:
        raise ValueError("Changed generated context")
    return arm, nc.Index(data)


def install(contexts, root):
    """Only called by the dedicated loopback subprocess.

    Observe complete successful conversions. Failed or cancelled attempts
    are already visible to the ordinary worker. Do not write during a bake.
    """
    from autoortho.photogrammetry import night
    import psutil
    contexts.callback(night._engine.cache_clear)
    contexts.enter_context(patch.object(night, "LIBRARY", night.LIBRARY))
    arm, index = read(root)
    records = observe(contexts, arm, index)

    def finish():
        peak = getattr(psutil.Process().memory_info(), "peak_wset", None)
        if records:
            with (root.parent/"lighting.csv").open("x", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=list(records[0]))
                w.writeheader()
                w.writerows(records)
        bad = sum(r["rendered"] != int(arm != "off") or r["has_lights"] != bool(r["emitted"])
                  or r["day"]+r["emitted"] > (4 << 20) for r in records)
        audit = dict(arm=arm, conversions=len(records), invalid=bad, worker_peak_bytes=peak,
                     matched=sum(r["matched"] for r in records),
                     emitted=sum(bool(r["emitted"]) for r in records))
        (root.parent/"lighting-result.json").write_text(json.dumps(audit), encoding="utf-8")

    contexts.callback(finish)


def observe(contexts, arm, index):
    """Use identical counters for the integrated worker and the isolated check."""
    from autoortho.photogrammetry import builder, night
    convert, render, encode = builder.convert, night.render, night.night_dds
    # The ordinary, land and fine lanes can all be in native code at
    # once. Keep the in-progress row on its own thread until complete.
    records, lane = [], threading.local()

    def observe_render(cell, *args, **kwargs):
        current = lane.current
        stats = {}
        if index is not None:
            tick = perf_counter_ns()
            ctx = exp.sample(index, arm, cell, night.intensity(cell))
            current["lookup_ms"] = (perf_counter_ns()-tick)*1.e-6
            current.update(quality=ctx.confidence, candidates=len(ctx.uses))
            kwargs.update(brightness=ctx.strength, uses=ctx.uses)
        tick = perf_counter_ns()
        kwargs["stats"] = stats
        result = render(cell, *args, **kwargs)
        current.update(helper_ms=(perf_counter_ns()-tick)*1.e-6, walls=stats["matched_walls"],
                       matched=stats["matched_buildings"], rendered=1, has_lights=int(bool(result)))
        return result

    def observe_encode(*args):
        tick = perf_counter_ns()
        encoded = encode(*args)
        lane.current["bc1_ms"] = (perf_counter_ns()-tick)*1.e-6
        return encoded

    def observe_convert(cell, parts, terrain, size, *args, **kwargs):
        if arm == "off":
            kwargs["lighting"] = False
        current = lane.current = dict(arm=arm, grid=cell.key, atlas=size, parts=len(parts),
                                      lookup_ms=0., helper_ms=0., bc1_ms=0., rendered=0, has_lights=0,
                                      candidates=0, matched=0, walls=0, quality=0.)
        # A native helper can release the GIL. Thread CPU excludes other
        # lanes and waits. On Windows aggregate it over many conversions.
        cpu = thread_time_ns()
        tick = perf_counter_ns()
        try:
            result = convert(cell, parts, terrain, size, *args, **kwargs)
        finally:
            del lane.current
        end = perf_counter_ns()
        current.update(convert_ms=(end-tick)*1.e-6, thread_cpu_ms=(thread_time_ns()-cpu)*1.e-6,
                       lane=threading.current_thread().name, start_ns=tick, end_ns=end,
                       triangles=result.triangles,
                       day=len(result.dds), emitted=len(result.lit))
        # Pair successful conversions by actual shared input, never by cell
        # alone. A grid can be revisited at several different refinements.
        obj = result.obj.replace(night.DIRECTIVE, b"", 1) if result.lit else result.obj
        key = hashlib.sha256(obj)
        key.update(result.dds)
        current["day_mesh"] = key.hexdigest()
        records.append(current)
        return result

    contexts.enter_context(patch.object(builder, "convert", observe_convert))
    contexts.enter_context(patch.object(night, "render", observe_render))
    contexts.enter_context(patch.object(night, "night_dds", observe_encode))
    return records
