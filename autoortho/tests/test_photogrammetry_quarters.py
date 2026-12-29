"""Close areas split into quarters, each as sharp as the source allows."""
from contextlib import closing
from dataclasses import replace
import random
import threading
import time
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho.photogrammetry import builder, detail, protocol as wire, rocktree as r, scenery, zone
from autoortho.photogrammetry.builder import Job
from autoortho.photogrammetry.demand import IDLE, MOST_SPARE, Demand
from autoortho.photogrammetry.elevation import History, Profile, encode
from autoortho.photogrammetry.fixtures import boxes
from autoortho.photogrammetry.geo import Cell, above, below, distance, level_of
from autoortho.photogrammetry.options import AUTO_GRAPHICS_MB, MiB, Options
from autoortho.photogrammetry.session import Session
from autoortho.photogrammetry.zone import Zone
from autoortho.tests.test_photogrammetry_merging import needs_plugin
from autoortho.tests.test_photogrammetry_planner import V
from autoortho.tests.test_photogrammetry_plugin import Peer
from autoortho.tests.test_photogrammetry_refinement import CELL, CUSTOM, FLAT, State, VIEW
from autoortho.tests.test_photogrammetry_waves import city, mesh, source, tls  # noqa: F401
from tools.photogrammetry.host import Host

LOW = replace(V, lat=CELL.lat, lon=CELL.lon, aircraft_lat=CELL.lat, aircraft_lon=CELL.lon,
              agl=60., pitch=-5., heading=0., roll=0., fov=60., width=1920, height=1080)
DEEP = Options(enabled=True, quality="custom", max_level=22)


def row(key, sharp=False, asset=None):
    cell = Cell.of(key)
    level = cell.sharpest if sharp else cell.base
    return wire.Row(key, (asset or key*2+sharp).to_bytes(16, "little"), cell.lat, cell.lon, 5.,
                    level, MiB//2, MiB//2, 40)


# Geometry and keys


@pytest.mark.parametrize("lat,lon", [(19.43, -99.09), (-33.9, 151.2), (0., 0.), (-.001, -.001), (70.1, 179.99)])
def test_quarters_cover_their_area_and_keep_their_family(lat, lon):
    cell = Cell.at(lat, lon)
    level = [cell.ident]
    for depth in range(1, 5):
        area = level[-1]
        own = [Cell.of(k) for k in below(area)]
        whole = Cell.of(area)
        assert [c.ident for c in own] == list(below(area)) and {c.level for c in own} == {16+depth}
        assert all(c.path()[:-1] == whole.path() and above(c.ident)[0] == area for c in own)
        assert {c.path()[-1] for c in own} == set("0123")
        assert np.mean([c.lat for c in own]) == pytest.approx(whole.lat, abs=1e-10)
        assert max(c.lon for c in own)-min(c.lon for c in own) == pytest.approx(whole.width/2)
        assert sum(c.place[2]**2 for c in own) == pytest.approx(whole.place[2]**2)
        assert all(level_of(c.ident) == c.level and c.ident & 0xffffffff == cell.ident for c in own)
        level.append(random.Random(depth).choice(own).ident)
    assert above(level[-1])[:4] == level[-2::-1]
    with pytest.raises(ValueError):
        below(level[-1])


def test_wire_accepts_only_plausible_quarters():
    key = below(CELL.ident)[2]
    assert len(row(key).pack()) == len(row(CELL.ident).pack())
    assert row(key, sharp=True).pack()
    for bad in (replace(row(key), level=16), replace(row(key), level=20),
                replace(row(key), key=key | 1 << 60)):
        with pytest.raises(ValueError):
            bad.pack()


# What to split


def split(view, shown=(), sharp=None, *, options=DEEP, dull=(), crowded=(), sizes=None, budget=1 << 30, speed=0.):
    near = distance(view.lat, view.lon, CELL.lat, CELL.lon)
    pick = NS(key=CELL.ident, cell=CELL, level=18, distance=max(0., near-CELL.size[1]/2))
    sharp = {CELL.ident, *shown} if sharp is None else sharp
    return detail.split(view, [pick], options, set(shown), sharp, set(dull), set(crowded), sizes or {}, budget, speed)


def test_detail_deepens_one_level_at_a_time_towards_the_camera():
    shown = set()
    seen = []
    for _ in range(5):
        plan = split(LOW, shown)
        assert not plan.parts.keys() & plan.children.keys()
        seen.append(max(map(level_of, plan.parts)))
        shown = set(plan.parts)
    assert seen == [17, 18, 19, 20, 20]
    place = detail.camera_space(LOW)
    nearest = min(plan.parts, key=lambda k: place(Cell.of(k))[0])
    assert level_of(nearest) == 20 and nearest in plan.sharp
    # Every spot belongs to exactly one model.
    assert sum(Cell.of(k).place[2]**2 for k in plan.parts) == pytest.approx(1.)
    assert max(map(level_of, split(LOW, shown, options=replace(DEEP, max_level=20)).parts)) == 18
    assert not split(LOW, options=replace(DEEP, max_level=18)).parts
    assert not split(LOW, sharp=set()).parts  # Its own close model comes first.


def test_open_area_stays_open_while_there_is_room():
    limit = detail.reach(LOW, DEEP)[0]
    edge = CELL.lat-CELL.height/2

    def at(metres, shown=(), budget=64*MiB):
        return bool(split(replace(LOW, lat=edge-metres/111195, agl=0.), shown,
                          options=replace(DEEP, max_level=19), budget=budget, sizes=dict.fromkeys(shown, 2*MiB)).parts)

    own = below(CELL.ident)
    assert at(.95*limit) and not at(1.05*limit)
    # A zoom, a turn or a few hundred metres never take detail away.
    assert at(1.05*limit, own) and at(1.25*limit, own) and at(3*limit, own)
    assert not at(1.05*limit)
    assert not at(3*limit, own, budget=4*MiB)
    wide = split(LOW, own).parts
    for changes in (dict(fov=90.), dict(heading=180.), dict(fov=5.), dict(pitch=-80.)):
        assert split(replace(LOW, **changes), own).parts.keys() >= wide.keys() & set(own)


def test_areas_out_of_reach_give_way_farthest_first():
    cells = [Cell(CELL.row-i, CELL.col) for i in range(8)]
    view = replace(LOW, lat=CELL.lat, agl=0.)
    picks = [NS(key=c.ident, cell=c, level=18, distance=max(0., (i-.5)*CELL.size[1])) for i, c in enumerate(cells)]
    opened = {k for c in cells[1:] for k in below(c.ident)}
    options = replace(DEEP, max_level=19)

    def plan(budget, hold=True):
        got = detail.split(view, picks, options, opened, {c.ident for c in cells} | opened, set(), set(),
                           dict.fromkeys(opened, 4*MiB), budget, 0., hold=hold).children
        return [i for i, c in enumerate(cells) if c.ident in got]
    assert plan(1 << 30) == list(range(8))
    fewer = plan(60*MiB)
    assert fewer == list(range(len(fewer))) and 2 < len(fewer) < 8   # The new, near one included.
    # When they cost X-Plane too much, they go although there is room.
    assert plan(1 << 30, hold=False) == [0, 1, 2]


def test_zoom_brings_the_detail_that_the_picture_can_show():
    limit = detail.reach(replace(LOW, fov=24.), DEEP)[0]
    away = replace(LOW, lat=CELL.lat-CELL.height/2-1.4*limit/111195, agl=0., pitch=0., fov=24.)
    assert away.fov > 20 and split(away, options=replace(DEEP, max_level=19)).sharp
    assert not split(replace(away, heading=180.), options=replace(DEEP, max_level=19)).parts
    assert not split(replace(away, fov=60.), options=replace(DEEP, max_level=19)).parts
    assert not split(away, options=replace(DEEP, max_level=19), speed=60.).parts


def test_fast_flight_opens_only_levels_that_last():
    assert split(LOW, speed=100.).parts
    shown = split(LOW).parts
    assert max(map(level_of, split(LOW, shown).parts)) == 18
    assert max(map(level_of, split(LOW, shown, speed=100.).parts)) == 17
    assert not split(LOW, speed=400.).parts
    assert split(LOW, shown, speed=400.).parts.keys() == shown.keys()  # Never coarser at once.


def test_budget_and_sources_without_detail_limit_the_quarters():
    assert not split(LOW, budget=4*MiB).parts
    first = split(LOW)
    assert first.bytes <= 4*detail.SHARP_BYTES
    exact = split(LOW, first.parts, budget=first.bytes)
    assert exact.parts.keys() == first.parts.keys()  # Room for these, not for the next level.
    key = max(first.sharp)
    assert key not in split(LOW, dull={key}).sharp and key in split(LOW, dull={key}).parts
    assert not split(LOW, dull=set(first.parts)).parts
    assert not split(LOW, crowded={CELL.ident}).parts


# Exchange


@pytest.fixture
def demand():
    d = Demand(False)
    d.graphics = 2048
    put(d, CELL.ident, sharp=False)
    refresh(d, 0.)
    return d


def put(d, key, sharp=True):
    cell = Cell.of(key)
    # Whole areas make no claim about their quarters here. See the tests of the gaps.
    model = replace(row(key), level=18, quarters=0) if cell.level == 16 else row(key, sharp)
    d.ready[key] = model
    d.validated.add(key)
    d.fitted.add(CELL.ident)
    d.regroup = True


def refresh(d, now):
    d.update(LOW, DEEP, now)
    d._refresh()


def shown(d, active):
    records = {m.asset: NS(valid=True, row=m) for m in d.ready.values()}
    d.ready = d.rows(1024, {k: d.ready[k].asset for k in active if k in d.ready}, records)
    return set(d.ready)


def test_an_area_opens_with_each_quarter_as_it_will_stay(demand):
    picks = demand.quarters(1.)
    assert len(picks) == 4 and {above(p.key)[0] for p in picks} == {CELL.ident}
    assert [p.level for p in picks] == [19]*4 and len({p.distance for p in picks}) == 1
    # The rest follows at once when the first one is there.
    put(demand, picks[-1].key)
    refresh(demand, 1.)
    rest = [p for p in demand.quarters(1.) if above(p.key)[0] == CELL.ident]
    assert {p.key for p in rest} == {p.key for p in picks[:3]} and not any(p.distance for p in rest)
    assert demand.quarters(1.)[:3] == rest


def test_a_passed_area_goes_as_a_whole():
    """Half of it would be a coarser model, built only to be thrown away a moment later."""
    here, options = Zone.of(VIEW), replace(CUSTOM, max_level=20)
    picks, shown = [], []
    for i in range(1, 30):  # A row of areas behind the aircraft, each with level 20 in one quarter.
        cell = Cell(CELL.row-i, CELL.col)
        picks.append(NS(cell=cell, key=cell.ident, level=18, zone=600.*i, distance=600.*i, magnification=1.))
        shown += [*below(cell.ident)[1:], *below(below(cell.ident)[0])]
    sizes = dict.fromkeys(shown, 6 << 20)
    passed = detail.KEEP*detail.widened(detail.reach(VIEW, options), detail.GROW)[0]
    far = [p.key for p in picks if here.around(p.cell) > passed]
    assert len(far) > 5
    counts = []
    for budget in range(200, 1500, 50):
        plan = detail.split(VIEW, picks, options, dict.fromkeys(shown), set(shown), set(), set(), sizes, budget << 20,
                            zone=here)
        kept = [key for key in far if key in plan.children]
        assert all(below(key)[0] in plan.children for key in kept)
        counts.append(len(kept))
    assert counts == sorted(counts) and counts[0] == 0 and counts[-1] == len(far)


def _moving_city(graphics=128):
    """A moving camera with three sharp areas behind it and close models ahead."""
    from autoortho.photogrammetry.planner import Pick

    view = replace(LOW, fov=45., width=2560, height=1421, flags=LOW.flags | 8,
                   agl=440., aircraft_agl=440., track=0., speed=60.)
    d = Demand(False)
    d.graphics = graphics
    d.view, d.options = view, replace(DEEP, max_level=19)
    d.planner.zone, d.planner.speed = Zone.of(view), 60.
    rear = [Cell(CELL.row-i, CELL.col) for i in (2, 3, 4)]
    forward = [Cell(CELL.row+i, CELL.col+j) for i in range(4) for j in (0, 1)]
    for cell in rear+forward:
        gap = d.zone.around(cell)
        k = cell.ident
        d.picks[k] = Pick(cell, k, 18, 2048, gap, gap, 20., seen=cell in forward, zone=gap)
        d.fitted.add(k)
        if cell in rear:
            for part in below(k):
                d.ready[part] = replace(row(part, True), geometry=7*MiB//2)
        else:
            d.ready[k] = replace(row(k), level=18)
    d.validated.update(d.ready)
    return d, [c.ident for c in rear], [c.ident for c in forward]


def _replan(d):
    picks = [p for p in d.picks.values() if not p.key >> 32]
    parts = d._split(d.view, d.options, picks)
    d.picks = {p.key: p for p in (*picks, *parts)}
    d.answers.clear()
    d._refresh()


def test_unbuilt_sharp_models_cannot_evict_displayed_quarters_on_zoom():
    d, rear, front = _moving_city()
    active = {k: r.asset for k, r in d.ready.items()}
    local = {(k, 18): row(k).asset for k in rear}
    for i, fov in enumerate((80., 55., 40., 8., 40., 80.)):
        d.view = replace(d.view, fov=fov)
        _replan(d)
        assert set(rear) <= d.split.children.keys()
        assert not any(p.key in rear for p, _ in d.rank(i, 128, 56, active=active, local=local))
        assert any(above(p.key)[0] in front and p.level == 19 for p in d.quarters(i))
        assert shown(d, active) == active.keys()


def test_expensive_exchanges_leave_the_original_plan_in_charge_until_room_returns():
    d, rear, _ = _moving_city()
    # At a narrow angle the unmodified planner closes two of these
    # three areas. The displayed and warming models share the limit.
    counts = []
    for used in (90, 108, 109, 108, 110, 105, 103, 102):
        d.view = replace(d.view, fov=8., used_mb=used)
        _replan(d)
        counts.append(len(set(rear) & d.split.children.keys()))
    assert counts == [3, 3, 1, 1, 1, 1, 1, 3]


def test_unreported_arrivals_also_leave_room_for_the_old_and_the_new_models():
    d, rear, forward = _moving_city()
    d.view = replace(d.view, fov=8., used_mb=64)
    for area in forward:
        d.ready[area] = replace(d.ready[area], geometry=8*MiB)
    assert sum(r.weight for r in d.ready.values()) == 116*MiB
    _replan(d)
    assert not set(rear) & d.split.children.keys()


def test_retention_cannot_override_reduced_reach_or_critical_memory():
    d, rear, _ = _moving_city()
    d.graphics, d.tight = 16, True  # The detail share is smaller than one 16 MiB group.
    _replan(d)
    assert not set(rear) & d.split.children.keys()
    d, rear, _ = _moving_city()
    d.limits = 1., .6
    d.view = replace(d.view, fov=80.)
    _replan(d)
    assert rear[-1] not in d.split.children


def test_detail_goes_further_only_with_nothing_else_to_do(demand):
    d = demand
    d.limits, d.room = (zone.GROW, 1.), 2048.*MiB
    d.reach = zone.GROW
    now = [0.]

    def pass_time(times=1):
        for _ in range(times):
            now[0] += 1
            d.regroup = False
            d._expand(now[0])
        return d.spare

    waits = NS(distance=9999.)
    d._due, d.quarters = lambda *_: False, lambda *_: []
    assert pass_time(3) == pytest.approx(1.3) and d.regroup
    d.quarters = lambda *_: [waits]  # The last ring is not complete yet.
    assert pass_time(3) == pytest.approx(1.3) and not d.regroup
    d.quarters = lambda *_: []
    assert pass_time(40) == MOST_SPARE
    d.limits = 1., 1.  # The governor takes it back first of all.
    assert pass_time() == 1. and d.regroup
    d.limits, d.reach = (zone.GROW, 1.), zone.GROW
    d.split.bytes = int(IDLE*d.room)
    assert pass_time(5) == 1.
    # Level 21 and 22 would be finer than the screen out there.
    far = detail.widened(detail.REACH, zone.GROW, 2.)
    assert far == (2*detail.FAR[0], 2*detail.FAR[1], *detail.FAR[2:])


def test_areas_with_and_without_a_sharper_source_are_ranked_together(demand):
    # Both lead to the same distance: one opens sharp, one has only plain ones.
    other = Cell(CELL.row, CELL.col+1).ident
    put(demand, other, sharp=False)
    demand.fitted.add(other)
    refresh(demand, 1.)
    first = demand.split.children[CELL.ident]
    demand.split.children[other] = below(other)
    for a, b in zip(first, below(other)):
        demand.picks[b] = replace(demand.picks[a], key=b, cell=Cell.of(b))
    demand.split.sharp.difference_update(below(other))
    picks = demand.quarters(1., 9)
    assert len(picks) == 8 and all(p.distance > 0 for p in picks)


def test_whole_picture_sharpens_before_its_centre_is_perfect():
    d = Demand(False)
    d.successes = 1
    home = replace(LOW, agl=150.)
    cells = [Cell(CELL.row+i, CELL.col) for i in (1, 2, 4, -3)]
    cells.sort(key=lambda c: distance(home.lat, home.lon, c.lat, c.lon))
    ahead = [c for c in cells if c.lat > home.lat]
    d.update(home, DEEP, 1.)
    base = d.picks[CELL.ident]
    d.ready = {c.ident: None for c in cells}
    choices = [(replace(base, key=c.ident, cell=c, level=18, distance=0.), 18) for c in cells]
    near = replace(base, key=below(CELL.ident)[0], cell=Cell.of(below(CELL.ident)[0]), level=19)
    order = Session._order(NS(demand=d, view=home, cache={}, persistent=None, builder=NS(stream_cap=1, source=None)), choices,
                           [replace(near, distance=250.), replace(near, distance=1500.)], ())
    names = [p.distance or p.cell for p, _ in order]
    assert len(names) == 6 and [n for n in names if n in ahead] == ahead
    # The blurred areas in front come between a good and a perfect centre.
    assert names[0] in (250., ahead[0]) and max(map(names.index, ahead[:2])) < names.index(1500.)
    behind = next(c for c in cells if c not in ahead)
    assert names.index(behind) > names.index(ahead[1])


def test_scheduler_sees_more_than_two_blurred_areas(demand, monkeypatch):
    demand.ready.clear()
    demand.validated.clear()
    keys = [p.key for p in demand.picks.values() if p.key >> 32 == 0 and p.level == 18][:6]
    assert len(keys) == 6
    for key in keys:
        demand.ready[key] = row(key)
        demand.validated.add(key)
    refresh(demand, 1.)
    few = lambda: {p.key for p, level in demand.rank(1., 2048, 100) if level == 18}
    assert few() == set(keys)-{CELL.ident}  # Its quarters are chosen elsewhere.
    monkeypatch.setattr(detail, "SPLITTING", False)
    assert len(few()) == 2


@pytest.mark.parametrize("empty", [None, False, True])
def test_split_preserves_what_the_parent_actually_drew(demand, empty):
    # MMMX. The two northern quarters returned Nothing and Protected.
    # One last building outside the airport must survive the exchange.
    parent = CELL.ident
    pick = demand.picks[parent]
    # A model without a note counts as full.
    model = replace(demand.ready[parent], quarters={None: 0b1111, False: 0b0111, True: 0b0011}[empty])
    demand.complete(builder.Outcome(Job(1, pick, 18, 1024, FLAT), model))
    a, b, c, d = below(parent)
    put(demand, a)
    put(demand, b)
    demand.failure(c, 19, "NoFiner", 1.)
    demand.failure(c, 18, "Nothing", 1.)
    demand.failure(d, 18, "Protected", 1.)
    expected = {a, b} if empty else {parent}
    assert shown(demand, {parent}) == expected
    refresh(demand, 2.)
    assert shown(demand, expected) == expected
    if not empty:
        assert parent not in demand.split.children
        assert not any(p.key in (a, b, c, d) for p in demand.quarters(2., 100))


def test_a_missing_grandchild_only_holds_its_own_parent(demand):
    children = below(CELL.ident)
    area = children[1]
    pick = demand.picks[area]
    for key in children:
        put(demand, key)
    demand.complete(builder.Outcome(Job(1, pick, 19, 1024, FLAT), demand.ready[area]))
    refresh(demand, 1.)
    assert shown(demand, {CELL.ident}) == set(children)
    parts = below(area)
    for key in parts[:3]:
        put(demand, key)
    demand.failure(parts[3], 19, "Nothing", 2.)
    assert shown(demand, set(children)) == set(children)
    refresh(demand, 3.)
    assert area not in demand.split.children
    assert CELL.ident in demand.split.children


def test_occupied_quarters_follow_the_final_cut():
    import shapely

    # Leave the SW and SE quarters. OBJ coordinates are east, up, south.
    airport = shapely.box(-1000., -1000., 1000., 0.)
    model = scenery.convert(CELL, boxes(CELL, 18), FLAT, 512, protected=airport, synthetic=True)
    assert model.occupied == 0b0011


@pytest.mark.parametrize("source", ["built", "workspace", "reused"])
def test_a_model_from_the_disk_still_gets_its_sharper_quarters(demand, tmp_path, source):
    """Rio's coast stayed at level 18 for two minutes on a second visit, with the finished quarters on the disk."""
    import shapely
    from autoortho.photogrammetry import store
    from autoortho.photogrammetry.protocol import State

    shore = shapely.box(-1000., -1000., 1000., 0.)
    model = scenery.convert(CELL, boxes(CELL, 18), FLAT, 512, protected=shore, synthetic=True)
    parent = CELL.ident
    with store.Store(tmp_path, 8 << 20, free_space=0) as workspace:
        workspace.reconcile(State(0, 1, 1, {}, {}, {}))
        saved = workspace.write(CELL, parent, 18, model, "shore", {"grid": [0]*9})
        if source == "workspace":
            saved = store._read(workspace.folder(saved.asset), saved.asset).row
        elif source == "reused":
            saved = workspace.write(CELL, parent, 18, model, "shore", {"grid": [0]*9})
    assert saved.quarters == 0b0011
    demand.complete(builder.Outcome(Job(1, demand.picks[parent], 18, 1024, FLAT), saved, reused=source != "built"))
    a, b, c, d = below(parent)
    put(demand, a)
    put(demand, b)
    demand.failure(c, 18, "Nothing", 1.)
    demand.failure(d, 18, "Nothing", 1.)
    assert shown(demand, {parent}) == {a, b}


def test_parent_leaves_with_the_last_quarter_and_never_earlier(demand):
    own = [p.key for p in demand.quarters(1.)]
    active = {CELL.ident}
    for key in own[:3]:
        put(demand, key, sharp=False)
        assert CELL.ident in shown(demand, active)
    demand.void.add(own[3])  # No building there. It holds nothing back.
    assert shown(demand, active) == set(own[:3])
    refresh(demand, 2.)
    assert demand.missing(2.) < 1. and demand.shown_otherwise(demand.picks[CELL.ident])


def test_hidden_quarter_warms_before_its_own_children_replace_it(demand):
    # A disk hold ends. Three siblings are waiting under the displayed
    # parent. A single sharp quarter completes the set.
    choices = demand.quarters(1.)
    sharp = choices[-1].key
    root = CELL.ident
    parent = demand.ready[root]
    for p in choices:
        put(demand, p.key, sharp=p.key == sharp)
    refresh(demand, 2.)
    own = set(below(root))
    assert sharp in demand.split.children
    assert shown(demand, {root}) == own
    active = {root: parent.asset, **{k: demand.ready[k].asset for k in own if k != sharp}}
    asset = demand.ready[sharp].asset
    state = wire.State(2, 1, 2, active, {sharp: asset}, {}, frozenset(own-{sharp}))
    assert not demand.quarters(2., 100, display=state)
    # The ordinary following list can still request all the packets.
    assert set(below(sharp)) <= {p.key for p in demand.quarters(2., 100)}
    state.active[sharp] = state.pending.pop(sharp)
    state.waiting = frozenset(own)
    assert not demand.quarters(20., 100, display=state)
    assert not demand.quarters(20., 100, {(k, 19) for k in below(sharp)}, display=state)
    assert shown(demand, set(state.active)) == own
    # Acknowledging placement releases the next level right away.
    state.waiting = frozenset()
    del state.active[root]
    assert set(below(sharp)) <= {p.key for p in demand.quarters(20., 100, display=state)}


def test_placement_barrier_still_finishes_siblings_and_recovers_failed_load(demand):
    first = demand.quarters(1.)
    best = first[-1].key
    parent = demand.ready[CELL.ident]
    put(demand, best)
    refresh(demand, 2.)
    state = wire.State(1, 1, 4, {CELL.ident: parent.asset}, {}, {})
    assert {p.key for p in demand.quarters(2., 100, display=state)} == {p.key for p in first[:-1]}
    # A failed asset can be bypassed. A stale failure for the same key
    # cannot release a different replacement that's still warming.
    state.failed[best] = b'x'*16
    assert not any(p.key in below(best) for p in demand.quarters(2.2, 100, display=state))
    state.failed[best] = demand.ready[best].asset
    assert set(below(best)) <= {p.key for p in demand.quarters(2.4, 100, display=state)}


def test_sharper_revision_requires_its_own_placement(demand):
    first = demand.quarters(1.)
    best = first[-1].key
    for p in first:
        put(demand, p.key, sharp=False)
    old = {p.key: demand.ready[p.key].asset for p in first}
    put(demand, best)
    refresh(demand, 1.25)
    state = wire.State(1, 1, 4, old, {}, {}, warming={best: demand.ready[best].asset})
    next_level = set(below(best))
    pending = {p.key for p in demand.quarters(1.3, 100, display=state)}
    assert pending and not pending.intersection(next_level)
    state.active.update(state.warming)
    state.warming.clear()
    assert next_level <= {p.key for p in demand.quarters(1.5, 100, display=state)}


def test_zooming_out_keeps_the_quarters_until_the_saved_model_is_back(demand):
    own = [p.key for p in demand.quarters(1.)]
    for key in own:
        put(demand, key)
    saved = demand.ready[CELL.ident]
    assert shown(demand, {CELL.ident}) == set(own)
    far, options = replace(LOW, lat=LOW.lat-.03, aircraft_lat=LOW.lat-.03, agl=300.), replace(DEEP, max_cells=2000)
    demand.update(far, options, 20.)
    demand._refresh()
    assert demand.split.children[CELL.ident] == below(CELL.ident)  # Room left. Nothing changes.
    assert not demand.quarters(20.)
    demand.graphics = 2  # Something nearer needs the memory.
    demand.regroup = True
    demand.update(far, options, 21.)
    demand._refresh()
    assert not demand.split.parts and CELL.ident in demand.picks
    assert shown(demand, set(own)) == set(own)
    demand.picks = {CELL.ident: demand.picks[CELL.ident]}  # Real holes would go first.
    assert not demand.rank(20., 2048, 100)
    local = {(CELL.ident, 18): saved.asset}
    assert [(p.key, level) for p, level in demand.rank(20., 2048, 100, local=local)] == [(CELL.ident, 18)]
    demand.ready[CELL.ident] = saved
    demand.validated.add(CELL.ident)
    assert shown(demand, set(own)) == {CELL.ident}


@pytest.mark.parametrize("error", ["Unavailable", "Missing"])
def test_failed_sharp_quarter_uses_its_plain_model_then_retries(demand, error):
    best, *siblings = demand.quarters(1.)
    demand.failure(best.key, best.level, error, 1.)

    def choices(now):
        return [p.level for p in demand.quarters(now, 100) if p.key == best.key]

    assert best.level not in choices(1.001)
    refresh(demand, 1.2)
    assert choices(1.2) == [best.cell.base]
    put(demand, best.key, sharp=False)
    for sibling in siblings:
        put(demand, sibling.key)
    refresh(demand, 1.5)
    assert not choices(1.5)
    assert choices(3.1) == [best.level]
    demand.failure(best.key, best.level, error, 3.1)
    assert not choices(3.101) and not choices(12.)
    assert choices(13.2) == [best.level]
    demand.complete(builder.Outcome(Job(1, best, best.level, best.texture, FLAT), row(best.key, True)))
    assert (best.key, best.level) not in demand.retries and not choices(13.3)


@pytest.mark.parametrize("error", ["Unavailable", "Missing", "Invalid"])
@pytest.mark.parametrize("limit", [18, 19])
def test_an_unavailable_close_model_gets_another_chance(error, limit):
    demand = Demand(False)
    key = CELL.ident
    demand.graphics = 2048
    demand.ready[key] = row(key)
    demand.validated.add(key)
    options = replace(DEEP, max_level=limit)

    def close(now):
        demand.update(LOW, options, now)
        return [level for p, level in demand.rank(now, 2048, 0) if p.key == key]

    assert close(.5) == [18]
    demand.failure(key, 18, error, 1.)
    assert not close(1.5)
    assert close(3.1) == [18]
    if limit > 18:
        demand.failure(key, 18, error, 3.1)
        close(3.2)
        assert set(below(key)) <= set(demand.split.parts)


@pytest.mark.parametrize("error", ["NoFiner", "Nothing", "ValueError", "Protected"])
def test_failure_invalidates_an_already_ranked_quarter(demand, error):
    best = demand.quarters(1.)[0]
    demand.failure(best.key, best.level, error, 1.)
    assert best.key not in {p.key for p in demand.quarters(1.001) if p.level == best.level}


def test_empty_plain_quarter_can_still_have_a_sharp_model(demand):
    best = demand.quarters(1.)[0]
    demand.failure(best.key, best.cell.base, "Nothing", 1.)
    for key in below(CELL.ident):
        if key != best.key:
            put(demand, key)
    refresh(demand, 1.2)
    assert best.key in demand.void
    assert (best.key, best.level) in {(p.key, p.level) for p in demand.quarters(1.2, 100)}
    demand.failure(best.key, best.cell.base, "Protected", 1.2)
    refresh(demand, 1.4)
    assert best.key not in {p.key for p in demand.quarters(1.4, 100)}


def test_nothing_to_sharpen_is_remembered_without_retries(demand):
    best = demand.quarters(1.)[-1]
    demand.failure(best.key, best.level, "NoFiner", 1.)
    refresh(demand, 1.1)
    assert best.key in demand.dull and best.key not in demand.split.sharp and not demand.retries
    other = demand.quarters(1.2)[0]
    demand.failure(other.key, other.level, "Nothing", 1.2)
    refresh(demand, 1.3)
    assert other.key not in {p.key for p in demand.quarters(1.3, 9)}


def test_a_quarter_too_large_for_one_model_opens_its_own_quarters(demand):
    """The statue on Corcovado: its hill has more triangles than one model may have."""
    best = demand.quarters(1.)[-1]
    demand.failure(best.key, best.level, "ValueError", 1.)
    refresh(demand, 1.1)
    assert best.key in demand.dull and not demand.retries
    plain, = (p for p in demand.quarters(1.2, 9) if p.key == best.key)
    assert plain.level == best.cell.base
    for key in below(CELL.ident):
        put(demand, key, sharp=key != best.key)
    refresh(demand, 2.)
    assert set(below(best.key)) <= set(demand.split.parts)
    demand.failure(best.key, plain.level, "ValueError", 2.)  # Not even a plain one.
    assert demand.retries[best.key, plain.level][0] > 900.


def test_an_area_without_a_close_model_opens_with_the_ground_of_the_coarse_one():
    d = Demand(False)
    d.graphics = 2048
    d.ready[CELL.ident] = replace(row(CELL.ident), level=16)
    d.validated.add(CELL.ident)
    refresh(d, 0.)
    assert not d.split.parts and not d.quarters(0.)
    d.failure(CELL.ident, 18, "ValueError", 1.)
    refresh(d, 1.1)
    assert set(below(CELL.ident)) <= set(d.split.parts) and d.quarters(1.2)
    history, heights = History(), (5.,)*225
    job = NS(terrain=NS(heights=heights), epoch=1)
    assert history.quarter(job, Cell.of(below(CELL.ident)[0])) is None
    history.remember(job, CELL, 7, encode(np.full((15, 15), 4.)))
    assert history.quarter(job, Cell.of(below(CELL.ident)[0])).prior == encode(np.full((15, 15), 4.))


# Source


@pytest.mark.parametrize("depth", [1, 2])
def test_four_quarters_carry_the_same_triangles_as_their_area(city, depth):  # noqa: F811
    src = source()
    src.split = True
    with closing(src.get):
        whole = src.pieces(CELL, 18)
        count = src.get.requests
        areas = [CELL.ident]
        for _ in range(depth-1):
            areas = [k for a in areas for k in below(a)]
        own = [Cell.of(k) for k in below(areas[0])]
        level = own[0].base
        if depth == 1:
            pieces = [src.pieces(c, level) for c in own]
            assert src.get.requests == count  # Three of them are free of charge.
            assert sum(len(p.faces) for ps in pieces for p in ps) == sum(len(p.faces) for p in whole)
            # Placed around their own centre they fill the same ground.
            corners = []
            for c, ps in zip(own, pieces):
                xyz = np.concatenate([p.xyz for p in ps])
                assert np.abs(xyz[:, (0, 2)]).max() < 1.05*max(c.size)/2
                corners.append(len(xyz))
            assert all(corners)
        else:
            pieces = src.pieces(own[0], own[0].sharpest)
            assert {p.level for p in pieces} == {20}
            assert max(mesh(city).values()) == 1


def test_quarter_without_finer_nodes_reports_it_without_a_download(city):  # noqa: F811
    src = source()
    src.split = True
    deep = Cell.of(below(below(below(CELL.ident)[0])[0])[0])  # The test city ends at level 20.
    with closing(src.get):
        src.pieces(CELL, 18)
        before = dict(mesh(city))
        with pytest.raises(r.NoFiner):
            src.plan(deep, deep.sharpest)
        assert mesh(city) == before


# Heights


def test_quarters_keep_the_heights_of_the_displayed_area():
    rng = np.random.default_rng(3)
    heights = tuple((100+rng.normal(0, 3, 225)).tolist())
    terrain = scenery.Terrain(heights)
    field = encode(rng.uniform(-3, 9, (15, 15)))
    east, south = CELL.size
    for key in (*below(CELL.ident), *below(below(CELL.ident)[3])):
        cell = Cell.of(key)
        left, top, side = cell.place
        inside = rng.uniform(-.5, .5, (300, 2))
        own = np.zeros((300, 3))
        own[:, (0, 2)] = inside*cell.size
        full = np.zeros((300, 3))
        full[:, (0, 2)] = ((inside+.5)*side+(left, top)-.5)*(east, south)
        part = replace(terrain, place=cell.place)
        np.testing.assert_allclose(part.sample(own[:, (0, 2)], cell)[0],
                                   terrain.sample(full[:, (0, 2)], CELL)[0], atol=1e-6)
        profile = Profile(prior=field)
        a = scenery._alignment(cell, (), part, own, None, None, profile)[0]
        b = scenery._alignment(CELL, (), terrain, full, None, None, profile)[0]
        np.testing.assert_allclose(a, b, atol=1e-6)
        assert np.ptp(a) > 0


def test_quarter_waits_for_the_fit_of_the_same_ground():
    history = History()
    quarter = Cell.of(below(CELL.ident)[1])
    job = NS(epoch=4, terrain=NS(heights=(1., 2., 3.)))
    assert history.quarter(job, quarter) is None
    history.settle(job, CELL, b"field")
    assert history.quarter(job, quarter).prior == b"field"
    assert history.quarter(NS(epoch=4, terrain=NS(heights=(1., 2., 4.))), quarter) is None
    assert history.quarter(NS(epoch=5, terrain=job.terrain), quarter) is None


@pytest.mark.parametrize("ending", ["done", "cancelled", "closed"])
def test_quarters_are_built_side_by_side_while_the_next_one_arrives(tmp_path, monkeypatch, ending):
    """One in each lane, as many waiting and one with the receiver. Never more."""
    heights = FLAT.heights
    release, started, received = threading.Event(), [], []
    real = builder.convert

    def slow(cell, *args, **kwargs):
        started.append(cell.ident)
        assert release.wait(8)
        return real(cell, *args, **kwargs)

    class Local:
        epoch = 1
        land = staticmethod(lambda: None)
        complete = staticmethod(lambda cell, level: True)

        def pieces(self, cell, level, *args, **kwargs):
            received.append(cell.ident)
            return boxes(cell, level)

    monkeypatch.setattr(builder, "convert", slow)
    session = Session(tmp_path, ())
    try:
        session.options, session.view, session.graphics, session.generation = CUSTOM, VIEW, 512, 1
        session.state = State(0, 1, 1, {}, {}, {})
        session.store.reconcile(session.state)
        session.gate.clock = lambda: 1.
        session.gate.apply(1, 1., {}, 0)
        session.gate.allow(True)
        session.demand.update(VIEW, CUSTOM, 1.)
        home = session.demand.picks[CELL.ident]
        session.builder._airports = lambda epoch: NS(mask=lambda cell: None)
        session.builder.source = Local()
        session.builder.alignment.fits[1, CELL] = heights, encode(np.zeros((15, 15)))
        keys = [k for area in below(CELL.ident) for k in below(area)]
        lanes = builder.FINE_LANES
        assert len(keys) > 2*lanes+1
        picks = [replace(home, key=k, cell=Cell.of(k), level=18, texture=1024) for k in keys]
        session.demand.picks.update({p.key: p for p in picks})
        waiting = list(picks)

        def turn():
            session._collect()
            if not session.job and waiting:
                pick = waiting.pop(0)
                session.job = Job(1, pick, pick.cell.base, 1024, replace(FLAT, place=pick.cell.place), whole=True)
                session.builder.jobs.put_nowait(session.job)

        until = time.monotonic()+4
        while len(received) < 2*lanes+1 and time.monotonic() < until:
            turn()
            time.sleep(.005)
        for _ in range(20):
            turn()
            time.sleep(.005)
        assert received == keys[:2*lanes+1] and sorted(started) == sorted(keys[:lanes])
        assert session.job.pick.key == keys[2*lanes] and set(session.sides) == set(keys[:2*lanes])
        if ending == "closed":
            return
        if ending == "cancelled":
            session._cancel()
            waiting.clear()
            assert all(job.cancel.is_set() for job in session.sides.values())
        release.set()
        until = time.monotonic()+8
        while (session.job or session.sides or waiting) and time.monotonic() < until:
            turn()
            time.sleep(.005)
        assert not session.job and not session.sides and not session.errors and not session.store.reserved
        assert set(session.demand.ready) & set(keys) == (set() if ending == "cancelled" else set(keys))
        assert not session.builder.at_work
    finally:
        begin = time.monotonic()
        if ending == "closed":
            threading.Timer(.05, release.set).start()
        release.set() if ending != "closed" else None
        session.close()
        assert time.monotonic()-begin < 1.5
        assert not any(lane.is_alive() for lane in session.builder.lanes)


# Settings


def test_automatic_graphics_budget_replaces_the_small_fixed_one():
    assert Options().graphics_budget_mb == 0 and Options().graphics_mb == AUTO_GRAPHICS_MB
    old = Options.read(dict(enabled=True, quality="custom", vram_budget_mb=512, max_level=22))
    assert old.graphics_mb == AUTO_GRAPHICS_MB and old.max_level == 22
    assert Options.read(dict(quality="custom", graphics_budget_mb=700)).effective().graphics_mb == 700
    assert Options.read(dict(quality="custom", graphics_budget_mb=5)).effective().graphics_mb == 128


# Plugin


@needs_plugin
def test_scheduler_receives_placement_from_the_plugin_before_opening_a_child(tmp_path, demand):
    first = demand.quarters(1.)
    sharp = first[-1].key
    whole = demand.ready[CELL.ident]
    for pick in first:
        put(demand, pick.key, sharp=pick.key == sharp)
    refresh(demand, 2.)
    parts = [demand.ready[p.key] for p in first]
    assert shown(demand, {whole.key}) == set(below(whole.key))

    with Host(tmp_path) as h:
        h.camera(CELL.lat, CELL.lon)
        p = Peer(h)
        try:
            def state():
                return wire.State.read(h.base/"state.bin", p.token)

            p.until(lambda: p.last and p.last.moving)
            p.publish([whole])
            p.until(lambda: h.stats["pending"])
            h.finish()
            p.until(lambda: h.stats["shown"] == 1)
            p.publish(parts)
            for _ in parts:
                p.until(lambda: h.stats["pending"])
                h.finish()
                p.tick()
            p.until(lambda: sharp in state().waiting)
            assert h.stats["shown"] == 1
            assert not demand.quarters(2., 100, display=state())
            p.until(lambda: state().displayed(sharp, parts[-1].asset))
            assert h.stats["shown"] == 4 and not h.stats["errors"]
            assert set(below(sharp)) <= {p.key for p in demand.quarters(3., 100, display=state())}
        finally:
            p.sock.close()


@needs_plugin
def test_plugin_exchanges_quarters_without_a_gap_or_an_overlap(tmp_path):
    cell = Cell.at(40.7484, -73.9857)
    whole = replace(row(cell.ident), level=18)
    own = [row(k) for k in below(cell.ident)]
    deeper = [row(k, sharp=True) for k in below(own[1].key)]
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)

            def load(n):
                for _ in range(n):
                    p.until(lambda: h.stats["pending"])
                    h.finish()
                    p.tick()

            p.publish([whole])
            load(1)
            p.until(lambda: h.stats["shown"] == 1)
            shown = []
            tick = p.tick
            p.tick = lambda: (tick(), shown.append(h.stats["shown"]))
            p.publish([whole, *own[:3]])
            load(3)
            p.wait(.2)
            assert set(shown) == {1} and h.stats["instances"] == 4  # Loaded, not visible yet.
            p.publish(own)
            load(1)
            p.until(lambda: h.stats["shown"] == 4)
            assert set(shown) == {1, 4}

            # One of them makes way for its own four, the others stay.
            shown.clear()
            rest = [own[0], *own[2:]]
            p.publish([*own, *deeper[:3]])
            load(3)
            p.wait(.2)
            assert set(shown) == {4}
            p.publish([*rest, *deeper])
            load(1)
            p.until(lambda: h.stats["shown"] == 7)
            assert set(shown) == {4, 7} and not h.stats["objects"]

            # Zoom out across two levels at once.
            shown.clear()
            p.publish([whole])
            p.until(lambda: h.stats["pending"])
            p.wait(.2)
            assert set(shown) == {7}
            load(1)
            p.until(lambda: h.stats["shown"] == 1)
            p.wait(.2)
            assert set(shown) == {7, 1} and not h.stats["objects"]
            assert wire.State.read(h.base/"state.bin", p.token).active == {whole.key: whole.asset}
        finally:
            p.sock.close()


def test_the_last_model_slot_does_not_close_near_or_visible_areas(monkeypatch):
    from autoortho.photogrammetry import demand
    d, rear, _ = _moving_city()
    d.view = replace(d.view, fov=8.)
    monkeypatch.setattr(demand, "MOST_MODELS", len(d.ready))
    # The zone counts ground behind a moving aircraft at several times
    # its distance. Keep the true range for the decision about retention.
    for key in rear:
        d.picks[key] = replace(d.picks[key], distance=d._near(key))
    _replan(d)
    assert set(rear) <= d.split.children.keys()
    for key in rear:
        d.picks[key] = replace(d.picks[key], distance=4000., seen=key == rear[-1])
    _replan(d)
    assert rear[-1] in d.split.children and rear[-2] not in d.split.children


def test_old_city_gives_back_distant_unseen_files_before_near_or_visible_ones():
    from autoortho.photogrammetry.planner import Pick
    d, rear, _ = _moving_city()
    # Two remote areas, one in view. More than enough room on the card.
    far = [Cell(CELL.row+n, CELL.col) for n in (-9, 11)]
    d.graphics = 16384
    d.view = replace(d.view, heading=0.)
    for c in far:
        d.picks[c.ident] = Pick(c, c.ident, 18, 2048, d._near(c.ident), 0., 100.,
                                seen=c.lat > CELL.lat, zone=d.zone.around(c))
        for key in below(c.ident):
            d.ready[key] = row(key, True)
            d.validated.add(key)
    records = {r.asset: NS(row=r, valid=True, size=16*MiB) for r in d.ready.values()}
    active = {k: r.asset for k, r in d.ready.items()}
    d.workspace(d.ready, records, 810*MiB, 1000*MiB)
    _replan(d)
    k = far[0].ident
    assert set(d.releasing) == {k}
    assert k not in d.split.children and far[1].ident in d.split.children
    assert set(rear) <= d.split.children.keys()
    choice, level = d.rank(1., d.graphics, 80., active=active)[0]
    assert choice.key == k and level == 16
    before = d.rows(d.graphics, active, records)
    assert set(below(k)) <= before.keys()
    # Nothing goes away before the replacement is ready.
    d.ready[k] = row(k)
    d.validated.add(k)
    records[d.ready[k].asset] = NS(row=d.ready[k], valid=True, size=MiB)
    after = d.rows(d.graphics, active, records)
    assert k in after and not set(below(k)).intersection(after)
    assert set(active)-set(below(k)) <= after.keys()


def test_last_two_places_cannot_take_half_a_family(monkeypatch):
    from autoortho.photogrammetry import demand
    d, rear, _ = _moving_city()
    active = {k: r.asset for k, r in d.ready.items()}
    records = {r.asset: NS(row=r, valid=True) for r in d.ready.values()}
    monkeypatch.setattr(demand, "MOST_MODELS", len(active)-2)
    # Two joins opened at once. An old parent file is not available.
    chosen = d.rows(d.graphics, active, records)
    assert all(len(set(below(k)).intersection(chosen)) in (0, 4) for k in rear)
    assert len(chosen) == len(active)-4


def _city_plan(d, monkeypatch):
    from autoortho.photogrammetry import demand
    d.planner.picks = tuple(d.picks.values())
    monkeypatch.setattr(d.planner, "update", lambda *args: True)
    monkeypatch.setattr(demand, "merge", lambda view, picks, *args: (picks, {}))
    monkeypatch.setattr(demand, "horizon", lambda *args: ())
    d.update(d.view, d.options, 1.)


def test_folder_pays_for_the_whole_family_before_asking_for_its_base(monkeypatch):
    d, rear, front = _moving_city()
    # Leave room for two 32 MiB families after land, joins and handoffs.
    d.graphics = 4096
    records = {r.asset: NS(row=r, valid=True, size=6*MiB) for r in d.ready.values()}
    d.workspace(d.ready, records, 746*MiB, 1000*MiB)
    _city_plan(d, monkeypatch)
    assert len(set(front) & d.split.children.keys()) <= 2
    assert set(rear) <= d.split.children.keys()
    assert sum(d.targets.get(k, 0) >= 19 for k in front) == 2


def test_a_passed_area_cannot_reopen_on_a_pan_alone(monkeypatch):
    from autoortho.photogrammetry.planner import Pick
    d, _, _ = _moving_city()
    c = Cell(CELL.row-12, CELL.col)
    d.ready[c.ident] = replace(row(c.ident), level=18)
    d.validated.add(c.ident)
    records = {r.asset: NS(row=r, valid=True, size=12*MiB) for r in d.ready.values()}
    d.workspace(d.ready, records, 810*MiB, 1000*MiB)
    assert c.ident in d.releasing
    d.ready[c.ident] = row(c.ident)
    d.workspace(d.ready, records, 720*MiB, 1000*MiB)
    p = Pick(c, c.ident, 18, 2048, 4000., 100., 100., seen=True)

    def wanted(pick):
        d.picks = {pick.key: pick}
        _city_plan(d, monkeypatch)
        return d.picks[pick.key].level

    assert wanted(p) == 16
    assert wanted(replace(p, distance=2500.)) == 18
    d.workspace(d.ready, records, 420*MiB, 1000*MiB)
    assert wanted(p) == 18


def test_reserve_only_one_deeper_group_and_finish_it_before_starting_more(monkeypatch):
    d, _, front = _moving_city(4096)
    home = front[0]
    p = d.picks[home]
    d.options = replace(d.options, max_level=22)
    d.ready = {k: row(k, True) for k in below(home)}
    d.validated = set(d.ready)

    def plan(used):
        d.picks = {home: p}
        records = {r.asset: NS(row=r, valid=True, size=8*MiB) for r in d.ready.values()}
        d.workspace(d.ready, records, used*MiB, 2000*MiB)
        _city_plan(d, monkeypatch)
        return set(below(home)) & d.split.children.keys()

    group, = plan(1562)
    child = below(group)[0]
    d.ready[child] = row(child, True)
    d.validated.add(child)
    assert plan(1570) == {group}
    assert set(below(group)) <= d.split.parts.keys()
    assert plan(1404) == set(below(home))


def test_requested_replacement_does_not_immediately_fund_new_work(monkeypatch):
    d, _, front = _moving_city(4096)
    c = Cell(CELL.row-16, CELL.col)
    for k in below(c.ident):
        d.ready[k] = row(k, True)
        d.validated.add(k)
    records = {r.asset: NS(row=r, valid=True, size=8*MiB) for r in d.ready.values()}
    d.workspace(d.ready, records, 792*MiB, 1000*MiB)
    _city_plan(d, monkeypatch)
    assert d.releasing == {c.ident: 16}
    assert not set(front) & d.split.children.keys()


def test_cover_the_approach_before_opening_the_nearest_family(monkeypatch):
    d, _, front = _moving_city(4096)
    first, ahead = front[:2]
    d.picks = {first: d.picks[first], ahead: replace(d.picks[ahead], distance=4600., seen=True)}
    d.ready[ahead] = row(ahead)
    records = {r.asset: NS(row=r, valid=True, size=8*MiB) for r in d.ready.values()}
    # We have 28 MiB. A family would consume 24 of that and strand
    # the visible approach at L16. Buy the L18 there first.
    d.workspace(d.ready, records, 772*MiB, 1000*MiB)
    _city_plan(d, monkeypatch)
    assert d.picks[ahead].level == 18
    assert first not in d.split.children
