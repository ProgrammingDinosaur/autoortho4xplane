"""Prediction plan, P0: the counters and gauges the in-place texture plan's
gates read (texture bytes in tile buffers, live reads of bytes already
built), and the scorecard's reading of them from a log."""

import os
import sys
import types

from autoortho import getortho

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "tools", "bench"))

import scorecard  # noqa: E402


def _level(idx, start, length, allocated=0, gaps=()):
    return types.SimpleNamespace(
        idx=idx, startpos=start, endpos=start + length, length=length,
        allocated_bytes=lambda: allocated,
        gaps=lambda s=0, e=None: [g for g in gaps if g[0] < (e or length) and g[1] > s],
    )


def test_tile_buffer_bytes_are_split_by_whether_xplane_holds_the_tile():
    held = types.SimpleNamespace(
        refs=1, dds=types.SimpleNamespace(mipmap_list=[_level(0, 128, 100, 60), _level(1, 228, 25, 25)])
    )
    closed = types.SimpleNamespace(
        refs=0, dds=types.SimpleNamespace(mipmap_list=[_level(0, 128, 100, 100)])
    )
    empty = types.SimpleNamespace(refs=0, dds=None)
    assert getortho.tile_buffer_bytes([held, closed, empty]) == (85, 100)


def test_a_live_read_is_built_only_when_every_byte_it_needs_is():
    tile = types.SimpleNamespace(dds=types.SimpleNamespace(mipmap_list=[
        _level(0, 128, 1000, gaps=[(0, 1000)]),   # level 0 never built
        _level(1, 1128, 250),                       # level 1 built
        _level(2, 1378, 62, gaps=[(10, 20)]),      # a hole in level 2
    ]))
    built = getortho.Tile._needed_range_built
    assert built(tile, 1128, 1128 + 250, 1)          # level 1 alone
    assert not built(tile, 1128, 1378 + 62, 1)       # runs into level 2's hole
    assert built(tile, 1128, 1378 + 5, 1)            # stops before it
    # Level 0's bytes before first_needed are incidental: not needed.
    assert built(tile, 1000, 1378, 1)
    assert not built(tile, 1000, 1378, 0)


def _stats_line(when, stats):
    return f"{when} - autoortho - INFO - STATS: {stats!r}\n"


def test_gates_are_read_from_the_latest_session_of_a_log(tmp_path):
    gb = 1024 ** 3
    lines = [
        "2026-12-02 09:00:00,000 - autoortho - INFO - AutoOrtho version: old\n",
        _stats_line("2026-12-02 09:00:10,000", {"cache_write_bytes_complete": 99 * gb}),
        "2026-12-02 10:00:00,000 - autoortho - INFO - AutoOrtho version: new\n",
        _stats_line("2026-12-02 10:00:00,000", {
            "dds_cache_bytes:7": 10 * gb, "tile_buffer_bytes_open:7": 100 * 1024 ** 2,
            "tile_buffer_bytes_closed:7": 300 * 1024 ** 2, "proc_mem_mb:7": 1000,
        }),
        _stats_line("2026-12-02 10:30:00,000", {
            "dds_cache_bytes:7": 11 * gb,
            "cache_write_bytes_complete": 2 * gb, "cache_write_bytes_rows": gb,
            "cache_write_bytes_sidecar": 1024 ** 2, "cache_fsyncs": 900,
            "live_reads_built": 1000, "live_read_us_built_total": 40_000_000,
            "live_reads_waited": 50, "live_read_us_waited_total": 9_000_000,
            "tile_buffer_bytes_open:7": 100 * 1024 ** 2,
            "tile_buffer_bytes_closed:7": 500 * 1024 ** 2, "proc_mem_mb:7": 1200,
            "row_servable_count": 4, "row_servable_ms_total": 400,
        }),
    ]
    log = tmp_path / "autoortho.log"
    log.write_text("".join(lines), encoding="utf-8")
    gates = scorecard.gates_from_log(str(log))
    assert gates["session_minutes"] == 30.0
    w = gates["gate_w"]
    # 3 GB written, 1 GB kept: three times what was kept.
    assert w["texture_written_gb"] == 3.0 and w["texture_kept_gb"] == 1.0
    assert w["open"] is True
    r = gates["gate_r"]
    # 40 s in 30 minutes: 33.3 s per 25 minutes, over 30.
    assert r["built_s_per_25_min"] == 33.3 and r["open"] is True
    m = gates["gate_m"]
    assert m["tile_buffers_median_mb"] in (400, 600)
    assert m["open"] is True  # above a quarter of the worker's memory
    assert gates["row_to_servable"] == {"rows": 4, "mean_ms": 100, "over_1s": 0}


def test_a_log_without_the_counters_gives_no_gates(tmp_path):
    log = tmp_path / "autoortho.log"
    log.write_text(
        _stats_line("2026-12-02 10:00:00,000", {"bytes_dl": 1})
        + _stats_line("2026-12-02 10:01:00,000", {"bytes_dl": 2}),
        encoding="utf-8",
    )
    gates = scorecard.gates_from_log(str(log))
    assert gates["gate_w"] is None and gates["gate_r"] is None and gates["gate_m"] is None


def test_a_long_flight_is_read_across_rotated_logs(tmp_path):
    gb = 1024 ** 3
    log = tmp_path / "autoortho.log"
    (tmp_path / "autoortho.log.1").write_text("".join([
        "2026-12-02 10:00:00,000 - autoortho - INFO - AutoOrtho version: new\n",
        _stats_line("2026-12-02 10:00:00,000", {"dds_cache_bytes:7": 10 * gb}),
        _stats_line("2026-12-02 10:40:00,000", {"dds_cache_bytes:7": 10 * gb,
                                                "cache_write_bytes_complete": gb}),
    ]), encoding="utf-8")
    log.write_text(_stats_line("2026-12-02 11:00:00,000", {
        "dds_cache_bytes:7": 12 * gb, "cache_write_bytes_complete": 2 * gb,
    }), encoding="utf-8")
    gates = scorecard.gates_from_log(str(log))
    assert gates["session_minutes"] == 60.0
    assert gates["gate_w"]["texture_written_gb"] == 2.0
    assert gates["gate_w"]["texture_kept_gb"] == 2.0
    assert gates["gate_w"]["open"] is False

    # The session's start rotated away: counters are read as changes over
    # the window that is left, not as totals over it.
    (tmp_path / "autoortho.log.1").unlink()
    log.write_text("".join([
        _stats_line("2026-12-02 10:40:00,000", {"dds_cache_bytes:7": 10 * gb,
                                                "cache_write_bytes_complete": 5 * gb}),
        _stats_line("2026-12-02 11:00:00,000", {"dds_cache_bytes:7": 11 * gb,
                                                "cache_write_bytes_complete": 6 * gb}),
    ]), encoding="utf-8")
    gates = scorecard.gates_from_log(str(log))
    assert gates["session_minutes"] == 20.0
    assert gates["gate_w"]["texture_written_gb"] == 1.0
    assert gates["gate_w"]["open"] is False


def test_the_cache_kept_survives_the_worker_stopping_before_the_last_line(tmp_path):
    # The worker takes its gauges back when it stops; the parent logs once more.
    gb = 1024 ** 3
    log = tmp_path / "autoortho.log"
    log.write_text("".join([
        _stats_line("2026-12-06 20:00:00,000", {"bytes_dl": 1}),
        _stats_line("2026-12-06 20:59:50,000", {"dds_cache_bytes:7": 3 * gb,
                                                "cache_write_bytes_complete": 3 * gb}),
        _stats_line("2026-12-06 21:00:00,000", {"cache_write_bytes_complete": 4 * gb}),
    ]), encoding="utf-8")
    w = scorecard.gates_from_log(str(log))["gate_w"]
    assert w["texture_written_gb"] == 4.0 and w["texture_kept_gb"] == 3.0
    assert w["excess_gb_per_hour"] == 1.0 and w["open"] is False
