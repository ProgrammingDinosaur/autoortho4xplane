"""Bounded local L21/L22 refinement and parent preservation, no external service."""
from contextlib import closing, contextmanager
from dataclasses import replace
import math
import time
from types import SimpleNamespace as NS

import numpy as np
import pytest
import shapely

from autoortho.photogrammetry import closeup, planner, rocktree as r, scenery, store
from autoortho.photogrammetry.rocktree import Deferred
from autoortho.photogrammetry.builder import NoRefinement
from autoortho.photogrammetry.visibility import Sight
from autoortho.tests.test_photogrammetry_depth import Streets
from autoortho.tests.test_photogrammetry_refinement import (
    CELL, FLAT, CUSTOM, VIEW, Builder, Job, Outcome, Session, State, Store, assert_atlas, packet,
)


class City(Streets):
    def __init__(self):
        super().__init__()
        self.pages = []

    def _bulk(self, prefix, epoch):
        if len(prefix) < 20:
            return {k: replace(node, flags=0) if len(k) == 20 else node
                    for k, node in super()._bulk(prefix, epoch).items()}
        assert len(prefix) == 20 and epoch == 1
        self.pages.append(prefix)
        if self.fault == "page":
            raise r.Denied("stop")
        if self.fault == "absent":
            return {}
        tree = {}
        for i in range(4):
            key = prefix + str(i)
            flags = 8 if self.fault == "empty" else 4 if self.fault == "terminal" else 0
            tree[key] = r.Node(key, 1, 1, 0, flags)
            for j in range(4):
                tree[key+str(j)] = r.Node(key+str(j), 1, 1, 0, 4)
        self.bulks[prefix, epoch] = tree
        return tree

    def fetch(self, path):
        suffix = path.split("!1s")[1].split("!")[0][16:]
        self.fetched[suffix] += 1
        if len(suffix) >= 5:
            if self.fault == "refused":
                raise r.Denied("stop")
            if self.fault == "cancelled":
                raise Deferred("cancel")
            if self.fault == "broken":
                return b"?"
            if self.fault == "gap":
                return packet(self.cell, suffix, self.jpg, height=0)
            if len(suffix) == 6 and self.fault == "inner":
                raise r.Missing("missing child")
        return packet(self.cell, suffix, self.jpg, walls=True)


def votes(view, cell, groups, terrain, mask, prior, level):
    # Exercise all slots and more than two pages. Projection has separate tests.
    return tuple((key, digit) for key in groups for digit in range(4))


@contextmanager
def prepared(tmp_path, monkeypatch, limit=22):
    monkeypatch.setattr(closeup, "targets", votes)
    mock = NS(clear=lambda *a, **kw: True)
    source = City()
    with closing(Store(tmp_path, 1 << 30)) as db:
        db.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), db, mock)) as builder:
            builder.source = source
            builder._check = lambda *a: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            pick = planner.select(VIEW, CUSTOM)[0]
            first = Job(1, pick, 18, 2048, FLAT, focus=(9, 11), max_level=limit,
                        reassess=True, deep_target=(9, 2), camera=VIEW)
            old = Outcome(first)
            builder._build(first, old)
            assert old.deep == 4 and old.catalog and not old.fine_applied and not source.pages
            db.reconcile(State(0, 1, 1, {pick.key: old.row.asset}, {}, {}))
            upgrade = replace(first, cached=old.row.asset, previous=old.applied, promotion=old.catalog,
                              previous_deep=old.deep_target, previous_leaves=old.deep_applied, closeup=True)
            yield builder, source, old, upgrade
            assert db.verify(old.row.asset)
            assert max(source.fetched.values()) == 1
            assert source.decoded + source.packet_bytes <= r.GEOMETRY_BUDGET


@pytest.mark.parametrize("limit,fault,level", [
    (21, None, 21), (22, None, 22), (22, "terminal", 21), (22, "inner", 21),
])
def test_warm_parents_budget_and_atomic_replacement(tmp_path, monkeypatch, limit, fault, level):
    with prepared(tmp_path, monkeypatch, limit) as (builder, source, old, job):
        source.fault = fault
        result = Outcome(job)
        builder._build(job, result)
        assert result.fine_checked or fault == "inner"
        assert len(set(source.pages)) == len(source.pages) == 2
        assert source.count(21) == 8 and source.count(22) <= 4
        assert set(result.deep_applied) == set(old.deep_applied)
        assert max(map(len, result.fine_applied)) == level-17
        assert result.row.texture == old.row.texture
        assert_atlas(builder.store, result.row, 2796344)
        assert result.row.asset != old.row.asset
        assert builder.store.records[result.row.asset].displayed_level == level
        assert builder.store.verify(result.row.asset)
        assert not builder.detail_target and not builder.leaf_target


@pytest.mark.parametrize("fault", [
    "page", "absent", "empty", "refused", "cancelled", "broken", "gap", "expired",
    "changed", "base", "branch", "leaf", "pressure", "turn", "budget", "disabled",
])
def test_close_view_must_preserve_the_old_display(tmp_path, monkeypatch, fault):
    with prepared(tmp_path, monkeypatch) as (builder, source, old, job):
        source.fault = fault
        if fault == "expired":
            source.expires = 0
        elif fault == "changed":
            source.epoch += 1
        elif fault in {"base", "branch", "leaf"}:
            depth = {"base": 18, "branch": 19, "leaf": 20}[fault]
            source.nodes.pop(next(key for key in source.nodes if len(key[0].path) == depth))
        elif fault == "pressure":
            builder.gate.clear = lambda *a, **k: False
        elif fault == "turn":
            def moving(*args):
                job.camera = replace(VIEW, heading=180)
                return votes(*args)
            monkeypatch.setattr(closeup, "targets", moving)
        elif fault == "budget":
            monkeypatch.setattr(r, "MAX_PARTS", 28)
        elif fault == "disabled":
            job.max_level = 20
        error = (r.Denied if fault in {"refused", "page"} else
                 Deferred if fault == "cancelled" else NoRefinement)
        with pytest.raises(error):
            builder._build(job, Outcome(job))
        assert not builder.detail_target and not builder.leaf_target
        assert list(builder.store.records) == [old.row.asset]
        if fault in {"expired", "changed", "base", "branch", "leaf", "turn", "pressure", "budget", "disabled"}:
            assert not source.pages and not source.count(21)



def test_one_hot_source_face_and_coverage_guards(monkeypatch):
    xyz = np.array([[0., 12., -20.], [0., 13., -20.], [1., 13., -20.]])
    item = r.Piece(xyz, np.zeros((3, 2)), np.array([[0, 1, 2]]), b"",
                   np.array([1 << 6], np.uint8), level=20)
    key = (0, 1, 2)
    other = replace(item, octants=np.array([1 << 5], np.uint8))
    groups = {key: (None, [item, other])}
    hits = np.tile(xyz[1], (24, 1))
    which = np.repeat([1, 0], [18, 6])
    spans = np.full(24, 1536.)
    radius = np.full(24, .1)
    monkeypatch.setattr(closeup, "project", lambda *args: (hits, which, spans, radius))
    prior = bytes([60]*225)

    def rank(view=VIEW, terrain=FLAT, mask=None, level=21):
        return closeup.targets(view, CELL, groups, terrain, mask, prior, level)

    assert not rank()  # Source wall is below terrain in the projected sample.
    hits[:, 1] += 6
    assert rank() == ((key, 5), (key, 6))
    assert not rank(level=22)
    spans[:] = 2200
    assert rank(level=22) == ((key, 5), (key, 6))
    assert not rank(mask=shapely.box(-1, -22, 1, -18))
    assert not rank(terrain=replace(FLAT, water=1))
    for v in (None, replace(VIEW, width=0), replace(VIEW, height=0), replace(VIEW, agl=-1)):
        assert not rank(view=v)
    radius[:17] = 1
    assert not rank()
    radius[:] = 0.
    other.octants[:] = 3
    item.octants[:] = 0
    assert not rank()
    # Do not apply fit corrections to the retained geometry.
    np.testing.assert_array_equal(xyz[:, 1], [12., 13., 13.])


def test_stable_closeup_uses_warm_history_once_and_obeys_pressure(tmp_path):
    from autoortho.photogrammetry.demand import DetailState
    with closing(Session(tmp_path, ())) as s:
        s.options, s.view, s.graphics = replace(CUSTOM, max_level=22), VIEW, 512
        s.demand.update(VIEW, s.options, 0.)
        pick = next(iter(s.demand.picks.values()))
        key = pick.key
        asset = b"k"*16
        s.demand.validated.add(key)
        hist = DetailState(asset, r.Refinement((9,), deeper={(9, 2): ()}), np.empty((6, 0)), (9,), (9, 2),
                           settled=VIEW, leaves=((9, 2, 0),), sight=Sight(VIEW, (9,), (9, 2), 16, reach=22))
        hist.projection = VIEW, pick, (9,), (9, 2)
        hist.projected_level = 22
        s.demand.detail_history[key] = hist
        s.demand.ready[key] = NS(asset=asset, level=18)
        s.cache[key, 18] = asset
        s.state = State(1, 1, 1, {key:asset}, {}, {})
        s.gate.clock = lambda: 1.
        s.gate.allow(True)
        s.gate.apply(1, 1., {}, 0)
        s.governor.state = "normal"
        s.terrain[key] = FLAT
        assert s._promotion([], 10) is None
        assert s._promotion([], 10.4) is None
        assert s._promotion([], 11) is pick
        hist.cold = True
        assert s._promotion([], 12) is None
        hist.cold = False
        s.view = replace(VIEW, pending=1)
        assert s._promotion([], 13) is None
        s.view = VIEW
        s.terrain[key] = replace(FLAT, water=1)
        assert s._promotion([], 14) is None
        s.terrain[key] = FLAT
        hist.seen[hist.candidate] = 14
        assert s._promotion([], 15) is None
        assert s._promotion([], 114) is None
        hist.fine_level = 22
        assert s._promotion([], 150) is None


@pytest.mark.parametrize("l20,l21,l22,expected", [
    (0, 1, 0, 0), (1, 1, 0, 21), (1, 8, 4, 22), (1, True, 2, 0), (1, 9, 1, 0),
    (1, 4, 5, 0), (1, 1, False, 0), (True, 1, 1, 0), ("?", 1, 2, 0),
])
def test_closeup_manifest_needs_valid_counts(l20, l21, l22, expected):
    assert store._fine(dict(level20_children=l20, level21_children=l21, level22_children=l22)) == expected


@pytest.mark.parametrize("missing", [None, "page", "mesh", "terminal", "declined", "fit"])
def test_l21_revisit_needs_only_new_visible_l22_children(tmp_path, monkeypatch, missing):
    with prepared(tmp_path, monkeypatch) as (builder, source, old, job):
        monkeypatch.setattr(closeup, "targets", lambda *a: () if a[-1] == 22 else votes(*a))
        middle = Outcome(job)
        if missing == "terminal":
            source.fault = "terminal"
        builder._build(job, middle)
        parents = middle.fine_applied
        assert middle.checked_level == 21 and len(parents) == 8 and not source.count(22)
        builder.store.reconcile(State(0, 1, 1, {job.pick.key: middle.row.asset}, {}, {}))
        next_job = replace(job, previous_fine=parents, cached=middle.row.asset,
                           previous=middle.applied, previous_leaves=middle.deep_applied,
                           previous_deep=middle.deep_target, promotion=middle.catalog)
        final = Outcome(next_job)
        if missing == "page":
            source.bulks.clear()
        elif missing == "mesh":
            del source.nodes[next(k for k in source.nodes if len(k[0].path) == 21)]
        elif missing == "fit":
            source.fault = "gap"
        if missing != "declined":
            monkeypatch.setattr(closeup, "targets", votes)
        if missing:
            with pytest.raises(NoRefinement):
                builder._build(next_job, final)
            if missing != "fit":
                assert not source.count(22)
        else:
            builder._build(next_job, final)
            assert set(parents) == {x[:4] for x in final.fine_applied}
            assert source.count(22) == 4 and final.checked_level == 22
            assert builder.store.records[final.row.asset].displayed_level == 22
        assert builder.store.verify(middle.row.asset)
        assert source.count(21) == 8 and len(source.pages) == 2


def test_same_warm_wall_crosses_two_thresholds_after_first_conversion(tmp_path):
    from autoortho.photogrammetry.demand import DetailState
    view = replace(VIEW, pitch=0., agl=25., width=1920, height=1080)
    with closing(Session(tmp_path, ())) as s:
        s.options, s.view, s.graphics = replace(CUSTOM, max_level=22), view, 512
        s.demand.update(view, s.options, 0.)
        pick = next(iter(s.demand.picks.values()))
        assert pick.cell == CELL
        key, asset = pick.key, b"k"*16
        s.demand.validated.add(key)
        # A single wall sample at 100 m. Recalculate reach with FOV, even
        # when both L19 and L20 stay centred on the same footprint.
        samples = np.array([[9], [2], [0], [-100], [view.altitude], [120]], "f")
        hist = DetailState(asset, r.Refinement((9,), deeper={(9, 2): ()}), samples, (9,), (9, 2),
                           settled=view, leaves=((9, 2, 0),), sight=Sight(view, (9,), (9, 2), 16))
        s.demand.detail_history[key] = hist
        s.demand.ready[key] = NS(asset=asset, level=18)
        s.cache[key, 18] = asset
        s.state = State(1, 1, 1, {key: asset}, {}, {})
        s.gate.clock = lambda: 1.
        s.gate.allow(True)
        s.gate.apply(1, 1., {}, 0)
        s.governor.state = "normal"
        s.terrain[key] = FLAT
        assert s._promotion([], 10) is None and s._promotion([], 11) is None
        for now, span, level in [(15, 1720, 21), (20, 2150, 22)]:
            half = min(CELL.size)*1920/(8*span*100)
            s.view = replace(view, fov=math.degrees(2*math.atan(half)))
            assert s._promotion([], now) is None
            assert hist.projected_level == level
            assert s._promotion([], now+.7) is pick
            assert hist.candidate == ("close", (9, 2), level)
            hist.seen[hist.candidate] = now+1
            hist.fine_level = level
            assert s._promotion([], now+2) is None
            assert s._promotion([], now+3) is None
        s.view = view
        assert s._promotion([], 30) is None
        assert s._promotion([], 31) is None
        assert hist.projected_level == 20



def test_only_a_successful_pass_on_an_idle_link_skips_the_pause():
    from autoortho.photogrammetry.demand import DetailState

    def state(**kw):
        h = DetailState(b"x"*16, None, None, (5,), (5, 1), next_try=13., **kw)
        assert not h.eligible(("close", (5, 1), 21), 10., idle=True)  # The target must settle first.
        return h

    target = "close", (5, 1), 21
    assert state(advanced=True).eligible(target, 10.7, idle=True)
    assert not state(advanced=True).eligible(target, 10.7)
    assert not state().eligible(target, 10.7, idle=True)
    assert state().eligible(target, 13.)
    done = state(advanced=True)
    done.seen[target] = 10.
    assert not done.eligible(target, 10.7, idle=True)


@pytest.mark.parametrize("reason", ["view", "normal", "stale", "recovery"])
def test_interrupted_reassessment_still_counts_and_requires_settling(tmp_path, reason):
    from autoortho.photogrammetry.demand import DetailState
    with closing(Session(tmp_path, ())) as s:
        s.options, s.view, s.graphics = CUSTOM, VIEW, 512
        s.demand.update(VIEW, s.options, 0.)
        pick = next(iter(s.demand.picks.values()))
        sig, other = ((9, 11), (9, 2)), ("fill",)
        asset, old = b"a"*16, b"b"*16
        plan = r.Refinement((9,), deeper={(9, 2): ()})
        now = time.monotonic()
        h = DetailState(asset, plan, None, (9,), (), {sig: now, other: now}, sig, now-2, now+3)
        s.demand.detail_history[pick.key] = h
        s.job = Job(s.generation, pick, 18, 2048, FLAT, promotion=plan, recover=reason == "recovery",
                    cached=old if reason == "stale" else asset, interrupted=reason != "normal")
        s.builder.results.put(Outcome(s.job, error="NoRefinement", why="Retained displayed detail"))
        s._collect()
        assert len(h.seen) == 2 and other in h.seen
        assert not h.eligible(sig, now+2.9)
        assert not h.eligible(sig, now+3.1)
        if reason == "view":
            assert h.eligible(sig, now+4)
            h.seen[sig] = now+4
            h.interrupted(now+4.2)
            assert not h.eligible(sig, now+10) and not h.eligible((1,), now+11)
            assert not h.eligible((1,), now+12)
            assert h.eligible((1,), now+125)
        else:
            assert not h.eligible(sig, now+10)


def test_first_hit_positions_expire_when_the_building_leaves_the_view(monkeypatch):
    from autoortho.photogrammetry import visibility
    view = replace(VIEW, pitch=0., agl=25., altitude=40., width=2560)
    hit = np.tile([.5, 25., -75.], (320, 1))
    patch = NS(xyz=hit[:3], faces=np.array([[0, 1, 2]]), level=22)
    projection = hit, np.zeros(len(hit), int), np.full(len(hit), 2200.), np.zeros(len(hit))
    monkeypatch.setattr(visibility, "project", lambda *args: projection)
    sight = visibility.sight(view, CELL, [patch], FLAT, 15.)
    assert sight.detail.nbytes == 768 and not sight.detail.flags.writeable
    assert not np.shares_memory(hit, sight.detail)
    assert sight.tracked_level(view, CELL) == 22
    assert sight.tracked_level(replace(view, fov=40.), CELL) == 22
    for delta in [dict(heading=110.), dict(pitch=33.), dict(altitude=91.),
                  dict(lat=view.lat+.001), dict(epoch=12), dict(width=0),
                  dict(heading=21., fov=20.), dict(agl=-1.)]:
        assert not sight.tracked_level(replace(view, **delta), CELL)
    patch.level = 20
    assert visibility.sight(view, CELL, [patch], FLAT, 15.).detail is None


def test_the_page_says_what_automatic_session_storage_means_here(qt_app, tmp_path, monkeypatch):
    from autoortho.ui.widgets import photogrammetry as page
    disk = NS(free=100 << 30)
    monkeypatch.setattr(page.shutil, "disk_usage", lambda path: disk)
    widget = page.PhotoSettings(dict(enabled=True), lambda: tmp_path, lambda: False)
    try:
        assert "session storage is 20 GiB" in widget.description.text()
        disk.free = 0
        widget.refresh_path()
        assert "session storage is 8 GiB" in widget.description.text()
        widget.storage.setValue(12)  # The field itself shows a chosen value.
        assert "session storage" not in widget.description.text()
        widget.storage.setValue(0)
        def unreadable(path):
            raise OSError("no such drive")
        monkeypatch.setattr(page.shutil, "disk_usage", unreadable)
        widget.refresh_path()
        assert "session storage" not in widget.description.text() and "km out" in widget.description.text()
    finally:
        widget.close()
        widget.deleteLater()


def test_custom_detail_setting_and_confirmed_level_counts(qt_app, tmp_path, monkeypatch):
    from autoortho.photogrammetry import supervisor
    from autoortho.ui.widgets.photogrammetry import PhotoSettings
    from tools.photogrammetry.flight_report import summarize
    info = dict(protocol=1, message="Showing 3D scenery", linked=True, source="Google Earth",
                active=12, active_refined=9, active_deep=7, active_l21=4, active_l22=2,
                peak_confirmed_l21=6, peak_confirmed_l22=3, resumed_promotions=2,
                loading=1, load_failures=0, source_bytes=1024, disk_mb=30,
                protected_mb=10, graphics_mb=12, graphics_limit_mb=512, frame_over_50=0)
    monkeypatch.setattr(supervisor, "status", lambda: info)
    widget = PhotoSettings(dict(enabled=True, quality="custom", max_level=22), lambda: tmp_path, lambda: True)
    try:
        widget._plugin = "ready"
        widget._status()
        assert dict(widget.snapshot())["max_level"] == 22
        assert "rising to level 22" in widget.description.text()
        assert "512 to 1,024 MiB" in widget.description.text()
        widget.cells.setValue(50)
        assert "target of 50 areas" in widget.description.text()
        assert "grow" in widget.description.text() and "graphics memory" in widget.description.text()
        widget.graphics.setValue(15360)
        assert dict(widget.snapshot())["graphics_budget_mb"] == 15360
        assert "15,360 MiB" in widget.description.text()
        assert "target of 50 areas" in widget.description.text() and "At most" not in widget.description.text()
        assert "12 active" in widget.details.text()
        assert "9 at level 19+" in widget.details.text() and "7 at level 20+" in widget.details.text()
        assert "4 at level 21+" in widget.details.text() and "2 at level 22" in widget.details.text()
        widget.level.setCurrentText("21")
        assert dict(widget.snapshot())["max_level"] == 21
        widget.quality.setCurrentText("High")
        assert "Level 18 near" in widget.description.text()
        summary = summarize([info])
        assert summary["peak_confirmed_l22"] == 3 and summary["peak_confirmed_l21"] == 6
        assert summary["detail_selection"]["resumed_promotions"] == 2
    finally:
        widget.close()
        widget.deleteLater()
        qt_app.processEvents()
