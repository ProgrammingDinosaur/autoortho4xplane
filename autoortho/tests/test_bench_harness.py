"""OrthoStreamXP gap plan, the harness: the replay's phase and level splits,
its per-operation file, the app's settings and STATS in the result, and the
sampler's windows, timeline and thread census (tools/bench/replay.py and
tools/bench/sampler.py). Plain temporary files and synthetic samples only."""

import gzip
import os
import sys
import threading
import time
from collections import Counter

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "tools", "bench"))

import replay  # noqa: E402
import sampler as sampler_module  # noqa: E402
import scorecard  # noqa: E402
from sampler import ProcessTreeSampler, thread_group  # noqa: E402

SIZE_4096_BC1 = 11184952
TEXTURE = "/textures/1_2_BI16.dds"


def _texture_file(tmp_path, name="1_2_BI16.dds", size=SIZE_4096_BC1):
    (tmp_path / "textures").mkdir(exist_ok=True)
    with open(tmp_path / "textures" / name, "wb") as handle:
        handle.truncate(size)


def _flight_events():
    """Two opens that read on the loading screen and in flight, one that
    does not, and a .ter open the root lacks."""
    levels = scorecard.dds_levels(SIZE_4096_BC1)
    return [
        {"t": 0.0, "op": "open", "path": TEXTURE, "fh": 1, "size": SIZE_4096_BC1},
        {"t": 0.01, "op": "read", "path": TEXTURE, "fh": 1, "offset": 0, "length": 65536},
        {"t": 0.02, "op": "read", "path": TEXTURE, "fh": 1, "offset": levels[4].startpos,
         "length": 4096},
        {"t": 0.03, "op": "release", "path": TEXTURE, "fh": 1},
        {"t": 0.05, "op": "pos", "lat": 20.6, "lon": -100.2, "agl_m": 0.0, "hdg": 96.0,
         "gs": 0.0},
        {"t": 0.06, "op": "open", "path": "/terrain/missing.ter", "fh": 9},
        {"t": 0.06, "op": "open", "path": TEXTURE, "fh": 2, "size": SIZE_4096_BC1},
        {"t": 0.07, "op": "read", "path": TEXTURE, "fh": 2, "offset": levels[2].startpos,
         "length": 65536},
        {"t": 0.08, "op": "release", "path": TEXTURE, "fh": 2},
        {"t": 0.09, "op": "open", "path": TEXTURE, "fh": 3},
        {"t": 0.10, "op": "release", "path": TEXTURE, "fh": 3},
    ]


def test_replay_splits_reads_waits_and_opens_at_the_first_position(tmp_path):
    _texture_file(tmp_path)
    replayer = replay.Replayer(str(tmp_path), _flight_events(), threads=2)
    assert replayer.boundary == 0.05
    replayer.run()
    summary = replayer.summary()
    loading, flight = summary["by_phase"]["loading"], summary["by_phase"]["flight"]
    assert summary["boundary_s"] == 0.05
    assert (loading["reads"], flight["reads"]) == (2, 1)
    assert loading["reads"] + flight["reads"] == summary["reads"]
    assert abs(loading["read_ms_total"] + flight["read_ms_total"] - summary["read_ms_total"]) < 0.2
    assert loading["bytes_read"] + flight["bytes_read"] == summary["bytes_read"]
    for row in (loading, flight):
        assert row["read_ms_p50"] <= row["read_ms_p95"] <= row["read_ms_p99"] <= row["read_ms_max"]
        assert row["over_6s"] == 0 and row["over_10ms"] <= row["reads"]
    # The header chunk and level 4 on the loading screen, level 2 in flight.
    assert list(summary["by_level"]["loading"]) == ["hdr", "4"]
    assert list(summary["by_level"]["flight"]) == ["2"]
    assert summary["by_level"]["flight"]["2"]["reads"] == 1
    opens = summary["open_times_by_phase"]
    assert opens["loading"]["read"]["count"] == 1 and opens["loading"]["unread"]["count"] == 0
    assert opens["flight"]["read"]["count"] == 1 and opens["flight"]["unread"]["count"] == 1
    whole = summary["open_times"]["read"]
    assert whole["count"] == 2 and whole["open_ms_p50"] <= whole["open_ms_p99"] <= whole["open_ms_max"]
    assert whole["close_ms_max"] is not None
    # Every operation's lag behind the timeline, split as the reads are.
    lag = summary["harness_lag"]
    assert lag["ops"] == len(replayer.ops) == loading["ops"] + flight["ops"]
    assert 0 <= lag["lag_ms_p50"] <= lag["lag_ms_max"]
    assert summary["scenery_errors"] == 1


def test_a_trace_without_positions_is_all_loading(tmp_path):
    _texture_file(tmp_path)
    events = [e for e in _flight_events() if e["op"] != "pos"]
    replayer = replay.Replayer(str(tmp_path), events, threads=2)
    assert replayer.boundary is None
    replayer.run()
    summary = replayer.summary()
    assert summary["by_phase"]["flight"]["reads"] == 0
    assert summary["by_phase"]["flight"]["read_ms_p95"] is None
    assert summary["by_phase"]["loading"]["reads"] == summary["reads"] == 3
    assert summary["by_level"]["flight"] == {}


def test_the_per_operation_file_holds_every_open_read_and_close(tmp_path):
    _texture_file(tmp_path)
    replayer = replay.Replayer(str(tmp_path), _flight_events(), threads=2)
    replayer.run()
    path = tmp_path / "run.ops.csv.gz"
    assert replayer.write_ops(str(path)) == len(replayer.ops)
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        assert handle.readline().strip().split(",") == list(replay.OPS_COLUMNS)
    rows = scorecard.read_ops(str(path))
    assert Counter(r["kind"] for r in rows) == {"open": 4, "read": 3, "close": 3}
    assert [r["start"] for r in rows] == sorted(r["start"] for r in rows)
    assert all(r["lag_ms"] >= 0 and r["ms"] >= 0 for r in rows)
    failed = [r for r in rows if r["err"]]
    assert [(r["kind"], r["path"]) for r in failed] == [("open", "/terrain/missing.ter")]
    opens = {r["open_id"] for r in rows if r["kind"] == "open"}
    assert len(opens) == 4
    assert {r["open_id"] for r in rows if r["kind"] == "read"} <= opens
    closes = sorted((r["t"], r["read"]) for r in rows if r["kind"] == "close")
    assert closes == [(0.03, 1), (0.08, 1), (0.1, 0)]
    reads = sorted((r["t"], r["offset"], r["length"]) for r in rows if r["kind"] == "read")
    assert reads[0] == (0.01, 0, 65536)


def test_the_app_settings_come_from_the_home_the_log_names(tmp_path):
    home = tmp_path / "home"
    logs = home / ".autoortho-data" / "logs"
    logs.mkdir(parents=True)
    (home / ".autoortho").write_text(
        "[general]\nfile_log_level = INFO\n"
        "[autoortho]\nmax_zoom = 17\n# max_zoom_mode = dynamic\n"
        "[streaming]\nbuild_ahead_levels = False\n"
        "[cache]\nfile_cache_size = 30\nprovider_api_key = secret\n"
        "[simbrief]\nuserid = 12345\n", encoding="utf-8")
    assert replay.app_home_from_log(str(logs / "autoortho.log")) == str(home)
    assert replay.app_home_from_log(str(tmp_path / "runs" / "no-autoortho.log")) is None
    assert replay.app_home_from_log(None) is None
    settings, detail = replay.read_app_settings(str(home))
    source = detail["source"]
    assert settings["autoortho.max_zoom"] == "17" and source["autoortho.max_zoom"] == "config"
    assert settings["streaming.build_ahead_levels"] == "False"
    assert settings["general.file_log_level"] == "INFO"
    # A commented line is not a setting: the packaged default holds.
    assert settings["autoortho.max_zoom_mode"] == "fixed"
    assert source["autoortho.max_zoom_mode"] == "default"
    assert settings["streaming.texture_wait_policy"] == "balanced"
    # Sized from the PC at start when the config leaves it: not known here.
    assert settings["cache.cache_mem_limit"] is None
    assert "PC" in source["cache.cache_mem_limit"]
    assert set(settings) == {f"{s}.{k}" for s, k in replay.APP_SETTING_KEYS}
    assert "cache.provider_api_key" not in detail["explicit"]
    assert not any(name.startswith("simbrief.") for name in detail["explicit"])
    assert replay.config_log_level(str(home)) == "INFO"
    assert replay.read_app_settings(None) == (None, None)
    missing, why = replay.read_app_settings(str(tmp_path / "nowhere"))
    assert missing is None and "error" in why


def test_the_packaged_defaults_are_read_without_importing_the_config():
    defaults = replay.packaged_defaults()
    assert defaults[("streaming", "native_open")] == "True"
    assert defaults[("cache", "file_cache_size")] == "30"
    assert ("cache", "cache_mem_limit") in replay.hardware_sized_keys()


def test_every_counter_changes_and_the_stats_drop_the_broker_tokens():
    before = {"chunk_hit": 10, "bytes_dl_live": 5, "proc_mem_mb:12": 100, "flag": True,
              "broker_routing": {"tokens": ["x"], "generation": 1}}
    after = {"chunk_hit": 25, "bytes_dl_live": 5, "dl_count_prefetch": 7, "proc_mem_mb:12": 300,
             "flag": False, "name": "x", "broker_routing": {"tokens": ["y"], "generation": 2}}
    assert replay.all_counter_deltas(before, after) == {
        "bytes_dl_live": 0, "chunk_hit": 15, "dl_count_prefetch": 7}
    kept = replay.storable_stats(after)
    assert "broker_routing" not in kept and kept["proc_mem_mb:12"] == 300


def test_the_app_environment_keeps_the_ao_variables(monkeypatch):
    monkeypatch.setenv("AO_DOWNLOADER", "in_process")
    env = replay.app_environment(os.getpid())
    assert env["AO_DOWNLOADER"] == "in_process"
    assert all(name.startswith("AO_") for name in env)
    assert replay.app_environment(None) is None


def test_the_app_environment_does_not_keep_the_broker_token(monkeypatch):
    monkeypatch.setenv("AO_HTTP2_BROKER_TOKEN", "not-to-be-kept")
    env = replay.app_environment(os.getpid())
    assert env["AO_HTTP2_BROKER_TOKEN"] == "(set)"
    assert "not-to-be-kept" not in str(env)


# ----------------------------------------------------------------- sampler


def _sample(t, user, kernel=0.0, ws=100, read=0, write=0, faults=0):
    return {"t": t, "user_s": user, "kernel_s": kernel, "working_set": ws, "private": ws,
            "threads": 4, "read_bytes": read, "write_bytes": write, "read_count": 0,
            "write_count": 0, "other_count": 0, "other_bytes": 0, "page_faults": faults,
            "ctx_switches": 0}


def _synthetic_sampler():
    sampler = ProcessTreeSampler(os.getpid(), interval=1.0)
    sampler._preexisting = {1}
    sampler._roles = {1: "parent", 2: "mount-worker", 3: "broker"}
    sampler.samples = {
        # Attached: counts from its first sample.
        1: [_sample(0.0, 100.0, 50.0, ws=1000, faults=10), _sample(1.0, 101.0, 50.5, ws=1000,
            faults=15), _sample(2.0, 103.0, 51.0, ws=1200, faults=40),
            _sample(3.0, 104.0, 52.0, ws=1100, faults=41)],
        # Started during the loading screen: from zero.
        2: [_sample(1.0, 2.0, 1.0, ws=500, write=1000), _sample(2.0, 6.0, 2.0, ws=700,
            write=5000), _sample(3.0, 9.0, 4.0, ws=600, write=9000)],
        # Started in flight.
        3: [_sample(3.0, 0.5, 0.25, ws=50)],
    }
    return sampler


def test_the_phases_of_the_sampler_add_up_to_the_run():
    sampler = _synthetic_sampler()
    whole = sampler.summary()
    loading, flight = sampler.summary(until=1.5), sampler.summary(since=1.5)
    assert {p["pid"] for p in loading["processes"]} == {1, 2}  # 3 not started yet
    for name in ("total_cpu_s", "total_user_s", "total_kernel_s", "total_page_faults",
                 "total_write_bytes"):
        assert loading[name] + flight[name] == pytest.approx(whole[name])
    assert loading["by_role"]["mount-worker"]["write_bytes"] == 1000
    assert flight["by_role"]["mount-worker"]["write_bytes"] == 8000
    assert whole["by_role"]["parent"]["page_faults"] == 31
    assert whole["by_role"]["broker"]["cpu_s"] == 0.75
    # The memory of all processes per pass, not a sum of per-process peaks.
    assert loading["total_working_set_peak"] == 1500
    assert whole["total_working_set_peak"] == 1900 and whole["total_working_set_median"] == 1625
    assert loading["window_s"] == 1.5 and flight["window_s"] == 1.5
    alive = {p["pid"]: p["alive_at_end"] for p in loading["processes"]}
    assert alive == {1: True, 2: True}


def test_the_timeline_gives_cumulative_cpu_and_memory_per_role_every_step():
    sampler = _synthetic_sampler()
    steps = sampler.timeline(step=2.0)
    assert [s["t"] for s in steps] == [2.0, 3.0]
    first, last = steps
    assert first["roles"]["parent"]["user_s"] == 3.0
    assert first["roles"]["mount-worker"]["write_bytes"] == 5000
    assert first["working_set_total"] == 1900 and first["working_set_peak"] == 1900
    assert "broker" not in first["roles"]
    assert last["roles"]["broker"]["working_set"] == 50
    assert last["roles"]["mount-worker"]["user_s"] == 9.0
    assert last["working_set_total"] == 1750
    assert sampler.timeline(step=0) == []


def test_thread_names_fold_into_groups():
    assert thread_group("replay-3") == "replay"
    assert thread_group("ThreadPoolExecutor-0_12") == "ThreadPoolExecutor"
    assert thread_group("Thread-5 (worker)") == "Thread-# (worker)"
    assert thread_group("") == thread_group(None) == "unnamed"
    assert thread_group("BenchSampler") == "BenchSampler"


def test_the_census_keeps_the_time_of_threads_that_exit_and_counts_attached_ones_from_now():
    sampler = ProcessTreeSampler(os.getpid(), interval=1.0)
    sampler._preexisting = {1}
    names = {11: "worker-1", 12: "worker-2", 13: "", 14: "late"}
    sampler._names.name = lambda pid, tid: names.get(tid)
    # Attached process: its threads count from the first census.
    sampler._census_update(1, 0.0, [(11, 10.0, 5.0, 100), (12, 20.0, 1.0, 50)])
    sampler._census_update(1, 10.0, [(11, 12.0, 5.5, 120), (12, 21.0, 1.0, 60),
                                     (13, 1.0, 0.0, 5)])
    # Thread 12 exits and its id comes back as a new thread (time went down).
    sampler._census_update(1, 20.0, [(11, 13.0, 6.0, 130), (13, 1.5, 0.0, 6),
                                     (12, 0.25, 0.0, 1)])
    sampler._census_update(1, 30.0, [(11, 14.0, 6.0, 140), (14, 2.0, 1.0, 3)])
    groups = sampler.census[1][-1][1]
    # worker: 11 (4 + 1) and the first 12 (1 + 0) and its successor (0.25)
    assert groups["worker"][:2] == [5.25, 1.0]
    assert groups["unnamed"][:2] == [1.5, 0.0]
    assert groups["late"][:2] == [2.0, 1.0] and groups["late"][3] == 1
    assert groups["worker"][2] == 40 + 10 + 1
    # A window between two censuses.
    sampler.samples = {1: [_sample(0.0, 0.0), _sample(15.0, 3.0), _sample(31.0, 12.0, 4.0)]}
    sampler._roles = {1: "parent"}
    window = {p["pid"]: p for p in sampler.summary(since=15.0)["processes"]}[1]
    worker = window["threads_by_group"]["worker"]
    assert worker["user_s"] == pytest.approx(5.25 - 3.0)  # less the census at 10 s
    whole = {p["pid"]: p for p in sampler.summary()["processes"]}[1]
    assert whole["cpu_in_unseen_threads_s"] == pytest.approx(16.0 - (5.25 + 1.0 + 1.5 + 3.0))
    assert sampler.summary()["by_role"]["parent"]["threads_by_group"]["worker"]["user_s"] == 5.25


def test_the_census_of_a_process_started_later_counts_from_zero():
    sampler = ProcessTreeSampler(os.getpid(), interval=1.0)
    sampler._preexisting = {1}
    sampler._names.name = lambda pid, tid: "builder-7"
    sampler._census_update(2, 5.0, [(21, 3.0, 1.0, 9)])
    assert sampler.census[2][-1][1]["builder"] == [3.0, 1.0, 9, 1]


def test_the_census_reads_this_process_by_thread_name():
    stop = threading.Event()

    def busy():
        end = time.perf_counter() + 0.3
        while time.perf_counter() < end:
            pass
        stop.wait(5.0)

    worker = threading.Thread(target=busy, name="CensusProbe-1")
    worker.start()
    try:
        time.sleep(0.4)
        sampler = ProcessTreeSampler(os.getpid(), interval=0.05, census_interval=0.05).start()
        time.sleep(0.2)
        sampler.stop()
    finally:
        stop.set()
        worker.join()
    summary = sampler.summary()
    me = summary["processes"][0]
    assert "threads_by_group" in me
    cost = summary["sampler"]
    assert cost["passes"] >= 2 and cost["census_passes"] >= 2
    assert cost["wall_s"] >= cost["census_wall_s"] >= 0
    if sys.platform == "win32" or sys.platform.startswith("linux"):
        # Counted from the first census: the probe's earlier work is not the run's.
        assert "CensusProbe" in me["threads_by_group"]
        assert me["threads_by_group"]["CensusProbe"]["user_s"] < 0.3
    if sys.platform == "win32":
        assert cost["census_by_snapshot"]
        sample = sampler.samples[os.getpid()][-1]
        assert sample["page_faults"] > 0 and sample["read_count"] >= 0


def test_the_replay_splits_the_samplers_window_at_the_boundary():
    sampler = _synthetic_sampler()
    sampler.started = 100.0

    class FakeReplayer:
        boundary = 1.0
        started = 100.5
        speed = 1.0

    resources = replay.phase_resources(sampler, FakeReplayer())
    assert resources["phase_boundary_sampler_s"] == 1.5
    assert resources["by_phase"]["loading"]["total_cpu_s"] + resources["by_phase"]["flight"][
        "total_cpu_s"] == pytest.approx(resources["total_cpu_s"])
    assert resources["timeline"][0]["t"] == 3.0  # one 10 s step for a 3 s run
    FakeReplayer.boundary = None
    assert replay.phase_resources(sampler, FakeReplayer())["by_phase"] is None


def test_the_census_falls_back_to_psutil_without_the_snapshot(monkeypatch):
    sampler = ProcessTreeSampler(os.getpid(), interval=1.0)
    monkeypatch.setattr(sampler._system_threads, "snapshot", lambda pids: None)
    sampler.sample_once(census=True)
    assert sampler.census.get(os.getpid())
    assert sampler_module.CENSUS_INTERVAL_S == 10.0
