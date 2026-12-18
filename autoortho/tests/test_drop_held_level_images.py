"""Images of a level the texture's cache file holds are not written, whoever
fetched them (fewer-writes round, item 2; AO_DROP_HELD_LEVEL_IMAGES).

The held-level verdict covered prefetched images only, and kept the images of
a level consumed before (the download-loop guard). Now an image fetched for a
read is dropped at the end of its hold too (the store's
``persist_drop_predicate``), a level consumed again gives up its images
again, and level 0 counts as held once the file is whole and exact. A later
download of a dropped image is counted as the harm of the drop.
"""

from collections import OrderedDict
from types import SimpleNamespace

import pytest

from autoortho import chunk_store, getortho
from autoortho.chunk_store import HOLD_DROP, HOLD_PERSIST, ChunkStore
from autoortho.level_builder import BUILT
from autoortho.tests.test_file_levels_live import (  # noqa: F401 (fixtures)
    COL,
    ROW,
    TILE_ID,
    ZOOM,
    _Cache,
    verdicts,
    world,
)

DELAY = 60.0
DATA = b"\xff\xd8\xff" + b"x" * 97


def _store(tmp_path, now, **policy):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01, clock=lambda: now[0])
    options = dict(delay_s=DELAY, max_pending_bytes=1_000_000)
    options.update(policy)
    store.set_write_policy(**options)
    return store


def _stored(store):
    return {(col, row, zoom) for col, row, zoom, _name, *_ in store.iter_chunks()}


def _end_windows(store, now):
    now[0] += DELAY + 1
    store.release_due()
    assert store.flush()


@pytest.fixture
def counted(monkeypatch):
    counts = {}

    def bump(key, n=1):
        counts[key] = counts.get(key, 0) + n

    monkeypatch.setattr(getortho, "bump", bump)
    monkeypatch.setattr(getortho, "bump_many", lambda items: [
        bump(key, n) for key, n in items.items()])
    return counts


@pytest.fixture
def dropped(monkeypatch):
    record = {}
    monkeypatch.setattr(getortho, "_dropped_images", record)
    monkeypatch.setattr(getortho, "_dropped_maptypes", {})
    monkeypatch.setattr(getortho, "_kept_again_images", OrderedDict())
    return record


# ------------------------------------------------------------- the store

def test_a_read_fetched_image_is_dropped_with_a_reason(tmp_path):
    now = [1000.0]
    released, noted, asked = [], [], []

    def predicate(owner):
        asked.append(owner)
        return chunk_store.DROP_SAVED_LEVEL_READ if owner[1] == 14 else None

    store = _store(tmp_path, now, persist_drop_predicate=predicate,
                   on_released=released.append,
                   on_dropped=lambda reason, keys: noted.append((reason, sorted(keys))))
    try:
        store.put(1, 1, 14, "BI", DATA, hold=HOLD_PERSIST, owner=(TILE_ID, 14))
        store.put(2, 1, 14, "BI", DATA, hold=HOLD_PERSIST, owner=(TILE_ID, 14))
        store.put(2, 2, 15, "BI", DATA, hold=HOLD_PERSIST, owner=(TILE_ID, 15))
        _end_windows(store, now)
        assert _stored(store) == {(2, 2, 15)}
        assert store.get(1, 1, 14, "BI") is None
        # One question per owner.
        assert sorted(asked) == [(TILE_ID, 14), (TILE_ID, 15)]
        assert store.stats["writes_dropped_read_fetched"] == 2
        assert store.stats["bytes_dropped_read_fetched"] == 2 * len(DATA)
        assert store.stats["writes_dropped_saved_level_read"] == 2
        assert store.stats["bytes_dropped_saved_level_read"] == 2 * len(DATA)
        # Not counted as prefetched images nothing used.
        assert store.stats.get("writes_dropped_unconsumed", 0) == 0
        assert store.stats.get("bytes_dropped_unconsumed", 0) == 0
        assert store.stats["writes_persisted_after_window"] == 1
        assert released == [2 * len(DATA)]
        assert noted == [("saved_level_read", [("BI", 14, 1, 1), ("BI", 14, 2, 1)])]
        assert store.pending_bytes == 0
    finally:
        store.close()


@pytest.mark.parametrize("answer", [None, False, True, "drop", chunk_store.HOLD_DROP])
def test_only_a_reasoned_drop_drops_a_read_fetched_image(tmp_path, answer):
    now = [1000.0]
    store = _store(tmp_path, now, persist_drop_predicate=lambda owner: answer)
    try:
        store.put(1, 1, 14, "BI", DATA, hold=HOLD_PERSIST, owner=(TILE_ID, 14))
        _end_windows(store, now)
        assert _stored(store) == {(1, 1, 14)}
    finally:
        store.close()


def test_a_failing_persist_predicate_writes_the_image(tmp_path):
    now = [1000.0]

    def broken(owner):
        raise RuntimeError("verdict failed")

    store = _store(tmp_path, now, persist_drop_predicate=broken)
    try:
        store.put(1, 1, 14, "BI", DATA, hold=HOLD_PERSIST, owner=(TILE_ID, 14))
        _end_windows(store, now)
        assert _stored(store) == {(1, 1, 14)}
    finally:
        store.close()


def test_without_a_persist_predicate_read_fetched_images_are_written(tmp_path):
    now = [1000.0]
    store = _store(tmp_path, now, keep_predicate=lambda owner: chunk_store.DROP_SAVED_LEVEL)
    try:
        store.put(1, 1, 14, "BI", DATA, hold=HOLD_PERSIST, owner=(TILE_ID, 14))
        store.put(2, 1, 14, "BI", DATA, hold=HOLD_DROP, owner=(TILE_ID, 14))
        _end_windows(store, now)
        assert _stored(store) == {(1, 1, 14)}
    finally:
        store.close()


def test_prefetched_drops_with_a_reason_are_handed_on(tmp_path):
    now = [1000.0]
    noted = []
    store = _store(
        tmp_path, now,
        keep_predicate=lambda owner: (
            chunk_store.DROP_SAVED_LEVEL if owner[1] == 14 else False),
        on_dropped=lambda reason, keys: noted.append((reason, list(keys))),
    )
    try:
        store.put(1, 1, 14, "BI", DATA, hold=HOLD_DROP, owner=(TILE_ID, 14))
        store.put(2, 2, 15, "BI", DATA, hold=HOLD_DROP, owner=(TILE_ID, 15))
        _end_windows(store, now)
        assert _stored(store) == set()
        # A plain drop (fetched for nothing) has no reason: not handed on.
        assert noted == [("saved_level", [("BI", 14, 1, 1)])]
        assert store.stats["writes_dropped_unconsumed"] == 2
        assert store.stats["bytes_dropped_unconsumed"] == 2 * len(DATA)
    finally:
        store.close()


def test_configure_write_policy_carries_the_new_hooks(monkeypatch):
    monkeypatch.setattr(chunk_store, "_write_policy", {})
    applied = []
    store = SimpleNamespace(set_write_policy=lambda **kw: applied.append(kw))
    monkeypatch.setattr(chunk_store, "open_stores", lambda: [store])

    def predicate(owner):
        return None

    def note(reason, keys):
        return None

    chunk_store.configure_write_policy(
        delay_s=10.0, persist_drop_predicate=predicate, on_dropped=note)
    assert applied[0]["persist_drop_predicate"] is predicate
    assert applied[0]["on_dropped"] is note
    assert chunk_store.is_drop_verdict(chunk_store.DROP_SAVED_LEVEL_AGAIN)
    assert not chunk_store.is_drop_verdict(False)


# --------------------------------------------------------------- the verdicts

class _Whole(_Cache):
    """A whole, exact file: every level held, level 0 too."""

    def __init__(self):
        super().__init__(1)

    def finest_level(self, row, col, maptype, tilename_zoom, max_zoom):
        return 0


def test_the_switch_is_on_unless_set_to_0(monkeypatch):
    monkeypatch.delenv("AO_DROP_HELD_LEVEL_IMAGES", raising=False)
    assert getortho._env_on("AO_DROP_HELD_LEVEL_IMAGES") is True
    monkeypatch.setenv("AO_DROP_HELD_LEVEL_IMAGES", "0")
    assert getortho._env_on("AO_DROP_HELD_LEVEL_IMAGES") is False


def test_a_read_fetched_image_of_a_level_the_file_holds_is_dropped(
        verdicts, monkeypatch, counted):
    monkeypatch.setattr(getortho, "_drop_held_level_images", True)
    verdict = getortho._held_level_persist_verdict
    assert verdict((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL_READ
    assert counted["saved_image_holds_level_in_file_read_verdicts"] == 1
    # Level 1 is not in the file; the base zooms; level 0 of a partial file.
    assert verdict((TILE_ID, 15)) is None
    assert verdict((TILE_ID, 13)) is None
    assert verdict((TILE_ID, 16)) is None
    # Even while X-Plane has the texture open (a live tile reads the level
    # from the file).
    verdicts.tiles[TILE_ID] = SimpleNamespace(refs=1)
    assert verdict((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL_READ
    # Owners without a texture or a zoom are written.
    assert verdict(TILE_ID) is None
    assert verdict(None) is None
    assert verdict(("bad id", 14)) is None
    # No file: written.
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Cache(None))
    assert verdict((TILE_ID, 14)) is None


def test_with_the_switch_off_read_fetched_images_are_written(verdicts, monkeypatch):
    monkeypatch.setattr(getortho, "_drop_held_level_images", False)
    assert getortho._held_level_persist_verdict((TILE_ID, 14)) is None
    # Prefetched ones are dropped as before.
    assert getortho._texture_in_progress((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL


def test_protected_shared_or_dynamic_images_are_written(verdicts, monkeypatch):
    monkeypatch.setattr(getortho, "_drop_held_level_images", True)
    verdict = getortho._held_level_persist_verdict
    monkeypatch.setattr(getortho, "disk_budget_manager", SimpleNamespace(
        protect_jpeg=lambda name: name.startswith(f"{COL >> 2}_{ROW >> 2}_14_")))
    assert verdict((TILE_ID, 14)) is None
    monkeypatch.setattr(getortho, "disk_budget_manager", None)
    monkeypatch.setattr(getortho, "_terrain_lookups", [SimpleNamespace(is_ready=False)])
    assert verdict((TILE_ID, 14)) is None
    monkeypatch.setattr(getortho, "_terrain_lookups", [])
    monkeypatch.setattr(getortho.CFG.autoortho, "max_zoom_mode", "dynamic", raising=False)
    assert verdict((TILE_ID, 14)) is None
    monkeypatch.setattr(getortho.CFG.autoortho, "max_zoom_mode", "fixed", raising=False)
    monkeypatch.setattr(getortho, "_consume_level_images", False)
    assert verdict((TILE_ID, 14)) is None
    monkeypatch.setattr(getortho, "_consume_level_images", True)
    assert verdict((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL_READ


def test_level0_of_a_whole_file_is_held(verdicts, monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Whole())
    monkeypatch.setattr(getortho, "_drop_held_level_images", True)
    assert getortho._held_level_persist_verdict((TILE_ID, 16)) is chunk_store.DROP_SAVED_LEVEL_READ
    assert getortho._texture_in_progress((TILE_ID, 16)) is chunk_store.DROP_SAVED_LEVEL
    # A finer zoom than the texture's: no level.
    assert getortho._held_level_persist_verdict((TILE_ID, 17)) is None
    # A file being healed is not whole (finest_level gives nothing then).
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Cache(None))
    assert getortho._held_level_persist_verdict((TILE_ID, 16)) is None
    # Off: level 0 is never a held level.
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Whole())
    monkeypatch.setattr(getortho, "_drop_held_level_images", False)
    assert getortho._texture_in_progress((TILE_ID, 16)) is not chunk_store.DROP_SAVED_LEVEL


def test_images_of_a_level_consumed_before_go_while_the_file_holds_it(
        verdicts, monkeypatch, counted):
    monkeypatch.setattr(getortho, "_drop_held_level_images", True)
    getortho._consumed_levels[(TILE_ID, ZOOM, 14)] = True
    assert getortho._texture_in_progress((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL_AGAIN
    assert getortho._held_level_persist_verdict((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL_AGAIN
    assert counted["saved_image_holds_level_in_file_again_verdicts"] == 2
    # The file is gone: the guard keeps them, as before.
    monkeypatch.setattr(getortho, "dynamic_dds_cache", _Cache(None))
    assert getortho._texture_in_progress((TILE_ID, 14)) is True
    assert getortho._held_level_persist_verdict((TILE_ID, 14)) is None
    assert counted["saved_image_hold_kept_consumed_before_verdicts"] == 2


def _texture(**overrides):
    tile = SimpleNamespace(
        id=TILE_ID, cache_dir="cache", max_zoom=ZOOM, max_mipmap=4, min_zoom=12,
        tilename_zoom=ZOOM, col=COL, row=ROW, width=16, height=16, maptype="BI",
        chunks_per_row=16, chunks_per_col=16, _standin_mipmaps=set(),
        dds=SimpleNamespace(total_size=None),
    )
    for name, value in overrides.items():
        setattr(tile, name, value)
    return tile


def test_a_level_consumed_again_gives_up_its_images(verdicts, monkeypatch, counted, dropped):
    monkeypatch.setattr(getortho, "_drop_held_level_images", True)
    store = SimpleNamespace(consumed=[], contains_many=lambda maptype, zoom, keys: set(keys))
    store.consume = lambda maptype, zoom, keys, kind=None: store.consumed.append(
        (zoom, kind, len(set(keys)))) or 0
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: store)
    assert getortho._consume_saved_level_images(_texture(), (2, 3, 4)) == 16
    # Built again from images fetched again: they go again.
    assert getortho._consume_saved_level_images(_texture(), (2, 3, 4)) == 16
    assert store.consumed == [(14, "level", 16), (14, "again", 16)]
    assert counted["saved_level_images_consumed_fetched_again"] == 16
    assert "saved_level_images_kept_fetched_again" not in counted
    assert len(dropped) == 16 and set(dropped.values()) == {"consumed_again"}
    # Gone already (nothing in the store): nothing to consume.
    store.contains_many = lambda maptype, zoom, keys: set()
    assert getortho._consume_saved_level_images(_texture(), (2, 3, 4)) == 0
    assert len(store.consumed) == 2
    assert counted["saved_level_images_consumed_before"] == 16


def test_with_the_switch_off_a_level_consumed_again_keeps_its_images(
        verdicts, monkeypatch, counted, dropped):
    monkeypatch.setattr(getortho, "_drop_held_level_images", False)
    store = SimpleNamespace(consumed=[], contains_many=lambda maptype, zoom, keys: set(keys))
    store.consume = lambda maptype, zoom, keys, kind=None: store.consumed.append(zoom) or 0
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: store)
    assert getortho._consume_saved_level_images(_texture(), (2, 3, 4)) == 16
    assert getortho._consume_saved_level_images(_texture(), (2, 3, 4)) == 0
    assert store.consumed == [14]
    assert counted["saved_level_images_kept_fetched_again"] == 16
    assert dropped == {}


# ------------------------------------------------------------------ the harm

def _chunk(zoom, col, row, size=50, maptype="BI"):
    return SimpleNamespace(zoom=zoom, col=col, row=row, data=b"y" * size, maptype=maptype)


def test_a_download_of_a_dropped_image_is_counted(monkeypatch, counted, dropped):
    getortho._note_dropped_images("saved_level_read", [("BI", 14, 5, 6), ("BI", 14, 5, 7)])
    monkeypatch.setattr(getortho.download_ledger, "ENABLED", False)
    getortho._account_download(_chunk(14, 5, 6), None)
    assert counted == {
        "held_level_drop_refetched_chunks": 1,
        "held_level_drop_refetched_bytes": 50,
        "held_level_drop_refetched_chunks:saved_level_read": 1,
        "held_level_drop_refetched_bytes:saved_level_read": 50,
        "held_level_drop_kept_again_images": 1,
    }
    # Once per drop; other images are not counted.
    getortho._account_download(_chunk(14, 5, 6), None)
    getortho._account_download(_chunk(15, 5, 6), None)
    assert counted["held_level_drop_refetched_chunks"] == 1
    assert len(dropped) == 1


def test_the_record_of_dropped_images_is_bounded(monkeypatch, dropped):
    monkeypatch.setattr(getortho, "_DROPPED_IMAGES_MAX", 3)
    getortho._note_dropped_images("saved_level", [("BI", 14, c, 0) for c in range(5)])
    assert len(dropped) == 3
    key = getortho._dropped_image_key
    assert key("BI", 14, 0, 0) not in dropped
    assert key("BI", 14, 4, 0) in dropped
    # Positions do not collide across zooms or map types.
    assert key("BI", 14, 1, 0) != key("BI", 15, 1, 0)
    assert key("BI", 14, 0, 1) != key("BI", 14, 1, 0)
    assert key("BI", 14, 1, 0) != key("EOX", 14, 1, 0)


def test_a_download_of_another_map_type_is_not_a_refetch(monkeypatch, counted, dropped):
    getortho._note_dropped_images("saved_level_read", [("BI", 14, 5, 6)])
    monkeypatch.setattr(getortho.download_ledger, "ENABLED", False)
    getortho._account_download(_chunk(14, 5, 6, maptype="EOX"), None)
    assert "held_level_drop_refetched_chunks" not in counted
    getortho._account_download(_chunk(14, 5, 6), None)
    assert counted["held_level_drop_refetched_chunks"] == 1


def test_a_refetched_image_keeps_its_level_from_then_on(verdicts, monkeypatch, counted, dropped):
    # The download-loop guard, with item 2 on: once an image dropped while
    # its level was in the file is downloaded again, the level keeps its
    # images, whatever the file holds.
    monkeypatch.setattr(getortho, "_drop_held_level_images", True)
    monkeypatch.setattr(getortho.download_ledger, "ENABLED", False)
    verdict = getortho._held_level_persist_verdict
    assert verdict((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL_READ
    assert getortho._texture_in_progress((TILE_ID, 14)) is chunk_store.DROP_SAVED_LEVEL
    getortho._note_dropped_images("saved_level_read", [("BI", 14, COL >> 2, ROW >> 2)])
    getortho._account_download(_chunk(14, COL >> 2, ROW >> 2), None)
    assert counted["held_level_drop_kept_again_images"] == 1
    # Written from now on, prefetched or fetched for a read.
    assert verdict((TILE_ID, 14)) is None
    assert getortho._texture_in_progress((TILE_ID, 14)) is True
    assert counted["saved_image_hold_kept_refetched_verdicts"] == 2
    # Another map type at the same place is not kept by it.
    assert getortho._level_kept_again(ROW, COL, "BI", ZOOM, 14)
    assert not getortho._level_kept_again(ROW, COL, "EOX", ZOOM, 14)
    # Off: the switch decides alone, as before.
    monkeypatch.setattr(getortho, "_drop_held_level_images", False)
    assert verdict((TILE_ID, 14)) is None


def test_a_level_with_a_refetched_image_is_not_consumed_again(
        verdicts, monkeypatch, counted, dropped):
    monkeypatch.setattr(getortho, "_drop_held_level_images", True)
    monkeypatch.setattr(getortho.download_ledger, "ENABLED", False)
    store = SimpleNamespace(consumed=[], contains_many=lambda maptype, zoom, keys: set(keys))
    store.consume = lambda maptype, zoom, keys, kind=None: store.consumed.append(
        (zoom, kind, len(set(keys)))) or 0
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: store)
    assert getortho._consume_saved_level_images(_texture(), (2, 3, 4)) == 16
    # Built again from images fetched again, consumed again, and one of them
    # downloaded a third time: the level keeps its images now.
    assert getortho._consume_saved_level_images(_texture(), (2, 3, 4)) == 16
    getortho._account_download(_chunk(14, COL >> 2, ROW >> 2), None)
    assert counted["held_level_drop_refetched_chunks:consumed_again"] == 1
    assert getortho._consume_saved_level_images(_texture(), (2, 3, 4)) == 0
    assert store.consumed == [(14, "level", 16), (14, "again", 16)]
    assert counted["saved_level_images_kept_refetched"] == 16


def test_the_store_and_the_verdict_together(verdicts, monkeypatch, tmp_path, counted, dropped):
    monkeypatch.setattr(getortho, "_drop_held_level_images", True)
    now = [1000.0]
    store = _store(tmp_path, now,
                   persist_drop_predicate=getortho._held_level_persist_verdict,
                   on_dropped=getortho._note_dropped_images)
    try:
        store.put(COL >> 2, ROW >> 2, 14, "BI", DATA, hold=HOLD_PERSIST, owner=(TILE_ID, 14))
        store.put(COL >> 1, ROW >> 1, 15, "BI", DATA, hold=HOLD_PERSIST, owner=(TILE_ID, 15))
        _end_windows(store, now)
        assert _stored(store) == {(COL >> 1, ROW >> 1, 15)}
        assert set(dropped.values()) == {"saved_level_read"}
        monkeypatch.setattr(getortho.download_ledger, "ENABLED", False)
        getortho._account_download(_chunk(14, COL >> 2, ROW >> 2), None)
        assert counted["held_level_drop_refetched_chunks:saved_level_read"] == 1
    finally:
        store.close()


def test_the_policy_hands_the_store_its_hooks(monkeypatch):
    seen = {}
    monkeypatch.setattr(getortho.chunk_store, "configure_write_policy",
                        lambda **kw: seen.update(kw))
    monkeypatch.setattr(getortho, "_forget_saved_images", True)
    monkeypatch.setattr(getortho, "_drop_held_level_images", True)
    getortho._configure_saved_image_policy()
    assert seen["persist_drop_predicate"] is getortho._held_level_persist_verdict
    assert seen["on_dropped"] is getortho._note_dropped_images
    seen.clear()
    monkeypatch.setattr(getortho, "_drop_held_level_images", False)
    getortho._configure_saved_image_policy()
    assert seen["persist_drop_predicate"] is None


# ------------------------------------------------------- a live tile, end to end

def test_a_level_built_again_gives_up_the_images_fetched_again(world, monkeypatch):
    # As test_consumed_images_are_downloaded_again_only_without_the_file,
    # with item 2 on: the third build's level store consumes the images
    # fetched again instead of keeping them.
    monkeypatch.setattr(getortho, "_drop_held_level_images", True)
    monkeypatch.setattr(getortho, "_dropped_images", {})
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    assert [zoom for zoom, _kind in world.store.consumed] == [14]
    world.missing.update({14})
    world.cache.invalidate(TILE_ID, ZOOM)
    again = world.tile("c")
    again.get_mipmap(2, time_budget=getortho.TimeBudget(0.2))
    assert {chunk.zoom for chunk in world.downloads} >= {14}
    world.missing.clear()
    third = world.tile("d")
    assert third.build_level_in_background(2, thread_cap=2) == BUILT
    assert world.store.consumed == [(14, "level"), (14, "again")]
    assert world.counted["saved_level_images_consumed_fetched_again"] == 16
    assert "saved_level_images_kept_fetched_again" not in world.counted
    assert len(getortho._dropped_images) == 16
