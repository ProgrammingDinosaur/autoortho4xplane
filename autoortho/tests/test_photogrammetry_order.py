"""Ordering measurements and planner regression cases, no external data."""
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho.photogrammetry.geo import Cell, below
from tools.photogrammetry.simulator.order_account import ledger, readiness
from tools.photogrammetry.simulator.order_trace import Ground, Model, allocate, inventory, region

HOME = Cell.at(19.43, -99.13)


def test_join_reuses_parts_and_replacement_ends_interval_even_without_drop():
    a, b, c, d = below(HOME.ident)
    assets = {
        "a": dict(key=a, joined=0, level=19, wall=1., card=1),
        "b": dict(key=b, joined=0, level=19, wall=1., card=1),
        "new": dict(key=HOME.ident, joined=0, level=18, wall=5., card=1),
        "ab": dict(key=HOME.ident, joined=2, parts=["a", "b"]),
    }
    changes = [(2, "R", HOME.ident, "ab"), (3, "P", HOME.ident, "ab"),
               (6, "P", HOME.ident, "new"), (7, "D", HOME.ident, "ab")]
    models = inventory(assets, changes, {"a": .5})
    assert len(models) == 3
    assert models[0].made == .5
    assert models[0].request == models[1].request == 2
    assert models[1].intervals == [[3, 6]]
    ground = Ground.__new__(Ground)
    ground.row, ground.col, *_ = region(HOME.ident)
    ground.shape = 8, 8
    ground.void = np.zeros(ground.shape, bool)
    ground.frames = np.column_stack([np.arange(9)]*2)
    levels = ground.paint(models)
    assert (levels[4] >= 19).sum() == 32
    assert (levels[6:] == 18).all()
    made, request, placed = readiness(ground, models)
    assert np.isinf(made).sum() == 32
    assert (request == 2).sum() == (placed == 3).sum() == 32


def test_byte_estimate_does_not_spend_dropped_nodes_or_joins():
    reports = [(0., {"bytes_by_kind": {}}),
               (5., dict(bytes_by_kind={"NodeData": 10000000}, request_counts={"NodeData": 100},
                         ahead_dropped=10))]
    key = HOME.ident
    models = [Model(key, 16, 1., 100), Model(key, 18, 2., 100),
              Model(below(key)[0], 19, 4., 100), Model(below(key)[1], 18, 5., 100)]
    total, dropped = allocate(models, reports)
    assert (total, dropped) == (10, 1)
    assert sum(m.mb for m in models)+dropped == pytest.approx(total)
    assert models[1].mb == pytest.approx(models[2].mb)
    assert models[2].mb == pytest.approx(4*models[3].mb)
    assert all(m.ask <= m.made for m in models)


def test_view_after_turn_does_not_retroactively_count_as_a_seen_placement():
    fly = np.zeros((241, 21))
    fly[:, 1] = np.arange(241)/4
    fly[:, 13:15] = HOME.lat-.02, HOME.lon
    fly[:, 19:21] = 60., 1.
    fly[:80, 16] = 180.
    fly[:, 10:12] = HOME.lat, HOME.lon
    m = Model(HOME.ident, 18, 5., 1, request=7., loaded=8., intervals=[[9., 18.]], ask=2.)
    row, = ledger(NS(fly=fly, models=[m]))
    assert row["ask_seen"] == row["request_seen"] == row["made_seen"] == 0
    assert row["loaded_seen"] == 0 and row["loaded_wait"] == 12.
    assert row["ask_m"] > 1000 and row["near_later"]  # Aircraft separately from camera.
    assert row["ask_wait"] == 18.
    assert row["ask_10"] == row["ever_shown_in_view"] == 0
    assert row["ask_30"] == row["ask_60"] == 1


def test_foresight_does_not_buy_the_same_quarter_twice_or_before_its_parent():
    from tools.photogrammetry.simulator.order_account import extra_coverage

    reward = np.zeros((64, 3))
    reward[61:, 0] = 1
    reward[61, 1] = 2
    reward[62:, 2] = 4
    # One job at second 60 and one at 62. A late start for the first
    # quarter would earn only two. The third cannot start before 63.
    extra, upper = extra_coverage(reward, np.array([0, 0, 63]), [60, 62])
    assert list(extra[60:]) == [0, 2, 1, 1]
    assert extra[60:].mean() <= upper <= 1.001

    # A group that displays at 63 needs the parent at its first write (61).
    grouped, _ = extra_coverage(reward, np.array([61, 60, 62]), [63], [61])
    assert list(grouped[60:]) == [0, 0, 0, 1]


def test_low_rate_delays_fixed_work_before_sharpening():
    from tools.photogrammetry.simulator.order_replay import Route

    route = Route.__new__(Route)
    route.walls = np.arange(6)
    route.fixed = np.array([0., 0., 35., 35., 35., 35.])
    route.cost = 5.
    route.begin = 0.
    route.rec = NS(total=100., dropped=0.)
    allowed, stage = route.delivery(10)
    assert list(allowed) == [0, 0, 0, 0, 1, 3]
    assert list(stage) == [0, 1, 1, 1, 4, 5]


def test_simulated_exchange_keeps_the_parent_until_four_quarters_are_ready():
    from tools.photogrammetry.simulator.order_replay import Turns, simulate, measure

    route = Turns("rest90", 0, 90)
    route.views = route.views[:7]
    route.walls = route.walls[:7]
    route.parents = {HOME.ident: 0}
    shown, used = simulate(route, 4)
    assert sum(used) >= 4
    # Four full jobs take 3.6 s with 3 MB/s left for sharp work, then
    # one second before the exchange.
    assert np.all(shown[:5] == 18)
    assert np.count_nonzero(shown[5] == 19) == 64
    rows = measure(route, 4, route.base[:7], shown)
    assert not any(r["near_losses"] or r["holes"] for r in rows)


@pytest.mark.parametrize("trial, heading, offsets", [
    ("passing", 180., [(2, 0), (-3, 0), (6, 0)]),
    ("behind", 0., [(0, 2), (8, 0), (0, 3)]),
])
def test_trial_serves_the_visible_group_after_the_close_one(trial, heading, offsets):
    from autoortho.photogrammetry.demand import Demand
    from autoortho.photogrammetry.options import Options
    from autoortho.photogrammetry.planner import Pick
    from autoortho.photogrammetry.zone import Zone
    from tools.photogrammetry.simulator.order_replay import trial_order

    view = NS(lat=HOME.lat, lon=HOME.lon, aircraft_lat=HOME.lat, aircraft_lon=HOME.lon,
              agl=150., aircraft_agl=150., flags=8, speed=55., track=0., heading=heading,
              width=2560, height=1440, pitch=-5., roll=0., fov=80.)
    demand = Demand(False)
    demand.graphics = 8192
    demand.planner.speed = view.speed
    zone = demand.planner.zone = Zone.of(view)
    parents = []
    for y, x in offsets:
        c = Cell(HOME.row+y, HOME.col+x)
        gap = (abs(x or y)-.5)*HOME.size[0 if x else 1]
        parents.append(Pick(c, c.ident, 18, 1024, gap, 0., float("inf"), zone=zone.around(c)))
        demand.ready[c.ident] = NS(level=18, weight=2 << 20)
        demand.fitted.add(c.ident)
        demand.validated.add(c.ident)
    original = demand._split(view, Options(max_level=22), parents)
    changed = list(trial_order(trial, view, zone, parents, original))
    assert [(p.key, p.level, p.keep) for p in original] == [(p.key, p.level, p.keep) for p in changed]
    demand.picks = {p.key: p for p in changed}
    queue = demand.quarters(1., 12)
    assert [p.key & 0xffffffff for p in queue] == [p.key for p in parents for _ in range(4)]


def test_same_mean_can_hide_a_close_loss_even_with_an_outside_camera():
    from tools.photogrammetry.simulator.order_replay import Turns, measure

    route = Turns("rest90", 0, 90)
    g = route.ground
    y, x = g.camera[0].astype(int)
    old, new = route.base[:1].copy(), route.base[:1].copy()
    old[0, y+2, x], new[0, y+3, x] = 20, 20
    row, = measure(route, 17, old, new)
    assert row["near20_old"] == row["near20_new"]
    assert row["near_losses"] == row["camera_losses"] == 1
    assert row["base_losses"] == row["holes"] == 0
    route.views[0].aircraft_lat += 40*g.step[0]
    old[0, y+40, x], new[0, y+40, x] = 19, 0
    row, = measure(route, 17, old, new)
    assert row["holes"] == row["base_losses"] == row["near_losses"] == 1
