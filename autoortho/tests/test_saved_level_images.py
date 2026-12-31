"""Images of saved levels are not kept (orthostreamxp-gap-plan.md, B2).

Once a texture level is in its cache file, the downloaded images it was
built from are consumed from the chunk store; prefetched images nothing used
are dropped; levels the file holds are neither required by the level builder
nor fetched again by the prefetcher. AO_KEEP_SAVED_IMAGES=1 keeps today's
behaviour. Level stores consume their images too since live tiles read the
levels a file holds from it (round 2, item 4; test_file_levels_live.py).
"""

import os
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from autoortho import chunk_store, getortho, level_builder, prefetch_ledger
from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
from autoortho.dds_manifest import MipmapSource, RowBuildManifest
from autoortho.level_builder import BUILT, LevelBuildQueue

ROW, COL, ZOOM = 21728, 34432, 16
TILE_ID = f"{ROW}_{COL}_BI_{ZOOM}"
KEY = (ROW, COL, "BI", ZOOM)


class _Store:
    """Records what is handed to ``consume`` and ``put``."""

    def __init__(self):
        self.consumed = []
        self.kinds = []
        self.puts = []

    def consume(self, maptype, zoom, keys, kind=None):
        self.consumed.append((maptype, zoom, sorted(keys)))
        self.kinds.append(kind)
        return 0

    def put(self, *args, **kwargs):
        self.puts.append((args, kwargs))
        return True

    # Reads: an empty store.
    def get_many(self, maptype, zoom, keys, no_imagery=None, trust_missed=False):
        return {}

    def contains_many(self, maptype, zoom, keys):
        return set()

    def zooms(self):
        return [zoom for _maptype, zoom, _keys in self.consumed]


@pytest.fixture(autouse=True)
def _fresh_consumptions(monkeypatch):
    """Each test starts with no level consumed yet this session."""
    monkeypatch.setattr(getortho, "_consumed_levels", OrderedDict())


@pytest.fixture
def recorder(monkeypatch):
    store = _Store()
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: store)
    monkeypatch.setattr(getortho, "_forget_saved_images", True)
    monkeypatch.setattr(getortho, "_is_base_zoom", lambda zoom: int(zoom) <= 12)
    return store


def _tile(**overrides):
    values = dict(
        id=TILE_ID, cache_dir="cache", max_zoom=ZOOM, max_mipmap=4, min_zoom=12,
        tilename_zoom=ZOOM, col=COL, row=ROW, width=16, height=16, maptype="BI",
        chunks_per_row=16, chunks_per_col=16, _standin_mipmaps=set(),
        _dds_persistence_accepted=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _manifests(rows=16, columns=16, fallback=()):
    """Level 0's row manifests; ``fallback``: (row, column) not the provider's."""
    out = {}
    for r in range(rows):
        sources = [
            MipmapSource.LOWER_ZL_CACHE
            if (r, c) in fallback else MipmapSource.TARGET_PROVIDER
            for c in range(columns)
        ]
        out[r] = RowBuildManifest.create(
            tile_id=TILE_ID, target_zoom=ZOOM, mipmap=0, row_index=r,
            build_generation=0, sources=sources, compressed_data=b"row",
        )
    return out


def _keys(zoom):
    diff = ZOOM - zoom
    width = 16 >> diff
    return sorted(
        (c, r)
        for r in range(ROW >> diff, (ROW >> diff) + width)
        for c in range(COL >> diff, (COL >> diff) + width)
    )


# --------------------------------------------------- what a saved level frees


def test_a_complete_store_consumes_every_level_but_the_base(recorder):
    handed = getortho._consume_saved_level_images(_tile(), None, _manifests())
    assert recorder.zooms() == [16, 15, 14, 13]
    for _maptype, zoom, keys in recorder.consumed:
        assert keys == _keys(zoom)
    assert handed == 256 + 64 + 16 + 4


def test_a_complete_store_with_holes_keeps_every_image(recorder):
    # Level 0 not all the provider's: the entry is healed, not served, and
    # healing rebuilds level 0 from its images, so none is consumed.
    fallback = {(0, 0), (3, 5)}
    assert getortho._consume_saved_level_images(
        _tile(), None, _manifests(fallback=fallback)) == 0
    assert recorder.consumed == []


def test_level_zero_without_its_manifests_is_not_consumed(recorder):
    # A complete store that cannot tell whether level 0 is finished: all kept.
    assert getortho._consume_saved_level_images(_tile(), None, None) == 0
    assert recorder.consumed == []
    partial = dict(list(_manifests().items())[:8])
    assert getortho._consume_saved_level_images(_tile(), (0, 1), partial) == 0
    assert recorder.consumed == []


class _HeldLevels:
    """A DDS cache whose file for the texture holds ``levels`` from ``first``."""

    def __init__(self, first, levels=None):
        self.first = first
        self.levels = frozenset(levels if levels is not None else range(first or 1, 13))
        self.asked = []

    def held_levels(self, row, col, maptype, tilename_zoom, max_zoom, expected_size=None):
        self.asked.append((row, col, maptype, tilename_zoom, max_zoom))
        return self.levels, self.first


def test_a_level_store_consumes_the_images_of_its_levels(recorder, monkeypatch):
    # Round 2, item 4: a live tile reads the levels a partial file holds
    # from the file, and the level-0 fallbacks paint from them.
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _HeldLevels(2))
    handed = getortho._consume_saved_level_images(_tile(), (2, 3, 4))
    assert recorder.zooms() == [14, 13]  # ZL12 is a base zoom
    for _maptype, zoom, keys in recorder.consumed:
        assert keys == _keys(zoom)
    assert recorder.kinds == ["level", "level"]
    assert handed == 16 + 4


def test_a_level_store_keeps_the_images_of_levels_outside_the_run(recorder, monkeypatch):
    # Level 2 is in the file but level 3 is not (left out, R23): the file's
    # run starts at 4, the prefetcher and the level builder still want
    # level 2, and would fetch its images again.
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _HeldLevels(4, {2, 4, 5}))
    monkeypatch.setattr(getortho, "_is_base_zoom", lambda zoom: False)
    counted = {}
    monkeypatch.setattr(getortho, "bump",
                        lambda key, n=1: counted.__setitem__(key, counted.get(key, 0) + n))
    getortho._consume_saved_level_images(_tile(), (2, 4))
    assert recorder.zooms() == [12]
    # Counted in images (level 2's 16 ZL14 images), not in levels.
    assert counted["saved_level_images_kept_outside_run"] == 16


def test_with_the_shipped_base_a_level_store_keeps_the_zl13_images(monkeypatch):
    # The default base (item 6): ZL13 and coarser are base zooms, kept for
    # good; of a store of levels 2 to 4 only the ZL14 images go.
    store = _Store()
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: store)
    monkeypatch.setattr(getortho, "_forget_saved_images", True)
    monkeypatch.setattr(getortho, "_consume_level_images", True)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _HeldLevels(2))
    assert getortho._is_base_zoom(13) and not getortho._is_base_zoom(14)
    assert getortho._consume_saved_level_images(_tile(), (2, 3, 4)) == 16
    assert store.zooms() == [14]
    store.consumed.clear()
    # A complete store: every zoom finer than the base.
    getortho._consume_saved_level_images(_tile(), None, _manifests())
    assert store.zooms() == [16, 15]


def test_a_level_store_without_a_readable_file_keeps_its_images(recorder, monkeypatch):
    # No cache, or a file a live tile cannot read (being healed, compressed).
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    assert getortho._consume_saved_level_images(_tile(), (2, 3, 4)) == 0
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _HeldLevels(None, ()))
    assert getortho._consume_saved_level_images(_tile(), (2, 3, 4)) == 0
    assert recorder.consumed == []


def test_a_level_store_keeps_its_images_with_the_switch_off(recorder, monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _HeldLevels(2))
    monkeypatch.setattr(getortho, "_consume_level_images", False)
    assert getortho._consume_saved_level_images(_tile(), (2, 3, 4)) == 0
    assert recorder.consumed == []


def test_a_level_store_keeps_the_protected_images(recorder, monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _HeldLevels(1))
    # Stretched levels were not built from their images.
    getortho._consume_saved_level_images(_tile(_standin_mipmaps={2}), (1, 2, 3))
    assert recorder.zooms() == [15, 13]
    recorder.consumed.clear()
    getortho._consumed_levels.clear()
    # Kept imagery.
    monkeypatch.setattr(getortho, "disk_budget_manager", SimpleNamespace(
        protect_jpeg=lambda name: name.endswith(f"_{ZOOM - 1}_BI.jpg")))
    getortho._consume_saved_level_images(_tile(), (1, 3))
    assert recorder.zooms() == [13]
    recorder.consumed.clear()
    getortho._consumed_levels.clear()
    monkeypatch.setattr(getortho, "disk_budget_manager", None)
    # Nothing before the terrain index is ready; nothing in dynamic zoom.
    monkeypatch.setattr(getortho, "_terrain_lookups", [SimpleNamespace(is_ready=False)])
    assert getortho._consume_saved_level_images(_tile(), (1, 3)) == 0
    monkeypatch.setattr(getortho, "_terrain_lookups", [])
    monkeypatch.setattr(getortho.CFG.autoortho, "max_zoom_mode", "dynamic", raising=False)
    assert getortho._consume_saved_level_images(_tile(), (1, 3)) == 0
    assert recorder.consumed == []


def test_images_consumed_once_are_kept_when_they_come_again(recorder, monkeypatch):
    # The download-loop guard: a level built again after its images were
    # consumed (its file was dropped) fetched them again; they stay now.
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _HeldLevels(2))
    counted = {}
    monkeypatch.setattr(getortho, "bump",
                        lambda key, n=1: counted.__setitem__(key, counted.get(key, 0) + n))
    monkeypatch.setattr(getortho, "bump_many", lambda items: [
        counted.__setitem__(key, counted.get(key, 0) + n) for key, n in items.items()
    ])
    assert getortho._consume_saved_level_images(_tile(), (2, 3)) == 20
    assert getortho._consume_saved_level_images(_tile(), (2, 3)) == 0
    assert recorder.zooms() == [14, 13]
    # None of them is in the store now (the fake is empty): consumed before.
    assert counted["saved_level_images_consumed_before"] == 20
    assert "saved_level_images_kept_fetched_again" not in counted
    assert counted["saved_level_images_consumed_level_store"] == 20
    assert counted["saved_level_images_consumed_level_store_z14"] == 16
    # A complete store later consumes only the levels not consumed yet.
    getortho._consume_saved_level_images(_tile(), None, _manifests())
    assert recorder.zooms() == [14, 13, 16, 15]


def test_stretched_levels_and_shared_images_are_kept(recorder, monkeypatch):
    getortho._consume_saved_level_images(_tile(_standin_mipmaps={2}), None, _manifests())
    assert recorder.zooms() == [16, 15, 13]
    recorder.consumed.clear()
    # A ZL16 texture capped at ZL14: its levels 3 and 4 are ZL11 and ZL10
    # images that neighbouring textures share.
    small = _tile(max_zoom=14, min_zoom=8, chunks_per_row=4, chunks_per_col=4)
    assert getortho._level_chunk_keys(small, 11) is None
    assert getortho._level_chunk_keys(small, 12) == [(COL >> 4, ROW >> 4)]
    getortho._consume_saved_level_images(small, None, _manifests(4, 4))
    assert recorder.zooms() == [14, 13]  # ZL12 is a base zoom
    recorder.consumed.clear()
    getortho._consumed_levels.clear()  # as if it were the first store again
    monkeypatch.setattr(getortho, "_is_base_zoom", lambda zoom: False)
    getortho._consume_saved_level_images(small, None, _manifests(4, 4))
    assert recorder.zooms() == [14, 13, 12]


def test_the_base_zooms_follow_the_streaming_options(monkeypatch):
    flags = {"low_zoom_base": True}
    zoom = {"low_zoom_base_max_zoom": 14}
    monkeypatch.delenv("AO_ZL12_BASE", raising=False)
    monkeypatch.setattr(getortho.streaming_options, "flag", lambda name: flags[name])
    monkeypatch.setattr(getortho.streaming_options, "number", lambda name: zoom[name])
    assert getortho._is_base_zoom(14) and not getortho._is_base_zoom(15)
    # Never below ZL13, the images a ZL16 texture's base is built from
    # (low_zoom_base.base_max_zoom): an old config's 12 keeps them too.
    zoom["low_zoom_base_max_zoom"] = 12
    assert getortho._is_base_zoom(13) and not getortho._is_base_zoom(14)
    flags["low_zoom_base"] = False
    assert not getortho._is_base_zoom(12)


def test_a_failure_keeps_the_images(recorder, monkeypatch):
    def broken(*args):
        raise RuntimeError("store closed")

    monkeypatch.setattr(recorder, "consume", broken)
    assert getortho._consume_saved_level_images(_tile(), (1,)) == 0


# ------------------------------------------- consumed after a store lands only


class _Cache:
    """A DDS cache that runs ``on_stored`` as the real one does."""

    stored_callbacks = True

    def __init__(self, succeed):
        self.succeed = succeed
        self.calls = []

    def enqueue_store(self, tile_id, max_zoom, dds_bytes, tile, mm0_manifest=None,
                      on_stored=None):
        self.calls.append(("store", on_stored is not None))
        if self.succeed and on_stored is not None:
            on_stored()
        return True

    def enqueue_incremental(self, *args, on_stored=None):
        self.calls.append(("incremental", on_stored is not None))
        if self.succeed and on_stored is not None:
            on_stored()
        return True


@pytest.mark.parametrize("succeed", [True, False])
def test_a_complete_store_consumes_only_once_it_lands(recorder, monkeypatch, succeed):
    cache = _Cache(succeed)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", cache)
    tile = _tile()
    assert getortho.Tile._enqueue_dds_persistence(tile, b"dds", _manifests())
    assert cache.calls == [("store", True)]
    assert recorder.zooms() == ([16, 15, 14, 13] if succeed else [])


def test_a_cache_without_callbacks_gets_none(recorder, monkeypatch):
    """Fakes (and mocks) that do not advertise ``stored_callbacks``."""
    seen = []

    class Old:
        def enqueue_store(self, *args, **kwargs):
            seen.append(kwargs)
            return True

    monkeypatch.setattr(getortho, "dynamic_dds_cache", Old())
    getortho.Tile._enqueue_dds_persistence(_tile(), b"dds", _manifests())
    assert "on_stored" not in seen[0]
    assert getortho._store_callback_kwargs(SimpleNamespace(), lambda: None) == {}


@pytest.fixture
def dds_cache(tmp_path, monkeypatch):
    cache = DynamicDDSCache(cache_dir=str(tmp_path / "dds"), max_size_mb=0, enabled=True)
    # The pool's work on this thread.
    monkeypatch.setattr(
        cache, "_submit_maintenance", lambda fn, *a, **k: fn(*a, **k) or True
    )
    yield cache
    cache.close()


@pytest.mark.parametrize("stored", [True, False])
def test_the_cache_runs_on_stored_only_after_a_landed_store(dds_cache, monkeypatch, stored):
    monkeypatch.setattr(dds_cache, "store", lambda *a, **k: stored)
    monkeypatch.setattr(dds_cache, "store_incremental", lambda *a, **k: stored)
    ran = []
    assert dds_cache.enqueue_store(TILE_ID, ZOOM, b"x" * 200, None,
                                   on_stored=lambda: ran.append("store"))
    dds_cache.enqueue_incremental(
        TILE_ID, ZOOM, ROW, COL, "BI", ZOOM, b"h" * 128, 1000, 4096, 4096, 13,
        {1: b"d" * 10}, {1: (128, 10)}, on_stored=lambda: ran.append("level"),
    )
    assert ran == (["store", "level"] if stored else [])


def test_the_cache_runs_on_stored_after_an_inline_level_store(dds_cache, monkeypatch):
    monkeypatch.setattr(dds_cache, "_submit_maintenance", lambda fn, *a, **k: False)
    monkeypatch.setattr(dds_cache, "store_incremental", lambda *a, **k: True)
    ran = []
    assert dds_cache.enqueue_incremental(
        TILE_ID, ZOOM, ROW, COL, "BI", ZOOM, b"h" * 128, 1000, 4096, 4096, 13,
        {1: b"d" * 10}, {1: (128, 10)}, on_stored=lambda: ran.append(1),
    )
    assert ran == [1]


def test_a_failing_callback_does_not_fail_the_store(dds_cache, monkeypatch):
    monkeypatch.setattr(dds_cache, "store", lambda *a, **k: True)

    def boom():
        raise RuntimeError("consume failed")

    assert dds_cache.enqueue_store(TILE_ID, ZOOM, b"x" * 200, None, on_stored=boom)


# ---------------------------------------------- which images are held, and how


def test_how_each_image_is_held(monkeypatch):
    monkeypatch.setattr(getortho, "_forget_saved_images", True)
    hold = getortho.Chunk._store_hold

    def chunk(base=False, **values):
        return SimpleNamespace(_is_base_chunk=lambda: base, **values)

    assert hold(chunk(prefetch=True, tile_id=TILE_ID)) == chunk_store.HOLD_DROP
    assert hold(chunk(prefetch=False, tile_id=TILE_ID)) == chunk_store.HOLD_PERSIST
    # Healing downloads belong to no texture: written at the window's end.
    assert hold(chunk(prefetch=True, tile_id=None)) == chunk_store.HOLD_PERSIST
    # The base is kept for good and written at once.
    assert hold(chunk(base=True, prefetch=True, tile_id=TILE_ID)) is None
    monkeypatch.setattr(getortho, "_forget_saved_images", False)
    assert hold(chunk(prefetch=True, tile_id=TILE_ID)) is None


def test_save_cache_hands_the_hold_and_owner_to_the_store(recorder, tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "disk_budget_manager", None)
    monkeypatch.setattr(getortho.disk_brake, "writes_allowed", lambda: True)
    chunk = getortho.Chunk(COL, ROW, "BI", ZOOM, cache_dir=str(tmp_path), tile_id=TILE_ID,
                           skip_cache_check=True)
    chunk.prefetch = True
    chunk.lt_cache_dir = None
    chunk.save_cache(b"\xff\xd8\xff" + b"j" * 50)
    ((args, kwargs),) = recorder.puts
    assert args[:4] == (COL, ROW, ZOOM, "BI")
    # The owner names the image's zoom too: an image of a level the file
    # holds is dropped at the end of its hold (round 2, item 4).
    assert kwargs["hold"] == chunk_store.HOLD_DROP and kwargs["owner"] == (TILE_ID, ZOOM)
    assert kwargs["keep"] is False


def test_a_texture_in_progress_keeps_its_prefetched_images(monkeypatch):
    tiles = OrderedDict()
    tracked, requested = {}, {}
    ledger = prefetch_ledger.PrefetchLedger()
    queue = LevelBuildQueue(lambda job: BUILT)
    monkeypatch.setattr(
        getortho, "spatial_prefetcher",
        SimpleNamespace(_tile_cacher=SimpleNamespace(tiles=tiles)),
    )
    monkeypatch.setattr(getortho, "tile_completion_tracker",
                        SimpleNamespace(_tracked_tiles=tracked))
    monkeypatch.setattr(getortho, "background_dds_builder",
                        SimpleNamespace(_requests=requested))
    monkeypatch.setattr(getortho, "tile_ledger", ledger)
    monkeypatch.setattr(getortho, "level_build_queue", queue)
    in_progress = getortho._texture_in_progress

    assert not in_progress(TILE_ID)
    assert in_progress("not a tile id")

    tiles[TILE_ID] = SimpleNamespace(refs=0)
    assert not in_progress(TILE_ID)  # in memory, nobody reading it
    tiles[TILE_ID].refs = 1
    assert in_progress(TILE_ID)
    tiles.clear()

    ledger.note_read(prefetch_ledger.ledger_key(ROW, COL, ZOOM), 3, time.monotonic())
    assert in_progress(TILE_ID)
    monkeypatch.setattr(getortho, "tile_ledger", prefetch_ledger.PrefetchLedger())
    assert not in_progress(TILE_ID)

    tracked[TILE_ID] = object()
    assert in_progress(TILE_ID)
    tracked.clear()
    requested[TILE_ID] = object()
    assert in_progress(TILE_ID)
    requested.clear()

    class Waiting:
        def __init__(self):
            self.ready = self

        def is_set(self):
            return False

        def add_callback(self, callback):
            pass

    assert queue.register(KEY, 2, ZOOM, time.monotonic() + 60, [Waiting()])
    assert queue.has_jobs_for(KEY)
    assert in_progress(TILE_ID)
    assert not queue.has_jobs_for((ROW, COL + 16, "BI", ZOOM))


def test_released_bytes_leave_the_jpeg_budget(monkeypatch):
    charged = []
    monkeypatch.setattr(getortho, "disk_budget_manager",
                        SimpleNamespace(account_jpeg=charged.append))
    getortho._release_jpeg_budget(300)
    getortho._release_jpeg_budget(0)
    assert charged == [-300]
    monkeypatch.setattr(getortho, "disk_budget_manager", None)
    getortho._release_jpeg_budget(10)  # no budget: nothing to do


def test_the_policy_reaches_the_chunk_store(monkeypatch):
    seen = {}
    monkeypatch.setattr(getortho.chunk_store, "configure_write_policy",
                        lambda **kw: seen.update(kw))
    monkeypatch.setattr(getortho, "_forget_saved_images", True)
    getortho._configure_saved_image_policy()
    assert seen["delay_s"] == getortho.SAVED_IMAGE_WINDOW_S == 180.0
    assert seen["max_pending_bytes"] == getortho._cache_write_limit_bytes()
    assert seen["keep_predicate"] is getortho._texture_in_progress
    assert seen["on_released"] is getortho._release_jpeg_budget
    seen.clear()
    monkeypatch.setattr(getortho, "_forget_saved_images", False)
    getortho._configure_saved_image_policy()
    assert seen == {}


# ------------------------------------------------ levels the file holds, again


class _Everything:
    def __contains__(self, name):
        return True


@pytest.fixture
def prefetcher(tmp_path, monkeypatch):
    """A prefetcher whose tile cache makes real tiles; nothing downloads."""
    monkeypatch.setattr(getortho, "season_colour_table", lambda *a: None)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    monkeypatch.setattr(getortho, "_initial_load", lambda: False)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "prefetch_coordinator", None)
    monkeypatch.setattr(getortho, "tile_ledger", prefetch_ledger.PrefetchLedger())
    monkeypatch.setattr(getortho, "is_prefetch_runtime_allowed", lambda *a, **k: True)
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    monkeypatch.setattr(getortho, "_is_base_zoom", lambda zoom: int(zoom) <= 12)
    monkeypatch.setattr(getortho, "_forget_saved_images", True)
    submitted = []
    monkeypatch.setattr(
        getortho.chunk_getter, "submit",
        lambda chunk, *a, **k: submitted.append(chunk) or True,
    )
    tracked = []
    monkeypatch.setattr(
        getortho, "tile_completion_tracker",
        SimpleNamespace(start_tracking=lambda tile, zoom: tracked.append(tile.id)),
    )
    registered = []
    monkeypatch.setattr(
        getortho, "level_build_queue",
        SimpleNamespace(register=lambda *a: registered.append(a) or True),
    )
    counted = {}
    real_bump = getortho.bump

    def bump(key, n=1):
        counted[key] = counted.get(key, 0) + n
        real_bump(key, n)

    monkeypatch.setattr(getortho, "bump", bump)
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
    p = getortho.SpatialPrefetcher()
    p._tile_cacher = cacher
    p.held = [None]
    monkeypatch.setattr(p, "_cached_level", lambda *args: p.held[0])
    p.submitted, p.tracked, p.registered, p.counted = submitted, tracked, registered, counted
    yield p
    for tile in list(cacher.tiles.values()):
        tile.refs = 0
        tile.close()


def _zooms(chunks):
    out = {}
    for chunk in chunks:
        out[chunk.zoom] = out.get(chunk.zoom, 0) + 1
    return out


def test_the_prefetch_skips_levels_the_file_holds(prefetcher):
    prefetcher.held[0] = 2
    submitted, complete = prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI")
    assert complete
    # Levels 0 and 1; not levels 2 and 3. Level 3 is the base level of this
    # 4096 px texture (its four ZL13 images): coarser ones are halved from
    # it, so ZL12 is never fetched and a held base is not fetched again.
    assert _zooms(prefetcher.submitted) == {16: 256, 15: 64}
    assert submitted == 320
    assert prefetcher.counted["prefetch_levels_skipped_cached"] == 2
    assert prefetcher.tracked == [TILE_ID]


def test_a_complete_file_leaves_nothing_to_fetch(prefetcher):
    prefetcher.held[0] = 0
    prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI")
    assert _zooms(prefetcher.submitted) == {}
    assert prefetcher.counted["prefetch_levels_skipped_cached"] == 4
    assert prefetcher.tracked == []  # no whole-texture build of a saved texture


def test_a_level_job_takes_only_the_levels_to_fetch(prefetcher):
    prefetcher.held[0] = 3
    prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI", first_mip=2, source="paging")
    assert _zooms(prefetcher.submitted) == {14: 16}
    ((key, level, _target, _due, chunks),) = prefetcher.registered
    assert key == KEY and level == 2 and len(chunks) == 16


def test_a_level_the_file_holds_registers_no_job(prefetcher):
    prefetcher.held[0] = 2
    prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI", first_mip=3, source="paging")
    assert _zooms(prefetcher.submitted) == {}
    assert prefetcher.registered == []


def test_the_prefetch_fetches_every_level_without_a_file(prefetcher):
    prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI")
    assert _zooms(prefetcher.submitted) == {16: 256, 15: 64, 14: 16, 13: 4}
    assert "prefetch_levels_skipped_cached" not in prefetcher.counted


def test_with_the_switch_off_the_prefetch_fetches_every_level(prefetcher, monkeypatch):
    monkeypatch.setattr(getortho, "_forget_saved_images", False)
    prefetcher.held[0] = 1
    prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI")
    assert _zooms(prefetcher.submitted) == {16: 256, 15: 64, 14: 16, 13: 4}


def test_the_zl12_switch_fetches_the_one_image_base_as_before(prefetcher, monkeypatch):
    """``AO_ZL12_BASE=1``: the base is the one ZL12 image again, fetched
    even when the file holds its level (the low-zoom base on disk)."""
    monkeypatch.setenv("AO_ZL12_BASE", "1")
    prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI")
    assert _zooms(prefetcher.submitted) == {16: 256, 15: 64, 14: 16, 13: 4, 12: 1}
    prefetcher.submitted.clear()
    prefetcher.held[0] = 0
    prefetcher._prefetch_tile(ROW, COL, ZOOM, "BI")
    assert _zooms(prefetcher.submitted) == {12: 1}


# ------------------------------------------ the level builder needs its level


_JPEGS = {}


def _jpeg_for(path, folder):
    import zlib

    from autoortho.aoimage import AoImage

    name = os.path.basename(path)
    if name not in _JPEGS:
        seed = zlib.crc32(name.encode())
        colour = (seed & 0xFF, (seed >> 8) & 0xFF, (seed >> 16) & 0xFF)
        out = folder / "one.jpg"
        AoImage.new("RGBA", (256, 256), colour).write_jpg(str(out))
        _JPEGS[name] = out.read_bytes()
        out.unlink()
    return _JPEGS[name]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Imagery for every image but those of ``world.missing`` zooms."""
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
    monkeypatch.setattr(getortho, "_persist_partial_dds", True)
    monkeypatch.setattr(getortho, "tile_completion_tracker", None)
    monkeypatch.setattr(getortho, "prefetch_coordinator", None)
    monkeypatch.setattr(getortho, "tile_ledger", prefetch_ledger.PrefetchLedger())
    monkeypatch.setattr(getortho, "_is_base_zoom", lambda zoom: int(zoom) <= 12)
    monkeypatch.setattr(getortho, "_forget_saved_images", True)
    downloads = []
    monkeypatch.setattr(
        getortho.chunk_getter, "submit", lambda chunk, *a, **k: downloads.append(chunk)
    )
    store = _Store()
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: store)
    images = tmp_path / "images"
    images.mkdir()
    missing_zooms = set()

    def read(paths):
        return {
            p: _jpeg_for(p, images) for p in paths
            if int(os.path.basename(p).split("_")[2]) not in missing_zooms
        }

    monkeypatch.setattr(getortho, "_batch_read_cache_files", read)
    cache = DynamicDDSCache(cache_dir=str(tmp_path / "dds"), max_size_mb=0, enabled=True)
    monkeypatch.setattr(cache, "_submit_maintenance", lambda fn, *a, **k: False)
    monkeypatch.setattr(getortho, "dynamic_dds_cache", cache)
    tiles = []

    def tile(name):
        t = getortho.Tile(COL, ROW, "BI", ZOOM, cache_dir=str(tmp_path / name), max_zoom=ZOOM)
        tiles.append(t)
        return t

    w = SimpleNamespace(cache=cache, tile=tile, store=store, downloads=downloads,
                        missing_zooms=missing_zooms)
    yield w
    for t in tiles:
        t.refs = 0
        t.close()
    cache.close()


def test_a_saved_level_consumes_its_images(world):
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    assert world.cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM) == 2
    # A level store: a live tile reads levels 2 and coarser from the file
    # now, and the fallbacks paint from them (round 2, item 4). ZL12 is the
    # base.
    assert world.store.zooms() == [14, 13]
    assert world.store.kinds == ["level", "level"]


def test_nothing_is_consumed_when_the_level_is_not_saved(world, monkeypatch):
    monkeypatch.setattr(world.cache, "store_incremental", lambda *a, **k: False)
    world.tile("a").build_level_in_background(2, thread_cap=2)
    assert world.store.consumed == []


def test_the_builder_needs_only_the_levels_the_file_lacks(world):
    first = world.tile("a")
    assert first.build_level_in_background(3, thread_cap=2) == BUILT
    assert world.cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM) == 3
    dds_path, _ddm = world.cache._paths_for(ROW, COL, "BI", ZOOM, ZOOM)

    def saved(level):
        mm = first.dds.mipmap_list[level]
        with open(dds_path, "rb") as f:
            return f.read()[mm.startpos:mm.startpos + mm.length]

    before = {level: saved(level) for level in (3, 4)}
    # Levels 3 and 4 are saved: their images are gone.
    world.missing_zooms.update({13, 12})
    tile = world.tile("b")
    assert tile.build_level_in_background(1, thread_cap=2) == BUILT
    assert world.cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM) == 1
    assert not world.downloads, "a background build must not download"
    # The saved levels were not replaced by halved ones, in the file or in
    # the tile, which read them from the file.
    assert {level: saved(level) for level in (3, 4)} == before
    for level in (3, 4):
        mm = tile.dds.mipmap_list[level]
        assert mm.buffer.read_at(0, mm.length) == before[level]
    # Each level store consumed the images of its own levels once: ZL13 by
    # the first, ZL15 and ZL14 by the second (ZL12 is the base).
    assert world.store.zooms() == [13, 15, 14]


def test_a_level_the_file_lacks_still_needs_its_images(world):
    assert world.tile("a").build_level_in_background(3, thread_cap=2) == BUILT
    world.missing_zooms.update({13, 12, 14})
    assert world.tile("b").build_level_in_background(1, thread_cap=2) == "missing_imagery"
    assert world.cache.finest_level(ROW, COL, "BI", ZOOM, ZOOM) == 3


def test_with_the_switch_off_the_builder_needs_every_level(world, monkeypatch):
    assert world.tile("a").build_level_in_background(3, thread_cap=2) == BUILT
    world.missing_zooms.update({13, 12})
    monkeypatch.setattr(getortho, "_forget_saved_images", False)
    world.store.consumed.clear()
    assert world.tile("b").build_level_in_background(1, thread_cap=2) == "missing_imagery"
    assert world.store.consumed == []


# ----------------------------------------------------------------- the switch


def _import_state(tmp_path, env_value):
    root = os.path.dirname(os.path.dirname(os.path.abspath(getortho.__file__)))
    env = dict(os.environ)
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("AO_KEEP_SAVED_IMAGES", None)
    if env_value is not None:
        env["AO_KEEP_SAVED_IMAGES"] = env_value
    code = (
        "from autoortho import getortho, chunk_store\n"
        "print(getortho._forget_saved_images, chunk_store.write_policy_delay())\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(tmp_path), env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip().splitlines()[-1]


def test_the_switch_is_on_by_default_and_off_with_the_variable(tmp_path):
    assert _import_state(tmp_path, None) == "True 180.0"
    assert _import_state(tmp_path, "1") == "False 0.0"


def test_with_the_switch_off_nothing_is_consumed(recorder, monkeypatch):
    monkeypatch.setattr(getortho, "_forget_saved_images", False)
    assert getortho._consume_saved_level_images(_tile(), None, _manifests()) == 0
    assert getortho._saved_levels_callback(_tile(), (1,)) is None
    assert recorder.consumed == []


# ------------------------------------ images other tile-name zooms also use


def test_an_airport_texture_consumes_only_what_the_texture_around_it_lacks(
    recorder, monkeypatch
):
    # A ZL18 texture inside a ZL16 one built at ZL17: zooms 17 and coarser
    # are the ZL16 texture's images too.
    cacher = SimpleNamespace(_get_target_zoom_level=lambda zoom, row=None, col=None: 17)
    monkeypatch.setattr(getortho, "spatial_prefetcher", SimpleNamespace(_tile_cacher=cacher))
    row18, col18 = ROW << 2, COL << 2
    airport = _tile(id=f"{row18}_{col18}_BI_18", tilename_zoom=18, max_zoom=18,
                    row=row18, col=col18, min_zoom=13)
    getortho._consume_saved_level_images(airport, None, _manifests())
    assert recorder.zooms() == [18]


def test_a_texture_keeps_the_images_under_airport_textures(recorder, monkeypatch):
    row18, col18 = (ROW << 2) + 16, (COL << 2) + 32  # one ZL18 texture inside
    lookup = SimpleNamespace(is_ready=True)
    monkeypatch.setattr(getortho, "_terrain_lookups", [lookup])
    monkeypatch.setattr(getortho, "get_highzoom_tiles_near",
                        lambda lat, lon, radius_nm=40.0, maptype_filter=None:
                        [(row18, col18, "BI", 18), (row18 + 4096, col18, "BI", 18)])
    getortho._consume_saved_level_images(_tile(), None, _manifests())
    consumed = {zoom: set(keys) for _maptype, zoom, keys in recorder.consumed}
    # Level 0 (ZL16): the airport texture covers 4 x 4 of its images.
    assert len(consumed[16]) == 256 - 16
    assert (COL + 8, ROW + 4) not in consumed[16]
    assert (COL, ROW) in consumed[16]
    # ZL13 (one image per 2 x 2 ZL14): the one over the airport is kept.
    assert len(consumed[13]) == 3


def test_nothing_is_consumed_before_the_terrain_index_is_ready(recorder, monkeypatch):
    monkeypatch.setattr(getortho, "_terrain_lookups", [SimpleNamespace(is_ready=False)])
    assert getortho._consume_saved_level_images(_tile(), None, _manifests()) == 0
    assert recorder.consumed == []


def test_dynamic_zoom_keeps_every_image(recorder, monkeypatch):
    monkeypatch.setattr(getortho.CFG.autoortho, "max_zoom_mode", "dynamic", raising=False)
    assert getortho._consume_saved_level_images(_tile(), None, _manifests()) == 0
    assert recorder.consumed == []
