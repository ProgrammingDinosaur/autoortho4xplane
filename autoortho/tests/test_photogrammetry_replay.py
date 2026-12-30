"""Replay a known timeline without a mount, terrain, providers or X-Plane."""
import csv
from dataclasses import asdict
import gzip
import io
import json

import pytest

from autoortho.photogrammetry.admission import VETOES, Sample
from tools.bench.pressure_replay import audit


def record(directory, pid, workers=1, busy=None, end=104, parent=25):
    file = directory / f"pressure-{pid}.jsonl"
    with file.open("w", encoding="utf-8") as f:
        print(json.dumps(dict(version=1, pid=pid, workers=workers, parent=parent)), file=f)
        for i in range(16):
            now = 100 + i / 4
            values = dict.fromkeys(VETOES, 0)
            if busy:
                values.update(busy.get(i, {}))
            print(json.dumps(asdict(Sample(i + 1, 1, now, now, values))), file=f)
        if end is not None:
            print(json.dumps({"end": end}), file=f)
    return file


def replay(directory, pid=25, duration=3.5):
    path = directory / "flight.json"
    path.write_text(json.dumps({
        "pressure_clock": {"start": 100, "root_pid": pid}, "ops_rows": 3,
        "wall_s": duration, "speed": 2, "failed": None,
    }), encoding="utf-8")
    with gzip.open(directory / "flight.ops.csv.gz", "wt", encoding="utf-8") as f:
        f.write("kind,t,start,ms,path,err\n"
                "open,0,0,4000,scenery.dsf,0\n"
                "read,0,4,500,texture.dds,0\n"
                "read,0,6,20,texture.dds,0\n")
    return path


def test_ticks_see_all_workers_at_that_time_but_no_future_pressure(tmp_path):
    record(tmp_path, 101, 2)
    record(tmp_path, 102, 2, busy={9: {"native_peak": 6}, 12: {"probe_active": 1}})
    out = io.StringIO()
    result = audit(tmp_path, timeline=out)
    assert result["workers"] == 2 and result["ticks"] == 16
    assert result["proposed"] == {"cpu": 1, "network": 4, "disk": 8}
    assert result["blocked_on_next_tick_by"]["cpu"] == {"native_peak": 1}
    assert result["blocked_on_next_tick_by"]["network"] == {"probe_active": 1}
    assert result["peak_native_threads_per_worker"] == 6
    assert result["proposed_during_slow_dds"] is None
    rows = list(csv.DictReader(io.StringIO(out.getvalue())))
    assert rows[8]["cpu"] == "propose"
    assert rows[9]["cpu"] == "native_peak"
    assert rows[10]["cpu"] == "settling"
    assert rows[12]["network"] == "probe_active"


def test_match_actual_starts_and_wall_durations_in_accelerated_replay(tmp_path):
    record(tmp_path, 101, busy={9: {"deferred_repairs": 1}}, end=None)
    result = audit(tmp_path, replay(tmp_path))
    assert result["ticks"] == 14
    assert result["proposed_during_slow_dds"] == {"network": 2, "cpu": 1, "disk": 1}
    with pytest.raises(ValueError, match="Incomplete"):
        audit(tmp_path, replay(tmp_path, duration=4))
    with pytest.raises(ValueError, match="process"):
        audit(tmp_path, replay(tmp_path, pid=999))


def test_reject_missing_workers_restarts_and_unrelated_sessions(tmp_path):
    record(tmp_path, 1, 2)
    with pytest.raises(ValueError, match="one mount"):
        audit(tmp_path)
    record(tmp_path, 2, 2, parent=26)
    with pytest.raises(ValueError, match="one mount"):
        audit(tmp_path)
    record(tmp_path, 2, 2)
    record(tmp_path, 3, 2)
    with pytest.raises(ValueError, match="one mount"):
        audit(tmp_path)


def test_reject_truncated_capture_or_replay_after_shutdown(tmp_path):
    record(tmp_path, 1, end=None)
    with pytest.raises(ValueError, match="Incomplete"):
        audit(tmp_path)
    record(tmp_path, 1)
    with pytest.raises(ValueError, match="ended"):
        audit(tmp_path, replay(tmp_path, duration=6))


def test_workers_with_disjoint_lifetimes_have_no_common_coverage(tmp_path):
    record(tmp_path, 1, workers=2)
    second = record(tmp_path, 2, workers=2)
    lines = second.read_text(encoding="utf-8").splitlines()
    with second.open("w", encoding="utf-8") as f:
        print(lines[0], file=f)
        for line in lines[1:]:
            row = json.loads(line)
            for key in ("at", "recorded", "end"):
                if key in row:
                    row[key] += 5
            print(json.dumps(row), file=f)
    with pytest.raises(ValueError, match="common"):
        audit(tmp_path)


def test_flight_report_isolates_worker_lifetimes_and_ignores_unrelated_data(tmp_path):
    from tools.photogrammetry.flight_report import segments, summarize
    p = tmp_path / "test.log"
    p.write_text(
        'unrelated flight path must never enter a report\n'
        'INFO Photogrammetry worker 1 started for 2 imagery processes\n'
        'INFO Photogrammetry {"message":"Starting"}\n'
        'INFO Photogrammetry {"protocol":1,"active":4,"frames":20,"fps":56,"worker_mb":120}\n'
        'INFO Photogrammetry {bad}\n'
        'INFO Photogrammetry final {"protocol":1,"active":0,"frames":30,"fps":48,"requests":9}\n'
        'INFO Photogrammetry worker 2 started for 2 imagery processes\n'
        'INFO Photogrammetry {"protocol":1,"active":1,"frames":5,"fps":62,"requests":2}\n',
        encoding="utf-8")
    a, b = [summarize(*part) for part in segments([p])]
    assert a["peak_sampled_active"] == 4 and a["peak_sampled_worker_mib"] == 120
    assert a["invalid_records"] == 1 and a["timing"]["fps"] == 48
    assert b["requests"] == 2 and b["timing"]["frames"] == 5
    assert "unrelated" not in str(a)+str(b)


def test_mount_comparison_repeats_the_same_satellite_input():
    from PIL import Image
    from tools.photogrammetry.check_mount import _sample_jpeg

    before = _sample_jpeg()
    assert _sample_jpeg() == before
    with Image.open(io.BytesIO(before)) as im:
        assert im.format == "JPEG" and im.size == (256, 256) and im.mode == "RGB"
        assert im.getextrema()[0][1] - im.getextrema()[0][0] > 100


def test_first_denial_and_last_nonempty_texture_mix_are_preserved():
    from tools.photogrammetry.flight_report import summarize
    report = summarize([
        dict(denied=True, last_error="Google HTTP 403", active_atlases={"1024": 2}, filtered_hits=3),
        dict(denied=True, message="Google declined this session",
             active_atlases={"1024": 1, "2048": 1, "extra": "private"}),
        dict(active_atlases={}),
    ])
    assert report["provider_stop"] == {"code": 403}
    assert report["last_nonempty_atlases"] == {"1024": 1, "2048": 1}
    assert report["filtered_hits"] == 3 and summarize([{}])["filtered_hits"] == 0
    assert "private" not in str(report)
    assert summarize([dict(message="Google HTTP 403")])["provider_stop"] == {}
    assert summarize([dict(denied=True, message="Google HTTP 429. Network requests stopped",
                           request_counts={"NodeData": "private"},
                           provider_stop={"reason": "private", "code": 429, "resource": "private"})
                      ])["provider_stop"] == {"code": 429}


def test_short_placements_between_log_samples_survive_clear():
    from tools.photogrammetry.flight_report import summarize

    old = summarize([dict(active=2)])
    assert old["peak_sampled_active"] == 2 and old["peak_confirmed_active"] is None
    assert old["peak_confirmed_refined"] is None
    new = summarize([dict(active=0, active_refined=0, peak_confirmed_active=0,
                          peak_confirmed_refined=0),
                     dict(active=0, active_refined=0, active_atlases={},
                          last_nonempty_atlases={"2048": 1, "1024": 1},
                          peak_confirmed_active=2, peak_confirmed_refined=1)])
    assert new["peak_sampled_active"] == new["peak_sampled_refined"] == 0
    assert new["peak_confirmed_active"] == 2 and new["peak_confirmed_refined"] == 1
    assert new["last_nonempty_atlases"] == {"2048": 1, "1024": 1}


def test_flight_report_distinguishes_cumulative_and_sampled_values():
    from tools.photogrammetry.flight_report import summarize

    assert summarize([{}])["delivery"]["wait_credit_s"] is None
    held = dict(wait_turn_s=.5, wait_credit_s=1., quarters_ready=9, detail_saved=4,
                detail_pending=3, http_open_s=2., http_read_s=3., receive_wait_s=1.5)
    clear = dict(held, quarters_ready=12, split_areas=3, detail_pending=2,
                 detail_promotions=1, http_read_s=3.5, latest=dict(level=18, http_s=.7, local_s=.04))
    result = summarize([held, held, clear])
    assert result["delivery"]["http_read_s"] == 3.5
    assert result["delivery"]["wait_turn_s"] == .5
    assert result["peak_quarters_ready"] == 12 and result["peak_split_areas"] == 3
    assert result["detail_selection"]["detail_saved"] == 4
    assert result["detail_selection"]["detail_promotions"] == 1 and result["peak_pending_detail"] == 3
    assert result["last_sampled_by_level"]["18"]["http_s"] == .7
