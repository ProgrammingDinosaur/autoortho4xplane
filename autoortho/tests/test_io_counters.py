"""Two counters of the fewer-writes round, item 3.

* WAL frames: what each band's database appends to its WAL and SQLite's
  automatic checkpoint copies back into the database file, read from the
  wal-index header in the "-shm" file after each write transaction
  (``chunk_store.WAL_COUNTERS``; the store makes no checkpoint calls of its
  own). On POSIX a band keeps one descriptor of its "-shm", closed only
  after its connections: closing one would drop SQLite's fcntl locks.
* File levels never read: levels put into a live tile from its cache file
  that no read of X-Plane's touched before the tile closed
  (``getortho._file_level_unread_counter``).
"""

import os
import sqlite3
import struct
from types import SimpleNamespace

import pytest

from autoortho import chunk_store, getortho
from autoortho.chunk_store import ChunkStore, band_for
from autoortho.level_builder import BUILT
from autoortho.tests.test_file_levels_live import world  # noqa: F401 (fixture)

COL0, ROW0 = 34432, 21728

posix_only = pytest.mark.skipif(
    not chunk_store._WAL_KEEP_DESCRIPTOR or not hasattr(os, "pread"),
    reason="the kept descriptor is POSIX only")


@pytest.fixture
def wal_on(monkeypatch):
    monkeypatch.setattr(chunk_store, "WAL_COUNTERS", True)


def _header_of(band):
    """The band's wal-index header, read as the band reads it (never by
    opening and closing the file on POSIX, which would drop its locks)."""
    with band._wal_lock:
        return band._wal_sample_locked()


def _header(frames, backfill=0, salt=b"saltsalt", page=4096, version=3007000, init=1):
    copy = struct.pack(
        "=I4xIBBHII8s8s8s", version, 7, init, 0, 1 if page == 65536 else page,
        frames, 99, b"\x00" * 8, salt, b"\x00" * 8,
    )
    assert len(copy) == 48
    return copy + copy + struct.pack("=I", backfill) + b"\x00" * 40


# ------------------------------------------------------- the wal-index header

def test_the_wal_index_header_is_read(tmp_path):
    shm = tmp_path / "band.sqlite-shm"
    shm.write_bytes(_header(1234, backfill=1000, salt=b"ABCDEFGH"))
    assert chunk_store._read_wal_index(str(shm)) == (b"ABCDEFGH", 1234, 1000, 4096)
    shm.write_bytes(_header(5, page=65536))
    assert chunk_store._read_wal_index(str(shm))[3] == 65536


def test_a_header_that_cannot_be_trusted_gives_nothing(tmp_path):
    shm = tmp_path / "band.sqlite-shm"
    assert chunk_store._read_wal_index(str(shm)) is None  # no file
    shm.write_bytes(_header(10)[:60])
    assert chunk_store._read_wal_index(str(shm)) is None  # short
    shm.write_bytes(_header(10, version=3007001))
    assert chunk_store._read_wal_index(str(shm)) is None
    shm.write_bytes(_header(10, init=0))
    assert chunk_store._read_wal_index(str(shm)) is None
    torn = bytearray(_header(10))
    torn[16] ^= 0xFF  # the first copy changed, the second not yet
    shm.write_bytes(bytes(torn))
    assert chunk_store._read_wal_index(str(shm)) is None


def test_frames_are_counted_within_a_wal_and_across_its_restarts(tmp_path, monkeypatch):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01)
    try:
        band = store._band("x")
        samples = iter([
            (b"one-salt", 10, 0, 4096),    # the baseline
            (b"one-salt", 30, 0, 4096),    # 20 appended
            (b"one-salt", 30, 30, 4096),   # 30 checkpointed
            (b"two-salt", 5, 0, 4096),     # started over: 5 appended
            (b"tri-salt", 7, 2, 4096),     # started over: the 5, then 2 of 7
            None,                          # no header
        ])
        monkeypatch.setattr(band, "_wal_sample_locked", lambda: next(samples))
        band.note_wal(first=True)
        assert "wal_frames_appended" not in store.stats
        band.note_wal()
        assert store.stats["wal_frames_appended"] == 20
        assert store.stats["wal_bytes_appended"] == 20 * 4096
        band.note_wal()
        assert store.stats["wal_frames_checkpointed"] == 30
        assert store.stats["wal_bytes_checkpointed"] == 30 * 4096
        band.note_wal()
        assert store.stats["wal_frames_appended"] == 25
        assert store.stats["wal_frames_checkpointed"] == 30
        band.note_wal()
        assert store.stats["wal_frames_appended"] == 32
        assert store.stats["wal_frames_checkpointed"] == 37
        band.note_wal()
        assert store.stats["wal_index_unread"] == 1
        assert store.stats["wal_frames_appended"] == 32
    finally:
        store.close()


# -------------------------------------------------------------- a real store

def _fill(store, count, size=6000, start=0):
    """``count`` images of one band."""
    for n in range(start, start + count):
        data = b"\xff\xd8\xff" + bytes([n % 251]) * (size - 3)
        assert store.put(COL0 + n % 64, ROW0 + n // 64, 16, "BI", data)
    assert store.flush()


def test_a_store_counts_its_wal_frames(tmp_path, wal_on):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01, batch_rows=64)
    try:
        # About 3,500 pages: SQLite's automatic checkpoint (1000 pages) runs
        # inside the commits, and the WAL starts over.
        _fill(store, 1536)
        stats = store.stats
        assert stats["wal_frames_appended"] > 1000
        assert stats["wal_bytes_appended"] == stats["wal_frames_appended"] * 4096
        assert stats["wal_frames_checkpointed"] > 0
        assert stats["wal_bytes_checkpointed"] == stats["wal_frames_checkpointed"] * 4096
        # Each page written once to the WAL: no more frames than pages
        # written, and the data alone takes more than a page per image.
        assert stats["wal_bytes_appended"] >= stats["data_bytes_written"]
        assert stats.get("wal_index_unread", 0) == 0
    finally:
        store.close()


def test_the_header_agrees_with_sqlite(tmp_path, wal_on):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01, batch_rows=64)
    try:
        _fill(store, 200)
        band = store._band(band_for(COL0, ROW0, 16))
        _salt, frames, _backfill, page = _header_of(band)
        assert page == 4096
        conn = sqlite3.connect(band.path)
        try:
            busy, log_frames, checkpointed = conn.execute(
                "PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        finally:
            conn.close()
        assert busy == 0
        assert log_frames == frames
        sample = _header_of(band)
        assert sample is not None and sample[2] == checkpointed
        before = store.stats.get("wal_frames_checkpointed", 0)
        seen = band._wal_last[2]
        assert checkpointed > seen
        # The checkpoint by hand is counted at the store's next write.
        _fill(store, 4, start=200)
        assert store.stats.get("wal_frames_checkpointed", 0) - before >= checkpointed - seen
    finally:
        store.close()


def test_the_switch_turns_the_wal_counters_off(tmp_path, monkeypatch):
    monkeypatch.setattr(chunk_store, "WAL_COUNTERS", False)
    store = ChunkStore(str(tmp_path), batch_seconds=0.01)
    try:
        _fill(store, 20)
        assert not any(name.startswith("wal_") for name in store.stats)
    finally:
        store.close()


def test_the_counters_reach_stats_as_chunk_store_names():
    from autoortho import storage_stats

    last = {}
    deltas = storage_stats.chunk_store_deltas(
        {"wal_frames_checkpointed": 5, "wal_bytes_checkpointed": 5 * 4096}, last)
    assert deltas == {
        "chunk_store_wal_frames_checkpointed": 5,
        "chunk_store_wal_bytes_checkpointed": 5 * 4096,
    }


def test_wal_counters_are_on_by_default_on_windows_only():
    on = chunk_store._wal_counters_on
    assert on({}, windows=True) is True
    assert on({}, windows=False) is False
    assert on({"AO_CHUNK_STORE_WAL_COUNTERS": "1"}, windows=False) is True
    assert on({"AO_CHUNK_STORE_WAL_COUNTERS": "0"}, windows=True) is False
    assert on({"AO_CHUNK_STORE_WAL_COUNTERS": " "}, windows=False) is False
    assert chunk_store._WAL_KEEP_DESCRIPTOR is (os.name != "nt")


@posix_only
def test_on_posix_a_band_keeps_one_descriptor_until_its_connections_close(
        tmp_path, wal_on, monkeypatch):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01, batch_rows=64)
    band = store._band(band_for(COL0, ROW0, 16))
    opened, closed = [], []
    real_open, real_close = os.open, os.close

    def spy_open(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        if str(path).endswith("-shm"):
            opened.append(fd)
        return fd

    def spy_close(fd):
        if fd in opened:
            # Never while a connection of the band is open.
            closed.append((fd, len(band._idle), band._in_use))
        return real_close(fd)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "close", spy_close)
    try:
        _fill(store, 300)
        assert len(opened) == 1
        assert closed == []
        assert band._wal_fd == opened[0]
        assert store.stats["wal_frames_appended"] > 0
    finally:
        store.close()
    assert closed == [(opened[0], 0, 0)]
    assert band._wal_fd is None


@posix_only
def test_on_posix_a_new_shm_file_gets_its_own_descriptor(tmp_path, wal_on):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01, batch_rows=64)
    band = store._band(band_for(COL0, ROW0, 16))
    try:
        _fill(store, 50)
        old = band._wal_fd
        assert old is not None
        # As if the "-shm" were another file now (SQLite makes a new one once
        # every connection closed the old one).
        band._wal_fd_file = (-1, -1)
        _fill(store, 10, start=50)
        assert band._wal_fd not in (None, old)
        # The old one stays open until the band's connections close.
        assert band._wal_stale_fds == [old]
        os.fstat(old)
    finally:
        store.close()
    assert band._wal_fd is None and band._wal_stale_fds == []


@pytest.mark.skipif(os.name != "nt", reason="Windows reads the header without a kept handle")
def test_on_windows_no_handle_is_kept(tmp_path, wal_on):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01)
    try:
        _fill(store, 20)
        band = store._band(band_for(COL0, ROW0, 16))
        assert store.stats["wal_frames_appended"] > 0
        assert band._wal_fd is None and band._wal_stale_fds == []
    finally:
        store.close()


def test_a_recreated_band_starts_a_new_baseline(tmp_path, wal_on):
    store = ChunkStore(str(tmp_path), batch_seconds=0.01, batch_rows=64)
    try:
        _fill(store, 50)
        band = store._band(band_for(COL0, ROW0, 16))
        assert band._wal_last is not None
        # Set aside as a damaged band is, once no connection uses it.
        band.close()
        band._set_aside()
        assert band.recreated == 1
        assert band._wal_last is None
        assert band._wal_fd is None and band._wal_stale_fds == []
        before = store.stats["wal_frames_appended"]
        _fill(store, 50, start=50)
        assert band._wal_last is not None
        assert store.stats["wal_frames_appended"] > before
    finally:
        store.close()


# ----------------------------------------------------- file levels never read

def _dds(lengths):
    position, levels = 128, []
    for idx, length in enumerate(lengths):
        levels.append(SimpleNamespace(idx=idx, startpos=position, length=length,
                                      endpos=position + length))
        position += length
    return SimpleNamespace(mipmap_list=levels, total_size=position)


def test_a_read_marks_the_levels_it_touches():
    dds = _dds([1000, 500, 250, 125, 64, 32])
    tile = SimpleNamespace(dds=dds, _levels_read=set())
    note = getortho.Tile._note_levels_read
    note(tile, 128 + 1000 + 10, 20)            # inside level 1
    assert tile._levels_read == {1}
    note(tile, 128 + 1000 + 500 + 250 - 1, 2)  # the last byte of 2, the first of 3
    assert tile._levels_read == {1, 2, 3}
    note(tile, dds.mipmap_list[4].startpos, 10 ** 6)  # to the end
    assert tile._levels_read == {1, 2, 3, 4, 5}
    note(tile, 0, 128)                          # the header alone
    assert tile._levels_read == {1, 2, 3, 4, 5}
    note(SimpleNamespace(dds=None, _levels_read=set()), 0, 10)  # never raises


def test_levels_put_in_from_the_file_and_never_read_are_counted(monkeypatch):
    counted = {}
    monkeypatch.setattr(getortho, "bump_many", counted.update)
    dds = _dds([1000, 500, 250, 125, 64, 32])
    tile = SimpleNamespace(dds=dds, _file_levels=frozenset({2, 3, 4}), _levels_read={0, 2},
                           _file_levels_why={2: "read", 3: "read", 4: "start"})
    getortho.Tile._count_unread_file_levels(tile)
    assert counted == {
        "live_file_levels_read": 1,
        "live_file_level_unread_tiles": 1,
        "live_file_levels_unread": 2,
        "live_file_level_unread_bytes": 125 + 64,
        "live_file_level_unread_bytes_l3": 125,
        "live_file_level_unread_bytes_l4": 64,
        "live_file_level_unread_bytes_read": 125,
        "live_file_level_unread_bytes_start": 64,
    }
    counted.clear()
    tile._levels_read = {2, 3, 4}
    getortho.Tile._count_unread_file_levels(tile)
    assert counted == {"live_file_levels_read": 3}


def test_a_live_tile_counts_the_file_levels_it_never_served(world, monkeypatch):
    monkeypatch.setattr(getortho, "_file_level_unread_counter", True)
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    world.missing.update({14, 13, 12})
    tile = world.tile("b")
    tile.refs = 1
    mm = tile.dds.mipmap_list[2]
    assert tile.read_dds_bytes(mm.startpos + 8192, 16384)
    # The read of level 2 put the coarser levels the file holds in too.
    installed = set(tile._file_levels)
    assert 2 in installed and len(installed) > 1
    unread = sorted(installed - {2})
    sizes = {i: tile.dds.mipmap_list[i].length for i in unread}
    tile.refs = 0
    tile.close()
    assert world.counted["live_file_levels_read"] == 1
    assert world.counted["live_file_levels_unread"] == len(unread)
    assert world.counted["live_file_level_unread_bytes"] == sum(sizes.values())
    assert world.counted[f"live_file_level_unread_bytes_l{unread[0]}"] == sizes[unread[0]]
    assert world.counted["live_file_level_unread_tiles"] == 1
    assert world.counted["live_file_level_unread_bytes_read"] == sum(sizes.values())
    # Counted once: a second close finds no file levels.
    tile.close()
    assert world.counted["live_file_level_unread_tiles"] == 1


def test_with_the_switch_off_nothing_is_counted(world, monkeypatch):
    monkeypatch.setattr(getortho, "_file_level_unread_counter", False)
    assert world.tile("a").build_level_in_background(2, thread_cap=2) == BUILT
    world.missing.update({14, 13, 12})
    tile = world.tile("b")
    mm = tile.dds.mipmap_list[2]
    assert tile.read_dds_bytes(mm.startpos, 4096)
    tile.refs = 0
    tile.close()
    assert not any(name.startswith("live_file_level_unread") for name in world.counted)
    assert "live_file_levels_read" not in world.counted


@pytest.mark.parametrize("value, on", [(None, True), ("0", False), ("1", True)])
def test_the_unread_counter_switch(monkeypatch, value, on):
    if value is None:
        monkeypatch.delenv("AO_FILE_LEVEL_UNREAD_COUNTER", raising=False)
    else:
        monkeypatch.setenv("AO_FILE_LEVEL_UNREAD_COUNTER", value)
    assert getortho._env_on("AO_FILE_LEVEL_UNREAD_COUNTER") is on
