"""Study selective depth with generated packets only. Never starts a provider."""
from contextlib import closing
from dataclasses import replace
import os
import time
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho.photogrammetry import rocktree as r, scenery
from autoortho.photogrammetry import planner
from autoortho.photogrammetry.options import Options
from autoortho.tests.photo_curl import local_server
from autoortho.tests.test_photogrammetry_refinement import (
    CELL, FLAT, CUSTOM, VIEW, Builder, District, Job, Outcome, Session, State, Store, assert_atlas, packet,
)


class DeepDistrict(District):
    def _decode(self, node, mask, cell, check, **kwargs):
        kwargs["retain_octants"] = len(node.path) >= 18
        return super()._decode(node, mask, cell, check, **kwargs)


def branch_study():
    """Descend one child at a time, preserving every uncovered sibling."""
    source = DeepDistrict()
    branch = r.Refinement((9,))
    parts = source.pieces(CELL, 18, refinement=branch)
    original = len(parts)
    new = 0
    rows = []
    for depth in range(18, 23):
        if depth > 18:
            parts, added, children = source.refine(CELL, parts, branch, lambda: None)
            assert added == children == 4
            new = len(parts) - original + 1
            # A real walk past level 20 needs another metadata page. Build
            # the next page in memory. Never expand the live source depth.
            child = branch.children[0]
            branch = replace(branch, parent=child, start=len(parts)-4, stop=len(parts)-3,
                             children=tuple(r.Node(child.path+str(i), 1, 1, 0, 0) for i in range(4)))
        asset = scenery.convert(CELL, parts, FLAT, 2048, added=new, base_count=original)
        rows.append(dict(level=depth, packets=sum(source.fetched.values()), pieces=len(parts),
                         triangles=asset.triangles, obj=len(asset.obj), dds=len(asset.dds),
                         decoded=source.decoded, source_width_m=round(CELL.size[0]/2**(depth-16), 2),
                         area_fraction=1/4**(depth-16),
                         full_branch_pieces=original-1+4**(depth-18)))
        assert max(source.fetched.values()) == 1
    return rows


def test_one_deep_path_is_distinct_from_a_whole_branch():
    rows = branch_study()
    assert [r["packets"] for r in rows] == [21, 25, 29, 33, 37]
    assert [r["pieces"] for r in rows] == [16, 19, 22, 25, 28]
    assert len({r["dds"] for r in rows}) == 1
    assert rows[-1]["full_branch_pieces"] > r.MAX_PARTS
    assert rows[-1]["area_fraction"] == 1/4096
    assert all(row["decoded"] < r.GEOMETRY_BUDGET for row in rows)


class Streets(District):
    def _bulk(self, prefix, epoch):
        tree = super()._bulk(prefix, epoch)
        for path in list(tree):
            if len(path) == 19:
                tree[path] = replace(tree[path], flags=0)
                for i in range(4):
                    tree[path+str(i)] = r.Node(path+str(i), 1, 1, 0, 4)
        return tree

    def fetch(self, resource):
        suffix = resource.split("!1s")[1].split("!")[0][16:]
        self.fetched[suffix] += 1
        if len(suffix) == 4 and self.fault and suffix.endswith("1"):
            if isinstance(self.fault, Exception):
                raise self.fault
            return packet(self.cell, suffix, self.jpg, height=0)
        return packet(self.cell, suffix, self.jpg, walls=True)


@pytest.mark.parametrize("limit,fault,expected", [
    (19, None, 0), (20, None, 4), (20, "clipped", 3), (20, r.Missing("absent"), 0),
])
def test_selective_deep_upgrade_and_safe_fallback(tmp_path, limit, fault, expected):
    data = Streets(fault=fault)
    assert Options.read(dict(quality="custom", max_level=limit)).effective().max_level == limit
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **k: True))) as builder:
            builder.source = data
            builder._check = lambda *a: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            pick = planner.select(VIEW, CUSTOM)[0]
            job = Job(1, pick, 18, 2048, FLAT, focus=(9, 11), max_level=limit, reassess=True)
            old = Outcome(job)
            builder._build(job, old)
            assert old.branches == 2 and not old.deep and old.catalog
            assert old.samples[0].shape[0] == 6 and old.samples[0].shape[1] <= 256
            assert not old.samples[0].flags.writeable
            assert old.row.triangles == 176
            store.reconcile(State(0, 1, 1, {pick.key:old.row.asset}, {}, {}))
            new = replace(job, cached=old.row.asset, previous=old.applied, promotion=old.catalog,
                          deep_target=(9, 2))
            upgraded = Outcome(new)
            if expected:
                builder._build(new, upgraded)
                assert upgraded.deep == expected and upgraded.branches == 2
                assert upgraded.row.triangles == 176 + 6*expected
                assert upgraded.row.texture == old.row.texture
                assert_atlas(store, upgraded.row, 2796344)
                assert store.records[upgraded.row.asset].deep and store.verify(upgraded.row.asset)
            else:
                from autoortho.photogrammetry.builder import NoRefinement
                with pytest.raises(NoRefinement):
                    builder._build(new, upgraded)
            assert data.count(20) == (0 if limit == 19 else 2 if isinstance(fault, Exception) else 4)
            assert max(data.fetched.values()) == 1
            assert store.verify(old.row.asset)
            assert data.decoded + data.packet_bytes <= r.GEOMETRY_BUDGET


def test_close_wall_projects_even_when_its_ground_centre_is_offscreen():
    view = replace(VIEW, pitch=0, agl=25, width=2560, height=1440)
    pick = planner.select(view, CUSTOM)[0]
    samples = np.array([[9, 11], [1, 3], [0, 100], [-65, 65], [view.altitude]*2, [200, 500]], "f")
    focus, deep = planner.surface_targets(view, pick, samples, ())
    assert focus == (9,) and deep == (9, 1)
    assert planner.surface_targets(view, replace(pick, distance=500), samples, (3,)) == ((3,), ())
    assert planner.surface_targets(view, replace(pick, texture=1024), samples, ()) == ((), ())


@pytest.mark.usefixtures("whole_cells")
@pytest.mark.skipif(not os.environ.get("AO_TEST_PHOTO_PLUGIN"), reason="Needs the private SDK host")
def test_displayed_upgrade_reaches_level20_in_plugin(tmp_path, monkeypatch):
    from tools.photogrammetry.check_host import airport
    from tools.photogrammetry.host import Host
    from tools.photogrammetry.flight_report import summarize

    airport(tmp_path)
    data = Streets()
    monkeypatch.setenv("AO_PHOTOGRAMMETRY_TRACE", str(tmp_path))
    with (local_server(monkeypatch, data.response),
          closing(Session(tmp_path, (), max_test_cells=1)) as s, Host(tmp_path) as host):
        host.camera(lat=CELL.lat, lon=CELL.lon, agl=45, heading=0)
        s.options, s.graphics = replace(CUSTOM, max_level=20), 512
        start = time.monotonic()
        seq = 0
        while time.monotonic() - start < 12:
            host.step()
            if host.stats["pending"]:
                host.finish()
            seq += 1
            s.gate.apply(seq, time.monotonic(), {}, min(32768, s.gate.needed()))
            s.poll()
            if s.active_deep or s.errors:
                break
        status = s.status()
        assert s.active_deep == 1 and not s.errors, (status, data.fetched)
        assert s.active_refined == 1 and s.detail_promotions >= 1
        assert data.count(20) == 4 and max(data.fetched.values()) == 1
        assert s.gate.transferred <= s.gate.issued
        assert summarize([status])["peak_confirmed_deep"] == 1
        assert status["nearby_levels"][CELL.key] == 20
        assert status["first_deep_s"] >= status["first_level18_s"] > 0
        assert host.stats["instances"] == 1 and not host.stats["errors"]


def test_cold_recovery_spends_one_missing_packet_and_keeps_displayed_model(tmp_path):
    from autoortho.photogrammetry.builder import NoRefinement

    source = Streets()
    with closing(Session(tmp_path, ())) as s:
        s.options, s.view, s.graphics = CUSTOM, VIEW, 512
        s.demand.update(VIEW, CUSTOM, 0.)
        pick = next(iter(s.demand.picks.values()))
        key = pick.key
        s.store.reconcile(State(0, 1, 1, {}, {}, {}))
        s.builder._check = lambda *a: None
        s.builder._airports = lambda epoch: NS(mask=lambda cell: None)
        s.builder.source = source
        s.gate.clock = lambda: 1.
        s.gate.allow(True)
        s.gate.apply(1, 1., {}, 0)
        s.governor.state = "normal"
        base = Job(1, pick, 18, 2048, FLAT, reassess=True)
        old = Outcome(base)
        s.builder._build(base, old)
        s.demand.complete(old)
        s.terrain[key] = FLAT
        s.state = State(0, 1, 1, {key:old.row.asset}, {}, {})
        s.store.reconcile(s.state)
        s.cache[key, 18] = old.row.asset
        hist = s.demand.detail_history[key]
        focus = s._focus(pick)
        assert s._promotion([], 5) == pick
        node, mask = next((n, m) for n, m in old.catalog.work if len(n.path) == 18)
        source.decoded -= source.nodes.pop((node, mask, pick.cell))[1]
        warm = replace(base, cached=old.row.asset, promotion=old.pending_detail, focus=focus)
        with pytest.raises(NoRefinement):
            s.builder._build(warm, Outcome(warm))
        assert max(source.fetched.values()) == 1
        s.demand.pending_detail.clear()
        hist.cold = True
        assert s._promotion([], 6) is None
        assert s._promotion([], 6.7) == pick
        s.recovery_after = 10.
        assert s._promotion([], 7.) is None
        assert s._promotion([], 10.) == pick
        hist.recovered = True
        assert s._promotion([], 15.) is None
        recovered = replace(warm, recover=True)
        new = Outcome(recovered)
        s.builder._build(recovered, new)
        assert new.recovered and new.children
        assert [k for k, n in source.fetched.items() if n > 1] == [node.path[16:]]
        assert source.count(18) == 17
        assert s.store.verify(old.row.asset) and s.store.verify(new.row.asset)
        source.epoch += 1
        prior = source.fetched.copy()
        with pytest.raises(NoRefinement):
            s.builder._build(recovered, Outcome(recovered))
        assert source.fetched == prior


def test_history_cooldown_and_bound():
    from autoortho.photogrammetry.demand import DetailState

    hist = DetailState(b"x"*16, r.Refinement(()), None, (), ())
    for i in range(3):
        assert not hist.eligible((i,), i*4.)
        assert hist.eligible((i,), i*4.+1)
        hist.seen[(i,)] = i*4.+1
        assert not hist.eligible((i,), i*4.+2)
    assert not hist.eligible((4,), 20.)
    assert not hist.eligible((4,), 21.)
    assert hist.eligible((4,), 130.)


def test_distant_surface_does_not_promote_the_nearest_foreground_wall():
    view = replace(VIEW, pitch=0, agl=25, width=2560, height=1440)
    pick = planner.select(view, CUSTOM)[0]
    samples = np.array([[9, 11], [1, 3], [0, 30], [-500, -65], [view.altitude]*2, [200, 500]], "f")
    assert planner.surface_targets(view, pick, samples, (9,)) == ((9,), ())


def test_invalid_deep_fit_retains_displayed_level19(tmp_path, monkeypatch):
    from autoortho.photogrammetry import builder
    data = Streets()
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **k: True))) as b:
            b.source = data
            b._check = lambda *a: None
            b._airports = lambda epoch: NS(mask=lambda cell: None)
            job = Job(1, planner.select(VIEW, CUSTOM)[0], 18, 2048, FLAT, focus=(9,),
                      reassess=True, max_level=20)
            before = Outcome(job)
            b._build(job, before)
            old = before.row.asset
            store.reconcile(State(0, 1, 1, {job.pick.key:old}, {}, {}))
            convert = builder.convert
            def full(*args, **kwargs):
                if kwargs.get("deep"):
                    raise r.Unavailable("Insufficient atlas space for level 20")
                return convert(*args, **kwargs)
            monkeypatch.setattr(builder, "convert", full)
            job = replace(job, cached=old, promotion=before.catalog, previous=before.applied, deep_target=(9, 2))
            with pytest.raises(builder.NoRefinement):
                b._build(job, Outcome(job))
            assert len(store.records) == 1 and store.verify(old)
