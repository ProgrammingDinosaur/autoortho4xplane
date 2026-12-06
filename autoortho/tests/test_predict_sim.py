"""Prediction plan, P0: the simulator that replays a flight's demand."""

import math
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "tools", "bench"))

import predict_sim as ps  # noqa: E402
import scorecard  # noqa: E402

from autoortho import paging_model  # noqa: E402

SIZE_8192_BC1 = 44739384
CHUNK = 65536
ZOOM = 16
RINGS = ps.Rings(k=3700.0, rule="top_of_file", distance="ground_m")


def _texture(row, col, width=8192):
    lat, lon = paging_model.tile_centre(row, col, ZOOM)
    return ps.Texture(f"{row}_{col}_BI{ZOOM}", ZOOM, row, col, "BI", width, lat, lon,
                      paging_model.tile_size_m(lat, ZOOM))


def _straight_flight(seconds=900, speed=200.0, columns=(0, 16, 32)):
    """An aircraft flying north at ``speed`` down the middle of a column of
    zoom-16 textures, with columns beside it, and X-Plane's asks: each
    texture's levels 3 to 0 when the aircraft reaches their rings."""
    n = 2.0 ** ZOOM
    lat0, lon0 = 45.0, 10.0
    col0 = int((lon0 + 180.0) / 360.0 * n) // 16 * 16
    row0 = int((1.0 - math.asinh(math.tan(math.radians(lat0))) / math.pi) / 2.0 * n) // 16 * 16
    _lat, lon_path = paging_model.tile_centre(row0, col0, ZOOM)
    events = []
    for t in range(seconds + 1):
        lat = lat0 + speed * t / 110574.0
        events.append({"t": float(t), "op": "pos", "lat": lat, "lon": lon_path,
                       "agl_m": 3000.0, "hdg": 0.0, "gs": speed})
    track = ps.Track(events)
    textures = {}
    rows_ahead = int(speed * seconds / 6000.0) + 8
    for dr in range(-2, rows_ahead):
        for dc in columns:
            texture = _texture(row0 - 16 * dr, col0 + dc)
            textures[texture.key] = texture
    asks = []
    for texture in textures.values():
        x, y = track.project(texture.lat, texture.lon)
        asked = ps.LOAD_LEVEL
        for t in range(1, seconds + 1):
            (ax, ay), agl, _hdg, _gs = track.at(float(t))
            level = RINGS.level_at(texture, math.hypot(x - ax, y - ay), agl)
            while asked > level:
                asked -= 1
                asks.append(ps.Ask(float(t), texture.key, asked, "flight"))
    asks.sort(key=lambda a: a.t)
    loads = {key: -30.0 for key in textures}
    return events, track, (textures, asks, loads)


def test_the_rings_give_each_level_inside_its_own_edge():
    texture = _texture(23000, 34000)
    for rule in ("top_of_file", "own_px"):
        rings = ps.Rings(k=3700.0, rule=rule)
        for level in range(ps.LOAD_LEVEL):
            inside = texture.size_m / 2 + rings.edge_m(texture, level) * 0.99
            assert rings.level_at(texture, inside) == level
        assert rings.level_at(texture, 500_000.0) == ps.LOAD_LEVEL
    # F7: from the top of the file, an 8192 px texture's level 0 ring is as
    # wide as a 4096 px one's of the same size; counted in its own pixels,
    # half as wide.
    top, own = ps.Rings(rule="top_of_file"), ps.Rings(rule="own_px")
    assert top.edge_m(texture, 0) == 2 * own.edge_m(texture, 0)


def test_capacity_is_the_line_or_the_requests_in_flight():
    assert round(ps.Capacity(line_mbps=36.0).chunks_per_s) == 488
    assert ps.Capacity(line_mbps=10_000.0).chunks_per_s == 320 / 0.2
    texture = _texture(23000, 34000)
    assert ps.level_cost(texture, 0) == (1024, 8192 * 8192)
    assert ps.level_cost(texture, 4) == (4, 512 * 512)
    texture.width = 4096
    assert ps.level_cost(texture, 0)[0] == 256


def test_the_patched_prefetcher_has_the_textures_beside_the_line_ready():
    events, track, demand = _straight_flight()
    capacity = ps.Capacity(line_mbps=100.0)
    patched = ps.simulate(events, "patched", capacity, RINGS, demand=demand, track=track)
    current = ps.simulate(events, "current", capacity, RINGS, demand=demand, track=track)
    flight_patched = patched["phases"]["flight"]
    flight_current = current["phases"]["flight"]
    assert flight_patched["ready_share"] >= 0.95
    assert patched["segments"]["cruise"]["ready_share"] == flight_patched["ready_share"]
    assert flight_current["ready_share"] < flight_patched["ready_share"]
    # The current prefetcher plans the textures under a line of points
    # (F1): those beside it are only ever loaded by the load-ahead.
    assert flight_current["miss_causes"].get("never", 0) > 0
    assert flight_current["wait_s_total"] > flight_patched["wait_s_total"]
    # Everything had a lead from its first plan; the full level needs seconds.
    lead = flight_patched["leads"]["0"]
    assert lead["had_s_p10"] > lead["needed_s_p50"] > 0


def test_the_shipped_prefetcher_is_ready_whatever_the_radius_and_wastes_less():
    events, track, demand = _straight_flight(columns=(-96, -48, 0, 48, 96))
    capacity = ps.Capacity(line_mbps=100.0)
    for radius in (40.0, 10.0):
        shipped = ps.simulate(events, "shipped", capacity, RINGS, demand=demand, track=track,
                              radius_nm=radius)
        assert shipped["phases"]["flight"]["ready_share"] >= 0.95
    patched = ps.simulate(events, "patched", capacity, RINGS, demand=demand, track=track)
    assert shipped["waste_share"] < patched["waste_share"]


def test_a_zoom_shift_costs_four_times_the_chunks_and_is_undone():
    events, track, demand = _straight_flight(seconds=300, columns=(0,))
    widths = {key: t.width for key, t in demand[0].items()}
    capacity = ps.Capacity(line_mbps=1000.0)
    base = ps.simulate(events, "patched", capacity, RINGS, 0, demand, track)
    finer = ps.simulate(events, "patched", capacity, RINGS, 1, demand, track)
    coarser = ps.simulate(events, "patched", capacity, RINGS, -1, demand, track)
    assert {key: t.width for key, t in demand[0].items()} == widths

    def chunks(result):
        return sum(result["chunks_downloaded"].values())

    assert 3.0 < chunks(finer) / chunks(base) <= 4.0
    assert chunks(coarser) < chunks(base)


def test_a_flight_s_demand_is_its_asks_by_level_with_repeats_dropped():
    path = "/textures/23008_34000_BI16.dds"
    key = "23008_34000_BI16"
    lat, lon = paging_model.tile_centre(23008, 34000, ZOOM)

    def open_at(t, level, fh):
        levels = scorecard.dds_levels(SIZE_8192_BC1)
        out = [{"t": t, "op": "open", "path": path, "tier": "live", "fh": fh,
                "size": SIZE_8192_BC1}]
        offset = levels[level].startpos // CHUNK * CHUNK if level else 0
        while offset < SIZE_8192_BC1:
            out.append({"t": t, "op": "read", "path": path, "offset": offset,
                        "length": CHUNK, "got": min(CHUNK, SIZE_8192_BC1 - offset),
                        "tier": "live", "ms": 5.0, "fh": fh})
            offset += CHUNK
        out.append({"t": t + 0.5, "op": "release", "path": path, "fh": fh})
        return out

    events = [
        *open_at(50.0, 4, 1),
        {"t": 100.0, "op": "pos", "lat": lat, "lon": lon, "agl_m": 1000.0, "hdg": 0.0,
         "gs": 100.0},
        *open_at(200.0, 2, 2),
        *open_at(230.0, 2, 3),  # the same level again within a minute: one ask
        *open_at(300.0, 0, 4),
        {"t": 400.0, "op": "pos", "lat": lat, "lon": lon, "agl_m": 1000.0, "hdg": 0.0,
         "gs": 100.0},
    ]
    textures, asks, loads = ps.flight_demand(events)
    assert list(textures) == [key]
    assert textures[key].width == 8192
    assert [(a.t, a.level, a.phase) for a in asks] == [
        (50.0, 4, "loading"), (200.0, 2, "flight"), (300.0, 0, "flight"),
    ]
    # Never above 3,000 m: no cruise, so 1,000 m up is "high".
    assert [a.segment for a in asks] == ["loading", "high", "high"]
    # No .ter opens in the trace: the area loaded 30 s before the first ask.
    assert loads == {key: 20.0}
    events.insert(0, {"t": 10.0, "op": "open", "path": "/terrain/23008_34000_BI16.ter",
                      "tier": "ter"})
    assert ps.flight_demand(events)[2] == {key: 10.0}
