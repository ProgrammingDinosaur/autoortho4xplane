"""Live read time by phase, level and ledger cause, quality by level, and how
far the level builder had got when a read had to build (OrthoStreamXP gap
plan: the measure analyst's pieces 4 and 8, IN-4's read-path line).

* ``live_reads_<kind>_<phase>`` and ``live_read_us_<kind>_<phase>``: every
  live read by kind (header, built, waited) and phase (start, flight).
* A read that waited 50 ms or more: ``live_wait_us_<phase>_<level>`` and
  ``live_waits_<phase>_<level>``, and in flight what the prefetch ledger had
  done for the tile: ``live_wait_us_flight_<cause>``, ``live_waits_flight_<cause>``.
* ``reads_wanted_<real|standin>_mm<n>``: OrthoStreamXP's quality unit by level.
* ``level_read_job_<state>_l<n>``: a read that must build the level it wants.
"""

import time
import types

import pytest

from autoortho import getortho, prefetch_ledger

CHUNK = 65536


@pytest.fixture
def tile(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    t = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    yield t
    t.close()


@pytest.fixture
def bumps(monkeypatch):
    counted = {}

    def bump(key, n=1):
        counted[key] = counted.get(key, 0) + n

    monkeypatch.setattr(getortho, "bump", bump)
    monkeypatch.setattr(getortho, "bump_many", lambda counters: None)
    return counted


@pytest.fixture
def ledger(monkeypatch):
    fresh = prefetch_ledger.PrefetchLedger()
    monkeypatch.setattr(getortho, "tile_ledger", fresh)
    return fresh


def _outcome(tile, kind, level, *, waited_s, band="near", starting=False,
             header=False):
    mm = tile.dds.mipmap_list[level]
    tile._note_read_outcome(
        "header" if header else kind, mm.startpos, mm.startpos + 4096,
        mm.startpos, level, None if header else level, kind == "built",
        None if header else band, starting, time.monotonic() - waited_s,
    )


def _keys(counted, prefix):
    return {key for key in counted if key.startswith(prefix)}


# ------------------------------------------------------------ phase and level


def test_a_read_in_flight_counts_its_time_by_phase(tile, bumps, ledger):
    _outcome(tile, "built", 2, waited_s=0.001)
    assert bumps["live_reads_built_flight"] == 1
    assert bumps["live_read_us_built_flight"] >= 1000
    assert not _keys(bumps, "live_wait_us_")


def test_a_read_while_the_flight_starts_counts_as_start(tile, bumps, ledger):
    _outcome(tile, "waited", 1, waited_s=0.2, starting=True)
    assert bumps["live_reads_waited_start"] == 1
    assert bumps["live_wait_us_start_mm1"] >= 200_000
    assert bumps["live_waits_start_mm1"] == 1
    # The ledger explains waits in flight only.
    assert not _keys(bumps, "live_wait_us_flight_")


def test_a_wait_in_flight_counts_its_ledger_cause(tile, bumps, ledger):
    key = prefetch_ledger.ledger_key(tile.row, tile.col, tile.tilename_zoom)
    ledger.note_queued(key, 1, "paging", time.monotonic() - 30.0)
    _outcome(tile, "waited", 1, waited_s=0.2)
    assert bumps["live_wait_us_flight_mm1"] >= 200_000
    assert bumps["live_waits_flight_late"] == 1  # queued, not done in time
    assert bumps["live_wait_us_flight_late"] >= 200_000


def test_a_tile_prefetch_never_queued_is_never(tile, bumps, ledger):
    _outcome(tile, "waited", 0, waited_s=0.1)
    assert bumps["live_waits_flight_never"] == 1
    assert bumps["live_waits_flight_mm0"] == 1


def test_short_waits_are_not_counted_as_waits(tile, bumps, ledger):
    _outcome(tile, "waited", 1, waited_s=0.01)
    assert bumps["live_reads_waited_flight"] == 1
    assert not _keys(bumps, "live_wait")


def test_a_slow_read_of_built_bytes_is_not_a_wait(tile, bumps, ledger):
    _outcome(tile, "built", 1, waited_s=0.2)
    assert not _keys(bumps, "live_wait")


def test_a_slow_header_chunk_counts_as_hdr_without_a_cause(tile, bumps, ledger, monkeypatch):
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    _outcome(tile, "header", 0, waited_s=0.2, header=True)
    assert bumps["live_reads_header_flight"] == 1
    assert bumps["live_waits_flight_hdr"] == 1
    assert not (_keys(bumps, "live_waits_flight_") - {"live_waits_flight_hdr"})


def test_coarse_levels_share_the_last_level_key(tile, bumps, ledger):
    _outcome(tile, "waited", 7, waited_s=0.1)
    assert bumps["live_waits_flight_mm5"] == 1


def test_a_whole_read_counts_its_wait(tile, bumps, ledger, monkeypatch):
    """Through the read: X-Plane's read of level 1 waits 60 ms for its build."""
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)

    def slow_build(*_args, **_kwargs):
        time.sleep(0.06)
        return True

    monkeypatch.setattr(tile, "get_bytes", slow_build)
    monkeypatch.setattr(tile, "get_mipmap", slow_build)
    monkeypatch.setattr(tile, "_note_late", lambda *a, **k: None)
    monkeypatch.setattr(tile, "_note_near_miss", lambda *a, **k: None)
    mm1 = tile.dds.mipmap_list[1]
    tile._read_dds_bytes_budgeted(mm1.startpos, CHUNK, getortho.TimeBudget(5))
    assert bumps["live_reads_waited"] == 1
    assert bumps["live_reads_waited_flight"] == 1
    assert bumps["live_waits_flight_mm1"] == 1
    assert bumps["live_waits_flight_never"] == 1


# ------------------------------------------------------------ quality by level


def _read_level(tile, monkeypatch, level):
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    monkeypatch.setattr(tile, "get_bytes", lambda *a, **k: True)
    monkeypatch.setattr(tile, "get_mipmap", lambda *a, **k: True)
    monkeypatch.setattr(tile, "_note_late", lambda *a, **k: None)
    monkeypatch.setattr(tile, "_note_near_miss", lambda *a, **k: None)
    mm = tile.dds.mipmap_list[level]
    tile._read_dds_bytes_budgeted(mm.startpos, 4096, getortho.TimeBudget(5))


def test_reads_of_a_wanted_level_count_by_level(tile, bumps, monkeypatch):
    mm = tile.dds.mipmap_list[3]
    tile.dds.replace_mipmap_dense(3, b"\x01" * mm.length)
    _read_level(tile, monkeypatch, 3)
    assert bumps["reads_wanted_real"] == 1
    assert bumps["reads_wanted_real_mm3"] == 1
    _read_level(tile, monkeypatch, 2)  # not built: served stretched
    assert bumps["reads_wanted_standin_mm2"] == 1


def test_coarse_wanted_levels_count_as_level_five(tile, bumps, monkeypatch):
    _read_level(tile, monkeypatch, 7)
    assert bumps["reads_wanted_standin_mm5"] == 1


# ------------------------------------------------------------ level jobs (IN-4)


def _queue(monkeypatch, state_of=None):
    queue = types.SimpleNamespace()
    if state_of is not None:
        queue.state_of = state_of
    monkeypatch.setattr(getortho, "level_build_queue", queue)
    return queue


def test_a_read_that_builds_its_level_counts_the_job_state(tile, bumps, monkeypatch):
    asked = []
    _queue(monkeypatch, lambda key, level: asked.append((key, level)) or "queued")
    _read_level(tile, monkeypatch, 3)
    assert bumps["level_read_job_queued_l3"] == 1
    assert asked == [((tile.row, tile.col, tile.maptype, tile.tilename_zoom), 3)]


def test_no_job_counts_as_none(tile, bumps, monkeypatch):
    _queue(monkeypatch, lambda key, level: None)
    _read_level(tile, monkeypatch, 3)
    assert bumps["level_read_job_none_l3"] == 1


@pytest.mark.parametrize("queue", ["off", "without_state_of"])
def test_a_builder_without_state_of_counts_as_none(tile, bumps, monkeypatch, queue):
    if queue == "off":
        monkeypatch.setattr(getortho, "level_build_queue", None)
    else:
        _queue(monkeypatch)
    _read_level(tile, monkeypatch, 3)
    assert bumps["level_read_job_none_l3"] == 1


def test_a_level_built_at_arrival_counts_no_job(tile, bumps, monkeypatch):
    _queue(monkeypatch, lambda key, level: "ended")
    mm = tile.dds.mipmap_list[3]
    tile.dds.replace_mipmap_dense(3, b"\x01" * mm.length)
    _read_level(tile, monkeypatch, 3)
    assert not _keys(bumps, "level_read_job_")


def test_level_zero_counts_no_job(tile, bumps, monkeypatch):
    _queue(monkeypatch, lambda key, level: "queued")
    monkeypatch.setattr(tile, "_note_mm0_presence", lambda: None)
    monkeypatch.setattr(tile, "get_bytes", lambda *a, **k: True)
    monkeypatch.setattr(tile, "get_mipmap", lambda *a, **k: True)
    monkeypatch.setattr(tile, "_read_with_mm0_sealing", lambda o, n: bytes(n))
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    tile._read_dds_bytes_budgeted(0, CHUNK, getortho.TimeBudget(5))  # header
    tile._read_dds_bytes_budgeted(CHUNK, CHUNK, getortho.TimeBudget(5))  # wants 0
    assert not _keys(bumps, "level_read_job_")


def test_a_failing_state_of_never_breaks_the_read(tile, bumps, monkeypatch):
    def broken(key, level):
        raise RuntimeError("boom")

    _queue(monkeypatch, broken)
    _read_level(tile, monkeypatch, 3)
    assert not _keys(bumps, "level_read_job_")
    assert bumps["live_reads_waited"] == 1
