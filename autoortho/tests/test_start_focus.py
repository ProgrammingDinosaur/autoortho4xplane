"""The start focus: where the aircraft is before X-Plane sends it, from the
first sharp reads, and one pass of warming around it
(orthostreamxp-gap-plan.md, "Start focus")."""

import types

import pytest

from autoortho import getortho, paging_model, start_focus

ZOOM = 16
# Neighbouring ZL16 textures (16 x 16 chunks each).
ROW, COL = 23168, 34320


def _texture(lat, lon, row=0, col=0, maptype="BI", zoom=ZOOM):
    return (row, col, maptype, zoom, lat, lon)


# ------------------------------------------------------------ the switch


@pytest.mark.parametrize("value, on", [(None, True), ("1", True), ("0", False),
                                       ("off", False), ("false", False), ("yes", True)])
def test_the_internal_switch(value, on):
    environ = {} if value is None else {start_focus.ENV_SWITCH: value}
    assert start_focus.enabled(environ) is on


def test_switched_off_it_does_nothing():
    state = start_focus.StartFocus(on=False)
    assert state.done
    for i in range(3):
        assert state.note_read(ROW, COL + 16 * i, ZOOM, 4096, 0) is None
    assert state.focus is None and state.note_position(47.0, 8.0) is None


# ------------------------------------------------------------ the reads


def test_which_reads_reach_past_the_first_64_kb():
    assert start_focus.level_end(4096, 0) == 128 + 4096 * 4096 // 2
    assert start_focus.reaches_past_first_read(4096, 1)
    assert start_focus.reaches_past_first_read(1024, 0)
    assert start_focus.reaches_past_first_read(512, 1)
    assert not start_focus.reaches_past_first_read(256, 0)  # inside the header read
    assert not start_focus.reaches_past_first_read(256, 1)


def test_the_focus_is_the_median_of_three_sharp_textures():
    state = start_focus.StartFocus(on=True)
    keys = [(ROW, COL), (ROW + 16, COL + 32), (ROW + 64, COL + 16)]
    assert state.note_read(*keys[0], ZOOM, 4096, 1) is None
    assert state.note_read(*keys[0], ZOOM, 4096, 0) is None  # the same texture again
    assert state.note_read(*keys[1], ZOOM, 4096, 0) is None
    focus = state.note_read(*keys[2], ZOOM, 4096, 1)
    centres = [paging_model.tile_centre(row, col, ZOOM) for row, col in keys]
    assert focus == (sorted(c[0] for c in centres)[1], sorted(c[1] for c in centres)[1])
    assert state.focus == focus
    assert state.note_read(ROW + 160, COL, ZOOM, 4096, 0) is None  # set once


def test_coarse_and_small_reads_do_not_place_it():
    state = start_focus.StartFocus(on=True)
    for i in range(3):
        assert state.note_read(ROW, COL + 16 * i, ZOOM, 4096, 2) is None
        assert state.note_read(ROW, COL + 16 * i, ZOOM, 4096, 4) is None
        assert state.note_read(ROW, COL + 16 * i, ZOOM, 256, 0) is None
        assert state.note_read(ROW, COL + 16 * i, ZOOM, 4096, None) is None
    assert state.focus is None


def test_a_real_position_first_ends_it():
    state = start_focus.StartFocus(on=True)
    state.note_read(ROW, COL, ZOOM, 4096, 0)
    assert state.note_position(47.0, 8.0) is None
    assert state.done
    for i in range(1, 4):
        assert state.note_read(ROW, COL + 16 * i, ZOOM, 4096, 0) is None
    assert state.focus is None


def test_the_error_is_measured_once_at_the_first_position():
    state = start_focus.StartFocus(on=True)
    for i in range(3):
        state.note_read(ROW, COL + 16 * i, ZOOM, 4096, 0)
    lat, lon = state.focus
    error_km = state.note_position(lat + 0.1, lon)
    assert error_km == pytest.approx(11.1, abs=0.2)
    assert state.error_km == error_km and state.done
    assert state.note_position(lat, lon) is None


# ------------------------------------------------------------ the pass


def test_the_pass_goes_coarse_first_and_nearest_first():
    focus = (47.0, 8.0)
    near = _texture(47.05, 8.0, col=1)  # 5.6 km
    middle = _texture(47.3, 8.0, col=2)  # 33 km
    far = _texture(47.6, 8.0, col=3)  # 67 km
    beyond = _texture(48.2, 8.0, col=4)  # 133 km
    jobs = start_focus.ring_jobs(focus, [beyond, far, near, middle])
    assert jobs == [
        (3, near), (3, middle), (3, far),
        (2, near), (2, middle),
        (1, near),
        (0, near),
    ]


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _counted():
    counts = {}

    def metric(name, n=1):
        counts[name] = counts.get(name, 0) + n

    return counts, metric


def test_the_pass_queues_each_job_and_counts():
    focus = (47.0, 8.0)
    near, middle = _texture(47.05, 8.0, col=1), _texture(47.3, 8.0, col=2)
    asked = []
    clock = _Clock()
    state = start_focus.StartFocus(on=True, clock=clock, sleep=clock.sleep)
    counts, metric = _counted()

    def prefetch(texture, level):
        asked.append((texture[1], level))
        return (5, True) if level == 3 else (0, True)  # finer: already at hand

    assert state.run_ring(focus, lambda: [middle, near], prefetch, metric) == (2, 10)
    assert asked == [(1, 3), (2, 3), (1, 2), (2, 2), (1, 1), (1, 0)]
    assert counts == {"start_ring_textures": 2, "start_ring_chunks": 10}


def test_the_pass_waits_for_capacity_then_gives_up():
    focus = (47.0, 8.0)
    near = _texture(47.05, 8.0, col=1)
    clock = _Clock()
    state = start_focus.StartFocus(on=True, clock=clock, sleep=clock.sleep)
    answers = iter([(0, False), (0, False), (4, False)])
    asked = []

    def prefetch(texture, level):
        asked.append(level)
        return next(answers, (0, False))

    counts, metric = _counted()
    assert state.run_ring(focus, lambda: [near], prefetch, metric) == (1, 4)
    assert asked[:3] == [3, 3, 3]  # tried again after no capacity
    assert clock.now >= start_focus.PASS_SECONDS  # then the pass ran out of time
    assert counts["start_ring_chunks"] == 4


def test_a_failed_warm_is_not_tried_again():
    focus = (47.0, 8.0)
    near = _texture(47.05, 8.0, col=1)
    state = start_focus.StartFocus(on=True, sleep=lambda s: pytest.fail("slept"))
    asked = []

    def prefetch(texture, level):
        asked.append(level)
        raise RuntimeError("no tile")

    counts, metric = _counted()
    assert state.run_ring(focus, lambda: [near], prefetch, metric) == (1, 0)
    assert asked == [3, 2, 1, 0]
    assert counts == {"start_ring_textures": 1}


def test_the_first_position_stops_the_pass():
    focus = (47.0, 8.0)
    textures = [_texture(47.0 + 0.01 * i, 8.0, col=i) for i in range(5)]
    state = start_focus.StartFocus(on=True)
    asked = []

    def prefetch(texture, level):
        asked.append(texture[1])
        if len(asked) == 2:
            state.note_position(47.0, 8.0)
        return 1, True

    assert state.run_ring(focus, lambda: textures, prefetch) == (2, 2)
    assert asked == [0, 1]


def test_the_pass_runs_on_its_own_thread():
    state = start_focus.StartFocus(on=True)
    assert state.start_ring(lambda: [], lambda t, l: (0, True)) is None  # no focus yet
    for i in range(3):
        state.note_read(ROW, COL + 16 * i, ZOOM, 4096, 0)
    asked = []
    thread = state.start_ring(
        lambda: [_texture(*state.focus, row=ROW, col=COL)],
        lambda texture, level: asked.append(level) or (1, True),
    )
    thread.join(5.0)
    assert thread.name == "StartRing" and thread.daemon
    assert asked == [3, 2, 1, 0]


# ------------------------------------------------------------ getortho


class _Queue:
    def __init__(self, textures):
        self._textures = textures

    def textures(self):
        return list(self._textures)


@pytest.fixture
def glue(monkeypatch):
    # The old start focus: AO_START_WARM=0 (test_start_warm.py has the new).
    monkeypatch.setattr(
        getortho, "start_warm_state",
        start_focus.StartWarm(None, settings=start_focus.WarmSettings({"AO_START_WARM": "0"})),
    )
    state = start_focus.StartFocus(on=True)
    monkeypatch.setattr(getortho, "start_focus_state", state)
    camera = {"value": None}
    monkeypatch.setattr(getortho, "current_camera", lambda: camera["value"])
    bumps = []
    monkeypatch.setattr(getortho, "bump", lambda key, n=1: bumps.append((key, n)))
    calls = []
    monkeypatch.setattr(
        getortho.spatial_prefetcher, "_prefetch_tile",
        lambda row, col, zoom, maptype=None, **kw: calls.append((row, col, zoom, maptype, kw))
        or (2, True),
    )
    monkeypatch.setattr(getortho.spatial_prefetcher, "_tile_cacher", object())
    lat, lon = paging_model.tile_centre(ROW, COL + 16, ZOOM)
    monkeypatch.setattr(
        getortho, "terrain_load_ahead",
        _Queue([(ROW, COL + 16, "BI", ZOOM, lat, lon)]),
    )
    return types.SimpleNamespace(state=state, camera=camera, bumps=bumps, calls=calls)


def _wanted(row, col, mip=0, width=4096):
    getortho.note_texture_wanted(f"{row}_{col}_{ZOOM}", row, col, ZOOM, width, mip)


def test_sharp_reads_set_the_focus_and_warm_the_loaded_textures(glue):
    for i in range(3):
        _wanted(ROW, COL + 16 * i)
    assert glue.state.focus is not None
    glue.state._thread.join(5.0)
    assert ("start_focus_set", 1) in glue.bumps
    assert [call[4]["first_mip"] for call in glue.calls] == [3, 2, 1, 0]
    for row, col, zoom, maptype, kw in glue.calls:
        assert (row, col, zoom, maptype) == (ROW, COL + 16, ZOOM, "BI")
        assert kw["source"] == "start" and kw["imminent"] is True
        assert kw["due_s"] == start_focus.RING_DUE_S[kw["first_mip"]]
    assert ("start_ring_textures", 1) in glue.bumps
    assert ("start_ring_chunks", 2) in glue.bumps


def test_coarse_reads_leave_the_focus_unset(glue):
    for i in range(3):
        _wanted(ROW, COL + 16 * i, mip=3)
    assert glue.state.focus is None and glue.calls == []


def test_the_first_position_hands_over(glue, caplog):
    for i in range(3):
        _wanted(ROW, COL + 16 * i)
    glue.state._thread.join(5.0)
    lat, lon = glue.state.focus
    glue.camera["value"] = (lat, lon + 0.1, 1000.0, 90.0, 0.0)
    with caplog.at_level("INFO"):
        _wanted(ROW + 32, COL)
    assert glue.state.done
    assert glue.state.error_km == pytest.approx(7.6, abs=0.3)
    assert "start_focus_error_km=" in caplog.text


def test_with_a_position_before_any_sharp_read_nothing_is_warmed(glue):
    glue.camera["value"] = (47.0, 8.0, 1000.0, 90.0, 0.0)
    for i in range(3):
        _wanted(ROW, COL + 16 * i)
    assert glue.state.done and glue.state.focus is None
    assert glue.calls == [] and ("start_focus_set", 1) not in glue.bumps


def test_it_never_raises_into_the_read(glue, monkeypatch):
    calls = []

    def broken_once():
        calls.append(1)
        if len(calls) == 1:  # the start focus's look
            raise RuntimeError("telemetry")
        return None

    monkeypatch.setattr(getortho, "current_camera", broken_once)
    _wanted(ROW, COL)
    assert len(calls) == 2  # the paging sample after it still ran


def test_without_the_load_ahead_there_is_nothing_to_warm(glue, monkeypatch):
    monkeypatch.setattr(getortho, "terrain_load_ahead", None)
    for i in range(3):
        _wanted(ROW, COL + 16 * i)
    glue.state._thread.join(5.0)
    assert glue.calls == []
