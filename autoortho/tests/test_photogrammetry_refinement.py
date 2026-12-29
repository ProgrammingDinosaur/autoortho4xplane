"""Selective refinement on a generated, four-way tree. No provider access."""
from collections import Counter
from contextlib import closing
from dataclasses import replace
import math
import os
import time
from types import SimpleNamespace as NS

import numpy as np
import pytest

from tools.photogrammetry.packet_fixture import field, packet, var

from autoortho.tests.photo_curl import MockCurl, local_server

from autoortho.photogrammetry import geo, planner, rocktree as r, scenery
from autoortho.photogrammetry.builder import Builder, Job, Outcome
from autoortho.photogrammetry.fixtures import boxes
from autoortho.photogrammetry.options import Options
from autoortho.photogrammetry.protocol import State, View
from autoortho.photogrammetry.session import Session
from autoortho.photogrammetry.store import Store

CELL = geo.Cell.at(19.43544, -99.08530)
FLAT = scenery.Terrain((15.,) * 225)
CUSTOM = Options.read(dict(enabled=True, quality="custom", max_level=19)).effective()
VIEW = View(1, 1, 9, CELL.lat, CELL.lon, 165, 10, 150, 0, -12, 0, 70, 17,
            CELL.lat, CELL.lon, 150, 0, 0, 165, 1920, 1080, 0, 0, 0, 0, 0, 0, 0, 0)


class District(r.Source):
    """Only create metadata. Exercise the normal binary and geometry decoders."""

    def __init__(self, cell=CELL, *, children=(0, 1, 2, 3), fault=None):
        super().__init__(self.fetch)
        self.cell, self.path, self.children, self.fault = cell, cell.path(), children, fault
        self.jpg = boxes(cell, 16)[0].jpeg
        self.fetched = Counter()
        self.epoch = 1
        self.expires = math.inf

    def _bulk(self, prefix, epoch):
        tree = {self.path[:i]: r.Node(self.path[:i], 1, 1, 0, 8 if i < 16 else 0)
                for i in range(1, 17)}
        for i in range(4):
            d17 = self.path + str(i)
            tree[d17] = r.Node(d17, 1, 1, 0, 0)
            for j in range(4):
                d18 = d17 + str(j)
                tree[d18] = r.Node(d18, 1, 1, 0, 0)
                for k in self.children:
                    d19 = d18 + str(k)
                    tree[d19] = r.Node(d19, 1, 1, 0, 4)
        return tree

    def fetch(self, resource):
        assert resource.startswith("NodeData/")
        suffix = resource.split("!1s")[1].split("!")[0][16:]
        self.fetched[suffix] += 1
        if self.fault and len(suffix) == 3 and suffix.endswith("1"):
            if isinstance(self.fault, Exception):
                raise self.fault
            if self.fault == "malformed":
                return b"?"
            if self.fault == "collapsed":
                return packet(self.cell, suffix, self.jpg, collapsed=True)
            if self.fault == "clipped":
                return packet(self.cell, suffix, self.jpg, height=0)
        return packet(self.cell, suffix, self.jpg, layers=self.fault != "no masks")

    def response(self, request):
        """Synthesize wire bytes for a private transport. No external requests."""
        import gzip

        path = request.path.split("/rt/earth/", 1)[1]
        headers = {}
        if path.startswith("NodeData/"):
            body = self.fetch(path)
        else:
            if path == "PlanetoidMetadata":
                body = field(1, var(5*8) + var(1))
            else:
                assert path.startswith("BulkMetadata/")
                prefix = path.split("!1s")[1].split("!")[0]
                body = field(2, var(2*8) + var(1))
                for key, node in self._bulk(prefix, 1).items():
                    suffix = key.removeprefix(prefix)
                    if not key.startswith(prefix) or not 1 <= len(suffix) <= 4:
                        continue
                    code = node.flags
                    for octant in reversed(suffix):
                        code = (code << 3) | int(octant)
                    body += field(1, var(8) + var((code << 2) | (len(suffix)-1)))
            body = gzip.compress(body, mtime=0)
            headers["Content-Encoding"] = "gzip"
        headers["Content-Length"] = str(len(body))
        request.send_response(200)
        for key, value in headers.items():
            request.send_header(key, value)
        request.end_headers()
        request.wfile.write(body)

    def count(self, level):
        return sum(v for k, v in self.fetched.items() if len(k) == level-16)


def test_custom_only_and_screen_space_ranking():
    assert CUSTOM.max_level == 19
    assert Options.read(dict(quality="medium", max_level=19)).effective().max_level == 20
    targets = planner.select(VIEW, CUSTOM)
    assert targets == planner.select(VIEW, replace(CUSTOM, max_level=18))
    pick = targets[0]
    assert pick.cell == CELL and pick.level == 18
    north = planner.refinement_targets(VIEW, pick)
    south = planner.refinement_targets(replace(VIEW, heading=180), pick)
    assert north and south and not set(north) & set(south)
    assert all(code & 8 for code in north)
    assert all(not code & 8 for code in south)
    for change in (dict(agl=-1), dict(width=0), dict(height=0), dict(agl=1500), dict(pitch=70)):
        assert not planner.refinement_targets(replace(VIEW, **change), pick)
    for change in (dict(level=16), dict(texture=1024), dict(distance=800)):
        assert not planner.refinement_targets(VIEW, replace(pick, **change))


@pytest.mark.parametrize("children", [(0,), (0, 1, 2), (0, 1, 2, 3)])
def test_masks_keep_unreplaced_parent_faces_and_reuse_decoded_work(children):
    source = District(children=children)
    detail = r.Refinement((9, 0))
    base = source.pieces(CELL, 18, refinement=detail)
    assert len(base) == 16 and detail.parent.path.endswith("21")
    parent = base[detail.start]
    expected = np.array([1, 2, 4, 8], "u1").repeat(4)
    np.testing.assert_array_equal(parent.octants, expected)
    before = parent.faces.copy()
    changed, added, used = source.refine(CELL, base, detail, lambda: None)
    assert added == used == len(children)
    assert sum(len(p.faces) for p in changed) == 16*16 + 12*len(children)
    original = packet(CELL, "21", source.jpg)
    remaining = list(r.decode(original, sum(1 << i for i in children), CELL))
    if remaining:
        np.testing.assert_array_equal(changed[detail.start].faces, remaining[0].faces)
    np.testing.assert_array_equal(parent.faces, before)
    assert source.decoded + source.packet_bytes <= r.GEOMETRY_BUDGET
    assert source.count(19) == len(children)
    source.refine(CELL, base, detail, lambda: None)
    assert max(source.fetched.values()) == 1


@pytest.mark.parametrize("budget", ["MAX_PARTS", "MAX_TRIANGLES", "MAX_VERTICES", "MAX_CELL_JPEG"])
def test_optional_geometry_has_no_separate_allowance(monkeypatch, budget):
    source = District()
    detail = r.Refinement((1,))
    base = source.pieces(CELL, 18, refinement=detail)
    limit = dict(MAX_PARTS=len(base), MAX_TRIANGLES=sum(len(p.faces) for p in base),
                 MAX_VERTICES=sum(len(p.xyz) for p in base),
                 MAX_CELL_JPEG=sum(len(p.jpeg) for p in base))[budget]
    monkeypatch.setattr(r, budget, limit)
    with pytest.raises(r.Unavailable, match="budget"):
        source.refine(CELL, base, detail, lambda: None)
    assert source.count(19) == 0
    assert all(len(p.faces) == 16 for p in base)


def assert_atlas(store, row, day_bytes):
    folder = store.folder(row.asset)
    assert (folder/"texture.dds").stat().st_size == day_bytes
    lit = folder/"texture_LIT.dds"
    assert row.texture == day_bytes + (lit.stat().st_size if lit.exists() else 0)
    assert scenery.BC1_SIDES[row.texture] == scenery.DAY_SIDES[day_bytes]


def build_one(tmp_path, source, focus=(9,), *, mask=None, cancel=None):
    store = Store(tmp_path, 1 << 30)
    try:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *args, **kwargs: True))) as builder:
            builder.source = source
            builder._check = lambda *resources: None
            builder._airports = lambda epoch: NS(mask=lambda cell: mask)
            pick = planner.select(VIEW, CUSTOM)[0]
            job = Job(1, pick, 18, 2048, FLAT, focus=focus)
            if cancel:
                cancel(builder, job)
            result = Outcome(job)
            builder._build(job, result)
            rec = store.records[result.row.asset]
            assert store.verify(result.row.asset)
            assert rec.refined == bool(result.children)
            assert result.row.level == 18
            assert_atlas(store, result.row, 2796344)
            assert result.row.triangles == 128 + 6*result.children
            assert not builder.filtered
            return result, (rec.obj_hash, rec.dds_hash)
    finally:
        store.close()


@pytest.mark.parametrize("fault", [
    r.Missing("absent"), r.Retry("busy"), "malformed", "collapsed",
])
def test_failed_optional_child_publishes_identical_base(tmp_path, fault):
    original = District()
    _, expected = build_one(tmp_path, original, focus=())
    source = District(fault=fault)
    result, actual = build_one(tmp_path, source)
    assert actual == expected and not result.children
    fit_fallback = fault == "collapsed"
    assert result.refinement == ("fit fallback" if fit_fallback else "kept base")
    assert source.count(19) == (4 if fit_fallback else 2)
    assert max(source.fetched.values()) == 1 and source.refreshed == -math.inf


@pytest.mark.parametrize("fault", [r.Denied("declined"), r.Deferred("camera")])
def test_child_refusal_or_cancellation_propagates(tmp_path, fault):
    source = District(fault=fault)
    with pytest.raises(type(fault)):
        build_one(tmp_path, source)
    assert source.count(19) == 2


def test_refinement_reuses_ordinary_detailed_asset_identity_on_reload(tmp_path):
    source = District()
    outcome, _ = build_one(tmp_path, source)
    assert outcome.children == 4 and outcome.refinement == "refined"
    assert source.count(19) == 4
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {outcome.row.key: outcome.row.asset}, {}, {}))
        record = store.records[outcome.row.asset]
        assert record.refined and record.valid
        with closing(Builder(tmp_path, (), store, None)) as builder:
            builder._check = lambda *res: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            job = replace(outcome.job, cached=outcome.row.asset, cache_only=True, focus=())
            restored = Outcome(job)
            builder._build(job, restored)
            assert restored.reused and restored.row == outcome.row and not builder.transport


def test_lost_focus_or_pressure_keeps_the_base_before_any_child_download(tmp_path):
    def pressure(builder, job):
        builder.gate = NS(clear=lambda *res, **kwargs: False)

    def move(builder, job):
        original = builder.source.pieces

        def pieces(*args, **kwargs):
            parts = original(*args, **kwargs)
            job.focus = (0,)
            return parts

        builder.source.pieces = pieces

    for change in (pressure, move):
        source = District()
        outcome, _ = build_one(tmp_path, source, cancel=change)
        assert outcome.refinement == "kept base" or outcome.pending_detail is not None
        assert source.count(19) == 0


def test_no_finer_coverage_no_extra_reads(tmp_path):
    source = District(children=())
    outcome, _ = build_one(tmp_path, source)
    assert outcome.refinement == "no branch" and not source.count(19)


def test_custom_requires_both_frame_and_imagery_headroom(tmp_path):
    with closing(Session(tmp_path, ())) as s:
        s.view, s.options, s.graphics = VIEW, CUSTOM, 512
        pick = planner.select(VIEW, CUSTOM)[0]
        s.gate.clock = lambda: 1.
        s.gate.allow(True)
        s.gate.apply(1, 1., {}, 0)
        s.governor.state = "normal"
        assert s._focus(pick)
        s.options = replace(CUSTOM, max_level=18)
        assert not s._focus(pick)
        s.options = CUSTOM
        for i, resource in enumerate(("network", "cpu", "disk"), 2):
            s.gate.apply(i, 1., {resource: ["busy"]}, 0)
            assert not s._focus(pick)
        s.gate.apply(5, 1., {}, 0)
        s.view = replace(VIEW, used_mb=400)
        assert not s._focus(pick)
        s.view = VIEW
        s.governor.frames.append(47.)
        assert not s._focus(pick)
        s.governor.frames.clear()
        s.governor.state = "recovering"
        assert not s._focus(pick)


@pytest.mark.usefixtures("whole_cells")
@pytest.mark.skipif(not os.environ.get("AO_TEST_PHOTO_PLUGIN"), reason="Needs the private SDK host")
@pytest.mark.parametrize("level, reduced", [(18, False), (19, False), (19, True)])
def test_mixed_object_reaches_the_compiled_plugin(tmp_path, monkeypatch, level, reduced):
    from tools.photogrammetry.check_host import airport
    from tools.photogrammetry.host import Host
    from tools.photogrammetry.flight_report import summarize

    airport(tmp_path)
    data = District()
    with (local_server(monkeypatch, data.response) as calls,
          closing(Session(tmp_path, (), max_test_cells=1)) as s, Host(tmp_path) as host):
        host.camera(lat=CELL.lat, lon=CELL.lon, agl=150, heading=0)
        s.options, s.graphics = replace(CUSTOM, max_level=level), 512
        start = time.monotonic()
        seq = 0
        status = {}
        while time.monotonic() - start < 15:
            host.step()
            if host.stats["pending"]:
                host.finish()
            seq += 1
            grant = min(32768, s.gate.needed())
            s.gate.apply(seq, time.monotonic(), {}, grant)
            if reduced and s.view:
                # Constrain until the plugin acknowledges the 1,024 px base.
                s.governor.level = int(not s.first_level18)
                s.governor.live_pressure = bool(s.governor.level)
            s.poll()
            status = s.status()
            if reduced and not s.first_level18:
                assert not data.count(19)
            displayed = status["active_refined"] if level == 19 else status["first_level18_s"]
            if displayed or status["errors"] or status["refinement_fallbacks"]:
                break
            time.sleep(.01)
        expected = int(level == 19)
        # As text. pytest shortens a dictionary, and this one tells what it waits for.
        assert status["active_refined"] == expected and status["first_level18_s"] > 0, repr(
            (s.governor.state, s.governor.level, s.guard, s.gate.needed(), status))
        assert not status["errors"] and not status["load_failures"]
        assert host.stats["instances"] == 1 and not host.stats["errors"]
        if reduced:
            assert status["detail_reduced"] == status["detail_saved"] == status["detail_promotions"] == 1
            assert status["detail_pending"] == 0 and status["placements"] == 3
        assert status["multi_refined"] == expected
        assert data.count(19) == 8*expected and max(data.fetched.values()) == 1
        source, tx = s.builder.source, s.builder.transport
        assert len(calls) == tx.requests and len({addr for addr, _, _ in calls}) == 1
        assert tx.request_counts == {"PlanetoidMetadata": 1, "BulkMetadata": 5, "NodeData": 21+8*expected}
        assert status["gzip_responses"] == 6 and source.packet_hits == 1
        assert status["source_bytes"] == s.gate.transferred == tx.bytes <= s.gate.issued
        assert source.decoded + source.packet_bytes <= r.GEOMETRY_BUDGET
        report = summarize([status])
        assert report["request_handler"] == "curl-cffi"
        assert report["http_connections"] == 1 and report["http1_responses"] == tx.requests
        times = report["delivery"]
        http = times["http_read_s"] + times["http_open_s"]
        assert http > 0 and times["receive_local_s"] > 0
        assert times["receiving_s"] == pytest.approx(
            http + times["receive_wait_s"] + times["receive_local_s"], abs=.001)
        assert times["wait_credit_s"] > 0
        assert report["detail_selection"]["detail_reduced"] == int(reduced)
        assert report["peak_confirmed_active"] == 1
        assert report["peak_confirmed_refined"] == expected
        assert report["refined"] == report["peak_sampled_refined"] == expected
        if expected:
            assert report["first_refined_s"] >= report["first_level18_s"] > 0


@pytest.mark.parametrize("loss", ["evicted", "epoch", "expired", "terrain", "no focus", "protection", "storage"])
def test_late_attempt_never_refetches_a_cold_or_changed_base(tmp_path, loss):
    from autoortho.photogrammetry.builder import NoRefinement, ProtectionChanged

    source = District()

    def startup(builder, job):
        job.candidate = (9,)

    base, _ = build_one(tmp_path, source, focus=(), cancel=startup)
    assert base.pending_detail is not None and not source.count(19)
    before = source.fetched.copy()
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {base.row.key: base.row.asset}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **k: True))) as builder:
            builder.source = source
            builder._check = lambda *res: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            job = replace(base.job, cached=base.row.asset, promotion=base.pending_detail, focus=(9,))
            if loss == "evicted":
                source.nodes.popitem(last=False)
            elif loss == "epoch":
                source.epoch += 1
            elif loss == "expired":
                source.expires = 0
            elif loss == "terrain":
                job.terrain = scenery.Terrain((16.,) * 225)
            elif loss == "no focus":
                job.focus = ()
            elif loss == "protection":
                job.terrain = replace(FLAT, water=1)
            elif loss == "storage":
                store.limit = 56 << 20
            store.trim = lambda *args: pytest.fail("Optional detail tried to trim other cells")
            with pytest.raises(ProtectionChanged if loss == "protection" else NoRefinement):
                builder._build(job, Outcome(job))
            assert source.fetched == before and not builder.transport
            assert store.verify(base.row.asset) and len(store.records) == 1


def test_pending_detail_is_bounded_and_does_not_displace_nearby_coverage(tmp_path):
    with closing(Session(tmp_path, ())) as s:
        s.view, s.options, s.graphics = VIEW, CUSTOM, 512
        s.demand.update(VIEW, CUSTOM, 1.)
        pick = next(iter(s.demand.picks.values()))
        key = pick.key
        s.gate.clock = lambda: 1.
        s.gate.allow(True)
        s.gate.apply(1, 1., {}, 0)
        s.governor.state = "normal"
        focus = s._focus(pick)
        assert focus
        asset = b"x" * 16
        job = Job(1, pick, 18, 2048, FLAT)
        detail = r.Refinement(focus, rank=0)
        for i in range(10, -1, -1):
            row = NS(key=key+i, asset=asset, level=18)
            s.demand.complete(Outcome(job, row=row, pending_detail=detail, duration=2.))
        assert len(s.demand.pending_detail) == 8 and key+8 not in s.demand.pending_detail
        s.terrain[key] = FLAT
        s.cache[key, 18] = asset
        s.state = State(0, 1, 1, {}, {}, {})
        assert s._promotion([]) is None
        s.state.active[key] = asset
        assert s._promotion([(pick, 16)]) is None
        assert s._promotion([]) == pick
        s.view = replace(VIEW, pending=1)
        assert s._promotion([]) is None
        s.view = VIEW
        s.await_publish[key] = asset
        assert s._promotion([]) is None
        s.await_publish.clear()
        s.options = replace(CUSTOM, max_level=18)
        assert s._promotion([]) is None
        s.demand.invalidate()
        assert not s.demand.pending_detail


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.usefixtures("by_camera")
def test_held_child_rechecks_its_own_footprint_before_opening(tmp_path, reverse):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from unittest.mock import patch
    import httpx

    with closing(Session(tmp_path, ())) as s:
        s.options, s.graphics = CUSTOM, 512
        s.governor.state = "normal"
        gate = s.gate
        gate.allow(True)
        gate.clock = lambda: 1.
        gate.apply(1, 1., {}, 65536)

        def see(seq, heading):
            now = seq/4
            v = replace(VIEW, seq=seq, heading=heading)
            assert s._new_view(v, ("127.0.0.1", 42351), now)
            s.governor.state = "normal"
            s.demand.update(v, CUSTOM, now)
            s._review_work(now)

        see(1, 0)
        pick = next(p for p in s.demand.picks.values() if p.cell == CELL)
        focus = s._focus(pick)
        assert focus
        s.builder.stage = "receiving"
        s.job = s.builder.current = Job(1, pick, 18, 2048, FLAT, focus=focus, candidate=focus)
        s.builder.detail_target = focus[0]
        s.builder.transport = tx = r.Transport(s.builder._read, gate.receive, MockCurl(
            lambda req: httpx.Response(200, stream=httpx.ByteStream(b"ok"), headers={"Content-Length": "2"})))
        waiting = Event()
        original = gate.lock.wait

        def wait(timeout):
            waiting.set()
            return original(timeout)

        see(2, 180)
        assert gate.starts_paused
        with patch.object(gate.lock, "wait", wait), ThreadPoolExecutor(1) as pool:
            future = pool.submit(tx, "NodeData/pb=!1")
            try:
                assert waiting.wait(2) and not gate.needed()
                if reverse:
                    see(3, 0)
                    assert future.result(timeout=2) == b"ok" and tx.requests == 1
                else:
                    see(3, 180)
                    assert not future.done()
                    see(4, 180)
                    with pytest.raises(r.Unavailable, match="left the view"):
                        future.result(timeout=2)
                    assert tx.requests == gate.transferred == 0
                assert not s.job.cancel.is_set() and not gate.starts_paused
            finally:
                s._cancel()


@pytest.mark.parametrize("loss", ["warm", "evicted", "expired", "missing", "no branch", "offscreen"])
def test_reduced_texture_only_defers_a_projected_target(tmp_path, loss):
    from autoortho.photogrammetry.builder import NoRefinement

    class CountWalks(District):
        walks = 0

        def _bulk(self, prefix, epoch):
            self.walks += 1
            return super()._bulk(prefix, epoch)

    data = CountWalks(children=() if loss == "no branch" else (0, 1, 2, 3),
                      fault=r.Missing("absent") if loss == "missing" else None)
    pick = planner.select(VIEW, CUSTOM)[0]
    assert pick.texture == 2048
    reduced = replace(pick, texture=1024)
    assert not planner.refinement_targets(VIEW, reduced)
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **k: True))) as builder:
            builder._check = lambda *a: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            def make(job, source):
                builder.source = source
                result = Outcome(job)
                builder._build(job, result)
                rec = store.records[result.row.asset]
                assert store.verify(result.row.asset)
                return result, (rec.obj_hash, rec.dds_hash)

            base = Job(1, reduced, 18, 1024, FLAT)
            control = CountWalks()
            _, before = make(base, control)
            # Even if the view recovers mid-build, the 1024 job cannot refine.
            result, after = make(replace(base, candidate=(9,), focus=(9,)), data)
            assert before == after
            assert_atlas(store, result.row, 699192)
            assert data.fetched == control.fetched and not data.count(19)
            assert data.walks == control.walks
            if loss == "no branch":
                assert result.pending_detail is None and result.refinement == "no branch"
                return
            assert result.pending_detail and not result.children
            store.reconcile(State(0, 1, 1, {pick.key: result.row.asset}, {}, {}))
            if loss == "expired":
                data.expires = 0
            if loss == "evicted":
                data.nodes.popitem(last=False)
            upgrade = Job(1, pick, 18, 2048, FLAT, result.row.asset,
                          promotion=result.pending_detail, focus=() if loss == "offscreen" else (9,))
            if loss == "warm":
                upgraded, _ = make(upgrade, data)
                assert upgraded.row.triangles == 152 and upgraded.children == 4
            else:
                with pytest.raises(NoRefinement):
                    make(upgrade, data)
            assert data.walks == control.walks
            assert data.count(19) == {"missing": 2, "warm": 4}.get(loss, 0)
            assert max(data.fetched.values()) == 1
            assert store.verify(result.row.asset)
            assert data.decoded + data.packet_bytes <= r.GEOMETRY_BUDGET


@pytest.mark.parametrize("bad", ["21", "23", None])
def test_two_subdivisions_keep_good_detail_on_partial_fit_failure(tmp_path, bad):
    class Partial(District):
        def fetch(self, resource):
            suffix = resource.split("!1s")[1].split("!")[0][16:]
            if len(suffix) == 3 and suffix[:2] == bad:
                self.fetched[suffix] += 1
                return packet(self.cell, suffix, self.jpg, collapsed=True)
            return super().fetch(resource)

    data = Partial()
    result, digests = build_one(tmp_path, data, (9, 11))
    assert data.count(19) == 8 and max(data.fetched.values()) == 1
    assert result.branches == (1 if bad else 2)
    assert result.children == 4*result.branches
    if bad:
        _, good = build_one(tmp_path, District(), (11,) if bad == "21" else (9,))
        assert digests == good


def test_reproject_as_camera_approaches_no_base_redownload(tmp_path):
    data = District()
    with closing(Session(tmp_path, ())) as s:
        s.view, s.options, s.graphics = VIEW, CUSTOM, 512
        s.demand.update(VIEW, CUSTOM, 1.)
        pick = next(iter(s.demand.picks.values()))
        job = Job(1, replace(pick, texture=1024), 18, 1024, FLAT, reassess=True)
        s.store.reconcile(State(0, 1, 1, {}, {}, {}))
        s.builder.source = data
        s.builder._check = lambda *a: None
        s.builder._airports = lambda epoch: NS(mask=lambda cell: None)
        outcome = Outcome(job)
        s.builder._build(job, outcome)
        assert outcome.pending_detail and not outcome.pending_detail.targets
        s.demand.complete(outcome)
        s.terrain[pick.key] = FLAT
        s.state = State(0, 1, 1, {pick.key:outcome.row.asset}, {}, {})
        s.cache[pick.key, 18] = outcome.row.asset
        s.gate.clock = lambda: 1.
        s.gate.allow(True)
        s.gate.apply(1, 1., {}, 0)
        s.governor.state = "normal"
        s.view = replace(VIEW, agl=2000)
        assert s._promotion([]) is None
        s.view = replace(VIEW, heading=180)
        assert s._promotion([]) == pick
        focus = s._focus(pick)
        assert focus and not set(focus) & set(planner.refinement_targets(VIEW, pick))
        upgrade = replace(job, pick=pick, texture=2048, cached=outcome.row.asset,
                          focus=focus, promotion=outcome.pending_detail)
        new = Outcome(upgrade)
        s.builder._build(upgrade, new)
        assert new.branches == 2 and max(data.fetched.values()) == 1
        assert s.store.verify(outcome.row.asset) and s.store.verify(new.row.asset)


def test_preferred_base_is_evicted_last_but_never_pinned(monkeypatch):
    source = District()
    detail = r.Refinement((9,))
    source.pieces(CELL, 18, refinement=detail)
    source.preferred = frozenset([CELL])
    cold = r.Node("1"*18, 1, 1, 0, 0), 0, geo.Cell.at(42, -71)
    source.nodes[cold] = ([], 1024)
    source.decoded += 1024
    monkeypatch.setattr(r, "GEOMETRY_BUDGET", source.decoded + source.packet_bytes - 1)
    source._evict()
    assert cold not in source.nodes and source.cached_base(CELL, detail)
    monkeypatch.setattr(r, "GEOMETRY_BUDGET", source.packet_bytes)
    source._evict()
    assert not source.nodes and source.decoded == 0
    assert source.cached_base(CELL, detail) is None


@pytest.mark.parametrize("fault", [r.Missing("absent"), "collapsed"])
def test_reproject_after_failure_skips_rejected_footprint(tmp_path, fault):
    data = District(fault=fault)
    with closing(Store(tmp_path, 1 << 30)) as store:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        with closing(Builder(tmp_path, (), store, NS(clear=lambda *a, **k: True))) as builder:
            builder.source = data
            builder._check = lambda *a: None
            builder._airports = lambda epoch: NS(mask=lambda cell: None)
            pick = planner.select(VIEW, CUSTOM)[0]
            job = Job(1, pick, 18, 2048, FLAT, focus=(9,), reassess=True)
            base = Outcome(job)
            builder._build(job, base)
            detail = base.pending_detail
            assert base.row and not base.children and detail
            assert not detail.projected((9,)) and detail.projected((9, 11)).rank == 1
            store.reconcile(State(0, 1, 1, {pick.key: base.row.asset}, {}, {}))
            data.fault = None
            upgrade = replace(job, focus=(9, 11), cached=base.row.asset, promotion=detail)
            new = Outcome(upgrade)
            builder._build(upgrade, new)
            assert new.branches == 1 and new.children == 4 and not new.pending_detail
            assert max(data.fetched.values()) == 1
            assert store.verify(base.row.asset) and store.verify(new.row.asset)


def test_clipped_child_restores_just_its_parent_octant(tmp_path):
    data = District(fault="clipped")
    result, actual = build_one(tmp_path, data, (9,))
    _, expected = build_one(tmp_path, District(children=(0, 2, 3)), (9,))
    assert result.children == 3 and result.clipped == 1 and result.branches == 1
    assert actual == expected and data.count(19) == 4 and max(data.fetched.values()) == 1


@pytest.mark.parametrize("fault", ["warm", "expired", "epoch", "evicted", "parts", "faces",
                                   "vertices", "jpeg", "clipped", "abort"])
def test_warm_branch_survives_focus_change_without_network_or_new_budget(monkeypatch, fault):
    from autoortho.photogrammetry.replacement import Replacements

    source, plan = District(), Replacements()
    detail = r.Refinement((1, 4, 5))
    base = source.pieces(CELL, 18, refinement=detail)
    original = [p.faces.copy() for p in base]
    reserved = []
    for code in (1, 4, 5):
        branch = detail.projected((code,))
        groups = source.child_groups(CELL, base, branch, lambda: None)
        if code != 1:
            plan.branches[code] = branch, groups
            reserved.extend(p for v in groups.values() for p in v)
    before = source.fetched.copy()
    if fault == "expired":
        source.expires = 0
    if fault == "epoch":
        source.epoch += 1
    if fault == "evicted":
        source.nodes.pop((detail.branches[1][1][-1], 0, CELL))
    for name, const in [("parts", "MAX_PARTS"), ("faces", "MAX_TRIANGLES"),
                        ("vertices", "MAX_VERTICES"), ("jpeg", "MAX_CELL_JPEG")]:
        if fault == name:
            monkeypatch.setattr(r, const, 1)
    plan.carry_forward(source, CELL, detail, (1, 4), base, reserved)
    assert bool(plan.carry) == (fault in ("warm", "clipped", "abort"))
    tries = []
    outcome = Outcome(None)

    def convert(pieces, tags, deep):
        assert not deep
        tries.append(len(tags))
        if fault == "clipped" and len(tags) > 8:
            raise scenery.ClippedReplacement([0])
        if fault == "abort":
            raise r.Deferred("cancelled")
        return pieces

    if fault == "abort":
        with pytest.raises(r.Deferred):
            plan.fit(base, convert, outcome)
        assert tries == [12]
    else:
        result = plan.fit(base, convert, outcome)
        assert {4, 5} == set(outcome.applied)
        assert outcome.retained_branches == ((1,) if fault == "warm" else ())
        assert tries == ([12, 8] if fault == "clipped" else [12] if fault == "warm" else [8])
        assert sum(len(p.faces) for p in result if p.level == 18) == 16*(13 if fault == "warm" else 14)
    assert all(np.array_equal(p.faces, old) for p, old in zip(base, original))
    assert source.fetched == before
