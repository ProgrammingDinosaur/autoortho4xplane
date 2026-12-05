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
    assert four and all(r.overrides == b0.FOUR_BROKERS and r.side == "B1" for r in four)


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
            processes=4, threads=120, teams=0):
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
        "counters": {"dds_direct_opens": direct, "native_teams_released": teams},
    }


def test_the_report_judges_the_plan_on_medians():
    results = [
        _result("cruise-cold", "B0", 100.0, kernel=40.0),
        _result("cruise-cold", "B0", 104.0, kernel=40.0),
        _result("cruise-cold", "B0", 300.0, kernel=40.0),  # an outlier the median ignores
        _result("cruise-cold", "B1", 60.0, kernel=15.0),
        _result("cruise-cold", "B1", 61.0, kernel=15.0),
        _result("cruise-cold", "diag-off", 60.0),
        _result("cruise-cached", "B0", 50.0, ws=2000e6, opens=100, direct=10),
        _result("cruise-cached", "B1", 20.0, ws=1000e6, opens=100, direct=90),
        _result("load", "B0", 30.0, wall=300.0),
        _result("load", "B1", 20.0, wall=280.0),
        _result("load", "B1-4brokers", 22.0, wall=270.0),
    ]
    summary = b0.summarize(results)
    assert summary[("cruise-cold", "B0")]["total CPU s"] == 104.0
    assert summary[("cruise-cold", "B0")]["runs"] == 3
    verdicts = {name.split(":")[0] + ":" + name.split(":")[1][:30]: passed
                for name, value, passed in b0.checks(summary)}
    by_start = lambda prefix: [p for n, p in verdicts.items() if n.startswith(prefix)]  # noqa: E731
    assert by_start("DoD 5") == [True, True]  # CPU down 41 %, kernel down 62 %
    assert by_start("DoD 6") == [True, True]  # 90 % direct; working set halved
    assert by_start("DoD 7") == [True]
    assert by_start("DoD 9") == [True]  # 60.5 against 60: under 1 %
    assert by_start("item 5") == [True]  # 280 s against 270 s: 3.7 %
    assert by_start("item 6") == [True]
    # The B0 cruise-cold runs are 200 % apart: step 0 fails for them.
    spread = [p for n, p in verdicts.items() if n.startswith("step 0") and "cruise-cold/B0" in n]
    assert spread == [False]


def test_list_prints_every_run(tmp_path, capsys):
    (tmp_path / "state.json").write_text(json.dumps({"runs": {"01-r1-load-B1": {"status": "done"}}}),
                                         encoding="utf-8")
    assert b0.main(["--bench", str(tmp_path), "--list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 25
    assert lines[0].startswith("01-r1-load-B1") and lines[0].rstrip().endswith("done")
