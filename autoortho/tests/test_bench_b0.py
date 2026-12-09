"""Performance plan, step 0: cutting scenarios and the B0 run protocol
(tools/bench/cut_trace.py and tools/bench/b0.py)."""

import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "tools", "bench"))

import b0  # noqa: E402
import cut_trace  # noqa: E402


def _open(t, fh, path="/textures/1_2_BI16.dds"):
    return {"t": t, "op": "open", "path": path, "fh": fh}


def _read(t, fh, path="/textures/1_2_BI16.dds"):
    return {"t": t, "op": "read", "path": path, "fh": fh, "offset": 0, "length": 128}


def _release(t, fh, path="/textures/1_2_BI16.dds", **extra):
    return dict({"t": t, "op": "release", "path": path, "fh": fh}, **extra)


def test_a_window_keeps_whole_files_opened_in_it_and_drops_earlier_ones():
    events = [
        {"t": 5.0, "op": "pos", "lat": 1.0, "lon": 2.0, "agl_m": 9000.0, "hdg": 90.0, "gs": 170.0},
        _open(8.0, 1), _read(9.0, 1), _read(10.5, 1), _release(11.0, 1),  # opened before
        {"t": 10.2, "op": "pos", "lat": 1.1, "lon": 2.0, "agl_m": 9000.0, "hdg": 90.0, "gs": 170.0},
        _open(15.0, 2), _read(15.5, 2), _release(21.0, 2, levels=[2]),  # released after the end
        {"t": 16.0, "op": "getattr", "path": "/textures/3_4_BI16.dds"},
        _open(19.0, 3), _read(30.0, 3), _release(40.0, 3),  # reads past the tail
        _open(25.0, 4),  # opened after the window
    ]
    out, counts = cut_trace.cut(events, start=10.0, end=20.0, tail=5.0)
    ops = [(e["t"], e["op"], e.get("fh")) for e in out]
    assert ops == [
        (0.0, "pos", None),  # the last position before the window, at its start
        (0.2, "pos", None),
        (5.0, "open", 2), (5.5, "read", 2), (6.0, "getattr", None),
        (9.0, "open", 3), (11.0, "release", 2),
    ]
    assert out[-1]["levels"] == [2]
    assert counts == {"opens": 2, "dropped_before": 2, "dropped_late": 2, "positions": 2}


def test_a_handle_reused_after_a_release_starts_a_new_file():
    events = [_open(1.0, 7), _release(2.0, 7), _open(12.0, 7), _read(13.0, 7), _release(14.0, 7)]
    out, counts = cut_trace.cut(events, start=10.0, end=20.0)
    assert [(e["t"], e["op"]) for e in out] == [(2.0, "open"), (3.0, "read"), (4.0, "release")]
    assert counts["dropped_before"] == 0


def test_the_protocol_alternates_sides_and_reuses_the_cold_cache():
    runs = b0.protocol(rounds=3)
    assert len(runs) == 3 * 8 + 1
    assert len({r.id for r in runs}) == len(runs)
    first = [r for r in runs if r.id.split("-")[1] == "r1"]
    assert [(r.scenario, r.label) for r in first] == [
        ("load", "B1"), ("load", "B0"), ("load", "B1-4brokers"),
        ("cruise-cold", "B1"), ("cruise-cold", "B0"), ("cruise-cold", "diag-off"),
        ("cruise-cached", "B1"), ("cruise-cached", "B0"),
    ]
    second = [r for r in runs if r.id.split("-")[1] == "r2"]
    assert [r.side for r in second if r.scenario == "load" and r.label in ("B0", "B1")] == ["B0", "B1"]
    for cached in (r for r in runs if r.scenario == "cruise-cached"):
        cold = [r for r in runs if r.scenario == "cruise-cold" and r.cache == cached.cache]
        assert len(cold) == 1 and cold[0].side == cached.side and cold[0].fresh
        assert not cached.fresh and runs.index(cold[0]) < runs.index(cached)
    assert all(r.fresh for r in runs if r.scenario != "cruise-cached")
    assert [r for r in runs if r.profile] == [runs[-1]]
    assert runs[-1].side == "B1" and runs[-1].scenario == "cruise-cold"
    four = [r for r in runs if r.label == "B1-4brokers"]
    assert four and all(r.overrides == {**b0.B1_DEFAULTS, **b0.FOUR_BROKERS} and r.side == "B1"
                        for r in four)
    # B1 runs at the packaged wait policy whatever the user's config says; B0 has none.
    assert all(r.overrides.items() >= b0.B1_DEFAULTS.items() for r in runs if r.side == "B1")
    assert all(r.overrides == {} for r in runs if r.side == "B0")


def test_the_run_config_changes_the_cache_and_the_run_settings_only():
    template = "\n".join([
        "[paths]", "cache_dir = D:/old", "", "[autoortho]", "max_zoom = 17",
        "# provider_broker_autoscale = True", "", "[diagnostics]", "# performance_profiling = True", "",
    ])
    text = b0.run_config(template, "D:\\bench\\caches\\x", {
        **b0.FOUR_BROKERS, **b0.DIAG_OFF, ("newsection", "flag"): "1",
    })
    assert b0.get_option(text, "paths", "cache_dir") == "D:/bench/caches/x"
    assert b0.get_option(text, "autoortho", "max_zoom") == "17"
    assert b0.get_option(text, "autoortho", "provider_broker_autoscale") == "False"
    assert b0.get_option(text, "autoortho", "provider_broker_processes") == "4"
    assert b0.get_option(text, "diagnostics", "performance_profiling") == "False"
    assert b0.get_option(text, "newsection", "flag") == "1"
    assert "# provider_broker_autoscale" not in text
    # The added key lands inside its section, before the next one.
    lines = text.splitlines()
    assert lines.index("provider_broker_processes = 4") < lines.index("[diagnostics]")


def _result(scenario, label, cpu, kernel=10.0, ws=1000e6, wall=100.0, opens=100, direct=80,
            processes=4, threads=120, teams=0, exact=900, lower=100, real=50, standin=50,
            native=0):
    procs = [
        {"role": "mount-worker", "cpu_s": cpu * 0.8, "kernel_s": kernel,
         "working_set_median": ws, "read_bytes": 0, "write_bytes": 0},
        {"role": "parent", "cpu_s": cpu * 0.1, "kernel_s": 0, "working_set_median": 100e6,
         "read_bytes": 0, "write_bytes": 0},
        {"role": "broker", "cpu_s": cpu * 0.1, "kernel_s": 0, "working_set_median": 100e6,
         "read_bytes": 0, "write_bytes": 0},
    ]
    return {
        "scenario": scenario, "label": label, "wall_s": wall, "failed": None,
        "reads": {"opens": opens, "reads": 10, "errors": 0, "read_ms_p50": 1,
                  "read_ms_p95": 2, "read_ms_max": 3},
        "resources": {"total_cpu_s": cpu, "total_kernel_s": kernel, "total_working_set_median": ws,
                      "total_working_set_peak": ws, "process_count_peak": processes,
                      "threads_total_median": threads, "processes": procs},
        "counters": {"dds_direct_opens": direct, "native_teams_released": teams,
                     "mm0_served_exact_bytes": exact, "mm0_served_lower_zl_bytes": lower,
                     "mm0_served_missing_bytes": 0, "mm0_served_unknown_bytes": 0,
                     "near_reads_real": real, "near_reads_standin": standin,
                     "dds_native_reads": native},
    }


def _verdicts(results):
    return {name: (value, verdict) for name, value, verdict in b0.checks(b0.summarize(results))}


def _find(verdicts, prefix):
    return [v for name, v in verdicts.items() if name.startswith(prefix)]


def test_three_runs_are_judged_on_their_median():
    results = [
        _result("cruise-cold", "B0", 100.0, kernel=40.0),
        _result("cruise-cold", "B0", 104.0, kernel=40.0),
        _result("cruise-cold", "B0", 300.0, kernel=40.0),  # an outlier the median ignores
        _result("cruise-cold", "B1", 60.0, kernel=15.0),
        _result("cruise-cold", "B1", 61.0, kernel=15.0),
        _result("cruise-cold", "B1", 62.0, kernel=15.0),
    ]
    summary = b0.summarize(results)
    assert summary[("cruise-cold", "B0")]["median"]["total CPU s"] == 104.0
    assert summary[("cruise-cold", "B0")]["bounds"]["total CPU s"] == (104.0, 104.0)
    verdicts = _verdicts(results)
    cpu, kernel = _find(verdicts, "DoD 5")
    assert cpu[1] == "pass" and abs(cpu[0] - (1 - 61.0 / 104.0)) < 1e-9
    assert kernel[1] == "pass"
    # B0's runs are 200 % apart: step 0 fails for them.
    assert [v[1] for n, v in verdicts.items() if n.startswith("step 0: cruise-cold/B0")] == ["fail"]


def test_two_runs_decide_a_check_only_when_their_range_cannot_change_it():
    # Two runs a side: the median of three will lie between them.
    decided = [
        _result("cruise-cold", "B0", 100.0), _result("cruise-cold", "B0", 102.0),
        _result("cruise-cold", "B1", 60.0), _result("cruise-cold", "B1", 64.0),
    ]
    assert _find(_verdicts(decided), "DoD 5: cruise-cold total")[0][1] == "pass"
    # 30 % down is inside the range: 1 - 72/100 = 28 %, 1 - 68/102 = 33 %.
    straddling = [
        _result("cruise-cold", "B0", 100.0), _result("cruise-cold", "B0", 102.0),
        _result("cruise-cold", "B1", 68.0), _result("cruise-cold", "B1", 72.0),
    ]
    assert _find(_verdicts(straddling), "DoD 5: cruise-cold total")[0][1] == "open"
    # Far off the mark on every corner: decided as a failure.
    failing = [
        _result("cruise-cold", "B0", 100.0), _result("cruise-cold", "B0", 102.0),
        _result("cruise-cold", "B1", 95.0), _result("cruise-cold", "B1", 99.0),
    ]
    assert _find(_verdicts(failing), "DoD 5: cruise-cold total")[0][1] == "fail"
    # One run says nothing about where the median will end.
    single = [_result("cruise-cold", "B0", 100.0), _result("cruise-cold", "B1", 10.0)]
    assert _find(_verdicts(single), "DoD 5: cruise-cold total")[0][1] == "open"


def test_the_other_checks_of_the_definition_of_done_and_the_gates():
    results = []
    for _ in range(3):
        results += [
            _result("cruise-cold", "B0", 100.0, kernel=40.0),
            _result("cruise-cold", "B1", 60.0, kernel=15.0, processes=4, threads=140),
            _result("cruise-cold", "diag-off", 59.7),
            _result("cruise-cached", "B0", 50.0, ws=2000e6, direct=10),
            _result("cruise-cached", "B1", 20.0, ws=1000e6, direct=90),
            _result("load", "B0", 30.0, wall=300.0),
            _result("load", "B1", 20.0, wall=280.0),
            _result("load", "B1-4brokers", 22.0, wall=270.0),
        ]
    verdicts = _verdicts(results)
    assert [v[1] for v in _find(verdicts, "DoD 6")] == ["pass", "pass"]  # 90 % direct; WS halved
    assert [v[1] for v in _find(verdicts, "DoD 7")] == ["pass"]
    assert [v[1] for v in _find(verdicts, "DoD 8")] == ["pass", "pass", "pass"]  # 4, 140, 100 MB
    assert [v[1] for v in _find(verdicts, "DoD 9")] == ["pass"]  # 60 against 59.7: 0.5 %
    assert [v[1] for v in _find(verdicts, "item 5")] == ["pass"]  # 280 s against 270 s: 3.7 %
    assert [v[1] for v in _find(verdicts, "item 6")] == ["pass"]
    assert all(v[1] != "open" for v in verdicts.values())


def test_imagery_quality_is_no_lower_than_b0():
    results = []
    for _ in range(3):
        results += [
            _result("cruise-cold", "B0", 100.0, exact=800, lower=200, real=60, standin=40),
            _result("cruise-cold", "B1", 60.0, exact=900, lower=100, real=50, standin=50),
        ]
    verdicts = _verdicts(results)
    mm0, near = _find(verdicts, "DoD 10: cruise-cold")
    assert mm0[1] == "pass" and abs(mm0[0] - 0.1) < 1e-9  # 90 % exact against 80 %
    assert near == (10, "fail")  # 50 stand-ins against 40
    # No near reads at all on either side: nothing to judge.
    quiet = [_result("load", side, 10.0, real=0, standin=0) for side in ("B0", "B1") for _ in range(3)]
    assert not _find(_verdicts(quiet), "DoD 10: load near")


def test_near_reads_native_code_answered_do_not_count_against_b1():
    # B1 at `balanced`, 2026-12-07: as many stand-ins as B0, and half of B0's
    # real reads answered natively, where they are not counted.
    cold = [_result("cruise-cold", "B0", 10.0, real=237, standin=114) for _ in range(3)]
    cold += [_result("cruise-cold", "B1", 10.0, real=111, standin=114, native=586) for _ in range(3)]
    assert _find(_verdicts(cold), "DoD 10: cruise-cold near") == [(0, "pass")]
    # Warm cache: every near read native, none counted at all.
    cached = [_result("cruise-cached", "B0", 10.0, real=236, standin=113) for _ in range(3)]
    cached += [_result("cruise-cached", "B1", 10.0, real=0, standin=0, native=15000) for _ in range(3)]
    assert _find(_verdicts(cached), "DoD 10: cruise-cached near") == [(-113, "pass")]


def test_sections_pick_the_next_unfinished_round():
    runs = b0.protocol()
    assert sorted({r.section for r in runs}) == [1, 2, 3, 4]
    assert sum(r.minutes for r in runs if r.section == 1) == 3 * 3 + 5 * 21
    done = {r.id for r in runs if r.section == 1}
    nxt = b0.pick(runs, done, sections=1)
    assert {r.section for r in nxt} == {2} and len(nxt) == 8
    assert {r.section for r in b0.pick(runs, done, sections=2)} == {2, 3}
    assert len(b0.pick(runs, set())) == 25
    only_b1 = b0.pick(runs, set(), sides={"B1"})
    assert only_b1 and all(r.side == "B1" for r in only_b1)


def test_a_stop_file_ends_the_sequence_at_the_next_run(tmp_path):
    config = tmp_path / "config"
    config.write_text("[paths]\ncache_dir = x\n", encoding="utf-8")
    bench = b0.Bench(str(tmp_path), {"config": str(config)})
    ran = []

    def fake_run_one(run):
        ran.append(run.id)
        (tmp_path / b0.STOP_FILE).write_text("", encoding="utf-8")
        return {"status": "done", "minutes": 1.0}

    bench.run_one = fake_run_one
    runs = b0.protocol()
    assert bench.run_sequence(runs) == 0
    assert ran == [runs[0].id]
    assert not (tmp_path / b0.STOP_FILE).exists()
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["runs"][runs[0].id]["status"] == "done"
    # Run again: the finished run is skipped.
    assert bench.run_sequence(runs) == 0
    assert ran == [runs[0].id, runs[1].id]


def test_runs_finished_with_other_settings_are_run_again_and_kept(tmp_path):
    config = tmp_path / "config"
    config.write_text("[paths]\ncache_dir = x\n", encoding="utf-8")
    runs = b0.protocol()
    b1_load, b0_load = runs[0], runs[1]
    assert (b1_load.side, b0_load.side) == ("B1", "B0")
    # Before settings were recorded: B0's run changed none, B1's lacked the wait policy.
    (tmp_path / "state.json").write_text(json.dumps({"runs": {
        b1_load.id: {"status": "done", "result": "smooth.json"},
        b0_load.id: {"status": "done", "result": "b0.json"},
    }}), encoding="utf-8")
    bench = b0.Bench(str(tmp_path), {"config": str(config)})
    ran = []

    def fake_run_one(run):
        ran.append(run.id)
        (tmp_path / b0.STOP_FILE).write_text("", encoding="utf-8")
        return {"status": "done", "minutes": 1.0, "result": "balanced.json"}

    bench.run_one = fake_run_one
    assert bench.run_sequence(runs) == 0
    assert ran == [b1_load.id]  # B0's run is skipped, the next one stopped by the file
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["superseded"] == [{"status": "done", "result": "smooth.json", "id": b1_load.id}]
    assert state["runs"][b1_load.id]["settings"] == ["streaming.texture_wait_policy=balanced"]
    kept, other = b0.counted(state, runs)
    assert [rid for rid, _ in kept] == [b1_load.id, b0_load.id] and other == []
    state["runs"][b1_load.id]["settings"] = []
    assert b0.counted(state, runs)[1] == [b1_load.id]


def test_other_load_during_a_run_leaves_out_the_app_and_the_harness(tmp_path):
    result = tmp_path / "run.json"
    result.write_text(json.dumps({"resources": {"total_cpu_s": 100.0}, "harness_cpu_s": 10.0}),
                      encoding="utf-8")
    assert b0.other_cores(str(result), busy_s=230.0, wall_s=100.0) == 1.2
    assert b0.other_cores(str(result), busy_s=90.0, wall_s=100.0) == 0.0
    assert b0.other_cores(str(tmp_path / "missing.json"), 1.0, 1.0) is None


def test_the_placeholder_is_not_taken_for_the_mount(tmp_path):
    (tmp_path / "Earth nav data").mkdir()
    assert b0.mounted(str(tmp_path))  # what the mounted scenery root shows
    (tmp_path / ".AO_PLACEHOLDER").write_text("", encoding="utf-8")
    assert not b0.mounted(str(tmp_path))  # the placeholder left after a stop
    assert not b0.mounted(str(tmp_path / "missing"))


def test_list_prints_every_run_by_section(tmp_path, capsys):
    (tmp_path / "state.json").write_text(json.dumps({"runs": {
        "01-r1-load-B1": {"status": "done", "settings": ["streaming.texture_wait_policy=balanced"]},
        "02-r1-load-B0": {"status": "done"},
        "03-r1-load-B1-4brokers": {"status": "done"},
    }}), encoding="utf-8")
    assert b0.main(["--bench", str(tmp_path), "--list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 25 + 4
    assert lines[0].startswith("section 1: 8 runs") and "(6 left)" in lines[0]
    assert "01-r1-load-B1" in lines[1] and lines[1].rstrip().endswith("done")
    assert lines[2].rstrip().endswith("done")
    assert lines[3].rstrip().endswith("redo (other settings)")
