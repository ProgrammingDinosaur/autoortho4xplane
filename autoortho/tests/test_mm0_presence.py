"""Level-0 images at hand at a texture's first read of mipmap 0, and the read
time of a level-0 open (OrthoStreamXP gap plan, IN-5).

They size the next step: building mipmap 0 whole on its first read pays
when its images are mostly there already (``mm0_first_read_present_b10``),
building it ahead when they are not. The presence check is an index lookup:
no image is read.
"""

import pytest

from autoortho import getortho

CHUNK = 65536


@pytest.fixture
def tile(tmp_path, monkeypatch):
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    t = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    yield t
    t.close()


@pytest.fixture
def bumps(monkeypatch):
    counted = {}

    def bump(key, n=1):
        counted[key] = counted.get(key, 0) + n

    monkeypatch.setattr(getortho, "bump", bump)
    monkeypatch.setattr(getortho, "bump_many", lambda counters: None)
    return counted


class _Store:
    """The chunk store's index: ``present`` holds the stored (col, row);
    ``asked`` what its index was asked; ``legacy``: old-layout files left."""

    def __init__(self):
        self.present = set()
        self.asked = []
        self.legacy = False
        self.read = False

    def contains_many(self, maptype, zoom, keys):
        keys = list(keys)
        self.asked.extend(keys)
        return {key for key in keys if key in self.present}

    def legacy_pending(self):
        return self.legacy

    def get_many(self, *args, **kwargs):  # a data read: must not happen
        self.read = True
        return {}


@pytest.fixture
def store(monkeypatch):
    fake = _Store()
    monkeypatch.setattr(getortho.chunk_store, "enabled", lambda: True)
    monkeypatch.setattr(getortho.chunk_store, "store_for", lambda cache_dir: fake)
    return fake


def _note(tile, store):
    """The presence check, which must read no image data."""
    store.read = False
    tile._note_mm0_presence()
    assert not store.read


def _keys(tile, indices):
    col, row, width, _height, _zoom, _diff = tile._get_quick_zoom()
    return {(col + i % width, row + i // width) for i in indices}


def _held(tile, indices):
    """Images ``indices`` (row-major) downloaded and held by the tile."""
    grid = tile._get_chunk_grid()
    for index in indices:
        chunk = grid.get(index)
        chunk.data = b"jpeg"
        chunk.ready.set()


def _presence(counted):
    return {k: v for k, v in counted.items() if k.startswith("mm0_first_read_")}


def test_every_image_held_is_b10_and_the_store_is_not_asked(tile, bumps, store):
    _held(tile, range(tile.chunks_per_row * tile.chunks_per_col))
    _note(tile, store)
    assert _presence(bumps) == {"mm0_first_read_present_b10": 1}
    assert store.asked == []


def test_half_held_and_nothing_stored_is_b5(tile, bumps, store):
    total = tile.chunks_per_row * tile.chunks_per_col
    _held(tile, range(total // 2))
    _note(tile, store)
    assert _presence(bumps) == {"mm0_first_read_present_b5": 1}
    # Only the images not held were looked up.
    assert set(store.asked) == _keys(tile, range(total // 2, total))
    assert len(store.asked) == total - total // 2


def test_images_in_the_store_count_as_present(tile, bumps, store):
    total = tile.chunks_per_row * tile.chunks_per_col
    _held(tile, range(total // 2))
    store.present = _keys(tile, range(total // 2, total))
    _note(tile, store)
    assert _presence(bumps) == {"mm0_first_read_present_b10": 1}


def test_one_image_missing_is_not_b10(tile, bumps, store):
    total = tile.chunks_per_row * tile.chunks_per_col
    store.present = _keys(tile, range(1, total))
    _note(tile, store)
    assert _presence(bumps) == {"mm0_first_read_present_b9": 1}


def test_old_layout_files_are_checked_by_name(tile, bumps, store, monkeypatch):
    """While a folder's old files are moved into the store, they count too
    (``chunk_store.chunk_paths_present``, which looks for them by name)."""
    store.legacy = True
    total = tile.chunks_per_row * tile.chunks_per_col
    asked = []

    def chunk_paths_present(paths):
        paths = list(paths)
        asked.extend(paths)
        return set(paths[: len(paths) // 2])

    monkeypatch.setattr(getortho.chunk_store, "chunk_paths_present", chunk_paths_present)
    _note(tile, store)
    assert len(asked) == total
    assert all(p.endswith("_BI.jpg") for p in asked)
    assert _presence(bumps) == {"mm0_first_read_present_b5": 1}


def test_counted_once_per_tile(tile, bumps, store):
    _note(tile, store)
    _note(tile, store)
    assert sum(_presence(bumps).values()) == 1
    assert _presence(bumps) == {"mm0_first_read_present_b0": 1}


def test_mipmap_zero_already_built(tile, bumps, store):
    mm0 = tile.dds.mipmap_list[0]
    tile.dds.replace_mipmap_dense(0, b"\x01" * mm0.length)
    _note(tile, store)
    assert _presence(bumps) == {"mm0_first_read_built": 1}
    assert store.asked == []


def test_with_the_real_chunk_store(tile, bumps, monkeypatch):
    if not getortho.chunk_store.enabled():
        monkeypatch.setattr(getortho.chunk_store, "_enabled", True)
    col, row, width, height, zoom, _diff = tile._get_quick_zoom()
    total = width * height
    for index in range(0, total, 2):  # every other image stored
        path = getortho.os.path.join(
            tile.cache_dir, f"{col + index % width}_{row + index // width}_{zoom}_BI.jpg"
        )
        assert getortho.chunk_store.write_chunk_path(path, b"\xff\xd8\xff" + b"x" * 64)
    getortho.chunk_store.flush_all(10)
    tile._note_mm0_presence()
    assert _presence(bumps) == {"mm0_first_read_present_b5": 1}


def test_without_the_chunk_store_presence_is_unknown(tile, bumps, monkeypatch):
    monkeypatch.setattr(getortho.chunk_store, "enabled", lambda: False)
    checked = []
    monkeypatch.setattr(getortho.os.path, "isfile", lambda p: checked.append(p) or False)
    tile._note_mm0_presence()
    assert _presence(bumps) == {"mm0_first_read_present_unknown": 1}
    assert checked == []  # no file check per image


def _reads(tile, monkeypatch, built=None):
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    monkeypatch.setattr(tile, "_note_late", lambda *a, **k: None)
    monkeypatch.setattr(tile, "_note_near_miss", lambda *a, **k: None)
    monkeypatch.setattr(tile, "_read_with_mm0_sealing", lambda o, n: bytes(n))

    def get_bytes(*_args, **_kwargs):
        if built is not None:
            built()
        return True

    monkeypatch.setattr(tile, "get_bytes", get_bytes)
    monkeypatch.setattr(tile, "get_mipmap", lambda *a, **k: True)


def test_presence_is_taken_before_the_read_builds(tile, bumps, store, monkeypatch):
    """At the first read that wants mipmap 0, before its build fetches."""
    total = tile.chunks_per_row * tile.chunks_per_col
    _reads(tile, monkeypatch, built=lambda: _held(tile, range(total)))
    tile._read_dds_bytes_budgeted(0, CHUNK, getortho.TimeBudget(5))  # header chunk
    assert _presence(bumps) == {}
    tile._read_dds_bytes_budgeted(CHUNK, CHUNK, getortho.TimeBudget(5))  # wants 0
    assert _presence(bumps) == {"mm0_first_read_present_b0": 1}
    tile._read_dds_bytes_budgeted(2 * CHUNK, CHUNK, getortho.TimeBudget(5))
    assert sum(_presence(bumps).values()) == 1


def test_a_failing_lookup_never_breaks_the_read(tile, bumps, monkeypatch):
    monkeypatch.setattr(getortho.chunk_store, "enabled", lambda: True)

    def broken(cache_dir):
        raise RuntimeError("boom")

    monkeypatch.setattr(getortho.chunk_store, "store_for", broken)
    _reads(tile, monkeypatch)
    tile._read_dds_bytes_budgeted(0, CHUNK, getortho.TimeBudget(5))
    data = tile._read_dds_bytes_budgeted(CHUNK, CHUNK, getortho.TimeBudget(5))
    assert len(data) == CHUNK


# ------------------------------------------------------- level-0 open time


def _open_reads(tile, seconds_each, stop_short=False):
    """A level-0 open: the read that wants mipmap 0, then on to its end,
    each read taking ``seconds_each``."""
    mm0 = tile.dds.mipmap_list[0]
    offset = CHUNK
    end = mm0.endpos if not stop_short else mm0.endpos - CHUNK
    first = True
    while offset < end:
        length = min(CHUNK, mm0.endpos - offset) if not stop_short else CHUNK
        tile._note_mm0_open_time(
            int(seconds_each * 1e6), 0 if first else None, False, 0,
            offset, offset + length,
        )
        first = False
        offset += length
    return mm0


def _open_time(counted):
    return {k: v for k, v in counted.items() if k.startswith("mm0_open_read_")}


def test_the_open_time_is_the_sum_of_its_level_zero_reads(tile, bumps):
    mm0 = tile.dds.mipmap_list[0]
    reads = (mm0.endpos - CHUNK + CHUNK - 1) // CHUNK
    _open_reads(tile, 0.002)  # 2 ms each
    total_ms = _open_time(bumps)["mm0_open_read_ms_total"]
    assert abs(total_ms - 2 * reads) <= 1
    assert bumps["mm0_open_read_opens"] == 1
    bucket = sum(1 for bound in getortho.MM0_OPEN_READ_BUCKETS_S if total_ms / 1000 >= bound)
    assert bumps[f"mm0_open_read_ms_b{bucket}"] == 1


@pytest.mark.parametrize(
    "seconds, bucket",
    [(0.05, 0), (0.1, 1), (0.5, 2), (2.0, 3), (5.0, 4), (12.0, 5)],
)
def test_buckets(tile, bumps, seconds, bucket):
    mm0 = tile.dds.mipmap_list[0]
    # One read that wants mipmap 0 and covers all of it.
    tile._note_mm0_open_time(int(seconds * 1e6), 0, False, 0, mm0.startpos, mm0.endpos)
    assert bumps == {
        f"mm0_open_read_ms_b{bucket}": 1,
        "mm0_open_read_opens": 1,
        "mm0_open_read_ms_total": int(seconds * 1000),
    }


def test_reads_outside_level_zero_do_not_count(tile, bumps):
    mm0 = tile.dds.mipmap_list[0]
    tile._note_mm0_open_time(1000, 0, False, 0, CHUNK, 2 * CHUNK)
    # Windows' read of the file's last pages: another level.
    mm4 = tile.dds.mipmap_list[4]
    tile._note_mm0_open_time(9_000_000, None, False, 4, mm4.startpos, mm4.endpos)
    # A header chunk.
    tile._note_mm0_open_time(9_000_000, None, True, 1, 0, CHUNK)
    tile._note_mm0_open_time(1000, None, False, 0, mm0.endpos - CHUNK, mm0.endpos)
    assert bumps["mm0_open_read_ms_b0"] == 1
    assert bumps["mm0_open_read_ms_total"] == 2


def test_an_open_that_stops_early_is_unfinished(tile, bumps):
    _open_reads(tile, 0.001, stop_short=True)
    assert _open_time(bumps) == {}
    _open_reads(tile, 0.001)  # the next open reads it all
    assert bumps["mm0_open_read_unfinished"] == 1
    assert bumps["mm0_open_read_opens"] == 1


def test_open_time_through_the_reads(tile, bumps, store, monkeypatch):
    _reads(tile, monkeypatch)
    tile._read_dds_bytes_budgeted(0, CHUNK, getortho.TimeBudget(5))
    mm0 = tile.dds.mipmap_list[0]
    offset = CHUNK
    while offset < mm0.endpos:
        length = min(CHUNK, mm0.endpos - offset)
        tile._read_dds_bytes_budgeted(offset, length, getortho.TimeBudget(5))
        offset += length
    assert bumps["mm0_open_read_opens"] == 1
    assert sum(v for k, v in bumps.items() if k.startswith("mm0_open_read_ms_b")) == 1
