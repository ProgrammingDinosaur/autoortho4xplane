"""Functional checks of the offline experiment. No SDK replay or timing assertions."""
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import csv
import json
import os
from threading import Barrier
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from autoortho.photogrammetry import builder, fixtures, night, rocktree, scenery
from autoortho.photogrammetry.geo import Cell, below
from tools.photogrammetry import night_benchmark as bench, night_compare as visual, night_experiment as exp
from tools.photogrammetry.packet_fixture import city_blocks
from tools.photogrammetry.simulator import night_study as study
from tools.photogrammetry.simulator.__main__ import parse
from tools.photogrammetry.simulator.flight import HOTEL


def test_plan_is_loopback_only_and_reverses_every_case():
    seq = list(bench.schedule())
    assert seq[0] == ("smoke", "D", 0)
    for case in bench.CASES:
        order = [[arm for key, arm, phase in seq if phase == p and key == case] for p in (1, 2)]
        assert order[0] == order[1][::-1]
        assert {"A", "D", "off"} <= set(order[0])
    for case, arm, _ in seq:
        if arm == "A":
            continue  # CLI also requires a local original helper.
        args = parse(bench._inputs(case, arm, None))
        assert args.mode == "packets" and args.city_blocks and not args.window
        assert args.readiness == (case in ("district", "moving"))
        assert not args.shots and args.style == "night" and args.cadence == "fixed"
        assert args.mbps == 32 and args.level == 22 and args.ready_start


@pytest.mark.parametrize("options", ["--mode live --city-blocks", "--mode recorded --city-blocks",
                                    "--mode fixture", "--mode packets", "--mode packets --city-blocks --mesh-audit",
                                    "--mode packets --city-blocks --leftovers 7"])
def test_refuses_nonisolated_study(options):
    with pytest.raises(SystemExit):
        parse([*options.split(), "--night-study", "D"])


def test_ordinary_fixture_stays_identical_and_charted_case_keeps_its_geometry():
    here = Cell.at(*HOTEL)
    jpg = fixtures.boxes(here, 16)[0].jpeg
    for suffix in ("", "1", "13", "231", "3011", "30112", "301121"):
        args = here, suffix, jpg, 2240.
        original = city_blocks(*args, closeup=True)
        assert original == city_blocks(*args, closeup=True, charts=False)
        charted = city_blocks(*args, closeup=True, charts=True)
        assert charted != original
        left = list(rocktree.decode(original, 0, here))
        right = list(rocktree.decode(charted, 0, here))
        assert len(left) == len(right) > 0
        for old, new in zip(left, right):
            assert np.array_equal(old.xyz, new.xyz) and np.array_equal(old.faces, new.faces)
            assert old.jpeg == new.jpeg and not np.array_equal(old.uv, new.uv)
            assert 0 <= new.uv.min() <= new.uv.max() <= 1


def test_real_bake_and_instrumentation_on_one_synthetic_mesh(tmp_path):
    candidate = os.environ.get("AO_TEST_PHOTO_NIGHT")
    baseline = os.environ.get("AO_TEST_PHOTO_NIGHT_V5")
    if not candidate or not baseline:
        pytest.skip("Choose private original and candidate lighting helpers")
    origin = Cell.at(*HOTEL)
    p = city_blocks(origin, "", fixtures.boxes(origin, 16)[0].jpeg, 2240., charts=True, closeup=True)
    t = scenery.Terrain((2240.,)*225)
    results, keys = {}, set()
    original = night.LIBRARY
    for arm in exp.ARMS:
        root = tmp_path/arm/"xp"
        root.mkdir(parents=True)
        args = SimpleNamespace(centre=HOTEL, city_radius=0, mode="packets", city_blocks=True, night_study=arm,
                               night_reference=Path(baseline).parent if arm == "A" else None)
        study.prepare(root, args, Path(candidate).parent)
        with ExitStack() as stack:
            study.install(stack, root)
            result = builder.convert(origin, list(rocktree.decode(p, 0, origin)), t, 512, lighting=True)
        report = json.loads((root.parent/"lighting-result.json").read_bytes())
        assert report["conversions"] == 1 and not report["invalid"]
        assert (report["matched"] > 0) == (arm in "CD")
        assert bool(result.lit) == (arm != "off")
        row, = bench._rows(root.parent/"lighting.csv")
        assert int(row["emitted"]) == len(result.lit)
        keys.add(row["day_mesh"])
        results[arm] = result
        assert night.LIBRARY == original
    assert len(keys) == 1
    assert len({asset.dds for asset in results.values()}) == 1
    assert len({results[k].lit for k in "ABCD"}) == 4


def test_parallel_converters_publish_independent_complete_rows(tmp_path, monkeypatch):
    rendezvous = Barrier(4, timeout=4)

    def convert(cell, parts, terrain, size, **kwargs):
        rendezvous.wait()
        night.render(cell)
        rendezvous.wait()
        return SimpleNamespace(obj=b"mesh", triangles=cell.col, dds=bytes(size), lit=b"lit")

    def render(cell, *, stats):
        stats.update(matched_walls=cell.col, matched_buildings=1)
        return True

    monkeypatch.setattr(study, "read", lambda root: ("A", None))
    monkeypatch.setattr(builder, "convert", convert)
    monkeypatch.setattr(night, "render", render)
    with ExitStack() as stack:
        study.install(stack, tmp_path/"xp")
        with ThreadPoolExecutor(max_workers=4) as workers:
            tasks = [workers.submit(builder.convert, Cell(42, i), [None]*i, None, i*10)
                     for i in range(1, 5)]
            for task in tasks:
                task.result()
    rows = list(bench._rows(tmp_path/"lighting.csv"))
    assert len(rows) == 4 and len({r["grid"] for r in rows}) == 4
    assert len({r["lane"] for r in rows}) == 4
    for row in rows:
        assert float(row["thread_cpu_ms"]) >= 0
        assert int(row["end_ns"]) >= int(row["start_ns"])
        k = Cell.of(int(row["grid"], 16)).col
        assert k == int(row["parts"]) == int(row["walls"]) == int(row["triangles"])
        assert k*10 == int(row["atlas"]) == int(row["day"])
        assert int(row["emitted"]) == 3


def test_threshold_uses_a_full_second_not_one_visible_frame():
    rows = [dict(t=str(i/4), ready_pct=x) for i, x in enumerate(
        ["", 99, 97, 98, 40, 80, 80, 80, 80, 95, 96, 97])]
    assert bench.stable_threshold(rows, 80, 4) == 1.25
    assert bench.stable_threshold(rows, 95, 4) is None
    assert bench.stable_threshold(rows+[dict(t="3", ready_pct=95)], 95, 4) == 2.25


def test_visible_pixels_use_all_levels_and_rear_cells_from_geometry():
    near, far = Cell.at(*HOTEL), Cell.at(HOTEL[0]+.02, HOTEL[1])
    frames = [dict(cam_lat=near.lat, cam_lon=near.lon)]*4

    def row(grid, count, level):
        return dict(frame=2, grid=grid, pixels=count,
                    **{f"pixels{k}": count if level == k else 0 for k in range(16, 23)})
    points = [row(near.key, 50, 16), row(Cell.of(below(near.ident)[0]).key, 25, 18),
              row(far.key, 15, 19), row(far.key, 10, 22)]
    measured = bench.detail(points, frames, 1)
    assert measured["l18_2"] == 50 and measured["l19_2"] == 25
    assert measured["rear_pixels_2"] == 25 and measured["rear_l19_2"] == 100
    assert measured["l18_8"] is None


def test_only_identical_day_models_are_eligible_for_a_conversion_pair():
    def job(grid, digest, value):
        return dict(grid=grid, day_mesh=digest, atlas=1024, day=699192, convert_ms=value,
                    lookup_ms=.2, helper_ms=1, bc1_ms=1, emitted=40)
    a = [job(i, str(i), 100) for i in range(7)]
    b = [job(i, str(i), 105) for i in range(6)] + [job(6, "different", 500)]
    values = bench.conversion_pair(a, b, 1024)
    assert values["shared"] == 6 and values["gate"] == "review"
    assert values["paired_delta_ms"] == 5
    assert bench.conversion_pair(a*8, b[:1]*8, 1024)["gate"] == "unmeasured"
    assert bench.conversion_pair(a, b, 2048)["median_change_pct"] is None


def test_one_chart_is_counted_at_its_encoded_size_including_old_recordings():
    row = dict(grid="1", day_mesh="day", atlas="2048", day="699192")
    assert bench.texture_tier(row) == 1024
    assert not bench._group([row], 2048)
    assert bench._group([row], 1024)["1", "day"] == [row]
    for bad in (dict(row, day="800000"), dict(row, atlas="512")):
        with pytest.raises(ValueError):
            bench.texture_tier(bad)


def test_reports_data_loss_and_fails_a_moved_camera():
    left = dict(case="district", fingerprint="same", round=1, t80=3., t95=4.)
    for t in (2, 4, 8):
        for band in ("", "rear_"):
            for n in (18, 19):
                left[f"{band}l{n}_{t}"] = 30.
    right = dict(left, t80=3.25, t95=None, l18_2=28., rear_l19_8=27.9)
    loss = bench.compare(left, right)
    assert set(loss["review"].split()) == {"t95", "rear_l19_8"}
    assert loss["t95_state"] == "base only"
    assert bench.compare(right, right)["t95_state"] == "neither"
    with pytest.raises(ValueError):
        bench.compare(left, dict(right, fingerprint="changed"))


def test_detects_light_outside_a_surface_and_changed_ids(tmp_path):
    grid = np.array([[1, 0]], "u2")
    image = np.zeros((1, 2, 3), "u1")
    for style in ("ambient", "night"):
        Image.fromarray(grid).save(tmp_path/f"{style}-ids.png")
        Image.fromarray(image).save(tmp_path/f"{style}-exact.png")
    visual._diagnostics(tmp_path)
    image[0, 1] = 4
    Image.fromarray(image).save(tmp_path/"night-exact.png")
    with pytest.raises(ValueError, match="Background"):
        visual._diagnostics(tmp_path)
    Image.fromarray(grid[:, ::-1]).save(tmp_path/"night-ids.png")
    with pytest.raises(ValueError, match="IDs"):
        visual._diagnostics(tmp_path)


def test_signed_interaction_does_not_wrap_unsigned_channels():
    over = np.array([[[255, 254, 253]]], dtype="i2")
    frames = dict(A=over, B=over*0, C=over*0, D=over)
    delta = list(visual._effects(frames, np.array([[True]])))
    assert delta[-1]["mean_absolute"] == 510 and delta[0]["mean_signed"] == -254


def test_balanced_image_effects_do_not_give_extra_weight_to_extra_angles():
    rows = [dict(city=c, effect="C-A", fraction_12=f, mean_absolute=f, mean_signed=f)
            for c, f in [("one", 1.), ("one", 1.), ("two", 0.)]]
    result = list(visual._balanced(rows))
    assert len(result) == 3
    assert all(r["mean"] == .5 and r["lower_95"] is None for r in result)
    rows.extend(dict(rows[0], city=str(i)) for i in range(4))
    measured = list(visual._balanced(rows))
    assert all(r["cities"] == 6 and r["views"] == 7 and r["lower_95"] <= r["mean"] <= r["upper_95"]
               for r in measured)


def test_frame_measurement_stays_separate_from_coverage_and_checks_clock(tmp_path):
    meta = dict(fps=2, night_study=dict(arm="D", helper="sample", context="index"),
                night_result=dict(arm="D", invalid=0, conversions=1, matched=1, emitted=1, worker_peak_bytes=200),
                loopback=dict(charts=True), mode="packets", style="night", pressure="quiet", settings={},
                invalid_models=0, duplicate_frames=0, sdk=dict(errors=0), worker=dict(errors=0),
                wire_check=dict(first_frame=0), warmup=0., target_seconds=1, size=[640, 360],
                terrain_sha256="test", loading_s=0., code="local", native="test")
    (tmp_path/"summary.json").write_text(json.dumps(meta))
    bench._write(tmp_path/"lighting.csv", [dict(arm="D", day_mesh="test", atlas=512)])
    frames = [dict.fromkeys(bench.COLUMNS, 0) for _ in range(2)]
    for i, frame in enumerate(frames):
        frame.update(frame=i, t=i/2, resident_bytes=300, source_bytes=250, requests=1, frame_ms=10,
                     loop_ms=.05, photo_cpu_ms=.3, photo_gpu_ms=.1, upload_cpu_ms=.2, upload_gpu_ms=.2)
    bench._write(tmp_path/"frames.csv", frames)
    data, _ = bench.measure(tmp_path, "frames", 1, "D")
    assert data["frame_ms_n"] == 2 and data["frame_ms_p99"] == 10
    assert "t95" not in data
    other = dict(data, frame_ms_p95=10.3, loop_ms_mean=.16)
    assert set(bench.compare(data, other)["review"].split()) == {"loop_ms_mean", "frame_ms_p95"}
    frames[1]["t"] = .8
    with (tmp_path/"frames.csv").open("w", newline="", encoding="utf-8") as stream:
        w = csv.DictWriter(stream, fieldnames=list(frames[0]))
        w.writeheader()
        w.writerows(frames)
    with pytest.raises(ValueError, match="Unusable"):
        bench.measure(tmp_path, "frames", 1, "D")
