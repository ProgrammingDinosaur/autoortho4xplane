"""Performance plan, item 0: the replay benchmark's tools (tools/bench)."""

import json
import os
import socket
import struct
import sys
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "tools", "bench"))

import compare  # noqa: E402
import fake_xplane  # noqa: E402
import make_scenario  # noqa: E402
import replay  # noqa: E402
from sampler import ProcessTreeSampler  # noqa: E402

from autoortho import read_trace  # noqa: E402
from autoortho.datareftrack import DatarefTracker  # noqa: E402


def _free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_fake_xplane_answers_rref_subscriptions():
    port = _free_udp_port()
    position = {"lat": 62.06, "lon": -7.27, "agl_m": 950.0, "hdg": 88.0, "gs": 120.0}
    fake = fake_xplane.FakeXPlane(port, lambda: position, rate_hz=20).start()
    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    client.settimeout(3.0)
    try:
        for index, entry in enumerate(DatarefTracker.datarefs):
            client.sendto(
                struct.pack("<5sii400s", b"RREF\x00", 1, index, entry[0].encode()),
                ("127.0.0.1", port),
            )
        data, _ = client.recvfrom(4096)
    finally:
        client.close()
        fake.stop()
    tracker = DatarefTracker.__new__(DatarefTracker)
    values = DatarefTracker._decode_packet(tracker, data)
    assert values[0] == pytest.approx(62.06, abs=1e-4)
    assert values[1] == pytest.approx(-7.27, abs=1e-4)
    assert values[4] == pytest.approx(120.0)


def test_read_trace_round_trip(tmp_path):
    path = str(tmp_path / "t.trace")
    trace = read_trace.ReadTrace(path)
    trace.event("open", "/textures/1_2_BI16.dds")
    trace.event("read", "/textures/1_2_BI16.dds", offset=0, length=65536, ms=1.5)
    trace.event("release", "/textures/1_2_BI16.dds")
    trace.close()
    events = read_trace.load(path)
    assert [e["op"] for e in events] == ["open", "read", "release"]
    assert events[1]["length"] == 65536


def test_trace_summary_counts_ready_opens_and_overlap():
    a, b = "/textures/1_2_BI16.dds", "/textures/3_4_BI16.dds"
    events = [
        {"t": 0.0, "op": "open", "path": a},
        {"t": 0.0, "op": "open", "path": b},
        # Two fast reads in flight together, then a slow live one.
        {"t": 0.0010, "op": "read", "path": a, "ms": 1.0, "tier": "direct", "tid": 1},
        {"t": 0.0012, "op": "read", "path": b, "ms": 1.0, "tier": "live", "tid": 2},
        {"t": 0.5, "op": "read", "path": b, "ms": 400.0, "tier": "live", "tid": 2},
        {"t": 0.6, "op": "release", "path": a},
        {"t": 0.6, "op": "release", "path": b},
    ]
    summary = read_trace.summarize(events)
    assert summary["opens"] == 2 and summary["ready_opens"] == 1
    assert summary["ready_share"] == 0.5
    assert summary["reads_by_tier"] == {"direct": 1, "live": 2}
    assert summary["max_overlap"] == 2
    assert summary["fast_overlap"] == {1: 1, 2: 1}
    assert summary["ready_open_ms"] is None  # opens not timed in this trace


def test_trace_summary_times_the_opens_of_ready_textures():
    a, b = "/textures/1_2_BI16.dds", "/textures/3_4_BI16.dds"
    events = [
        {"t": 0.001, "op": "open", "path": a, "ms": 1.0, "tier": "direct"},
        {"t": 0.004, "op": "read", "path": a, "ms": 3.0, "tier": "direct"},
        {"t": 0.002, "op": "open", "path": b, "ms": 2.0, "tier": "live"},
        {"t": 0.5, "op": "read", "path": b, "ms": 400.0, "tier": "live"},
    ]
    summary = read_trace.summarize(sorted(events, key=lambda e: e["t"]))
    assert summary["ready_open_ms"] == {"p50": 1.0, "p95": 1.0, "mean": 1.0, "n": 1}
    assert summary["ready_open_time_share"] == 0.25
    assert summary["native_opens"] == 0


def test_trace_summary_counts_native_opens_as_ready():
    """With native reads on, a native open's reads are not in the trace: it
    is ready by its own tier, timed in ready_open_ms, and left out of the
    share (computed over textures read in Python)."""
    a, b, c = "/textures/1_2_BI16.dds", "/textures/3_4_BI16.dds", "/textures/5_6_BI16.dds"
    events = [
        {"t": 0.001, "op": "open", "path": a, "ms": 3.0, "tier": "direct", "native": True},
        {"t": 0.002, "op": "open", "path": b, "ms": 1.0, "tier": "partial"},
        {"t": 0.005, "op": "read", "path": b, "ms": 3.0, "tier": "partial"},
        {"t": 0.006, "op": "open", "path": c, "ms": 2.0, "tier": "live", "native": None},
        {"t": 0.5, "op": "read", "path": c, "ms": 400.0, "tier": "live"},
        {"t": 0.6, "op": "release", "path": a},
    ]
    summary = read_trace.summarize(events)
    assert summary["native_opens"] == 1
    assert summary["ready_opens"] == 2
    assert summary["ready_open_ms"]["n"] == 2 and summary["ready_open_ms"]["p95"] == 3.0
    assert summary["ready_open_time_share"] == 0.25


def test_trace_summary_gives_the_ready_share_over_opens_that_read():
    """Most opens read nothing: the share that says how much came from the
    cache is over the ones that read, on the loading screen and in flight
    apart, with the cost of the empty opens and of the calls around them."""
    a, b = "/textures/1_2_BI16.dds", "/textures/3_4_BI16.dds"
    events = [
        # Loading: two probes of a, then a read from the cache; b read live.
        {"t": 0.001, "op": "getattr", "path": a, "ms": 2.0},
        {"t": 0.006, "op": "open", "path": a, "ms": 5.0, "tier": "live"},
        {"t": 0.007, "op": "release", "path": a, "ms": 1.0},
        {"t": 0.012, "op": "open", "path": a, "ms": 7.0, "tier": "live"},
        {"t": 0.013, "op": "release", "path": a, "ms": 3.0},
        {"t": 0.020, "op": "open", "path": a, "ms": 1.0, "tier": "direct"},
        {"t": 0.024, "op": "read", "path": a, "ms": 3.0, "tier": "direct"},
        {"t": 0.025, "op": "release", "path": a},
        {"t": 0.030, "op": "open", "path": b, "ms": 2.0, "tier": "live"},
        {"t": 0.500, "op": "read", "path": b, "ms": 400.0, "tier": "live"},
        {"t": 0.501, "op": "release", "path": b},
        {"t": 1.0, "op": "pos", "lat": 19.4, "lon": -99.1},
        # In flight: b again, from the cache this time.
        {"t": 2.001, "op": "open", "path": b, "ms": 1.0, "tier": "partial"},
        {"t": 2.004, "op": "read", "path": b, "ms": 3.0, "tier": "partial"},
        {"t": 2.005, "op": "release", "path": b},
    ]
    summary = read_trace.summarize(events)

    assert summary["opens"] == 5 and summary["ready_share"] == 0.4
    assert summary["opens_with_reads"] == 3 and summary["opens_without_reads"] == 2
    assert summary["ready_share_of_reading"] == round(2 / 3, 4)
    assert summary["empty_open_ms"] == {"n": 2, "total_s": 0.0, "p50": 7.0}
    assert summary["by_phase"] == {
        "loading": {"opens_with_reads": 2, "opens_without_reads": 2,
                    "ready_share_of_reading": 0.5},
        "flight": {"opens_with_reads": 1, "opens_without_reads": 0,
                   "ready_share_of_reading": 1.0},
    }
    # Per texture: a was read from the cache only; b once live, once from it.
    assert summary["textures_read"] == 2 and summary["ready_textures"] == 1
    assert summary["ready_texture_share"] == 0.5
    assert summary["getattr_ms"] == {"n": 1, "total_s": 0.0, "p50": 2.0}
    # Releases without a time (older traces) are left out.
    assert summary["release_ms"] == {"n": 2, "total_s": 0.0, "p50": 3.0}

    # A trace without positions has no phases; one without the new timings
    # says so with None.
    old = [e for e in events if e["op"] in ("open", "read")]
    summary = read_trace.summarize(old)
    assert summary["by_phase"] is None
    assert summary["getattr_ms"] is None and summary["release_ms"] is None


def test_trace_summary_pairs_by_handle_and_counts_native_reads():
    """Ready share plan, R15: X-Plane opens one texture several times at
    once, and native reads have no events. The handle pairs each open with
    its release, whose native_reads says whether it read anything."""
    a = "/textures/1_2_BI16.dds"
    events = [
        {"t": 0.001, "op": "open", "path": a, "ms": 4.0, "tier": "partial",
         "native": True, "fh": 11},
        {"t": 0.002, "op": "open", "path": a, "ms": 5.0, "tier": "partial",
         "native": True, "fh": 12},
        {"t": 0.003, "op": "open", "path": a, "ms": 6.0, "tier": "partial",
         "native": True, "fh": 13},
        # The second open read natively; the other two read nothing.
        {"t": 0.010, "op": "release", "path": a, "ms": 1.0, "fh": 12, "native_reads": 9},
        {"t": 0.011, "op": "release", "path": a, "ms": 1.0, "fh": 11, "native_reads": 0},
        {"t": 0.012, "op": "release", "path": a, "ms": 1.0, "fh": 13, "native_reads": 0},
    ]
    summary = read_trace.summarize(events)
    assert summary["native_opens"] == 3
    assert summary["opens_with_reads"] == 1 and summary["opens_without_reads"] == 2
    assert summary["empty_open_ms"] == {"n": 2, "total_s": 0.0, "p50": 6.0}
    assert summary["ready_open_ms"]["n"] == 1 and summary["ready_open_ms"]["p50"] == 5.0
    assert summary["native_reads"] == {
        "opens_counted": 3, "reads": 9, "opens_without_reads": 2,
    }
    assert summary["ready_textures"] == 1


def test_trace_summary_pairs_python_reads_by_handle():
    """With two opens of one texture at once, a read belongs to the open
    whose handle it carries, not to the latest open of the path."""
    a = "/textures/1_2_BI16.dds"
    events = [
        {"t": 0.001, "op": "open", "path": a, "ms": 1.0, "tier": "direct", "fh": 21},
        {"t": 0.002, "op": "open", "path": a, "ms": 2.0, "tier": "direct", "fh": 22},
        {"t": 0.005, "op": "read", "path": a, "ms": 3.0, "tier": "direct", "fh": 21},
        {"t": 0.006, "op": "release", "path": a, "fh": 22},
        {"t": 0.007, "op": "release", "path": a, "fh": 21},
    ]
    summary = read_trace.summarize(events)
    assert summary["opens_with_reads"] == 1
    assert summary["empty_open_ms"] == {"n": 1, "total_s": 0.0, "p50": 2.0}


def test_trace_summary_counts_terrain_and_dsf_opens_apart():
    events = [
        {"t": 0.001, "op": "open", "path": "/terrain/+21-099_1.ter", "ms": 0.2, "tier": "ter"},
        {"t": 0.002, "op": "release", "path": "/terrain/+21-099_1.ter"},
        {"t": 0.003, "op": "open", "path": "/Earth nav data/+20-100/+21-099.dsf",
         "ms": 0.5, "tier": "dsf"},
        {"t": 0.004, "op": "open", "path": "/textures/1_2_BI16.dds", "ms": 1.0, "tier": "live"},
    ]
    summary = read_trace.summarize(events)
    assert summary["opens"] == 1
    assert summary["scenery_opens"] == {"ter": 1, "dsf": 1}


def test_read_trace_writes_positions_and_leaves_out_empty_fields(tmp_path):
    path = str(tmp_path / "t.trace")
    trace = read_trace.ReadTrace(path, position=lambda: {"lat": 19.4, "lon": -99.1})
    trace.event("open", "/textures/1_2_BI16.dds", ms=1.0, native=None, fh=None, flags=0)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        time.sleep(0.2)
        if any(e["op"] == "pos" for e in read_trace.load(path)):
            break
    trace.close()
    events = read_trace.load(path)
    assert events[0] == {"t": 0.0, "op": "open", "path": "/textures/1_2_BI16.dds",
                         "ms": 1.0, "flags": 0}
    assert any(e["op"] == "pos" and e["lat"] == 19.4 and "path" not in e for e in events)


def test_trace_from_environment_is_off_by_default(monkeypatch):
    monkeypatch.delenv(read_trace.ENV, raising=False)
    assert read_trace.from_environment() is None


def test_replay_against_plain_files(tmp_path):
    textures = tmp_path / "textures"
    textures.mkdir()
    (textures / "1_2_BI16.dds").write_bytes(b"x" * 200_000)
    events = [
        {"t": 0.0, "op": "open", "path": "/textures/1_2_BI16.dds"},
        {"t": 0.01, "op": "read", "path": "/textures/1_2_BI16.dds", "offset": 0, "length": 65536},
        {"t": 0.02, "op": "read", "path": "/textures/1_2_BI16.dds", "offset": 65536, "length": 65536},
        {"t": 0.03, "op": "release", "path": "/textures/1_2_BI16.dds"},
    ]
    replayer = replay.Replayer(str(tmp_path), events, threads=2)
    replayer.run()
    summary = replayer.summary()
    assert summary["reads"] == 2 and summary["errors"] == 0
    assert summary["bytes_read"] == 131072
    assert summary["opens"] == 1


def test_replay_times_unread_opens_apart(tmp_path):
    textures = tmp_path / "textures"
    textures.mkdir()
    path = "/textures/1_2_BI16.dds"
    (textures / "1_2_BI16.dds").write_bytes(b"x" * 1000)
    events = [
        {"t": 0.0, "op": "open", "path": path, "fh": 1},
        {"t": 0.0, "op": "open", "path": path, "fh": 2},
        {"t": 0.0, "op": "read", "path": path, "fh": 2, "offset": 0, "length": 100},
        {"t": 0.0, "op": "release", "path": path, "fh": 1},
        {"t": 0.0, "op": "release", "path": path, "fh": 2},
    ]
    replayer = replay.Replayer(str(tmp_path), events, threads=2)
    assert replayer.open_times()["unread"]["open_ms_p50"] is None
    replayer.run()
    times = replayer.summary()["open_times"]
    assert times["unread"]["count"] == times["read"]["count"] == 1
    assert times["unread"]["open_ms_p50"] > 0 and times["read"]["close_ms_total"] >= 0


def test_read_trace_takes_events_from_before(tmp_path):
    path = str(tmp_path / "t.trace")
    trace = read_trace.ReadTrace(path)
    trace.event("read", "/textures/1_2_BI16.dds", offset=0)
    trace.event_at(time.monotonic() - 0.05, "open", "/textures/1_2_BI16.dds", native_open=True)
    trace.close()
    events = read_trace.load(path)
    assert [e["op"] for e in events] == ["open", "read"] and events[0]["native_open"]


def test_sampler_measures_this_process():
    sampler = ProcessTreeSampler(os.getpid(), interval=0.05).start()
    sum(i * i for i in range(300_000))
    time.sleep(0.15)
    sampler.stop()
    summary = sampler.summary()
    assert summary["total_cpu_s"] > 0
    assert summary["processes"][0]["role"] == "parent"


def test_make_scenario_writes_opens_reads_and_positions(tmp_path):
    textures = tmp_path / "textures"
    textures.mkdir()
    # Two ZL16 textures near Vagar.
    for name in ("18240_31440_BI16.dds", "18240_31456_BI16.dds"):
        (textures / name).write_bytes(b"")
    out = tmp_path / "s.trace"
    assert make_scenario.main([
        "--mountpoint", str(tmp_path), "--lat", "62.06", "--lon", "-7.27",
        "--minutes", "1", "--load-s", "5", "--radius-km", "500", "--out", str(out),
    ]) == 0
    events = read_trace.load(str(out))
    ops = {e["op"] for e in events}
    assert {"open", "read", "pos"} <= ops
    first_pos = min(e["t"] for e in events if e["op"] == "pos")
    assert first_pos >= 5.0  # silent while loading


def test_compare_runs_with_gates(tmp_path, capsys):
    def run(label, cpu, teams):
        return {
            "label": label, "scenario": "cruise-cold", "wall_s": 100.0,
            "reads": {"opens": 10, "reads": 100, "read_ms_p50": 1, "read_ms_p95": 2, "read_ms_max": 3},
            "resources": {
                "total_cpu_s": cpu, "total_kernel_s": cpu / 2,
                "total_working_set_median": 1e9, "total_working_set_peak": 2e9,
                "process_count_peak": 4, "threads_total_median": 120,
                "processes": [
                    {"role": "mount-worker", "cpu_s": cpu * 0.8, "kernel_s": cpu * 0.4,
                     "working_set_median": 8e8, "read_bytes": 0, "write_bytes": 0},
                    {"role": "parent", "cpu_s": cpu * 0.1, "kernel_s": 0,
                     "working_set_median": 1e8, "read_bytes": 0, "write_bytes": 0},
                    {"role": "broker", "cpu_s": cpu * 0.1, "kernel_s": 0,
                     "working_set_median": 6e7, "read_bytes": 0, "write_bytes": 0},
                ],
            },
            "counters": {"native_teams_released": teams},
        }

    paths = []
    for label, cpu, teams in (("B0", 100.0, 100), ("new", 60.0, 0)):
        path = tmp_path / f"{label}.json"
        path.write_text(json.dumps(run(label, cpu, teams)), encoding="utf-8")
        paths.append(str(path))
    compare.main(paths)
    out = capsys.readouterr().out
    assert "close the item" in out  # 100 x 0.65 ms of 80 s
    assert "total CPU down 40.0 %" in out


def _stats_line(stamp, **counters):
    return f"{stamp} - autoortho - INFO - STATS: {counters!r}\n"


def test_replay_reads_counters_from_the_latest_app_session(tmp_path):
    """Ready share plan, R15: STATS counters run from the app's start, so the
    last line before a restart less the first after it went negative."""
    log = tmp_path / "autoortho.log"
    log.write_text(
        "2026-12-01 10:00:00,000 - autoortho - INFO - AutoOrtho version: 1.10\n"
        + _stats_line("2026-12-01 10:05:00,000", dds_direct_opens=900)
        + "2026-12-01 11:00:00,000 - autoortho - INFO - AutoOrtho version: 1.10\n",
        encoding="utf-8",
    )
    before, session = replay.session_stats(str(log))
    assert before == {}  # the new session has written no STATS yet
    assert session.endswith("AutoOrtho version: 1.10") and "11:00:00" in session
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(_stats_line("2026-12-01 11:01:00,000", dds_direct_opens=40))
    after, same = replay.session_stats(str(log))
    assert same == session
    assert replay.counter_deltas(before, after)["dds_direct_opens"] == 40
    assert replay.session_stats(str(tmp_path / "missing.log")) == ({}, None)


def test_replay_session_survives_log_rotation(tmp_path):
    """The log rotates at 10 MB: after the first rotation the session's start
    line is in ``autoortho.log.1``, and reading the current file alone made a
    two-hour replay look like a restart (ref1's warm replay)."""
    log = tmp_path / "autoortho.log"
    start = "2026-12-04 15:41:37,000 - autoortho - INFO - AutoOrtho version: 1.10\n"
    log.write_text(start + _stats_line("2026-12-04 15:45:00,000", dds_direct_opens=10),
                   encoding="utf-8")
    before, session = replay.session_stats(str(log))
    # Two rotations later: .2 holds the start, .1 the middle, the current file the end.
    log.rename(tmp_path / "autoortho.log.2")
    (tmp_path / "autoortho.log.1").write_text(
        _stats_line("2026-12-04 16:30:00,000", dds_direct_opens=500), encoding="utf-8")
    log.write_text(_stats_line("2026-12-04 17:46:00,000", dds_direct_opens=900), encoding="utf-8")
    after, same = replay.session_stats(str(log))
    assert same == session == start.strip()
    assert replay.counter_deltas(before, after)["dds_direct_opens"] == 890


SIZE_8192_BC1 = 44739384
SIZE_4096_BC1 = 11184952


def _recorded(path, t, reads, size=SIZE_8192_BC1, fh=None, release_t=None):
    """A live open of ``path`` with these (offset, length) reads, released."""
    events = [{"t": t, "op": "open", "path": path, "tier": "live", "size": size, "fh": fh}]
    events += [{"t": t + 0.01 * (i + 1), "op": "read", "path": path, "offset": offset,
                "length": length, "tier": "live", "fh": fh}
               for i, (offset, length) in enumerate(reads)]
    events.append({"t": release_t or t + 1.0, "op": "release", "path": path, "fh": fh})
    return events


def _native(path, t, fh, levels, size=SIZE_8192_BC1):
    """A native open of ``path`` whose reads have no events, only ``levels``."""
    return [{"t": t, "op": "open", "path": path, "tier": "partial", "native": True,
             "size": size, "fh": fh},
            {"t": t + 0.01, "op": "release", "path": path, "fh": fh,
             "native_reads": 4, "levels": levels}]


def test_replay_puts_back_the_reads_native_code_answered():
    """ref1's warm replay: reads native code answered in the flight have no
    events, so the replay never asked for those levels and opens that were
    ready in the flight read nothing (933 opens out of the scorecard)."""
    import scorecard

    levels = scorecard.dds_levels(SIZE_8192_BC1)
    start = levels[2].startpos // 65536 * 65536
    end = levels[-1].endpos
    usual = [(0, 65536), (start, 65536), (end - 65536, 65536),
             (start + 65536, 131072), (start + 196608, end - start - 196608)]
    other = [(0, 65536), (start, end - start)]
    events = (
        _recorded("/textures/1_1_BI16.dds", 1.0, other)  # seen first, but less common
        + _recorded("/textures/2_2_BI16.dds", 2.0, usual)
        + _recorded("/textures/3_3_BI16.dds", 3.0, usual)
        + _native("/textures/4_4_BI16.dds", 5.0, fh=9, levels=[2, 5])
        + _native("/textures/5_5_BI16.dds", 6.0, fh=10, levels=[3], size=SIZE_4096_BC1)
        + _native("/textures/6_6_BI16.dds", 7.0, fh=11, levels=[1])
    )
    # A native open that fell back: it has a read of its own.
    events.insert(-1, {"t": 7.005, "op": "read", "path": "/textures/6_6_BI16.dds",
                       "offset": 0, "length": 65536, "tier": "partial_to_live", "fh": 11})

    out, counts = replay.with_native_reads(events)

    assert counts == {"opens": 2, "reads": len(usual) + len(replay._standin_reads(
        scorecard.dds_levels(SIZE_4096_BC1), 3)), "from_trace": 1, "standin": 1,
        "left_as_recorded": 1, "no_size": 0}
    native_open = next(i for i, e in enumerate(out)
                       if e["op"] == "open" and e["path"] == "/textures/4_4_BI16.dds")
    put_back = out[native_open + 1:native_open + 1 + len(usual)]
    # The trace's most common reading of that level of that size, right after
    # the open, on its handle, before its release.
    assert [(e["offset"], e["length"]) for e in put_back] == usual
    assert all(e["op"] == "read" and e["fh"] == 9 and e["t"] == 5.0 and e["synth"] == "native"
               for e in put_back)
    assert out[native_open + 1 + len(usual)]["op"] == "release"
    assert replay._sharpest_wanted(levels, usual) == 2

    # No recorded reading of level 3 of a 4096 px file: 64 KB stand-ins.
    small = scorecard.dds_levels(SIZE_4096_BC1)
    standin = [(e["offset"], e["length"]) for e in out
               if e.get("synth") and e["path"] == "/textures/5_5_BI16.dds"]
    assert standin[0] == (0, 65536)
    assert standin[1][0] == small[3].startpos // 65536 * 65536
    assert sum(length for _, length in standin[1:]) == small[-1].endpos - standin[1][0]
    assert replay._sharpest_wanted(small, standin) == 3

    # Left alone: the fallen-back open, and a trace with no native levels.
    assert not [e for e in out if e.get("synth") and e["path"] == "/textures/6_6_BI16.dds"]
    plain = _recorded("/textures/2_2_BI16.dds", 2.0, usual)
    assert replay.with_native_reads(plain) == (plain, {
        "opens": 0, "reads": 0, "from_trace": 0, "standin": 0,
        "left_as_recorded": 0, "no_size": 0})


def test_replayer_reads_the_put_back_reads_on_the_open_handle(tmp_path):
    (tmp_path / "textures").mkdir()
    texture = tmp_path / "textures" / "5_5_BI16.dds"
    with open(texture, "wb") as handle:
        handle.truncate(SIZE_4096_BC1)
    events, counts = replay.with_native_reads(
        _native("/textures/5_5_BI16.dds", 0.0, fh=10, levels=[3], size=SIZE_4096_BC1))
    replayer = replay.Replayer(str(tmp_path), events, speed=100.0, threads=2)
    replayer.run()
    summary = replayer.summary()
    assert summary["errors"] == 0
    assert summary["reads"] == counts["reads"]
    assert summary["bytes_read"] == sum(e["length"] for e in events if e.get("synth"))


def test_replay_counts_scenery_open_errors_apart(tmp_path):
    (tmp_path / "textures").mkdir()
    (tmp_path / "textures" / "1_2_BI16.dds").write_bytes(b"x" * 1000)
    events = [
        {"t": 0.0, "op": "open", "path": "/terrain/missing.ter", "fh": 3},
        {"t": 0.0, "op": "open", "path": "/textures/1_2_BI16.dds", "fh": 7},
        {"t": 0.0, "op": "open", "path": "/textures/9_9_BI16.dds", "fh": 8},
        {"t": 0.01, "op": "release", "path": "/textures/1_2_BI16.dds", "fh": 7},
        {"t": 0.01, "op": "release", "path": "/terrain/missing.ter", "fh": 3},
    ]
    replayer = replay.Replayer(str(tmp_path), events, threads=2)
    replayer.run()
    summary = replayer.summary()
    assert summary["errors"] == 1 and summary["scenery_errors"] == 1
    assert summary["opens"] == 2 and summary["scenery_opens"] == 1


def test_sampler_counts_an_attached_process_from_its_first_sample():
    """Attached to a running app, what it did before the run is not the
    run's (ready share plan, R15); a process that starts later counts from
    zero. The peak is of processes alive at once."""
    sampler = ProcessTreeSampler(os.getpid(), interval=1.0)

    def sample(t, user, ws=100):
        return {"t": t, "user_s": user, "kernel_s": 0.0, "working_set": ws, "private": ws,
                "threads": 4, "read_bytes": 0, "write_bytes": 0}

    sampler._preexisting = {1}
    sampler._roles = {1: "parent", 2: "broker", 3: "broker"}
    sampler.samples = {
        1: [sample(0.0, 500.0), sample(1.0, 501.0), sample(2.0, 503.0)],
        2: [sample(1.0, 0.5)],  # started and ended during the run
        3: [sample(2.0, 0.25)],  # its replacement
    }
    summary = sampler.summary()
    cpu = {p["pid"]: p["cpu_s"] for p in summary["processes"]}
    assert cpu == {1: 3.0, 2: 0.5, 3: 0.25}
    assert summary["process_count_peak"] == 2 and summary["processes_seen"] == 3
    alive = {p["pid"]: p["alive_at_end"] for p in summary["processes"]}
    assert alive == {1: True, 2: False, 3: True}


def test_sampler_counts_a_process_once_when_two_passes_share_a_second():
    """The peak of all processes was up to twice too high (2026-12-07)."""
    sampler = ProcessTreeSampler(os.getpid(), interval=1.0)

    def sample(t, ws):
        return {"t": t, "user_s": 0.0, "kernel_s": 0.0, "working_set": ws, "private": ws,
                "threads": 1, "read_bytes": 0, "write_bytes": 0}

    sampler._preexisting = {1, 2}
    sampler._roles = {1: "parent", 2: "broker"}
    sampler.samples = {
        1: [sample(0.6, 1000), sample(1.4, 1100), sample(2.6, 1000)],
        2: [sample(0.6, 100), sample(1.4, 100), sample(2.6, 100)],
    }
    summary = sampler.summary()
    assert summary["total_working_set_peak"] == 1200
    assert summary["total_working_set_median"] == 1100
    assert summary["process_count_peak"] == 2


def test_compare_refuses_failed_runs(tmp_path, capsys):
    run = {
        "label": "x", "scenario": "cruise-cold", "wall_s": 1.0, "failed": None,
        "reads": {"opens": 1, "reads": 1, "errors": 3, "read_ms_p50": 1,
                  "read_ms_p95": 1, "read_ms_max": 1},
        "resources": {"total_cpu_s": 1, "total_kernel_s": 0, "total_working_set_median": 1,
                      "total_working_set_peak": 1, "process_count_peak": 1,
                      "threads_total_median": 1, "processes": []},
        "counters": None,
    }
    path = tmp_path / "r.json"
    path.write_text(json.dumps(run), encoding="utf-8")
    assert compare.main([str(path)]) == 2
    assert "3 texture opens or reads failed" in capsys.readouterr().err
    assert compare.main([str(path), "--allow-failed"]) == 0
