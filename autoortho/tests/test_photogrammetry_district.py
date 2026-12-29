"""Area-wide selection, atomic upgrades and repeat visits on generated packets."""
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho.photogrammetry import planner, rocktree as r, scenery
from autoortho.photogrammetry.builder import Builder, Job, Outcome
from autoortho.photogrammetry.demand import Demand, DetailState
from autoortho.photogrammetry.elevation import Profile
from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.protocol import State
from autoortho.photogrammetry.session import Session
from autoortho.photogrammetry.store import Store, _progress
from autoortho.photogrammetry.visibility import Sight
from autoortho.tests.test_photogrammetry_depth import Streets
from autoortho.tests.test_photogrammetry_refinement import CELL, CUSTOM, FLAT, VIEW


DISTRICT = replace(VIEW, lat=19.432511347902047, lon=-99.08642361888272,
                   altitude=210., agl=195., heading=20., pitch=-18.)


def test_settled_horizon_ranks_streets_before_invisible_upgrades():
    picks = planner.select(DISTRICT, CUSTOM)
    assert all(p.share for p in picks[:15])
    assert sum(p.share for p in picks) <= 1
    assert {p.cell.row for p in picks[:18]} >= set(range(CELL.row-1, CELL.row+4))
    assert all(p.texture <= 2048 for p in picks)


@pytest.mark.parametrize("heading,pitch,roll,fov", [
    (0, -12, 0, 70), (65, -38, 32, 65), (101, -8, 125, 120), (290, -77, 80, 55), (310, 7, 12, 90)
])
@pytest.mark.parametrize("lon", [DISTRICT.lon, -179.9999, 179.9998])
def test_every_projected_sample_is_inside_the_conservative_window(heading, pitch, roll, fov, lon):
    v = replace(DISTRICT, lon=lon, heading=heading, pitch=pitch, roll=roll, fov=fov)
    # Independent brute-force projection of a ground and elevated point
    # cloud, including the centre and outer margins of each footprint.
    u, z, h = np.meshgrid(np.linspace(-.499, .499, 29), np.linspace(-.499, .499, 29),
                          np.array([0., 35., 119.]))
    x, y = ((u+.5)*4).astype(int), ((.5-z)*4).astype(int)
    code = 4*((y//2)*2+x//2)+(y%2)*2+x%2
    checked = 0
    for p in planner.select(v, CUSTOM)[:20]:
        w, north = p.cell.size
        depth, s, t, _, _ = planner.screen(v, p.cell, u*w, z*north, h-v.agl)
        hit = (depth > 1) & (abs(s) <= 1) & (abs(t) <= 1)
        visible = set(code[hit].tolist())
        assert visible <= set(planner.visible_blocks(v, p.cell, FLAT))
        checked += len(visible)
    assert checked > 0


def test_unsafe_view_keeps_the_normal_fill():
    assert not planner.visible_blocks(replace(VIEW, agl=-1), CELL, FLAT)
    assert not planner.visible_blocks(replace(VIEW, width=0), CELL, FLAT)
    assert not planner.visible_blocks(replace(VIEW, lat=89.), CELL, FLAT)


def test_window_never_deletes_a_sibling_and_returns_to_full_without_redownload():
    data = Streets()
    first = r.Refinement((9, 11), preview=(9, 11))
    data.pieces(CELL, 18, refinement=first)
    framed = r.Refinement((9, 11), preview=planner.visible_blocks(VIEW, CELL, FLAT))
    mid = data.expand(CELL, first, framed, lambda: None)
    n = len(framed.preview)
    assert 2 < n < 16
    assert sum(len(p.faces) for p in mid) == 4*(16-n)+16*n
    with pytest.raises(ValueError):
        data.expand(CELL, framed, first, lambda: None)
    full = data.expand(CELL, framed, r.Refinement((9, 11)), lambda: None)
    assert sum(len(p.faces) for p in full) == 16*16
    assert data.count(18) == 16 and max(data.fetched.values()) == 1
    saved = dict(epoch=1, preview=framed.preview, applied=[9, 11], level19_children=8)
    assert _progress(saved) == (1, framed.preview, (9, 11))
    assert not _progress(dict(saved, preview=list(range(13))))
    assert not _progress(dict(saved, applied=[9, 11, 12]))


@pytest.fixture
def rig(tmp_path):
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **kw: True))) as builder:
            builder.source = Streets()
            builder._check = lambda *a: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            pick = planner.select(VIEW, CUSTOM)[0]
            assert pick.cell == CELL
            yield builder, pick


def build(builder, job):
    outcome = Outcome(job)
    builder._build(job, outcome)
    return outcome


@pytest.mark.parametrize("scenario", ["spread", "uncertain", "clipped", "refused", "turn", "grant", "depth"])
def test_spread_replaces_only_visible_octants_and_preserves_primary(rig, scenario, monkeypatch):
    builder, pick = rig
    data = builder.source
    focus = (9, 11, 0, 1, 2, 3, 4)
    first = Job(1, pick, 18, 2048, FLAT, max_level=20, focus=focus, preview=focus[:2], reassess=True)
    before = build(builder, first)
    prior = before.row.asset
    votes = tuple((k, q) for q in range(4) for k in (0, 1, 2, 3, 4))
    sight = Sight(VIEW, focus, (), 15 if scenario == "uncertain" else 100, quadrants=votes)
    job = replace(first, cached=prior, previous=before.applied, preview=(), promotion=before.catalog,
                  expand=True, survey=sight, deep_target=(9, 0) if scenario == "depth" else ())
    original = data.child_batch
    batches = []

    def receive(cell, base, branches, check, **kw):
        if len(branches) > 1:
            batches.append(len(branches))
            if scenario == "refused":
                raise r.Denied("stop")
            if scenario == "turn":
                job.survey = None
            if scenario == "grant":
                # A grant can take longer than a camera interval. The
                # primary target survives but a sibling left the view.
                builder.current = job
                def grant(*args, **kwargs):
                    job.focus = job.focus[:-2]
                builder.gate.check = grant
                try:
                    builder._read(0)
                    pytest.fail("Started a wave with an obsolete sibling")
                finally:
                    builder.current = None
        return original(cell, base, branches, check, **kw)

    monkeypatch.setattr(data, "child_batch", receive)
    if scenario == "clipped":
        from autoortho.photogrammetry import builder as module
        convert = module.convert

        def clipped(*args, **kwargs):
            if len(kwargs.get("groups", ())) > 8:
                raise scenery.ClippedReplacement([0])
            return convert(*args, **kwargs)

        monkeypatch.setattr(module, "convert", clipped)
    if scenario == "refused":
        with pytest.raises(r.Denied):
            build(builder, job)
        assert len(builder.store.records) == 1
    else:
        out = build(builder, job)
        assert set(out.applied) == {9, 11}
        widened = scenario in ("spread", "depth")
        assert out.children == (16 if widened else 8)
        assert set(out.extra_quadrants) == (set((k, q) for q in (0, 1) for k in range(4))
                                            if widened else set())
        assert out.deep == (4 if scenario == "depth" else 0)
        assert out.row.texture == before.row.texture and builder.store.verify(out.row.asset)
    assert not builder.batch_targets and builder.detail_target is None
    assert batches == ([] if scenario == "uncertain" else [4])
    assert data.count(19) <= 16 and max(data.fetched.values()) == 1
    assert builder.store.verify(prior)


def test_texel_rate_matches_perspective_finite_difference():
    from autoortho.photogrammetry.visibility import _texel_rate

    # Hit points expressed as screen-space barycentrics, including a
    # strongly foreshortened wall. The sample positions below are interior.
    px = np.array([[10., 20.], [213., 13.], [78., 170.]])
    uv = np.array([[7., 9.], [125., 50.], [9., 199.]])
    z = np.array([15., 220., 32.])
    hit = np.array([.2, .5, .3]) @ px
    basis = np.vstack([px.T, np.ones(3)])

    def at(x):
        projected = np.linalg.solve(basis, [*x, 1.])/z
        return projected/projected.sum()

    actual = _texel_rate(px[None], uv[None], z[None], at(hit)[None])
    rates = [np.linalg.norm((at(hit+d)-at(hit-d)) @ uv)/.0002 for d in .0001*np.eye(2)]
    assert actual[0] == pytest.approx(max(rates), rel=1.e-6)


@pytest.mark.parametrize("level,rho,span,count,eligible", [
    (19, .5, 680, 7, True),
    (19, .5, 511, 7, False),
    (19, .5, 680, 4, False),
    (19, 1.1, 680, 7, False),
    (18, .3, 680, 7, False),
])
def test_refine_only_genuinely_magnified_l19(monkeypatch, level, rho, span, count, eligible):
    from autoortho.photogrammetry import visibility
    n = 12
    rates = np.ones(n)
    rates[:count] = rho
    projection = (np.tile([30., 15., 20.], (n, 1)), np.zeros(n, dtype=int),
                  np.full(n, span), np.full(n, .1), rates)
    monkeypatch.setattr(visibility, "project", lambda *args: projection)
    part = NS(xyz=np.zeros((3, 3)), faces=np.array([[0, 1, 2]]), level=level)
    result = visibility.sight(VIEW, CELL, [part], FLAT, 15., sampling=(np.ones((3, 2)), 2048))
    assert bool(result.deep) == eligible
    assert result.reach == 20


def test_turn_back_reuses_only_matching_verified_assets(rig):
    builder, pick = rig
    demand = Demand(False)
    demand.options = CUSTOM
    pick = replace(pick, share=.25)
    key = pick.key
    demand.picks = {key: pick}
    job = Job(1, pick, 18, 2048, FLAT, max_level=19, focus=(9, 11), camera=VIEW, reassess=True)
    first = build(builder, job)
    demand.complete(first)
    before = first.row.asset
    heading = replace(VIEW, heading=270.)
    next_job = replace(job, cached=before, camera=heading, promotion=first.catalog,
                       previous=first.applied, focus=(0, 1))
    second = build(builder, next_job)
    demand.complete(second)
    after = second.row.asset
    assert after != before and demand.alternates[key].asset == before
    active = State(0, 1, 1, {key: after}, {}, {})
    session = NS(demand=demand, state=active, view=VIEW, options=CUSTOM, graphics=512, store=builder.store,
                 governor=NS(state="normal", p95=18.), turn_origin=None, await_publish={}, finishing=None,
                 terrain={key: FLAT}, cache={(key, 18): after})
    assert Session._revisit(session, 5.) is pick
    for field, other in (("turn_origin", VIEW), ("view", heading), ("graphics", 2),
                         ("terrain", {}), ("await_publish", {key: before}),
                         ("cache", {}), ("view", replace(VIEW, epoch=2))):
        old = getattr(session, field)
        setattr(session, field, other)
        assert Session._revisit(session, 5.) is None
        setattr(session, field, old)
    builder.store.retired.add(before)
    assert Session._revisit(session, 5.) is None
    builder.store.retired.clear()
    seen = dict(demand.detail_history[key].seen)
    count = builder.source.fetched.copy()
    # The normal verifier checks the OBJ and DDS before a disk-only replay.
    revisit = replace(job, cached=before, revisit=demand.alternates[key], cache_only=True)
    out = build(builder, revisit)
    assert out.row.asset == before and out.reused and out.transfer_s == out.convert_s == 0
    demand.complete(out)
    assert demand.alternates[key].asset == after and demand.detail_history[key].seen == seen
    assert Session._revisit(session, 6.) is None
    from autoortho.photogrammetry.builder import CacheMiss
    path = builder.store.folder(before)/"texture.dds"
    path.write_bytes(b"corrupt")
    with pytest.raises(CacheMiss):
        build(builder, revisit)
    assert builder.source.fetched == count
    demand.invalidate()
    assert not demand.alternates


def test_previous_angles_are_bounded_and_do_not_hold_geometry():
    demand = Demand(False)
    state = DetailState(b"x"*16, r.Refinement((1, 3)), None, (1, 3), (), rendered=VIEW)
    other = replace(state, asset=b"y"*16, rendered=replace(VIEW, heading=180.))
    for key in range(45):
        demand._remember_angle(key, state, other)
    assert list(demand.alternates) == list(range(37, 45))
    demand._remember_angle(999, state, replace(other, rendered=replace(VIEW, heading=1.)))
    assert 999 not in demand.alternates


@pytest.mark.parametrize("fault", ["forecast", "turn", "water", "recovering", "none"])
def test_near_window_requires_stability_and_keeps_first_pass(fault):
    p = planner.select(VIEW, CUSTOM)[0]
    terrain = replace(FLAT, water=int(fault == "water"))
    h = NS(demand=Demand(False), turn_origin=VIEW if fault == "turn" else None)
    h.demand.planner.forecasting = fault == "forecast"
    plan = r.Refinement((9, 11), preview=(9, 11))
    job = Job(1, p, 18, 2048, terrain, focus=(9, 11), expand=True, camera=VIEW,
              promotion=plan, resuming=fault == "recovering", deep_target=(9, 2), previous_deep=(9, 2))
    Session._frame(h, job)
    assert bool(job.framed) == (fault == "none")
    if job.framed:
        assert job.preview[:2] == (9, 11)
        assert set(job.preview) == set(planner.visible_blocks(VIEW, CELL, FLAT))
        job.promotion.preview = job.preview
        job.preview, job.framed = (), None
        Session._frame(h, job)
        assert not job.preview


def _walls(cell, code=5, n=16):
    t = np.linspace(-20., 20., n)
    a, b = divmod(code, 4)
    x = ((a & 1)*2+(b & 1)-1.5)*cell.size[0]/4
    z = (1.5-(a//2)*2-b//2)*cell.size[1]/4
    return np.vstack([np.full(n, code), np.zeros(n), x+t, z-t, t*.05+25, np.full(n, 30.)])


def test_screen_estimate_uses_visible_walls_after_airport_cut_and_returns_after_turn():
    picks = planner.select(DISTRICT, CUSTOM)
    near = next(p for p in picks if p.cell.key == "4dd13989")
    far = next(p for p in picks if p.cell.key == "4dd33989")
    demand = Demand(False)
    demand.view, demand.options = DISTRICT, CUSTOM
    demand.picks = {p.key: p for p in (near, far)}
    for p in (near, far):
        samples = _walls(p.cell)
        demand.ready[p.key] = NS(asset=p.cell.key, level=16)
        demand.validated.add(p.key)
        demand.coarse_samples[p.key] = p.cell.key, samples, None
    assert demand.walls(near, demand.ready[near.key])[0]
    assert demand.walls(far, demand.ready[far.key]) == (False, (5,))
    # Defer an upgrade, never hide its base or suppress the opportunity.
    assert demand.rank(10., 512, 0) == [(far, 18)]
    demand.ready[far.key].level = 18
    assert demand.rank(10., 512, 0) == [(near, 18)]
    demand.view = replace(DISTRICT, heading=180., pitch=-30.)
    assert not demand.walls(near, demand.ready[near.key])[0]
    assert not demand.walls(far, demand.ready[far.key])[1]
    demand.view = DISTRICT
    demand.planner.forecasting = True
    assert demand.walls(near, demand.ready[near.key]) == (False, ())
    assert demand.walls(far, demand.ready[far.key]) == (False, ())


def test_small_marginal_or_reduced_cells_do_not_buy_distant_refinement():
    far = next(p for p in planner.select(DISTRICT, CUSTOM) if p.cell.key == "4dd33989")
    samples = _walls(far.cell)
    for pick in [replace(far, distance=1220), replace(far, share=.005),
                 replace(far, texture=1024), replace(far, level=16)]:
        assert not planner.wall_view(DISTRICT, pick, samples)[1]
    assert not planner.wall_view(DISTRICT, far, samples[:, :7])[1]
    assert not planner.wall_view(replace(DISTRICT, width=1024), far, samples)[1]


def test_airport_interior_excludes_only_conservatively_covered_blocks():
    import shapely
    from autoortho.photogrammetry.airports import covered_blocks
    w, h = CELL.size
    west = shapely.box(-.61*w, -.61*h, .1001*w, .61*h)
    assert covered_blocks(CELL, west) == (0, 1, 2, 3, 8, 9, 10, 11)
    assert covered_blocks(CELL, None) == ()
    assert covered_blocks(Cell.at(87., 0.), west) == ()
    # A single hole inside an otherwise covered footprint keeps the detail.
    hole = shapely.box(-.4*w, .38*h, -.38*w, .39*h)
    cut = shapely.difference(west, hole)
    assert covered_blocks(CELL, cut) == (1, 2, 3, 8, 9, 10, 11)
    assert covered_blocks(CELL, shapely.box(-.5*w, .25*h, -.25*w, .5*h)) == ()


def test_airport_skip_needs_a_covering_parent():
    class Gaps(Streets):
        def _bulk(self, prefix, epoch):
            d = super()._bulk(prefix, epoch)
            path = self.path+"0"
            d[path] = replace(d[path], flags=8)
            return d

    data = Gaps()
    plan = r.Refinement((), covered=(0, 1, 2, 3, 4))
    work = dict((n.path[16:], mask) for n, mask in data.plan(CELL, 18, plan))
    assert all("0"+str(i) in work for i in range(4))
    assert "10" not in work and work["1"] == 14
    assert data.protected_skips == 1


def test_builder_applies_airport_before_transfer_and_still_clips_faces(rig):
    import shapely
    builder, pick = rig
    w, h = CELL.size
    mask = shapely.box(-.61*w, -.61*h, .1001*w, .61*h)
    builder._airports = lambda epoch: NS(mask=lambda cell: mask)
    job = Job(1, pick, 18, 1024, FLAT, max_level=18)
    out = build(builder, job)
    src = builder.source
    assert src.count(18) == 8 and src.protected_skips == 8
    assert out.row.triangles and not out.children
    # Compare exact surviving geometry against the complete unpruned walk.
    full = Streets().pieces(CELL, 18)
    fit = Profile(prior=builder.store.records[out.row.asset].lift)  # Seen from fewer walls.
    asset = scenery.convert(CELL, full, FLAT, 1024, protected=mask, profile=fit)
    assert out.row.triangles == asset.triangles
    exported = (builder.store.folder(out.row.asset)/"mesh.obj").read_bytes()

    def triangles(obj):
        from tools.photogrammetry.simulator.mesh import obj8
        vertices, indices = obj8(obj, asset.triangles)
        return sorted(map(tuple, vertices[indices, :3].reshape(-1, 9)))

    assert triangles(exported) == triangles(asset.obj)
    assert max(src.fetched.values()) == 1


@pytest.mark.parametrize("partial", [True, False])
def test_inflight_pan_does_not_claim_steady_coverage(partial):
    demand = Demand(False)
    pick = planner.select(VIEW, CUSTOM)[0]
    plan = r.Refinement((9, 11), preview=(9, 11) if partial else ())
    job = Job(1, pick, 18, 2048, FLAT, focus=(9, 11),
              camera=replace(VIEW, heading=90.), selected_from=VIEW,
              framed=VIEW if partial else None, preview=plan.preview)
    row = NS(key=pick.key, asset=b"x"*16, level=18)
    outcome = Outcome(job, row=row, catalog=plan, applied=(9,), samples=[None])
    demand.complete(outcome)
    state = demand.detail_history[row.key]
    assert not state.settled and not state.rendered
    job.camera = replace(VIEW, heading=VIEW.heading+1.)
    demand.complete(outcome)
    state = demand.detail_history[row.key]
    assert state.rendered == VIEW
    if partial:
        assert state.settled == VIEW


def test_budget_for_busy_middle_distance_atlas_is_projection_only():
    pick = next(p for p in planner.select(DISTRICT, CUSTOM)
                if p.cell.key == "4dd3398b")
    assert pick.texture == 1024
    session = NS(view=DISTRICT, synthetic=False, options=CUSTOM, graphics=512,
                 governor=NS(state="normal", p95=25.), demand=Demand(False), turn_origin=None)
    assert Session._atlas_room(session, pick)
    for other in (replace(pick, share=.002), replace(pick, distance=2200.), replace(pick, texture=2048)):
        assert not Session._atlas_room(session, other)
    for name, value in (("view", replace(DISTRICT, width=640)), ("turn_origin", VIEW),
                        ("view", replace(DISTRICT, used_mb=300)), ("synthetic", True),
                        ("options", replace(CUSTOM, max_level=18)),
                        ("governor", NS(state="normal", p95=46.)),
                        ("governor", NS(state="recovering", p95=25.))):
        previous = getattr(session, name)
        setattr(session, name, value)
        assert not Session._atlas_room(session, pick)
        setattr(session, name, previous)
    session.demand.planner.forecasting = True
    assert not Session._atlas_room(session, pick)


def test_denser_block_gets_more_texels_for_same_packets(rig):
    builder, pick = rig

    class Dense(Streets):
        def _decode(self, *args, **kwargs):
            for p in super()._decode(*args, **kwargs):
                for span in (slice(None, 8), slice(8, None)):
                    if len(p.faces[span]):
                        yield replace(p, faces=p.faces[span], octants=p.octants[span])

    def convert(source, room):
        builder.source = source
        job = Job(1, replace(pick, distance=1100, texture=1024), 18, 1024, FLAT,
                  reassess=True, atlas_room=room)
        result = build(builder, job)
        assert not result.children and source.count(19) == 0
        return scenery.BC1_SIDES[result.row.texture], result.row.triangles, source.fetched

    small = convert(Dense(), False)
    large = convert(Dense(), True)
    assert small[0] == 1024 and large[0] == 2048
    assert small[1:] == large[1:]
    assert convert(Streets(), True)[0] == 1024


@pytest.mark.parametrize("in_flight", [False, True])
def test_reassess_the_displayed_middle_block_without_reloading_it(rig, in_flight):
    b, _ = rig
    lat, lon = CELL.offset(0., 1160.)
    view = replace(DISTRICT, lat=lat, lon=lon, heading=0., aircraft_lat=lat, aircraft_lon=lon)
    options = replace(CUSTOM, max_level=20)
    pick = next(p for p in planner.select(view, options) if p.cell == CELL)
    # Far enough for the ground projection to miss, near enough for a wall
    # on the leading edge to fill its chart. No close preview has been built.
    assert pick.distance > 750 and not planner.refinement_targets(view, pick)
    job = Job(1, pick, 18, 2048, FLAT, reassess=True, max_level=20)
    init = build(b, job)
    assert init.pending_detail and not init.applied
    session = Session.__new__(Session)
    session.builder, session.job, session.finishing = b, None, None
    session.gate, session.governor, session.graphics = b.gate, NS(state="normal", p95=20), 512
    session.view, session.options, session.synthetic = view, options, False
    session.demand, session.await_publish = Demand(False), {}
    session.demand.options, session.demand.view = options, view
    session.turn_origin = None
    key, asset = pick.key, init.row.asset
    session.demand.picks[key] = pick
    session.demand.complete(init)
    session.state = State(0, 1, 1, {key: asset}, {}, {})
    session.cache, session.terrain = {(key, 18): asset}, {key: FLAT}
    # No extra conversion before another prominent base, no hidden recovery.
    neighbour = replace(pick, key=key+1, share=.03)
    assert session._promotion(((neighbour, 18),), now=5.) is None
    history = session.demand.detail_history[key]
    for target, name, value in ((session.governor, "p95", 50), (history, "cold", True),
                                (session.demand.planner, "forecasting", True),
                                (session, "options", replace(options, max_level=19))):
        old = getattr(target, name)
        setattr(target, name, value)
        assert session._promotion((), now=5.) is None
        setattr(target, name, old)
    if in_flight:
        session.demand.planner.forecasting = True
        pick = replace(pick, share=.05)
        session.demand.picks[key] = pick
        flying = replace(view, speed=64., track=359., aircraft_alt=view.altitude)
        for camera in (replace(flying, track=90.), replace(flying, aircraft_lat=view.lat+.01),
                       replace(flying, aircraft_alt=view.altitude+125.), replace(flying, speed=4.),
                       replace(flying, flags=1)):
            session.view = camera
            assert session._promotion((), now=5.) is None
        session.view = flying
        session.demand.picks[key] = replace(pick, share=.049)
        assert session._promotion((), now=5.) is None
        session.demand.picks[key] = pick
        assert session._promotion(((neighbour, 18),), now=5.) is None
    assert session._promotion((), now=5.) is pick
    focus = session._focus(pick)
    assert len(focus) == 1
    upgrade = build(b, replace(job, focus=focus, cached=asset, promotion=init.pending_detail))
    assert upgrade.applied == focus and upgrade.children == 4
    assert b.source.count(18) == 16 and max(b.source.fetched.values()) == 1
    session.demand.complete(upgrade)
    assert not session.demand.pending_detail and session._promotion((), now=10.) is None


@pytest.mark.parametrize("change", ("lateral", "altitude", "bank"))
def test_small_camera_movements_refresh_the_whole_low_view(change):
    camera = replace(DISTRICT, lat=19.434575544, lon=-99.085719918, pitch=-16., agl=46., altitude=61.)
    options = replace(CUSTOM, max_level=22)
    model = planner.Planner()
    assert model.update(camera, options, 1., {})
    original = {p.key: p.share for p in model.picks}
    assert not model.update(replace(camera, roll=3., agl=49., altitude=64., lon=camera.lon+.00002),
                            options, 2., {})
    new = {"lateral": replace(camera, lon=camera.lon+.00037),
           "altitude": replace(camera, agl=105., altitude=120.),
           "bank": replace(camera, roll=40.)}[change]
    assert model.update(new, options, 3., {})
    observed = {p.key: p.share for p in model.picks}
    assert observed == {p.key: p.share for p in planner.select(new, options)}
    assert max(abs(value-original.get(key, 0.)) for key, value in observed.items()) > .04
    assert not model.update(replace(new, roll=new.roll-359.), options, 4., {})


def test_high_and_fast_cameras_keep_their_motion_band():
    options = replace(CUSTOM, max_level=22)
    for view in (replace(DISTRICT, agl=600.), replace(DISTRICT, flags=9, speed=55.,
                 aircraft_lat=DISTRICT.lat, aircraft_lon=DISTRICT.lon)):
        model = planner.Planner()
        assert model.update(view, options, 1., {})
        assert not model.update(replace(view, lon=view.lon+.00038, altitude=view.altitude+45.), options, 2., {})


def test_prominent_streets_win_close_upgrade_ties_only_after_coverage():
    cells = {p.cell.key: p for p in planner.select(DISTRICT, CUSTOM)}
    side = cells["4dd2398b"]
    broad = cells["4dd33989"]
    assert side.score < broad.score and side.share < broad.share
    demand = Demand(False)
    demand.options, demand.view = CUSTOM, DISTRICT
    demand.picks = {p.key: p for p in (side, broad)}
    assert demand.rank(5., 512, 0)[0] == (side, 16)
    for p in (side, broad):
        demand.ready[p.key] = NS(level=16, asset=p.key)
        demand.validated.add(p.key)
    assert demand.rank(5., 512, 0)[0] == (broad, 18)
    assert demand.rank(5., 512, 0, local={(side.key, 18): True})[0] == (side, 18)
    demand.planner.forecasting = True
    assert demand.rank(5., 512, 0)[0] == (side, 18)


def test_opt_in_district_sample_keeps_holes_and_only_counts_active_assets(rig, monkeypatch, tmp_path):
    from autoortho.photogrammetry.coordination import packet, unpack, MAX_PACKET
    from tools.photogrammetry.flight_report import projected_cells
    builder, pick = rig
    outcome = build(builder, Job(1, pick, 18, 2048, FLAT, focus=(9,), max_level=19))
    (tmp_path/"trace").mkdir()
    with closing(Session(tmp_path/"trace", ())) as session:
        session.demand.picks = {p.key: p for p in planner.select(DISTRICT, CUSTOM)}
        session.state = State(0, 1, 1, {}, {}, {})
        session.store.records[outcome.row.asset] = builder.store.records[outcome.row.asset]
        monkeypatch.delenv("AO_PHOTOGRAMMETRY_TRACE", raising=False)
        assert not session.status()["projected_levels"]
        monkeypatch.setenv("AO_PHOTOGRAMMETRY_TRACE", str(tmp_path))
        # Completed but still awaiting the SDK placement.
        assert session.status()["projected_levels"][CELL.key][3:] == (0, 0)
        session.state.active[pick.key] = outcome.row.asset
        key = b"v"*16
        msg = packet(key, "status", status=session.status())
        assert len(msg) < MAX_PACKET
        values = unpack(msg, key)["status"]
        records = list(projected_cells(values))
        assert len(records) == 16
        assert [row[0] for row in records if row[4]] == [CELL.key]
        assert any(row[1] > 750 and row[3] == 18 and row[4] == 0 for row in records)
        assert values["projected_levels"][CELL.key][3:] == [19, 2048]
        assert values["nearby_levels"][CELL.key] == 19
        for invalid in (None, {CELL.key: "x"}, {"=bad": [1]*5}, {CELL.key: [500, 1, 18, 19, False]}):
            assert not list(projected_cells({"projected_levels": invalid}))
        session.store.records.clear()


@pytest.mark.parametrize("scenario", ["warm", "evicted", "outside", "fallback", "deep", "clipped"])
def test_widening_keeps_visible_preview_with_no_new_packets_for_it(rig, scenario, monkeypatch):
    builder, pick = rig
    data = builder.source
    first = Job(1, pick, 18, 2048, FLAT, max_level=20, focus=(9, 11),
                preview=(9, 11), reassess=True)
    before = build(builder, first)
    prior = before.catalog.branches[11][1]
    if scenario == "evicted":
        data.nodes.pop((prior[-1], 0, CELL))
    focus = (9, 0, 1, 2, 3, 4, 11)
    votes = tuple((k, q) for q in range(4) for k in (1, 2, 3, 4, 11))
    sight = Sight(VIEW, focus[:-1] if scenario == "outside" else focus, (), 100, quadrants=votes)
    job = replace(first, focus=focus, cached=before.row.asset, previous=before.applied,
                  preview=(), promotion=before.catalog, expand=True, survey=sight,
                  deep_target=(9, 0) if scenario == "deep" else ())
    from autoortho.photogrammetry import builder as module
    convert = module.convert
    counts = []

    def check(*args, **kwargs):
        count = sum(len(g) == 2 for g in kwargs["groups"])
        counts.append(count)
        if count > (12 if scenario == "fallback" else 8 if scenario == "clipped" else 16):
            raise scenery.ClippedReplacement([0])
        return convert(*args, **kwargs)

    monkeypatch.setattr(module, "convert", check)
    out = build(builder, job)
    kept = scenario in ("warm", "deep", "fallback")
    assert set(out.applied) == {0, 9}
    assert out.retained_branches == ((11,) if kept else ())
    assert out.children == (12 if scenario == "fallback" else 8 if scenario == "clipped" else 16)
    assert out.deep == (4 if scenario == "deep" else 0)
    assert len(out.extra_quadrants) == out.children-8-4*kept
    assert len({code for code, _ in out.extra_quadrants}) <= 4-kept
    if scenario == "clipped":
        assert counts == [16, 12, 8]
    assert data.count(19) == (20 if scenario in ("evicted", "outside") else 16)
    assert max(data.fetched.values()) == 1
    assert builder.store.verify(out.row.asset)


def test_camera_ground_does_not_move_a_fitted_hillside_wall_out_of_view():
    base = 2200.
    terrain = scenery.Terrain((base+125.,)*225)
    view = replace(VIEW, agl=150., altitude=base+150., pitch=0., heading=0.)
    # This wall is 25 m above its hillside and level with the camera.
    xyz = np.array([[-8, 146., -65.], [8, 146., -65.], [0, 158., -65.]])
    part = NS(xyz=xyz, faces=np.array([[0, 1, 2]]))
    samples = scenery.wall_samples(CELL, [part], terrain, base)
    assert samples.shape == (6, 1) and samples[4, 0] == pytest.approx(view.altitude)
    pick = next(p for p in planner.select(view, CUSTOM) if p.cell == CELL)
    target = (int(samples[0, 0]), int(samples[1, 0]))
    for agl in (25., 150., 250.):
        assert planner.surface_targets(replace(view, agl=agl), pick, samples, ()) == ((target[0],), target)
    above = replace(view, altitude=base+250.)
    assert planner.surface_targets(above, pick, samples, ()) == ((), ())


def test_middle_distance_ranking_uses_fitted_altitude_across_a_valley():
    p = next(p for p in planner.select(DISTRICT, CUSTOM) if p.cell.key == "4dd33989")
    samples = _walls(p.cell)
    assert planner.wall_view(DISTRICT, p, samples) == (False, (5,))
    # Change the terrain under the camera while keeping the eyes and wall still.
    assert planner.wall_view(replace(DISTRICT, agl=1120.), p, samples) == (False, (5,))
    samples[4] += 900
    assert planner.wall_view(DISTRICT, p, samples) == (True, ())


def test_pulling_back_fills_newly_visible_streets_only_after_settling(rig):
    b, close = rig
    # A detail window made near a building. Walking back exposes the
    # unselected side of the block while the near edge crosses 350 m.
    first = Job(1, close, 18, 2048, FLAT, max_level=19, preview=(9, 11, 13, 14),
                focus=(9, 11), camera=VIEW, framed=VIEW, reassess=True)
    start = build(b, first)
    lat, lon = CELL.offset(0., 840.)
    eye = replace(DISTRICT, lat=lat, lon=lon, aircraft_lat=lat, aircraft_lon=lon,
                  heading=0., pitch=-14.)
    pick = next(p for p in planner.select(eye, CUSTOM) if p.cell == CELL)
    focus = planner.refinement_targets(eye, pick)
    assert 350 < pick.distance < 750 and len(focus) >= 2 and set(focus).isdisjoint(first.preview)
    key, asset = pick.key, start.row.asset
    s = Session.__new__(Session)
    s.builder, s.job, s.finishing = b, None, None
    s.gate, s.governor, s.graphics = b.gate, NS(state="normal", p95=20), 512
    s.view, s.options, s.synthetic = eye, CUSTOM, False
    s.demand, s.await_publish, s.turn_origin = Demand(False), {}, None
    s.demand.options, s.demand.view = CUSTOM, eye
    s.demand.picks[key] = pick
    s.demand.complete(start)
    s.state = State(0, 1, 1, {key: asset}, {}, {})
    s.cache, s.terrain = {(key, 18): asset}, {key: FLAT}
    assert key not in s.demand.pending_detail
    hist = s.demand.detail_history[key]
    for item, field, fault in ((s, "turn_origin", VIEW), (s.demand.planner, "forecasting", True),
                               (hist, "cold", True), (hist, "deep", (9, 0))):
        old = getattr(item, field)
        setattr(item, field, fault)
        assert s._promotion([], now=7.) is None
        setattr(item, field, old)
    assert s._promotion([], now=8.) is None
    assert s._promotion([(replace(pick, key=key+1), 18)], now=9.) is None
    assert s._promotion([], now=9.) is pick
    more = replace(first, pick=pick, focus=s._focus(pick), cached=asset, promotion=start.catalog,
                   expand=True, preview=(), framed=None, previous=start.applied, camera=eye)
    from autoortho.photogrammetry.builder import NoRefinement
    node, mask = start.catalog.work[0]
    previous = b.source.nodes.pop((node, mask, CELL))
    received = b.source.fetched.copy()
    with pytest.raises(NoRefinement, match="no longer resident"):
        build(b, more)
    assert b.source.fetched == received
    b.source.nodes[node, mask, CELL] = previous
    complete = build(b, more)
    assert not complete.catalog.preview and set(complete.applied) == set(focus[:2])
    assert b.source.count(18) == 16 and max(b.source.fetched.values()) == 1
    s.demand.complete(complete)
    assert s._promotion([], now=14.) is None


def test_visible_skyline_before_turn_buffer_preserves_flight_and_distance_limits():
    # In the airport-clipped district, both distant blocks occupy more
    # than 2,000 reference pixels. The closer buffer cell contributed none.
    skyline = {"4dd83988", "4dd6398f"}
    buffer = "4dd03989"
    flight = replace(DISTRICT, aircraft_lat=DISTRICT.lat, aircraft_lon=DISTRICT.lon,
                     aircraft_alt=DISTRICT.altitude, speed=51.)
    for view in (DISTRICT, flight):
        picks = planner.select(view, CUSTOM)
        rank = {p.cell.key: i for i, p in enumerate(picks)}
        for key in skyline:
            p = picks[rank[key]]
            assert .001 <= p.share < .002 and p.distance > CUSTOM.near_m and p.level == 16
            assert (rank[key] < rank[buffer]) == (view is DISTRICT)
        assert not picks[rank[buffer]].share


@pytest.mark.parametrize("variant", ["neighbours", "warm", "depth", "all"])
def test_ground_clipped_neighbour_restores_only_its_parent_octant(rig, variant):
    from tools.photogrammetry.packet_fixture import packet

    builder, pick = rig
    data = builder.source
    original = data.get
    flat = set()

    def response(resource):
        suffix = resource.split("!1s")[1].split("!")[0][16:]
        if len(suffix) == 3 and (suffix == "000" or (variant == "all" and suffix[0] == "0")):
            flat.add(suffix)
            data.fetched[suffix] += 1
            return packet(data.cell, suffix, data.jpg, height=0)
        return original(resource)

    data.get = response
    first = Job(1, pick, 18, 2048, FLAT, max_level=20, focus=(9, 11),
                preview=(9, 11), reassess=True)
    before = build(builder, first)
    warm = variant == "warm"
    focus = (9, 8 if warm else 11, 0, 1, 2, 3, 11)
    votes = tuple((k, q) for q in range(4) for k in (0, 1, 2, 3, 11))
    sight = Sight(VIEW, focus, (), 100, quadrants=votes)
    job = replace(first, focus=focus, cached=before.row.asset, previous=before.applied,
                  preview=(), promotion=before.catalog, expand=True, survey=sight,
                  deep_target=(9, 0) if variant == "depth" else ())
    out = build(builder, job)
    assert set(out.applied) == set(focus[:2])
    assert out.retained_branches == ((11,) if warm else ())
    assert len(flat) == (8 if variant == "all" else 1)
    assert out.children == 16-len(flat)
    assert len(out.extra_quadrants) == out.children-8-4*warm
    assert (0, 0) not in out.extra_quadrants
    assert out.deep == (4 if variant == "depth" else 0)
    assert max(data.fetched.values()) == 1 and data.count(19) == 16
    assert builder.store.verify(before.row.asset) and builder.store.verify(out.row.asset)


def test_count_pressure_discards_empty_mask_before_an_upgradable_base():
    source = Streets()
    detail = r.Refinement((9,))
    parts = source.pieces(CELL, 18, refinement=detail)
    kept = [(node, mask, CELL) for node, mask in detail.work]
    assert kept and source.cached_base(CELL, detail)
    # Put all drawable nodes first in LRU order. Keep a single masked
    # slot at the back. No camera preference is needed for this test.
    values = [source.nodes[k] for k in kept]
    other = Cell.at(40., -95.)
    source.nodes.clear()
    source.nodes.update(zip(kept, values))
    for n in range(256-len(kept)):
        key = r.Node("0"*18, 1, 1+n, 0, 0), 0, other
        source.nodes[key] = (parts[:1], 1024)
    empty = r.Node("1"*17, 1, 1, 0, 0), 15, other
    source.nodes[empty] = ([], 256)
    source.decoded = sum(size for _, size in source.nodes.values())
    before = source.decoded
    assert len(source.nodes) == 257
    source._evict()
    assert len(source.nodes) == 256 and source.decoded == before-256
    assert empty not in source.nodes and source.cached_base(CELL, detail)
    assert max(source.fetched.values()) == 1


def test_promotion_refreshes_camera_priorities_before_child_eviction(rig, monkeypatch):
    builder, pick = rig
    first = Job(1, pick, 18, 2048, FLAT, max_level=20, focus=(9,), reassess=True)
    before = build(builder, first)
    latest = frozenset((CELL, Cell.at(19., -99.)))
    assert builder.source.preferred != latest
    builder.preferred = latest
    previous = builder.source._evict
    observed = []

    def evict():
        observed.append(builder.source.preferred)
        previous()

    monkeypatch.setattr(builder.source, "_evict", evict)
    out = build(builder, replace(first, focus=(11,), cached=before.row.asset,
                                 promotion=before.catalog, previous=before.applied))
    assert out.children >= 4 and observed and all(p == latest for p in observed)
    assert builder.store.verify(out.row.asset)
    assert max(builder.source.fetched.values()) == 1


def test_grazing_ray_keeps_the_base_but_waits_for_a_useful_moving_upgrade():
    flying = replace(DISTRICT, pitch=-29., track=20., speed=64.,
                     aircraft_lat=DISTRICT.lat, aircraft_lon=DISTRICT.lon, aircraft_alt=DISTRICT.altitude)
    moving = planner.select(flying, CUSTOM)
    grazing = next(p for p in moving if 0 < p.share < .0005 and p.texture == 1024)
    assert grazing.level == 18 and grazing.distance > 900 and grazing.defer_detail
    assert all(not p.defer_detail for p in moving if p.share >= .0005 or p.distance <= 900)
    assert not any(p.defer_detail for p in planner.select(replace(flying, speed=0.), CUSTOM))
    demand = Demand(False)
    demand.view, demand.options = flying, CUSTOM
    demand.picks[grazing.key] = grazing
    assert demand.rank(5., 512, 0) == [(grazing, 16)]
    demand.ready[grazing.key] = NS(level=16)
    demand.validated.add(grazing.key)
    assert not demand.rank(5., 512, 0)
    assert demand.rank(5., 512, 0, local={(grazing.key, 18): True}) == [(grazing, 18)]


@pytest.mark.parametrize("case", ["all", "carried", "evicted", "atlas", "clipped", "lower", "budget"])
def test_closeup_does_not_sacrifice_the_surrounding_streets(rig, monkeypatch, case):
    from autoortho.photogrammetry import builder as module, closeup
    from autoortho.tests.test_photogrammetry_closeup import City, votes

    builder, pick = rig
    data = builder.source = City()
    monkeypatch.setattr(closeup, "targets", votes)
    first = Job(1, pick, 18, 2048, FLAT, max_level=22, focus=(9, 11), preview=(9, 11),
                reassess=True)
    initial = build(builder, first)
    focus = (9, 0, 1, 2, 3, 4, 11) if case == "carried" else (9, 11, 1, 2, 3, 4)
    quadrants = tuple((k, q) for q in range(4) for k in (1, 2, 3, 4))
    sight = Sight(VIEW, focus, (), 100, quadrants=quadrants)
    wide = replace(first, focus=focus, cached=initial.row.asset, previous=initial.applied,
                   preview=(), promotion=initial.catalog, expand=True, survey=sight, deep_target=(9, 0))
    old = build(builder, wide)
    assert len(old.adjacent) == 8 and old.deep and not data.pages
    assert old.retained_branches == ((11,) if case == "carried" else ())
    job = replace(wide, cached=old.row.asset, promotion=old.catalog, camera=VIEW, expand=False,
                  survey=None, closeup=True, previous=old.applied, previous_leaves=old.deep_applied,
                  previous_adjacent=old.adjacent, previous_deep=old.deep_target)
    convert = module.convert
    attempts = []

    def checked(*args, **kw):
        tags = kw["groups"]
        assert set(old.adjacent).issubset(tags)
        attempts.append(max(map(len, tags)))
        if case == "atlas" or (case == "lower" and attempts[-1] == 5):
            raise r.Unavailable("atlas too dense")
        if case == "clipped":
            raise scenery.ClippedReplacement([tags.index(old.adjacent[0])])
        return convert(*args, **kw)

    monkeypatch.setattr(module, "convert", checked)
    if case == "evicted":
        code, digit = old.adjacent[0]
        child = next(k for k in old.catalog.branches[code][1] if int(k.path[-1]) == digit)
        data.nodes.pop((child, 0, CELL))
    if case == "budget":
        monkeypatch.setattr(r, "MAX_PARTS", 31)
    if case in ("evicted", "atlas", "clipped", "budget"):
        with pytest.raises(module.NoRefinement):
            build(builder, job)
        assert builder.store.verify(old.row.asset)
        if case in ("evicted", "budget"):
            assert not data.pages and not attempts
        else:
            assert attempts == [5, 4]
    else:
        out = build(builder, job)
        assert out.children == 16 and set(out.adjacent) == set(old.adjacent)
        assert set(out.deep_applied) == set(old.deep_applied)
        assert max(map(len, out.fine_applied)) == (4 if case == "lower" else 5)
        assert out.row.texture == old.row.texture
    assert max(data.fetched.values()) == 1
    assert data.count(19) == 16 and data.count(20) == 4


@pytest.mark.parametrize("fault", ["none", "clipped", "crowded", "walls", "evicted", "full", "turn"])
def test_warm_street_can_deepen_without_discarding_neighbouring_walls(rig, monkeypatch, fault):
    from autoortho.photogrammetry import builder as module

    builder, pick = rig
    source = builder.source
    focus = (9, 11, 0, 1, 2, 3)
    initial = Job(1, pick, 18, 2048, FLAT, max_level=20, focus=focus, preview=(9, 11), reassess=True)
    before = build(builder, initial)
    quadrants = tuple((k, q) for q in range(2) for k in range(4))
    sight = Sight(VIEW, focus, (), 100, quadrants=quadrants)
    window = () if fault == "full" else focus
    fill = replace(initial, cached=before.row.asset, previous=before.applied, survey=sight, expand=True,
                   promotion=before.catalog, camera=VIEW, preview=window, framed=VIEW)
    old = build(builder, fill)
    assert old.children == 16 and len(old.adjacent) == 8
    key, asset = pick.key, old.row.asset
    s = Session.__new__(Session)
    s.builder, s.job, s.finishing = builder, None, None
    s.gate, s.governor, s.graphics = builder.gate, NS(state="normal", p95=20), 512
    s.view, s.options, s.synthetic = VIEW, replace(CUSTOM, max_level=20), False
    s.demand, s.await_publish, s.turn_origin = Demand(False), {}, None
    s.demand.options, s.demand.view = s.options, VIEW
    s.demand.picks[key] = pick
    s.demand.complete(old)
    s.state = State(0, 1, 1, {key: asset}, {}, {})
    s.cache, s.terrain = {(key, 18): asset}, {key: FLAT}
    hist = s.demand.detail_history[key]
    assert hist.adjacent == old.adjacent and not hist.deep
    s._focus = lambda *a, **kw: focus
    s._deep_target = lambda *_: (9, 0)
    if fault == "turn":
        s.view = replace(VIEW, heading=180.)
    assert s._promotion((), now=1.) is None
    if fault != "turn":
        other = replace(pick, key=pick.key+1, distance=810., share=.035)
        assert s._promotion(((other, 18),), now=2.) is None
    assert s._promotion((), now=2.) is pick
    if fault == "turn":
        assert hist.candidate == ("fill",)
        return
    assert hist.candidate == ("deepen", (9, 0))
    job = replace(initial, camera=VIEW, preview=(), cached=asset, previous=old.applied,
                  promotion=old.catalog, deep_target=(9, 0), previous_adjacent=hist.adjacent)
    convert = module.convert
    packets = source.count(18)
    attempts = []
    if fault == "walls":
        # The first half contains no raised geometry. Do not let file
        # order displace the two visible walls when only half the set fits.
        areas = iter((0., 0., 25., 400.))
        monkeypatch.setattr(module, "raised_area", lambda *a, **kw: next(areas))

    def checked(*args, **kw):
        groups = kw["groups"]
        assert set(old.adjacent).issubset(groups)
        attempts.append(kw["deep"])
        if len(attempts) == 1:
            if fault == "walls":
                assert kw["ground"] == {(9, 0, 0), (9, 0, 1)}
            if fault in ("crowded", "walls"):
                raise r.Unavailable("atlas too dense")
            if fault == "clipped":
                raise scenery.ClippedReplacement([len(groups)-1, len(groups)-2])
        return convert(*args, **kw)

    monkeypatch.setattr(module, "convert", checked)
    if fault == "evicted":
        code, digit = hist.adjacent[0]
        node = next(n for n in old.catalog.branches[code][1] if int(n.path[-1]) == digit)
        source.nodes.pop((node, 0, CELL))
        with pytest.raises(module.NoRefinement):
            build(builder, job)
        assert not attempts and not source.count(20) and builder.store.verify(asset)
    else:
        out = build(builder, job)
        assert set(out.adjacent) == set(old.adjacent) and out.children == old.children
        assert attempts == ([4, 2] if fault in ("clipped", "crowded", "walls") else [4])
        if fault == "walls":
            assert set(out.deep_applied) == {(9, 0, 2), (9, 0, 3)}
        assert out.deep == attempts[-1] and out.catalog.preview == window
        assert source.count(20) == 4 and out.row.texture == old.row.texture
    assert source.count(18) == packets and source.count(19) == 16 and max(source.fetched.values()) == 1


@pytest.mark.parametrize("fault", ["normal", "clipped", "atlas", "revoked", "dry", "miss", "elevated",
                                   "retry", "refused", "cancelled", "both"])
def test_secondary_facades_reuse_the_fitted_preview_in_one_bounded_batch(rig, monkeypatch, fault):
    from autoortho.photogrammetry import builder as module, closeup
    from autoortho.tests.test_photogrammetry_closeup import City, votes

    builder, pick = rig
    source = builder.source = City()
    monkeypatch.setattr(closeup, "targets", votes)
    limit = 20 if fault == "dry" else 22
    first = Job(1, pick, 18, 2048, FLAT, max_level=limit, focus=(9, 11), preview=(9,),
                deep_target=(9, 0), reassess=True, camera=VIEW)
    old = build(builder, first)
    assert old.deep == 4 and old.applied == (9,)
    suggestions = ((9, 0, 0), (9, 1, 0), (11, 2, 0), (9, 3, 1), (11, 3, 3))
    if fault == "miss":
        suggestions = ((9, 0, 1), (0, 1, 2))
    sight = Sight(VIEW, first.focus, old.deep_target, 80, neighbours=suggestions)
    job = replace(first, cached=old.row.asset, previous=old.applied, previous_leaves=old.deep_applied,
                  previous_deep=old.deep_target, preview=(), survey=sight, promotion=old.catalog, expand=True)
    receive, convert = source.child_batch, module.convert
    batches, attempts = [], []

    def batch(cell, base, branches, check, **kw):
        if all(type(k) is tuple for k in branches):
            batches.append(sum(len(b.children) for b in branches.values()))
            if fault == "revoked":
                job.focus = (9,)
            if fault in ("refused", "cancelled", "retry"):
                error = {"refused": r.Denied, "cancelled": r.Deferred, "retry": r.Retry}[fault]
                raise error("test")
        return receive(cell, base, branches, check, **kw)

    def inspect(*args, **kw):
        tags = kw["groups"]
        side = [i for i, t in enumerate(tags) if t in suggestions[1:] and t not in old.deep_applied]
        attempts.append(len(side))
        if side and fault == "atlas":
            raise r.Unavailable("would not fit")
        if side and fault == "clipped":
            raise scenery.ClippedReplacement(side)
        return convert(*args, **kw)

    if fault == "both":
        job.survey = replace(sight, neighbours=((9, 1, 0), (9, 1, 1)))
    if fault == "elevated":
        monkeypatch.setattr(module, "raised_area", lambda *a, **kw: 0.)
    monkeypatch.setattr(module, "convert", inspect)
    monkeypatch.setattr(source, "child_batch", batch)
    if fault in ("refused", "cancelled"):
        with pytest.raises(r.Denied if fault == "refused" else r.Deferred):
            build(builder, job)
        assert not attempts
        return
    out = build(builder, job)
    assert set(old.deep_applied) <= set(out.deep_applied)
    assert batches == ([] if fault in ("miss", "elevated") else [2])
    assert max(source.fetched.values()) == 1
    if fault in ("normal", "both", "dry"):
        assert len(out.adjacent_leaves) == 2 and out.deep == 6 and source.count(20) == 6
        assert set(out.adjacent_leaves) == set(job.survey.neighbours[:2] if fault == "both"
                                               else suggestions[1:3])
    else:
        assert not out.adjacent_leaves and out.deep == 4
        assert not attempts[-1]
    if limit > 20:
        assert max(map(len, out.fine_applied)) == 5
    assert out.row.texture == old.row.texture


@pytest.mark.parametrize("rate,hits,span,expected", [
    (.3, 2, 670., True), (.95, 3, 1500., False), (.5, 1, 1400., False), (.3, 3, 511., False)
])
def test_identify_only_the_visible_magnified_l19_neighbour(monkeypatch, rate, hits, span, expected):
    from autoortho.photogrammetry import visibility
    pieces = [NS(xyz=np.zeros((3, 3)), faces=np.array([[0, 1, 2]]), level=l) for l in (18, 19, 20)]
    n = 16
    indices = np.repeat([0, 1, 2], [4, hits, n-hits-4])
    xyz = np.tile([CELL.size[0]*.04, 15., -CELL.size[1]*.04], (n, 1))
    result = xyz, indices, np.full(n, span), np.full(n, .05), np.full(n, rate)
    monkeypatch.setattr(visibility, "project", lambda *args: result)
    hint = visibility.sight(VIEW, CELL, pieces, FLAT, 15., sampling=(np.ones((9, 2)), 2048))
    assert hint.neighbours == (((12, 0, 0),) if expected else ())
    assert hint.deep == (() if span < 1024 else (12, 0))


@pytest.mark.parametrize("condition", ["visible", "evicted", "different_layer", "outside", "clipped", "low"])
def test_moving_fill_can_keep_a_visible_previous_branch_without_fetching_it(rig, condition, monkeypatch):
    from autoortho.photogrammetry import builder as module
    builder, pick = rig
    data = builder.source
    first = Job(1, pick, 18, 2048, FLAT, max_level=20, focus=(9, 11),
                preview=(9, 11), reassess=True)
    before = build(builder, first)
    layer, children = before.catalog.branches[11]
    if condition == "evicted":
        del data.nodes[children[-1], 0, CELL]
    if condition == "different_layer":
        before.catalog.branches[11] = replace(layer, epoch=layer.epoch+1), children
    camera = replace(VIEW, heading=180.) if condition == "outside" else VIEW
    job = replace(first, focus=(9, 10), camera=camera, cached=before.row.asset, previous=before.applied,
                  preview=(), promotion=before.catalog, expand=True, resuming=condition == "low")
    convert = module.convert
    attempts = []

    def check(*args, **kwargs):
        attempts.append(len(kwargs["groups"]))
        if condition == "clipped" and attempts[-1] > 8:
            raise scenery.ClippedReplacement([11])
        return convert(*args, **kwargs)

    monkeypatch.setattr(module, "convert", check)
    after = build(builder, job)
    assert set(after.applied) == {9, 10}
    assert after.retained_branches == ((11,) if condition == "visible" else ())
    assert attempts == ([12, 8] if condition == "clipped" else [after.children])
    assert after.children == (12 if condition == "visible" else 8)
    assert data.count(19) == 12 and max(data.fetched.values()) == 1
    assert builder.store.verify(after.row.asset)


@pytest.mark.usefixtures("whole_cells")
@pytest.mark.parametrize("case", ["large", "tiny", "moving", "denied", "pressure", "busy", "cooldown",
                                  "veto", "stale", "ready", "corridor"])
def test_stopping_pan_can_probe_one_large_hole_without_starting_a_download(case):
    from queue import Queue
    from unittest.mock import Mock
    from autoortho.photogrammetry.adaptive import Governor

    demand = Demand(False)
    demand.update(DISTRICT, CUSTOM, 10.)
    pick = next(iter(demand.picks.values()))
    if case == "tiny":
        pick = replace(pick, share=.039)
    demand.picks = {pick.key: pick}
    demand.planner.forecasting = case == "corridor"
    gov = Governor()
    gov.state, gov.level = "normal", int(case == "pressure")
    gate = NS(starts_paused=True, clear=lambda *a, ignore_turn=False: (
        "network" not in a or (ignore_turn and case != "veto")))
    jobs = Queue()
    tx = NS(until=11. if case == "cooldown" else 0.)
    s = NS(guard="", gate=gate, job=None, probe=None, rank_after=0., _ask_terrain=Mock(), start=0.,
           persistent=None,
           view=replace(DISTRICT, used_mb=400 if case == "busy" else 0), graphics=512, governor=gov,
           builder=NS(jobs=jobs, transport=tx), synthetic=False, denied="denied" if case == "denied" else "",
           demand=demand, max_test_cells=0, cache={}, generation=1, await_publish={}, turn_origin=VIEW,
           turn_at=10., last_view=10. if case in ("moving", "stale") else 10.25, probe_id=0,
           serial=0, ahead_probes={}, fill_count=-1, fill_at=0., _land=lambda now: None, upcoming=(), sides={},
           _groundless=lambda key, now: False,
           _want_terrain=lambda *args: Session._want_terrain(s, *args),
           terrain={pick.key: object()} if case == "ready" else {}, state=None, _queued=lambda: 0)
    Session._schedule(s, 10.1 if case == "moving" else 10.3)
    assert jobs.empty() and gate.starts_paused
    if case == "large":
        assert s.probe == (pick, 16, 10.3) and s.probe_id == 1
        s._ask_terrain.assert_called_once()
        Session._schedule(s, 10.4)
        assert s.probe_id == 1 and jobs.empty()
    else:
        assert s.probe is None
        s._ask_terrain.assert_not_called()


@pytest.mark.parametrize("case", ["same", "close", "different", "missing", "layer", "clipped", "budget"])
def test_pullback_fills_around_the_previous_streets_in_one_conversion(rig, monkeypatch, case):
    from autoortho.photogrammetry import builder as module
    builder, pick = rig
    data = builder.source
    first = Job(1, pick, 18, 2048, FLAT, max_level=20, focus=(9, 11), preview=(9, 11), reassess=True)
    initial = build(builder, first)
    focus = (9, 11, 1, 2, 3, 4)
    votes = tuple((k, q) for q in range(4) for k in (1, 2, 3, 4))
    sight = Sight(VIEW, focus, (), 100, quadrants=votes)
    wide = replace(first, focus=focus, cached=initial.row.asset, previous=initial.applied,
                   preview=focus, promotion=initial.catalog, expand=True, survey=sight)
    shown = build(builder, wide)
    assert shown.children == 16 and len(shown.adjacent) == 8
    parent, children = shown.catalog.branches[2]
    if case == "missing":
        data.nodes.pop((children[0], 0, CELL))
    if case == "layer":
        shown.catalog.branches[2] = replace(parent, epoch=parent.epoch+1), children
    focused = (9, 5, 2) if case == "different" else (9, 1, 5)
    # Up close, a camera that moves on has no survey to pick them again.
    job = replace(wide, pick=replace(pick, distance=200. if case == "close" else 550.), focus=focused, camera=VIEW, preview=(),
                  cached=shown.row.asset, promotion=shown.catalog, previous=shown.applied, survey=None,
                  window_adjacent=shown.adjacent)
    convert = module.convert
    attempts = []

    def checked(*args, **kw):
        attempts.append(len(kw["groups"]))
        if case == "clipped":
            raise scenery.ClippedReplacement([2])
        if case == "budget":
            raise r.Unavailable("atlas full")
        return convert(*args, **kw)

    monkeypatch.setattr(module, "convert", checked)
    if case in ("clipped", "budget"):
        with pytest.raises(module.NoRefinement):
            build(builder, job)
        assert attempts == [16] and builder.store.verify(shown.row.asset)
        return
    after = build(builder, job)
    assert not after.catalog.preview and after.row.asset != shown.row.asset
    assert builder.store.verify(after.row.asset)
    assert data.count(18) == 16
    if case in ("same", "close"):
        assert after.applied == shown.applied and set(after.adjacent) == set(shown.adjacent)
        assert after.children == 16 and data.count(19) == 16
        assert attempts == [16]
    else:
        assert after.applied == focused[:2] and after.children <= 12
        assert data.count(19) == (20 if case == "different" else 18)
    assert max(data.fetched.values()) == 1


@pytest.mark.parametrize("case", ["dense", "sparse", "sliver", "absent", "invalid", "close", "large"])
def test_distant_local_priority_accounts_for_sparse_geometry_without_relaxing_limits(case, by_camera):
    d = Demand(False)
    d.update(DISTRICT, CUSTOM, 0.)
    a, b = list(d.picks.values())[:2]
    a = replace(a, share=.001 if case == "sliver" else .02 if case == "large" else .006,
                distance=800 if case == "close" else 1550, level=18, score=1000.)
    b = replace(b, share=.004, distance=1800., level=18, score=1500.)
    d.picks = {p.key: p for p in (a, b)}
    cache = {(a.key, 18): b"a", (b.key, 18): b"b"}
    records = {b"a": NS(row=NS(triangles=9000 if case in ("dense", "sliver") else 750),
                         valid=case != "invalid"), b"b": NS(row=NS(triangles=9000), valid=True)}
    if case == "absent":
        del records[b"a"]
    wanted = [b, a] if case in ("sliver", "sparse") else [a, b]
    assert d.rank(10., 512, 0, cached_only=cache, records=records) == [(p, 18) for p in wanted]
    assert d.rank(10., 512, 0, records=records) == [(a, 16), (b, 16)]
    assert not d.rank(10., 512, 0, True, cached_only=cache, records=records)
    assert not d.rank(10., 128, 110, cached_only=cache, records=records)
    d.no_room.add((a.key, 18))
    assert d.rank(10., 512, 0, cached_only=cache, records=records) == [(b, 18)]


@pytest.mark.parametrize("count,fault", [(1, ""), (2, ""), (3, ""), (2, "clip"), (2, "atlas"), (2, "deny")])
def test_short_preview_can_reassign_unused_l20_slots_without_losing_the_original_choices(
        rig, monkeypatch, count, fault):
    from autoortho.photogrammetry import builder as module
    builder, pick = rig
    data = builder.source
    first = Job(1, pick, 18, 2048, FLAT, max_level=20, focus=(9, 11), preview=(9,),
                deep_target=(9, 0), deep_plan=tuple((0, i) for i in range(count)),
                reassess=True, camera=VIEW)
    old = build(builder, first)
    assert old.deep == count
    choices = ((9, 1, 2), (11, 2, 0), (9, 1, 3), (11, 2, 1), (9, 2, 0))
    sight = Sight(VIEW, first.focus, old.deep_target, 100, neighbours=choices)
    job = replace(first, cached=old.row.asset, previous=old.applied, previous_leaves=old.deep_applied,
                  previous_deep=old.deep_target, deep_plan=(), preview=(), survey=sight,
                  promotion=old.catalog, expand=True)
    convert, original = module.convert, data.child_batch
    attempts, batch = [], []

    def inspect(*args, **kw):
        extra = set(kw["groups"]) & set(choices)
        attempts.append(extra)
        if fault and len(extra) > 2:
            if fault == "clip":
                raise scenery.ClippedReplacement([kw["groups"].index(choices[2])])
            raise r.Unavailable("atlas full")
        return convert(*args, **kw)

    def receive(cell, base, branches, check, **kw):
        if all(isinstance(k, tuple) for k in branches):
            batch.append(sum(len(b.children) for b in branches.values()))
            if fault == "deny":
                raise r.Denied("closed")
        return original(cell, base, branches, check, **kw)

    monkeypatch.setattr(module, "convert", inspect)
    monkeypatch.setattr(data, "child_batch", receive)
    if fault == "deny":
        with pytest.raises(r.Denied):
            build(builder, job)
        assert not attempts and len(batch) == 1 and builder.store.verify(old.row.asset)
        return
    result = build(builder, job)
    added = min(4, 6-count)
    assert batch == [added] and data.count(20) == count+added
    assert attempts == [set(choices[:added])] + ([set(choices[:2])] if fault else [])
    assert set(result.adjacent_leaves) == attempts[-1] and set(old.deep_applied) <= set(result.deep_applied)
    assert result.deep <= 6 and result.row.texture == old.row.texture
    assert max(data.fetched.values()) == 1 and builder.store.verify(result.row.asset)
