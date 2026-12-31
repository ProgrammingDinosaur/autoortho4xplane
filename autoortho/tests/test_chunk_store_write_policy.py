"""The chunk store's write policy: images held, consumed or dropped
(orthostreamxp-gap-plan.md, B1)."""

import threading

import pytest

from autoortho import chunk_store
from autoortho.chunk_store import HOLD_DROP, HOLD_PERSIST, ChunkStore

DELAY = 180.0


def _jpeg(tag, size=100) -> bytes:
    """``size`` bytes that start like a JPEG."""
    body = str(tag).encode()
    return b"\xff\xd8\xff" + (body * (size // max(1, len(body)) + 1))[: size - 3]


class _World:
    def __init__(self, tmp_path, **policy):
        self.now = [1_000_000.0]
        self.released = []
        self.counted = []
        self.store = ChunkStore(
            str(tmp_path), batch_seconds=0.01, clock=lambda: self.now[0]
        )
        options = dict(
            delay_s=DELAY,
            max_pending_bytes=1_000_000,
            on_released=self.released.append,
            counter=lambda name, n: self.counted.append((name, n)),
        )
        options.update(policy)
        self.store.set_write_policy(**options)

    def advance(self, seconds):
        self.now[0] += seconds

    def stored(self, zoom=16, maptype="BI"):
        """Keys of the rows in the database (not the pending map)."""
        return {
            (col, row)
            for col, row, z, name, *_ in self.store.iter_chunks()
            if z == zoom and name == maptype
        }

    def end_windows(self):
        self.store.release_due()
        assert self.store.flush()


@pytest.fixture
def world(tmp_path):
    w = _World(tmp_path)
    yield w
    w.store.close()


def test_a_held_image_consumed_in_its_window_is_never_written(world):
    data = _jpeg("a")
    assert world.store.put(1, 1, 16, "BI", data, hold=HOLD_PERSIST, owner="t")
    # Readable while held.
    assert world.store.get(1, 1, 16, "BI") == data
    assert world.store.get_many("BI", 16, [(1, 1)]) == {(1, 1): data}
    assert world.stored() == set()
    assert world.store.delayed_bytes == len(data)

    assert world.store.consume("BI", 16, [(1, 1)]) == 1
    assert world.store.get(1, 1, 16, "BI") is None
    assert world.store.pending_bytes == 0
    assert world.store.delayed_bytes == 0
    world.advance(DELAY + 1)
    world.end_windows()
    assert world.stored() == set()
    assert world.store.stats["writes_forgotten"] == 1
    assert world.store.stats["bytes_forgotten"] == len(data)
    assert world.released == [len(data)]


def test_an_unconsumed_image_is_written_when_its_window_ends(world):
    data = _jpeg("b")
    world.store.put(2, 1, 16, "BI", data, hold=HOLD_PERSIST, owner="t")
    world.advance(DELAY - 1)
    world.end_windows()
    assert world.stored() == set()
    world.advance(2)
    world.end_windows()
    assert world.stored() == {(2, 1)}
    assert world.store.get(2, 1, 16, "BI") == data
    assert world.store.stats["writes_persisted_after_window"] == 1
    assert world.store.stats["bytes_persisted_after_window"] == len(data)
    assert world.released == []


def test_a_droppable_image_is_dropped_unless_the_predicate_keeps_it(tmp_path):
    verdicts = {"keep": True, "drop": False}
    asked = []

    def predicate(owner):
        asked.append(owner)
        if owner == "boom":
            raise RuntimeError("predicate failed")
        return verdicts[owner]

    w = _World(tmp_path, keep_predicate=predicate)
    try:
        w.store.put(1, 0, 16, "BI", _jpeg(1), hold=HOLD_DROP, owner="drop")
        w.store.put(2, 0, 16, "BI", _jpeg(2), hold=HOLD_DROP, owner="drop")
        w.store.put(3, 0, 16, "BI", _jpeg(3), hold=HOLD_DROP, owner="keep")
        w.store.put(4, 0, 16, "BI", _jpeg(4), hold=HOLD_DROP, owner="boom")
        w.advance(DELAY + 1)
        w.end_windows()
        # Dropped; kept by the predicate; kept when the predicate fails.
        assert w.stored(16) == {(3, 0), (4, 0)}
        assert w.store.get(1, 0, 16, "BI") is None
        # One question per owner and window end.
        assert sorted(asked) == ["boom", "drop", "keep"]
        assert w.store.stats["writes_dropped_unconsumed"] == 2
        assert w.store.stats["bytes_dropped_unconsumed"] == 200
        assert w.released == [200]
        assert w.store.pending_bytes == 0
    finally:
        w.store.close()


def test_without_a_predicate_droppable_images_are_dropped(world):
    world.store.put(1, 0, 16, "BI", _jpeg(1), hold=HOLD_DROP, owner="x")
    world.advance(DELAY + 1)
    world.end_windows()
    assert world.stored() == set()


def test_pressure_writes_the_oldest_held_images_early(tmp_path):
    w = _World(tmp_path, max_pending_bytes=350)
    try:
        for col in range(3):
            w.advance(1)
            assert w.store.put(col, 0, 16, "BI", _jpeg(col), hold=HOLD_DROP, owner="x")
        assert w.store.stats.get("pressure_commits", 0) == 0
        # Past the cap: the oldest goes to the disk, not dropped.
        assert w.store.put(3, 0, 16, "BI", _jpeg(3), hold=HOLD_DROP, owner="x")
        assert w.store.stats["pressure_commits"] == 1
        assert w.store.stats["bytes_pressure_committed"] == 100
        assert w.store.flush()
        assert w.stored() == {(0, 0)}
        assert w.store.delayed_bytes == 300
        # The rest still end their window as usual.
        w.advance(DELAY + 10)
        w.end_windows()
        assert w.stored() == {(0, 0)}
    finally:
        w.store.close()


def test_writes_are_refused_only_past_twice_the_cap(tmp_path):
    w = _World(tmp_path, max_pending_bytes=350)
    gate = w.store._commit_lock
    gate.acquire()  # the writer cannot land anything meanwhile
    try:
        accepted = 0
        for col in range(10):
            if w.store.put(col, 0, 16, "BI", _jpeg(col), hold=HOLD_PERSIST, owner="x"):
                accepted += 1
        assert accepted == 7  # 700 bytes held or queued: up to twice 350
        assert w.store.stats["writes_dropped"] == 3
    finally:
        gate.release()
        w.store.close()


def test_kept_images_and_no_imagery_marks_are_written_at_once(world):
    world.store.put(1, 0, 16, "BI", _jpeg(1), keep=True, hold=HOLD_DROP, owner="x")
    world.store.mark_no_imagery(2, 0, 16, "BI")
    assert world.store.flush()
    assert world.stored() == {(1, 0), (2, 0)}
    assert world.store.stats.get("writes_delayed", 0) == 0
    # A write with a commit callback is never held either.
    landed = []
    world.store.put(3, 0, 16, "BI", _jpeg(3), on_commit=lambda: landed.append(1),
                    hold=HOLD_PERSIST)
    assert world.store.flush()
    assert (3, 0) in world.stored()


def test_without_a_policy_held_puts_are_written_at_once(tmp_path):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01)
    try:
        store.put(1, 0, 16, "BI", _jpeg(1), hold=HOLD_DROP, owner="x")
        assert store.flush()
        assert {col for col, *_ in store.iter_chunks()} == {1}
        assert store.delayed_bytes == 0
    finally:
        store.close()


def test_consume_deletes_stored_rows_on_the_writer_thread_never_kept_ones(world):
    threads = []
    original = world.store._apply_consume

    def recording(groups):
        threads.append(threading.current_thread().name)
        return original(groups)

    world.store._apply_consume = recording
    sizes = {}
    for col in range(4):
        data = _jpeg(col, size=100 + col)
        sizes[col] = len(data)
        world.store.put(col, 0, 16, "BI", data, keep=(col == 0))
    world.store.mark_no_imagery(4, 0, 16, "BI")
    world.store.put(1, 0, 15, "BI", _jpeg("other zoom"))
    assert world.store.flush()

    world.store.consume("BI", 16, [(c, 0) for c in range(6)])
    assert world.store.flush()
    # Kept rows and "no imagery" rows stay; other zooms are not touched.
    assert world.stored(16) == {(0, 0), (4, 0)}
    assert world.stored(15) == {(1, 0)}
    assert threads == ["ChunkStoreWriter"]
    deleted = sizes[1] + sizes[2] + sizes[3]
    assert world.store.stats["rows_deleted_on_consume"] == 3
    assert world.store.stats["bytes_deleted_on_consume"] == deleted
    assert world.released == [deleted]
    assert ("rows_deleted_on_consume", 3) in world.counted


def test_consume_creates_no_band_file(world):
    import os

    world.store.consume("BI", 16, [(31490, 17460)])
    assert world.store.flush()
    assert not [f for f in os.listdir(world.store.directory) if f.endswith(".sqlite")]


def test_a_queued_image_consumed_before_its_commit_is_released_once(world):
    data = _jpeg("q")
    world.store.put(5, 5, 16, "BI", data, hold=HOLD_PERSIST, owner="t")
    gate = world.store._commit_lock
    gate.acquire()
    try:
        world.advance(DELAY + 1)
        world.store.release_due()  # (or the writer's own turn did it)
        assert world.store.delayed_bytes == 0  # queued for the writer
        assert world.store.consume("BI", 16, [(5, 5)]) == 1
        assert world.released == []  # its commit has not decided yet
    finally:
        gate.release()
    assert world.store.flush()
    assert world.stored() == set()
    assert world.released == [len(data)]


def test_a_delete_does_not_bring_back_a_queued_write(tmp_path):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01)
    try:
        store.put(7, 7, 16, "BI", _jpeg("old"))
        assert store.flush()
        gate = store._commit_lock
        gate.acquire()  # the writer holds the next write without landing it
        try:
            store.put(7, 7, 16, "BI", _jpeg("new"))
            assert store.delete_many("BI", 16, [(7, 7)]) == 1
        finally:
            gate.release()
        assert store.flush()
        assert store.get(7, 7, 16, "BI") is None
        assert list(store.iter_chunks()) == []
    finally:
        store.close()


def test_a_replaced_write_keeps_its_keep_mark(tmp_path):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01)
    try:
        gate = store._commit_lock
        gate.acquire()
        try:
            store.put(8, 8, 16, "BI", _jpeg("kept"), keep=True)
            store.put(8, 8, 16, "BI", _jpeg("again"))
        finally:
            gate.release()
        assert store.flush()
        rows = list(store.iter_chunks())
        assert len(rows) == 1 and rows[0][4] & chunk_store.FLAG_KEEP
        assert store.get(8, 8, 16, "BI") == _jpeg("again")
    finally:
        store.close()


def test_a_replaced_held_write_releases_its_bytes(world):
    world.store.put(1, 1, 16, "BI", _jpeg("first", 120), hold=HOLD_PERSIST, owner="t")
    world.store.put(1, 1, 16, "BI", _jpeg("second", 100), hold=HOLD_PERSIST, owner="t")
    assert world.released == [120]
    assert world.store.pending_bytes == 100
    assert world.store.delayed_bytes == 100
    world.advance(DELAY + 1)
    world.end_windows()
    assert world.store.get(1, 1, 16, "BI") == _jpeg("second", 100)
    assert world.store.stats["writes_persisted_after_window"] == 1


def test_flush_leaves_held_images_unless_asked(world):
    world.store.put(1, 0, 16, "BI", _jpeg(1), hold=HOLD_PERSIST, owner="t")
    world.store.put(2, 0, 16, "BI", _jpeg(2), hold=HOLD_DROP, owner="t")
    assert world.store.flush()
    assert world.stored() == set()
    assert world.store.flush(delayed=True)
    assert world.stored() == {(1, 0)}
    assert world.store.delayed_bytes == 0


def test_close_writes_held_images_that_persist(tmp_path):
    w = _World(tmp_path)
    w.store.put(1, 0, 16, "BI", _jpeg(1), hold=HOLD_PERSIST, owner="t")
    w.store.put(2, 0, 16, "BI", _jpeg(2), hold=HOLD_DROP, owner="t")
    w.store.consume("BI", 16, [(9, 9)])
    w.store.close()
    reopened = ChunkStore(str(tmp_path))
    try:
        assert set(reopened.get_many("BI", 16, [(1, 0), (2, 0)])) == {(1, 0)}
    finally:
        reopened.close()


def test_the_counters_reach_the_counter(world):
    world.store.put(1, 0, 16, "BI", _jpeg(1), hold=HOLD_PERSIST, owner="t")
    world.store.put(2, 0, 16, "BI", _jpeg(2), hold=HOLD_DROP, owner="t")
    world.store.put(3, 0, 16, "BI", _jpeg(3), hold=HOLD_PERSIST, owner="t")
    world.store.consume("BI", 16, [(3, 0)])
    world.advance(DELAY + 1)
    world.end_windows()
    totals = {}
    for name, n in world.counted:
        totals[name] = totals.get(name, 0) + n
    assert totals["writes_delayed"] == 3
    assert totals["writes_forgotten"] == 1
    assert totals["bytes_forgotten"] == 100
    assert totals["writes_persisted_after_window"] == 1
    assert totals["writes_dropped_unconsumed"] == 1
    assert totals["bytes_dropped_unconsumed"] == 100
    assert totals["consumes"] == 1
    for name, n in totals.items():
        assert world.store.stats[name] == n


def test_the_module_policy_reaches_open_and_new_stores(tmp_path):
    first = chunk_store.open_store(str(tmp_path / "a"))
    try:
        chunk_store.configure_write_policy(delay_s=DELAY, max_pending_bytes=10_000)
        assert chunk_store.write_policy_delay() == DELAY
        second = chunk_store.open_store(str(tmp_path / "b"))
        assert set(chunk_store.open_stores()) >= {first, second}
        for store in (first, second):
            store.put(1, 0, 16, "BI", _jpeg(1), hold=HOLD_PERSIST, owner="t")
            assert store.delayed_bytes == 100
            assert store.flush()
            assert list(store.iter_chunks()) == []
        # flush_all ends the windows.
        chunk_store.flush_all()
        for store in (first, second):
            assert {col for col, *_ in store.iter_chunks()} == {1}
    finally:
        chunk_store._write_policy.clear()
        chunk_store.close_all()
