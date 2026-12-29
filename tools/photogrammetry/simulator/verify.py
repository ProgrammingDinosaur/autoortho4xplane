"""Check actual APV1 input/return values and SDK placement against the rendered frames."""
import csv
import itertools
import math
from pathlib import Path
import re
import struct

from autoortho.photogrammetry.geo import distance
from tools.photogrammetry.build_plugin import SOURCE


# Values and units returned by the SDK host. Keep a new plugin dataref
# visible as an unsupported input until the lab models it deliberately.
_POSITION = "sim/flightmodel/position/"
_LOADING = "sim/graphics/scenery/async_scenery_load_in_progress"
_GROUND = "sim/flightmodel/failures/onground_any"
INPUTS = {
    **{_POSITION+k: ("double", "degrees") for k in ("latitude", "longitude")},
    **{_POSITION+k: ("float", "degrees") for k in ("hpath", "lat_ref", "lon_ref", "phi", "theta")},
    _POSITION+"elevation": ("double", "meters"),
    _POSITION+"y_agl": ("float", "meters"),
    _POSITION+"groundspeed": ("float", "m/s"),
    _LOADING: ("int", "boolean"),
    _GROUND: ("int", "???"),  # X-Plane 12 registry leaves the unit unspecified.
    "sim/time/paused": ("int", "boolean"),
    "sim/time/is_in_replay": ("int", "boolean"),
    "sim/time/total_running_time_sec": ("float", "seconds"),
    "sim/time/gpu_time_per_frame_sec_approx": ("float", "seconds"),
    "sim/graphics/view/field_of_view_deg": ("float", "degrees"),
    "sim/graphics/view/projection_matrix_3d": ("float[16]", "Matrix4x4"),
}


def contract(xplane, reference=False):
    names = re.findall(r'XPLMFindDataRef\("([^"]+)"\)', (SOURCE/"plugin.c").read_text())
    optional = []
    if reference:
        header = Path(__file__).with_name("reference.h").read_text()
        optional = re.findall(r'XPLMFindDataRef\("([^"]+)"\)', header)
    fields = dict(requested=names, calibration=optional,
                  unsupported=sorted(set(names+optional)-INPUTS.keys()))
    path = Path(xplane)/"Resources/plugins/DataRefs.txt"
    if not path.is_file():
        return dict(fields, registry=False)
    registry = {}
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 4 and parts[0] in names+optional:
                registry[parts[0]] = dict(type=parts[1], units=parts[3])
    incorrect = sorted(n for n, item in registry.items() if n in INPUTS and
                       INPUTS[n] != (item["type"], item["units"]))
    # A missing load signal disables only the automatic overlay. The camera
    # and rendering path can still be verified. A wrong type remains an error.
    startup = set(names).intersection({_LOADING, _GROUND})
    return dict(fields, registry=registry, missing=sorted(set(names)-startup-registry.keys()),
                absent_optional=sorted((set(optional) | startup)-registry.keys()), incompatible=incorrect)


def input_errors(datarefs):
    return {k: datarefs[k] for k in ("missing", "incompatible", "unsupported") if datarefs.get(k)}


def key(value):
    return struct.pack("<f", float(value))


def same_tick(v, frame):
    return (key(frame["clock"]) == key(v["sim_time"]) and
            (int(frame["flags"]) & 3) == ((int(v["flags"]) >> 1) & 3))


def count_errors(v, frame):
    # A loaded model that is held back counts as active in the
    # plugin, even while it loads its texture below the terrain. Without such
    # models, both totals must be equal.
    active, pending = int(v["active"])-int(frame["active"]), int(v["pending"])-int(frame["pending"])
    total, hidden = active+pending, int(frame.get("hidden") or 0)
    return max(-active, active-int(frame.get("unseen") or 0), 0), max(-total, total-hidden, 0)


def verify(out):
    path = out/"views.csv"
    if not path.is_file():
        return {"samples": 0, "missing": True}
    with path.open(encoding="utf-8") as f:
        packets = list(csv.DictReader(f))
    maximum = {}
    counts = {}
    first_frame = None
    matched = skipped = gaps = 0
    last = None
    bad = []

    def check(field, error, tolerance):
        maximum[field] = max(maximum.get(field, 0.), error)
        if not math.isfinite(error) or error > tolerance:
            counts[field] = counts.get(field, 0)+1
            if len(bad) < 12:
                bad.append(dict(frame=int(frame["frame"]), seq=int(v["seq"]), field=field, error=error))

    # Every accepted camera packet carries the exact float32 time supplied to
    # the plugin. Match in order, including repeated clock ticks while paused.
    with (out/"frames.csv").open(encoding="utf-8") as f:
        frames = iter(csv.DictReader(f))
        frame = next(frames, None)
        for v in packets:
            if last and last[0] == v["epoch"] and last[1]+1 != int(v["seq"]):
                gaps += 1
            last = v["epoch"], int(v["seq"])
            while frame and not same_tick(v, frame):
                frame = next(frames, None)
            if not frame:
                skipped += 1
                continue
            # The clock stands still in a pause and after the end of a track,
            # but models keep loading. Find the frame this packet came from.
            held = []
            while any(count_errors(v, held[-1] if held else frame)):
                held.append(next(frames, None))
                if held[-1] is None or not same_tick(v, held[-1]):
                    frames = itertools.chain([f for f in held if f], frames)
                    break
            else:
                frame = held[-1] if held else frame
            if first_frame is None:
                first_frame = int(frame["frame"])
            matched += 1
            flags = int(v["flags"])
            check("camera_valid", int(not flags & 1), 0)
            check("aircraft_valid", int(not flags & 8), 0)
            for k in ("width", "height"):
                check(k, abs(int(v[k])-int(frame[k])), 0)
            for k, error in zip(("active", "pending"), count_errors(v, frame)):
                check(k, error, 0)
            for src, dst, eps in (("lat", "aircraft_lat", 1e-8), ("lon", "aircraft_lon", 1e-8),
                                  ("alt", "aircraft_alt", .01), ("agl", "aircraft_agl", .01),
                                  ("speed", "speed", .001), ("track", "track", .001)):
                still = dst == "speed" and int(frame["flags"]) & 1  # Zero in a pause.
                check(dst, abs(float(v[dst])-(0. if still else float(frame[src]))), eps)
            if flags & 1:
                metres = distance(float(v["lat"]), float(v["lon"]), float(frame["cam_lat"]), float(frame["cam_lon"]))
                check("camera_horizontal_m", metres, .05)
                check("camera_vertical_m", abs(float(v["altitude"])-float(frame["cam_alt"])), .02)
                for k in ("heading", "pitch", "roll"):
                    check(k, abs(float(v[k])-float(frame[k])), .001)
                fov = math.degrees(2*math.atan(math.tan(math.radians(float(frame["fov"])/2))/float(frame["zoom"])))
                check("horizontal_fov", abs(float(v["fov"])-fov), .001)
                if int(frame["flags"]) & 8:
                    check("probe_miss", int(float(v["agl"]) != -1), 0)
            frame = next(frames, None)
    return dict(samples=len(packets), matched=matched, first_frame=first_frame, unmatched=skipped,
                sequence_gaps=gaps, failures=counts, examples=bad,
                dropped=max((int(v["dropped"]) for v in packets), default=0),
                max_error={k: round(v, 8) for k, v in maximum.items()})
