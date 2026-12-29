"""The position of the next flight, before X-Plane has a camera."""
import json
import os
from types import SimpleNamespace as NS

import pytest

from autoortho.photogrammetry import opening
from autoortho.photogrammetry.airports import Airports


def saved(lat=19.436714, lon=-99.07428, start=None):
    time_ = {"local_time": {"day_of_year": 359, "latitude": lat, "longitude": lon, "time_in_24_hours": 15.8}}
    start = {"runway_start": {"airport_id": "MMMX", "runway": "05L"}} if start is None else start
    return f"I\n1100 Version\n_airport MMMX\n_last_start {json.dumps(start)}\n\n_time {json.dumps(time_)}\n"


@pytest.mark.parametrize("start,expected", [
    ({"runway_start": {"airport_id": "MMMX", "runway": "05L"}},
     ((19.436714, -99.07428), {"airport": "MMMX", "runway": "05L"})),
    ({"ramp_start": {"airport_id": "MMMX", "ramp": "Gate 12"}},
     ((19.436714, -99.07428), {"airport": "MMMX", "ramp": "Gate 12"})),
    # Ten miles out on final. The runway is not where the flight begins.
    ({"runway_start": {"airport_id": "MMMX", "runway": "05L", "final_distance_in_nautical_miles": 10}},
     ((19.436714, -99.07428), {})),
    ({"lle_air_start": {"latitude": 20.5, "longitude": -100.25, "elevation_in_meters": 3000}},
     ((20.5, -100.25), {})),
    ({"lle_air_start": {"latitude": "north", "longitude": -100.25}}, ((19.436714, -99.07428), {})),
    ([], ((19.436714, -99.07428), {})),
])
def test_saved_flight(start, expected):
    assert opening.read(saved(start=start)) == expected


@pytest.mark.parametrize("text", [
    "", "I\n1100 Version\n", "_time {\n", "_time []\n", saved(0, 0), saved(89.9, 12), saved(float("nan"), 12),
    '_time {"local_time": {"latitude": true, "longitude": 10}}\n',
])
def test_unusable_flight(text):
    assert opening.read(text) is None


def test_only_a_running_simulator_counts_and_a_new_flight_wins(tmp_path, monkeypatch):
    path = tmp_path/"Output"/"preferences"/"Freeflight.prf"
    path.parent.mkdir(parents=True)
    path.write_text(saved(), encoding="utf-8")
    running, planned = [], []
    monkeypatch.setattr(opening.install, "_running", lambda: bool(running))
    monkeypatch.setattr("autoortho.photogrammetry.building_pack.departure", lambda: planned and planned[0])
    source = opening.Opening(tmp_path)
    assert source.place(1.) is None and not source.chosen
    running.append(1)
    assert source.place(1.5) is None  # One look per second.
    assert source.place(2.)[1] == {"airport": "MMMX", "runway": "05L"} and not source.chosen
    planned.append((40.64, -73.78))
    assert source.place(3.) == ((40.64, -73.78), {})
    path.write_text(saved(20.52, -103.31, {"ramp_start": {"airport_id": "MMGL", "ramp": "A1"}}), encoding="utf-8")
    later = path.stat().st_mtime_ns+10**9  # A coarse file clock may not see two writes this close.
    os.utime(path, ns=(later, later))
    assert source.place(4.5) == ((20.52, -103.31), {"airport": "MMGL", "ramp": "A1"}) and source.chosen


def test_missing_and_oversized_files(tmp_path, monkeypatch):
    monkeypatch.setattr(opening.install, "_running", lambda: True)
    monkeypatch.setattr("autoortho.photogrammetry.building_pack.departure", lambda: None)
    assert opening.Opening(tmp_path).place(1.) is None
    path = tmp_path/"Output"/"preferences"/"Freeflight.prf"
    path.parent.mkdir(parents=True)
    path.write_text(saved()+"x"*opening.MAX_FILE, encoding="utf-8")
    assert opening.Opening(tmp_path).place(1.) is None


def test_exact_runway_end_and_parking_spot(tmp_path):
    lines = ("1 7316 0 0 MMMX Mexico City\n"
             "100 45.00 1 0 0.25 1 3 0 05L 19.429700 -99.088600 0 0 3 0 0 1 23R 19.444900 -99.054400 0 0 3 0 0 1\n"
             "1300 19.435000 -99.072000 90.00 gate jets Gate 12 west\n").encode()
    path = tmp_path/"apt.dat"
    path.write_bytes(b"I\n1100 Version\n\n"+lines)
    at = 19.436714, -99.07428
    db = NS(grid={(19, -100): [(*at, path, 16, len(lines))]})
    find = lambda **place: Airports.start(db, at, place)
    assert find(airport="MMMX", runway="05L") == (19.4297, -99.0886)
    assert find(airport="MMMX", runway="23R") == (19.4449, -99.0544)
    assert find(airport="MMMX", ramp="Gate 12 west") == (19.435, -99.072)
    assert find(airport="MMMX", runway="13") is None
    assert find(airport="MMGL", runway="05L") is None
    assert find(airport="MMMX") is None
