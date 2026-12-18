"""OrthoStreamXP gap plan, the scorecard's new tables: live waits by phase
and level, open times by phase and by who answered them, and the client's
side joined to the trace (tools/bench/scorecard.py, ``--ops``)."""

import csv
import gzip
import json
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "tools", "bench"))

import replay  # noqa: E402
import scorecard  # noqa: E402

SIZE_4096_BC1 = 11184952
CHUNK = 65536
A = "/textures/100_200_BI16.dds"
B = "/textures/104_200_BI16.dds"


def _level_reads(level, size, path, t, fh, ms=5.0):
    """X-Plane's reads of one level: the header chunk, then from the chunk
    holding the level's start to the end of the file."""
    levels = scorecard.dds_levels(size)
    events = [{"t": t, "op": "read", "path": path, "offset": 0, "length": CHUNK, "got": CHUNK,
               "tier": "live", "ms": ms, "fh": fh}]
    offset = levels[level].startpos // CHUNK * CHUNK
    while offset < size:
        events.append({"t": t + 0.001, "op": "read", "path": path, "offset": offset,
                       "length": CHUNK, "got": min(CHUNK, size - offset), "tier": "live",
                       "ms": ms, "fh": fh})
        offset += CHUNK
    return events


def _flight():
    events = [{"t": 1.0, "op": "open", "path": A, "tier": "live", "size": SIZE_4096_BC1,
               "fh": 1, "ms": 2.0}]
    events += _level_reads(3, SIZE_4096_BC1, A, 1.1, fh=1)
    events += [
        {"t": 2.0, "op": "release", "path": A, "fh": 1},
        {"t": 10.0, "op": "pos", "lat": 20.6, "lon": -100.2, "agl_m": 0.0, "hdg": 90.0,
         "gs": 0.0},
        # Native code answered the open and its reads.
        {"t": 20.0, "op": "open", "path": B, "tier": "direct", "native": True,
         "native_open": True, "size": SIZE_4096_BC1, "fh": 2, "ms": 0.1},
        {"t": 20.5, "op": "release", "path": B, "fh": 2, "native_reads": 3, "levels": [2]},
        # Python answered it, and it read nothing.
        {"t": 21.0, "op": "open", "path": A, "tier": "live", "size": SIZE_4096_BC1, "fh": 3,
         "ms": 1.5},
        {"t": 21.2, "op": "release", "path": A, "fh": 3},
    ]
    return events


def test_live_waits_split_by_phase_wanted_level_and_kind_of_read():
    events = _flight()
    card = scorecard.score(events)
    waits = card["live_wait_s_by_phase_level"]
    reads = len([e for e in events if e["op"] == "read"])
    cell = waits["loading"]["3"]
    assert cell["reads"] == reads
    assert cell["header_s"] == 0.005 and cell["first_s"] == 0.005
    assert cell["cont_s"] == pytest.approx(0.005 * (reads - 2), abs=0.01)
    assert cell["total_s"] == pytest.approx(0.005 * reads, abs=0.01)
    assert "flight" not in waits  # the flight's opens never waited
    # The old table is unchanged by it.
    assert card["live_wait_s_by_level"]["3"] == round(0.005 * reads, 1)


def test_open_times_split_by_phase_who_answered_and_whether_it_read():
    opens = scorecard.score(_flight())["open_ms_by_phase"]
    assert opens["loading"]["python"]["read"]["count"] == 1
    assert opens["loading"]["python"]["read"]["ms_max"] == 2.0
    assert opens["flight"]["native"]["read"]["ms_p50"] == 0.1
    assert opens["flight"]["python"]["unread"]["ms_total"] == 1.5
    assert "native" not in opens["loading"]


def _app_trace():
    """The app's trace of a replay: its clock 100 s ahead of the harness's."""
    return [
        {"t": 101.002, "op": "open", "path": A, "tier": "live", "pid": 7, "fh": 1, "ms": 0.5},
        {"t": 101.012, "op": "read", "path": A, "offset": 0, "length": CHUNK, "tier": "live",
         "fh": 1, "ms": 4.0},
        {"t": 102.0, "op": "pos", "lat": 20.6, "lon": -100.2, "agl_m": 0.0, "hdg": 90.0,
         "gs": 0.0},
        {"t": 103.001, "op": "open", "path": B, "tier": "direct", "native_open": True,
         "pid": 7, "fh": 2, "ms": 0.05},
        # Another process (an antivirus) opening the same file: not the harness's.
        {"t": 103.5, "op": "open", "path": A, "tier": "direct", "pid": 99, "fh": 3, "ms": 9.0},
    ]


def _op(kind, t, ms, path, offset=None, open_id=None, read=None, err=0):
    return {"kind": kind, "t": t, "start": t, "lag_ms": 0.0, "ms": ms, "path": path,
            "offset": offset, "length": CHUNK if offset is not None else None,
            "open_id": open_id, "read": read, "err": err}


def _client_ops():
    return [
        _op("open", 1.0, 1.0, A, open_id=1),
        _op("read", 1.005, 6.0, A, offset=0, open_id=1),
        _op("read", 1.02, 0.3, A, offset=CHUNK, open_id=1),  # native: no event
        _op("close", 1.03, 0.01, A, open_id=1, read=1),
        _op("open", 3.0, 0.2, B, open_id=2),
        _op("close", 3.1, 0.01, B, open_id=2, read=0),
        _op("open", 4.0, 0.3, "/textures/9_9_BI16.dds", open_id=3),  # no event
        _op("open", 4.5, 0.4, "/terrain/x.ter", open_id=4),  # not a texture
    ]


def test_the_client_side_joins_to_the_trace_and_finds_native_reads():
    join = scorecard.join_ops(_app_trace(), _client_ops(), boundary=2.0)
    assert join["harness_pid"] == 7
    assert join["clock_offset_s"] == pytest.approx(100.0009, abs=1e-4)
    loading, flight = join["opens"]["loading"], join["opens"]["flight"]
    row = loading["python-live"]["read"]
    assert row["count"] == 1 and row["transit_ms_p50"] == pytest.approx(0.5)
    native = flight["native-row"]["unread"]
    assert native["count"] == 1 and native["transit_ms_p50"] == pytest.approx(0.15)
    assert flight["unmatched"]["unread"]["count"] == 1
    assert join["opens_unmatched"] == 1 and join["client_opens"] == 3
    reads = join["reads"]["loading"]
    assert reads["python"]["count"] == 1 and reads["python"]["transit_ms_p50"] == pytest.approx(2.0)
    assert reads["native"]["count"] == 1 and reads["native"]["transit_ms_p50"] is None
    assert join["reads_without_event"] == 1
    # Without the replay's boundary: the trace's first position, on the client's clock.
    derived = scorecard.join_ops(_app_trace(), _client_ops())
    assert derived["boundary_s"] == pytest.approx(2.0, abs=0.01)
    assert derived["opens"] == join["opens"]


def test_a_client_side_with_nothing_in_common_is_not_joined():
    join = scorecard.join_ops(_app_trace(), [_op("open", 1.0, 1.0, "/textures/5_5_BI16.dds")])
    assert join["clock_offset_s"] is None and "no texture path" in join["why"]


def test_scorecard_main_reads_the_ops_file_and_the_boundary_beside_it(tmp_path, capsys):
    trace = tmp_path / "run.trace"
    trace.write_text("".join(json.dumps(e) + "\n" for e in _app_trace()), encoding="utf-8")
    ops = tmp_path / "ref1-cold-P4-on-20261210-010101.ops.csv.gz"
    with gzip.open(ops, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(replay.OPS_COLUMNS)
        for op in _client_ops():
            writer.writerow([op["kind"], op["t"], op["start"], op["lag_ms"], op["ms"], op["path"],
                             "" if op["offset"] is None else op["offset"],
                             "" if op["length"] is None else op["length"], "",
                             op["open_id"], "" if op["read"] is None else op["read"], op["err"]])
    (tmp_path / "ref1-cold-P4-on-20261210-010101.json").write_text(
        json.dumps({"reads": {"boundary_s": 3.5}}), encoding="utf-8")
    assert scorecard.boundary_beside(str(ops)) == 3.5
    assert scorecard.boundary_beside(str(tmp_path / "other.csv")) is None
    out = tmp_path / "card.json"
    assert scorecard.main([str(trace), "--ops", str(ops), "--json", str(out)]) == 0
    card = json.loads(out.read_text(encoding="utf-8"))
    assert card["ops_join"]["boundary_s"] == 3.5
    # The native open at 3.0 s is on the loading screen when it ends at 3.5 s.
    assert card["ops_join"]["opens"]["loading"]["native-row"]["unread"]["count"] == 1
    printed = capsys.readouterr().out
    assert "Client side (clock offset" in printed and "native-row" in printed
    assert scorecard.main([str(trace), "--ops", str(ops), "--boundary", "0.5",
                           "--json", str(out)]) == 0
    card = json.loads(out.read_text(encoding="utf-8"))
    assert "loading" not in card["ops_join"]["opens"]
