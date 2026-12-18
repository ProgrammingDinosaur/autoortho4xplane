"""The idle-gap warm (AO_START_IDLE_WARM, off): before the first focus,
level 3 and the tail of level 2 of the textures around the loaded DSFs'
centre; what is far from the real focus taken back when it comes."""

import types

import pytest

from autoortho import getortho, start_focus
from autoortho.tests.test_start_warm import (
    COL,
    ROW,
    ZOOM,
    Clock,
    FakeGlue,
    _centre,
    _level0_read,
    _ring,
    _warm,
)

PRIORITY = start_focus.IDLE_PRIORITY


class IdleGlue(FakeGlue):
    def __init__(self, preps=(), **kwargs):
        super().__init__(preps, **kwargs)
        lat, lon = _centre()
        self.dsf = (lat, lon, 12, 12)
        self.tails = []
        self.let_go = []
        self.marks = []

    def dsf_centre(self, since=None):
        self.marks.append(since)
        return self.dsf

    def request_tail(self, tile, level, rows, priority):
        side = max(1, tile.width >> level)
        chunks = tile.grid(level)[-rows * side:]
        pending = [chunk for chunk in chunks if not chunk.ready.is_set()]
        self.tails.append((tile.id, level, rows, priority, len(pending)))
        return chunks, pending, len(pending)

    def release_images(self, tile):
        self.let_go.append(tile.id)


def _idle(glue, clock, **environ):
    environ.setdefault("AO_START_IDLE_WARM", 1)
    warm = _warm(glue, clock, **environ)
    warm.idle_gap_hook = start_focus.IdleGapWarm(warm)
    return warm


def _idle_requests(glue):
    return [r for r in glue.requests if r[2] == PRIORITY]


def _settle(warm, clock, seconds=10.0):
    warm.run_once()
    clock.now += seconds
    warm.run_once()


def test_the_settings():
    s = start_focus.WarmSettings({})
    assert s.idle_warm is False
    assert not s.idle_head and not s.idle_build_l3
    assert s.idle_images == 12_000
    assert s.idle_radius_m == 87_000.0
    assert s.idle_keep_m == 66_000.0
    assert s.idle_l1_rows == 0
    assert s.idle_l2_rows == 3
    assert s.idle_settle_s == 10.0
    s = start_focus.WarmSettings({
        "AO_START_IDLE_WARM": "1", "AO_START_IDLE_WARM_IMAGES": "500",
        "AO_START_IDLE_WARM_RADIUS_KM": "40", "AO_START_IDLE_WARM_KEEP_KM": "20",
        "AO_START_IDLE_WARM_L2_ROWS": "8", "AO_START_IDLE_WARM_SETTLE_S": "0",
    })
    assert s.idle_warm and s.idle_images == 500 and s.idle_radius_m == 40_000.0
    assert s.idle_keep_m == 20_000.0 and s.idle_l2_rows == 8 and s.idle_settle_s == 0.0
    # Behind the plan's ring, ahead of the read-ahead, background work.
    assert start_focus.RING_PRIORITY < PRIORITY < getortho.PRIORITY_READ_AHEAD


def test_getortho_installs_it_as_the_hook():
    assert isinstance(getortho.start_warm_state.idle_gap_hook, start_focus.IdleGapWarm)


def test_off_by_default_nothing_is_asked():
    clock = Clock()
    glue = IdleGlue(_ring(2))
    warm = _warm(glue, clock)
    warm.idle_gap_hook = start_focus.IdleGapWarm(warm)
    _settle(warm, clock)
    assert glue.requests == [] and glue.tails == []


def test_it_waits_for_the_dsfs_to_settle_then_warms_the_ring_nearest_first():
    clock = Clock()
    glue = IdleGlue(_ring(2))
    warm = _idle(glue, clock, AO_START_IDLE_WARM_RADIUS_KM=11)
    warm.run_once()
    assert glue.requests == [] and glue.tails == []
    clock.now += 5.0
    warm.run_once()
    assert glue.requests == []
    clock.now += 5.0
    warm.run_once()
    asked = _idle_requests(glue)
    # Within 11 km: the centre texture and the 8 around it (6.7 km apart).
    assert len(asked) == 9 and len(glue.tails) == 9
    assert all(r[1] == 3 and r[3] is True for r in asked)
    assert asked[0][0] == f"{ROW}_{COL}_BI_{ZOOM}"  # nearest first
    assert all(t[1] == 2 and t[2] == 3 and t[3] == PRIORITY for t in glue.tails)
    # 16 images of level 3, 3 rows of 8 of level 2, per 8192 px texture.
    assert warm.counts["start_idle_warm_textures"] == 9
    assert warm.counts["start_idle_warm_images"] == 9 * (16 + 24)
    # Nothing else: no plan, no build.
    assert glue.jobs == [] and warm.plans == 0


def test_a_new_dsf_starts_the_settle_again():
    clock = Clock()
    glue = IdleGlue(_ring(1))
    warm = _idle(glue, clock)
    warm.run_once()
    clock.now += 9.0
    glue.dsf = (*glue.dsf[:2], 13, 13)
    warm.run_once()
    clock.now += 9.0
    warm.run_once()
    assert glue.requests == []
    clock.now += 1.0
    warm.run_once()
    assert len(_idle_requests(glue)) == 9
    # No DSF opened: nothing.
    glue2 = IdleGlue(_ring(1))
    glue2.dsf = None
    warm2 = _idle(glue2, Clock())
    _settle(warm2, warm2._clock)
    assert glue2.requests == []


def test_the_images_stay_within_the_bound():
    clock = Clock()
    glue = IdleGlue(_ring(2))
    warm = _idle(glue, clock, AO_START_IDLE_WARM_IMAGES=100)
    _settle(warm, clock)
    # 40 images a texture: two of them, the third does not fit.
    assert warm.counts["start_idle_warm_textures"] == 2
    assert warm.counts["start_idle_warm_images"] == 80


def test_levels_in_the_textures_file_are_not_asked_for():
    clock = Clock()
    preps = _ring(1)
    glue = IdleGlue(preps)
    glue.files[preps[0].key] = 3  # holds level 3 and coarser
    glue.files[preps[1].key] = 2  # holds level 2 and coarser
    warm = _idle(glue, clock)
    _settle(warm, clock)
    asked = {r[0] for r in _idle_requests(glue)}
    tails = {t[0] for t in glue.tails}
    assert preps[0].key not in asked and preps[0].key in tails
    assert preps[1].key not in asked and preps[1].key not in tails
    assert len(asked) == 7 and len(tails) == 8


def test_holds_are_let_go_once_the_images_came():
    clock = Clock()
    preps = _ring(1)
    glue = IdleGlue(preps)
    warm = _idle(glue, clock)
    _settle(warm, clock)
    assert glue.let_go == []
    tile = glue.tiles[preps[4].key]
    tile.settle(3)
    tile.settle(2)
    clock.now += 1.0
    warm.run_once()
    assert glue.let_go == [preps[4].key]


def test_memory_tight_takes_no_texture_until_it_eases():
    clock = Clock()
    glue = IdleGlue(_ring(1))
    glue.tight = True
    warm = _idle(glue, clock)
    _settle(warm, clock)
    # A hold keeps a tile in memory: none is taken while memory is tight.
    assert _idle_requests(glue) == [] and glue.tails == []
    assert glue.tiles == {}
    assert warm.counts["start_idle_warm_memory_tight"] == 1
    clock.now += 1.0
    warm.run_once()
    assert warm.counts["start_idle_warm_memory_tight"] == 2  # per round
    glue.tight = False
    clock.now += 1.0
    warm.run_once()
    assert len(_idle_requests(glue)) == 9


def test_textures_past_the_radius_come_back_when_the_centre_moves():
    clock = Clock()
    glue = IdleGlue(_ring(2))
    warm = _idle(glue, clock, AO_START_IDLE_WARM_RADIUS_KM=11)
    _settle(warm, clock)
    first = {r[0] for r in _idle_requests(glue)}
    assert len(first) == 9
    # More DSFs opened east: the centre moves two textures east.
    lat, lon = _centre(col=COL + 32)
    glue.dsf = (lat, lon, 14, 14)
    clock.now += 1.0
    warm.run_once()  # the settle starts again
    clock.now += 10.0
    warm.run_once()
    later = {r[0] for r in _idle_requests(glue)} - first
    # The column at the new centre, past the radius from the old one.
    assert later == {f"{ROW + 16 * dr}_{COL + 32}_BI_{ZOOM}" for dr in (-1, 0, 1)}
    assert warm.counts["start_idle_warm_textures"] == 12


def test_the_focus_takes_back_what_is_far_from_it():
    clock = Clock()
    glue = IdleGlue(_ring(2))
    # The DSFs' centre two textures east of the truth: about 13 km off.
    lat, lon = _centre(col=COL + 32)
    glue.dsf = (lat, lon, 12, 12)
    warm = _idle(glue, clock, AO_START_IDLE_WARM_KEEP_KM=10)
    _settle(warm, clock)
    assert warm.counts["start_idle_warm_textures"] == 25
    _level0_read(warm)  # X-Plane's first level-0 read, at (ROW, COL)
    warm.run_once()
    assert warm.plans == 1
    taken = [w for w in glue.withdrawn if w[3] == PRIORITY]
    # Each texture past 10 km of the focus: its level 3 and its tail of
    # level 2, all of it (nothing had come).
    far = [p for p in _ring(2) if start_focus.paging_model.ground_distance_m(
        *_centre(), p.lat, p.lon) > 10_000.0]
    assert len(far) == 16
    assert len(taken) == 2 * len(far)
    assert all(w[4] == PRIORITY for w in taken)
    assert warm.counts["start_idle_warm_images_withdrawn"] == 40 * len(far)
    assert 12_000 < warm.counts["start_idle_warm_error_m"] < 15_000
    assert sorted(glue.let_go) == sorted(p.key for p in far)
    # Nothing more is asked for after the focus.
    before = len(_idle_requests(glue))
    clock.now += 2.0
    warm.run_once()
    assert len(_idle_requests(glue)) == before


def test_reads_count_the_images_read_and_the_end_the_unread():
    clock = Clock()
    preps = _ring(1)
    glue = IdleGlue(preps)
    warm = _idle(glue, clock, AO_START_IDLE_WARM_KEEP_KM=100)
    _settle(warm, clock)
    hook = warm.idle_gap_hook
    assert hook.active
    a, b = preps[0].texture, preps[1].texture
    hook.note_read(a[0], a[1], a[3], 3)  # level 3: its 16 images
    hook.note_read(a[0], a[1], a[3], 3)  # once
    hook.note_read(b[0], b[1], b[3], 1)  # level 1: levels 2 and 3 read too
    hook.note_read(b[0], b[1], b[3], 4)  # coarser: nothing more
    hook.note_read(1, 2, 3, 0)  # not one of its textures
    assert warm.counts["start_idle_warm_images_read"] == 16 + 40
    _level0_read(warm)
    warm.run_once()
    glue.is_starting = False
    warm.run_once()  # the start ends
    assert warm.counts["start_warm_ended_start_ended"] == 1
    # 9 textures of 40 images: 56 read, none taken back at the focus (all
    # within 100 km); at the end those still waiting are taken back.
    withdrawn = warm.counts.get("start_idle_warm_images_withdrawn", 0)
    assert withdrawn == 9 * 40 - 0  # nothing had come
    assert warm.counts.get("start_idle_warm_images_unread", 0) == 0
    assert not hook.active  # reset for the next start
    assert glue.marks[-1] is None  # it asked for the mark of the next start


def test_images_that_came_and_were_never_read_count_as_unread():
    clock = Clock()
    preps = _ring(1)
    glue = IdleGlue(preps)
    warm = _idle(glue, clock, AO_START_IDLE_WARM_KEEP_KM=100)
    _settle(warm, clock)
    for prep in preps:
        tile = glue.tiles[prep.key]
        tile.settle(3)
        tile.settle(2)
    a = preps[0].texture
    warm.idle_gap_hook.note_read(a[0], a[1], a[3], 2)
    glue.is_starting = False
    warm.run_once()
    assert warm.counts["start_idle_warm_images_read"] == 40
    assert warm.counts["start_idle_warm_images_unread"] == 8 * 40
    assert warm.counts.get("start_idle_warm_images_withdrawn", 0) == 0


def test_a_hook_that_fails_never_stops_the_warm():
    clock = Clock()
    glue = IdleGlue(_ring(1))

    def broken(since=None):
        raise RuntimeError("no DSFs")

    glue.dsf_centre = broken
    warm = _idle(glue, clock)
    _settle(warm, clock)
    _level0_read(warm)
    warm.run_once()
    assert warm.plans == 1


# ---------------------------------------------------------------------------
# getortho: the loaded DSFs' centre, the glue, the reads
# ---------------------------------------------------------------------------

REF1_DSFS = "+21-102 +19-102 +21-100 +19-100 +21-101 +21-099 +19-101 +19-099 +20-102 +20-100 +20-101 +20-099"


@pytest.fixture
def no_dsfs(monkeypatch):
    monkeypatch.setattr(getortho, "_dsf_opens", {})
    monkeypatch.setattr(getortho, "_dsf_open_count", 0)


def test_the_loaded_dsfs_centre(no_dsfs):
    assert getortho.loaded_dsf_centre() is None
    for n, name in enumerate(REF1_DSFS.split()):
        getortho.note_dsf_open(f"/Earth nav data/+20-110/{name}.dsf", now=10.0 + n)
    getortho.note_dsf_open("/Earth nav data/+20-110/+21-102.dsf", now=40.0)  # again
    getortho.note_dsf_open("/textures/not_a_dsf.ter", now=41.0)
    lat, lon, count, mark = getortho.loaded_dsf_centre()
    assert (lat, lon, count) == (pytest.approx(20.5), pytest.approx(-100.0), 12)
    assert mark == 13
    # The next start: only the DSFs opened after the mark.
    assert getortho.loaded_dsf_centre(mark) is None
    getortho.note_dsf_open("C:\\X-Plane\\Earth nav data\\+40-080\\+45-074.dsf", now=500.0)
    lat, lon, count, _mark = getortho.loaded_dsf_centre(mark)
    assert (lat, lon, count) == (pytest.approx(45.5), pytest.approx(-73.5), 1)


def test_old_dsf_opens_are_not_part_of_the_place(no_dsfs):
    getortho.note_dsf_open("/a/+45-074.dsf", now=0.0)  # in flight, long before
    getortho.note_dsf_open("/a/+20-100.dsf", now=300.0)
    getortho.note_dsf_open("/a/+21-100.dsf", now=310.0)
    lat, lon, count, _mark = getortho.loaded_dsf_centre()
    assert count == 2
    assert lat == pytest.approx(21.0) and lon == pytest.approx(-99.5)


def test_dsfs_across_the_antimeridian(no_dsfs):
    getortho.note_dsf_open("/a/+10+179.dsf", now=1.0)
    getortho.note_dsf_open("/a/+10-180.dsf", now=2.0)
    lat, lon, _count, _mark = getortho.loaded_dsf_centre()
    assert lat == pytest.approx(10.5)
    assert abs(lon) == pytest.approx(180.0)


def test_the_glue_asks_for_the_tail_rows_of_a_level():
    chunks = [types.SimpleNamespace(ready=types.SimpleNamespace(is_set=lambda: False),
                                    permanent_failure=False) for _ in range(24)]
    asked_rows = []

    def ensure_rows(first, last):
        asked_rows.append((first, last))
        return chunks

    grid = types.SimpleNamespace(closed=False, height=8, ensure_rows=ensure_rows)
    requested = []
    tile = types.SimpleNamespace(
        max_zoom=17,
        _get_chunk_grid=lambda zoom: grid,
        _request_row_images=lambda pending, priority, purpose: requested.append(
            (len(pending), priority, purpose)) or len(pending),
    )
    result = getortho._StartWarmGlue().request_tail(tile, 2, 3, PRIORITY)
    assert asked_rows == [(5, 7)]
    assert result[2] == 24 and requested == [(24, PRIORITY, "start")]
    glue = getortho._StartWarmGlue()
    glue.request_head(tile, 2, 3, PRIORITY)
    glue.request_head(tile, 2, 12, PRIORITY)
    assert asked_rows == [(5, 7), (0, 2), (0, 7)]
    grid.closed = True
    assert glue.request_tail(tile, 2, 3, PRIORITY) is None
    assert glue.request_head(tile, 2, 3, PRIORITY) is None


def test_idle_head_charges_the_same_rows_and_builds_before_releasing():
    prep, = _ring(0)
    glue = IdleGlue([prep])
    clock = Clock()
    actions = []

    def head(tile, level, count, priority):
        assert (level, count, priority) == (2, 3, PRIORITY)
        chunks = tile.grid(level)[:count * (tile.width >> level)]
        actions.append("head")
        return chunks, chunks, len(chunks)

    glue.request_head = head
    glue.build_idle_level = lambda tile, level: actions.append(("build", level)) or True
    glue.release_images = lambda tile: actions.append("release")
    warm = _idle(glue, clock, AO_START_IDLE_HEAD=1, AO_START_IDLE_BUILD_L3=1)
    _settle(warm, clock)
    assert actions == ["head"] and not glue.tails
    assert warm.counts["start_idle_warm_images"] == 40
    glue.tiles[prep.key].settle(3)
    warm.idle_gap_hook.poll(force=True)
    assert actions == ["head"]
    glue.tiles[prep.key].settle(2)
    warm.idle_gap_hook.poll(force=True)
    warm.idle_gap_hook.on_end("stopped")
    assert actions == ["head", ("build", 3), "release"]
    assert warm.counts["start_idle_built_l3"] == 1


@pytest.mark.parametrize("case", ["off", "tight", "focus", "end", "open", "in_file", "exception"])
def test_idle_build_skips_or_releases_on_failure(case):
    prep, = _ring(0)
    glue = IdleGlue([prep])
    clock = Clock()
    if case == "in_file":
        glue.files[prep.key] = 3
    warm = _idle(glue, clock, AO_START_IDLE_BUILD_L3=int(case != "off"))
    calls = []

    def fail(tile, level):
        calls.append(tile.id)
        raise RuntimeError("no native builder")

    glue.build_idle_level = fail
    _settle(warm, clock)
    tile = glue.tiles[prep.key]
    tile.settle(2)
    tile.settle(3)
    if case == "focus":
        _level0_read(warm)
    if case == "open":
        glue.read_open.add(tile.id)
    glue.tight = case == "tight"
    if case != "end":
        warm.idle_gap_hook.poll(force=True)
    warm.idle_gap_hook.on_end("stopped")
    assert calls == ([tile.id] if case == "exception" else [])
    assert warm.counts.get("start_idle_build_error", 0) == int(case == "exception")
    assert glue.let_go == [tile.id]


def test_idle_level_uses_only_small_exact_resident_levels(monkeypatch):
    glue = getortho._StartWarmGlue()
    calls = []
    tile = types.SimpleNamespace(
        dds=types.SimpleNamespace(mipmap_list=range(14)), base_mipmap=4,
        chunks_per_row=32, chunks_per_col=32, refs=0,
        _build_level_exact=lambda level, **kw: calls.append((level, kw)) or True,
    )
    monkeypatch.setattr(getortho, "dynamic_dds_cache", object())
    monkeypatch.setattr(getortho, "_persist_partial_dds", True)
    monkeypatch.setattr(glue, "whole_ready", lambda t, level: None)
    assert not glue.build_idle_level(tile, 3)
    monkeypatch.setattr(glue, "whole_ready", lambda t, level: "images")
    assert not glue.build_idle_level(tile, 2)
    assert glue.build_idle_level(tile, 3)
    monkeypatch.setattr(getortho, "_persist_partial_dds", False)
    assert not glue.build_idle_level(tile, 3)
    assert calls == [(3, {"thread_cap": 1})]


def test_reads_reach_the_idle_warm(monkeypatch):
    seen = []
    hook = types.SimpleNamespace(active=True, note_read=lambda *a: seen.append(a))
    monkeypatch.setattr(getortho.start_warm_state, "idle_gap_hook", hook)
    getortho._note_idle_warm_read(ROW, COL, ZOOM, 3)
    assert seen == [(ROW, COL, ZOOM, 3)]
    hook.active = False
    getortho._note_idle_warm_read(ROW, COL, ZOOM, 3)
    assert len(seen) == 1

    def broken(*a):
        raise RuntimeError("x")

    hook.active = True
    hook.note_read = broken
    getortho._note_idle_warm_read(ROW, COL, ZOOM, 3)  # never raises


def test_selective_warm_keeps_outer_level3_but_spends_no_tail_budget():
    clock = Clock()
    near, far = _ring(0)[0], _ring(1)[0]
    lat, lon = _centre()
    near.lat, near.lon = lat + 0.50, lon
    far.lat, far.lon = lat + 0.70, lon
    glue = IdleGlue([far, near])
    warm = _idle(glue, clock, AO_START_IDLE_SELECTIVE=1, AO_START_IDLE_WARM_IMAGES=56)
    _settle(warm, clock)
    assert [r[0] for r in _idle_requests(glue)] == [near.key, far.key]
    assert [r[0] for r in glue.tails] == [near.key]
    assert warm.counts["start_idle_warm_images_l3"] == 32
    assert warm.counts["start_idle_warm_images_l2"] == 24
    assert warm.counts["start_idle_warm_images"] == 56


def test_selective_outer_level_already_in_file_needs_no_hold():
    clock = Clock()
    far = _ring(0)[0]
    far.lat += 0.70
    glue = IdleGlue([far])
    glue.files[far.key] = 3
    warm = _idle(glue, clock, AO_START_IDLE_SELECTIVE=1)
    _settle(warm, clock)
    assert not glue.tails and not glue.tiles and not _idle_requests(glue)


@pytest.mark.parametrize("budget,expected", [(80, 0), (95, 0), (96, 16), (200, 16)])
def test_idle_head_reserves_coarser_levels_and_limits_level1_to_its_ring(budget, expected):
    clock = Clock()
    near, far = _ring(0)[0], _ring(1)[0]
    lat, lon = _centre()
    far.lat, far.lon = lat + 0.50, lon
    glue = IdleGlue([near, far])
    requests = []

    def head(tile, level, count, priority):
        assert priority == PRIORITY
        chunks = tile.grid(level)[:count * (tile.width >> level)]
        requests.append((tile.id, level, count))
        return chunks, chunks, len(chunks)

    glue.request_head = head
    warm = _idle(glue, clock, AO_START_IDLE_HEAD=1, AO_START_IDLE_SELECTIVE=1,
                 AO_START_IDLE_WARM_IMAGES=budget, AO_START_IDLE_WARM_L1_ROWS=1)
    _settle(warm, clock)
    assert warm.counts["start_idle_warm_images"] == 80 + expected
    assert warm.counts["start_idle_warm_images_l3"] == 32
    assert warm.counts["start_idle_warm_images_l2"] == 48
    assert [key for key, level, rows in requests if level == 1] == ([near.key] if expected else [])
    warm.idle_gap_hook.note_read(ROW, COL, ZOOM, 1)
    assert warm.counts["start_idle_warm_images_read"] == 40 + expected
