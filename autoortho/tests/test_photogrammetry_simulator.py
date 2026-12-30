"""Controlled inputs, local model integrity, SDK wire and driver-backed lab smoke."""
import csv
from dataclasses import asdict, replace
import json
import math
import os
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest

from autoortho.photogrammetry import protocol
from autoortho.photogrammetry.admission import VETOES
from autoortho.photogrammetry.capture import CameraTrace
from autoortho.photogrammetry.fixtures import boxes
from autoortho.photogrammetry.geo import Cell, STEP, cell_width
from autoortho.photogrammetry.scenery import Terrain, convert
from tools.photogrammetry.simulator import capture, compare, delivery, flight, geometry, mesh, readiness, reference, verify
from tools.photogrammetry.simulator.__main__ import parse
from tools.photogrammetry.simulator.control import Pressure
from tools.photogrammetry.simulator.data import District
from tools.photogrammetry.simulator.native import FlightHost, ROOT


HERE = flight.HOTEL
CELL = Cell.at(*HERE)
NATIVE = os.getenv("AO_TEST_PHOTO_PLUGIN")
LAB = NATIVE and os.getenv("AO_TEST_PHOTO_LAB")
native = pytest.mark.skipif(not NATIVE, reason="Build the private SDK host first")
integration = pytest.mark.skipif(not LAB, reason="Opt in to driver and process tests with AO_TEST_PHOTO_LAB=1")


def flat(*_):
    return 2240.


@pytest.mark.parametrize("name", ["tour", "chase", "orbit", "approach", "pause", "zoom", "turn", "detail", "flyin", "refocus", "frontage", "district"])
def test_scripted_routes(name):
    seq = [flight.preset(name, t, HERE, flat).validate() for t in (0, 3, 5, 6, 8, 10, 20, 30)]
    assert seq == [flight.preset(name, f.clock, HERE, flat) for f in seq]
    for f in seq:
        assert f.alt == pytest.approx(f.agl+2240)
        assert 0 <= f.track < 360 and 0 < f.hfov < 179
    if name == "turn":
        assert seq[3].heading-seq[0].heading == 110
    if name == "refocus":
        assert seq[0].cam_alt == seq[4].cam_alt > seq[5].cam_alt == seq[-1].cam_alt
        assert seq[0].lat != seq[4].lat
        assert seq[5].cam_lon == flight.preset("hotel", 0, HERE, flat).cam_lon
    if name == "zoom":
        assert seq[0].hfov > seq[-1].hfov
    if name == "pause":
        assert {f.flags for f in seq} == {0, 1, 2}


def test_chase_free_and_pause():
    p = flight.Pilot("hotel", HERE, flat)
    f = p.frame(0)
    p.mode = "free"
    moved = p.frame(.1, ("W", "E", "X"), (5., -5.))
    assert moved.cam_lat != f.cam_lat and moved.cam_alt > f.cam_alt
    assert moved.zoom > 1. and moved.pitch > f.pitch
    p.paused = True
    held = p.frame(1)
    assert held.lat == moved.lat and held.clock == pytest.approx(moved.clock+1)
    assert p.frame(.1).flags & 1
    p.mode = "chase"
    p.paused = False
    assert p.frame(.2).cam_alt == p.held.alt+8


def test_local_axes_hfov_and_frustum():
    f = replace(flight.preset("hotel", 0, HERE, flat), pitch=0, heading=90, fov=90)
    vp = geometry.camera((0, 0, 0), f, (1600, 900))
    mid, edge = vp @ [25, 0, 0, 1], vp @ [25, 0, 25, 1]
    assert mid[0]/mid[3] == pytest.approx(0, abs=1e-5)
    assert edge[0]/edge[3] == pytest.approx(1)
    assert (geometry.planes(vp) @ [25, 0, 0, 1] > 0).all()
    assert not (geometry.planes(vp) @ [-25, 0, 0, 1] > 0).all()
    mat = geometry.model(0, 0, 0, 0, 15, 12)
    assert (mat @ [0, 0, -1, 1])[1] > 0 and (mat @ [1, 0, 0, 1])[1] < 0


def test_pressure_honours_recovery_and_stale(tmp_path):
    file = tmp_path/"gauge.jsonl"
    data = [dict(version=1, workers=1)]
    for n in range(15):
        values = dict.fromkeys(VETOES, 0)
        values["live_network"] = int(n < 3)
        data.append(dict(sequence=n+1, at=n*.25, recorded=n*.25+.01, generation=1, values=values))
    file.write_text("".join(json.dumps(d)+"\n" for d in [*data, {"end": 4.}]))
    p = Pressure(file)
    assert "missing_worker" in p.blockers(1.)["cpu"]
    assert "live_network" in p.blockers(1.3)["network"]
    assert "settling" in p.blockers(3.)["network"]
    assert not any(p.blockers(4.).values())
    assert "stale_worker" in p.blockers(7.)["cpu"]


def test_ready_start_keeps_pressure_on_the_flight_clock():
    p = Pressure(stress=True)
    p.waiting = True
    assert not any(p.blockers(50.).values())
    assert not any(p.blockers(55.).values())
    p.began = 58.
    assert not any(p.blockers(59.).values())
    assert p.blockers(62.)["network"] == {"live_network"}


def test_generated_obj8_and_complete_mips():
    result = convert(CELL, boxes(CELL, 16), Terrain((15.,)*225), 512, synthetic=True)
    v, indices = mesh.obj8(result.obj, result.triangles)
    assert len(indices) == result.triangles*3
    # OBJ8 front faces are clockwise with outward vertex normals.
    a, b, c = v[indices].reshape(-1, 3, 8).transpose(1, 0, 2)
    assert (np.sum(np.cross(b[:, :3]-a[:, :3], c[:, :3]-a[:, :3])*a[:, 3:6], axis=1) < 0).all()
    assert mesh.mips(result.dds)[-1] == (1, 1, len(result.dds)-8, 8)
    with pytest.raises(ValueError):
        mesh.mips(result.dds[:-8])
    with pytest.raises(ValueError):
        mesh.obj8(result.obj.replace(b"texture.dds", b"../evil.dds"), result.triangles)
    with pytest.raises(ValueError):
        mesh.obj8(result.obj, result.triangles+1)
    with pytest.raises(ValueError):
        mesh.load(Path("."), "../Output/mesh.obj")


def test_pixel_identity_and_magnification():
    diagnostic = np.array([[[1, 1, 32, 16], [1, 1, 64, 16], [0, 0, 0, 0]]], dtype="u1")
    info, colours = capture.analyse(diagnostic, {257: dict(grid="test", atlas=512, asset="a", level=16)})
    assert info["pixels"] == 2 and info["centre_id"] == 257
    assert info["magnified_pct"] == 50 and info["visible"][0]["id"] == 257
    assert tuple(colours[0, 0]) == capture.PALETTE[16]
    assert info["pixels_by_level"]["16"] == 2


def test_host_inventory_and_terrain(tmp_path):
    d = District(HERE)
    d.patches[CELL] = Terrain(tuple(float(i) for i in range(225)), 1)
    assert d.ground(CELL.lat, CELL.lon) == pytest.approx(112)
    assert d.ground(CELL.lat+.01, CELL.lon) == d.floor
    v, indices = geometry.ground(d, None)
    assert v.shape[1] == 8 and indices.max() < len(v)
    assert v[:, 3].sum() == 1
    with pytest.raises(FileExistsError):
        d.prepare(tmp_path, tmp_path, "fixture")


@pytest.mark.parametrize("args", [("--mode", "live", "--refuse", "3"), ("--fps", "0"),
                                  ("--logic-only", "--transitions"), ("--baseline", "--transitions"),
                                  ("--logic-only", "--video"), ("--seconds", "nan"),
                                  ("--mode", "live", "--readiness"), ("--mode", "packets", "--readiness"),
                                  ("--mode", "recorded", "--readiness", "--test-cells", "2"),
                                  ("--mode", "recorded", "--readiness", "--baseline"),
                                  ("--mode", "packets", "--city-blocks", "--verify-coverage", "--route", "tour"),
                                  ("--mode", "live", "--airport-layout"),
                                  ("--mode", "packets", "--city-radius", "5"),
                                  ("--mode", "packets", "--city-blocks", "--city-radius", "19"),
                                  ("--mode", "packets", "--city-blocks", "--city-radius", "2"),
                                  ("--mode", "packets", "--city-blocks", "--airport-layout",
                                   "--verify-coverage", "--route", "district", "--level", "22"),
                                  ("--mode", "packets", "--packet-kib", "513"), ("--mode", "live", "--city-blocks"),
                                  ("--miss", "5", "2"), ("--load-ms", "-1")])
def test_cli_rejects_invalid_experiment(args):
    with pytest.raises(SystemExit):
        parse(args)


def test_extended_district_matches_reference_extent():
    from tools.photogrammetry.simulator.packets import City
    flags = "--mode packets --city-blocks --city-radius 7 --route district --level 22".split()
    args = parse(flags+["--airport-layout", "--readiness"])
    assert args.airport_layout and args.city_radius == 7 and args.pixels
    assert parse(flags+["--verify-coverage"]).pixels
    city = City(HERE, 2240., 0, blocks=True, radius=args.city_radius)
    assert sum(cell.level == 16 for cell in city.cells.values()) == 225
    assert {cell.parent(level) for cell in city.cells.values() if cell.level == 16
            for level in (14, 15)} == {cell for cell in city.cells.values() if cell.level < 16}
    for r in (None, True, 3., 2, 19):
        with pytest.raises(ValueError):
            City(HERE, 2240., 0, blocks=True, radius=r)


def test_input_track_interpolation_and_wrap(tmp_path):
    path = tmp_path/"imagery.trace"
    points = [dict(t=i+1, op="pos", lat=19.44, lon=-99.1, gs=44, agl_m=100, trk=angle, fov=72)
              for i, angle in enumerate((359, 1))]
    path.write_text("".join(json.dumps(p)+"\n" for p in points))
    track = flight.Track(path)
    f = track.at(.5, flat)
    assert f.track == pytest.approx(0.)
    assert f.alt == 2340 and f.heading == 0.


def test_packet_trace_round_trip(tmp_path):
    trace = CameraTrace(tmp_path)
    view = protocol.View(1, 1, 9, *HERE, 2280., 20., 40., 359., -10., 0., 60., 17.,
                         *HERE, 100., 35., 55., 2340., 2560, 1440, 0, 0, 0, 0, 0, 0, 0, 0)
    try:
        trace.observe(view, 2.)
        trace.observe(view, 2.)
        trace.observe(replace(view, seq=2, sim_time=20.25, heading=1), 2.25)
    finally:
        trace.close()
    track = flight.Track(trace.path)
    assert track.size == (2560, 1440) and len(track.frames) == 2 and not track.gaps
    assert track.at(.125, flat).heading == pytest.approx(0.)
    assert track.at(.25, flat).clock == pytest.approx(20.25)
    assert parse(["--track", str(trace.path)]).size == track.size


def test_camera_trace_preserves_batched_views(tmp_path):
    from contextlib import closing
    from dataclasses import astuple
    from autoortho.photogrammetry.coordination import channel
    from autoortho.photogrammetry.session import Session

    first = protocol.View(1, 1, 9, *HERE, 2280., 20., 40., 359., -10., 0., 60., 17.,
                          *HERE, 100., 35., 55., 2340., 2560, 1440, 0, 0, 0, 0, 0, 0, 0, 0)
    with (closing(Session(tmp_path, (), synthetic=True)) as session, closing(channel()) as sender,
          closing(CameraTrace(tmp_path)) as trace):
        for seq in (1, 2, 2, 3):
            view = replace(first, seq=seq, sim_time=20+(seq-1)*.25)
            message = protocol.VIEW.pack(b"APV1", session.token, *astuple(view))
            sender.sendto(message, session.sock.getsockname())
        session.poll(trace)
        assert session.view.seq == 3
    with trace.path.open(encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert [int(row["seq"]) for row in rows] == [1, 2, 3]
    assert len({row["received"] for row in rows}) == 1
    assert not flight.Track(trace.path).gaps


def test_registry_checks_names_types_and_units(tmp_path):
    info = verify.contract(tmp_path, reference=True)
    assert not info["registry"] and not verify.input_errors(info)
    assert len(info["requested"]) == 14 and len(info["calibration"]) == 4
    assert "sim/flightmodel/failures/onground_any" in info["requested"]
    signal = "sim/graphics/scenery/async_scenery_load_in_progress"
    assert signal in info["requested"] and verify.INPUTS[signal] == ("int", "boolean")
    path = tmp_path/"Resources/plugins/DataRefs.txt"
    path.parent.mkdir(parents=True)
    lines = [f"{k} {t} n {u}" for k, (t, u) in verify.INPUTS.items()]
    path.write_text(chr(10).join(lines))
    assert not verify.input_errors(verify.contract(tmp_path, reference=True))
    path.write_text(chr(10).join(row for row in lines if not row.startswith(signal)))
    no_loading = verify.contract(tmp_path, reference=True)
    assert no_loading["absent_optional"] == [signal] and not verify.input_errors(no_loading)
    path.write_text(path.read_text()+f"\n{signal} float n seconds")
    assert verify.input_errors(verify.contract(tmp_path)) == {"incompatible": [signal]}
    path.write_text("sim/time/paused float n seconds")
    result = verify.input_errors(verify.contract(tmp_path))
    assert result["incompatible"] == ["sim/time/paused"]
    assert len(result["missing"]) == 11


def test_wrong_camera_is_detected(tmp_path):
    d = dict(frame=0, width=1920, height=1080, dt=.016, **asdict(flight.preset("tour", 0, HERE, flat)))
    assert compare.same_input(d, d)
    assert not compare.same_input(d, dict(d, heading=d["heading"]+.01))
    assert not compare.same_input(d, dict(d, width=2000))
    assert verify.verify(tmp_path)["missing"]


@pytest.mark.parametrize("counts,errors", [((2, 0), 0), ((3, 0), 0), ((4, 0), 1), ((1, 1), 1)])
def test_samples_of_a_held_clock_match_one_of_its_frames(tmp_path, counts, errors):
    """The scenery keeps loading after the last sample of a camera track."""
    same = dict(aircraft_lat=19., aircraft_lon=-99., aircraft_alt=2300., aircraft_agl=60., speed=0., track=0.)
    frames = [dict(frame=i, clock=min(i, 2)/8, flags=0, width=1600, height=900, active=a, pending=p, unseen=0,
                   lat=19., lon=-99., alt=2300., agl=60., speed=0., track=0., cam_lat=19., cam_lon=-99., cam_alt=2310.,
                   heading=20., pitch=-10., roll=0., fov=70., zoom=1.)
              for i, (a, p) in enumerate([(0, 0), (1, 1), (2, 0), (2, 1), (3, 0), (3, 0)])]
    fov = math.degrees(2*math.atan(math.tan(math.radians(35.))))
    views = [dict(seq=i+1, epoch=1, dropped=0, flags=9, sim_time=t, width=1600, height=900, active=a, pending=p, lat=19.,
                  lon=-99., altitude=2310., agl=60., heading=20., pitch=-10., roll=0., fov=fov, **same)
             for i, (t, a, p) in enumerate([(0., 0, 0), (.25, *counts)])]
    for name, rows in (("frames.csv", frames), ("views.csv", views)):
        with (tmp_path/name).open("w", newline="") as f:
            out = csv.DictWriter(f, rows[0])
            out.writeheader()
            out.writerows(rows)
    result = verify.verify(tmp_path)
    assert result["matched"] == 2 and not result["unmatched"]
    assert bool(result["failures"]) == bool(errors), result


@native
def test_wire_pose_and_grid(tmp_path):
    from autoortho.tests.test_photogrammetry_plugin import Peer

    heights = tuple(2235+i*.01 for i in range(225))
    grid = Terrain(heights, 1 << 134)
    plugin = Path(os.environ["AO_TEST_PHOTO_PLUGIN"])
    with FlightHost(tmp_path, plugin, HERE, 2240., {CELL: grid}) as host:
        import ctypes as ct
        frame = replace(flight.preset("zoom", 9., HERE, flat), roll=17., sx=3., sy=5., dx=.125, dy=-.25)
        host.frame(frame, (1600, 900), 1/60)
        read = host.stub.XPLMGetDatavf
        read.argtypes = [ct.c_char_p, ct.POINTER(ct.c_float), ct.c_int, ct.c_int]
        matrix = (ct.c_float*16)()
        assert read(b"sim/graphics/view/projection_matrix_3d", matrix, 0, 16) == 16
        assert (matrix[0], matrix[5], matrix[8], matrix[9]) == (3., 5., .125, -.25)
        peer = Peer(host)
        try:
            peer.until(lambda: peer.last is not None)
            v = peer.last
            assert v.moving and (v.width, v.height) == (1600, 900)
            assert (v.lat, v.lon, v.altitude, v.roll, v.fov) == pytest.approx(
                (frame.cam_lat, frame.cam_lon, frame.cam_alt, frame.roll, frame.hfov), abs=.001)
            assert v.aircraft_alt == pytest.approx(frame.alt, abs=.001)
            assert v.speed == frame.speed
            peer.sock.sendto(protocol.probes(peer.token, v.epoch, [
                (1, CELL.lat, CELL.lon, STEP/2, cell_width(CELL.row)/2)]), peer.target)
            peer.until(lambda: peer.height is not None)
            assert peer.height[4][134] == 2 and peer.height[4].count(1) == 224
            assert max(abs(x-y) for x, y in zip(peer.height[5:], heights)) < .001
            row = protocol.Row(9, b"x"*16, CELL.lat, CELL.lon, 2235., 16, 1024, 1000, 100)
            peer.publish([row])
            peer.until(lambda: host.stats["pending"])
            assert not host.active(host.stats)
            host.finish()
            peer.until(lambda: host.stats["instances"])
            pose = host.active(host.stats)[1]
            assert pose[:3] == pytest.approx(host.local(CELL.lat, CELL.lon, 2235.), abs=.001)
            assert tuple(pose) == pytest.approx(readiness.placement(host, CELL.lat, CELL.lon, 2235.), abs=.001)
            peer.publish([], protocol.CLEAR)
            peer.until(lambda: not host.stats["instances"])
            assert not host.active(host.stats)
        finally:
            peer.sock.close()


def process(tmp_path, args, expected=0):
    out = tmp_path/"lab"
    if isinstance(args, str):
        args = args.split()
    result = subprocess.run([sys.executable, "-m", "tools.photogrammetry.simulator",
                             "--out", str(out), *args], timeout=55, cwd=ROOT,
                            env=dict(os.environ, PYTHONPATH=str(ROOT)), capture_output=True, text=True)
    assert result.returncode == expected, (result.stdout, result.stderr)
    assert (out/"index.html").exists() and not list(out.glob("session-*"))
    s = json.loads((out/"summary.json").read_text(encoding="utf-8"))
    assert s["wire_check"]["matched"] and not s["wire_check"]["failures"]
    assert not s["sdk"]["errors"] and not s["duplicate_frames"]
    return out, s


@pytest.mark.usefixtures("whole_cells")
@integration
def test_local_generated_upgrade_and_pixels(tmp_path):
    out, s = process(tmp_path, "--mode packets --seconds 12 --route detail --test-cells 1 "
                              "--size 1920 1080 --ready-start --pixels --hash-frames --shots 10 --require-active")
    assert s["peaks"]["active20"] == 1
    assert s["wire_check"]["first_frame"] == 0 and s["setup_s"] > 0
    assert s["frame_hashes"] and compare.compare(out, out)[1]["identical"]
    assert s["worker"]["request_handler"] == "curl-cffi"
    assert s["worker"]["http2_responses"] == s["worker"]["requests"]
    assert s["swaps"] >= 1 and s["pixel_metrics"]["peak"] > 0
    assert s["timings"]["photo_gpu_ms"]["n"] > 0 and not s["gpu"]["skipped"]
    shot = s["captures"][0]
    with (out/"pixels.csv").open() as f:
        rows = [r for r in csv.DictReader(f) if int(r["frame"]) == shot["frame"]]
    assert sum(int(r["pixels"]) for r in rows) == shot["pixels"] > 0
    assert shot["visible"][0]["level"] == 20
    for level in (16, 18, 19, 20):
        assert shot["pixels_by_level"][str(level)] == sum(int(r[f"pixels{level}"]) for r in rows)
    assert not shot["pixels_by_level"]["mixed"]
    assert all(shot["pixels_by_level"][str(k)] for k in (18, 19, 20))
    assert s["delivery"]["grants"]["granted"] >= 2
    assert s["delivery"]["intervals"]["http"]["p50"] > 0
    assert s["delivery"]["visible"] >= 2
    assert len(delivery.coverage(out, s["frames"], s["size"])) == s["frames"]


@integration
def test_wire_refusal_stops_after_first_packet(tmp_path):
    _, s = process(tmp_path, "--mode packets --refuse 1 --logic-only --seconds 6", 2)
    assert s["worker"]["provider_stop"]["code"] == 403
    assert s["worker"]["requests"] == 1
    assert not s["sdk"]["loads"]


@integration
def test_procedural_retry_and_pause(tmp_path):
    out, s = process(tmp_path, "--mode fixture --reference --fail-load 1 --logic-only --route pause "
                             "--seconds 13 --miss 1 3 --require-active")
    assert s["worker"]["requests"] == 0
    assert s["worker"]["load_failures"] == 1
    assert s["worker"]["probes_missed"] and s["sdk"]["instances"]
    trace = next(out.glob("flight-*.aoref"))
    track = flight.Track(trace)
    source = track.reference
    assert 0 < len(track.frames) <= s["frames"]
    assert sum(1 for _ in source.placements()) == len(track.frames)
    assert all(row.sx > 0 and row.sy > 0 for row in source.frames)
    assert any(row.flags & 1 for row in source.frames)
    assert any(row.flags & 2 for row in source.frames)
    assert source.summary()["load_ms"]["n"] >= 2
    assert not source.summary()["gpu_approx_ms"]["n"]
    assert source.frames[0].bank == pytest.approx(track.frames[0].bank)
    assert source.frames[0].sx == pytest.approx(geometry.camera((0, 0, 0), replace(track.frames[0],
        heading=0, pitch=0, roll=0, sx=0, sy=0), track.size)[0, 0])
    assert parse(["--track", str(trace)]).cadence == "replay"


def test_frame_by_frame_replay_preserves_irregular_dt(tmp_path):
    path = tmp_path/"frames.csv"
    values = ((0., .016), (.023, .023), (.124, .101), (.127, .003))
    with path.open("x", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=capture.FIELDS)
        writer.writeheader()
        for t, dt in values:
            writer.writerow(dict(t=t, dt=dt, width=1500, height=1000,
                                 **asdict(flight.preset("chase", t, HERE, flat))))
    track = flight.Track(path)
    assert [(t, dt) for t, dt, _ in track.timeline()] == list(values)
    assert [f.clock for _, _, f in flight.Track(path, .02).timeline(.102)] == [.023, .124]
    replay = parse(["--track", str(path)])
    assert replay.size == (1500, 1000) and replay.cadence == "replay"


def test_reference_preserves_inventory_origin_and_callback_span(tmp_path):
    path = tmp_path/"flight.aoref"
    asset = b"a"*16
    with path.open("wb") as f:
        f.write(reference.HEADER.pack(b"AOLAB002", reference.FRAME.size, reference.EVENT.size, 6, 4, 0))
        for i in range(6):
            values = dict.fromkeys(reference.Sample._fields, 0)
            values.update(t=i/60, dt=1/60, width=1920, height=1080, cam_lat=19.4, cam_lon=-99.02, fov=65, zoom=1)
            f.write(reference.FRAME.pack(*reference.Sample(**values)))
        for frame, kind, ms in ((0, "R", 0), (1, "L", 18), (3, "R", 50), (5, "F", 86)):
            f.write(reference.EVENT.pack(ms/1000, frame, ord(kind), 15, asset, *([0.]*6)))
    info = reference.Reference(path)
    assert info.loads()[asset.hex()][0] == (1, .018, False)
    assert [(frames, fail) for frames, _, fail in info.loads(.05)[asset.hex()]] == [(2, True)]
    cli = ["--track", str(path), "--match-loads"]
    assert parse(cli).centre == (19.4, -99.02)
    with pytest.raises(SystemExit):
        parse(cli+["--cadence", "fixed"])
    (tmp_path/"summary.json").write_text(json.dumps(dict(
        reference_build=True, recorded_reference={"frames": 6}, reference_file=path.name,
        centre=HERE, fps=60, ortho={"region": [0, 0, 16, 12]})))
    args = parse(cli)
    assert args.centre == HERE and args.ortho_zoom == 16
    assert tuple(parse(cli+["--centre", "19.41", "-99"]).centre) == (19.41, -99.)


def test_reference_waits_for_the_callback_frame_without_blocking():
    from concurrent.futures import Future
    from contextlib import closing
    from types import SimpleNamespace
    from tools.photogrammetry.simulator.loader import Loader
    import time

    actions = []
    log = SimpleNamespace(event=lambda row, event, *a, **kw: actions.append((row["frame"], event)))
    host = SimpleNamespace(finish=lambda result: actions.append(result))
    with closing(Loader(host, None, log, 0, 0)) as loader:
        job = Future()
        loader.pending = (1, time.perf_counter(), job, 30, True)
        loader.complete(dict(frame=30))
        assert loader.pending and not actions
        model = SimpleNamespace(meta={"gpu_bytes": 100, "parse_ms": 1.})
        job.set_result(model)
        loader.complete(dict(frame=31))
        assert actions == [0, (31, "reference_failure")] and loader.replayed_failures == loader.late == 1
        loader.pending = (2, time.perf_counter(), job, 35, False)
        loader.complete(dict(frame=34))
        assert loader.pending and 2 not in loader.assets
        loader.complete(dict(frame=35))
        assert actions[-2:] == [1, (35, "loaded")] and loader.waiting == {2} and loader.late == 1


def test_compare_placement_refresh(tmp_path):
    rows = [dict(id=4, frame=0, action="loaded", asset="A"), dict(id=4, frame=1, action="place", pose=[1]*6),
            dict(id=4, frame=3, action="place", pose=[2]*6), dict(id=4, frame=4, action="drop")]
    with (tmp_path/"objects.jsonl").open("x") as f:
        for row in rows:
            print(json.dumps(row), file=f)
    frames = compare.placements(tmp_path)
    assert not next(frames)
    initial = next(frames).copy()
    assert initial["4"] == ("A", (1,)*6)
    assert initial == next(frames)
    assert initial != next(frames)
    assert not next(frames)


def test_gpu_toggle_requires_same_poses_and_skips_uploads(tmp_path):
    for visible, name in enumerate(("hidden", "shown")):
        run = tmp_path/name
        run.mkdir()
        (run/"summary.json").write_text(json.dumps(dict(
            baseline=not visible, warmup=1, captures=[], style="day")))
        changes = [dict(id=1, frame=0, action="loaded", asset="A"),
                   dict(id=1, frame=0, action="place", pose=[1.]*6)]
        if visible:
            changes.append(dict(id=1, frame=4, action="place", pose=[2.]*6))
        (run/"objects.jsonl").write_text("".join(json.dumps(c)+"\n" for c in changes))
        with (run/"frames.csv").open("x", newline="") as f:
            out = csv.DictWriter(f, fieldnames=capture.FIELDS)
            out.writeheader()
            for i in range(5):
                out.writerow(dict(frame=i, t=i, dt=.01, wall_s=i, width=1440, height=900, plane=1,
                                  style="day" if visible else "hidden", draw_ids="1" if visible else "",
                                  photo_gpu_ms=.2 if visible else "", base_gpu_ms=.51 if visible else .5,
                                  upload_cpu_ms=.4 if not visible and i == 2 else "", capture=int(i==3),
                                  **asdict(flight.preset("chase", i, HERE, flat))))
    for left, right, hidden in (("hidden", "shown", "A"), ("shown", "hidden", "B")):
        _, result = compare.compare(tmp_path/left, tmp_path/right)
        assert result["counts"]["same_placements"] == 4 and not result["mismatches"]
        pair = result["draw_toggle"]
        assert pair["hidden"] == hidden
        assert pair["draw_ms"]["n"] == 1 and pair["draw_ms"]["p50"] == .2
        assert pair["delta_ms"]["p50"] == .21


def test_compare_frame_fingerprints_requires_complete_nonempty_flights(tmp_path):
    def run(name, hashes, blank=False):
        target = tmp_path/name
        target.mkdir()
        (target/"summary.json").write_text(json.dumps(dict(warmup=1, captures=[], style="day")))
        events = [dict(id=1, frame=0, action="loaded", asset="A"),
                  dict(id=1, frame=0, action="place", pose=[0.]*6)]
        (target/"objects.jsonl").write_text("" if blank else chr(10).join(map(json.dumps, events)))
        with (target/"frames.csv").open("x", newline="") as stream:
            out = csv.DictWriter(stream, fieldnames=capture.FIELDS)
            out.writeheader()
            for i, value in enumerate(hashes):
                out.writerow(dict(frame=i, t=i, dt=.01, wall_s=i, width=1440, height=900, plane=1,
                                  style="day", draw_ids="" if blank else "1", rgba_sha256=value,
                                  **asdict(flight.preset("tour", i, HERE, flat))))
        return target

    image = "b"*64
    a = run("a", [image, image])
    b = run("b", [image, image])
    c = run("changed", [image, "a"*64])
    assert compare.compare(a, b)[1]["identical"]
    check = compare.compare(a, c)[1]
    assert not check["identical"] and check["first_image_change"] == {"frame": 1, "t": 1.}
    assert not compare.compare(a, run("partial", [image, ""]))[1]["identical"]
    assert not compare.compare(a, run("short", [image]))[1]["identical"]
    empty = run("empty", [image, image], blank=True)
    assert not compare.compare(empty, empty)[1]["identical"]

    # Identical cameras can have different district denominators if an
    # airport mask changes. Delivered pixels never enter that fingerprint.
    for folder, expected, actual in ((a, {"first": 20, "second": 100}, {}),
                                     (b, {"second": 100, "first": 20}, {"second": 100}),
                                     (c, {"first": 21, "second": 99}, {})):
        count = readiness.Coverage()
        count.update(0., {}, {}, 10)
        count.update(1., expected, actual, 10)
        path = folder/"summary.json"
        meta = json.loads(path.read_bytes())
        meta.update(first_s={}, peaks={}, swaps=0, worker={}, sdk={"errors": 0}, invalid_models=0,
                    timings={"loop_ms": {}, "load_ms": {}})
        meta["readiness"] = dict(count.summary(), detail=readiness.DetailCoverage().summary())
        path.write_text(json.dumps(meta))
    assert compare.build(a, b, tmp_path/"matched")["same_reference"]
    assert not compare.build(a, c, tmp_path/"changed-reference")["same_reference"]
    assert "independently" in (tmp_path/"changed-reference"/"index.html").read_text(encoding="utf-8")


def test_image_delta(tmp_path):
    from PIL import Image
    for name, value in (("a", 0), ("b", 5)):
        im = Image.new("RGB", (10, 10))
        im.putpixel((0, 1), (value, 0, 0))
        im.save(tmp_path/(name+".png"))
    result = compare.difference(tmp_path, tmp_path, dict(rgb="a.png", frame=5), dict(rgb="b.png"), tmp_path)
    assert result["maximum"] == 5 and result["changed_pct"] == 1
    assert result["mean_absolute"] == pytest.approx(5/300, abs=1.e-6)


def test_mixed_model_vertex_ranges():
    base = boxes(CELL, 16)
    terrain = Terrain((15.,)*225)
    asset = convert(CELL, base*3, terrain, 2048, synthetic=True, added=2, deep=1, base_count=1)
    vertices, indices = mesh.obj8(asset.obj, asset.triangles)
    starts = list(asset.detail_starts)
    assert starts == [len(vertices)//3, 2*len(vertices)//3]
    assert mesh.detail_starts(starts, len(vertices), indices, True, True) == starts
    assert mesh.detail_starts(None, len(vertices), indices, True, True) is None
    with pytest.raises(ValueError):
        mesh.detail_starts([1, starts[1]], len(vertices), indices, True, True)
    with pytest.raises(ValueError):
        mesh.detail_starts(starts, len(vertices), indices, True, False)


def test_legacy_mixed_model_is_not_painted_as_all_l20():
    data = np.array([[[1, 0, 60, k] for k in (0, 18, 19, 20, 18)]], dtype="u1")
    info, colours = capture.analyse(data, {1: dict(grid="test", atlas=2048, asset="abc", level=20)})
    assert info["pixels_by_level"] == {"16": 0, "18": 2, "19": 1, "20": 1, "mixed": 1}
    assert tuple(colours[0, 0]) == capture.PALETTE[0]
    assert tuple(colours[0, 2]) == capture.PALETTE[19]


def test_offline_worker_rejects_a_grant_and_transport(monkeypatch):
    from tools.photogrammetry.simulator.worker import MeasuredSession, Session, offline
    sampled = []
    monkeypatch.setattr(Session, "configure", lambda self, request: sampled.append(request))
    session = MeasuredSession.__new__(MeasuredSession)
    # Product catalog mode changes independently from the lab's selected source.
    session.mode = protocol.SHOW
    session.lab_mode = "recorded"
    request = {"grant": 1000, "blocks": {"cpu": ["busy"], "network": []}}
    session.configure(request)
    assert sampled[0]["grant"] == 0 and "offline replay" in sampled[0]["blocks"]["network"]
    assert sampled[0]["blocks"]["cpu"] == ["busy"]
    assert request["grant"] == 1000
    with pytest.raises(RuntimeError, match="forbidden"):
        offline()
    session.lab_mode = "live"
    session.configure(request)
    assert sampled[-1] is request


def test_bad_reference_files_are_rejected(tmp_path):
    trace = tmp_path/"test.aoref"
    for blob in (b"", b"not a trace"*100, reference.HEADER.pack(
            b"AOLAB002", reference.FRAME.size, reference.EVENT.size, 20, 2, 0)):
        trace.write_bytes(blob)
        with pytest.raises(ValueError):
            reference.Reference(trace)


def test_lens_shift_preserved_in_matrix():
    f = replace(flight.preset("hotel", 1, HERE, flat), heading=0., pitch=0., roll=0.,
                sx=2., sy=3., dx=.3, dy=-.2)
    vp = geometry.camera((0, 0, 0), f, (800, 600))
    assert tuple(vp[0]) == pytest.approx((2., 0., .3, 0.))
    assert tuple(vp[1]) == pytest.approx((0., 3., -.2, 0.))


def test_tour_camera_separates_without_cut():
    from autoortho.photogrammetry.geo import distance
    a, b = [flight.preset("tour", t, HERE, flat) for t in (5.999999, 6.)]
    assert distance(a.cam_lat, a.cam_lon, b.cam_lat, b.cam_lon) < .01
    assert a.cam_alt == pytest.approx(b.cam_alt)
    assert a.pitch == pytest.approx(b.pitch)
    assert a.heading == pytest.approx(b.heading)


def test_visible_detail_binning(tmp_path):
    with (tmp_path/"pixels.csv").open("x", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(("frame", "t", "mixed", "pixels16", "pixels18", "pixels19", "pixels20"))
        for i in range(1601):
            writer.writerow((i, i/60, 0, 20, 40, 10, 0))
            writer.writerow((i, i/60, 5, 0, 0, 0, 20))
    data = delivery.coverage(tmp_path, 1601, (10, 10))
    assert len(data) == 801
    assert data[0][1:] == data[-1][1:] == [20., 40., 10., 20., 5.]


def test_locked_assets_must_be_local_and_within_budget(tmp_path):
    from tools.photogrammetry.simulator.locked import LockedScene
    scene = LockedScene(tmp_path, None, None, 512)
    with pytest.raises(ValueError):
        scene.update({1: ("../outside", [1.]*6)}, (0, 0, 0), {})
    with pytest.raises(ValueError):
        scene.update({1: ("a"*32, [float("nan")]*6)}, (0, 0, 0), {})
    with pytest.raises(ValueError):
        scene.update({1: ("a"*32, [0.]*6), 2: ("a"*32, [1.]*6)}, (0, 0, 0), {})


def test_delivery_joins_by_asset(tmp_path):
    rows = [dict(kind="terrain", elapsed=.187, hit=True),
            dict(kind="ready", asset="b", at=2.5, reused=True),
            dict(kind="ready", asset="a", at=3., reused=True)]
    (tmp_path/"worker.jsonl").write_text("".join(json.dumps(i)+"\n" for i in rows))
    objects = [dict(action="request", wall_s=1.5), dict(action="loaded", wall_s=1.55, grid="test",
               asset="a", level=18, atlas=2048, triangles=40), dict(action="place", wall_s=1.6)]
    (tmp_path/"objects.jsonl").write_text("".join(json.dumps(dict(i, id=1))+"\n" for i in objects))
    with (tmp_path/"objects.jsonl").open("a") as log:
        print(json.dumps(dict(id=2, action="request", wall_s=2.)), file=log)
        print(json.dumps(dict(id=2, action="reference_failure", wall_s=2.15)), file=log)
    (tmp_path/"frames.csv").write_text("frame,wall_s,draw_ids\n0,1.6,1\n")
    s = delivery.profile(tmp_path, 2.)
    assert s["intervals"]["terrain"]["p50"] == 187
    assert s["intervals"]["catalog"]["p50"] == 500
    assert s["intervals"]["placement"]["p50"] == 100
    assert s["visible"] is None and s["submitted"] == 1
    with (tmp_path/"delivery.csv").open() as log:
        assert list(csv.DictReader(log))[-1]["end"] == "reference_failure"


def test_temporary_model_track_cannot_lock(tmp_path):
    (tmp_path/"summary.json").write_text('{"mode":"fixture","frames":1}')
    (tmp_path/"objects.jsonl").touch()
    track = tmp_path/"frames.csv"
    track.write_text("dt,width,height\n0.02,1920,1080\n")
    assert parse(["--track", str(track)]).cadence == "replay"
    with pytest.raises(SystemExit):
        parse(["--track", str(track), "--lock-scene"])


def test_legacy_track_uses_heading_when_track_absent(tmp_path):
    path = tmp_path/"old.trace"
    path.write_text(json.dumps(dict(op="pos", t=3., lat=19., lon=-99., hdg=271., gs=35., agl_m=420.)))
    sample = flight.Track(path).at(0., flat)
    assert (sample.track, sample.speed, sample.alt) == (271., 35., 2660.)


def test_outer_detail_uses_missing_reference_cells_and_tracks_camera():
    # A cell crossing the date line belongs to the near band even when
    # the camera's longitude wraps. Altitude does not change this cutoff.
    here = Cell.at(5, 179.999)
    across = Cell.at(here.lat, -179.999)
    far = Cell(across.row, across.col+2)
    scene = {here.key: 300, across.key: 100, far.key: 100}
    cam = flight.preset("district", 0., HERE, flat)
    cam = replace(cam, cam_lat=here.lat, cam_lon=179.999)
    outer, inside = readiness.distance_bands(scene, cam, 500)
    assert outer == {far.key: 100} and inside == {here.key: 300, across.key: 100}
    assert readiness.distance_bands(scene, cam, 3000) == (outer, scene)
    moved, inside = readiness.distance_bands(scene, replace(cam, cam_lon=far.lon), 500)
    assert moved == {here.key: 300, across.key: 100} and inside == {far.key: 100}
    stats = readiness.DetailCoverage()
    def sample(grid, n):
        return dict(grid=grid, pixels17=n, pixels18=10, pixels19=0, pixels20=5, pixels21=0, pixels22=0)
    visible = [sample(here.key, 300), sample(far.key, 65)]
    stats.update(0., outer, visible, 1)
    assert stats.summary()["l17_area_pct"] == 80.
    assert stats.summary()["l18_area_pct"] == 15.
    stats.update(1., outer, [], 1)
    assert stats.summary()["l17_area_pct"] == 40.
    assert stats.summary()["majority_l18_pct"] == 0.


def test_area_quality_counts_missing_neighbours_and_real_pixel_levels():
    meter = readiness.DetailCoverage()

    def sample(key, level, n):
        return dict(grid=key, **{f"pixels{i}": str(n if level == i else 0) for i in range(18, 23)})

    # A large foreground mesh cannot compensate for the missing side of a view.
    scene = {"front": 900, "left": 50, "right": 50}
    front = [sample("front", 22, 500), sample("front", 18, 520), sample("outside", 22, 500)]
    assert meter.update(0., scene, front, 25) == (90., 50., 50., 3, 1, 1)
    meter.update(1., scene, front, 25)
    assert meter.summary()["sustained_area_s"] is None
    both = front + [sample("left", 19, 25), sample("right", 18, 50)]
    assert meter.update(2., scene, both, 25) == (97.5, 52.5, 50., 3, 3, 2)
    assert meter.update(2.5, {}, [], 25) == (None, None, None, 0, 0, 0)
    meter.update(3., scene, both, 25)
    meter.update(4., scene, both, 25)
    assert meter.summary()["sustained_area_s"] == 3.
    assert meter.summary()["majority_l18_pct"] == 73.3333


def test_screen_regions_keep_unknown_detail_separate_from_sky_and_foreground():
    buf = np.zeros((11, 7, 4), dtype="u1")
    buf[0, 0] = 0, 1, 50, 17
    buf[0, 1] = 3, 0, 64, 0
    buf[-1, -1] = 2, 0, 64, 22
    rows = capture.regions(buf)
    assert sum(r["area"] for r in rows) == 77 and sum(r["pixels"] for r in rows) == 3
    assert rows[0]["magnified"] == 1 and rows[0]["pixels"] == 2 and rows[0]["l18"] == 0
    assert rows[-1]["l21"] == 1 and rows[-1]["magnified"] == 0


def test_district_overview_holds_steady_over_multiple_rows():
    a = flight.preset("district", 0., HERE, flat)
    b = flight.preset("district", 5., HERE, flat)
    assert a.cam_alt == b.cam_alt == 2435.
    assert a.lat != b.lat and (a.cam_lat, a.cam_lon) == (b.cam_lat, b.cam_lon)
    assert a.heading == 20 and a.pitch == -18


def test_readiness_computes_area_late_entries_and_continuous_absence(tmp_path):
    c = readiness.Coverage()
    assert c.update(0., {}, {}, 10) == (0, 0, None)
    assert c.update(.1, {"a": 20, "b": 80}, {"a": 10}, 10) == (100, 20, 20.)
    for t in (.2, 1.2):
        assert c.update(t, {"a": 10, "b": 90}, {"a": 20, "b": 90}, 10) == (100, 100, 100.)
    assert c.update(1.3, {"a": 10, "b": 90}, {"b": 90}, 10) == (100, 90, 90.)
    c.update(1.4, {"a": 10, "c": 40}, {}, 10)
    meta = c.summary()
    assert (meta["late"], meta["on_time"], meta["never_ready"], meta["dropouts"]) == (2, 1, 1, 1)
    assert meta["matched_area_pct"] == round(300/450*100, 4)
    assert meta["largest_late_entry"] == 90
    assert meta["first_95_s"] == meta["sustained_95_s"] == .2
    c.save(tmp_path/"arrivals.csv")
    with (tmp_path/"arrivals.csv").open() as f:
        a, b, late = csv.DictReader(f)
    assert b["late_s"] == "0.1" and a["absent_frames"] == "2"
    assert late["first_ready_s"] == late["late_s"] == ""


def test_fixed_camera_reports_single_frame_disappearance():
    check = capture.Silhouette()
    meta = {1: {"grid": "x"}, 2: {"grid": "x"}}
    counts = np.array([[0], [1], [0]])
    scene = np.array([[[1, 0, 0, 0]]], dtype="u1")
    check.observe(dict(frame=0), scene, meta, counts)
    check.observe(dict(frame=1), scene*2, meta, counts[[0, 2, 1]])
    assert check.summary()["passed"]
    check.observe(dict(frame=2), scene*0, meta, counts*0)
    result = check.summary()
    assert not result["passed"] and result["lost_pixels"] == 1
    assert result["first_error_frame"] == 2


@integration
def test_full_reference_on_every_frame(tmp_path):
    out, s = process(tmp_path, "--mode packets --route hotel --level 20 --ready-start --city-blocks "
                              "--readiness --verify-coverage --transitions --hash-frames --seconds 10 --fps 30 --size 1280 720 "
                              "--shots 9 --require-active")
    assert s["silhouette"]["passed"] and s["silhouette"]["visible_swaps"] >= 1
    assert s["readiness"]["cells"] == 49 and s["readiness"]["frames"] == 300
    # The corners of quarters are rounded apart from those of the reference.
    assert s["readiness"]["fraction_pct"] == pytest.approx(s["readiness"]["matched_area_pct"], abs=.002)
    assert s["readiness"]["late"] and not s["readiness"]["dropouts"]
    assert len((out/"readiness.csv").read_text().splitlines()) == 301
    assert (out/"arrivals.csv").is_file()
    steps = s["transitions"]
    assert steps["verified"] == sum(g["count"] for g in steps["groups"].values())
    assert steps["groups"]["swap"]["exposed"] == 0
    assert steps["groups"]["swap"]["upgraded"] > 0
    # A model can sharpen in the frame that splits another area. Match every
    # replacement by its grid, so that no frame can hide one.
    objects = [json.loads(line) for line in (out/"objects.jsonl").read_text().splitlines()]
    grids = {str(row["id"]): row["grid"] for row in objects if row["action"] == "loaded"}
    replaced = 0
    with (out/"transitions.csv").open(newline="") as file:
        for row in csv.DictReader(file):
            same = ({grids[i] for i in row["previous_ids"].split()} &
                    {grids[i] for i in row["new_ids"].split()})
            assert same or row["event"] != "swap"
            replaced += len(same)
    assert replaced == s["swaps"] >= steps["groups"]["swap"]["count"]


@pytest.mark.usefixtures("whole_cells")
@integration
def test_refocus_keeps_old_leaves_in_view(tmp_path):
    out, s = process(tmp_path, "--mode packets --route refocus --city-blocks --level 20 --test-cells 2 "
                              "--size 1600 900 --ready-start --pixels --mesh-audit --seconds 16 --fps 30 "
                              "--latency-ms 85 --packet-kib 84 --shots 7 12 15 --require-active")
    rows = [json.loads(line) for line in (out/"mesh-audit.jsonl").read_text().splitlines()]
    leaves = {}
    grew = False
    for row in rows:
        if row["kind"] != "result" or not row["visible_candidate"] or not row["deep_applied"]:
            continue
        current = set(map(tuple, row["deep_applied"]))
        old = leaves.get(row["grid"])
        if old and old < current:
            grew = True
        leaves[row["grid"]] = current
    assert len(leaves) == 2 and grew
    before, _, final = [r["pixels_by_level"]["20"] for r in s["captures"]]
    assert final > before > 0
    assert s["peaks"]["active20"] == 2 and not s["invalid_models"]


def test_buried_contact_uses_area_and_includes_partial_triangles():
    from tools.photogrammetry.simulator.grade import contact, submerged
    h = np.array([[0., 0., 0.], [-1., 0., 0.], [1., 1., -1.], [-1., 1., -1.],
                  [-1., -1., 0.], [-1., -1., -1.], [0., 3., 4.]])
    expected = [0., 1., .25, .75, 1., 1., 0.]
    for i in range(3):
        assert submerged(np.roll(h, i, axis=1)) == pytest.approx(expected)
    xyz = np.array([[0., -2., 0.], [0., 2., 0.], [10., 2., 0.], [10., -2., 0.], [10., -2., 10.]])
    faces = np.array([[0, 2, 1], [0, 3, 2], [0, 3, 4]])
    assert contact(xyz, faces, xyz[:, 1]) == dict(steep_m2=40., below_10cm_m2=19.,
                                                 below_1m_m2=10., below_3m_m2=0.)


def test_transition_channels_unknown_levels_and_colour_threshold():
    from tools.photogrammetry.simulator.transitions import difference
    a = np.zeros((129, 5, 4), dtype=np.uint8)
    b = a.copy()
    a[-1, :4, 0], b[-1, 1:, 1] = 1, 1
    a[-1, :, 3] = [16, 19, 18, 0, 0]
    b[-1, :, 3] = [0, 18, 19, 20, 16]
    c, d = np.zeros_like(a), np.zeros_like(b)
    c[:, :, 3] = 255
    c[0, 0, 0], c[-1, 0, 1], d[-1, 1, 2] = 23, 24, 255
    assert difference((c, a), (d, b)) == dict(entered=1, exposed=1, upgraded=1, downgraded=1, changed=2)
    with pytest.raises(ValueError, match="matching"):
        difference((c[:1], a), (d, b))


def test_transition_uses_pose_updates_skips_failed_load_and_checks_order():
    from tools.photogrammetry.simulator.transitions import _steps
    def tape():
        return ["frame,draw_ids", "3,1", "4,1", "5,2 1", "6,2"]
    def event(frame, action, k, **details):
        return json.dumps(dict(frame=frame, action=action, id=k, **details))
    events = [event(3, "loaded", 1, asset="a"), event(3, "place", 1, pose=[1]),
              event(4, "failed", 3), event(4, "place", 1, pose=[42]),
              event(5, "loaded", 2, asset="b"), event(5, "place", 2, pose=[3]),
              event(6, "drop", 1)]
    steps = list(_steps(tape(), events))
    assert [row["frame"] for row, *_ in steps] == ["3", "5", "6"]
    assert steps[1][1] == {1: (42,)} and list(steps[1][2]) == [2, 1]
    assert steps[2][2] == {2: (3,)}
    with pytest.raises(ValueError, match="beyond"):
        list(_steps(tape(), events + [event(8, "request", 4)]))


@pytest.mark.parametrize("spare,expected", [(False, .625), (True, 1.)])
def test_atlas_audit_measures_transposed_uvs_on_the_source_axes(tmp_path, monkeypatch, spare, expected):
    from contextlib import ExitStack
    from io import BytesIO
    from PIL import Image

    from autoortho.photogrammetry import scenery
    from tools.photogrammetry.simulator import quality

    jpeg = BytesIO()
    Image.new("RGB", (256, 512), "green").save(jpeg, "JPEG")
    part = scenery.Piece(np.zeros((3, 3)), np.array([[0., 0.], [1., 0.], [1., 1.]]),
                         np.array([[0, 1, 2]]), jpeg.getvalue())
    fine = replace(part, level=22)

    def layout(charts, size, *_):
        # Identical starting density, opposite orientations. Only the
        # larger rectangles have space for growth beyond the 8 px gutters.
        if not spare:
            return [[0, 0, 336, 176, 160, 320, True],
                    [336, 0, 176, 336, 160, 320, False]]
        return [[0, 0, size//2, size, 160, 320, True],
                [size//2, 0, size//2, size, 160, 320, False]]

    monkeypatch.setattr(scenery, "_deep_layout", layout)
    with ExitStack() as stack:
        quality.install(stack, tmp_path)
        scenery.atlas([part, fine], 2048, added=1, deep=1, base_count=1)
        scenery.atlas([part], 1024)
    first, plain = [json.loads(line)["charts"] for line in
                    (tmp_path/"mesh-audit.jsonl").read_text().splitlines()]
    assert [c["retained"] for c in first] == [expected, expected]
    assert [c["transposed"] for c in first] == [True, False]
    assert plain[0]["retained"] == 1. and not plain[0]["transposed"]


@pytest.mark.usefixtures("whole_cells")
@integration
def test_close_view_reaches_fine_levels_without_changing_generated_silhouette(tmp_path):
    out, s = process(tmp_path, "--mode packets --route frontage --level 22 --ready-start --city-blocks "
                              "--test-cells 2 --seconds 14 --fps 30 --size 2560 1200 --packet-kib 84 "
                              "--latency-ms 85 --hash-frames --verify-coverage --transitions --mesh-audit "
                              "--pixels --shots 9 13.8 --require-active")
    silhouette = s["silhouette"]
    assert silhouette["passed"] and silhouette["compared_frames"] > 120
    assert silhouette["visible_swaps"] >= 4
    swap = s["transitions"]["groups"]["swap"]
    assert swap["count"] == s["swaps"] and not swap["exposed"] and not swap["downgraded"]
    assert s["transitions"]["verified"] == sum(t["count"] for t in s["transitions"]["groups"].values())
    assert s["worker"]["peak_confirmed_l22"] == 2 and s["worker"]["first_l22_s"] > 0
    assert s["peaks"]["active22"] == 2 and not s["invalid_models"]
    levels = s["captures"][-1]["pixels_by_level"]
    assert levels["22"] > 0 and levels["21"] > 0 and not levels["mixed"]
    rows = [json.loads(line) for line in (out/"mesh-audit.jsonl").read_text().splitlines()]
    for row in rows:
        if row["kind"] == "grade":
            assert row["protected_hits"] == 0
        if row["kind"] == "atlas":
            assert row["side"] <= 2048
            assert all(c["retained"] >= .624 for c in row["charts"] if c["level"] > 20)


@pytest.mark.usefixtures("whole_cells")
@integration
def test_approaching_same_frontage_does_not_replace_fine_pixels_with_coarse_ones(tmp_path):
    tape = tmp_path/"frontage zoom.csv"
    with tape.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["t", "dt", *flight.COLUMNS])
        writer.writeheader()
        for i in range(30*19):
            t = i/30.
            pose = flight.preset("frontage", t, HERE, lambda *p: 2240.)
            zoom = (815 + min(1, max(0, t-7))*310 + min(1, max(0, t-13))*1300)/1936
            writer.writerow(dict(asdict(pose), t=t, dt=1/30, zoom=zoom))
    args = ("--mode packets --route frontage --level 22 --ready-start --city-blocks "
            "--test-cells 2 --seconds 19 --fps 30 --size 1936 904 --packet-kib 84 "
            "--latency-ms 85 --hash-frames --transitions --mesh-audit --pixels "
            "--shots 6.9 12.9 18.9 --require-active --track").split()
    out, s = process(tmp_path, [*args, str(tape)])
    swap = s["transitions"]["groups"]["swap"]
    assert swap["count"] >= 4 and swap["upgraded"] > 0 and not swap["exposed"]
    assert not swap["downgraded"] and s["peaks"]["active22"] == 2
    assert s["captures"][-1]["pixels_by_level"]["22"] > 0
    assert not s["worker"]["errors"] and not s["invalid_models"]
    visits = [json.loads(row) for row in (out/"worker.jsonl").read_text().splitlines()]
    assert any(r["kind"] == "ready" and r["closeup"] and r["level22_children"] for r in visits)


def test_open_edge_audit_separates_internal_vertical_strips_from_roof_gaps():
    from tools.photogrammetry.simulator.quality import exposed, profile
    # Pair of offset vertical strips. The third triangle shares a split line at
    # one end but belongs to a horizontal roof and must stay in the review set.
    xyz = np.array([[-.032, 6, 1], [-.032, 6, 7], [-.032, 8, 7],
                    [.032, 6, 7], [.032, 6, 1], [.032, 8, 1],
                    [.032, 9, 2], [.032, 9, 6], [3., 9, 6]])
    faces = np.arange(9, dtype="i4").reshape(3, 3)
    assert len(exposed(xyz, faces)) == 9
    result = profile(CELL, xyz, faces, xyz[:, 1], None)
    assert result["split_strip_m"] == 24.
    assert result["interior_other_m"] == pytest.approx(12., abs=.1)
    assert result["high_m"] == result["split_strip_m"] + result["interior_other_m"]
    no_edges = np.vstack((faces, faces[:, ::-1]))
    assert not profile(CELL, xyz, no_edges, xyz[:, 1], None)["high_m"]


def test_detail_wait_resets_on_a_return_and_keeps_never_ready_visits():
    import io
    dest = io.StringIO()
    meter = readiness.Visits(dest)
    scene = {"a": 100, "b": 100}
    meter.update(0., scene, {"a": (49, 49, 49)}, 25, {"a"})
    meter.update(.21, scene, {"a": (50, 20, 0)}, 25, {})
    meter.update(.32, scene, {"a": (80, 60, 52)}, 25, {})
    meter.update(.59, scene, {}, 25, {})
    meter.update(.85, {"a": 24}, {"a": (24, 24, 24)}, 25, {})
    meter.update(3., {"a": 26}, {"a": (13, 0, 0)}, 25, {})
    assert meter.finish() == dict(visits=3, on_entry=1, never=1, losses=1)
    assert not meter.active
    dest.seek(0)
    first, other, again = list(csv.DictReader(dest))
    assert first["grid"] == "a" and first["outer_at_entry"] == "1"
    assert first["first_l18_s"] == first["wait_l18_s"] == "0.21"
    assert first["first_l19_s"] == first["first_l20_s"] == "0.32"
    assert first["frames_at_l18"] == "2" and first["losses_l18"] == "1"
    assert other["grid"] == "b" and other["wait_l18_s"] == ""
    assert again["grid"] == "a" and again["wait_l18_s"] == "0.0"
