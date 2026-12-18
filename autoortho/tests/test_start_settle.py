"""The start warm's first plan at a fixed time after X-Plane's first level-0
read (ref1load, 2026-12-15: the slow-mode race).

The focus evidence of a texture native code opened reached the start warm
only at the native read drain's next pass (once a second), so the first plan
came 0.05 to 0.95 s after the read, by the drain's phase. A plan made in the
second X-Plane opens the nearest textures raced those opens (147 to 203 s of
waits against 107 s). Now the evidence comes at once, at the switch to a live
tile (AO_START_FOCUS_AT_ONCE), and the first plan waits a fixed settle after
it (AO_START_PLAN_SETTLE_S, 0.9 s)."""

import types

import pytest

from autoortho import disk_texture, getortho, read_pattern, start_focus
from autoortho.tests.test_start_warm import (
    COL,
    ROW,
    ZOOM,
    Clock,
    FakeGlue,
    _centre,
    _level0_read,
    _prep,
    _ring,
)


def _warm(glue, clock, **environ):
    settings = start_focus.WarmSettings({k: str(v) for k, v in environ.items()})
    return start_focus.StartWarm(glue, settings=settings, clock=clock)


# ---------------------------------------------------------------------------
# The settle
# ---------------------------------------------------------------------------

def test_the_defaults():
    s = start_focus.WarmSettings({})
    assert s.plan_settle_s == pytest.approx(0.9)
    assert s.focus_at_once is True
    s = start_focus.WarmSettings({
        "AO_START_PLAN_SETTLE_S": "0", "AO_START_FOCUS_AT_ONCE": "0",
    })
    assert s.plan_settle_s == 0.0 and s.focus_at_once is False
    # Out of range or wrong: bounded, or the default.
    assert start_focus.WarmSettings({"AO_START_PLAN_SETTLE_S": "99"}).plan_settle_s == 10.0
    assert start_focus.WarmSettings({"AO_START_PLAN_SETTLE_S": "x"}).plan_settle_s == pytest.approx(0.9)


def test_the_first_plan_waits_for_the_settle_after_the_first_evidence():
    clock = Clock()
    glue = FakeGlue(_ring(1))
    warm = _warm(glue, clock)
    warm.run_once()  # prepared before the focus
    _level0_read(warm)
    delay = warm.run_once()
    assert glue.jobs == [] and glue.requests == []
    assert warm.plans == 0
    assert warm.counts["start_plan_settles"] == 1
    # It wakes for the end of the settle, not a round later.
    assert 0.0 < delay <= 0.9 + 1e-9
    clock.now += 0.5
    warm.run_once()
    assert warm.plans == 0 and glue.jobs == []
    assert warm.counts["start_plan_settles"] == 1  # counted once
    clock.now += 0.41
    warm.run_once()
    assert warm.plans == 1
    assert glue.jobs or glue.requests
    assert warm.counts["start_plan_settle_ms"] == 910
    assert warm.counts["start_focus_set"] == 1
    # The first plan's own queuing, apart from the settle.
    assert warm.counts.get("start_first_round_ms", 0) == 0
    assert warm.counts["start_queue_samples"] == 1


def test_the_focus_planned_is_the_one_at_the_end_of_the_settle():
    clock = Clock()
    glue = FakeGlue(_ring(2))
    warm = _warm(glue, clock)
    _level0_read(warm)
    warm.run_once()
    clock.now += 0.3
    _level0_read(warm, col=COL + 16)
    warm.run_once()
    assert warm.plans == 0
    clock.now += 0.7
    warm.run_once()
    a, b = _centre(), _centre(col=COL + 16)
    assert warm.estimate.planned == pytest.approx(((a[0] + b[0]) / 2, (a[1] + b[1]) / 2))
    # The settle is timed from the first evidence, not from the last move.
    assert warm.counts["start_plan_settle_ms"] == 1000
    assert warm.counts.get("start_focus_moves", 0) == 0


def test_reads_go_on_during_the_settle():
    clock = Clock()
    prep = _prep()
    glue = FakeGlue([prep])
    warm = _warm(glue, clock)
    _level0_read(warm)
    tile = glue.tile(prep)
    assert warm.on_level_read(tile, 1, built=False, whole=False, priority=0) == "unstarted"
    warm.run_once()
    assert warm.plans == 0
    # The read's level is asked for at once, at its own priority + 1.
    assert any(r[0] == prep.key and r[1] == 1 and r[2] == 1 for r in glue.requests)


def test_a_position_is_planned_around_at_once():
    clock = Clock()
    glue = FakeGlue(_ring(1))
    lat, lon = _centre()
    glue.cam = (lat, lon, 0.0, 0.0, 0.0)
    warm = _warm(glue, clock)
    warm.run_once()
    assert warm.plans == 1
    assert warm.counts.get("start_plan_settles", 0) == 0


def test_with_the_settle_off_it_plans_at_once():
    clock = Clock()
    glue = FakeGlue(_ring(1))
    warm = _warm(glue, clock, AO_START_PLAN_SETTLE_S=0)
    _level0_read(warm)
    warm.run_once()
    assert warm.plans == 1
    assert warm.counts.get("start_plan_settle_ms", 0) == 0
    assert warm.counts.get("start_plan_settles", 0) == 0


def test_moves_after_the_first_plan_are_planned_at_once():
    clock = Clock()
    glue = FakeGlue(_ring(2))
    warm = _warm(glue, clock)
    _level0_read(warm)
    warm.run_once()
    clock.now += 1.0
    warm.run_once()
    assert warm.plans == 1
    _level0_read(warm, col=COL + 32)
    warm.run_once()
    assert warm.plans == 2
    assert warm.counts["start_focus_moves"] == 1
    assert warm.counts["start_plan_settles"] == 1


def test_a_new_start_settles_again():
    clock = Clock()
    glue = FakeGlue(_ring(1))
    warm = _warm(glue, clock)
    _level0_read(warm)
    warm.run_once()
    clock.now += 1.0
    warm.run_once()
    assert warm.plans == 1
    glue.is_starting = False
    warm.run_once()
    glue.is_starting = True
    warm.run_once()  # armed again: a new start
    _level0_read(warm)
    warm.run_once()
    assert warm.plans == 1
    assert warm.counts["start_plan_settles"] == 2
    clock.now += 1.0
    warm.run_once()
    assert warm.plans == 2


# ---------------------------------------------------------------------------
# The evidence at once
# ---------------------------------------------------------------------------

def _natively_classified(width=8192):
    texture = types.SimpleNamespace(
        classified_natively=True,
        _levels=disk_texture.mip_layout(width, width, "BC1"),
    )
    return lambda offset, length: disk_texture.DiskTexture.wanted_after_native_header(
        texture, offset, length
    ), texture


def test_xplanes_first_level0_read_after_a_native_header_is_level0():
    wanted, texture = _natively_classified()
    chunk = read_pattern.XPLANE_CHUNK
    # On from where the header chunk ended: level 0, at once.
    assert wanted(chunk, chunk) == 0
    # A read at the start of a level wants that level.
    level2 = texture._levels[2]
    assert wanted(level2.startpos, 65536) == 2
    # A read inside level 0 elsewhere says nothing.
    assert wanted(2 * 1024 * 1024, 1024 * 1024) is None
    # The second piece of a split header chunk says nothing either.
    assert wanted(32768, 32768) is None


def test_an_open_python_classifies_reports_nothing_here():
    wanted, texture = _natively_classified()
    texture.classified_natively = False
    assert wanted(read_pattern.XPLANE_CHUNK, 65536) is None


def test_the_live_tiles_own_classifier_misses_that_read():
    # Why the evidence waited for the drain: a fresh cursor (the live tile's)
    # does not place the read on from the header chunk.
    levels = disk_texture.mip_layout(8192, 8192, "BC1")
    chunk = read_pattern.XPLANE_CHUNK
    _header, wanted, _first = read_pattern.classify(
        levels, read_pattern.ReadCursor(), chunk, chunk
    )
    assert wanted is None


def test_note_start_focus_read_places_the_focus_at_once(monkeypatch):
    clock = Clock()
    warm = _warm(FakeGlue([]), clock)
    monkeypatch.setattr(getortho, "start_warm_state", warm)
    counted = []
    monkeypatch.setattr(getortho, "bump", lambda name, n=1: counted.append(name))
    getortho.note_start_focus_read(ROW, COL, ZOOM, 8192, 0)
    assert warm.estimate.focus == pytest.approx(_centre())
    assert warm.estimate.source == "level0"
    assert counted == ["start_focus_evidence_at_once"]


def test_after_the_first_plan_moves_are_left_to_the_drain(monkeypatch):
    clock = Clock()
    glue = FakeGlue(_ring(2))
    warm = _warm(glue, clock)
    monkeypatch.setattr(getortho, "start_warm_state", warm)
    counted = []
    monkeypatch.setattr(getortho, "bump", lambda name, n=1: counted.append(name))
    getortho.note_start_focus_read(ROW, COL, ZOOM, 8192, 0)
    warm.run_once()
    clock.now += 1.0
    warm.run_once()
    assert warm.plans == 1
    getortho.note_start_focus_read(ROW, COL + 32, ZOOM, 8192, 0)
    assert warm.estimate.focus == pytest.approx(_centre())
    assert counted == ["start_focus_evidence_at_once"]


def test_the_at_once_evidence_is_counted_only_when_the_estimate_takes_it(monkeypatch):
    clock = Clock()
    warm = _warm(FakeGlue([]), clock)
    monkeypatch.setattr(getortho, "start_warm_state", warm)
    counted = []
    monkeypatch.setattr(getortho, "bump", lambda name, n=1: counted.append(name))
    # A small texture's level 0 is its first read: no evidence.
    getortho.note_start_focus_read(ROW, COL, ZOOM, 256, 0)
    assert warm.estimate.focus is None and counted == []
    getortho.note_start_focus_read(ROW, COL, ZOOM, 8192, 0)
    assert counted == ["start_focus_evidence_at_once"]
    # After a real position the estimate takes no read.
    other = _warm(FakeGlue([]), clock)
    monkeypatch.setattr(getortho, "start_warm_state", other)
    other.estimate.note_position(*_centre())
    getortho.note_start_focus_read(ROW, COL, ZOOM, 8192, 0)
    assert counted == ["start_focus_evidence_at_once"]


def test_note_evidence_says_what_was_taken():
    estimate = start_focus.FocusEstimate(level0=False, clock=Clock())
    # The old rule: three sharp textures; the first two are taken, unmoved.
    assert estimate.note_evidence(ROW, COL, ZOOM, 8192, 1) == (True, False)
    assert estimate.note_evidence(ROW, COL, ZOOM, 8192, 1) == (False, False)
    assert estimate.note_evidence(ROW, COL + 16, ZOOM, 8192, 1) == (True, False)
    assert estimate.note_evidence(ROW, COL + 32, ZOOM, 8192, 1) == (True, True)
    assert estimate.note_evidence(ROW, COL, ZOOM, 8192, 3) == (False, False)


def test_note_start_focus_read_with_the_switch_off_leaves_it_to_the_drain(monkeypatch):
    clock = Clock()
    warm = _warm(FakeGlue([]), clock, AO_START_FOCUS_AT_ONCE=0)
    monkeypatch.setattr(getortho, "start_warm_state", warm)
    getortho.note_start_focus_read(ROW, COL, ZOOM, 8192, 0)
    assert warm.estimate.focus is None


def test_note_start_focus_read_never_raises(monkeypatch):
    monkeypatch.setattr(getortho, "start_warm_state", None)
    getortho.note_start_focus_read(ROW, COL, ZOOM, 8192, 0)


def test_note_start_focus_read_ignores_coarse_levels_and_the_old_focus(monkeypatch):
    clock = Clock()
    warm = _warm(FakeGlue([]), clock)
    monkeypatch.setattr(getortho, "start_warm_state", warm)
    getortho.note_start_focus_read(ROW, COL, ZOOM, 8192, 3)
    getortho.note_start_focus_read(ROW, COL, ZOOM, 8192, None)
    assert warm.estimate.focus is None
    old = _warm(FakeGlue([]), clock, AO_START_WARM=0)
    monkeypatch.setattr(getortho, "start_warm_state", old)
    called = []
    monkeypatch.setattr(getortho, "_note_start_focus", lambda *a: called.append(a))
    getortho.note_start_focus_read(ROW, COL, ZOOM, 8192, 0)
    assert called == []


def test_the_mount_feeds_the_switching_read(monkeypatch):
    from autoortho import autoortho_fuse

    seen = []
    monkeypatch.setattr(
        getortho, "note_start_focus_read",
        lambda row, col, zoom, width, mip: seen.append((row, col, zoom, width, mip)),
    )
    wanted, texture = _natively_classified()
    texture.width = 8192
    texture.wanted_after_native_header = wanted
    direct = types.SimpleNamespace(texture=texture)
    autoortho_fuse._note_switch_read(direct, ROW, COL, ZOOM, read_pattern.XPLANE_CHUNK, 65536)
    assert seen == [(ROW, COL, ZOOM, 8192, 0)]
    # A read that says nothing is not fed; a texture without the method is
    # left alone; nothing raises.
    autoortho_fuse._note_switch_read(direct, ROW, COL, ZOOM, 2 * 1024 * 1024, 65536)
    autoortho_fuse._note_switch_read(types.SimpleNamespace(texture=object()), ROW, COL, ZOOM, 0, 1)
    autoortho_fuse._note_switch_read(None, ROW, COL, ZOOM, 0, 1)
    assert len(seen) == 1
