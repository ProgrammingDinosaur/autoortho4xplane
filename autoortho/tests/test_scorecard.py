"""Prediction plan, P0: the scorecard read from a flight's read trace."""

import math
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "tools", "bench"))

import scorecard  # noqa: E402

from autoortho import paging_model  # noqa: E402

SIZE_8192_BC1 = 44739384  # what pydds lays out (checked against it)
SIZE_4096_BC1 = 11184952
CHUNK = 65536


def test_layouts_match_the_dds_files_autoortho_writes():
    assert scorecard.dds_width(SIZE_8192_BC1) == 8192
    assert scorecard.dds_width(SIZE_4096_BC1) == 4096
    assert scorecard.dds_width(22369776) == 4096  # BC3
    assert scorecard.dds_width(12345) is None
    levels = scorecard.dds_levels(SIZE_8192_BC1)
    assert levels[0].startpos == 128
    assert levels[4].startpos == 44564608
    assert levels[-1].endpos == SIZE_8192_BC1


def _reads_for(level, size, path, t, fh=None):
    """X-Plane's reads for one level: the header chunk, then from the 64 KB
    chunk holding the level's start to the end of the file."""
    levels = scorecard.dds_levels(size)
    events = [{"t": t, "op": "read", "path": path, "offset": 0, "length": CHUNK,
               "got": CHUNK, "tier": "live", "ms": 5.0, "fh": fh}]
    offset = CHUNK if level == 0 else levels[level].startpos // CHUNK * CHUNK
    while offset < size:
        got = min(CHUNK, size - offset)
        events.append({"t": t, "op": "read", "path": path, "offset": offset,
                       "length": CHUNK, "got": got, "tier": "live", "ms": 5.0, "fh": fh})
        offset += CHUNK
    return events


def test_opens_get_their_level_from_reads_or_from_native_samples():
    live = "/textures/100_200_BI16.dds"
    ready = "/textures/116_200_BI16.dds"
    events = [
        {"t": 1.0, "op": "open", "path": live, "tier": "live", "size": SIZE_8192_BC1},
        *_reads_for(2, SIZE_8192_BC1, live, 1.1),
        {"t": 1.2, "op": "release", "path": live},
        {"t": 2.0, "op": "open", "path": ready, "tier": "direct", "native": True, "fh": 9,
         "size": SIZE_8192_BC1},
        {"t": 2.1, "op": "release", "path": ready, "fh": 9, "native_reads": 4, "levels": [3, 1]},
        # An open that read nothing (X-Plane's probes).
        {"t": 3.0, "op": "open", "path": ready, "tier": "direct", "native": True, "fh": 10},
        {"t": 3.1, "op": "release", "path": ready, "fh": 10, "native_reads": 0},
    ]
    opens = scorecard.texture_opens(events)
    assert [o.level for o in opens] == [2, 1, None]
    assert [o.served for o in opens] == ["built", "ready", None]
    assert opens[0].live_ms > 0


def test_old_traces_get_the_size_from_the_short_read_at_the_end():
    path = "/textures/100_200_BI16.dds"
    events = [
        {"t": 1.0, "op": "open", "path": path, "tier": "live"},
        *_reads_for(4, SIZE_8192_BC1, path, 1.1),
        {"t": 1.2, "op": "release", "path": path},
    ]
    (record,) = scorecard.texture_opens(events)
    assert record.size == SIZE_8192_BC1
    assert record.level == 4


def _flight(rule_px, k=6000.0):
    """A trace of textures read at the rings one k gives, with 8192 px files
    counted in ``rule_px`` pixels (8192: their own; 4096: from the top of
    the file), next to 4096 px zoom-18 textures."""
    lat0, lon0 = 20.5, -100.4
    events = [{"t": 0.5, "op": "pos", "lat": lat0, "lon": lon0, "agl_m": 300.0,
               "hdg": 0.0, "gs": 100.0, "w": 2560, "fov": 60.0}]
    t = 1.0
    for zoom, size, full_px in ((16, SIZE_8192_BC1, rule_px), (18, SIZE_4096_BC1, 4096)):
        n = 2 ** zoom
        x0 = int((lon0 + 180.0) / 360.0 * n)

        y0 = int((1 - math.log(math.tan(math.radians(lat0)) + 1 / math.cos(math.radians(lat0)))
                  / math.pi) / 2 * n)
        span = 40 if zoom == 16 else 160
        for dy in range(-span, span + 1, 16):
            for dx in range(-span, span + 1, 16):
                row, col = y0 + dy, x0 + dx
                lat, lon = paging_model.tile_centre(row, col, zoom)
                size_m = paging_model.tile_size_m(lat, zoom)
                distance = paging_model.camera_distance_m(lat0, lon0, 300.0, lat, lon)
                level = paging_model.mip_for_k(k, distance, size_m, full_px)
                if level > 3:
                    continue
                path = f"/textures/{row}_{col}_BI{zoom}.dds"
                events.append({"t": t, "op": "open", "path": path, "tier": "live", "size": size})
                events.extend(_reads_for(level, size, path, t))
                events.append({"t": t, "op": "release", "path": path})
                t += 0.01
    return events


def test_f7_is_judged_by_which_rule_fits_both_widths():
    top = scorecard.score(_flight(rule_px=4096))
    assert top["f7"] is not None
    assert top["f7"]["verdict"].startswith("top of the file")
    assert top["f7"]["top_of_file"]["agreement"] == 1.0
    own = scorecard.score(_flight(rule_px=8192))
    assert own["f7"]["verdict"].startswith("own pixels")
    assert own["f7"]["own_px"]["agreement"] == 1.0
    assert top["screens"] == [{"width": 2560, "fov": 60.0}]


def test_scorecard_gives_ready_share_by_level_and_phase():
    card = scorecard.score(_flight(rule_px=4096))
    flight = card["ready_by_level"]["flight"]
    assert set(flight) <= {"0", "1", "2", "3"}
    assert all(cell["ready_share"] == 0.0 for cell in flight.values())
    assert sum(cell["built"] for cell in flight.values()) == card["opens_that_read"]
    rings = card["rings"]["8192"]
    # Each level's ring lies further out than the one before.
    p90 = [rings[level]["edge_ground_p90_km"] for level in sorted(rings, key=int)]
    assert p90 == sorted(p90)


def test_the_ring_constant_is_read_from_the_boundaries():
    """First asks sit on the rings (X-Plane asks a level as the texture
    crosses it): the median of x / 2^level is k itself, where
    paging_model.fit lands about sqrt(2) above it. The rings double over
    the ground, not in 3-D, at cruise height."""
    k, size, agl = 4000.0, 9000.0, 11000.0
    samples = []
    for level in range(4):
        edge = 2 ** level * k * size / 4096 * 0.99  # just inside the ring
        ground = edge + size / 2
        for i in range(10):
            samples.append({
                "key": f"t{level}_{i}", "width": 8192, "level": level, "size_m": size,
                "ground_m": ground, "d3_m": (ground ** 2 + agl ** 2) ** 0.5, "agl_m": agl,
            })
    rings = scorecard.ring_analysis(samples)
    assert rings["distance"]["chosen"] == "ground_m"
    assert rings["distance"]["ratios"]["ground_m"] == [2.0, 2.0, 2.0]
    constant = rings["boundary_k"]["top_of_file"]["8192"]
    assert abs(constant - k * 0.99) < 2
    fit = rings["paging_fits"]["top_of_file"]["8192"]
    assert fit["k"] > 1.3 * constant  # the interval fit's bias


def _profile(*legs):
    """Positions once a second: legs of (seconds, agl_m start, agl_m end, gs)."""
    events, t = [], 0.0
    for seconds, agl0, agl1, gs in legs:
        for i in range(seconds):
            agl = agl0 + (agl1 - agl0) * i / max(1, seconds - 1)
            events.append({"t": t, "op": "pos", "lat": 20.0, "lon": -100.0,
                           "agl_m": agl, "hdg": 0.0, "gs": gs})
            t += 1.0
    return events


def test_one_flight_splits_into_its_segments():
    events = _profile(
        (60, 0, 0, 8),            # taxi              0-59
        (60, 300, 300, 80),       # departure        60-119
        (180, 2000, 6500, 150),   # climb           120-299 (below the cruise band)
        (200, 10000, 10000, 220),  # cruise          300-499
        (20, 5000, 5000, 220),    # a dip mid-cruise 500-519
        (380, 10000, 10000, 220),  # cruise          520-899
        (200, 5000, 1000, 180),   # descent         900-1099
        (200, 500, 500, 90),      # low level, circuit 1100-1299
        (20, 0, 0, 30),           # landing roll   1300-1319
    )
    segments = scorecard.Segments(scorecard.Positions(events))
    expected = {-5: "loading", 30: "ground", 90: "departure", 200: "climb", 400: "cruise",
                510: "cruise", 1000: "descent", 1200: "low", 1310: "ground"}
    assert {t: segments.at(t) for t in expected} == expected
    flown = segments.summary()
    assert list(flown) == ["ground", "departure", "climb", "cruise", "descent", "low"]
    assert flown["cruise"]["minutes"] == 10.0
    assert flown["cruise"]["agl_p50_m"] == 10000

    # The scorecard counts each open in its segment.
    path = "/textures/100_200_BI16.dds"
    events += [
        {"t": 600.5, "op": "open", "path": path, "tier": "live", "size": SIZE_8192_BC1},
        *_reads_for(2, SIZE_8192_BC1, path, 600.6),
        {"t": 600.7, "op": "release", "path": path},
    ]
    events.sort(key=lambda e: e["t"])
    card = scorecard.score(events)
    assert card["segments"]["cruise"]["opens"] == 1
    assert card["segments"]["cruise"]["ready_by_level"] == {"2": 0.0}
    assert card["segments"]["low"]["opens"] == 0


def test_a_helicopter_hop_is_slow_low_and_high():
    events = _profile((30, 0, 0, 0), (60, 100, 100, 15), (60, 300, 300, 40),
                      (60, 1500, 1500, 40))
    segments = scorecard.Segments(scorecard.Positions(events))
    assert [segments.at(t) for t in (10, 60, 120, 180)] == ["ground", "slow", "low", "high"]
