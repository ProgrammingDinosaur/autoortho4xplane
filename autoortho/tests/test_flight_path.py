"""Prediction plan, P1: the true track from positions, and what workers get."""

import math
import time

import pytest

from autoortho import getortho
from autoortho.datareftrack import PathEstimator


def _fly(path, track_at, speed, seconds, t0=0.0, lat=47.0, lon=8.0, step=1.0):
    t = t0
    while t <= t0 + seconds:
        path.add(t, lat, lon)
        track = math.radians(track_at(t))
        lat += speed * step * math.cos(track) / 111320.0
        lon += speed * step * math.sin(track) / (111320.0 * math.cos(math.radians(lat)))
        t += step
    return lat, lon


def test_the_track_is_the_path_flown():
    for track in (3.0, 90.0, 181.0, 357.0):
        path = PathEstimator()
        _fly(path, lambda _t: track, 120.0, 30)
        assert path.track == pytest.approx(track, abs=0.5)
        assert path.turn_rate == pytest.approx(0.0, abs=0.05)


def test_a_turn_has_a_rate():
    path = PathEstimator()
    _fly(path, lambda t: (340.0 + 3.0 * t) % 360.0, 100.0, 30)  # right, through north
    assert path.turn_rate == pytest.approx(3.0, abs=0.2)
    # The track is that of the last five seconds: half of them behind.
    assert abs((path.track - (340.0 + 90.0 - 7.5) + 180) % 360 - 180) < 3.0


def test_a_slow_aircraft_gets_a_longer_baseline():
    path = PathEstimator()
    _fly(path, lambda _t: 45.0, 3.0, 12)
    assert path.track is None  # 36 m flown
    _fly(path, lambda _t: 45.0, 3.0, 25, t0=20.0)
    assert path.track == pytest.approx(45.0, abs=1.0)


def test_a_jump_or_a_gap_starts_again_and_standing_keeps_the_track():
    path = PathEstimator()
    lat, lon = _fly(path, lambda _t: 90.0, 120.0, 20)
    path.add(21.0, lat + 5.0, lon)
    assert path.track is None
    _fly(path, lambda _t: 180.0, 120.0, 10, t0=22.0, lat=lat + 5.0, lon=lon)
    assert path.track == pytest.approx(180.0, abs=0.5)
    path.add(60.0, lat, lon)
    assert path.track is None

    path = PathEstimator()
    lat, lon = _fly(path, lambda _t: 90.0, 60.0, 20)
    for t in range(21, 60):
        path.add(float(t), lat, lon)
    assert path.track is not None and path.turn_rate == 0.0


@pytest.fixture
def worker(monkeypatch):
    """A mount worker: its tracker is fed from the parent's snapshot."""
    from autoortho.datareftrack import DatarefTracker

    tracker = DatarefTracker.__new__(DatarefTracker)
    tracker.__init__()
    monkeypatch.setattr(getortho, "datareftracker", tracker)
    monkeypatch.setattr(getortho, "_shared_flight_state_last_poll", -1e9)
    monkeypatch.setattr(getortho, "_shared_flight_state_timestamp", 0.0)
    state = {
        "lat": 47.0, "lon": 8.0, "alt": 900.0, "hdg": 80.0, "spd": 100.0,
        "local_time_sec": 0.0, "pressure_alt": 3000.0, "sun_pitch": 20.0,
        "timestamp": time.time(), "connected": True, "data_valid": True,
        "has_ever_connected": True,
    }
    monkeypatch.setattr(getortho, "get_stat", lambda name: state)
    return tracker, state


def test_workers_get_the_track_and_the_screen(worker):
    tracker, state = worker
    state.update(track=91.5, turn_rate=-1.0, vertical_speed=4.0, scenery_loading=True,
                 window_width=2560.0, fov_deg=62.0)
    assert getortho._sync_shared_flight_state()
    assert tracker.track == 91.5 and tracker.turn_rate == -1.0
    assert tracker.vertical_speed == 4.0 and tracker.scenery_loading
    assert (tracker.window_width, tracker.fov_deg) == (2560.0, 62.0)
    assert getortho.current_camera()[3] == 91.5


def test_without_a_track_the_heading_stands_in(worker):
    tracker, state = worker
    state["track"] = None
    assert getortho._sync_shared_flight_state()
    assert tracker.track is None and getortho.current_camera()[3] == 80.0
    del state["track"]  # a snapshot without the field
    getortho._shared_flight_state_last_poll = -1e9
    assert getortho._sync_shared_flight_state()
