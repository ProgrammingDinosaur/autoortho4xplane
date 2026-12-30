"""Complete exchanges at the edge of the ordinary 3D draw distance."""
from dataclasses import replace

import pytest

from autoortho.photogrammetry import demand
from autoortho.photogrammetry.geo import Cell, DEG, above, below
from autoortho.tests.test_photogrammetry_zone import CITY, HERE, model, plan, records


AREA = Cell.of(0x213700e5a)
KEY = AREA.ident
CELLS = tuple(Cell(4*AREA.row+i, 4*AREA.col+j) for i in range(4) for j in range(4))
KEYS = {c.ident for c in CELLS}
LOCAL = {(key, 16) for key in KEYS}


def camera(gap, heading=180.):
    lat = AREA.lat+AREA.height/2+gap/DEG
    return replace(HERE, lat=lat, aircraft_lat=lat, lon=AREA.lon, aircraft_lon=AREA.lon, heading=heading)


def edge(gap, present=(), heading=180.):
    ready = {c.ident: model(c) for c in present}
    return plan(camera(gap, heading), reach=1., ready=ready, validated=set(ready), local=LOCAL)


def parts(d):
    return {k for k in d.picks if KEY in above(k)}


@pytest.mark.parametrize("present", [(), (AREA,)])
def test_edge_does_not_open_on_approach_or_a_turn(present):
    for gap, heading in ((12300, 180.), (11800, 180.), (10500, 0.), (10500, 180.)):
        d = edge(gap, present, heading)
        assert KEY in d.picks and not parts(d)
    d = edge(9300, present)
    assert KEY not in d.picks and parts(d) == KEYS


def test_edge_finishes_existing_parts_and_leaves_together():
    d = edge(11800, CELLS[-2:])
    assert parts(d) == KEYS and KEY not in d.picks
    d = edge(11800, CELLS)
    assert parts(d) == KEYS and KEY not in d.picks
    d = edge(14900, CELLS)
    assert KEY in d.picks and not parts(d)
    assert d._replaced(KEYS | {KEY}) == KEYS


def test_one_pick_cannot_replace_a_whole_block():
    d = edge(9300, (AREA,))
    one = d.picks[CELLS[-1].ident]
    d.wanted = {KEY: [one]}
    d.picks = {one.key: one}
    d.ready[one.key] = model(one.cell)
    d.validated.add(one.key)
    assert KEY not in d._replaced({KEY, one.key})
    assert not d.filled(KEY)


def test_never_drop_known_land_on_a_timer_or_a_retry(monkeypatch):
    now = [100.]
    monkeypatch.setattr(demand.time, "monotonic", lambda: now[0])
    d = edge(9300, (AREA,))
    missing = CELLS[0].ident
    rows = {KEY} | (KEYS-{missing})
    assert KEY not in d._replaced(rows)
    now[0] += 100
    assert KEY not in d._replaced(rows)
    d.failure(missing, 16, "terrain")
    assert KEY not in d._replaced(rows)
    assert KEY in d._replaced(rows | {missing})


def test_empty_cut_can_still_gain_a_close_model():
    d = edge(1000, (AREA,))
    missing = CELLS[-1].ident
    rows = {KEY} | (KEYS-{missing})
    assert d.picks[missing].level == 18
    d.failure(missing, 16, "Nothing")
    assert KEY not in d._replaced(rows)
    d.empty.add(missing)
    assert KEY in d._replaced(rows)


def test_water_and_empty_quarters_do_not_hold_land():
    d = edge(9300, (AREA,))
    missing = CELLS[0].ident
    rows = {KEY} | (KEYS-{missing})
    d.empty.add(missing)
    assert KEY in d._replaced(rows)
    d.empty.clear()
    a, b, c, e = below(missing)
    d.void.update((b, e))
    assert KEY not in d._replaced(rows | {a})
    assert KEY in d._replaced(rows | {a, c})


def test_admission_cannot_cut_the_last_part_from_an_exchange():
    d = edge(9300, (AREA,))
    rows = [model(c) for c in (AREA, *CELLS)]
    d.ready = {r.key: r for r in rows}
    d.validated = set(d.ready)
    active = {KEY: rows[0].asset}
    chosen = d.rows(12, active, records(rows))
    assert KEY in chosen and sum(r.weight for r in chosen.values()) <= 12 << 20
    assert set(d.rows(1024, active, records(rows))) == KEYS


def test_last_mexico_turn_with_one_local_pick():
    v = replace(HERE, lat=19.436177, lon=-99.174192, aircraft_lat=19.436175, aircraft_lon=-99.174194,
                agl=402., speed=65., track=258., heading=176.79)
    d = plan(v, replace(CITY, graphics_budget_mb=12800), reach=1.,
             ready={KEY: model(AREA)}, validated={KEY}, local=LOCAL)
    assert KEY in d.picks and not parts(d)


def test_retry_and_no_room_are_not_evidence_of_empty_land():
    d = edge(1000, (AREA,))
    missing = CELLS[-1].ident
    rows = {KEY} | (KEYS-{missing})
    d.no_room.add((missing, 16))
    assert KEY not in d._replaced(rows)
    d.no_room.clear()
    d.failure(missing, 16, "Retry")
    d.failure(missing, 16, "Retry")
    assert KEY not in d._replaced(rows)


def test_empty_coarse_cell_does_not_hold_forever():
    d = edge(9300, (AREA,))
    missing = CELLS[0].ident
    rows = {KEY} | (KEYS-{missing})
    d.failure(missing, 16, "Nothing")
    assert KEY in d._replaced(rows)


def test_mixed_replacement_needs_all_of_the_unmerged_quadrant():
    d = edge(9300, (AREA,))
    other = {c.parent(15).ident for c in CELLS[2:] if c.parent(15) != CELLS[0].parent(15)}
    small = {c.ident for c in CELLS if c.parent(15) == CELLS[0].parent(15)}
    rows = {KEY} | other | small
    assert KEY not in d._replaced(rows - {CELLS[0].ident})
    assert KEY in d._replaced(rows)


@pytest.mark.parametrize("reason", ["Missing", "Protected"])
def test_an_unobtainable_part_is_not_a_permanent_hold(reason):
    d = edge(9300, (AREA,))
    missing = CELLS[0].ident
    rows = {KEY} | (KEYS-{missing})
    d.failure(missing, 16, reason)
    assert KEY in d._replaced(rows)
    d.failure(missing, 16, "terrain")
    assert KEY not in d._replaced(rows)


def test_empty_base_waits_for_the_last_detail_attempt():
    d = edge(1000, (AREA,))
    missing = CELLS[-1].ident
    rows = {KEY} | (KEYS-{missing})
    d.failure(missing, 16, "Nothing")
    for _ in range(3):
        d.failure(missing, 18, "Unavailable")
        assert KEY not in d._replaced(rows)
    d.failure(missing, 18, "Unavailable")
    assert KEY in d._replaced(rows)


def test_rio_join_only_leaves_the_halves_over_water():
    # 117d530a8 expands to these two L16 cells. All of the geometry is
    # in the east half of the first and the west half of the second.
    d = plan(reach=1.)
    for key, wet in ((0x2fab6150, (0, 2)), (0x2fab6151, (1, 3))):
        quarters = below(key)
        d.split.children[key] = quarters
        d.void.update(quarters[i] for i in wet)
        land = [q for q in quarters if q not in d.void]
        assert key not in d._replaced({key, land[0]})
        assert key in d._replaced({key, *land})


def test_limit_on_places_cannot_split_a_handoff(monkeypatch):
    d = edge(9300, (AREA,))
    rows = [model(c) for c in (AREA, *CELLS)]
    d.ready = {r.key: r for r in rows}
    d.validated = set(d.ready)
    monkeypatch.setattr(demand, "MOST_MODELS", 14)
    chosen = d.rows(3072, {KEY: rows[0].asset}, records(rows))
    assert KEY in chosen and len(chosen) <= 14


def test_loading_and_the_first_view_choose_the_same_edge():
    from autoortho.photogrammetry.planner import land

    v = camera(11800)
    first = land((v.lat, v.lon), CITY.far_m, 2000)
    assert AREA in first and not KEYS.intersection(c.ident for c in first)


def test_a_single_child_of_a_level_15_does_not_cover_the_other_three():
    d = edge(9300, (AREA,))
    key = CELLS[0].parent(15).ident
    child = d.picks[CELLS[0].ident]
    d.wanted[key] = [child]
    assert key not in d._replaced({key, child.key})


@pytest.mark.parametrize("lng", [-179.999, 179.999])
def test_horizon_crosses_the_date_line_as_whole_blocks(lng):
    v = replace(HERE, lon=lng, aircraft_lon=lng)
    d = plan(v, reach=1.)
    counts = {}
    for k, p in d.picks.items():
        if p.cell.level <= 16:
            top = p.cell.parent(14).ident
            counts[top] = counts.get(top, 0) + p.cell.span ** 2
    assert counts and set(counts.values()) == {16}


@pytest.mark.parametrize("cells", [50, 70, 113, 200])
@pytest.mark.parametrize("ready", [(), (AREA,), CELLS[:3]])
def test_a_small_budget_takes_whole_blocks_and_covers_the_rest(cells, ready):
    """One cell without a request kept its block, and fifteen loaded files, for ever."""
    models = {c.ident: model(c) for c in ready}
    d = plan(camera(500), replace(CITY, max_cells=cells, graphics_budget_mb=512),
             reach=1., ready=models, validated=set(models))
    land = {}
    for pick in d.picks.values():
        if pick.cell.level <= 16:
            top = pick.cell.parent(14).ident
            land[top] = land.get(top, 0) + pick.cell.span**2
    assert set(land.values()) == {16}
    here = Cell.at(d.view.lat, d.view.lon).parent(14).ident
    assert here in land and here not in d.picks  # The nearest block always gets its detail.


def test_neighbours_that_are_there_never_take_the_place_of_the_aircraft():
    small = replace(CITY, max_cells=50, graphics_budget_mb=512)
    for step in range(12):
        view = replace(camera(500), lat=-22.984398, lon=-43.155297)
        d = plan(view, small, reach=1.)
        models = {k: model(p.cell) for k, p in d.picks.items() if p.cell.level == 16}
        moved = replace(view, lat=view.lat+step*.0004, lon=view.lon+step*.0004)
        d = plan(moved, small, reach=1., ready=models, validated=set(models))
        here = Cell.at(moved.lat, moved.lon)
        assert here.parent(14).ident not in d.picks
        assert any(k == here.ident for k in d.picks), step


def test_an_oversized_last_cell_gets_its_base_and_then_quarters(monkeypatch):
    now = [100.]
    monkeypatch.setattr(demand.time, "monotonic", lambda: now[0])
    last = min(CELLS, key=lambda c: abs(c.lat-AREA.lat)+abs(c.lon-AREA.lon))
    rows = {c.ident: model(c, 18) for c in CELLS if c is not last} | {KEY: model(AREA)}
    d = plan(camera(-AREA.height/2*DEG), reach=1., ready=rows, validated=set(rows))
    monkeypatch.setattr(demand.detail, "SPLITTING", True)
    assert d.splitting
    active = {KEY: rows[KEY].asset}

    def level():
        d.regroup = True
        d.update(d.view, d.options, now[0])
        return [n for p, n in d.rank(now[0], 3072, 16, active=active, records=records(d.ready.values()))
                if p.key == last.ident]

    assert level() == [18]
    d.failure(last.ident, 18, "ValueError")
    for now[0] in (110., 1500., 4000.):
        assert level() == [16]
        assert KEY not in d._replaced(set(rows))
    base = model(last)
    from types import SimpleNamespace as NS
    d.complete(NS(row=base, samples=(), catalog=None, reused=True, pending_detail=(), duration=1.,
                  job=NS(revisit=None, promotion=False)))
    assert last.ident in d.blocked
    assert KEY in d._replaced(set(rows) | {last.ident})


def test_no_base_and_an_oversized_model_do_not_hold_the_block(monkeypatch):
    monkeypatch.setattr(demand.time, "monotonic", lambda: 100.)
    d = edge(9300, (AREA,))
    key = CELLS[0].ident
    d.failure(key, 16, "Nothing")
    d.failure(key, 18, "ValueError")
    d.picks[key] = replace(d.picks[key], level=18)
    assert KEY in d._replaced({KEY} | (KEYS-{key}))
