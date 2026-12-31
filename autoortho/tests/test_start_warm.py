"""The start warm (OrthoStreamXP gap plan, second round, item 5): the focus
from X-Plane's level-0 reads and its later moves, the plan by the paging
model, the live lane and its priorities, the caps on heavy textures and
images, whole levels during the start, the reads it adopts, and its end when
the start ends or a texture closes."""

import threading
import types

import pytest

from autoortho import getortho, paging_model, start_focus

ZOOM = 16
# Neighbouring ZL16 textures (16 x 16 tiles each).
ROW, COL = 23168, 34320


def _centre(row=ROW, col=COL):
    return paging_model.tile_centre(row, col, ZOOM)


def _settings(**environ):
    # The tests below plan at once unless they set the settle themselves
    # (tested in test_start_settle.py).
    environ.setdefault("AO_START_PLAN_SETTLE_S", 0)
    return start_focus.WarmSettings({k: str(v) for k, v in environ.items()})


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# ---------------------------------------------------------------------------
# Fakes of the app
# ---------------------------------------------------------------------------

class FakeEvent:
    def __init__(self):
        self._set = False
        self._callbacks = []

    def is_set(self):
        return self._set

    def set(self):
        self._set = True
        callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback()

    def add_callback(self, callback):
        if self._set:
            callback()
        else:
            self._callbacks.append(callback)


class FakeChunk:
    def __init__(self):
        self.ready = FakeEvent()
        self.data = None
        self.permanent_failure = False

    def settle(self, data=b"jpeg"):
        self.data = data
        self.ready.set()


class FakeJob:
    def __init__(self, tile, level, build_priority, chunk_priority, rest_priority):
        self.tile = tile
        self.level = level
        self.build_priority = build_priority
        self.chunk_priority = chunk_priority
        self.rest_priority = rest_priority
        self.reason = "start"
        self.done = threading.Event()
        self.end_reason = None
        self.raised = []
        self.urgent = threading.Event()
        self.running = False  # a whole build under way: cancel lets it finish

    def cancel(self, reason="cancelled"):
        if self.running:
            return False
        if not self.done.is_set():
            self.end_reason = reason
            self.done.set()
        return None

    def hurry(self):
        self.urgent.set()

    def finish(self, built=True, reason="finished"):
        self.end_reason = reason
        if built:
            self.tile.built.add(self.level)
        self.done.set()


class FakeTile:
    def __init__(self, key, width_chunks=16, base=3):
        self.id = key
        self.width = width_chunks
        self.base = base
        self.built = set()
        self.closed = False
        self.exact0 = False
        self.grids = {}
        self.jobs = {}

    def grid(self, level):
        side = max(1, self.width >> level)
        if level not in self.grids:
            self.grids[level] = [FakeChunk() for _ in range(side * side)]
        return self.grids[level]

    def settle(self, level, data=b"jpeg"):
        for chunk in self.grid(level):
            chunk.settle(data)


def _mip_for(distance_m, size_m):
    """The paging model's rings for an 8192 px texture (k = 4000)."""
    for level, edge in enumerate((8950.0, 17900.0, 35800.0, 71600.0)):
        if distance_m <= edge:
            return level
    return 4


class FakeGlue:
    def __init__(self, preps=(), starting=True, camera=None):
        self.preps = {prep.texture: prep for prep in preps}
        self.is_starting = starting
        self.is_allowed = True
        self.cam = camera
        self.tiles = {}
        self.requests = []
        self.jobs = []
        self.raised = []
        self.released = []
        self.prepared = []
        self.busy = set()
        self.files = {}
        self.tight = False
        self.withdrawn = []
        self.moved = []
        self.given_back = []
        self.read_open = set()  # tile ids X-Plane holds open
        self.queued_elsewhere = 0  # images of each request on their way for others

    def textures(self):
        return [(*texture, prep.lat, prep.lon) for texture, prep in self.preps.items()]

    def prepare(self, texture):
        self.prepared.append(tuple(texture[:4]))
        return self.preps[tuple(texture[:4])]

    def allowed(self):
        return self.is_allowed

    def starting(self):
        return self.is_starting

    def camera(self):
        return self.cam

    def mip_for(self, distance_m, size_m):
        return _mip_for(distance_m, size_m)

    def memory_tight(self):
        return self.tight

    def in_file(self, prep, level):
        finest = self.files.get(prep.key)
        return finest is not None and finest <= level

    def tile(self, prep):
        if prep.key not in self.tiles:
            self.tiles[prep.key] = FakeTile(prep.key, prep.width // 256)
        return self.tiles[prep.key]

    def acquire(self, prep):
        return self.tile(prep), True

    def release(self, tile, built_level):
        self.released.append((tile.id, built_level))

    def gone(self, tile):
        return tile.closed

    def last_level(self, tile):
        return tile.base

    def at_hand(self, tile, level):
        return level in tile.built

    def level_images(self, tile, level):
        return max(1, tile.width >> level) ** 2

    def window_images(self, tile):
        return 5 * tile.width

    def request(self, tile, level, priority, live):
        chunks = tile.grid(level)
        pending = [chunk for chunk in chunks if not chunk.ready.is_set()]
        self.requests.append((tile.id, level, priority, live, len(pending)))
        return chunks, pending, max(0, len(pending) - self.queued_elsewhere)

    def withdraw(self, tile, level, chunks, low, high):
        self.withdrawn.append((tile.id, level, None if chunks is None else len(chunks), low, high))
        return 0 if chunks is None else len(chunks)

    def reading(self, tile):
        return tile.id in self.read_open

    def raise_job(self, job, build_priority, chunk_priority):
        self.moved.append((job.tile.id, build_priority, chunk_priority))
        job.build_priority = min(job.build_priority, build_priority)
        job.chunk_priority = min(job.chunk_priority, chunk_priority)
        return True

    def hurry(self, job):
        job.hurry()

    def give_back(self, job):
        self.given_back.append((job.tile.id, job.level))
        return True

    def whole_ready(self, tile, level):
        if level >= 1 and tile.exact0:
            return "derive"
        if all(chunk.ready.is_set() and chunk.data for chunk in tile.grid(level)):
            return "images"
        return None

    def level_busy(self, tile, level):
        return (tile.id, level) in self.busy

    def start_job(self, tile, level, build_priority, chunk_priority, rest_priority):
        existing = tile.jobs.get(level)
        if existing is not None and not existing.done.is_set():
            self.raised.append((tile.id, level, build_priority, chunk_priority))
            return existing
        job = FakeJob(tile, level, build_priority, chunk_priority, rest_priority)
        tile.jobs[level] = job
        self.jobs.append(job)
        return job


def _prep(row=ROW, col=COL, width=8192):
    lat, lon = paging_model.tile_centre(row, col, ZOOM)
    size_m = paging_model.tile_size_m(lat, ZOOM)
    return start_focus.Prepared(
        f"{row}_{col}_BI_{ZOOM}", (row, col, "BI", ZOOM), lat, lon, size_m, width,
        max_zoom=17,
    )


def _ring(radius):
    """The textures within ``radius`` textures of (ROW, COL)."""
    return [
        _prep(ROW + 16 * dr, COL + 16 * dc)
        for dr in range(-radius, radius + 1)
        for dc in range(-radius, radius + 1)
    ]


def _warm(glue, clock=None, **environ):
    return start_focus.StartWarm(
        glue, settings=_settings(**environ), clock=clock or Clock()
    )


def _level0_read(warm, row=ROW, col=COL, width=8192):
    return warm.note_read(row, col, ZOOM, width, 0)


def _jobs_at(glue, level):
    return [job for job in glue.jobs if job.level == level]


# ---------------------------------------------------------------------------
# Switches
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("environ, on", [
    ({}, True),
    ({"AO_START_WARM": "0"}, False),
    ({"AO_START_FOCUS": "0"}, False),
    ({"AO_START_FOCUS": "0", "AO_START_WARM": "1"}, False),
])
def test_the_switches(environ, on):
    assert start_focus.WarmSettings(environ).on is on


def test_tunables_and_their_defaults():
    s = start_focus.WarmSettings({})
    assert (s.heavy_jobs, s.fine_cap, s.ring_cap) == (8, 2048, 512)
    assert s.priorities == (36, 44, 45, 46) and s.ring_priority == 47
    assert s.rank_spread == 8
    assert s.replan_m == 1500.0 and s.window_s == 60.0
    assert not s.idle_warm
    s = start_focus.WarmSettings({
        "AO_START_WARM_HEAVY": "3", "AO_START_WARM_CAPS": "100,50",
        "AO_START_WARM_PRIORITIES": "20,21,22,23,40", "AO_START_REPLAN_KM": "3",
    })
    assert (s.heavy_jobs, s.fine_cap, s.ring_cap) == (3, 100, 50)
    assert s.priorities == (20, 21, 22, 23) and s.ring_priority == 40
    assert s.rank_spread == 1  # no room between levels 0 and 1: one priority
    assert s.replan_m == 3000.0
    # A wrong value keeps the default.
    assert start_focus.WarmSettings({"AO_START_WARM_CAPS": "x"}).fine_cap == 2048


def test_the_planned_work_goes_behind_every_read_and_ahead_of_the_read_ahead():
    from autoortho import wait_bands

    s = start_focus.WarmSettings({})
    far = wait_bands.chunk_priority(wait_bands.FAR, 4)
    # X-Plane's far reads, with the most the distance adds once a
    # position is known (getortho: spatial priority / 20).
    assert far + 5 < min(s.priorities)
    assert max(s.priorities) < s.ring_priority < getortho.PRIORITY_READ_AHEAD
    # The level-0 builds by plan rank stay ahead of level 1.
    warm = _warm(FakeGlue([]))
    assert warm._build_priorities(0) == (warm.PLAN_BUILD_PRIORITY, 36)
    assert warm._build_priorities(100) == (warm.PLAN_BUILD_PRIORITY + 7, 43)
    assert warm._build_priorities(100)[1] < s.priorities[1]
    assert warm._light_build_priority() > warm._build_priorities(100)[0]
    assert warm._light_build_priority() < getortho.PRIORITY_READ_AHEAD


# ---------------------------------------------------------------------------
# The focus
# ---------------------------------------------------------------------------

def test_the_first_level0_read_sets_the_focus():
    estimate = start_focus.FocusEstimate(clock=Clock())
    assert estimate.note_read(ROW, COL, ZOOM, 8192, 0)
    assert estimate.focus == pytest.approx(_centre())
    assert estimate.source == "level0"
    assert estimate.first_texture == (ROW, COL, ZOOM)
    assert estimate.due() == "first"


def test_the_focus_is_the_mean_of_the_last_minute_of_level0_reads():
    clock = Clock()
    estimate = start_focus.FocusEstimate(clock=clock)
    estimate.note_read(ROW, COL, ZOOM, 8192, 0)
    clock.now += 10
    estimate.note_read(ROW, COL + 32, ZOOM, 8192, 0)
    a, b = _centre(), _centre(col=COL + 32)
    assert estimate.focus == pytest.approx(((a[0] + b[0]) / 2, (a[1] + b[1]) / 2))
    # A minute later the first read has left the window.
    clock.now += 55
    estimate.note_read(ROW, COL + 64, ZOOM, 8192, 0)
    c = _centre(col=COL + 64)
    assert estimate.focus == pytest.approx(((b[0] + c[0]) / 2, (b[1] + c[1]) / 2))
    assert estimate.first_texture == (ROW, COL, ZOOM)


def test_without_level0_reads_the_old_rule_places_the_focus():
    estimate = start_focus.FocusEstimate(clock=Clock())
    for i in range(2):
        assert not estimate.note_read(ROW, COL + 16 * i, ZOOM, 4096, 1)
    assert estimate.focus is None
    assert estimate.note_read(ROW, COL + 32, ZOOM, 4096, 1)
    assert estimate.source == "sharp"
    assert estimate.focus == pytest.approx(_centre(col=COL + 16))
    # A level-0 read takes over.
    assert estimate.note_read(ROW, COL + 64, ZOOM, 4096, 0)
    assert estimate.source == "level0"
    assert estimate.focus == pytest.approx(_centre(col=COL + 64))


def test_with_the_level0_rule_off_level0_reads_count_as_sharp_reads():
    estimate = start_focus.FocusEstimate(level0=False, clock=Clock())
    assert not estimate.note_read(ROW, COL, ZOOM, 8192, 0)
    assert not estimate.note_read(ROW, COL + 16, ZOOM, 8192, 0)
    assert estimate.note_read(ROW, COL + 32, ZOOM, 8192, 0)
    assert estimate.source == "sharp"


def test_a_small_textures_level0_says_nothing():
    estimate = start_focus.FocusEstimate(clock=Clock())
    assert not estimate.note_read(ROW, COL, ZOOM, 256, 0)
    assert estimate.focus is None


def test_it_plans_again_when_the_focus_moves_far_enough():
    estimate = start_focus.FocusEstimate(clock=Clock())
    estimate.note_read(ROW, COL, ZOOM, 8192, 0)
    assert estimate.due() == "first"
    estimate.mark_planned()
    assert estimate.due() is None
    # The mean of two textures 9 km apart: 4.6 km from the plan.
    estimate.note_read(ROW, COL + 16, ZOOM, 8192, 0)
    assert estimate.due() == "moved"
    assert estimate.due(replan=False) is None
    estimate.mark_planned()
    assert estimate.due() is None


def test_small_moves_do_not_plan_again():
    estimate = start_focus.FocusEstimate(replan_m=10_000.0, clock=Clock())
    estimate.note_read(ROW, COL, ZOOM, 8192, 0)
    estimate.mark_planned()
    estimate.note_read(ROW, COL + 16, ZOOM, 8192, 0)
    assert estimate.due() is None


def test_the_position_hands_over_once_and_replaces_the_estimate():
    estimate = start_focus.FocusEstimate(clock=Clock())
    estimate.note_read(ROW, COL, ZOOM, 8192, 0)
    lat, lon = _centre(col=COL + 16)
    error_km = estimate.note_position(lat, lon)
    assert error_km == pytest.approx(
        paging_model.ground_distance_m(*_centre(), lat, lon) / 1000.0
    )
    assert estimate.source == "position" and estimate.focus == (lat, lon)
    assert estimate.note_position(lat, lon) is None
    # Reads say nothing more.
    assert not estimate.note_read(ROW, COL + 64, ZOOM, 8192, 0)


def test_a_position_before_any_read_has_no_error():
    estimate = start_focus.FocusEstimate(clock=Clock())
    assert estimate.note_position(*_centre()) is None
    assert estimate.due() == "first"


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------

def test_the_plan_goes_finest_level_first_nearest_first_then_the_level3_ring():
    focus = _centre()
    prepared = _ring(4)
    fine, ring, over = start_focus.plan(focus, prepared, _mip_for)
    assert over == 0
    levels = [entry[0] for entry in fine]
    assert levels == sorted(levels) and set(levels) == {0, 1, 2}
    for level in (0, 1, 2):
        distances = [entry[1] for entry in fine if entry[0] == level]
        assert distances == sorted(distances)
    assert fine[0][2].key == f"{ROW}_{COL}_BI_{ZOOM}"
    # The ring: level 3 only, nearest first.
    assert ring and [entry[0] for entry in ring] == sorted(entry[0] for entry in ring)
    for distance, prep in ring:
        assert _mip_for(distance, prep.size_m) == 3
    assert all(_mip_for(d, p.size_m) <= 3 for d, p in ring)
    planned = {entry[2].key for entry in fine} | {prep.key for _d, prep in ring}
    assert len(planned) == len(fine) + len(ring)


def test_the_old_rings_without_the_paging_model():
    focus = _centre()
    fine, ring, _over = start_focus.plan(
        focus, _ring(3), lambda *_args: 0, paging=False
    )
    for level, distance, _prep_ in fine:
        assert level == start_focus._ring_level(distance)
    assert all(distance <= 100_000.0 for distance, _p in ring)


def test_the_memory_budget_leaves_the_farthest_fine_textures_out():
    focus = _centre()
    prepared = _ring(2)
    fine, _ring_, _over = start_focus.plan(focus, prepared, _mip_for)
    one = fine[0][2].memory_bytes(0)
    fine2, _ring2, over = start_focus.plan(
        focus, prepared, _mip_for, memory_bytes=int(one * 1.5)
    )
    assert fine2[0][2].key == fine[0][2].key
    assert len(fine2) < len(fine) and over == len(fine) - len(fine2)


# ---------------------------------------------------------------------------
# The warm: preparation, lane, priorities, caps
# ---------------------------------------------------------------------------

def test_textures_are_prepared_before_the_focus_and_nothing_is_fetched():
    glue = FakeGlue(_ring(1))
    warm = _warm(glue)
    hook = []
    warm.idle_gap_hook = hook.append
    warm.run_once()
    assert len(glue.prepared) == 9
    assert glue.requests == [] and glue.jobs == []
    assert hook == []  # the idle-gap warm is off
    _level0_read(warm)
    warm.run_once()
    # Planned from the list made before: nothing prepared twice.
    assert len(glue.prepared) == 9
    assert glue.jobs or glue.requests
    assert warm.counts["start_queue_samples"] == 1
    assert warm.counts["start_focus_set"] == 1
    assert warm.counts["start_focus_source_level0"] == 1


def test_the_idle_gap_hook_runs_when_switched_on():
    glue = FakeGlue(_ring(1))
    warm = _warm(glue, AO_START_IDLE_WARM="1")
    hook = []
    warm.idle_gap_hook = hook.append
    warm.run_once()
    assert len(hook) == 1 and len(hook[0]) == 9
    assert glue.requests == [] and glue.jobs == []


def test_level0_is_built_whole_at_a_speculative_priority_in_the_live_lane():
    glue = FakeGlue([_prep()])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    (job,) = glue.jobs
    s = warm.settings
    assert job.level == 0
    # Never a live build: those paint the images that have not come.
    assert job.build_priority == warm.PLAN_BUILD_PRIORITY > getortho.PRIORITY_LIVE
    assert job.chunk_priority == s.priorities[0]
    # The images of the rows it builds next only: no rest in the live lane.
    assert job.rest_priority is None
    assert warm.counts["start_jobs_started_l0"] == 1
    assert warm.counts["start_planned_l0"] == 1


def test_at_the_production_settle_the_same_first_plan_comes_after_it():
    # The tests here plan at once (AO_START_PLAN_SETTLE_S=0, _settings);
    # production waits 0.9 s after the first focus evidence. The test above
    # at the default settle.
    clock = Clock()
    glue = FakeGlue([_prep()])
    warm = start_focus.StartWarm(
        glue, settings=start_focus.WarmSettings({}), clock=clock
    )
    assert warm.settings.plan_settle_s == pytest.approx(0.9)
    _level0_read(warm)
    delay = warm.run_once()
    assert glue.jobs == [] and glue.requests == [] and warm.plans == 0
    assert 0.0 < delay <= 0.9 + 1e-9
    clock.now += 0.5
    warm.run_once()
    assert glue.jobs == [] and warm.plans == 0
    clock.now += 0.45
    warm.run_once()
    (job,) = glue.jobs
    assert job.level == 0
    assert job.build_priority == warm.PLAN_BUILD_PRIORITY > getortho.PRIORITY_LIVE
    assert job.chunk_priority == warm.settings.priorities[0]
    assert job.rest_priority is None
    assert warm.plans == 1
    assert warm.counts["start_jobs_started_l0"] == 1
    assert warm.counts["start_planned_l0"] == 1
    assert warm.counts["start_plan_settles"] == 1
    assert warm.counts["start_plan_settle_ms"] == 950


def test_after_level0_the_coarser_levels_are_halved_from_it():
    glue = FakeGlue([_prep()])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    tile = glue.tiles[_prep().key]
    tile.exact0 = True
    glue.jobs[0].finish()
    warm.run_once()
    assert [job.level for job in glue.jobs] == [0, 1]
    assert glue.requests == []  # nothing downloaded for levels 1 to 3
    tile.built.update({2, 3})
    glue.jobs[1].finish()
    warm.run_once()
    assert warm.counts["start_jobs_finished_l0"] == 1
    assert warm.counts["start_jobs_finished_l1"] == 1
    assert warm.counts["start_levels_built_l0"] == warm.counts["start_levels_built_l1"] == 1
    assert len(glue.jobs) == 2


def test_a_planned_level1_texture_asks_for_its_images_then_builds_the_level():
    near = _prep(ROW, COL)
    level1 = _prep(ROW, COL + 32)  # ~18 km: level 1 of the plan... or 2
    glue = FakeGlue([near, level1])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    target = warm._items[level1.key].target
    assert target in (1, 2)
    asked = [r for r in glue.requests if r[0] == level1.key]
    assert asked and asked[0][1] == target
    s = warm.settings
    for key, level, priority, live, _n in asked:
        assert live and priority == s.priorities[level]
    tile = glue.tiles[level1.key]
    tile.settle(target)
    warm.run_once()
    whole = [job for job in glue.jobs if job.tile is tile]
    assert [job.level for job in whole] == [target]
    assert whole[0].build_priority == warm._light_build_priority()


def test_no_whole_build_while_a_read_builds_rows_of_the_level():
    prep = _prep(ROW, COL + 32)
    glue = FakeGlue([_prep(), prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    target = warm._items[prep.key].target
    tile = glue.tiles[prep.key]
    glue.busy.add((prep.key, target))
    tile.settle(target)
    warm.run_once()
    assert not [job for job in glue.jobs if job.tile is tile]
    assert warm.counts[f"start_whole_deferred_l{target}"] >= 1
    glue.busy.clear()
    warm.run_once()
    assert [job.level for job in glue.jobs if job.tile is tile] == [target]


def test_a_level_with_an_image_missing_is_left_to_the_reads():
    prep = _prep(ROW, COL + 32)
    glue = FakeGlue([_prep(), prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    target = warm._items[prep.key].target
    tile = glue.tiles[prep.key]
    chunks = tile.grid(target)
    for chunk in chunks[1:]:
        chunk.settle()
    chunks[0].ready.set()  # settled without data: the provider had none
    warm.run_once()
    assert not [job for job in glue.jobs if job.tile is tile]
    assert warm.counts[f"start_whole_skipped_l{target}"] == 1


def test_with_whole_levels_off_only_images_are_asked_for():
    glue = FakeGlue([_prep()])
    warm = _warm(glue, AO_START_WARM_WHOLE="0")
    _level0_read(warm)
    warm.run_once()
    assert glue.jobs == []
    assert glue.requests[0][1] == 0 and glue.requests[0][3] is True


def test_the_heavy_textures_are_capped():
    prepared = [_prep(ROW, COL + 16 * i) for i in range(-6, 7)]
    glue = FakeGlue(prepared)
    warm = _warm(glue, AO_START_WARM_HEAVY="3", AO_START_WARM_CAPS="100000,512")
    # Everything within level 0 of the focus.
    glue.mip_for = lambda distance, size: 0
    _level0_read(warm)
    warm.run_once()
    assert len(_jobs_at(glue, 0)) == 3
    warm.run_once()
    assert len(_jobs_at(glue, 0)) == 3
    _jobs_at(glue, 0)[0].finish()
    warm.run_once()
    assert len(_jobs_at(glue, 0)) == 4
    # Nearest first.
    keys = [job.tile.id for job in _jobs_at(glue, 0)]
    assert keys[0] == f"{ROW}_{COL}_BI_{ZOOM}"


def test_the_images_asked_for_are_capped_by_band():
    prepared = [_prep(ROW, COL + 16 * i) for i in range(1, 6)]
    glue = FakeGlue(prepared)
    # Level 1 everywhere: 256 images each; room for one at a time.
    glue.mip_for = lambda distance, size: 1
    warm = _warm(glue, AO_START_WARM_CAPS="300,16")
    _level0_read(warm)
    warm.run_once()
    level1 = [r for r in glue.requests if r[1] == 1]
    assert len(level1) == 1
    warm.run_once()
    assert len([r for r in glue.requests if r[1] == 1]) == 1
    assert sum(r[4] for r in glue.requests) <= 300
    # Its images come: the next texture goes.
    tile = glue.tiles[level1[0][0]]
    for level in (1, 2, 3):
        tile.settle(level)
    warm.run_once()
    assert len([r for r in glue.requests if r[1] == 1]) == 2


def test_the_ring_waits_behind_its_own_cap_and_asks_at_its_priority():
    prepared = [_prep(ROW, COL + 16 * i) for i in range(1, 4)]
    glue = FakeGlue(prepared)
    glue.mip_for = lambda distance, size: 3
    warm = _warm(glue, AO_START_WARM_CAPS="2048,16")
    _level0_read(warm)
    warm.run_once()
    ring = [r for r in glue.requests if r[1] == 3]
    assert len(ring) == 1 and ring[0][2] == warm.settings.ring_priority
    assert warm.counts["start_planned_ring"] == 3
    glue.tiles[ring[0][0]].settle(3)
    warm.run_once()
    assert len([r for r in glue.requests if r[1] == 3]) == 2
    # A ring texture lets go of its tile once its images are here.
    assert (ring[0][0], None) in glue.released


def test_textures_whose_file_holds_the_level_are_skipped():
    prep = _prep()
    glue = FakeGlue([prep])
    glue.files[prep.key] = 0
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    assert glue.jobs == [] and glue.requests == [] and glue.tiles == {}
    assert warm.counts["start_items_in_file"] == 1


def test_memory_tight_takes_no_new_texture():
    glue = FakeGlue([_prep()])
    glue.tight = True
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    assert glue.jobs == [] and glue.tiles == {}
    glue.tight = False
    warm.run_once()
    assert len(glue.jobs) == 1


# ---------------------------------------------------------------------------
# Planning again
# ---------------------------------------------------------------------------

def test_a_moved_focus_drops_what_left_the_plan_and_adds_the_new():
    clock = Clock()
    west = [_prep(ROW, COL - 16 * i) for i in range(0, 3)]
    east = [_prep(ROW, COL + 16 * i) for i in range(20, 23)]
    glue = FakeGlue(west + east)
    glue.mip_for = lambda distance, size: 0 if distance < 30_000 else 9
    warm = _warm(glue, clock=clock)
    _level0_read(warm)
    warm.run_once()
    assert {job.tile.id for job in glue.jobs} == {p.key for p in west}
    first_jobs = list(glue.jobs)
    # X-Plane reads level 0 far to the east: the mean moves there once the
    # western reads leave the window.
    clock.now += 61
    _level0_read(warm, col=COL + 16 * 21)
    warm.run_once()
    assert warm.counts["start_focus_moves"] == 1
    for job in first_jobs:
        assert job.end_reason == "replanned"
    assert {job.tile.id for job in glue.jobs[len(first_jobs):]} == {p.key for p in east}
    assert {key for key, _l in glue.released} == {p.key for p in west}
    assert warm.counts["start_jobs_ended_replanned_l0"] == 3


def test_with_replanning_off_the_first_plan_stays():
    clock = Clock()
    west = [_prep(ROW, COL)]
    east = [_prep(ROW, COL + 16 * 21)]
    glue = FakeGlue(west + east)
    glue.mip_for = lambda distance, size: 0 if distance < 30_000 else 9
    warm = _warm(glue, clock=clock, AO_START_REPLAN="0")
    _level0_read(warm)
    warm.run_once()
    clock.now += 61
    _level0_read(warm, col=COL + 16 * 21)
    warm.run_once()
    assert "start_focus_moves" not in warm.counts
    assert [job.tile.id for job in glue.jobs] == [west[0].key]


def test_the_position_hands_over_and_plans_around_it():
    glue = FakeGlue([_prep(ROW, COL), _prep(ROW, COL + 16 * 30)])
    glue.mip_for = lambda distance, size: 0 if distance < 30_000 else 9
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    lat, lon = _centre(col=COL + 16 * 30)
    glue.cam = (lat, lon, 0.0, 0.0, 0.0)
    warm.run_once()
    assert warm.counts["start_focus_handed_over"] == 1
    assert warm.counts["start_focus_error_m"] > 200_000
    assert warm.counts["start_focus_moves"] == 1
    assert glue.jobs[-1].tile.id == _prep(ROW, COL + 16 * 30).key


# ---------------------------------------------------------------------------
# Reads during the start
# ---------------------------------------------------------------------------

def test_reads_are_counted_ready_waited_or_not_started():
    prep = _prep()
    glue = FakeGlue([prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    tile = glue.tiles[prep.key]
    assert warm.on_level_read(tile, 0, built=False, whole=False, priority=0) == "waited"
    other = FakeTile("other")
    assert warm.on_level_read(other, 1, built=False, whole=False, priority=0) == "unstarted"
    assert warm.on_level_read(other, 2, built=True, whole=True, priority=12) == "ready"
    assert warm.on_level_read(other, 3, built=False) is None
    assert warm.counts["start_python_reads_waited_l0"] == 1
    assert warm.counts["start_python_reads_unstarted_l1"] == 1
    assert warm.counts["start_python_reads_ready_l2"] == 1


def test_a_read_of_a_level_not_started_starts_it_at_the_reads_priority():
    glue = FakeGlue([])
    warm = _warm(glue, AO_START_WARM_CAPS="16,16")
    tile = FakeTile("read-tile", width_chunks=32, base=4)
    assert warm.on_level_read(tile, 1, built=False, whole=False, priority=0) == "unstarted"
    warm.run_once()
    asked = [r for r in glue.requests if r[0] == "read-tile"]
    # The read's level and the coarser ones to the base, at its priority + 1,
    # past the planned caps.
    assert [r[1] for r in asked] == [1, 2, 3, 4]
    assert all(r[2] == 1 for r in asked)
    assert warm.counts["start_python_reads_adopted_l1"] == 1
    # Its level is X-Plane's to build, row by row: no whole build.
    tile.settle(1)
    warm.run_once()
    assert glue.jobs == []


def test_a_level0_read_of_a_planned_texture_raises_its_build():
    prep = _prep()
    glue = FakeGlue([prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    tile = glue.tiles[prep.key]
    warm.on_level_read(tile, 0, built=False, whole=False, priority=0)
    warm.run_once()
    assert glue.raised == [(prep.key, 0, warm.READ_BUILD_PRIORITY, 1)]
    assert warm.READ_BUILD_PRIORITY > getortho.PRIORITY_LIVE


def test_a_read_level_goes_on_beside_a_planned_level0():
    prep = _prep()
    glue = FakeGlue([prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    tile = glue.tiles[prep.key]
    # X-Plane reads level 1 of it while its level 0 builds.
    warm.on_level_read(tile, 1, built=False, whole=False, priority=0)
    warm.run_once()
    assert [r[1] for r in glue.requests] == [1, 2, 3]
    assert len(glue.jobs) == 1 and not glue.jobs[0].done.is_set()


def test_a_whole_level_is_adopted_once_and_a_built_one_not_at_all():
    glue = FakeGlue([])
    warm = _warm(glue)
    tile = FakeTile("t", width_chunks=16)
    warm.on_level_read(tile, 2, built=True, whole=True, priority=12)
    warm.on_level_read(tile, 1, built=False, whole=False, priority=0)
    warm.on_level_read(tile, 1, built=False, whole=False, priority=0)
    assert warm.counts["start_python_reads_adopted_l1"] == 1
    assert "start_python_reads_adopted_l2" not in warm.counts


def test_reads_start_nothing_with_the_switch_off():
    glue = FakeGlue([])
    warm = _warm(glue, AO_START_WARM_READS="0")
    tile = FakeTile("t")
    assert warm.on_level_read(tile, 1, built=False, whole=False, priority=0) == "unstarted"
    warm.run_once()
    assert glue.requests == []


# ---------------------------------------------------------------------------
# The end of the start, and textures that close
# ---------------------------------------------------------------------------

def test_jobs_end_when_the_start_ends():
    prepared = [_prep(ROW, COL + 16 * i) for i in range(0, 3)]
    glue = FakeGlue(prepared)
    glue.mip_for = lambda distance, size: 0
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    assert len(glue.jobs) == 3
    glue.is_starting = False
    warm.run_once()
    assert all(job.end_reason == "start_ended" for job in glue.jobs)
    assert sorted(key for key, _l in glue.released) == sorted(p.key for p in prepared)
    assert warm.counts["start_jobs_ended_start_ended_l0"] == 3
    assert warm.counts["start_warm_ended_start_ended"] == 1
    # Reads no longer count or start anything.
    assert not warm.accepting
    assert warm.on_level_read(glue.tiles[prepared[0].key], 0, False, False, 0) is None
    assert not _level0_read(warm, col=COL + 160)


def test_a_hold_is_let_go_of_only_once_its_job_has_ended():
    prep = _prep()
    glue = FakeGlue([prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    job = glue.jobs[0]
    job.cancel = lambda reason="cancelled": setattr(job, "end_reason", reason)  # a row under way
    glue.is_starting = False
    warm.run_once()
    assert glue.released == []
    job.done.set()
    warm.run_once()
    assert glue.released == [(prep.key, None)]


def test_a_new_start_after_a_jump_begins_again_around_the_new_place():
    glue = FakeGlue([_prep(ROW, COL), _prep(ROW, COL + 16 * 30)])
    glue.mip_for = lambda distance, size: 0 if distance < 30_000 else 9
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    glue.is_starting = False
    warm.run_once()
    glue.is_starting = True
    glue.cam = (*_centre(col=COL + 16 * 30), 0.0, 0.0, 0.0)
    warm.run_once()
    assert warm.accepting and warm.estimate.source == "position"
    assert warm.counts["start_focus_set"] == 2
    assert warm.counts["start_focus_source_position"] == 1
    assert glue.jobs[-1].tile.id == _prep(ROW, COL + 16 * 30).key
    assert not glue.jobs[-1].done.is_set()


def test_a_texture_that_closes_ends_its_work():
    prep = _prep(ROW, COL + 32)
    glue = FakeGlue([_prep(), prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    tile = glue.tiles[prep.key]
    asked = len(glue.requests)
    tile.closed = True
    tile.settle(warm._items[prep.key].target)
    warm.run_once()
    assert warm._items[prep.key].done
    assert warm.counts["start_items_closed"] == 1
    assert len(glue.requests) == asked
    assert not [job for job in glue.jobs if job.tile is tile]
    assert (prep.key, None) in glue.released


def test_prefetch_switched_off_ends_the_work_and_keeps_the_focus():
    glue = FakeGlue([_prep()])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    glue.is_allowed = False
    warm.run_once()
    assert glue.jobs[0].end_reason == "prefetch_off"
    assert glue.withdrawn and glue.withdrawn[0][:3] == (_prep().key, 0, None)
    glue.is_allowed = True
    warm.run_once()
    assert warm.estimate.focus is not None
    # Planned again around the same focus: the work goes on.
    assert len(glue.jobs) == 2 and not glue.jobs[1].done.is_set()
    assert warm.counts["start_plans_again"] == 1
    assert warm.counts["start_focus_set"] == 1
    # The start ending does not plan again.
    glue.is_starting = False
    warm.run_once()
    glue.is_starting = True
    warm.run_once()
    assert warm.estimate.due() is None and len(glue.jobs) == 2


def test_the_thread_starts_and_stops():
    glue = FakeGlue([])
    warm = _warm(glue)
    thread = warm.start()
    assert thread.is_alive() and warm.start() is thread
    warm.stop()
    assert not thread.is_alive()
    off = start_focus.StartWarm(glue, settings=_settings(AO_START_WARM=0))
    assert off.start() is None


# ---------------------------------------------------------------------------
# getortho's side
# ---------------------------------------------------------------------------

def test_note_texture_wanted_feeds_the_focus(monkeypatch):
    warm = _warm(FakeGlue([]))
    monkeypatch.setattr(getortho, "start_warm_state", warm)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    getortho.note_texture_wanted(f"{ROW}_{COL}_{ZOOM}", ROW, COL, ZOOM, 8192, 0)
    assert warm.estimate.focus == pytest.approx(_centre())
    assert warm.estimate.source == "level0"


def test_note_start_level_read_passes_the_reads_priority(monkeypatch):
    warm = _warm(FakeGlue([]))
    monkeypatch.setattr(getortho, "start_warm_state", warm)
    tile = types.SimpleNamespace(
        id="t", dds=types.SimpleNamespace(mipmap_list=[types.SimpleNamespace(retrieved=False)] * 3)
    )
    from autoortho import wait_bands

    kind = getortho._note_start_level_read(tile, 2, False, wait_bands.MIDDLE)
    assert kind == "unstarted"
    (adopted,) = warm._adopt
    assert adopted == (tile, 2, int(wait_bands.chunk_priority(wait_bands.MIDDLE, 2)))


def test_a_start_build_is_never_a_live_build(monkeypatch):
    seen = {}

    def build_level_ahead(tile, mipmap, **kwargs):
        seen.update(kwargs, mipmap=mipmap)
        return "job"

    monkeypatch.setattr(getortho, "build_level_ahead", build_level_ahead)
    glue = getortho._StartWarmGlue()
    assert glue.start_job(object(), 0, getortho.PRIORITY_LIVE, 0, 45) == "job"
    assert seen["priority"] == getortho.PRIORITY_ROW_AHEAD
    assert seen["reason"] == "start" and seen["purpose"] == "start"
    # Its rows never go ahead of a read's job's rows (behind the middle
    # reads): asked for at 0 (a near read + 1 was 1), they go at the window's.
    assert seen["chunk_priority"] == getortho.ROW_AHEAD_WINDOW_PRIORITY
    assert seen["rest_priority"] == 45
    # A planned level keeps its rank inside the warm's band.
    assert glue.start_job(object(), 0, 2, 38, None) == "job"
    assert seen["chunk_priority"] == 38 and seen["rest_priority"] is None
    # A far texture's rows: after its own band's reads.
    far = types.SimpleNamespace(_row_ahead_chunk_priority=lambda: 31)
    assert glue.start_job(far, 0, 2, 1, 50) == "job"
    assert seen["chunk_priority"] == 31


def test_a_cancelled_start_build_never_runs():
    calls = []
    tile = types.SimpleNamespace(
        _build_level_exact=lambda *a, **k: calls.append((a, k)) or True
    )
    job = getortho._StartLevelBuild(tile, 1, 2)
    assert job.cancel("start_ended") is True
    job.run()
    assert calls == [] and job.done.is_set() and job.end_reason == "start_ended"
    job = getortho._StartLevelBuild(tile, 1, 2, thread_cap=3)
    job.run()
    ((args, kwargs),) = calls
    assert args == (1, 2) and job.end_reason == "finished"
    # Its slot goes as a live build's once a read waits for it.
    assert kwargs == {"urgent": job.urgent, "thread_cap": 3}
    assert not job.urgent.is_set()
    job.hurry()
    assert job.urgent.is_set()


def test_a_start_build_finds_a_build_under_way_busy():
    tile = types.SimpleNamespace(_build_level_exact=lambda *a, **k: None)
    job = getortho._StartLevelBuild(tile, 1, 2)
    job.run()
    assert job.end_reason == "busy"


def test_a_start_build_under_way_is_not_stopped():
    started, release = threading.Event(), threading.Event()

    def build(*a, **k):
        started.set()
        release.wait(5)
        return True

    job = getortho._StartLevelBuild(types.SimpleNamespace(_build_level_exact=build), 1, 2)
    thread = threading.Thread(target=job.run)
    thread.start()
    assert started.wait(5)
    assert job.running and job.cancel("replanned") is False
    release.set()
    thread.join(5)
    assert job.end_reason == "finished"


class _Level0Grid:
    zoom, width, closed = 17, 2, False

    def __init__(self, height):
        self.height = height

    def ensure_rows(self, start, end):
        return [types.SimpleNamespace(row=r, ready=FakeEvent()) for r in range(start, end + 1)]


class _Level0Tile:
    """A tile the row scheduler builds level 0 of (its requests recorded)."""

    max_zoom = 17
    _closed = False
    refs = 0

    def __init__(self, seen, rows=20):
        self.id = f"t{len(seen)}"
        self.seen = seen
        self._lock = threading.RLock()
        self._read_ahead_zooms = set()
        self._row_ahead_jobs = {}
        self.dds = types.SimpleNamespace(
            mipmap_list=[types.SimpleNamespace(retrieved=False, length=100 * rows)]
        )
        self.coordinator = getortho.MipmapBuildCoordinator(rows)
        self.grid = _Level0Grid(rows)

    def _get_mipmap_build_coordinator(self, mipmap):
        return self.coordinator

    def _get_chunk_grid(self, zoom):
        return self.grid

    def _request_row_images(self, chunks, priority, **kwargs):
        self.seen.append(("rows", [c.row for c in chunks], priority, kwargs))
        return len(chunks)

    def _queue_level_rows(self, grid, first_row, priority, **kwargs):
        self.seen.append(("rest", first_row, priority, kwargs))


@pytest.fixture
def level0_scheduler(monkeypatch):
    monkeypatch.setattr(
        getortho, "_get_native_dds",
        lambda: types.SimpleNamespace(build_partial_mipmap=object()),
    )
    scheduler = getortho.RowAheadScheduler(workers=1)
    monkeypatch.setattr(scheduler, "_ensure_workers_locked", lambda: None)
    yield scheduler
    scheduler.stop()


def _next_request(scheduler, job):
    with scheduler._cond:
        task = scheduler._task_for_locked(job)
    assert task is not None and task[0] == "request"
    scheduler._request(job, task[2], task[3])
    return task


def test_the_scheduler_names_the_jobs_download_purpose(level0_scheduler):
    scheduler = level0_scheduler
    seen = []
    tile = _Level0Tile(seen)
    job = scheduler.start(tile, 0, priority=2, chunk_priority=36, rest_priority=45,
                          window=2, reason="start", purpose="start")
    _next_request(scheduler, job)
    assert seen == [
        ("rows", [0], 36, {"purpose": "start"}),
        ("rows", [1], 36, {"purpose": "start"}),
        ("rest", 2, 45, {"purpose": "start"}),
    ]
    assert job.rest_queued
    seen.clear()
    other = types.SimpleNamespace(
        **{k: getattr(job, k) for k in ("tile", "mipmap", "order", "chunk_priority",
                                        "rest_priority", "state", "PENDING")},
        purpose=None,
    )
    scheduler._watch = lambda *a: None
    scheduler._request(other, [1], True)
    assert seen == [("rows", [1], 36, {}), ("rest", 2, 45, {})]


def test_a_window_only_level0_job_queues_no_rest_until_a_read_wants_it(level0_scheduler):
    """The start warm's planned level 0: the images of the rows it builds
    next only, so its outstanding images stay within the warm's cap."""
    scheduler = level0_scheduler
    seen = []
    tile = _Level0Tile(seen)
    job = scheduler.start(tile, 0, priority=2, chunk_priority=36, rest_priority=None,
                          window=2, reason="start", purpose="start")
    assert 17 in tile._read_ahead_zooms  # the reads leave the rest to the job
    _next_request(scheduler, job)
    assert [entry[0] for entry in seen] == ["rows", "rows"]
    assert not job.rest_queued
    seen.clear()
    # X-Plane reads row 0: the rest is asked for at the read-ahead's priority.
    assert scheduler.note_read(tile, 0, 0, 0) == "unbuilt"
    assert job.rest_priority == getortho.PRIORITY_READ_AHEAD
    _next_request(scheduler, job)
    assert seen == [
        ("rows", [2], 36, {"purpose": "start"}),
        ("rest", 3, getortho.PRIORITY_READ_AHEAD, {"purpose": "start"}),
    ]
    assert job.rest_queued


def test_a_window_only_job_raised_by_a_read_request_queues_the_rest(level0_scheduler):
    scheduler = level0_scheduler
    seen = []
    tile = _Level0Tile(seen)
    job = scheduler.start(tile, 0, priority=2, chunk_priority=36, rest_priority=None,
                          window=2, reason="start", purpose="start")
    _next_request(scheduler, job)
    seen.clear()
    # The warm raises it for a read: the same job, the rest at 50.
    assert scheduler.start(tile, 0, priority=1, chunk_priority=1, rest_priority=50,
                           reason="start") is job
    assert (job.priority, job.chunk_priority, job.rest_priority) == (1, 1, 50)
    assert job.saved is None  # its own job: nothing to give back
    _next_request(scheduler, job)
    assert seen == [("rest", 2, 50, {"purpose": "start"})]


def test_a_window_only_job_that_ends_leaves_the_rest_to_the_reads(level0_scheduler):
    scheduler = level0_scheduler
    tile = _Level0Tile([])
    job = scheduler.start(tile, 0, priority=2, chunk_priority=36, rest_priority=None,
                          reason="start")
    job.cancel("replanned")
    assert job.done.is_set()
    assert 17 not in tile._read_ahead_zooms


def test_the_warm_on_a_reads_job_keeps_its_lead_and_window(level0_scheduler):
    scheduler = level0_scheduler
    tile = _Level0Tile([])
    job = scheduler.start(tile, 0, priority=getortho.PRIORITY_ROW_AHEAD, chunk_priority=10,
                          max_lead=4, follow_reads=True, reason="read", read_front=0)
    glue = getortho._StartWarmGlue()
    # The warm's request (build_level_ahead): whole and at 1, it streamed the
    # whole level ahead of the other textures' middle reads. The job stays
    # the read's: its lead behind the reads and its rows' priority.
    assert scheduler.start(tile, 0, priority=1, chunk_priority=1, rest_priority=50,
                           follow_reads=False, reason="start") is job
    assert (job.follow_reads, job.max_lead, job.chunk_priority) == (True, 4, 10)
    assert job.priority == getortho.PRIORITY_ROW_AHEAD
    assert job.reason == "read"
    # Nothing was changed, nothing to give back.
    assert job.saved is None
    assert glue.give_back(job) is False
    assert glue.give_back(object()) is False


def test_a_reads_job_the_warm_made_sooner_gets_its_priority_back(level0_scheduler):
    scheduler = level0_scheduler
    tile = _Level0Tile([])
    job = scheduler.start(tile, 0, priority=3, chunk_priority=10,
                          max_lead=4, follow_reads=True, reason="read", read_front=0)
    glue = getortho._StartWarmGlue()
    assert scheduler.start(tile, 0, priority=1, chunk_priority=1, rest_priority=50,
                           follow_reads=False, reason="start") is job
    assert (job.follow_reads, job.max_lead, job.priority, job.chunk_priority) == (
        True, 4, 1, 10
    )
    assert glue.give_back(job)  # through the job's own scheduler
    assert (job.follow_reads, job.max_lead, job.priority, job.chunk_priority) == (
        True, 4, 3, 10
    )
    assert not scheduler.restore(job)  # once


def test_a_planned_level0_job_moves_up_but_never_down(level0_scheduler):
    scheduler = level0_scheduler
    tile = _Level0Tile([])
    job = scheduler.start(tile, 0, priority=5, chunk_priority=40, rest_priority=None,
                          reason="start")
    assert getortho._StartWarmGlue().raise_job(job, 3, 38)
    assert (job.priority, job.chunk_priority) == (3, 38)
    scheduler.raise_job(job, 9, 45)
    assert (job.priority, job.chunk_priority) == (3, 38)
    job.cancel()
    assert not scheduler.raise_job(job, 2, 36)


@pytest.fixture
def real_tile(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    yield tile
    try:
        tile.close()
    except Exception:
        pass


def test_a_start_level0_build_leaves_an_incomplete_row_unbuilt(real_tile, monkeypatch):
    """A row whose images have not all come is left to the reads, never
    painted (rows are built at the start's priority, never a live one)."""
    tile = real_tile
    width = tile.chunks_per_row
    monkeypatch.setattr(
        tile, "_collect_row_chunk_jpegs",
        lambda *args, **kwargs: ([b"jpeg"] * (width - 1) + [None], width, 1),
    )
    built = []
    native = types.SimpleNamespace(
        build_partial_mipmap=lambda **kwargs: built.append(kwargs),
        build_partial_mipmap_v2=lambda **kwargs: built.append(kwargs),
    )
    monkeypatch.setattr(getortho, "_get_native_dds", lambda: native)
    scheduler = getortho.RowAheadScheduler(workers=1)
    monkeypatch.setattr(scheduler, "_ensure_workers_locked", lambda: None)
    monkeypatch.setattr(getortho, "row_ahead_scheduler", scheduler)
    glue = getortho._StartWarmGlue()
    job = glue.start_job(tile, 0, start_focus.StartWarm.PLAN_BUILD_PRIORITY, 36, 45)
    assert job is not None and job.priority != getortho.PRIORITY_LIVE
    assert job.purpose == "start" and job.reason == "start"
    assert tile._build_level_unit(job, 0) == "unbuilt"
    assert built == []
    assert 0 not in tile._get_mipmap_build_coordinator(0).covered_rows
    assert not tile.dds.mipmap_list[0].retrieved
    scheduler.stop()


def test_a_start_whole_build_without_every_image_builds_nothing(real_tile, monkeypatch):
    """Levels above 0: nothing downloaded, waited for or painted; the
    Python path (which paints after its budget) never runs."""
    tile = real_tile
    level = 1
    grid = tile._get_chunk_grid(tile.max_zoom - level)
    chunks = grid.ensure_all()
    for chunk in chunks[1:]:
        chunk.set_cached_data(b"jpeg")
    calls = []
    native = types.SimpleNamespace(
        build_single_mipmap=lambda *a, **k: calls.append("native"),
        build_all_mipmaps_native=lambda *a, **k: calls.append("native"),
    )
    monkeypatch.setattr(getortho, "_get_native_dds", lambda: native)
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    monkeypatch.setattr(
        tile, "get_img", lambda *a, **k: (_ for _ in ()).throw(AssertionError("painted"))
    )
    submitted = []
    monkeypatch.setattr(
        getortho, "chunk_getter",
        types.SimpleNamespace(submit=lambda chunk: submitted.append(chunk), promote=None),
    )
    assert tile._build_level_exact(level, 2) is False
    assert calls == [] and submitted == []
    assert not tile.dds.mipmap_list[level].retrieved
    coordinator = tile._get_mipmap_build_coordinator(level)
    assert coordinator.state == getortho.MipmapBuildCoordinator.IDLE


def test_the_glue_asks_for_a_levels_images_in_the_live_lane(real_tile, monkeypatch):
    tile = real_tile
    submitted = []
    monkeypatch.setattr(
        getortho, "chunk_getter",
        types.SimpleNamespace(submit=lambda chunk: submitted.append(chunk) or True,
                              promote=lambda chunk, priority: False),
    )
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    glue = getortho._StartWarmGlue()
    chunks, pending, asked = glue.request(tile, 2, 37, True)
    assert len(chunks) == glue.level_images(tile, 2) == len(pending) == len(submitted)
    assert asked == len(submitted)
    for chunk in submitted:
        assert chunk.priority == 37 and chunk.prefetch is False
        assert chunk.fetch_purpose == "start"
        assert chunk.zoom == tile.max_zoom - 2
    assert glue.whole_ready(tile, 2) is None
    for chunk in chunks:
        chunk.set_cached_data(b"jpeg")
    assert glue.whole_ready(tile, 2) == "images"


def test_the_glue_sees_a_read_building_rows(real_tile):
    tile = real_tile
    glue = getortho._StartWarmGlue()
    assert not glue.level_busy(tile, 1)
    coordinator = tile._get_mipmap_build_coordinator(1)
    action, revision = coordinator.begin_partial(0, 0, getortho.time.monotonic())
    assert action == "build"
    assert glue.level_busy(tile, 1)
    coordinator.finish_partial(0, 0, revision, False)
    assert not glue.level_busy(tile, 1)


def test_the_glue_finds_a_level_at_hand(real_tile):
    tile = real_tile
    glue = getortho._StartWarmGlue()
    assert not glue.at_hand(tile, 1)
    tile.dds.mipmap_list[1].retrieved = True
    assert glue.at_hand(tile, 1)
    assert glue.last_level(tile) <= tile.max_mipmap
    assert glue.window_images(tile) == getortho.ROW_AHEAD_WINDOW * tile.chunks_per_row


def test_the_glue_prepares_a_loaded_texture(monkeypatch):
    cacher = types.SimpleNamespace(
        _resolve_maptype=lambda row, col, maptype, zoom: "EOX",
        _get_target_zoom_level=lambda zoom, row=None, col=None: 17,
    )
    monkeypatch.setattr(getortho.spatial_prefetcher, "_tile_cacher", cacher)
    prep = getortho._StartWarmGlue().prepare((ROW, COL, "BI", ZOOM, 0.0, 0.0))
    assert prep.key == f"{ROW}_{COL}_EOX_{ZOOM}"
    assert prep.texture == (ROW, COL, "EOX", ZOOM)
    assert prep.width == 8192 and prep.max_zoom == 17
    assert (prep.lat, prep.lon) == pytest.approx(_centre())


def test_the_warm_goes_to_the_base_level_only(real_tile):
    """Item 6: the levels coarser than the base (the load level) are halved
    from it, so the warm asks for nothing past it."""
    glue = getortho._StartWarmGlue()
    assert glue.last_level(real_tile) == real_tile.base_mipmap == 3


def test_levels_the_file_holds_are_installed_not_built(real_tile, monkeypatch):
    """Item 4: a level the texture's cache file holds goes into the tile."""
    tile = real_tile
    installed = []

    def install(level, why="read", held=None):
        installed.append((level, why))
        tile.dds.mipmap_list[level].retrieved = True
        return True

    monkeypatch.setattr(tile, "_install_file_levels", install)
    monkeypatch.setattr(
        tile, "_try_native_mipmap_build",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("built")),
    )
    assert getortho._StartWarmGlue().at_hand(tile, 2)
    assert tile._build_level_exact(1, 2)
    assert installed == [(2, "start"), (1, "start")]


# ---------------------------------------------------------------------------
# Review fixes: ranks, withdrawn images, ends, memory, late textures, counters
# ---------------------------------------------------------------------------

def test_the_planned_level0_builds_go_nearest_first_by_rank():
    prepared = [_prep(ROW, COL + 16 * i) for i in range(0, 5)]
    glue = FakeGlue(prepared)
    glue.mip_for = lambda distance, size: 0
    warm = _warm(glue, AO_START_WARM_HEAVY="3", AO_START_WARM_CAPS="100000,512")
    _level0_read(warm)
    warm.run_once()
    jobs = _jobs_at(glue, 0)
    assert [job.tile.id for job in jobs] == [p.key for p in prepared[:3]]
    assert [(job.build_priority, job.chunk_priority) for job in jobs] == [
        (2, 36), (3, 37), (4, 38)
    ]
    assert all(job.rest_priority is None for job in jobs)
    jobs[0].finish()
    warm.run_once()
    # The ones behind move up; the next one goes behind them.
    assert glue.moved == [(prepared[1].key, 2, 36), (prepared[2].key, 3, 37)]
    new = _jobs_at(glue, 0)[3]
    assert new.tile.id == prepared[3].key
    assert (new.build_priority, new.chunk_priority) == (4, 38)
    assert warm.counts["start_jobs_moved_up_l0"] == 2
    warm.run_once()
    assert len(glue.moved) == 2  # once


def test_dropped_work_takes_its_waiting_images_back():
    prepared = [_prep(ROW, COL), _prep(ROW, COL + 32)]
    glue = FakeGlue(prepared)
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    far = prepared[1].key
    target = warm._items[far].target
    images = glue.level_images(glue.tiles[far], target)
    glue.is_starting = False
    warm.run_once()
    low, high = 36, 47
    assert (prepared[0].key, 0, None, low, high) in glue.withdrawn
    assert (far, target, images, low, high) in glue.withdrawn
    assert warm.counts[f"start_images_withdrawn_l{target}"] == images


def test_a_moved_plan_takes_back_what_it_dropped():
    clock = Clock()
    west = [_prep(ROW, COL)]
    east = [_prep(ROW, COL + 16 * 21)]
    glue = FakeGlue(west + east)
    glue.mip_for = lambda distance, size: 0 if distance < 30_000 else 9
    warm = _warm(glue, clock=clock)
    _level0_read(warm)
    warm.run_once()
    clock.now += 61
    _level0_read(warm, col=COL + 16 * 21)
    warm.run_once()
    assert [entry[:3] for entry in glue.withdrawn] == [(west[0].key, 0, None)]


def test_a_reads_job_made_whole_is_given_back_when_the_start_ends():
    prep = _prep()
    glue = FakeGlue([prep])
    warm = _warm(glue)
    tile = glue.tile(prep)
    read_job = FakeJob(tile, 0, 1, 0, 50)
    read_job.reason = "read"
    tile.jobs[0] = read_job
    _level0_read(warm)
    warm.run_once()
    step = warm._items[prep.key].steps[0]
    assert step.job is read_job and not step.owned
    assert warm.counts["start_jobs_raised_l0"] == 1
    glue.is_starting = False
    warm.run_once()
    assert glue.given_back == [(prep.key, 0)]
    assert not read_job.done.is_set()  # the read's: it goes on
    assert glue.withdrawn == []  # its images are the read's
    assert glue.released == []  # held until it ends
    read_job.finish()
    warm.run_once()
    assert glue.released == [(prep.key, None)]


def test_memory_tight_is_counted_once_per_texture_and_waits_idle():
    glue = FakeGlue(_ring(2))
    glue.tight = True
    warm = _warm(glue)
    _level0_read(warm)
    delays = [warm.run_once() for _ in range(25)]
    assert warm._order and glue.tiles == {}
    assert warm.counts["start_items_memory_tight"] == len(warm._order)
    assert set(delays) == {warm.IDLE_S}
    glue.tight = False
    assert warm.run_once() == warm.TICK_S
    assert glue.jobs


def test_memory_tight_lets_go_of_finished_textures_nobody_reads():
    prepared = [_prep(ROW, COL), _prep(ROW, COL + 16)]
    glue = FakeGlue(prepared)
    glue.mip_for = lambda distance, size: 0
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    for tile in glue.tiles.values():
        tile.built.update({1, 2, 3})
    for job in list(glue.jobs):
        job.finish()
    warm.run_once()
    assert all(item.done and item.held for item in warm._items.values())
    assert glue.released == []  # kept for X-Plane's reads
    glue.read_open = {prepared[0].key}
    glue.tight = True
    warm.run_once()
    assert glue.released == [(prepared[1].key, 0)]
    assert warm.counts["start_holds_let_go_memory_tight"] == 1


def test_textures_loaded_after_the_plan_join_it():
    clock = Clock()
    first = _prep()
    glue = FakeGlue([first])
    warm = _warm(glue, clock=clock)
    _level0_read(warm)
    warm.run_once()
    late = _prep(ROW, COL + 16)  # the neighbour, its .ter opened later
    glue.preps[late.texture] = late
    warm.run_once()
    assert late.key not in warm._items  # looked for once a second
    clock.now += warm.PREPARE_EVERY_S
    warm.run_once()
    assert late.key in warm._items and warm.plans == 1
    assert warm.counts["start_planned_late_l0"] == 1
    assert late.key in {job.tile.id for job in glue.jobs}


def test_late_textures_stay_within_the_memory_budget():
    clock = Clock()
    first = _prep()
    glue = FakeGlue([first])
    budget = first.memory_bytes(0) + 1
    warm = _warm(glue, clock=clock, AO_START_WARM_MEMORY_MB=str(budget / (1 << 20)))
    _level0_read(warm)
    warm.run_once()
    late = _prep(ROW, COL + 16)
    glue.preps[late.texture] = late
    clock.now += warm.PREPARE_EVERY_S
    warm.run_once()
    assert late.key not in warm._items
    assert warm.counts["start_planned_over_budget"] == 1


def test_the_memory_budget_counts_the_images_too():
    prep = _prep()
    assert prep.memory_bytes(0) == (
        prep.chain_bytes(0) + 1024 * start_focus.IMAGE_BYTES
    )
    assert prep.memory_bytes(2) == prep.chain_bytes(2) + 64 * start_focus.IMAGE_BYTES


def test_a_whole_build_that_found_the_level_busy_is_tried_again():
    prep = _prep(ROW, COL + 32)
    glue = FakeGlue([_prep(), prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    target = warm._items[prep.key].target
    tile = glue.tiles[prep.key]
    tile.settle(target)
    warm.run_once()
    (job,) = [job for job in glue.jobs if job.tile is tile]
    job.finish(built=False, reason="busy")
    warm.run_once()
    warm.run_once()
    jobs = [job for job in glue.jobs if job.tile is tile]
    assert [job.level for job in jobs] == [target, target]
    assert warm.counts[f"start_whole_deferred_l{target}"] == 1
    assert f"start_jobs_ended_busy_l{target}" not in warm.counts


def test_a_level_a_read_keeps_building_is_deferred_once():
    prep = _prep(ROW, COL + 32)
    glue = FakeGlue([_prep(), prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    target = warm._items[prep.key].target
    glue.busy.add((prep.key, target))
    glue.tiles[prep.key].settle(target)
    for _ in range(10):
        warm.run_once()
    assert warm.counts[f"start_whole_deferred_l{target}"] == 1


def test_a_read_of_a_level_built_whole_hurries_its_build():
    prep = _prep(ROW, COL + 32)
    glue = FakeGlue([_prep(), prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    target = warm._items[prep.key].target
    tile = glue.tiles[prep.key]
    tile.settle(target)
    warm.run_once()
    (job,) = [job for job in glue.jobs if job.tile is tile]
    assert not job.urgent.is_set()
    warm.on_level_read(tile, target, built=False, whole=False, priority=12)
    warm.run_once()
    assert job.urgent.is_set()
    assert warm.counts[f"start_builds_hurried_l{target}"] == 1


def test_a_level0_read_does_not_hurry_a_coarser_whole_build():
    prep = _prep(ROW, COL + 32)
    glue = FakeGlue([_prep(), prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    target = warm._items[prep.key].target
    tile = glue.tiles[prep.key]
    tile.settle(target)
    warm.run_once()
    (job,) = [job for job in glue.jobs if job.tile is tile]
    warm.on_level_read(tile, 0, built=False, whole=False, priority=0)
    warm.run_once()
    assert not job.urgent.is_set()


def test_the_images_of_a_texture_xplane_reads_stay_queued():
    prep = _prep()
    glue = FakeGlue([prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    warm.on_level_read(glue.tiles[prep.key], 0, built=False, whole=False, priority=0)
    warm.run_once()
    glue.is_starting = False
    warm.run_once()
    assert glue.jobs[0].end_reason == "start_ended"
    assert glue.withdrawn == []


def test_a_raise_keeps_the_job_it_gets():
    prep = _prep()
    glue = FakeGlue([prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    tile = glue.tiles[prep.key]
    other = FakeJob(tile, 0, 1, 1, 50)
    other.reason = "read"
    glue.start_job = lambda *args: other
    warm.on_level_read(tile, 0, built=False, whole=False, priority=0)
    warm.run_once()
    step = warm._items[prep.key].steps[0]
    assert step.job is other and not step.owned
    assert warm.counts["start_jobs_raised_by_read_l0"] == 1


def test_a_dropped_whole_build_under_way_is_counted_when_it_ends():
    prep = _prep(ROW, COL + 32)
    glue = FakeGlue([_prep(), prep])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    target = warm._items[prep.key].target
    tile = glue.tiles[prep.key]
    tile.settle(target)
    warm.run_once()
    (job,) = [job for job in glue.jobs if job.tile is tile]
    job.running = True
    glue.is_starting = False
    warm.run_once()
    assert f"start_jobs_ended_start_ended_l{target}" not in warm.counts
    assert (prep.key, None) not in glue.released  # held until it ends
    job.running = False
    job.finish()
    warm.run_once()
    assert warm.counts[f"start_jobs_finished_l{target}"] == 1
    assert warm.counts[f"start_levels_built_l{target}"] == 1
    assert (prep.key, None) in glue.released


def test_a_level0_job_that_finishes_with_rows_left_is_not_counted_built():
    glue = FakeGlue([_prep()])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    glue.jobs[0].finish(built=False)
    warm.run_once()
    assert warm.counts["start_jobs_finished_l0"] == 1
    assert "start_levels_built_l0" not in warm.counts


def test_images_on_their_way_for_others_are_not_counted_asked():
    prep = _prep(ROW, COL + 32)
    glue = FakeGlue([prep])
    glue.queued_elsewhere = 10
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    target = warm._items[prep.key].target
    images = glue.level_images(glue.tiles[prep.key], target)
    assert warm.counts[f"start_images_asked_l{target}"] == images - 10


def test_the_level0_focus_averages_across_the_antimeridian():
    estimate = start_focus.FocusEstimate(clock=Clock())
    estimate.note_read(ROW, 0, ZOOM, 8192, 0)
    estimate.note_read(ROW, (1 << ZOOM) - 16, ZOOM, 8192, 0)
    _lat, lon = estimate.focus
    assert abs(abs(lon) - 180.0) < 0.1


def test_stop_never_ends_the_start_beside_a_round_under_way():
    entered, release = threading.Event(), threading.Event()
    glue = FakeGlue([_prep()])
    warm = _warm(glue)
    _level0_read(warm)
    warm.run_once()
    (job,) = glue.jobs

    def slow():
        entered.set()
        release.wait(5)
        return True

    glue.allowed = slow
    thread = warm.start()
    assert entered.wait(5)
    warm.stop(timeout=0.05)
    assert job.end_reason is None  # the round under way ends it as it leaves
    release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert job.end_reason == "stopped"


# ---------------------------------------------------------------------------
# Review fixes: getortho's side
# ---------------------------------------------------------------------------

def test_a_whole_build_never_takes_a_level_a_read_builds_rows_of():
    coordinator = getortho.MipmapBuildCoordinator(4)
    action, revision = coordinator.begin_partial(0, 0, getortho.time.monotonic())
    assert action == "build"
    assert coordinator.begin_full_if_idle() == ("busy", None)
    assert coordinator.can_commit_partial(revision)  # the read's rows still go in
    coordinator.finish_partial(0, 0, revision, True)
    action, whole = coordinator.begin_full_if_idle()
    assert action == "build"
    assert coordinator.begin_full_if_idle() == ("busy", None)
    coordinator.finish_full(whole, True)
    assert coordinator.begin_full_if_idle()[0] == "complete"


def test_a_read_that_waits_for_a_start_build_raises_it():
    coordinator = getortho.MipmapBuildCoordinator(4)
    urgent = threading.Event()
    action, revision = coordinator.begin_full_if_idle(urgent=urgent)
    assert action == "build"
    # One that cannot wait does not raise it.
    assert coordinator.begin_full(getortho.time.monotonic()) == ("timeout", None)
    assert not urgent.is_set()
    results = []
    reader = threading.Thread(
        target=lambda: results.append(
            coordinator.begin_partial(0, 0, getortho.time.monotonic() + 5)
        )
    )
    reader.start()
    assert urgent.wait(5)
    coordinator.finish_full(revision, True)
    reader.join(5)
    assert results == [("covered", revision)]
    # A whole read waiting raises it too.
    coordinator = getortho.MipmapBuildCoordinator(4)
    urgent = threading.Event()
    _action, revision = coordinator.begin_full_if_idle(urgent=urgent)
    reader = threading.Thread(
        target=lambda: coordinator.begin_full(getortho.time.monotonic() + 5)
    )
    reader.start()
    assert urgent.wait(5)
    coordinator.finish_full(revision, False)
    reader.join(5)


def test_an_exact_build_is_busy_beside_a_reads_rows(real_tile):
    coordinator = real_tile._get_mipmap_build_coordinator(1)
    action, revision = coordinator.begin_partial(0, 0, getortho.time.monotonic())
    assert action == "build"
    assert real_tile._build_level_exact(1, 2) is None
    assert coordinator.can_commit_partial(revision)
    coordinator.finish_partial(0, 0, revision, False)


def test_an_exact_build_takes_its_slot_behind_the_reads(real_tile, monkeypatch):
    seen = {}

    def build(mipmap, time_budget, **kwargs):
        seen.update(kwargs, mipmap=mipmap)
        return False

    monkeypatch.setattr(real_tile, "_try_native_mipmap_build", build)
    urgent = threading.Event()
    assert real_tile._build_level_exact(1, 5, urgent=urgent, thread_cap=3) is False
    assert seen == {
        "mipmap": 1, "maxwait": 0.0, "build_priority": 5, "thread_cap": 3,
        "urgent": urgent, "exact": True,
    }
    coordinator = real_tile._get_mipmap_build_coordinator(1)
    assert coordinator.state == getortho.MipmapBuildCoordinator.IDLE


def _painted_level_native(tile, level):
    levels = tile.dds.mipmap_list
    count = tile.dds.smallest_mm - level + 1
    datas = [b"\x11" * levels[level + i].length for i in range(count)]
    result = types.SimpleNamespace(
        success=True, data=datas[0], mipmap_count=count,
        get_mipmap_data=lambda i: datas[i],
    )
    return types.SimpleNamespace(
        build_single_mipmap=lambda *a, **k: result,
        build_all_mipmaps_native=lambda *a, **k: result,
    )


def test_an_exact_build_installs_nothing_with_an_image_that_does_not_decode(
    real_tile, monkeypatch
):
    tile = real_tile
    level = 1
    for chunk in tile._get_chunk_grid(tile.max_zoom - level).ensure_all():
        chunk.set_cached_data(b"jpeg")
    native = _painted_level_native(tile, level)
    monkeypatch.setattr(getortho, "_get_native_dds", lambda: native)
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    monkeypatch.setattr(getortho, "painted_missing_chunks", lambda *a, **k: [0])
    monkeypatch.setattr(tile, "_confirm_corrupt_chunks", lambda corrupt, get: corrupt)
    monkeypatch.setattr(tile, "_derive_levels_from_mm0", lambda *a, **k: False)
    levels = tile.dds.mipmap_list
    assert tile._build_level_exact(level, 2) is False
    assert not levels[level].retrieved and level not in tile._green_mipmaps
    coordinator = tile._get_mipmap_build_coordinator(level)
    assert coordinator.state == getortho.MipmapBuildCoordinator.IDLE
    # A read's build (not exact) puts it in, painted, and says so.
    assert tile._try_native_mipmap_build(level, getortho.TimeBudget(0.0), maxwait=0.0)
    assert levels[level].retrieved and level in tile._green_mipmaps


def test_the_derive_takes_the_callers_build_slot(real_tile, monkeypatch):
    tile = real_tile
    seen = {}

    def derive(mipmap, native, **kwargs):
        seen.update(kwargs, mipmap=mipmap)
        return True

    flag = getortho.streaming_options.flag
    monkeypatch.setattr(
        getortho.streaming_options, "flag",
        lambda name: True if name == "real_from_index" else flag(name),
    )
    monkeypatch.setattr(tile, "_probe_chunk_cache_ratio", lambda zoom: 0.0)
    monkeypatch.setattr(tile, "_derive_levels_from_mm0", derive)
    monkeypatch.setattr(
        getortho, "_get_native_dds",
        lambda: types.SimpleNamespace(build_single_mipmap=lambda *a, **k: None),
    )
    urgent = threading.Event()
    assert tile._try_native_mipmap_build(
        1, None, build_priority=7, thread_cap=2, urgent=urgent
    )
    assert seen == {"mipmap": 1, "priority": 7, "cap": 2, "urgent": urgent}


def test_the_derive_asks_for_the_slot_it_is_given(real_tile, monkeypatch):
    tile = real_tile
    recorded = []

    class Slot:
        def __init__(self, threads=None, *, priority=getortho.PRIORITY_LIVE, cap=None,
                     urgent=None):
            recorded.append((priority, cap, urgent))

        def __enter__(self):
            return 1

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(getortho, "_native_build_context", Slot)
    exact = types.SimpleNamespace(is_exact=True)
    monkeypatch.setattr(
        tile, "_mm0_manifest_rows",
        lambda: {r: exact for r in range(tile.chunks_per_col)},
    )
    tile.dds.mipmap_list[0].retrieved = True
    monkeypatch.setattr(
        tile, "_collect_chunks_for_zoom",
        lambda zoom: [b"jpeg"] * (tile.chunks_per_row * tile.chunks_per_col),
    )
    native = types.SimpleNamespace(
        build_mipmap_chain=lambda *a, **k: types.SimpleNamespace(success=False)
    )
    urgent = threading.Event()
    assert not tile._derive_levels_from_mm0(1, native, priority=7, cap=2, urgent=urgent)
    assert not tile._derive_levels_from_mm0(1, native)
    assert recorded == [(7, 2, urgent), (getortho.PRIORITY_LIVE, None, None)]


def _withdrawable(chunk_id="c1", priority=40, purpose="start"):
    return types.SimpleNamespace(
        chunk_id=chunk_id, priority=priority, prefetch=False, in_queue=True,
        in_flight=False, fetch_purpose=purpose, _profile_queued_at=1.0,
    )


def _getter_with(*chunks):
    from autoortho.prefetch import IndexedPriorityQueue

    getter = getortho.ChunkGetter.__new__(getortho.ChunkGetter)
    getter._queued_chunk_ids = set()
    getter._queued_chunk_objs = {}
    getter._queued_chunk_waiters = {}
    getter._queued_lock = threading.Lock()
    getter.live_queue = IndexedPriorityQueue(
        key=lambda item: item[0].chunk_id,
        priority=lambda item: int(item[0].priority),
    )
    for chunk in chunks:
        getter.live_queue.put_nowait(
            (chunk, (), {}), item_key=chunk.chunk_id, item_priority=chunk.priority
        )
        getter._queued_chunk_ids.add(chunk.chunk_id)
        getter._queued_chunk_objs[chunk.chunk_id] = chunk
    return getter


def test_the_live_lane_gives_back_work_nobody_needs_sooner():
    chunk = _withdrawable()
    getter = _getter_with(chunk)
    assert getter.withdraw(chunk, 36, 47, purpose="start")
    assert getter.live_queue.qsize() == 0
    assert not chunk.in_queue and chunk.fetch_purpose is None
    assert "c1" not in getter._queued_chunk_ids and "c1" not in getter._queued_chunk_objs
    assert not getter.withdraw(chunk, 36, 47)  # not queued any more


@pytest.mark.parametrize("change", ["raised", "waiter", "purpose", "in_flight"])
def test_the_live_lane_keeps_work_someone_else_wants(change):
    chunk = _withdrawable()
    getter = _getter_with(chunk)
    if change == "raised":
        chunk.priority = 0  # a read asked for it since
    elif change == "waiter":
        getter._queued_chunk_waiters["c1"] = [object()]
    elif change == "purpose":
        chunk.fetch_purpose = "read_ahead"
    else:
        chunk.in_flight = True
    assert not getter.withdraw(chunk, 36, 47, purpose="start")
    assert getter.live_queue.qsize() == 1 and chunk.in_queue


def test_the_glue_withdraws_a_levels_waiting_images(real_tile, monkeypatch):
    tile = real_tile
    calls = []
    monkeypatch.setattr(
        getortho, "chunk_getter",
        types.SimpleNamespace(
            withdraw=lambda chunk, low, high, purpose=None: calls.append(
                (low, high, purpose)
            ) or True
        ),
    )
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    grid = tile._get_chunk_grid(tile.max_zoom - 2)
    chunks = grid.ensure_all()
    chunks[0].set_cached_data(b"jpeg")  # here: nothing to take back
    glue = getortho._StartWarmGlue()
    assert glue.withdraw(tile, 2, chunks, 36, 47) == len(chunks) - 1
    assert set(calls) == {(36, 47, "start")}
    assert glue.withdraw(tile, 2, None, 36, 47) == len(chunks) - 1
    assert glue.reading(tile) is False


@pytest.mark.parametrize("case", ["active", "no_plan", "closed", "off", "busy", "pressure"])
def test_start_rows_level_three_requires_ready_images_and_an_open_reader(case):
    glue = FakeGlue([])
    warm = _warm(glue, AO_START_ROWS=int(case != "off"))
    warm.plans = int(case != "no_plan")
    tile = FakeTile("loading", width_chunks=32, base=4)
    if case != "closed":
        glue.read_open.add(tile.id)
    if case == "busy":
        glue.busy.add((tile.id, 3))
    glue.tight = case == "pressure"
    warm.on_level_read(tile, 2, built=False, whole=False, priority=0)
    warm.run_once()
    assert not glue.jobs
    requests = list(glue.requests)
    tile.settle(2)
    tile.settle(3)
    warm.run_once()
    assert glue.requests == requests
    assert [job.level for job in glue.jobs] == ([3] if case == "active" else [])
    if case == "active":
        glue.jobs[0].finish()
        warm.run_once()
        assert warm.counts["start_levels_built_l3"] == 1
