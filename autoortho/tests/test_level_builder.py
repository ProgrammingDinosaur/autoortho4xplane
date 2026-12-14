"""Prediction plan, P3 (roadmap step 6): levels built ahead of the aircraft.

The queue on its own (level_builder.py), then through real tiles: a level
built in the background has the bytes of a live build, nothing is built or
saved with imagery missing, a read of X-Plane joins a running build, and a
held tile is not evicted.
"""

import os
import threading
import time
import zlib
from collections import OrderedDict

import pytest

from autoortho import getortho, level_builder, prefetch_ledger
from autoortho.aoimage import AoImage
from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
from autoortho.level_builder import BUILT, LevelBuildQueue

ROW, COL, ZOOM = 21728, 34432, 16
KEY = (ROW, COL, "BI", ZOOM)


# ------------------------------------------------------------------ the queue


class _Ready:
    def __init__(self, done=False):
        self._set = done
        self._callbacks = []

    def is_set(self):
        return self._set

    def add_callback(self, callback):
        if self._set:
            callback(self)
        else:
            self._callbacks.append(callback)

    def set(self):
        if self._set:
            return
        self._set = True
        callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback(self)


class _Chunk:
    def __init__(self, done=False):
        self.ready = _Ready(done)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return _Clock()


def _queue(clock, outcome=BUILT, **kwargs):
    ran = []

    def build(job):
        ran.append(job)
        return outcome(job) if callable(outcome) else outcome

    queue = LevelBuildQueue(build, clock=clock, **kwargs)
    queue.ran = ran
    return queue


def test_a_job_is_queued_when_its_last_chunk_settles(clock):
    arrived = []
    queue = _queue(clock, on_arrived=arrived.append)
    chunks = [_Chunk(done=True), _Chunk(), _Chunk()]
    assert queue.register(KEY, 2, ZOOM, clock.now + 30, chunks)
    assert queue.run_one() is None and not arrived
    chunks[1].ready.set()
    assert queue.run_one() is None
    clock.now += 4.0
    chunks[2].ready.set()
    assert [job.level for job in arrived] == [2]
    assert arrived[0].arrived_at == clock.now
    assert queue.run_one() == BUILT
    assert [(job.key, job.level, job.target_zoom) for job in queue.ran] == [(KEY, 2, ZOOM)]
    assert queue.counters["level_jobs_built"] == 1


def test_imagery_at_hand_is_queued_at_once(clock):
    queue = _queue(clock)
    assert queue.register(KEY, 4, ZOOM, clock.now, [_Chunk(done=True)])
    assert queue.run_one() == BUILT


def test_level_zero_is_not_taken(clock):
    queue = _queue(clock)
    assert not queue.register(KEY, 0, ZOOM, clock.now, [_Chunk(done=True)])
    assert queue.run_one() is None


def test_jobs_run_in_the_order_they_are_due(clock):
    queue = _queue(clock)
    for n, due in enumerate((50.0, 5.0, 20.0)):
        queue.register((ROW, COL + 16 * n, "BI", ZOOM), 2, ZOOM, clock.now + due,
                       [_Chunk(done=True)])
    while queue.run_one():
        pass
    assert [job.key[1] for job in queue.ran] == [COL + 16, COL + 32, COL]


def test_a_full_queue_drops_the_job_due_last(clock):
    ended = []
    queue = _queue(clock, max_queued=2, on_ended=lambda job, why: ended.append((job.key[1], why)))
    for n, due in enumerate((10.0, 90.0, 30.0)):
        queue.register((ROW, COL + 16 * n, "BI", ZOOM), 2, ZOOM, clock.now + due,
                       [_Chunk(done=True)])
    assert ended == [(COL + 16, "queue_full")]
    while queue.run_one():
        pass
    assert [job.key[1] for job in queue.ran] == [COL, COL + 32]
    assert queue.counters["level_jobs_dropped_queue_full"] == 1


def test_a_level_is_registered_once_and_remembered(clock):
    queue = _queue(clock)
    chunk = _Chunk()
    assert queue.register(KEY, 2, ZOOM, clock.now + 60, [chunk])
    # Again while it waits: not a second job, but the earlier deadline counts.
    assert not queue.register(KEY, 2, ZOOM, clock.now + 10, [chunk])
    chunk.ready.set()
    assert queue.run_one() == BUILT and len(queue.ran) == 1
    # Built: the next prefetch cycles do not bring it back...
    assert not queue.register(KEY, 2, ZOOM, clock.now, [_Chunk(done=True)])
    # ...a finer level of the same texture is another job...
    assert queue.register(KEY, 1, ZOOM, clock.now, [_Chunk(done=True)])
    # ...and after a while the level itself may be asked again.
    clock.now += level_builder.REMEMBER_S[BUILT] + 1
    assert queue.register(KEY, 2, ZOOM, clock.now, [_Chunk(done=True)])


def test_a_drop_is_counted_by_its_reason_and_retried_sooner(clock):
    queue = _queue(clock, outcome="missing_imagery")
    queue.register(KEY, 2, ZOOM, clock.now, [_Chunk(done=True)])
    assert queue.run_one() == "missing_imagery"
    assert queue.counters["level_jobs_dropped_missing_imagery"] == 1
    assert "level_jobs_built" not in queue.counters
    clock.now += level_builder.REMEMBER_S["missing_imagery"] + 1
    assert queue.register(KEY, 2, ZOOM, clock.now, [_Chunk(done=True)])


def test_an_unknown_outcome_and_an_exception_count_as_errors(clock):
    queue = _queue(clock, outcome="something else")
    queue.register(KEY, 2, ZOOM, clock.now, [_Chunk(done=True)])
    assert queue.run_one() == "error"

    def fails(job):
        raise RuntimeError("boom")

    queue = _queue(clock, outcome=fails)
    queue.register(KEY, 2, ZOOM, clock.now, [_Chunk(done=True)])
    assert queue.run_one() == "error"
    assert queue.counters["level_jobs_dropped_error"] == 1


def test_imagery_that_never_arrives_is_forgotten(clock):
    queue = _queue(clock)
    queue.register(KEY, 2, ZOOM, clock.now + 30, [_Chunk()])
    clock.now += 30 + queue.WAIT_PAST_DUE_S + 1
    # The next registration sweeps it out.
    other = (ROW, COL + 16, "BI", ZOOM)
    queue.register(other, 2, ZOOM, clock.now, [_Chunk()])
    assert queue.counters["level_jobs_dropped_expired"] == 1
    assert queue.stats()["level_jobs_waiting"] == 1
    # Forgotten, not remembered: it can be registered again.
    assert queue.register(KEY, 2, ZOOM, clock.now, [_Chunk()])


def test_other_jobs_of_the_same_texture_are_seen(clock):
    seen = []
    queue = _queue(clock, outcome=lambda job: seen.append(queue.has_other_jobs(job)) or BUILT)
    queue.register(KEY, 4, ZOOM, clock.now, [_Chunk(done=True)])
    queue.register(KEY, 2, ZOOM, clock.now + 60, [_Chunk()])
    queue.run_one()
    assert seen == [True]
    queue.register(KEY, 3, ZOOM, clock.now, [_Chunk(done=True)])
    # Forget the waiting one, then the last job of the texture is alone.
    clock.now += 60 + queue.WAIT_PAST_DUE_S + 1
    queue.register((ROW, COL + 16, "BI", ZOOM), 2, ZOOM, clock.now + 500, [_Chunk()])
    queue.run_one()
    assert seen == [True, False]


def test_the_worker_thread_builds_and_stops(clock):
    done = threading.Event()
    queue = LevelBuildQueue(lambda job: done.set() or BUILT)
    queue.start()
    try:
        chunk = _Chunk()
        queue.register(KEY, 2, ZOOM, time.monotonic() + 5, [chunk])
        chunk.ready.set()
        assert done.wait(5.0)
    finally:
        queue.stop()
    assert not queue.register(KEY, 3, ZOOM, time.monotonic(), [_Chunk(done=True)])


# ------------------------------------------------------------------ the ledger


def test_arrival_makes_a_miss_done_and_no_longer_late():
    ledger = prefetch_ledger.PrefetchLedger()
    key = prefetch_ledger.ledger_key(ROW, COL, ZOOM)
    ledger.note_queued(key, 2, "paging", 100.0)
    assert ledger.classify_miss(key, 2, 110.0) == "late"
    ledger.note_arrived(key, 2, 112.0)
    assert ledger.classify_miss(key, 2, 115.0) == "done"
    ledger.note_built(key, 2, 113.0)
    entry = ledger.get(key)
    assert (entry.arrived_at, entry.arrived_mip) == (112.0, 2)
    assert (entry.built_at, entry.built_mip) == (113.0, 2)


# ------------------------------------------------------------------ real tiles


_JPEGS = {}


def _jpeg_for(path, tmp_path):
    """A JPEG of its own colour for each chunk, so a misplaced one shows."""
    name = os.path.basename(path)
    if name not in _JPEGS:
        seed = zlib.crc32(name.encode())
        colour = (seed & 0xFF, (seed >> 8) & 0xFF, (seed >> 16) & 0xFF)
        out = tmp_path / "one.jpg"
        AoImage.new("RGBA", (256, 256), colour).write_jpg(str(out))
        _JPEGS[name] = out.read_bytes()
        out.unlink()
    return _JPEGS[name]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Imagery for every chunk except ``world.missing``; nothing downloads."""
    native = getortho._get_native_dds()
    if native is None or not hasattr(native, "build_all_mipmaps_native"):
        pytest.skip("native level builder not available")
    monkeypatch.setattr(getortho.CFG.pydds, "format", "BC1")
    monkeypatch.setattr(getortho.CFG.pydds, "serve_from_disk", True, raising=False)
    monkeypatch.setattr(getortho.CFG.autoortho, "native_mipmap_enabled", True, raising=False)
    monkeypatch.setattr(getortho, "season_colour_table", lambda *a: None)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    monkeypatch.setattr(getortho, "_initial_load", lambda: False)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "_persist_partial_dds", True)
    monkeypatch.setattr(getortho, "tile_completion_tracker", None)
    monkeypatch.setattr(getortho, "prefetch_coordinator", None)
    monkeypatch.setattr(getortho, "tile_ledger", prefetch_ledger.PrefetchLedger())
    submitted = []
    monkeypatch.setattr(
        getortho.chunk_getter, "submit", lambda chunk, *a, **k: submitted.append(chunk)
    )
    images = tmp_path / "images"
    images.mkdir()

    class World:
        missing = set()
        tiles = []

        @staticmethod
        def read(paths):
            return {
                p: _jpeg_for(p, images) for p in paths
                if os.path.basename(p) not in World.missing
            }

        @staticmethod
        def tile(name="a"):
            t = getortho.Tile(COL, ROW, "BI", ZOOM, cache_dir=str(tmp_path / name),
                              max_zoom=ZOOM)
            World.tiles.append(t)
            return t

        @staticmethod
        def cache():
            c = DynamicDDSCache(cache_dir=str(tmp_path / "dds"), max_size_mb=0, enabled=True)
            # The store on this thread, so the file is there when it returns.
            monkeypatch.setattr(c, "_submit_maintenance", lambda fn, *a, **k: False)
            monkeypatch.setattr(getortho, "dynamic_dds_cache", c)
            World.caches.append(c)
            return c

        caches = []

    World.submitted = submitted
    World.images = images
    monkeypatch.setattr(getortho, "_batch_read_cache_files", World.read)
    yield World
    for t in World.tiles:
        t.refs = 0
        t.close()
    for c in World.caches:
        c.close()


def _level_bytes(tile, level):
    mm = tile.dds.mipmap_list[level]
    return bytes(mm.buffer.read_at(0, mm.length))


def _built_levels(tile):
    return [mm.idx for mm in tile.dds.mipmap_list if mm.retrieved]


@pytest.mark.parametrize("level", [1, 2, 3, 4])
def test_a_background_build_has_the_bytes_of_a_live_build(world, level):
    live = world.tile("live")
    assert live.get_mipmap(level)
    cache = world.cache()
    ahead = world.tile("ahead")
    assert ahead.build_level_in_background(level, thread_cap=2) == BUILT
    last = len(live.dds.mipmap_list) - 1
    # Level 4 of this 4096 px texture is halved from level 3, its base
    # level (getortho._base_level): both builds start there.
    level = min(level, live.base_mipmap)
    assert _built_levels(ahead) == _built_levels(live) == list(range(level, last + 1))
    for n in range(level, last + 1):
        assert _level_bytes(ahead, n) == _level_bytes(live, n), f"level {n}"
    assert not world.submitted, "a background build must not download"
    # Saved: the file serves this level, with the same bytes.
    assert cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM) == level
    dds_path, _ddm = cache._paths_for(ROW, COL, "BI", ZOOM, ZOOM)
    with open(dds_path, "rb") as f:
        saved = f.read()
    for n in range(level, last + 1):
        mm = live.dds.mipmap_list[n]
        assert saved[mm.startpos:mm.startpos + mm.length] == _level_bytes(live, n)


def test_nothing_is_built_or_saved_with_a_chunk_missing(world):
    cache = world.cache()
    tile = world.tile()
    # One image of a coarser level: a live build would halve the level above.
    world.missing.add(f"{COL // 4}_{ROW // 4}_{ZOOM - 2}_BI.jpg")
    try:
        assert tile.build_level_in_background(1) == "missing_imagery"
        assert tile.build_level_in_background(2) == "missing_imagery"
    finally:
        world.missing.clear()
    assert _built_levels(tile) == []
    assert cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM) is None
    assert not world.submitted
    # The levels below the hole have all their imagery.
    assert tile.build_level_in_background(3) == BUILT
    assert cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM) == 3


def test_level_zero_and_a_level_at_hand_are_not_built(world):
    world.cache()
    tile = world.tile()
    assert tile.build_level_in_background(0) == "build_failed"
    assert tile.build_level_in_background(3) == BUILT
    assert tile.build_level_in_background(3) == "in_memory"
    assert tile.build_level_in_background(4) == "in_memory"


def test_a_level_the_cache_does_not_take_is_not_called_built(world):
    """No cache: the level is in memory for a read, but no file has it."""
    tile = world.tile()
    assert tile.build_level_in_background(3) == "not_saved"
    assert _built_levels(tile)[0] == 3


def test_a_level_xplane_is_building_is_left_to_it(world):
    world.cache()
    tile = world.tile()
    coordinator = tile._get_mipmap_build_coordinator(2)
    action, revision = coordinator.begin_full(time.monotonic() + 1)
    assert action == "build"
    try:
        assert tile.build_level_in_background(2) == "live_build"
    finally:
        coordinator.finish_full(revision, False)
    assert _built_levels(tile) == []
    assert tile.build_level_in_background(2) == BUILT


def test_a_read_joins_a_running_background_build(world, monkeypatch):
    world.cache()
    tile = world.tile()
    started, release = threading.Event(), threading.Event()
    builds = []
    real = tile._try_native_mipmap_build

    def slow(mipmap, *args, **kwargs):
        builds.append((mipmap, kwargs.get("build_priority")))
        started.set()
        assert release.wait(10.0)
        return real(mipmap, *args, **kwargs)

    monkeypatch.setattr(tile, "_try_native_mipmap_build", slow)
    outcome = []
    worker = threading.Thread(
        target=lambda: outcome.append(tile.build_level_in_background(2, thread_cap=2))
    )
    worker.start()
    assert started.wait(10.0)
    read = []
    reader = threading.Thread(target=lambda: read.append(tile.get_mipmap(2)))
    reader.start()
    time.sleep(0.2)
    assert not read, "the read waits for the build under way"
    release.set()
    worker.join(10.0)
    reader.join(10.0)
    assert outcome == [BUILT] and read == [True]
    # One build, the background one, at the prefetch priority.
    assert builds == [(2, getortho.PRIORITY_PREFETCH)]


# ------------------------------------------------- the tile cache and the job


def _cacher(tmp_path):
    cacher = getortho.TileCacher.__new__(getortho.TileCacher)
    cacher.tc_lock = threading.RLock()
    cacher.tiles = OrderedDict()
    cacher.open_count = OrderedDict()
    cacher._recently_evicted = OrderedDict()
    cacher._last_access_ts = time.monotonic()
    cacher.maptype_override = None
    cacher.custom_map = None
    cacher.cache_dir = str(tmp_path / "tiles")
    cacher.min_zoom = 12
    cacher.enable_cache = True
    cacher._get_target_zoom_level = lambda zoom, row=None, col=None, count=False: zoom
    return cacher


def _job(level, target_zoom=ZOOM):
    return level_builder.LevelJob(KEY, level, target_zoom, 0.0, 0.0)


@pytest.fixture
def cacher(world, tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "level_build_queue", None)
    c = _cacher(tmp_path)
    yield c
    for tile in list(c.tiles.values()):
        tile.refs = 0
        tile.close()


def test_a_job_builds_saves_and_keeps_the_tile(world, cacher):
    """X-Plane often opens the texture soon after: the tile stays in memory
    (it was let go after every job before, ref1 2026-12-09)."""
    cache = world.cache()
    assert getortho._run_level_job(cacher, _job(2)) == BUILT
    assert cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM) == 2
    (tile,) = cacher.tiles.values()
    assert tile._build_holds == 0 and tile.refs == 0
    entry_key = prefetch_ledger.ledger_key(ROW, COL, ZOOM)
    assert entry_key not in getortho.tile_ledger  # never queued by prefetch here
    # Again: the file has it, and nothing is built.
    assert getortho._run_level_job(cacher, _job(2)) == "in_file"
    assert getortho._run_level_job(cacher, _job(3)) == "in_file"
    # A finer level is built on top of it.
    assert getortho._run_level_job(cacher, _job(1)) == BUILT
    assert cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM) == 1


def test_a_built_tile_leaves_memory_when_memory_is_tight(world, cacher):
    world.cache()
    cacher._memory_tight = True
    assert cacher.memory_tight()
    assert getortho._run_level_job(cacher, _job(2)) == BUILT
    assert not cacher.tiles, "the file serves the level"


def test_a_level_already_in_the_file_makes_no_tile(world, cacher):
    """Most such jobs are for textures nobody opens now: answered from the
    file before a tile is made, and nothing leaves memory for it."""
    world.cache()
    cacher._memory_tight = True
    assert getortho._run_level_job(cacher, _job(2)) == BUILT and not cacher.tiles
    made = []
    real_hold = cacher._hold_tile_for_build
    cacher._hold_tile_for_build = lambda *args: made.append(args) or real_hold(*args)

    assert getortho._run_level_job(cacher, _job(3)) == "in_file"

    assert made == [] and not cacher.tiles


def test_a_tile_something_else_holds_is_left_alone(world, cacher):
    world.cache()
    tile = cacher._open_tile(ROW, COL, "BI", ZOOM)
    assert getortho._run_level_job(cacher, _job(2)) == "held"
    assert _built_levels(tile) == [] and tile._build_holds == 0
    cacher._close_tile(ROW, COL, "BI", ZOOM)
    assert getortho._run_level_job(cacher, _job(2)) == BUILT


def test_the_other_reasons_a_job_is_dropped(world, cacher, monkeypatch):
    assert getortho._run_level_job(cacher, _job(2)) == "disabled"  # no cache
    world.cache()
    assert getortho._run_level_job(cacher, _job(2, target_zoom=ZOOM - 1)) == "zoom_changed"
    # A ZL13 image of the base level (no ZL12 image is needed, item 7).
    world.missing.add(f"{COL // 8}_{ROW // 8}_{ZOOM - 3}_BI.jpg")
    try:
        assert getortho._run_level_job(cacher, _job(2)) == "missing_imagery"
    finally:
        world.missing.clear()
    # Dropped jobs leave the tile where the prefetch put it, with no hold.
    assert [t._build_holds for t in cacher.tiles.values()] == [0]
    monkeypatch.setattr(getortho, "_persist_partial_dds", False)
    assert getortho._run_level_job(cacher, _job(2)) == "disabled"


def test_a_tile_xplane_opened_during_the_build_stays(world, cacher, monkeypatch):
    world.cache()
    real = getortho.Tile.build_level_in_background

    def build(tile, level, thread_cap=None):
        outcome = real(tile, level, thread_cap=thread_cap)
        cacher._open_tile(ROW, COL, "BI", ZOOM)  # X-Plane opens it meanwhile
        return outcome

    monkeypatch.setattr(getortho.Tile, "build_level_in_background", build)
    assert getortho._run_level_job(cacher, _job(2)) == BUILT
    (tile,) = cacher.tiles.values()
    assert tile.refs == 1 and tile._build_holds == 0
    assert _built_levels(tile)[0] == 2


def test_a_tile_with_downloads_under_way_stays(world, cacher):
    world.cache()
    tile = cacher._hold_tile_for_build(ROW, COL, "BI", ZOOM)
    grid = tile._create_chunks(ZOOM)
    grid.ensure_all()[0].in_flight = True
    assert not cacher._release_build_hold(tile, evict=True)
    assert list(cacher.tiles.values()) == [tile] and tile._build_holds == 0
    grid.ensure_all()[0].in_flight = False
    cacher._hold_tile_for_build(ROW, COL, "BI", ZOOM)
    assert cacher._release_build_hold(tile, evict=True)
    assert not cacher.tiles


def test_a_held_tile_is_not_evicted(world, cacher):
    tile = cacher._hold_tile_for_build(ROW, COL, "BI", ZOOM)
    assert tile.refs == 0 and tile._build_holds == 1
    assert cacher._evict_batch(5) == 0
    assert list(cacher.tiles.values()) == [tile]
    # The other eviction of background work leaves it too.
    tile.refs = 1
    cacher._close_prefetch_tile(ROW, COL, "BI", ZOOM)
    assert list(cacher.tiles.values()) == [tile] and tile.dds is not None
    cacher._release_build_hold(tile)
    assert cacher._evict_batch(5) == 1 and not cacher.tiles


def test_a_hold_is_not_an_open(world, cacher):
    """X-Plane's open of a held tile is a first open: refs go from 0 to 1."""
    held = cacher._hold_tile_for_build(ROW, COL, "BI", ZOOM)
    opened = cacher._open_tile(ROW, COL, "BI", ZOOM)
    assert opened is held and opened.refs == 1
    assert cacher._hold_tile_for_build(ROW, COL, "BI", ZOOM) is None
    cacher._close_tile(ROW, COL, "BI", ZOOM)
    cacher._release_build_hold(held)


# ------------------------------------------------------------ _prefetch_tile


class _Registry:
    def __init__(self):
        self.calls = []

    def register(self, key, level, target_zoom, due_at, chunks):
        self.calls.append((key, level, target_zoom, due_at, list(chunks)))
        return True


@pytest.fixture
def prefetcher(world, tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "is_prefetch_runtime_allowed", lambda *a, **k: True)
    registry = _Registry()
    monkeypatch.setattr(getortho, "level_build_queue", registry)
    monkeypatch.setattr(getortho.chunk_getter, "submit", lambda chunk, **kwargs: True)
    # Nothing is in the chunk cache: the prefetch queues every download.
    world.missing = _Everything()
    p = getortho.SpatialPrefetcher()
    p._tile_cacher = _cacher(tmp_path)
    p.registry = registry
    yield p
    for tile in list(p._tile_cacher.tiles.values()):
        tile.refs = 0
        tile.close()


def test_the_load_ahead_prefetch_runs_before_the_flight(prefetcher, monkeypatch):
    """The .ter load-ahead asks its own rule and marks its downloads, which
    the chunk getter then lets through before the flight; other prefetch
    still waits for it."""
    monkeypatch.setattr(getortho, "is_prefetch_runtime_allowed", lambda *a, **k: False)
    monkeypatch.setattr(getortho, "is_load_ahead_allowed", lambda **k: True)
    seen = []
    monkeypatch.setattr(
        getortho.chunk_getter, "submit", lambda chunk, **kwargs: seen.append(chunk) or True
    )
    assert prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI", first_mip=4, source="paging") == (0, False)

    submitted, _complete = prefetcher._prefetch_tile(
        ROW, COL, ZOOM, "BI", first_mip=4, source="ter", imminent=True
    )

    assert submitted == len(seen) > 0
    assert all(c.prefetch_load_ahead and c.prefetch_imminent for c in seen)


def test_a_prefetched_level_is_handed_to_the_builder(prefetcher):
    before = time.monotonic()
    submitted, complete = prefetcher._prefetch_tile(
        ROW, COL, ZOOM, "BI", first_mip=2, source="paging", due_s=40.0, imminent=True
    )
    # Down to the base level, 3: ZL14 and ZL13, no ZL12 image.
    assert submitted == 16 + 4 and complete
    ((key, level, target_zoom, due_at, chunks),) = prefetcher.registry.calls
    assert (key, level, target_zoom) == (KEY, 2, ZOOM)
    assert before + 40.0 <= due_at <= time.monotonic() + 40.0
    assert len(chunks) == 20
    # Registered after the prefetch let the tile go: a job may run at once.
    (tile,) = prefetcher._tile_cacher.tiles.values()
    assert tile.refs == 0


def test_the_load_ahead_is_due_now(prefetcher):
    prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI", first_mip=4, source="ter")
    ((_key, level, _zoom, due_at, chunks),) = prefetcher.registry.calls
    # A 4096 px texture's load level is 3 (test_load_level.py).
    assert level == 3 and len(chunks) == 4
    assert due_at <= time.monotonic()


def test_full_detail_prefetch_registers_no_job(prefetcher):
    prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI", source="velocity")
    assert prefetcher.registry.calls == []


def test_an_incomplete_prefetch_registers_no_job(prefetcher, monkeypatch):
    # Cut short by the batch limit.
    prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI", first_mip=2, max_chunks=5)
    assert prefetcher.registry.calls == []
    # A refused download.
    monkeypatch.setattr(getortho.chunk_getter, "submit", lambda chunk, **kwargs: False)
    prefetcher._prefetch_tile(ROW, COL + 16, ZOOM, "BI", first_mip=2)
    assert prefetcher.registry.calls == []
    # A download that failed for good.
    monkeypatch.setattr(getortho.chunk_getter, "submit", lambda chunk, **kwargs: True)
    tile = prefetcher._tile_cacher._open_tile(ROW, COL + 32, "BI", ZOOM)
    tile._create_chunks(ZOOM - 3).ensure_all()[0].permanent_failure = True
    prefetcher._tile_cacher._close_tile(ROW, COL + 32, "BI", ZOOM)
    prefetcher._prefetch_tile(ROW, COL + 32, ZOOM, "BI", first_mip=2)
    assert prefetcher.registry.calls == []


def test_the_whole_way_from_prefetch_to_file(world, prefetcher, monkeypatch):
    """Prefetch a level, let its downloads land, and find it in the file."""
    cache = world.cache()
    cacher = prefetcher._tile_cacher
    queue = LevelBuildQueue(
        lambda job: getortho._run_level_job(cacher, job),
        on_arrived=getortho._level_job_arrived,
    )
    monkeypatch.setattr(getortho, "level_build_queue", queue)
    pending = []
    monkeypatch.setattr(
        getortho.chunk_getter, "submit", lambda chunk, **kwargs: pending.append(chunk) or True
    )
    try:
        prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI", first_mip=3, source="paging", due_s=20.0)
        assert len(pending) == 4 and queue.run_one() is None
        key = prefetch_ledger.ledger_key(ROW, COL, ZOOM)
        assert getortho.tile_ledger.classify_miss(key, 3, time.monotonic() + 5) == "late"
        for chunk in pending:
            chunk.data = _jpeg_for(chunk.cache_path, world.images)
            chunk.ready.set()
    finally:
        world.missing = set()
    assert getortho.tile_ledger.classify_miss(key, 3, time.monotonic() + 5) == "done"
    assert queue.run_one() == BUILT
    assert cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM) == 3
    assert getortho.tile_ledger.get(key).built_mip == 3
    # Kept for X-Plane's open, with no hold: eviction may take it.
    assert [(t.refs, t._build_holds) for t in cacher.tiles.values()] == [(0, 0)]


class _Everything:
    def __contains__(self, name):
        return True

