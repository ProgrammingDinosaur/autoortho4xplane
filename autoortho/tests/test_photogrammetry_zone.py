"""Scenery loads from the aircraft outwards, whichever way the camera looks."""
from collections import OrderedDict
from contextlib import closing
from dataclasses import replace
import math
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho.photogrammetry import demand, detail, protocol as wire, rocktree as r, session, zone
from autoortho.photogrammetry.adaptive import Brake, Spare
from autoortho.photogrammetry.builder import Outcome
from autoortho.photogrammetry.coordination import MAX_CREDIT
from autoortho.photogrammetry.demand import Demand
from autoortho.photogrammetry.geo import Cell, DEG, above, below, distance, level_of, wrap
from autoortho.photogrammetry.options import MiB, Options
from autoortho.photogrammetry.planner import DETAIL_BYTES, MERGE_M, land, outward
from autoortho.tests.test_photogrammetry_planner import V
from autoortho.tests.test_photogrammetry_refinement import CELL, FLAT, State
from autoortho.tests.test_photogrammetry_waves import city, family, source, tls  # noqa: F401

LAT, LON = 19.43, -99.13
HERE = replace(V, lat=LAT, lon=LON, aircraft_lat=LAT, aircraft_lon=LON, agl=150., aircraft_agl=150., flags=9,
               altitude=2400., aircraft_alt=2400., speed=0., track=0., heading=0., pitch=-5., roll=0.,
               fov=80., width=2560, height=1440)
CITY = Options(enabled=True, quality="custom", max_level=22, graphics_budget_mb=3072)


# The plan as it is once everything nearby is in place, with its full reach.
SETTLED = dict(reach=zone.GROW, reach_at=math.inf)


# With little graphics memory, areas share a model from some kilometres on.
SMALL = replace(CITY, graphics_budget_mb=1000)


def plan(view=HERE, options=CITY, **state):
    d = Demand(False)
    d.graphics = options.graphics_mb
    for name, value in (state or SETTLED).items():
        setattr(d, name, value)
    d.update(view, options, 1.)
    return d


def close(d):
    return {p.key for p in d.picks.values() if p.level == 18}


def offset(pick, view=HERE):
    return (wrap(pick.cell.lon-view.lon)*DEG*math.cos(math.radians(view.lat)), (pick.cell.lat-view.lat)*DEG)


def model(cell, level=None, megabytes=1.):
    level = level or cell.base
    return wire.Row(cell.ident, (cell.ident*32+level).to_bytes(16, "little"), cell.lat, cell.lon, 5., level,
                    MiB//4, int(megabytes*MiB)-MiB//4, 40)


def records(rows):
    return {row.asset: NS(valid=True, row=row) for row in rows}


# The shape


def test_repeated_ground_keeps_only_the_immutable_cells():
    before = {p.key: p for p in outward(HERE, CITY, zone.Zone.of(HERE))[0]}
    turned = replace(HERE, heading=180.)
    after = {p.key: p for p in outward(turned, CITY, zone.Zone.of(turned))[0]}
    common = before.keys() & after.keys()
    assert any(before[k].seen != after[k].seen for k in common)
    assert all(before[k].cell is after[k].cell is Cell.of(k) for k in common)


def test_quarter_keys_reuse_only_the_same_parent_and_depth():
    parent = Cell.at(LAT, LON).ident
    a, b, *_ = below(parent)
    for key in (parent, a, b, below(a)[2]):
        children = below(key)
        assert all(above(child)[0] == key for child in children)
        assert children is below(key)


def test_circle_at_rest_and_equal_area_in_motion():
    x, y = np.meshgrid(np.arange(-6000., 6000., 50.), np.arange(-6000., 6000., 50.))
    for speed in (0., 20., 55., 250.):
        inside = zone.Zone.of(replace(HERE, agl=0., speed=speed, track=90.)).metres(x, y, 0., 0.) <= 1500.
        assert inside.sum()*2500 == pytest.approx(math.pi*1500**2, rel=.02)
        ahead, behind = x[inside].max(), -x[inside].min()
        if not speed:
            assert ahead == pytest.approx(behind, abs=60) == pytest.approx(1500, abs=60)
        assert np.abs(y[inside]).max() <= 1500
    assert ahead > 1.9*1500 and behind < .4*1500  # The last one is the longest.


def test_taxi_ignores_a_course_that_means_nothing():
    parked = zone.Zone.of(replace(HERE, speed=.4, track=10.))
    assert parked == zone.Zone.of(replace(HERE, speed=2.9, track=200.)) and not zone.stretch(3.)
    assert zone.stretch(20.) < zone.stretch(55.) < zone.stretch(400.) == zone.STRETCH


def test_one_cell_and_many_give_the_same_distance():
    view = replace(HERE, speed=60., track=30., lat=LAT+.02)
    around = zone.Zone.of(view)
    assert len(around.centres) == 2  # The camera left the aircraft.
    metres = DEG*math.cos(math.radians(view.lat))
    for cell in (Cell.at(LAT, LON), Cell.at(LAT+.03, LON-.04), Cell.at(LAT-.05, LON).parent(14)):
        x, y = wrap(cell.lon-view.lon)*metres, (cell.lat-view.lat)*DEG
        many = around.metres(np.array([x]), np.array([y]), cell.width*metres/2, cell.height*DEG/2)
        assert many[0] == pytest.approx(around.around(cell))


def test_a_camera_away_from_the_aircraft_has_its_own_surroundings():
    view = replace(HERE, lat=LAT+4000/DEG, agl=20.)
    keys = close(plan(view))
    assert Cell.at(LAT, LON).ident in keys and Cell.at(view.lat, LON).ident in keys


# What is wanted


@pytest.mark.parametrize("speed", [0., 60.])
def test_the_camera_never_decides_which_scenery_is_wanted(speed):
    view = replace(HERE, speed=speed, track=45.)
    whole = [plan(replace(view, heading=h, pitch=p)) for h, p in ((0., -5.), (120., -30.), (250., 10.))]
    assert close(whole[0]) == close(whole[1]) == close(whole[2])
    assert whole[0].picks.keys() == whole[1].picks.keys() == whole[2].picks.keys()
    # Of two areas equally far away, the one in the picture comes first.
    first = whole[0].picks
    north, south = (min((p for p in first.values() if side*offset(p)[1] > 1500 and abs(offset(p)[0]) < 400),
                        key=lambda p: p.distance) for side in (1, -1))
    if not speed:
        assert north.seen and not south.seen and north.score < south.score


def test_motion_moves_the_detail_ahead():
    still, fast = (np.array([offset(p) for p in plan(replace(HERE, speed=s, track=90.)).picks.values()
                             if p.level == 18]) for s in (0., 60.))
    assert abs(still[:, 0].max()+still[:, 0].min()) < 700
    assert fast[:, 0].max() > 1.5*still[:, 0].max() and fast[:, 0].min() > .7*still[:, 0].min()


def test_detail_grows_only_with_memory_and_keeps_the_land():
    reach = {}
    for megabytes in (128, 512, 3072):
        d = plan(options=replace(CITY, graphics_budget_mb=megabytes))
        reach[megabytes] = max(p.zone for p in d.picks.values() if p.level == 18)
        # What cannot be sharp has its coarse model. No ground stays empty for it.
        ground = {p.key for p in d.picks.values() if p.cell.level == 16 and p.zone <= 3000}
        assert len(ground) >= 100
    assert 600 <= reach[128] < reach[512] < reach[3072] and reach[3072] > 3000
    assert len(d.picks) <= 1.5*d.options.max_cells  # Every one of them can be shown.


def test_a_narrow_lens_takes_apart_only_what_it_shows():
    wide, lens = plan(options=SMALL), plan(replace(HERE, fov=8., pitch=0.), SMALL)
    assert len(wide.parts) > 60
    outside = [k for k, p in wide.picks.items() if k in wide.parts and not p.seen]
    assert sum(k in lens.parts for k in outside) > .85*len(outside)  # The rest shares a larger area with it.
    assert sum(k >> 32 < 256 for k in lens.picks) <= 1.5*lens.options.max_cells
    assert not any(p.seen and p.distance < 11000 for k, p in lens.picks.items() if k in lens.parts)


def test_ordinary_models_merge_again_when_there_are_too_many():
    d = plan(options=SMALL)
    area = next(k for k, p in d.picks.items() if level_of(k) == 15 and not p.seen)
    own = d.parts[area]
    for p in own:
        d.ready[p.key] = model(p.cell)
        d.validated.add(p.key)
    d.regroup = True
    d.update(HERE, SMALL, 2.)
    assert area not in d.picks and all(p.key in d.picks for p in own)  # Shown is shown.
    d.ordinary, d.regroup = int(1.3*d.options.max_cells), True
    d.update(HERE, SMALL, 3.)
    assert area in d.picks and not any(p.key in d.picks for p in own)


def test_a_pause_has_time_for_every_level():
    fast = replace(HERE, speed=70., track=0., agl=60.)
    home = Cell.at(LAT, LON)
    shown = {home.ident, *below(home.ident)}
    for key in below(home.ident):
        shown.update(below(key))
    deepest = {}
    for flags in (9, 11):
        d = plan(replace(fast, flags=flags))
        around = d.planner.zone
        got = detail.split(fast, list(d.picks.values()), CITY, {k for k in shown if k >> 32}, shown, set(), set(), {},
                           1 << 31, d.planner.speed, around)
        deepest[flags] = max(map(level_of, got.sharp))
    assert deepest[11] > deepest[9]


@pytest.mark.parametrize("speed", [0., 30., 60.])
@pytest.mark.parametrize("fov", [80., 20.])
@pytest.mark.parametrize("state", [SETTLED, dict(reach=1.)], ids=["settled", "fresh"])
def test_every_spot_is_wanted_only_once(speed, fov, state):
    """A merged area and a close model inside it would replace each other forever."""
    d = plan(replace(HERE, speed=speed, track=70., fov=fov), **state)
    for step in range(3):
        keys = {k for k in d.picks if k >> 32 < 256}
        assert not [k for k in keys if set(above(k)) & keys]
        assert any(level_of(k) < 16 for k in keys)
        assert state is not SETTLED or any(p.level == 18 and p.distance > MERGE_M for p in d.picks.values())
        for p in list(d.picks.values())[step::3]:
            d.ready[p.key] = model(p.cell)
            d.validated.add(p.key)
        d.regroup = True
        d.update(replace(HERE, speed=speed, track=70., fov=fov), CITY, 1.)


# What must never get stuck. Found in the MMMX39 flight of 2026-12-26: a sheet
# of 183 triangles hid sixteen finished areas right below the aircraft.


@pytest.fixture
def buried(monkeypatch):
    """A merged area underfoot whose parts are ready, one of them torn."""
    clock = [100.]
    monkeypatch.setattr(demand.time, "monotonic", lambda: clock[0])
    d = plan()
    home = Cell.at(LAT, LON)
    sheet = home.parent(14)
    parts = [p for p in d.picks.values() if p.cell.level == 16 and p.cell.parent(14) == sheet]
    assert len(parts) == 16
    torn = max(parts, key=lambda p: p.distance)
    rows = [model(p.cell, 18, 6.) for p in parts if p is not torn]
    rows += [model(Cell.of(k), 18) for k in below(torn.key)[:3]] + [model(sheet)]
    d.ready = {row.key: row for row in rows}
    d.validated.update(d.ready)
    # Its quarters are no longer wanted, and the saved whole model is gone.
    d.crowded.add(torn.key)
    d.regroup = True
    d.update(HERE, CITY, 1.)
    d.picks = {p.key: d.picks[p.key] for p in parts}  # The rest of the city is there already.
    return NS(demand=d, sheet=sheet.ident, torn=torn.key, clock=clock, records=records(rows),
              active={row.key: row.asset for row in rows})


def test_a_torn_area_is_asked_for_again(buried):
    d = buried.demand
    assert buried.torn not in d.split.children
    for saved in ({}, {(buried.torn, 18): b"x"*16}):
        asked = {p.key: level for p, level in d.rank(1., 3072, 100, local=saved)}
        assert asked.get(buried.torn) == 18 and buried.torn in d.torn
    # Without room for its close model, the small one frees the quarters.
    assert (buried.torn, 16) in [(p.key, level) for p, level in d.rank(1., 3072, 3060)]
    row = model(Cell.of(buried.torn), 18, 6.)
    d.ready[row.key] = row
    d.validated.add(row.key)
    buried.records.update(records([row]))
    chosen = d.rows(3072, buried.active, buried.records)
    assert row.key in chosen and buried.sheet not in chosen
    assert not any(key >> 32 >= 256 and key & 0xffffffff == buried.torn for key in chosen)


def test_a_sheet_cannot_hide_finished_models_for_long(buried):
    d = buried.demand
    first = d.rows(3072, buried.active, buried.records)
    assert buried.sheet in first and len(first) == 19  # A short wait brings all of them at once.
    d.ready = first
    buried.clock[0] += demand.SHEET_WAIT-.1
    assert buried.sheet in d.rows(3072, buried.active, buried.records)
    buried.clock[0] += .2
    chosen = d.rows(3072, buried.active, buried.records)
    assert buried.sheet not in chosen and len(chosen) == 18
    d.ready = chosen
    d.rows(3072, buried.active, buried.records)
    assert not d.held and not d.overdue()


def test_a_sheet_waits_as_long_as_its_parts_keep_coming(buried):
    d = buried.demand
    parts = [k for k in d.ready if k >> 32 == 0][:6]
    kept = {k: d.ready.pop(k) for k in parts}
    assert buried.sheet in d.rows(3072, buried.active, buried.records)
    for k, row in kept.items():
        buried.clock[0] += .8*demand.SHEET_WAIT
        d.ready[k] = row
        d.validated.add(k)
        assert buried.sheet in d.rows(3072, buried.active, buried.records)
    buried.clock[0] += 1.1*demand.SHEET_WAIT
    assert buried.sheet not in d.rows(3072, buried.active, buried.records)


# Where nothing is loaded yet


def test_areas_share_a_model_only_without_room_for_all_of_them():
    """A shared one shows next to nothing of a city. See low_sheets()."""
    alone = []
    for megabytes in (1000, 1500, 2000, 3072):
        d = plan(options=replace(CITY, graphics_budget_mb=megabytes))
        shared = [p for p in d.picks.values() if p.cell.level < 16 and p.distance < CITY.far_m]
        assert bool(shared) == (megabytes < 3072)
        assert sum(p.cell.level <= 16 and p.distance < CITY.far_m for p in d.picks.values()) <= 1.05*d.options.max_cells
        for metres in range(500, 11500, 500):  # No ground is left out for that.
            home = Cell.at(HERE.lat+metres/DEG, HERE.lon).ident
            assert home in d.picks or any(area in d.picks for area in above(home))
        alone.append(min([p.distance for p in shared], default=CITY.far_m))
    assert 3600 <= alone[0] < alone[1] < alone[2] < alone[3]


def test_a_new_sheet_makes_way_for_its_parts_only():
    """X-Plane has not reported it yet when the plan already wants its parts."""
    d = plan(reach=1.)
    row = model(next(p for p in d.picks.values() if p.level == 18 and 1500 < p.distance < 2500).cell.parent(15))
    d.ready[row.key] = row
    d.validated.add(row.key)
    d.regroup = True
    d.update(HERE, CITY, 1.3)
    parts = [p for p in d.picks.values() if p.key >> 32 == 0 and row.key in above(p.key)]
    assert row.key not in d.picks and len(parts) == 4
    assert row.key in d.rows(3072, {}, records([row]))
    # Right in front, nobody would ever see their small models below it.
    d.matched = 9999.
    near = [p for p in parts if p.level == 18]
    land = {p.key for p in d.upcoming(1., 999)}
    assert near and not land & {p.key for p in near} and {p.key for p in parts if p.level < 18} <= land
    d.picks = {p.key: p for p in parts}
    assert {level for p, level in d.rank(1., 3072, 0) if p in near} == {18}
    # Without room for a close model, the small one has to do.
    assert {level for p, level in d.rank(1., 3072, 3060) if p in near} == {16}


def test_what_matters_first():
    d = plan(reach=1.)
    sheet = min((p for p in plan(options=SMALL).picks.values() if p.cell.level == 14 and p.seen), key=lambda p: p.score)
    cell = next(p for p in d.picks.values() if p.cell.level == 16 and 1000 < p.distance < 1600 and p.level == 18)
    assert d.worth(sheet, 14) < d.worth(cell, 18) and d.worth(cell, 16) <= .2501*d.worth(cell, 18)
    whole, before = d.worth(cell, 18), d.worth(cell, 16)
    area = cell.cell.parent(15).ident
    d.ready[area] = model(Cell.of(area))
    assert 4*before == d.worth(cell, 16) <= whole == d.worth(cell, 18)  # Something is there.
    d.held = {area: (1., 2)}
    assert .5*whole < d.worth(cell, 18) < whole  # The others of its group wait for it.
    assert d.worth(cell, 18, 2.) == .5*d.worth(cell, 18) or not cell.seen


def test_an_unresolved_town_uses_the_land_rank_and_an_existing_place():
    front = Cell.at(LAT+7500/DEG, LON)
    rear = Cell.at(LAT-7500/DEG, LON)
    d = Demand(False)
    d.graphics = CITY.graphics_mb
    d.reach, d.reach_at = 1., math.inf
    for cell in (front, rear):
        d.ready[cell.ident] = replace(model(cell), town_faces=1800)
        d.validated.add(cell.ident)
    d.update(HERE, CITY, 1.)
    p = d.picks[front.ident]
    assert p.seen and 7000 < p.distance < 8000 and p.level == 18 and p.texture == 1024
    assert d.picks[rear.ident].level == 16
    assert d.worth(p, 18) == pytest.approx(p.score/16)
    assert d.worth(replace(p, distance=8001.), 18) > p.score/16
    assert d.worth(replace(p, seen=False), 18) > p.score/16
    # The normal pixel threshold would exclude this cell at low resolution.
    small = replace(HERE, width=1024, height=576)
    for room, level in ((0, 16), (DETAIL_BYTES[1024], 18)):
        picks, _ = outward(small, CITY, d.zone, d.ready, room=room, reach=1.)
        assert next(q.level for q in picks if q.key == p.key) == level
    # An upgrade still has to fit alongside the old model, until exchanged.
    d.picks = {p.key: p}
    assert not d.rank(2., 512, 500)
    assert d.rank(3., 512, 400) == [(p, 18)]
    d.ready[p.key] = model(p.cell, 18)
    assert d.worth(p, 18) > p.score/16
    assert model(front).pack() == replace(model(front), town_faces=1800).pack()


def test_detail_that_the_screen_cannot_show_comes_later():
    d = plan()
    assert d.matched == pytest.approx(1820, abs=20)  # 1.2 m a texel, seen through 80 degrees.
    near, mid, far = (min((p for p in d.picks.values() if p.level == 18 and not p.key >> 32),
                          key=lambda p: abs(p.distance-m)) for m in (700., 1800., 4000.))
    late = [d.worth(p, 18)/p.score for p in (near, mid, far)]
    # The shape of a building shows further away than its texture.
    assert late[0] == .25 and late[1] < .26 and .3 < late[2] < .45
    # A smaller screen draws all of it closer.
    d.matched /= 2
    assert .25 < d.worth(mid, 18)/mid.score < .4 and d.worth(far, 18)/far.score > .8


def test_the_reach_grows_when_the_close_models_inside_are_there(monkeypatch):
    d = plan(reach=1.)
    left, found = [0], [0]
    # Around an airport the best quarters may never come. The next ring shows more than they do.
    monkeypatch.setattr(d, "quarters", lambda now, count=4, local=None: [NS(distance=1.)]*min(count, 99))
    def due(pick, now):
        found[0] += 1
        return found[0] <= left[0]
    monkeypatch.setattr(d, "_due", due)
    now = 1.
    def later(seconds, n):
        nonlocal now
        left[0] = n
        for _ in range(int(2*seconds)):
            now += .5
            found[0] = 0
            d.update(HERE, CITY, now)
        return d.reach
    outer = lambda: sum(p.level == 18 and p.zone > CITY.near_m for p in d.picks.values())
    assert later(5, demand.NEXT+1) == 1. and not outer()
    assert later(2, 0) == 1+4*demand.STRIDE and 0 < outer()
    few = outer()
    assert later(20, demand.NEXT) == zone.GROW and outer() > few
    assert later(5, demand.BEHIND) == zone.GROW  # A few under way change nothing.
    pick = max((p for p in d.picks.values() if p.level == 18 and not p.key >> 32), key=lambda p: p.zone)
    d.ready[pick.key] = model(pick.cell, 18)
    d.validated.add(pick.key)
    assert later(20, demand.BEHIND+1) == 1.  # New land ahead. What is there stays.
    assert d.picks[pick.key].level == 18 and outer() == 1


@pytest.mark.parametrize("reason", ["terrain", "Unavailable", "Protected", "Missing", "no_room"])
def test_blocked_bases_do_not_hold_the_next_ring(reason):
    d = plan(reach=1.)
    close = [p for p in d.picks.values() if p.level == 18 and not p.key >> 32]
    # Exactly NEXT cells can make progress. The rest have no usable ground.
    for p in close[demand.NEXT:]:
        if reason == "no_room":
            d.no_room.add((p.key, 16))
        else:
            d.failure(p.key, 16, reason, 1.)
    d._expand(1.5)
    assert d.reach == 1. + demand.STRIDE
    assert all(d._due(p, 1.5) for p in close[:demand.NEXT])
    assert not any(d._due(p, 1.5) for p in close[demand.NEXT:])
    d.update(HERE, CITY, 1.6)
    assert any(p.level == 18 and p.keep > CITY.near_m for p in d.picks.values())
    choices = d.rank(1.6, 3072, 0)
    assert choices and all(p.keep <= CITY.near_m and level == 16 for p, level in choices)
    # A fresh footprint or the actual deadline reopens the same cells.
    d.no_room.clear()
    due = 3. if reason == "terrain" else 901.
    assert all(d._due(p, due) for p in close)


def test_empty_coarse_cut_can_still_supply_detail():
    d = plan(reach=1.)
    p = next(p for p in d.picks.values() if p.level == 18)
    d.failure(p.key, 16, "Nothing", 2.)
    assert d._due(p, 3.)
    d.failure(p.key, 18, "Unavailable", 3.)
    assert not d._due(p, 4.)
    assert d._due(p, 5.)
    # A later refusal of the underlying terrain or mask must take precedence.
    for reason in ("terrain", "Protected"):
        d.failure(p.key, 16, "Nothing", 5.)
        d.failure(p.key, 16, reason, 5.1)
        assert not d._due(p, 6.)
        assert all(q.key != p.key for q, _ in d.rank(6., 3072, 0))


def test_only_runnable_upgrades_count_toward_growth():
    d = plan(reach=1.)
    p = next(p for p in d.picks.values() if p.level == 18)
    assert not d._due(replace(p, remaining_s=0.), 1.)
    d.ready[p.key] = model(p.cell, 16)
    d.validated.add(p.key)
    assert not d._due(replace(p, remaining_s=0.), 1.)
    assert not d._due(replace(p, defer_detail=True), 1.)
    assert d._due(p, 1.)
    d.fitted.add(p.key)
    d.split.children[p.key] = below(p.key)
    assert not d._due(p, 1.)


def test_an_area_without_a_coarse_model_still_gets_its_close_one():
    """Low houses are too little for level 16. Without this, whole suburbs would stay empty."""
    d = plan(reach=1.)
    near = min((p for p in d.picks.values() if p.level == 18 and not p.key >> 32), key=lambda p: p.keep)
    far = min((p for p in d.picks.values() if p.level == 16), key=lambda p: p.keep)
    asked = lambda now: {p.key: level for p, level in d.rank(now, 3072, 0)}
    d.picks = {p.key: p for p in (near, far)}
    assert asked(2.) == {near.key: 16, far.key: 16}
    for pick in (near, far):
        d.failure(pick.key, 16, "Nothing", 2.)
    assert asked(3.) == {near.key: 18}
    # The far one has nothing to wait for. A larger area above it can go without it.
    assert d._parked(far.key, 16, 3.) and not d._parked(near.key, 16, 3.)
    d.failure(near.key, 18, "Unavailable", 3.)
    assert not asked(4.)


def test_an_idle_worker_still_ends_the_wait(live, monkeypatch):
    clock, offered = [100.], []
    monkeypatch.setattr(demand.time, "monotonic", lambda: clock[0])
    live.state = NS(active={}, applied=0)
    live.need_publish, live.last_publish = False, 0.
    monkeypatch.setattr(live.demand, "rows", lambda *a: offered.append(clock[0]) or {})
    live.demand.held = {5: (100., 2)}
    for step in range(1000):
        clock[0] += .02
        live._publish(clock[0])
    assert 106 <= offered[0] < 106.1 and 13 <= len(offered) <= 15  # Once a second, no more.


def test_the_list_stands_still_while_buildings_are_compared(live, monkeypatch):
    """The check at the airport confirms exactly the models that it has just read."""
    asked = []
    live.state = NS(active={}, applied=0)
    monkeypatch.setattr(live, "buildings", NS(hold_until=5.))
    monkeypatch.setattr(session.wire, "catalog", lambda *a: b"")
    monkeypatch.setattr(session.wire, "atomic", lambda *a: None)
    monkeypatch.setattr(live.demand, "rows", lambda *a: asked.append(1) or {})
    for now, times in ((1., 0), (4.9, 0), (5.1, 1)):
        live.need_publish, live.last_publish = True, 0.
        live._publish(now)
        assert len(asked) == times
    live.need_publish, live.stopping, live.buildings.hold_until = True, True, 99.
    live._publish(6.)
    assert not live.need_publish  # An end or a hidden layer never waits for it.


def test_a_distant_sheet_waits_for_at_least_half_of_its_parts(buried):
    d = buried.demand
    for key in [k for k in d.ready if k >> 32 == 0][:10]:
        del d.ready[key]
    buried.clock[0] += 60
    d.rows(3072, buried.active, buried.records)
    buried.clock[0] += 60
    assert buried.sheet not in d.rows(3072, buried.active, buried.records)  # Underfoot any part is better.
    d.held = {buried.sheet: (0., 99)}
    d._near = lambda key: 5000.
    assert buried.sheet in d.rows(3072, buried.active, buried.records)


def test_a_distant_sheet_stays_where_a_part_does_not_exist(buried):
    """Google has some ground in the large area only. It must not turn bare."""
    d = buried.demand
    del d.ready[(gone := next(k for k in d.ready if k >> 32 == 0))]
    for key in below(buried.torn):
        d.ready.pop(key, None)
    d.retries[gone, 16] = d.retries[buried.torn, 16] = buried.clock[0]+1e4, 3
    d._near = lambda key: 5000.
    for _ in range(4):
        buried.clock[0] += 40
        assert buried.sheet in d.rows(3072, buried.active, buried.records)
    d.empty |= {gone, buried.torn}  # Open water has nothing to lose.
    assert buried.sheet not in d.rows(3072, buried.active, buried.records)
    d.empty.clear()
    d.held.clear()
    d._near = lambda key: 800.  # Close by, sharp buildings matter more.
    assert buried.sheet not in d.rows(3072, buried.active, buried.records)


# As fast as the line, until somebody else misses something


def flown(brake, seconds, *, line=100., load=40., crowded=False, at=100., issued=0):
    """The limit every half second for a worker that takes all that it gets."""
    limits = []
    for i in range(int(2*seconds)):
        at += .5
        if not i % 2:
            brake.measure(load)
        rate = min(line, brake.limit)
        issued += int(rate*62500)
        brake.update(at, issued, crowded(rate) if callable(crowded) else crowded)
        limits.append(brake.limit)
    return limits, at, issued


@pytest.mark.parametrize("line", [8., 100., 900.])
def test_there_is_no_limit_while_nobody_misses_anything(line):
    brake = Brake()
    assert set(flown(brake, 60, line=line)[0]) == {np.inf} and brake.best == pytest.approx(line)
    assert Options.read(dict(max_mbps=500)).max_mbps == 500


def test_slow_images_lower_the_speed_and_a_free_line_returns_it():
    brake = Brake()
    at, issued = flown(brake, 10)[1:]
    limits, at, issued = flown(brake, 5, crowded=True, at=at, issued=issued)
    assert limits[0] == pytest.approx(60) and limits == sorted(limits, reverse=True)
    assert limits[-1] == pytest.approx(20) and brake.reason == "imagery"  # A fifth always remains.
    limits, at, issued = flown(brake, 10, at=at, issued=issued)
    assert limits[0] == pytest.approx(20) and limits[-1] == np.inf and not brake.reason
    assert next(i for i, n in enumerate(limits) if n == np.inf) <= 14


def test_both_share_a_line_that_is_too_small():
    """Images get slower when 3D scenery takes more than 60 of the 100 Mbit/s."""
    brake = Brake()
    limits = np.minimum(100, flown(brake, 120, crowded=lambda rate: rate > 60)[0][40:])
    assert 40 < limits.mean() < 62 and (limits > 60).mean() < .4


def test_a_filling_processor_slows_3d_scenery_in_steps():
    brake = Brake()
    at, issued = flown(brake, 10)[1:]
    limits, at, issued = flown(brake, 20, load=84., at=at, issued=issued)
    assert limits[-1] == pytest.approx(20) and brake.reason == "processor"
    # It stays there between both limits, and returns below them.
    assert set(flown(brake, 20, load=75., at=at, issued=issued)[0]) == {limits[-1]}
    assert flown(brake, 30, load=50., at=at+20, issued=issued+20*2500000)[0][-1] == np.inf
    # Close to the veto it does not wait for the average.
    brake = Brake()
    at, issued = flown(brake, 10)[1:]
    assert flown(brake, .5, load=93., at=at, issued=issued)[0] == [pytest.approx(60)]


@pytest.mark.parametrize("chosen,limit,speed", [(0, np.inf, np.inf), (0, 30., 30.), (20, np.inf, 20), (20, 8., 8.)])
def test_a_number_in_the_settings_and_the_brake_both_count(chosen, limit, speed):
    from autoortho.photogrammetry.supervisor import Supervisor
    assert Supervisor._speed(NS(brake=NS(limit=limit)), Options(max_mbps=chosen)) == speed


def test_the_core_limit_counts_as_a_whole_processor():
    from autoortho.photogrammetry.supervisor import Capacity
    capacity = Capacity()
    capacity.cpu, capacity.threads, capacity.used_cores = 40., 8, 6.
    assert capacity.load() == 75.
    capacity.cpu = 95.
    assert capacity.load() == 95.


def imagery(at, **busy):
    from autoortho.photogrammetry.admission import Sample, VETOES
    return Sample(round(at*4)+1, 1, at, at, dict.fromkeys(VETOES, 0) | busy)


def test_3d_scenery_goes_on_beside_imagery_that_is_at_work():
    from autoortho.photogrammetry.admission import Observer
    observer = Observer(1)
    for at in np.arange(0, 10, .25):
        observer.observe(0, imagery(at, live_network=1, live_outstanding=9, live_queued=3, native_peak=8))
    # Without room on the PC nothing changes.
    assert observer.blockers(9.8)["network"] == {"live_network", "live_outstanding", "live_queued"}
    assert not any(observer.blockers(9.8, share=True).values())
    for name in ("timeout_cluster", "startup", "ram_brake"):
        waiting = Observer(1)
        for at in np.arange(0, 5, .25):
            waiting.observe(0, imagery(at, live_outstanding=9, **{name: 1} if at == 4. else {}))
        assert waiting.blockers(4.8, share=True)["network"] == {"settling"}


def test_3d_scenery_goes_on_while_images_are_saved():
    """Los Angeles on the MMMX47 flight: new land, saved every few seconds, and 3D scenery stopped half the time."""
    from autoortho.photogrammetry.admission import ROWS_BEHIND, Observer
    for queued, stopped in ((73 << 20, False), (ROWS_BEHIND, True)):
        observer, blocked = Observer(1), 0
        for at in np.arange(0, 30, .25):
            saving = at % 3 < 1
            observer.observe(0, imagery(at, exact_rows=2*int(saving), row_writing=int(saving), row_queue_bytes=queued))
            blocked += any(observer.blockers(at+.01, share=True).values())
        assert blocked == 120 if stopped else blocked < 10  # The first two seconds always.
        assert observer.blockers(at+.01)["disk"]


def test_more_memory_also_has_room_for_more_areas():
    ordinary, roomy = plan(), Demand(False)
    roomy.graphics = 6144
    for name, value in SETTLED.items():
        setattr(roomy, name, value)
    roomy.update(HERE, CITY, 1.)
    assert ordinary.options.max_cells == 1600 and roomy.options.max_cells == demand.ROOMY
    assert len(close(roomy)) > 1.15*len(close(ordinary)) and close(roomy) >= close(ordinary)
    assert CITY.max_cells == 400
    # A larger number in the settings is never reduced, and the growth has an end.
    for cells, most in ((160, 1700), (800, demand.ROOMY), (2000, 2000)):
        roomy.graphics = 8192
        roomy.update(HERE, replace(CITY, max_cells=cells), 1.)
        assert roomy.options.max_cells == most


def test_detail_with_nothing_else_to_do_asks_for_more_memory():
    """It stops at a part of its room. That must be enough for the next step."""
    for others in np.arange(0., demand.OUTER+.1, .02):
        room = max(demand.QUARTERS, demand.MOST_FILLED-others)
        assert demand.IDLE*room+others > Spare.USED
    assert demand.IDLE < demand.detail.HOLD_BUDGET < .9


def test_a_full_plan_says_so(buried):
    d = buried.demand
    d.rows(3072, buried.active, buried.records)
    assert not d.full
    d.options = replace(d.options, max_cells=1)
    d.rows(3072, buried.active, buried.records)
    assert d.full


def test_a_few_missing_parts_in_the_distance_get_more_time(buried):
    d = buried.demand
    d._near = lambda key: 5000.
    d.rows(3072, buried.active, buried.records)
    buried.clock[0] += 2*demand.SHEET_WAIT
    assert buried.sheet in d.rows(3072, buried.active, buried.records)
    buried.clock[0] += demand.FAR_WAIT
    assert buried.sheet not in d.rows(3072, buried.active, buried.records)


def test_quarters_left_behind_make_room(buried):
    """A complete set of quarters that nobody wants any more must not hold its memory."""
    d = buried.demand
    d.regroup = True
    d.update(HERE, CITY, 2.)
    far = next(p for p in d.picks.values() if p.cell.level == 16 and p.level == 16)
    for key in below(far.key):
        d.ready[key] = model(Cell.of(key), 18)
        d.validated.add(key)
    assert far.key not in d.torn
    assert far in d.upcoming(1., 2000) and far.key not in d.torn and d.shown_otherwise(far)


# What is split


def quarters(view, budget=1 << 31, rounds=6):
    d = plan(view)
    picks = list(d.picks.values())
    shown, sharp = set(), {p.key for p in picks if p.level == 18}
    for _ in range(rounds):
        got = detail.split(view, picks, CITY, shown, sharp | shown, set(), set(), {}, budget, 0., d.planner.zone)
        shown = set(got.parts)
    return got


def test_near_visible_quarters_go_before_farther_unseen_ones_on_a_side_view():
    # New York, 245 s. The aircraft flies northeast while the camera looks west.
    v = replace(HERE, lat=40.744570, lon=-73.962133, aircraft_lat=40.744570, aircraft_lon=-73.962133,
                agl=513., aircraft_agl=513., heading=298., track=39., speed=64., fov=75., pitch=-13.)
    visible, unseen = 0x5cfb4b64, 0x5cfb4b6c
    d = plan(v)
    picks = [d.picks[k] for k in (visible, unseen)]
    assert picks[0].seen and not picks[1].seen
    assert picks[0].distance < picks[1].distance and picks[0].zone > picks[1].zone
    sharp = {visible, unseen}

    def split(view):
        return detail.split(view, picks, CITY, set(), sharp, set(), set(), {}, 100*MiB,
                            view.speed, zone.Zone.of(view))

    side = split(v)
    forward = split(replace(v, heading=v.track))
    assert side.children == forward.children and side.sharp == forward.sharp and side.bytes == forward.bytes
    assert len(side.parts) == 8
    assert min(side.parts, key=side.parts.get) in below(visible)
    assert min(forward.parts, key=forward.parts.get) in below(unseen)


def test_quarters_surround_the_aircraft_and_nearer_ones_win():
    views = [replace(HERE, heading=h) for h in (0., 180.)]
    plenty = [quarters(v) for v in views]
    assert plenty[0].parts.keys() == plenty[1].parts.keys()
    assert {level_of(k) for k in plenty[0].parts} >= {17, 18, 19}
    small = [quarters(v, 400*MiB) for v in views]
    around = zone.Zone.of(HERE)
    for got in small:
        assert got.bytes <= 400*MiB
        split = [around.around(Cell.of(k)) for k in got.children if level_of(k) == 16]
        assert max(split) < 1500  # The ordinary reach first, growth afterwards.
    assert max(around.around(Cell.of(k)) for k in plenty[0].children) > 1500


# What stays


def test_what_lies_behind_leaves_first_and_a_turn_changes_nothing():
    d = plan(replace(HERE, speed=60., track=0.))
    ahead, behind = (min((p for p in d.picks.values() if side*offset(p)[1] > 1500 and p.cell.level == 16),
                         key=lambda p: abs(p.distance-1800)+abs(offset(p)[0])) for side in (1, -1))
    near = min(d.picks.values(), key=lambda p: p.zone)
    rows = [model(p.cell, megabytes=30.) for p in (behind, ahead, near)]
    d.ready = {row.key: row for row in rows}
    d.validated.update(d.ready)
    active = {row.key: row.asset for row in rows}
    for heading in (0., 180.):
        d.update(replace(HERE, speed=60., track=0., heading=heading), CITY, 1.)
        assert d.rows(90, active, records(rows)).keys() == {ahead.key, near.key}
        d.no_room.clear()


def test_a_full_catalog_builds_nothing_that_it_would_turn_away():
    options = replace(CITY, max_cells=25)
    d = plan(options=options)
    order = sorted((p for p in d.picks.values()), key=lambda p: p.keep)
    rows = [model(p.cell) for p in order]
    d.ready = {row.key: row for row in rows}
    d.validated.update(d.ready)
    assert d.edge == math.inf and len(rows) > 150
    chosen = d.rows(3072, {}, records(rows))
    most = d.options.max_cells*3//2
    assert len(chosen) == most == 150 and d.edge == order[most-1].keep
    d.ready = chosen
    d.no_room.clear()
    left = {p.key for p in order[most:]}
    assert not left & {p.key for p in d.upcoming(1., 1000)} and not left & {p.key for p, _ in d.rank(1., 3072, 100)}
    del d.ready[order[3].key]
    assert order[3] in d.upcoming(1.2, 1000)  # A closer one still takes its place.


def test_what_comes_next_is_asked_for_after_each_model_and_found_out_ten_times_a_second(monkeypatch):
    d = plan()
    asked = lambda now, started=(): [p.key for p, _ in d.rank(now, 3072, 100, started=started)]
    looked = []
    monkeypatch.setattr(d, "_refresh", lambda refresh=d._refresh: looked.append(1) or refresh())
    first = asked(1.)
    assert len(first) >= 4 and asked(1.04) == first and len(looked) == 1
    # Those that started or are there leave the list, and the next ones move up.
    later = asked(1.05, {first[0]})
    assert first[0] not in later and later[:len(first)-1] == first[1:] and len(later) == len(first)
    row = model(Cell.of(first[1]), d.picks[first[1]].level)
    d.ready[row.key] = row
    d.validated.add(row.key)
    assert not {first[0], row.key} & set(asked(1.06, {first[0]})) and len(looked) == 1
    d.no_room.add((first[2], 16))
    d.no_room.add((first[2], 18))
    assert first[2] not in asked(1.07) and len(looked) == 2
    asked(1.2)
    assert len(looked) == 3
    d.regroup = True
    assert d.update(HERE, CITY, 5.) and not d.answers


@pytest.fixture
def live(tmp_path):
    with closing(session.Session(tmp_path, ())) as s:
        s.view, s.options, s.graphics = HERE, CITY, 3072
        s.demand.graphics = 3072
        s.demand.update(HERE, CITY, 1.)
        yield s


def test_ground_heights_of_wanted_areas_outlive_a_long_flight(live, monkeypatch):
    monkeypatch.setattr(session, "GRIDS", 50)
    monkeypatch.setattr(session, "bare", lambda heights, wet: heights)
    wanted = list(live.demand.picks.values())[:40]
    far = [replace(p, key=i) for i, p in enumerate(wanted*3)]
    live.peer = "peer"
    for i, pick in enumerate((*wanted, *far)):
        live.probe_id, live.probe = i, (pick, 16, 0.)
        live._heights(wire.HEIGHTS.pack(b"APH1", live.token, i, live.generation, bytes([1])*225, *[5.]*225), "peer")
    assert len(live.terrain) == 50 and all(p.key in live.terrain for p in wanted)


def test_a_quarter_without_heights_asks_for_them(live, monkeypatch):
    monkeypatch.setattr(live, "_ask_terrain", lambda now: None)
    home = Cell.at(LAT, LON)
    d = live.demand
    d.ready[home.ident] = model(home, 18)
    d.validated.add(home.ident)
    d.fitted.add(home.ident)
    d.regroup, d.plan_after = True, 0.
    d.update(HERE, CITY, 1.)
    assert d.quarters(1.) and not live.terrain
    live.gate.allow(True)
    assert live.gate.apply(1, live.gate.clock(), {}, MAX_CREDIT)
    live._land = lambda now: None
    live.rank_after = 0.
    live.probe = next(iter(d.picks.values())), 16, 1.
    live._schedule(1.)
    asked = {pick.key for pick, _ in live.ahead_probes.values()} | {live.probe[0].key}
    assert home.ident in asked


def answer(live, serial, pick, flags, monkeypatch=None):
    live.peer = "peer"
    live._heights(wire.HEIGHTS.pack(b"APH1", live.token, serial, live.generation, bytes(flags), *[5.]*225), "peer")


def test_ground_that_x_plane_refuses_leaves_the_line_to_the_others(live, monkeypatch):
    """Over Rio a few such areas were asked for up to 88 times a second, and nothing else came through."""
    clock = [1.]
    monkeypatch.setattr(session.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(live, "_ask_terrain", lambda now: None)
    picks = [p for p in live.demand.picks.values() if not p.key >> 32][:300]
    # The refused ones are the most wanted, and they are wanted as models of both kinds.
    refused, others = picks[:100], picks[100:]
    asked = {p.key: 0 for p in picks}
    done = 0.
    while clock[0] < 61:
        live._ahead(picks, clock[0])
        for serial, (pick, _) in list(live.ahead_probes.items()):
            asked[pick.key] += 1
            answer(live, serial, pick, [pick in others]*225)
        if not done and all(p.key in live.terrain for p in others):
            done = clock[0]
        clock[0] += .1
    assert done and done < 6
    assert all(1 <= asked[p.key] <= 5 for p in refused) and all(asked[p.key] == 1 for p in others)
    assert live.probe_misses == sum(asked[p.key] for p in refused) and len(live.no_ground) == 100
    assert live.no_ground_last[1] == 225
    # Its packets wait as well, and so does the choice of the next job.
    live.demand.ready.clear()
    assert not {p.key for p in live._detail_ahead(clock[0]-.05)} & {k for k in live.no_ground if live._groundless(k, clock[0]-.05)}
    quarter = replace(refused[0], key=refused[0].key | 300 << 32)
    live.no_ground[refused[0].key] = clock[0]+1, 1
    assert live._groundless(quarter.key, clock[0]) and not live._groundless(quarter.key, clock[0]+1)
    # Not even once the pause is over: without heights nothing can use its packets.
    clock[0] += 100
    assert live._detail_ahead(clock[0])
    assert not {c.ident for c, _ in live._following(-1, clock[0])} & live.no_ground.keys()
    # Once X-Plane has loaded it, nothing remembers the refusals.
    clock[0] += 1000
    live._ahead(refused[:1], clock[0])
    serial, = live.ahead_probes
    answer(live, serial, refused[0], [1]*225)
    assert refused[0].key in live.terrain and refused[0].key not in live.no_ground


def test_a_point_that_x_plane_leaves_out_does_not_cost_the_area(live, monkeypatch):
    monkeypatch.setattr(session, "bare", lambda heights, wet: heights)
    pick = next(iter(live.demand.picks.values()))
    flags = [1]*225
    flags[0] = flags[100] = flags[101] = 0
    flags[224] = 2
    live.probe_id, live.probe = 1, (pick, 16, 0.)
    answer(live, 1, pick, flags)
    found = live.terrain[pick.key]
    assert set(found.heights) == {5.} and found.water == 1 << 224
    assert not live.probe_misses and live.probe_patches == 1
    # Rows that are missing altogether mean that the ground is not there yet.
    live.terrain.clear()
    live.probe_id, live.probe = 2, (pick, 16, 0.)
    answer(live, 2, pick, [0]*45+[1]*180)
    assert not live.terrain and live.probe_misses == 1


def test_a_turn_holds_nothing_back(live):
    live._review_work(1.)
    live.turn_origin = HERE
    live._review_work(1.1)
    assert not live.gate.starts_paused and live._any_heading()


# On the line


def test_a_group_carries_land_and_several_models(city, monkeypatch):  # noqa: F811
    near, _ = family(10)
    src = source(16)
    monkeypatch.setattr(src.get, "depth", lambda: 48)
    src.split = src.overlap = True
    for cell in near:
        src.plan(cell, 16)
        src.plan(cell, 18)
    sent = []
    monkeypatch.setattr(src.get, "launch", lambda paths, plans: sent.append((paths, plans)))
    src.companions, src.following = near[:4], tuple((c, 18) for c in near[4:])
    src._send_ahead([], 0, {}, near[9], 48)
    (paths, plans), = sent
    assert set(near[:4]) <= set(plans) and len(paths) == len(set(paths)) <= 48
    assert len([c for c in plans if c in near[4:]]) >= 2
    levels = {len(p.split("!1s")[1].split("!")[0]) for p in paths}
    assert min(levels) <= 16 and max(levels) == 18
    # Land alone never takes more than half while detail waits.
    sent.clear()
    src.companions = tuple(near)
    src._send_ahead([], 0, {}, near[9], 8)
    assert sum(len(v) for c, v in sent[0][1].items() if len(v) == 1) <= 8


def test_index_pages_travel_with_the_packets_before_them(city, monkeypatch):  # noqa: F811
    """The next close models lie in unvisited areas. One group brings their pages, the next their packets."""
    near, _ = family(6)
    src = source(16)
    monkeypatch.setattr(src.get, "depth", lambda: 48)
    src.split = src.overlap = True
    src.plan(near[0], 16)
    src.following, src.urgent = tuple((c, 18) for c in near), 0
    src.get.more = lambda: True  # Room for a whole group.
    with closing(src.get):
        lone = src.get.request_counts["BulkMetadata"]
        src._send_ahead([], 0, {}, CELL, 48)
        assert len(src.pages) == 6 and not src.get.flight.plans
        src._land(True)
        assert src.get.request_counts["BulkMetadata"] == lone+6 and src.get.waves == 1 and not src.pages
        src._send_ahead([], 0, {}, CELL, 48)
        assert len(src.get.flight.plans) >= 2 and not src.pages
        src._land(True)
        first, = [c for c, _ in src.following[:1]]
        assert all(src._held(node.resource()) for node, _ in src.plan(first, 18))
        assert src.pieces(first, 18)


def test_a_broken_page_ends_nothing_and_is_not_asked_for_again_at_once(city, monkeypatch):  # noqa: F811
    near, _ = family(3)
    src = source(16)
    monkeypatch.setattr(src.get, "depth", lambda: 48)
    src.split = src.overlap = True
    src.plan(near[0], 16)
    src.following, src.urgent = tuple((c, 18) for c in near), 0
    with closing(src.get):
        src._send_ahead([], 0, {}, CELL, 48)
        bad = next(iter(src.pages))
        src.get.settle()
        src.get.flight.bodies[bad] = b"?"
        src._land()
        assert bad in src.quarantine and len(src.invalid) == 1
        src._send_ahead([], 0, {}, CELL, 48)
        assert bad not in src.pages and src.get.flight.plans


def test_loading_screen_opens_index_pages_in_groups(city):  # noqa: F811
    near, _ = family(6)
    src = source(16)
    with closing(src.get):
        src.stock_up([(c, 18) for c in near], lambda: None)
        # One lookup at a time only down to the page they share.
        assert src.get.request_counts["BulkMetadata"]-src.get.parallel_requests <= 5
        assert src.stock_requests >= 6*16 and src.get.waves <= 9


def test_land_beyond_the_next_close_model_waits(live, monkeypatch):
    monkeypatch.setattr(live, "_ask_terrain", lambda now: None)
    live.reached = 100.
    live._land(1.)
    order = [p for p in live.upcoming]
    assert live.builder.urgent == sum(p.score <= 1600 for p in order) and 0 < live.builder.urgent < len(order)
    live.reached = float("inf")
    live._land(1.)
    assert live.builder.urgent == len(live.builder.wanted)


@pytest.mark.parametrize("arrival", [12.58, 13.10, 15.53])
def test_zone_keeps_the_first_sharp_quarter_through_a_disk_hold(live, arrival):
    """Packet look-ahead continues. The conversion queue respects display ownership."""
    home = Cell.at(LAT, LON)
    d = live.demand
    whole = model(home, 18)
    d.ready[home.ident] = whole
    d.validated.add(home.ident)
    d.fitted.add(home.ident)
    d.regroup = True
    d.update(HERE, CITY, 2.)
    first = d.quarters(2.)
    sharp = first[-1].key
    assert len(first) == 4 and first[-1].level == 19
    for part in first:
        d.ready[part.key] = model(part.cell, part.level)
        d.validated.add(part.key)
    d.regroup = True
    d.update(HERE, CITY, arrival)
    d.picks = {k: p for k, p in d.picks.items() if k & 0xffffffff == home.ident}
    live.terrain[home.ident] = FLAT
    live.governor.state, live.guard = "normal", ""
    live.gate.allow(True)
    active = {k: d.ready[k].asset for k in below(home.ident)}
    hidden = State(1, 1, 1, {home.ident: whole.asset, **active}, {}, {}, frozenset(active))
    live.state = hidden
    started = []
    live.builder.jobs = NS(put_nowait=started.append)

    def schedule(seq, now, busy=False):
        live.gate.clock = lambda: now
        assert live.gate.apply(seq, now, {"disk": busy}, MAX_CREDIT)
        live.rank_after = 0.
        live._schedule(now)

    schedule(1, arrival, 13 <= arrival < 15.5)
    schedule(2, 15.75)
    assert not started
    assert any(cell.ident in below(sharp) for cell, _ in live._following(home.ident, 15.75))
    # A placement acknowledgement releases the next job, even if the
    # same callback also released the old whole model.
    live.state = State(2, 1, 2, active, {}, {})
    schedule(3, 16.3)
    assert len(started) == 1 and started[0].pick.key >> 32 >= 256


@pytest.mark.parametrize("water, expected", [(0, True), (1, True), ((1 << 112)-1, True),
                                              ((1 << 113)-1, False), ((1 << 225)-1, False)])
def test_schedule_detail_after_a_bare_base_without_a_saved_model(live, water, expected):
    """The coarse job finishes with Nothing. Its finer replacement is a cold start."""
    key = Cell.at(LAT, LON).ident
    d = live.demand
    d.picks = {key: d.picks[key]}
    live.terrain[key] = session.Terrain((5.,)*225, water)
    live.state, live.governor.state, live.guard = State(0, 1, 1, {}, {}, {}), "normal", ""
    live.gate.clock = lambda: 1.
    live.gate.allow(True)
    assert live.gate.apply(1, 1., {}, MAX_CREDIT)
    started = []
    live.builder.jobs = NS(put_nowait=started.append)
    live.rank_after = 0.
    live._schedule(1.)
    assert [j.level for j in started] == [16]
    live._completed(Outcome(started.pop(), error="Nothing"))
    assert [(p.key, level) for p, level in d.rank(2., 3072, 0)] == [(key, 18)]
    live._schedule(2.)
    assert [(j.level, j.cache_only) for j in started] == ([(18, False)] if expected else [])
    # Water without a building must not hold back the next ring or fill the queue.
    assert (key in d.empty) is not expected and d._due(d.picks[key], 2.) is expected
    if not expected:
        assert not d.rank(3., 3072, 0)


def test_close_status_counts_only_the_current_ring(live, monkeypatch):
    monkeypatch.setattr(session.time, "monotonic", lambda: 2.)
    d = live.demand
    assert live.status()["close_reach"] == 1.
    close = [p for p in d.picks.values() if p.level == 18 and not p.key >> 32]
    assert live.status()["close_due"] == len(close)
    for p in close[demand.NEXT:]:
        live._no_ground(p, 16, 1.)
    d._expand(2.)
    report = live.status()
    assert report["close_reach"] == 1.25 and report["close_due"] == demand.NEXT
    assert not report["reach_step"]


def test_the_scheduler_uses_the_close_fallback_after_an_empty_base(live, monkeypatch):
    d = live.demand
    p = next(p for p in d.picks.values() if p.level == 18)
    d.picks = {p.key: p}
    live.terrain[p.key] = FLAT
    live.state, live.governor.state, live.guard = State(0, 1, 1, {}, {}, {}), "normal", ""
    live.gate.clock = lambda: 2.
    live.gate.allow(True)
    assert live.gate.apply(1, 2., {}, MAX_CREDIT)
    monkeypatch.setattr(live, "_ask_terrain", lambda now: None)
    started = []
    live.builder.jobs = NS(put_nowait=started.append)
    d.failure(p.key, 16, "Nothing", 1.)
    for seq, busy in enumerate((True, False, False), 2):
        assert live.gate.apply(seq, 2., {"network": busy}, MAX_CREDIT)
        live.rank_after = 0.
        live._schedule(2.)
        if busy:
            assert not started
    assert [(j.pick.key, j.level, j.cache_only) for j in started] == [(p.key, 18, False)]


def test_the_scheduler_really_builds_a_torn_area(live, monkeypatch):
    """Its close model has no base below it and no saved file. It still has to start."""
    home = Cell.at(LAT, LON)
    d = live.demand
    for key in below(home.ident)[:3]:
        d.ready[key] = model(Cell.of(key), 18)
        d.validated.add(key)
    d.crowded.add(home.ident)
    d.regroup = True
    d.update(HERE, CITY, 1.)
    d.picks = {home.ident: d.picks[home.ident]}
    live.terrain[home.ident] = FLAT
    live.gate.clock = lambda: 1.
    live.gate.allow(True)
    assert live.gate.apply(1, 1., {}, MAX_CREDIT)
    live.state, live.governor.state, live.guard = State(0, 1, 1, {}, {}, {}), "normal", ""
    monkeypatch.setattr(live, "_ask_terrain", lambda now: None)
    started = []
    live.builder.jobs = NS(put_nowait=started.append)
    live.rank_after = 0.
    live._schedule(1.)
    assert [(job.pick.key, job.level, job.cache_only) for job in started] == [(home.ident, 18, False)]


# Before the flight


@pytest.mark.parametrize("most, megabytes", [(0, 600), (1600, 3072)])
def test_land_covers_the_circle_once(most, megabytes):
    cells = land((LAT, LON), 12000, most)
    assert len(cells) == len(set(cells)) and [c.level for c in cells][0] == 16
    owners = OrderedDict((c.ident, c) for c in cells)
    rng = np.random.default_rng(4)
    for x, y in rng.uniform(-8000, 8000, (300, 2)):
        lat, lon = LAT+y/DEG, LON+x/DEG/math.cos(math.radians(LAT))
        home = Cell.at(lat, lon)
        assert sum(home.parent(level).ident in owners for level in (14, 15, 16)) == 1
    wanted = plan(options=replace(CITY, graphics_budget_mb=megabytes), reach=1.).picks
    wanted = {k: p for k, p in wanted.items() if p.level < 18}
    same = sum(c.ident in wanted for c in cells if distance(LAT, LON, c.lat, c.lon) > 7000)
    assert same > .8*sum(distance(LAT, LON, p.cell.lat, p.cell.lon) > 7000 for p in wanted.values())
    assert land((80., 10.), 12000) == ()


def test_loading_screen_goes_on_past_the_ordinary_reach():
    cells = [Cell.at(LAT, LON)]
    first, more = (detail.around((LAT, LON), cells, 22, 3000, grow=g) for g in (1., zone.GROW))
    assert set(first) < set(more)
    assert r.STOCK_BUDGET >= 150 << 20


# Short of graphics memory


def size(pick):
    """Models of this city are half as large again as the usual ones."""
    return 1.5*DETAIL_BYTES[pick.texture]/MiB if pick.level == 18 else 1.


def crowded(megabytes, before=3072):
    """Everything that a plan with plenty of memory wanted is on display. Then it has to fit into less."""
    d = plan(options=replace(CITY, graphics_budget_mb=before))
    rows = {p.key: model(p.cell, 18 if p.level == 18 else p.cell.level, size(p))
            for p in d.picks.values() if not p.key >> 32 >= 256}
    d.ready, d.validated = dict(rows), set(rows)
    d.graphics, d.regroup = megabytes, True
    for now in range(3, 13):  # The sizes settle within a few plans.
        d.regroup = True
        d.update(HERE, replace(CITY, graphics_budget_mb=megabytes), float(now))
    return d, rows, {key: row.asset for key, row in rows.items()}


@pytest.mark.parametrize("megabytes", [600, 1000, 1500])
def test_with_less_memory_the_land_stays_and_the_plan_fits(megabytes):
    d, rows, active = crowded(megabytes)
    sharp = [p for p in d.picks.values() if p.level == 18 and not p.key >> 32 and p.key not in d.split.children]
    ground = [p for p in d.picks.values() if p.level < 18]
    planned = sum(map(size, sharp))+len(ground)+d.split.bytes/MiB
    assert .6*megabytes <= planned <= 1.05*megabytes
    assert sharp and max(p.zone for p in sharp) < 4000
    # All of it, some with larger models than before. The smallest budget ends a little earlier.
    covered, end = {p.key for p in d.picks.values()}, 12000 if megabytes >= 1000 else 10500
    assert all(key in covered or covered.intersection(above(key)) for key, row in rows.items()
               if not key >> 32 and distance(HERE.lat, HERE.lon, row.lat, row.lon) < end)


def test_detail_gives_its_memory_back_through_coarse_models():
    d, rows, active = crowded(600)
    used = sum(row.weight for row in rows.values()) >> 20
    d.tight = True
    given = d.rank(8., 3072, used, active=active, records=records(rows.values()))
    back = [pick for pick, level in given if level == 16 and pick.key in rows and rows[pick.key].level == 18]
    # The most distant ones first. A model near the aircraft is not among them.
    assert len(back) >= 4 and [p.keep for p in back] == sorted((p.keep for p in back), reverse=True)
    assert min(p.keep for p in back) > 2000
    d.tight = d.pressed = False
    given = d.rank(8., 3072, used, active=active, records=records(rows.values()))
    assert not any(level == 16 and pick.key in rows for pick, level in given)


def test_a_full_card_ends_the_view_and_not_the_buildings_nearby():
    d, rows, active = crowded(400)
    chosen = d.rows(400, active, records(rows.values()))
    assert sum(row.weight for row in chosen.values()) <= 400*MiB and d.pressed
    gone = [distance(HERE.lat, HERE.lon, row.lat, row.lon) for key, row in rows.items() if key not in chosen]
    kept = [distance(HERE.lat, HERE.lon, row.lat, row.lon) for row in chosen.values()]
    assert min(gone) > 2500 and min(kept) < 500
    assert any(row.level == 18 for row in chosen.values())
    assert min(gone) <= d.edge+1000 < math.inf  # Nothing further out is built in vain.


def test_no_more_models_than_the_plugin_shows(monkeypatch):
    d, rows, active = crowded(3072)
    everything = d.rows(3072, active, records(rows.values()))
    monkeypatch.setattr(demand, "MOST_MODELS", 300)
    chosen = d.rows(3072, active, records(rows.values()))
    assert len(everything) > 300 == len(chosen)
    keep = {key: d.picks[key].keep for key in everything if key in d.picks}
    assert max(keep[key] for key in chosen if key in keep) <= sorted(keep.values())[305]


def test_a_better_model_that_does_not_fit_leaves_the_present_one():
    d, rows, active = crowded(400)
    plain = {key: model(Cell.of(key), 16) for key in rows if not key >> 32}
    shown = {key: row.asset for key, row in plain.items()}
    d.ready = {**plain, **{key: row for key, row in rows.items() if row.level == 18}}
    chosen = d.rows(400, shown, records([*rows.values(), *plain.values()]))
    near = {key for key, row in plain.items() if distance(HERE.lat, HERE.lon, row.lat, row.lon) < 2500}
    assert near <= set(chosen) and sum(row.weight for row in chosen.values()) <= 400*MiB
