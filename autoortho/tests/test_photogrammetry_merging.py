"""One larger model for each group of distant cells, exchanged without a gap."""
from contextlib import closing
from dataclasses import replace
from itertools import count
import os
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho.photogrammetry import protocol as wire
from autoortho.photogrammetry.airports import Airports
from autoortho.photogrammetry.demand import Demand
from autoortho.photogrammetry.geo import STEP, TOP_LEVEL, Cell, above, wrap
from autoortho.photogrammetry.options import MiB
from autoortho.photogrammetry.planner import HORIZON, MERGE_M, merge
from autoortho.tests.test_photogrammetry_planner import O, V
from autoortho.tests.test_photogrammetry_plugin import Peer
from autoortho.tests.test_photogrammetry_refinement import CELL
from autoortho.tests.test_photogrammetry_waves import city, mesh, source, tls  # noqa: F401
from tools.photogrammetry.host import Host
from tools.photogrammetry.simulator.loader import parts

needs_plugin = pytest.mark.skipif(not os.getenv("AO_TEST_PHOTO_PLUGIN"),
                                  reason="Needs the plugin built against the SDK stub")
HIGH = replace(V, agl=350., pitch=-12., width=1920, height=1080)


@pytest.fixture
def demand():
    d = Demand(False)
    d.update(HIGH, O, 0.)
    return d


def inside(cell):
    """The next finer cells of a merged area."""
    return [Cell(2*cell.row+a, 2*cell.col+b, cell.level+1) for a in (0, 1) for b in (0, 1)]


def model(cell, asset):
    return wire.Row(cell.ident, asset.to_bytes(16, "little"), cell.lat, cell.lon, 5., cell.level,
                    MiB//4, MiB//2, 40)


def catalog(d, rows, active=()):
    """What the plugin is asked to show from these finished models."""
    d.ready = {r.key: r for r in rows}
    d.validated = set(d.ready)
    records = {r.asset: NS(valid=True, row=r) for r in rows}
    d.ready = d.rows(1024, {r.key: r.asset for r in active}, records)
    return set(d.ready)


# Geometry and keys


@pytest.mark.parametrize("lat,lon", [(19.43, -99.09), (-33.9, 151.2), (0., 0.), (-.001, -.001),
                                     (59.9, 10.7), (70.1, 179.999), (-74., -180.)])
def test_merged_area_covers_exactly_its_parts(lat, lon):
    cell = Cell.at(lat, lon)
    for level in range(TOP_LEVEL, 16):
        area = cell.parent(level)
        assert cell.path().startswith(area.path()) and len(area.path()) == level
        assert Cell.of(area.ident) == area and Cell.of(cell.ident) == cell
        assert above(cell.ident)[15-level] == area.ident and int(area.key, 16) == area.ident
        assert area.span == 1 << 16-level and area.height == STEP*area.span
        members = inside(area)
        assert sum(c.height*c.width for c in members) == pytest.approx(area.height*area.width)
        assert np.mean([c.lat for c in members]) == pytest.approx(area.lat)
        assert max(c.lat+c.height/2 for c in members) == pytest.approx(area.lat+area.height/2)
        assert max(wrap(c.lon-area.lon)+c.width/2 for c in members) == pytest.approx(area.width/2)
        assert {c.key for c in members} <= set(parts(area.key))
    assert above(cell.parent(TOP_LEVEL).ident) == []


def test_catalog_row_accepts_only_a_level_that_matches_its_key():
    area = CELL.parent(15)
    good = model(area, 1)
    assert good.pack()
    for bad in (replace(good, level=16), replace(good, level=14), replace(good, key=CELL.ident),
                replace(good, key=3 << 32 | 5), replace(model(CELL, 1), level=15)):
        with pytest.raises(ValueError):
            bad.pack()


def test_airport_mask_reaches_across_a_merged_area(tmp_path):
    area = Cell.at(CELL.lat, CELL.lon).parent(14)
    corner = Cell(4*area.row, 4*area.col+3)  # Its south-east cell.
    x, z = 90., 60.
    ring = [corner.offset(*p) for p in ((-x, -z), (x, -z), (x, z), (-x, z))]
    text = "1 0 0 0 TEST Corner\n130 Limit\n" + "".join(
        f"{113 if i == 3 else 111} {a} {b}\n" for i, (a, b) in enumerate(ring))
    path = tmp_path/"apt.dat"
    path.write_bytes(("I\n1200 Airport\n"+text+"99\n").encode())
    db = Airports([path], tmp_path/"index")
    own = db.mask(corner)
    assert own is not None and own.area > 4*x*z*.9
    for level in (15, 14):
        around = corner.parent(level)
        mask = db.mask(around)
        assert mask is not None and mask.area == pytest.approx(own.area, rel=.01)
        east, south = around.size
        n = around.span
        assert mask.centroid.x == pytest.approx(east/2-east/n/2, abs=3)
        assert mask.centroid.y == pytest.approx(south/2-south/n/2, abs=3)
        assert db.mask(Cell(around.row+3, around.col-3, level)) is None


# Selection


def test_only_distant_groups_are_merged_and_no_ground_is_lost(demand):
    ordinary = demand.planner.picks
    picks, members = merge(HIGH, ordinary)
    assert members and len(picks) < .7*len(ordinary)
    covered = []
    for p in picks:
        own = members.get(p.key, (p,))
        covered += [q.key for q in own]
        if p.key not in members:
            continue
        assert 14 <= p.level == p.cell.level < 16 and p.texture == 512 and len(own) > 1
        assert p.distance >= MERGE_M*(2 if p.level == 14 else 1)
        assert p.share == pytest.approx(sum(q.share for q in own))
        # As much traffic as one cell, for that many times the ground.
        assert p.score == pytest.approx(min(q.score for q in own)/(1 << 16-p.level))
        assert all(q.cell.parent(p.level) == p.cell and q.level == 16 for q in own)
    assert sorted(covered) == sorted(q.key for q in ordinary)
    assert [p.score for p in picks] == sorted(p.score for p in picks)
    # Whole areas continue the land beyond the far distance, and stand in
    # where no part of the block has a model of its own.
    own = {q.cell.parent(14).ident for q in ordinary}
    beyond = {k: p for k, p in demand.picks.items() if p.distance > O.far_m or p.level == 14 and k not in own}
    assert demand.parts == members and set(demand.picks) - set(beyond) == {p.key for p in picks}
    assert beyond and all(p.level == 14 and p.distance <= HORIZON*O.far_m*1.1 for p in beyond.values())


def test_saved_or_shown_cells_are_not_downloaded_again_as_an_area(demand):
    ordinary = demand.planner.picks
    picks, members = merge(HIGH, ordinary)
    area = next(p for p in picks if p.level == 15)
    own = members[area.key]
    first, rest = own[0], own[1:]
    assert area.key not in merge(HIGH, ordinary, ready={first.key: 1})[1]
    saved = {(p.key, 16) for p in rest}
    assert area.key not in merge(HIGH, ordinary, local=saved)[1]
    assert area.key not in merge(HIGH, ordinary, parked=lambda key, level: key == area.key)[1]
    # Once shown it stays, unless all its parts are there as well.
    assert area.key in merge(HIGH, ordinary, ready={area.key: 1, first.key: 1}, local=saved)[1]
    assert area.key not in merge(HIGH, ordinary, ready={k: 1 for k in (area.key, *(p.key for p in own))})[1]


def test_a_shown_area_survives_small_movements_across_its_limit(demand):
    picks, members = merge(HIGH, demand.planner.picks)
    area = min((p for p in picks if p.level == 15), key=lambda p: p.distance)
    own = members[area.key]
    metres = 111195.

    def at(distance):
        """The same group seen from straight south at this distance."""
        lat = area.cell.lat-area.cell.height/2-distance/metres
        v = replace(HIGH, lat=lat, lon=area.cell.lon, aircraft_lat=lat, aircraft_lon=area.cell.lon)
        near = tuple(replace(p, distance=max(distance, 3100.)) for p in own)
        return [area.key in merge(v, near, ready=ready)[1] for ready in ({}, {area.key: 1})]

    limit = max(MERGE_M, max(area.cell.size)*1920/(2*np.tan(np.radians(HIGH.fov/2)))/512)
    assert at(1.02*limit) == [True, True]
    assert at(.93*limit) == [False, True]
    assert at(.8*limit) == [False, False]


def test_no_merging_near_the_poles(demand):
    picks = demand.planner.picks
    assert merge(replace(HIGH, lat=76.), picks) == (picks, {})


# What the plugin is asked to show


def test_group_leaves_only_when_its_replacement_is_complete(demand):
    area = next(p for p in demand.picks.values() if p.level == 15)
    own = demand.parts[area.key]
    whole = model(area.cell, 900)
    finer = [model(p.cell, 100+i) for i, p in enumerate(own)]
    # The view wants the area. Its shown parts leave with its arrival.
    assert catalog(demand, finer, finer) == {r.key for r in finer}
    assert catalog(demand, [whole, *finer], finer) == {whole.key}

    # The camera came closer. The parts arrive one by one, listed next to
    # the area, and the area leaves the list with the last of them.
    del demand.picks[area.key]
    demand.picks.update({p.key: p for p in own})
    demand.wanted = {area.key: list(own)}
    for n in range(len(finer)):
        assert catalog(demand, [whole, *finer[:n]], [whole]) == {whole.key, *(r.key for r in finer[:n])}
    assert catalog(demand, [whole, *finer], [whole]) == {r.key for r in finer}

    # A part without a mesh does not hold the others back.
    demand.empty.add(own[0].key)
    assert catalog(demand, [whole, *finer[1:]], [whole]) == {r.key for r in finer[1:]}


def test_covered_ground_is_no_hole_and_goes_later(demand):
    area = next(p for p in demand.picks.values() if p.level == 15 and p.share)
    own = demand.parts[area.key]
    before = demand.missing(1.)
    clock = count(1., .2)
    place = lambda: demand.upcoming(next(clock), 1000).index(area)
    hole = place()
    assert not demand.shown_otherwise(area)
    for p in own:
        demand.ready[p.key] = model(p.cell, 5)
    assert demand.shown_otherwise(area) and demand.missing(1.2) < before
    assert place() > hole and demand.worth(area, 15) >= .25*area.score
    demand.ready.clear()
    assert place() == hole


def test_failed_area_returns_to_its_ordinary_cells_at_once(demand):
    area = next(p for p in demand.picks.values() if p.level == 15)
    own = {p.key for p in demand.parts[area.key]}
    assert not demand.update(HIGH, O, 1.)
    demand.failure(area.key, 15, "ValueError", 1.)
    assert demand.update(HIGH, O, 1.1)  # Without any camera movement.
    assert area.key not in demand.picks and own <= {k for p in demand.picks.values()
                                                    for k in (p.key, *(q.key for q in demand.parts.get(p.key, ())))}
    assert not demand.update(HIGH, O, 1.2)
    # A postponed transfer is no failure of the area.
    other = next(p for p in demand.picks.values() if p.level == 15)
    demand.failure(other.key, 15, "Deferred", 1.3)
    assert not demand.update(HIGH, O, 1.4) and other.key in demand.picks


def test_area_of_bare_slopes_is_not_downloaded_again_in_parts(demand):
    area = next(p for p in demand.picks.values() if p.cell.level == 15)
    parts = {p.key for p in demand.parts[area.key]}
    demand.failure(area.key, 15, "Nothing", 1.)
    assert not demand.regroup
    demand.regroup = True
    demand.update(HIGH, O, 1.2)
    assert area.key in demand.picks and not parts & demand.picks.keys()
    assert not any(p.key == area.key for p, _ in demand.rank(1.3, 3000, 0))
    demand.invalidate()
    assert not demand.bare


# Source


@pytest.mark.parametrize("level", [15, 14])
def test_one_download_covers_the_whole_area(city, level):  # noqa: F811
    area = CELL.parent(level)
    src = source()
    with closing(src.get):
        pieces = src.pieces(area, level)
        assert pieces and set(mesh(city)) == {area.path()}
        xyz = np.concatenate([p.xyz for p in pieces])
        east, south = area.size
        assert np.abs(xyz[:, 0]).max() < .52*east and np.abs(xyz[:, 2]).max() < .52*south
        assert np.ptp(xyz[:, 0]) > .6*east and np.ptp(xyz[:, 2]) > .6*south


# Plugin


def step(p, h, result=1):
    p.until(lambda: h.stats["pending"])
    h.finish(result)
    p.tick()


@needs_plugin
def test_plugin_exchanges_a_group_in_one_frame_in_both_directions(tmp_path):
    area = Cell.at(40.7484, -73.9857).parent(15)
    whole, finer = model(area, 1), [model(c, 10+i) for i, c in enumerate(inside(area))]
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            p.publish(finer)
            for n in range(4):
                step(p, h)
            assert h.stats["shown"] == 4
            shown = []
            tick = p.tick
            p.tick = lambda: (tick(), shown.append(h.stats["shown"]))
            p.publish([whole])
            p.until(lambda: h.stats["pending"])
            p.wait(.2)
            assert set(shown) == {4}  # Still there although no longer listed.
            h.finish()
            p.until(lambda: h.stats["shown"] == 1)
            assert set(shown) == {4, 1} and not h.stats["objects"]

            shown.clear()
            p.publish([whole, *finer[:3]])
            for _ in range(3):
                step(p, h)
            p.until(lambda: p.last.active == 4 and not p.last.pending)
            assert set(shown) == {1} and h.stats["instances"] == 4
            p.publish(finer)
            p.until(lambda: h.stats["pending"])
            p.wait(.2)
            assert set(shown) == {1}
            h.finish()
            p.until(lambda: h.stats["shown"] == 4)
            p.wait(.2)
            assert set(shown) == {1, 4} and h.stats["objects"] == 0
            assert wire.State.read(h.base/"state.bin", p.token).active == {r.key: r.asset for r in finer}
        finally:
            p.sock.close()


@needs_plugin
def test_plugin_releases_unseen_models(tmp_path):
    area = Cell.at(40.7484, -73.9857).parent(14)
    whole, finer = model(area, 1), [model(c, 10+i) for i, c in enumerate(inside(area))]
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            p.publish([whole])
            step(p, h)
            p.publish([whole, *finer[:2]])
            step(p, h)
            step(p, h)
            assert h.stats["shown"] == 1 and h.stats["instances"] == 3
            # A failed part changes nothing on screen.
            p.publish([whole, *finer[:3]])
            step(p, h, 0)
            p.until(lambda: p.last.failures == 1)
            assert h.stats["shown"] == 1 and h.stats["instances"] == 3
            # The view turned back. The parts go without ever being shown.
            p.publish([whole])
            p.until(lambda: h.stats["instances"] == 1)
            assert h.stats["shown"] == 1 and h.stats["drops"] == 2 and p.last.active <= 3
            p.publish([whole, *finer[:2]])
            step(p, h)
            step(p, h)
            assert h.stats["shown"] == 1 and h.stats["instances"] == 3
            p.publish([], wire.CLEAR)
            p.until(lambda: not h.stats["instances"])
            assert h.stats["objects"] == 0
            p.until(lambda: p.last.active == 0)
            p.publish([whole, *finer[:1]])
            step(p, h)
            step(p, h)
            assert h.stats["shown"] == 1 and h.stats["instances"] == 2
            h.plugin.XPluginDisable()
            assert h.stats["objects"] == h.stats["instances"] == 0
            assert h.plugin.XPluginEnable()
        finally:
            p.sock.close()


@needs_plugin
def test_plugin_samples_the_ground_of_the_largest_area(tmp_path):
    area = Cell.at(40.7484, -73.9857).parent(TOP_LEVEL)
    with Host(tmp_path) as h:
        p = Peer(h)
        try:
            p.until(lambda: p.last and p.last.moving)
            p.sock.sendto(wire.probes(p.token, p.last.epoch, [
                (1, area.lat, area.lon, area.height/2, area.width/2)]), p.target)
            p.until(lambda: p.height)
            assert p.height[4:] == (b"\1"*225, *([15.]*225))
        finally:
            p.sock.close()
