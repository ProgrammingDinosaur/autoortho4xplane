"""Controlled close-range selection, safe staged delivery and source reuse."""
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace as NS

import numpy as np
import pytest
import shapely

from autoortho.photogrammetry import airports, planner, rocktree as r, scenery, visibility
from autoortho.photogrammetry.builder import CONVERSION_VERSION, Builder, Job, NoRefinement, Outcome
from autoortho.photogrammetry.fixtures import boxes
from autoortho.photogrammetry.protocol import State
from autoortho.photogrammetry.store import Store
from autoortho.tests.test_photogrammetry_depth import Streets
from autoortho.tests.test_photogrammetry_geometry import CELL as AIRPORT, boundary
from autoortho.tests.test_photogrammetry_refinement import CELL, CUSTOM, FLAT, VIEW, assert_atlas


def test_preview_covers_every_quadrant_and_only_fetches_two_fine_nodes():
    data = Streets()
    data.pieces(CELL, 16)
    first = r.Refinement((9, 11), preview=(9, 11))
    initial = data.pieces(CELL, 18, refinement=first)
    assert set(first.branches) == {9, 11}
    assert [p.level for p in initial].count(17) == 4
    assert [p.level for p in initial].count(18) == 2
    assert sum(data.fetched.values()) == 7
    # Every unvisited quadrant retains its 4 parent triangles, each
    # visited quadrant contributes 16 children, with no duplicate overlap.
    assert sum(len(p.faces) for p in initial) == 14*4 + 2*16
    full = r.Refinement((9, 11))
    final = data.expand(CELL, first, full, lambda: None)
    assert len(full.branches) == 16
    assert sum(len(p.faces) for p in final) == 16*16
    assert len(data.fetched) == 21 and max(data.fetched.values()) == 1
    assert data.packet_hits == 5 and data.decoded_hits == 3
    assert data.decoded + data.packet_bytes <= r.GEOMETRY_BUDGET


def test_no_parent_means_visit_all_its_descendants():
    class EmptyParent(Streets):
        def _bulk(self, prefix, epoch):
            tree = super()._bulk(prefix, epoch)
            key = self.path + "0"
            tree[key] = replace(tree[key], flags=8)
            return tree

    data = EmptyParent()
    first = r.Refinement((9,), preview=(9,))
    data.pieces(CELL, 18, refinement=first)
    assert set(first.branches) == {0, 1, 2, 3, 9}
    assert "0" not in data.fetched


@pytest.mark.parametrize("fault", ["expired", "changed", "invalid"])
def test_no_root_refresh_during_optional_fill(fault):
    data = Streets()
    first = r.Refinement((9,), preview=(9,))
    data.pieces(CELL, 18, refinement=first)
    before = data.fetched.copy()
    if fault == "expired":
        data.expires = 0
    elif fault == "changed":
        data.epoch += 1
    else:
        first.preview = ()
    with pytest.raises((r.Unavailable, ValueError)):
        data.expand(CELL, first, r.Refinement((9,)), lambda: None)
    assert data.fetched == before


@pytest.mark.parametrize("fault", [None, "clipped", "denied", "expired", "evicted"])
def test_two_quadrants_one_leaf_budget_and_safe_fallback(tmp_path, fault):
    data = Streets(fault=r.Denied("stop") if fault == "denied" else fault)
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **kw: True))) as builder:
            builder.source = data
            builder._check = lambda *a: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            pick = planner.select(VIEW, CUSTOM)[0]
            job = Job(1, pick, 18, 2048, FLAT, focus=(9, 11), preview=(9, 11),
                      max_level=20, reassess=True)
            ready = Outcome(job)
            builder._build(job, ready)
            old = ready.row.asset
            assert set(ready.applied) == {9, 11} and not ready.deep
            assert store.records[old].partial and store.records[old].version == CONVERSION_VERSION
            assert data.count(18) == 2 and data.count(19) == 8
            store.reconcile(State(0, 1, 1, {pick.key: old}, {}, {}))
            upgrade = replace(job, preview=(), cached=old, previous=ready.applied, expand=True,
                              promotion=ready.catalog, deep_target=(9, 0),
                              deep_plan=((0, 2), (0, 3), (2, 0), (2, 1)))
            if fault == "evicted":
                before = data.fetched.copy()
                data.clear_geometry()
                upgrade.resuming = True
                with pytest.raises(NoRefinement, match="no longer resident"):
                    builder._build(upgrade, Outcome(upgrade))
                assert data.fetched == before and store.verify(old)
                return
            out = Outcome(upgrade)
            if fault in ("expired", "denied"):
                if fault == "expired":
                    data.expires = 0
                with pytest.raises(NoRefinement if fault == "expired" else r.Denied):
                    builder._build(upgrade, out)
                assert len(store.records) == 1
                if fault == "expired":
                    assert data.count(18) == 2
            else:
                builder._build(upgrade, out)
                assert out.deep == (3 if fault else 4)
                assert out.row.texture == ready.row.texture
                assert_atlas(store, out.row, 2796344)
                assert out.row.triangles == 176 + 6*out.deep
                assert {d for _, d, _ in out.deep_applied} == {0, 2}
                assert data.count(20) == 4 and data.count(19) == 8 and data.count(18) == 16
                assert store.verify(out.row.asset) and not store.records[out.row.asset].partial
            assert store.verify(old) and max(data.fetched.values()) == 1


def test_frontmost_perspective_sample_and_winding():
    tri = np.array([[0., 0.], [4., 0.], [0., 4.]])
    screen = np.tile(tri, (3, 1))
    inv = np.repeat([.1, .2, .5], 3)
    inv[3] = .4
    faces = np.array([[0, 1, 2], [3, 4, 5], [6, 8, 7]])
    ids, hits, weights = visibility._front(screen, inv, faces, 5, 5)
    assert (hits == [3, 4, 5]).all()
    np.testing.assert_allclose(weights[ids == 6][0], [2/3, 1/6, 1/6])
    inv[3] = 0.
    _, hits, _ = visibility._front(screen, inv, faces, 5, 5)
    assert (hits == [0, 1, 2]).all()
    assert visibility._front(screen, inv, np.tile(faces, (6000, 1)), 5, 5) is None


def test_detail_does_not_chase_head_jitter_or_cross_scenery_epochs():
    view = replace(VIEW, heading=359)
    assert visibility.same_view(view, replace(view, heading=1))
    for changed in (dict(epoch=2), dict(heading=10), dict(width=2560), dict(pitch=0),
                    dict(fov=60), dict(altitude=200), dict(lat=view.lat+.001)):
        assert not visibility.same_view(view, replace(view, **changed))
    assert visibility.sight(view, replace(CELL, row=0), boxes(CELL, 16), FLAT, 0.) is None


def test_near_silhouette_straddles_quadrants_within_one_budget():
    # Four visible 1/16-cell strips, two on each side of the street.
    hit = np.repeat(np.array([[-7.5, 8., 6.5], [-6.5, 8., 6.5],
                              [-7.5, 8., 5.5], [-6.5, 8., 5.5]]), 10, axis=0)
    valid = np.ones(40, bool)
    digit = np.repeat([0, 2], 20)
    votes = np.ones(40)
    assert set(visibility._leaves(hit, (16, 16), valid, digit, votes, 0)) == {
        (0, 2), (0, 3), (2, 0), (2, 1)}
    votes[20:] = .14
    assert not visibility._leaves(hit, (16, 16), valid, digit, votes, 0)
    assert not visibility._leaves(hit, (16, 16), valid & (digit == 2), digit, votes, 2)


def test_vertical_layers_follow_real_surface_geometry():
    detail = r.Refinement((0,), allow_deep=True)
    low, high = (r.Node(CELL.path()+i, 1, 1, 0, 0) for i in ("00", "04"))
    for index, node in enumerate((low, high)):
        key = node.path+"0"
        tree = {key: r.Node(key, 1, 1, 0, 0), key+"0": r.Node(key+"0", 1, 1, 0, 4)}
        detail.consider(node, tree)
        detail.spans[node] = index, index+1
    detail.resolve_layers([2, 20], sum)
    assert detail.parent == high and detail.start == 1
    assert detail.deeper[0, 0][0].path == high.path+"00"
    assert detail.projected((0,)).parent == high
    assert not detail.alternatives


def test_a_clipped_material_does_not_hide_the_wall_under_the_same_octant():
    p = boxes(CELL, 16)[0]
    flat = replace(p, xyz=p.xyz*[1., 0., 1.])
    kw = dict(added=2, base_count=1, synthetic=True)
    result = scenery.convert(CELL, [flat, p], FLAT, 512, groups=((0, 1), (0, 1)), **kw)
    assert result.triangles > 0 and result.detail_starts[0] == 0
    with pytest.raises(scenery.ClippedReplacement):
        scenery.convert(CELL, [flat, p], FLAT, 512, groups=((0, 1), (0, 2)), **kw)


def test_explicit_airport_and_uncertain_paving_have_separate_margins():
    raw = boundary().encode()
    normal, = airports.parse(raw, AIRPORT.lat, AIRPORT.lon)
    old, = airports.parse(raw, AIRPORT.lat, AIRPORT.lon, margin=35.)
    paving, = airports.parse(raw.replace(b"130 Boundary", b"110 1 0 0"), AIRPORT.lat, AIRPORT.lon)
    assert shapely.covers(old, normal)
    assert shapely.contains_xy(normal, -225, 0)
    assert not shapely.intersects_xy(normal, -240, 0)
    assert shapely.contains_xy(paving, -240, 0) and shapely.contains_xy(old, -240, 0)


def test_extra_atlas_room_goes_to_near_walls_without_reducing_base_or_leaves():
    charts = [(512, (0, 0, 336, 450))]*30 + [(512, (0, 0, 240, 260))]*11
    positions = scenery._deep_layout(charts, 2048, 308, 11, 3)
    prior = scenery._pack_charts(charts, 2048, 308, added=3, child_side=512)
    assert prior and positions
    assert all(a[4] >= b[4] and a[5] >= b[5] for a, b in zip(positions, prior))
    assert positions[-4][4] > prior[-4][4]
    assert positions[-1][4:] == prior[-1][4:]


def test_coverage_hint_agrees_with_full_walk_and_never_does_io():
    import gzip
    from tools.photogrammetry.simulator.packets import City
    town = City((CELL.lat, CELL.lon), 2300., 0, blocks=True)
    source = r.Source(lambda path: gzip.decompress(town.respond(path)[1]), clock=lambda: 2.)
    source.current_epoch()
    assert not source.coverage.excludes(CELL)
    results = {}
    for i in range(-5, 6):
        for j in range(-5, 6):
            target = replace(CELL, row=CELL.row+i, col=CELL.col+j)
            try:
                source.plan(target, 16)
                results[target] = True
            except r.Unavailable:
                results[target] = False
    assert sum(results.values()) == 49
    before = town.calls, source.bulk_hits, tuple(source.bulks)
    for target, present in results.items():
        assert source.coverage.excludes(target) != present
    assert before == (town.calls, source.bulk_hits, tuple(source.bulks))
    source.reset()
    assert source.coverage is None


def test_upper_branch_and_partial_metadata_are_possible_until_proven_empty():
    path = CELL.path()
    upper = str(int(path[0])+4)+path[1:]
    trees = {}
    for i in range(0, 16, 4):
        assert not r.Coverage(1, 30., trees).excludes(CELL)
        trees[upper[:i], 1] = {upper[:j]: r.Node(upper[:j], 1, 1, 0, 0 if j == 16 else 8)
                              for j in range(i+1, i+5)}
    assert not r.Coverage(1, 30., trees).excludes(CELL)
    trees[upper[:12], 1].pop(upper)
    assert r.Coverage(1, 30., trees).excludes(CELL)
    assert not r.Coverage(2, 40., trees).excludes(CELL)


def test_known_empty_skips_probes_but_keeps_local_revisions_and_expiry():
    from autoortho.photogrammetry.demand import Demand
    demand = Demand(False)
    demand.update(VIEW, CUSTOM, 1.)
    p = next(iter(demand.picks.values()))
    demand.picks = {p.key: p}
    coverage = r.Coverage(1, 30., {("", 1): {}})
    assert not demand.rank(1., 512, 0, coverage=coverage)
    assert not demand.rank(1.1, 512, 0, coverage=coverage)
    assert demand.known_empty == 1
    assert demand.rank(2., 512, 0, coverage=coverage, local={(p.key, 16): b"x"}) == [(p, 16)]
    assert demand.rank(3., 512, 0, coverage=coverage, local={(p.key, 18): b"x"}) == [(p, 18)]
    assert demand.rank(30., 512, 0, coverage=coverage) == [(p, 16)]
    assert demand.rank(31., 512, 0, coverage=r.Coverage(2, 60., {})) == [(p, 16)]


@pytest.mark.parametrize("latitude", [-75., -45., 0., 45., 75.])
def test_forecast_handles_date_line_at_every_subdivision(latitude):
    v = replace(VIEW, lat=latitude, lon=179.999, heading=90., roll=8., agl=310.,
                pitch=-48., speed=0., flags=1)
    footprint = planner._footprint(v, 12000, 0., 0.)
    assert sum(footprint.values()) == pytest.approx(1.)
    picks = planner.select(v, CUSTOM)
    assert picks[0].cell.lon < 0 and picks[0].share > 0
    assert {p.key: p.share for p in picks if p.share} == footprint
    assert not planner._footprint(replace(v, agl=4.), 12000, 0., 0.)
    assert not planner._footprint(replace(v, pitch=89.), 12000, 0., 0.)


def test_return_to_a_partial_after_metadata_eviction(tmp_path):
    from autoortho.photogrammetry.demand import Demand
    from autoortho.photogrammetry.store import _read
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **kw: True))) as builder:
            builder.source = data = Streets()
            builder._check = lambda *a: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            pick = planner.select(VIEW, CUSTOM)[0]
            job = Job(1, pick, 18, 2048, FLAT, focus=(9, 11), preview=(9, 11),
                      max_level=20, reassess=True)
            before = Outcome(job)
            builder._build(job, before)
            old = before.row.asset
            rec = _read(store.folder(old), old)
            assert rec.progress == (data.epoch, (9, 11), before.applied)
            store.reconcile(State(0, 1, 1, {pick.key: old}, {}, {}))
            # A returning viewer has the verified model but neither decoded
            # geometry nor the previous view's detailed branch map.
            data.clear_geometry()
            local = replace(job, cached=old, cache_only=True, focus=(), preview=())
            hit = Outcome(local)
            builder._build(local, hit)
            assert hit.reused and not hit.catalog
            demand = Demand(False)
            demand.update(VIEW, CUSTOM, 2.)
            demand.resume(pick.key, {old: rec})
            assert not demand.detail_history
            demand.complete(hit)
            demand.resume(pick.key, {old: rec})
            state = demand.detail_history[pick.key]
            assert not state.detail.work and not state.detail.branches
            assert state.detail.preview == (9, 11) and state.applied == before.applied
            upgrade = replace(job, cached=old, previous=state.applied, promotion=state.detail,
                              expand=True, preview=())
            done = Outcome(upgrade)
            builder._build(upgrade, done)
            assert len(done.catalog.branches) == 16 and set(done.applied) == set(before.applied)
            assert store.verify(old) and store.verify(done.row.asset)
            assert not store.records[done.row.asset].progress


@pytest.mark.parametrize("bad", [dict(epoch=True), dict(preview=[0, 99]), dict(applied=[0, 0]),
                                 dict(applied=[]), dict(applied=[True]), dict(level20_children=1)])
def test_never_use_a_corrupt_or_ambiguous_progress_hint(bad):
    from autoortho.photogrammetry.store import _progress
    record = dict(epoch=19, preview=[0, 1], applied=[0], level19_children=4)
    assert not _progress({**record, **bad})


def test_a_cell_fetched_in_the_distance_can_reach_level20_later(tmp_path):
    """A transfer without a focus has branches, but no initial chosen parent."""
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **kw: True))) as builder:
            builder.source = data = Streets()
            builder._check = lambda *a: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            pick = planner.select(VIEW, CUSTOM)[0]
            distant = Job(1, pick, 18, 1024, FLAT, max_level=20, reassess=True)
            initial = Outcome(distant)
            builder._build(distant, initial)
            detail = initial.catalog
            assert detail.parent is None and detail.deeper and len(detail.branches) == 16
            nearby = replace(distant, cached=initial.row.asset, texture=2048,
                             promotion=detail, focus=(0, 2))
            middle = Outcome(nearby)
            builder._build(nearby, middle)
            assert middle.children == 8 and not middle.deep
            close = replace(nearby, cached=middle.row.asset, previous=middle.applied,
                            deep_target=(0, 2))
            final = Outcome(close)
            builder._build(close, final)
            assert final.deep_target == (0, 2) and final.deep == 4
            assert data.count(18) == 16 and data.count(19) == 8 and data.count(20) == 4
            assert max(data.fetched.values()) == 1
            assert all(store.verify(s.row.asset) for s in (initial, middle, final))


def test_four_packets_favour_horizontal_coverage_before_duplicate_layers():
    from autoortho.photogrammetry.builder import _leaf_slots
    available = {(1, 3): [1, 2], (1, 1): [3, 4], (3, 1): [5], (3, 2): [6]}
    votes = ((1, 3), (1, 1), (3, 1), (3, 2))
    assert _leaf_slots(available, votes, lambda n: n) == [2, 4, 5, 6]
    del available[3, 1]
    assert _leaf_slots(available, votes, lambda n: n) == [2, 4, 6, 1]
    assert _leaf_slots({}, votes, lambda n: n) == []


@pytest.mark.usefixtures("by_camera")
def test_expensive_upgrades_wait_outside_the_predicted_dive_but_local_models_do_not():
    from autoortho.photogrammetry.demand import Demand
    from autoortho.photogrammetry.protocol import Row
    v = replace(VIEW, speed=64., agl=170., pitch=-29., roll=0., fov=70., width=1600, height=900,
                aircraft_lat=VIEW.lat, aircraft_lon=VIEW.lon, aircraft_alt=VIEW.altitude, flags=9)
    d = Demand(False)
    d.update(v, CUSTOM, 1.)
    pick = next(p for p in d.picks.values() if p.defer_detail)
    assert pick.texture == 1024 and not pick.share and pick.distance > 900
    d.picks = {pick.key:pick}
    assert d.rank(1., 512, 0) == [(pick, 16)]
    d.ready[pick.key] = Row(pick.key, b"x"*16, pick.cell.lat, pick.cell.lon, 0., 16, 1024, 1000, 100)
    d.validated.add(pick.key)
    assert d.rank(1., 512, 0) == []
    assert d.rank(1., 512, 0, local={(pick.key, 18): b"y"*16}) == [(pick, 18)]
    assert d.update(replace(v, speed=0.), CUSTOM, 2.)
    assert not any(p.defer_detail for p in d.picks.values())
    assert not any(p.defer_detail for p in planner.select(replace(v, pitch=0.), CUSTOM))


@pytest.mark.parametrize("scenario", ["resident", "lost", "tight", "no_space"])
def test_shift_detail_without_redownloading_visible_surfaces(tmp_path, monkeypatch, scenario):
    data = Streets()
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **kw: True))) as builder:
            builder.source = data
            builder._check = lambda *a: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            pick = planner.select(VIEW, CUSTOM)[0]
            job = Job(1, pick, 18, 2048, FLAT, focus=(9, 11), max_level=20,
                      deep_target=(9, 1), reassess=True)
            initial = Outcome(job)
            builder._build(job, initial)
            assert initial.deep == 4 and not initial.retained_leaves
            shift = replace(job, cached=initial.row.asset, previous=initial.applied,
                            previous_deep=initial.deep_target, previous_leaves=initial.deep_applied,
                            promotion=initial.catalog, deep_target=(9, 3))
            if scenario == "lost":
                for key in list(data.nodes):
                    if len(key[0].path) == 20:
                        data.decoded -= data.nodes.pop(key)[1]
            if scenario == "tight":
                monkeypatch.setattr(r, "MAX_PARTS", 16+8+4)
            if scenario == "no_space":
                pack = scenery._deep_layout
                def smaller(charts, size, baseline, added, deep):
                    if deep > 4:
                        return None
                    return pack(charts, size, baseline, added, deep)
                monkeypatch.setattr(scenery, "_deep_layout", smaller)
            final = Outcome(shift)
            builder._build(shift, final)
            assert final.deep_target == (9, 3)
            assert final.retained_leaves == (4 if scenario == "resident" else 0)
            assert final.deep == 4+final.retained_leaves
            assert final.row.texture == initial.row.texture
            assert data.count(20) == 8 and max(data.fetched.values()) == 1


@pytest.mark.parametrize("warm", [True, False])
def test_preview_can_trade_one_branch_for_depth_and_resume(tmp_path, warm):
    from autoortho.photogrammetry.demand import Demand
    from autoortho.photogrammetry.session import Session
    from autoortho.photogrammetry.store import _read
    data = Streets()
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **kw: True))) as builder:
            builder.source = data
            builder._check = lambda *a: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            pick = planner.select(VIEW, CUSTOM)[0]
            job = Job(1, pick, 18, 2048, FLAT, focus=(9, 11), preview=(9,),
                      max_level=20, reassess=True, deep_target=(9, 0),
                      deep_plan=tuple((0, i) for i in range(4)))
            before = Outcome(job)
            builder._build(job, before)
            old = before.row.asset
            assert (data.count(18), data.count(19), data.count(20)) == (1, 4, 4)
            assert before.deep_target == (9, 0) and before.applied == (9,)
            rec = _read(store.folder(old), old)
            assert rec.progress == (data.epoch, (9,), (9,), (9, 0))
            store.reconcile(State(0, 1, 1, {pick.key: old}, {}, {}))
            demand = Demand(False)
            demand.update(VIEW, replace(CUSTOM, max_level=20), 2.)
            if warm:
                demand.complete(before)
            else:
                data.clear_geometry()
                demand.ready[pick.key] = before.row
                demand.validated.add(pick.key)
                demand.resume(pick.key, {old: rec})
            state = demand.detail_history[pick.key]
            state.projection = VIEW, pick, (9, 11), (9, 0) if warm else ()
            target = Session._deep_target(NS(options=demand.options), state)
            assert target == job.deep_target
            upgrade = replace(job, cached=old, previous=state.applied, promotion=state.detail,
                              previous_deep=state.deep, previous_leaves=state.leaves, deep_target=target,
                              expand=True, preview=())
            after = Outcome(upgrade)
            builder._build(upgrade, after)
            assert after.deep == 4 and set(after.applied) == {9, 11}
            assert store.verify(old) and store.verify(after.row.asset)
            assert not store.records[after.row.asset].partial
            if warm:
                assert data.count(20) == 4 and max(data.fetched.values()) == 1


@pytest.mark.parametrize("change", ("heading", "range", "asset", "hits", "limit", "focus", "epoch"))
def test_stale_projection_never_reserves_a_preview_leaf(change):
    from autoortho.photogrammetry.session import Session
    pick = planner.select(VIEW, CUSTOM)[0]
    key = pick.key
    row = NS(asset=b"active")
    hint = visibility.Sight(VIEW, (9,), (9, 0), 16)
    demand = NS(coarse_samples={key: (row.asset, None, hint)}, ready={key: row}, validated={key})
    session = NS(view=VIEW, demand=demand, options=replace(CUSTOM, max_level=20))
    focus = (9, 11)
    assert Session._preview_target(session, pick, focus) == (9, 0)
    if change == "heading":
        session.view = replace(VIEW, heading=VIEW.heading+6)
    if change == "epoch":
        session.view = replace(VIEW, epoch=VIEW.epoch+1)
    if change == "range":
        pick = replace(pick, distance=181)
    if change == "asset":
        row.asset = b"new"
    if change == "hits":
        demand.coarse_samples[key] = row.asset, None, replace(hint, hits=15)
    if change == "limit":
        session.options = CUSTOM
    if change == "focus":
        focus = (11, 9)
    assert Session._preview_target(session, pick, focus) == ()


@pytest.mark.parametrize("deep", [[9, 4], [1, 0], [9, True], [9], "90", None])
def test_disk_preview_rejects_invalid_depth(deep):
    from autoortho.photogrammetry.store import _progress
    info = dict(epoch=1, preview=[9], applied=[9], preview_deep=deep, level20_children=4, level19_children=4)
    assert not _progress(info)


def test_detached_camera_renews_far_detail_after_coasting_to_rest():
    p = planner.Planner()
    start = replace(VIEW, speed=0., flags=1, pitch=-35., roll=0., sim_time=0.)
    assert p.update(start, CUSTOM, 0., {})
    moved = replace(start, sim_time=.25, lat=start.lat+.00013)
    assert p.update(moved, CUSTOM, .25, {})
    assert any(x.defer_detail for x in p.picks)
    assert not p.update(moved, CUSTOM, .4, {})
    assert not p.update(replace(moved, sim_time=.5), CUSTOM, .5, {})
    assert p.update(replace(moved, sim_time=1.), CUSTOM, 1., {})
    assert not any(x.defer_detail for x in p.picks)
    assert not p.update(replace(moved, sim_time=2.), CUSTOM, 2., {})
