"""OrthoStreamXP gap plan: the counters that size B1 (image write-behind).

What the image store writes (bytes, touches, commits), where its reads come
from (the pending map or the database, by age), what eviction drops, and how
old an image is when a saved texture or level uses it.
"""

import threading
import time
import types

import pytest

from autoortho import chunk_store, getortho, storage_stats
from autoortho.aopipeline import disk_budget_manager as dbm
from autoortho.aopipeline import dynamic_dds_cache as ddc


def _jpeg(tag, size=100) -> bytes:
    body = (str(tag).encode() * size)[: max(0, size - 3)]
    return b"\xff\xd8\xff" + body


class _Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def store(tmp_path, clock):
    made = chunk_store.ChunkStore(str(tmp_path), clock=clock)
    yield made
    made.close()


@pytest.fixture
def held_store(tmp_path, clock):
    """A store whose writer never runs: every write stays pending."""
    made = chunk_store.ChunkStore(str(tmp_path / "held"), clock=clock)
    made._ensure_writer = lambda: None
    yield made
    with made._pending_lock:
        made._pending.clear()
    made.close()


# ------------------------------------------------------------------ reads

def test_reads_from_the_pending_map_are_counted_apart(held_store):
    held_store.put(1, 2, 16, "BI", _jpeg("a", 120))
    held_store.put(3, 2, 16, "BI", _jpeg("b", 80))
    held_store.mark_no_imagery(5, 2, 16, "BI")

    found = held_store.get_many("BI", 16, [(1, 2), (3, 2), (5, 2), (7, 2)])

    assert set(found) == {(1, 2), (3, 2)}
    stats = held_store.stats
    assert stats["hits_pending"] == 2
    assert stats["hit_pending_bytes"] == 200
    assert stats["hits_db"] == 0
    assert stats["hits"] == 2
    assert stats["reads"] == 4


def test_reads_from_the_database_are_counted_by_age(store, clock):
    start = clock.now
    clock.now = start - 5000          # an hour and more ago
    store.put(0, 0, 16, "BI", _jpeg("old", 300))
    clock.now = start - 700           # between 10 min and an hour
    store.put(1, 0, 16, "BI", _jpeg("mid", 200))
    clock.now = start - 200           # between 2 and 10 min
    store.put(2, 0, 16, "BI", _jpeg("new", 150))
    clock.now = start - 30            # under 2 min
    store.put(3, 0, 16, "BI", _jpeg("hot", 100))
    assert store.flush()
    clock.now = start

    found = store.get_many("BI", 16, [(0, 0), (1, 0), (2, 0), (3, 0), (4, 0)])

    assert len(found) == 4
    stats = store.stats
    assert stats["hits_db"] == 4
    assert stats["hit_db_bytes"] == 750
    assert stats["hits_pending"] == 0
    assert stats["hits_db_age_lt120s"] == 1
    assert stats["hits_db_age_lt600s"] == 1
    assert stats["hits_db_age_lt3600s"] == 1
    assert stats["hits_db_age_ge3600s"] == 1


def test_the_age_buckets_have_fixed_names():
    assert chunk_store._HIT_AGE_LABELS == ("lt120s", "lt600s", "lt3600s", "ge3600s")
    assert chunk_store._hit_age_label(0) == "lt120s"
    assert chunk_store._hit_age_label(119.9) == "lt120s"
    assert chunk_store._hit_age_label(120) == "lt600s"
    assert chunk_store._hit_age_label(3600) == "ge3600s"
    assert chunk_store._hit_age_label(-5) == "lt120s"  # a clock step back


# ------------------------------------------------------------------ writes

def test_commits_count_rows_bytes_and_touches(store, clock):
    store.put(0, 0, 16, "BI", _jpeg("a", 400))
    store.put(1, 0, 16, "BI", _jpeg("b", 100))
    store.mark_no_imagery(2, 0, 16, "BI")
    assert store.flush()

    stats = store.stats
    assert stats["rows_written"] == 3
    assert stats["data_bytes_written"] == 500
    assert stats["touches_written"] == 0
    assert 1 <= stats["commits"] <= stats["batches"]

    # A read of a row untouched for hours touches it: a write without data.
    clock.now += chunk_store._TOUCH_AFTER_SECONDS + 10
    assert store.get(0, 0, 16, "BI") == _jpeg("a", 400)
    assert store.flush()
    assert store.stats["touches_written"] == 1
    assert store.stats["data_bytes_written"] == 500
    assert store.stats["rows_written"] == 3


def _pending(store, writes):
    """Writes as the writer meets them: each the pending entry of its key (a
    write that is no longer one is skipped, B1)."""
    for write in writes:
        store._pending[write.key] = write
    return writes


def test_a_batch_over_two_bands_is_two_commits(store):
    far = 1 << 14  # another ZL12 band at ZL16
    store._commit(_pending(store, [
        chunk_store._Write(("BI", 16, 0, 0), chunk_store.STATUS_DATA, _jpeg("a", 50), 1),
        chunk_store._Write(("BI", 16, far, far), chunk_store.STATUS_DATA, _jpeg("b", 60), 1),
    ]))
    assert chunk_store.band_for(0, 0, 16) != chunk_store.band_for(far, far, 16)
    assert store.stats["commits"] == 2
    assert store.stats["batches"] == 1
    assert store.stats["data_bytes_written"] == 110


def test_a_failed_commit_counts_nothing(store, monkeypatch):
    monkeypatch.setattr(chunk_store._Band, "run", lambda self, function, default=None: default)
    store._commit(_pending(store, [
        chunk_store._Write(("BI", 16, 0, 0), chunk_store.STATUS_DATA, _jpeg("a", 50), 1),
    ]))
    assert store.stats["commits"] == 0
    assert store.stats["data_bytes_written"] == 0
    assert store.stats["batches"] == 1


# ------------------------------------------------------------------ eviction

def test_eviction_counts_rows_and_bytes(store, clock):
    for col in range(4):
        clock.now += 1
        store.put(col, 0, 16, "BI", _jpeg(col, 100))
    assert store.flush()

    freed = store.evict_oldest(150)

    assert freed == 200
    assert store.stats["evictions"] == 1
    assert store.stats["evicted_rows"] == 2
    assert store.stats["evicted_bytes"] == 200
    assert store.get(0, 0, 16, "BI") is None
    assert store.get(3, 0, 16, "BI") is not None


def test_protected_rows_are_not_counted_as_evicted(store, clock):
    for col in range(3):
        clock.now += 1
        store.put(col, 0, 16, "BI", _jpeg(col, 100))
    assert store.flush()

    freed = store.evict_oldest(1000, protect=lambda col, row, zoom, maptype: col == 0)

    assert freed == 200
    assert store.stats["evicted_rows"] == 2
    assert store.stats["evicted_bytes"] == 200
    assert store.get(0, 0, 16, "BI") is not None


def test_nothing_to_evict_is_not_an_eviction(store):
    assert store.evict_oldest(1000) == 0
    store.put(0, 0, 16, "BI", _jpeg("a", 100))
    assert store.flush()
    assert store.evict_oldest(0) == 0
    assert store.stats["evictions"] == 0
    assert store.stats["evicted_bytes"] == 0


@pytest.fixture
def dds_counts(monkeypatch):
    counts = {}

    def bump(name, n=1):
        counts[name] = counts.get(name, 0) + n

    monkeypatch.setattr(ddc, "bump_stat", bump)
    return counts


def test_jpeg_eviction_by_the_budget_is_counted(tmp_path, dds_counts, monkeypatch):
    manager = dbm.DiskBudgetManager(str(tmp_path), 100)

    class FakeStore:
        @staticmethod
        def legacy_pending():
            return False

        @staticmethod
        def evict_oldest(nbytes, protect=None):
            return 700

    monkeypatch.setattr(manager, "_chunk_store", lambda: FakeStore())
    assert manager._evict_oldest_jpegs(1000) == 700
    assert dds_counts == {"jpeg_evictions": 1, "jpeg_evicted_bytes": 700}

    # Files of the old layout, without a store.
    monkeypatch.setattr(manager, "_chunk_store", lambda: None)
    monkeypatch.setattr(manager, "_evict_oldest_jpeg_files", lambda nbytes: 300)
    assert manager._evict_oldest_jpegs(1000) == 300
    assert dds_counts == {"jpeg_evictions": 2, "jpeg_evicted_bytes": 1000}


def test_nothing_freed_is_not_counted(dds_counts, monkeypatch):
    dbm._count_jpeg_eviction(0)
    assert dds_counts == {}

    def broken(name, n=1):
        raise RuntimeError("statistics down")

    monkeypatch.setattr(ddc, "bump_stat", broken)
    dbm._count_jpeg_eviction(10)  # never raises


# ------------------------------------------------------------------ helpers

def _chunk(data, saved_at=None):
    chunk = types.SimpleNamespace(data=data)
    if saved_at is not None:
        chunk.saved_at = saved_at
    return chunk


def test_consumption_is_counted_by_the_image_age():
    now = 500.0
    counts = storage_stats.consumption_counts(
        [
            _chunk(b"x" * 10, saved_at=now - 2),     # lt10s
            _chunk(b"x" * 20, saved_at=now - 9.9),   # lt10s
            _chunk(b"x" * 30, saved_at=now - 45),    # lt120s
            _chunk(b"x" * 40, saved_at=now - 1000),  # ge300s
            _chunk(b"x" * 50),                       # read from the store
            _chunk(b""),                             # no imagery: not counted
            _chunk(None, saved_at=now),
        ],
        now,
    )
    assert counts == {
        "chunk_consumed_age_lt10s": 2,
        "chunk_consumed_bytes_age_lt10s": 30,
        "chunk_consumed_age_lt120s": 1,
        "chunk_consumed_bytes_age_lt120s": 30,
        "chunk_consumed_age_ge300s": 1,
        "chunk_consumed_bytes_age_ge300s": 40,
        "chunk_consumed_from_store": 1,
        "chunk_consumed_bytes_from_store": 50,
    }


def test_consumption_never_raises():
    class Broken:
        @property
        def data(self):
            raise RuntimeError("closed")

    assert storage_stats.consumption_counts([Broken()], 1.0) == {}
    assert storage_stats.consumption_counts(None, 1.0) == {}
    assert storage_stats.age_label(-3) == "lt10s"
    assert storage_stats.age_label(300) == "ge300s"


def test_store_deltas_count_what_grew():
    last = {}
    stats = {"commits": 3, "data_bytes_written": 1000, "flag": True, "name": "x",
             "ratio": 0.5}
    assert storage_stats.chunk_store_deltas(stats, last) == {
        "chunk_store_commits": 3,
        "chunk_store_data_bytes_written": 1000,
    }
    stats.update(commits=5, data_bytes_written=1000)
    assert storage_stats.chunk_store_deltas(stats, last) == {"chunk_store_commits": 2}
    # The store was opened again: its counters started over.
    stats.update(commits=1)
    assert storage_stats.chunk_store_deltas(stats, last) == {"chunk_store_commits": 1}
    assert last == {"commits": 1, "data_bytes_written": 1000}
    assert storage_stats.chunk_store_deltas(None, {}) == {}


# ------------------------------------------------------------------ getortho

@pytest.fixture
def published(monkeypatch):
    counts = {}

    def bump_many(values):
        for name, n in values.items():
            counts[name] = counts.get(name, 0) + n

    monkeypatch.setattr(getortho, "bump_many", bump_many)
    monkeypatch.setattr(getortho, "_chunk_store_published", {})
    return counts


def test_the_store_counters_are_published_as_they_grow(published, monkeypatch):
    fake = types.SimpleNamespace(stats={"hits_db": 4, "hit_db_bytes": 400, "reads": 9})
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: fake)

    getortho._publish_chunk_store_stats()
    assert published == {"chunk_store_hits_db": 4, "chunk_store_hit_db_bytes": 400,
                         "chunk_store_reads": 9}
    fake.stats["hits_db"] = 6
    getortho._publish_chunk_store_stats()
    assert published["chunk_store_hits_db"] == 6
    assert published["chunk_store_reads"] == 9


def test_publishing_never_raises(published, monkeypatch):
    def broken(cache_dir):
        raise RuntimeError("no store")

    monkeypatch.setattr(getortho.chunk_store, "store_for", broken)
    getortho._publish_chunk_store_stats()
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: None)
    getortho._publish_chunk_store_stats()
    assert published == {}


def test_a_saved_texture_counts_the_images_it_used(published):
    now = time.monotonic()
    tile = types.SimpleNamespace(
        _lock=threading.RLock(),
        chunks={16: [_chunk(b"a" * 7, saved_at=now - 1), _chunk(b"b" * 5)]},
    )
    getortho._count_consumed_chunks(tile, 16)
    assert published == {
        "chunk_consumed_age_lt10s": 1,
        "chunk_consumed_bytes_age_lt10s": 7,
        "chunk_consumed_from_store": 1,
        "chunk_consumed_bytes_from_store": 5,
    }
    getortho._count_consumed_chunks(tile, 15)  # no chunks at that zoom
    getortho._count_consumed_chunks(object(), 16)  # never raises
    assert published["chunk_consumed_from_store"] == 1


def test_a_grid_counts_only_its_materialized_chunks(published, monkeypatch, tmp_path):
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    monkeypatch.setattr(getortho.Chunk, "get_cache", lambda self: False)
    grid = getortho.ChunkGrid(col=100, row=200, width=4, height=4, zoom=16,
                              maptype="BI", cache_dir=str(tmp_path), tile_id="t")
    for chunk in grid.ensure_rows(1, 1):
        chunk.data = b"z" * 11
        chunk.saved_at = time.monotonic() - 60
    tile = types.SimpleNamespace(_lock=threading.RLock(), chunks={16: grid})
    getortho._count_consumed_chunks(tile, 16)
    assert published == {"chunk_consumed_age_lt120s": 4,
                         "chunk_consumed_bytes_age_lt120s": 44}


@pytest.fixture
def store_on(monkeypatch):
    previous = chunk_store.enabled()
    chunk_store.close_all()
    chunk_store.configure(True)
    monkeypatch.setattr(getortho, "disk_budget_manager", None)
    yield
    chunk_store.close_all()
    chunk_store.configure(previous)


def test_a_saved_image_is_stamped(tmp_path, store_on):
    chunk = getortho.Chunk(40, 50, "BI", 16, cache_dir=str(tmp_path), skip_cache_check=True)
    assert getattr(chunk, "saved_at", None) is None
    before = time.monotonic()
    chunk.save_cache(_jpeg("x"))
    assert before <= chunk.saved_at <= time.monotonic()
    chunk_store.flush_all()
    again = getortho.Chunk(40, 50, "BI", 16, cache_dir=str(tmp_path))
    # Read from the store: no stamp, counted as such.
    assert again.data == _jpeg("x")
    assert getattr(again, "saved_at", None) is None
