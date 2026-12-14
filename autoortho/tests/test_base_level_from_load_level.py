"""No ZL12 image: the base level is the load level (OrthoStreamXP gap plan,
item 7).

A texture's coarsest levels used to come from one image covering it (ZL12
for a ZL16 texture, ZL14 for a ZL18 airport one), downloaded for the header
chunk and never read on its own. They are now halved from the load level,
whose four images the load-ahead fetches anyway: level 4 of an 8192 px
texture, level 3 of a 4096 px one. ``AO_ZL12_BASE=1`` restores the old base.
"""

import struct
import time
import types

import pytest

from autoortho import (
    download_ledger,
    getortho,
    low_zoom_base,
    read_pattern,
    streaming_options,
)
from autoortho.aoimage import AoImage

CFG = streaming_options.CFG
READ = 65536
SWITCH = low_zoom_base.ZL12_BASE_ENV


@pytest.fixture(autouse=True)
def default_base(monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)


@pytest.fixture
def quiet(monkeypatch):
    """No DDS cache, no camera, no disk cache of images, no flight start."""
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    monkeypatch.setattr(getortho, "_initial_load", lambda: False)


def _bumps(monkeypatch):
    bumps = []
    real = getortho.bump
    monkeypatch.setattr(
        getortho, "bump", lambda key, n=1: (bumps.append(key), real(key, n))
    )
    return bumps


def _encode(tmp_path, image):
    path = tmp_path / "encode.jpg"
    image.write_jpg(str(path), quality=95)
    data = path.read_bytes()
    path.unlink()
    return data


def _flat(tmp_path, colour):
    return _encode(tmp_path, AoImage.new("RGBA", (256, 256), colour))


def _patchwork(i, j):
    """The ZL13 image at quadrant (i, j): patches of 20 px in colours of
    their own, placed off the 8 px JPEG grid and the 4 px BC1 one, so neither
    compression nor halving keeps their edges as they were."""
    image = AoImage.new("RGBA", (256, 256), (90, 110, 70))
    for px in range(10):
        for py in range(10):
            colour = (
                20 + 60 * i + (37 * px + 11 * py) % 150,
                30 + 50 * j + (53 * py + 7 * px) % 160,
                40 + (29 * (px + py)) % 170,
            )
            patch = AoImage.new("RGBA", (20, 20), colour)
            image.paste(patch, (5 + 25 * px, 3 + 25 * py))
    return image


class _Network:
    """``chunk_getter.submit`` stand-in: an image lands at once while
    ``arrive`` is set, else waits until it is set again."""

    def __init__(self, data_for):
        self.data_for = data_for
        self.arrive = True
        self.submitted = []
        self.held = []

    def land(self, chunk):
        chunk.data = self.data_for(chunk)
        chunk.ready.set()

    def submit(self, chunk, *args, **kwargs):
        self.submitted.append((chunk.col, chunk.row, chunk.zoom))
        if self.arrive:
            self.land(chunk)
        else:
            self.held.append(chunk)
        return True

    def let_through(self):
        self.arrive = True
        for chunk in self.held:
            self.land(chunk)
        self.held.clear()

    def zooms(self):
        out = {}
        for _col, _row, zoom in self.submitted:
            out[zoom] = out.get(zoom, 0) + 1
        return out


def _network(monkeypatch, tmp_path, data_for=None):
    cache = {}

    def flat_by_position(chunk):
        key = (chunk.col, chunk.row, chunk.zoom)
        if key not in cache:
            cache[key] = _flat(tmp_path, (
                40 + (chunk.col * 37) % 180,
                40 + (chunk.row * 53) % 180,
                40 + (chunk.zoom * 11) % 180,
            ))
        return cache[key]

    net = _Network(data_for or flat_by_position)
    monkeypatch.setattr(getortho.chunk_getter, "submit", net.submit)
    return net


def _native(monkeypatch, native):
    if native:
        dds = getortho._get_native_dds()
        if dds is None or not hasattr(dds, "build_single_mipmap"):
            pytest.skip("native level builder not available")
    monkeypatch.setattr(CFG.autoortho, "native_mipmap_enabled", native, raising=False)


def _built(tile):
    return [mm.idx for mm in tile.dds.mipmap_list if mm.retrieved]


# ------------------------------------------------------------ the base level

# (tile zoom, max zoom, format) -> (width, max_mipmap, base level, base zoom)
SIZES = [
    ((16, 17, "BC1"), (8192, 5, 4, 13)),
    ((16, 16, "BC1"), (4096, 4, 3, 13)),
    ((18, 18, "BC1"), (4096, 4, 3, 15)),   # an airport texture
    ((16, 15, "BC1"), (2048, 4, 2, 13)),
    ((16, 16, "BC3"), (4096, 4, 4, 12)),   # BC3's load level is one coarser
    ((16, 17, "BC3"), (8192, 5, 4, 13)),
]


@pytest.mark.parametrize("tile_args, expected", SIZES)
def test_the_base_level_is_the_load_level(quiet, monkeypatch, tmp_path, tile_args, expected):
    tile_zoom, max_zoom, fmt = tile_args
    width, max_mipmap, base, base_zoom = expected
    monkeypatch.setattr(CFG.pydds, "format", fmt)
    tile = getortho.Tile(0, 0, "BI", tile_zoom, cache_dir=str(tmp_path), max_zoom=max_zoom)
    try:
        assert tile.dds.width == width and tile.max_mipmap == max_mipmap
        assert tile.base_mipmap == getortho._base_level(tile) == base
        assert tile.max_zoom - base == base_zoom
        # The download ledger finds the same level from the texture's key.
        assert getortho._ledger_base_level((0, 0, tile_zoom), max_zoom) == base
        monkeypatch.setenv(SWITCH, "1")
        assert tile.base_mipmap == max_mipmap
        assert getortho._ledger_base_level((0, 0, tile_zoom), max_zoom) == max_mipmap
    finally:
        tile.close()


def test_the_base_images_are_zl13_and_coarser(monkeypatch):
    """The images that feed the base levels are kept for good (FLAG_KEEP)."""
    assert streaming_options.DEFAULTS["low_zoom_base_max_zoom"] == 13
    monkeypatch.setattr(CFG.streaming, "low_zoom_base", True, raising=False)
    monkeypatch.setattr(CFG.streaming, "low_zoom_base_max_zoom", "13", raising=False)
    assert [getortho._is_base_zoom(z) for z in (11, 12, 13, 14, 16)] == [
        True, True, True, False, False]
    chunk = getortho.Chunk(0, 0, "BI", 13, skip_cache_check=True)
    assert chunk._is_base_chunk()
    monkeypatch.setenv(SWITCH, "1")
    assert low_zoom_base.base_max_zoom(13) == 12
    assert low_zoom_base.base_max_zoom(11) == 11
    assert [getortho._is_base_zoom(z) for z in (12, 13)] == [True, False]
    assert not chunk._is_base_chunk()
    monkeypatch.setattr(CFG.streaming, "low_zoom_base", False, raising=False)
    monkeypatch.delenv(SWITCH)
    assert not getortho._is_base_zoom(12)


@pytest.mark.parametrize("value, on", [("1", True), ("true", True), ("on", True),
                                       ("0", False), ("", False), ("no", False)])
def test_the_switch(monkeypatch, value, on):
    monkeypatch.setenv(SWITCH, value)
    assert low_zoom_base.zl12_base() is on


# --------------------------------------------------- what the base level fetches


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize(
    "tile_zoom, max_zoom, base, base_zoom, old_zoom",
    [(16, 17, 4, 13, 12), (16, 16, 3, 13, 12), (18, 18, 3, 15, 14)],
)
def test_the_coarsest_levels_fetch_only_the_base_images(
    quiet, monkeypatch, tmp_path, native, tile_zoom, max_zoom, base, base_zoom, old_zoom
):
    _native(monkeypatch, native)
    net = _network(monkeypatch, tmp_path)
    tile = getortho.Tile(0, 0, "BI", tile_zoom, cache_dir=str(tmp_path), max_zoom=max_zoom)
    try:
        last = len(tile.dds.mipmap_list) - 1
        # The coarsest level asked: the base is built, the rest halved from it.
        assert tile.get_mipmap(tile.max_mipmap, time_budget=getortho.TimeBudget(5))
        assert net.zooms() == {base_zoom: 4}
        assert _built(tile) == list(range(base, last + 1))
        assert tile._green_mipmaps == set()
        # Asked again, nothing more is fetched.
        net.submitted.clear()
        assert tile.get_mipmap(last)
        assert tile.get_bytes(tile.dds.mipmap_list[last].startpos, 8)
        assert net.submitted == []
    finally:
        tile.close()

    monkeypatch.setenv(SWITCH, "1")
    net.submitted.clear()
    tile = getortho.Tile(0, 0, "BI", tile_zoom, cache_dir=str(tmp_path / "old"), max_zoom=max_zoom)
    try:
        assert tile.get_mipmap(tile.max_mipmap, time_budget=getortho.TimeBudget(5))
        assert net.zooms() == {old_zoom: 1}  # the one image of before
        assert _built(tile)[0] == tile.max_mipmap
    finally:
        tile.close()


def test_the_header_chunk_builds_the_base_from_four_zl13_images(quiet, monkeypatch, tmp_path):
    net = _network(monkeypatch, tmp_path)
    bumps = _bumps(monkeypatch)
    tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=17)
    try:
        data = tile._read_dds_bytes_budgeted(0, READ, getortho.TimeBudget(5))
        assert len(data) == READ
        assert "read_header_chunks" in bumps
        assert net.zooms() == {13: 4}
        last = len(tile.dds.mipmap_list) - 1
        assert _built(tile) == list(range(4, last + 1))
        assert tile._green_mipmaps == set()
        assert not tile._header_painted_base
        assert "base_level_header_painted" not in bumps
        # X-Plane's load read of level 4 and the Windows tail: no download.
        net.submitted.clear()
        mm4 = tile.dds.mipmap_list[4]
        tile._read_dds_bytes_budgeted(mm4.startpos, mm4.length, getortho.TimeBudget(5))
        size = tile.dds.total_size
        tile._read_dds_bytes_budgeted(size - READ, READ, getortho.TimeBudget(5))
        assert net.submitted == []
    finally:
        tile.close()


def test_a_painted_header_base_is_built_again_by_the_load_read(quiet, monkeypatch, tmp_path):
    """The header chunk waits for the four images only the far band's wait;
    X-Plane's load read of the level gets its own build from the images that
    arrived since, instead of the painted level."""
    monkeypatch.setattr(CFG, "_explicit_options", {}, raising=False)
    monkeypatch.setattr(CFG.streaming, "texture_wait_policy", "smooth", raising=False)
    monkeypatch.setattr(CFG.streaming, "far_wait_seconds", "0.3", raising=False)
    monkeypatch.setattr(CFG.autoortho, "native_mipmap_enabled", False, raising=False)
    net = _network(monkeypatch, tmp_path)
    net.arrive = False
    bumps = _bumps(monkeypatch)
    tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=17)
    try:
        started = time.monotonic()
        tile._read_dds_bytes_budgeted(0, READ, getortho.TimeBudget(5))
        assert time.monotonic() - started < 2.0
        mm4 = tile.dds.mipmap_list[4]
        assert mm4.retrieved and 4 in tile._green_mipmaps
        assert tile._header_painted_base
        assert "base_level_header_painted" in bumps
        painted = bytes(tile.dds.read_at(mm4.startpos, mm4.length))

        # A read of finer levels only leaves it.
        mm2 = tile.dds.mipmap_list[2]
        assert not tile._rebuild_header_base(mm2.startpos, mm2.startpos + READ)
        assert tile._header_painted_base

        net.let_through()
        tile._read_dds_bytes_budgeted(mm4.startpos, READ, getortho.TimeBudget(5))
        assert "base_level_rebuilt_after_header" in bumps
        assert not tile._header_painted_base
        assert mm4.retrieved and tile._green_mipmaps == set()
        assert bytes(tile.dds.read_at(mm4.startpos, mm4.length)) != painted
        assert all(mm.retrieved for mm in tile.dds.mipmap_list[4:])
        # Once per texture.
        bumps.clear()
        tile._read_dds_bytes_budgeted(mm4.startpos + READ, READ, getortho.TimeBudget(5))
        assert "base_level_rebuilt_after_header" not in bumps
    finally:
        tile.close()


# ------------------------------------------------------------ old caches


def test_a_one_image_base_of_an_old_cache_still_serves(quiet, monkeypatch, tmp_path):
    """A cache file of before (levels 5 and coarser built from the ZL12
    image) serves the header chunk with no download; a read of level 4
    builds it from its four images and leaves the saved levels as they are."""
    monkeypatch.setattr(CFG.autoortho, "native_mipmap_enabled", False, raising=False)
    net = _network(monkeypatch, tmp_path)
    bumps = _bumps(monkeypatch)
    monkeypatch.setenv(SWITCH, "1")
    old = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path / "old"), max_zoom=17)
    try:
        old._read_dds_bytes_budgeted(0, READ, getortho.TimeBudget(5))
        assert net.zooms() == {12: 1}
        last = len(old.dds.mipmap_list) - 1
        assert _built(old) == list(range(5, last + 1))
        saved = bytes(old.dds.read_at(0, old.dds.total_size))
    finally:
        old.close()

    monkeypatch.delenv(SWITCH)
    net.submitted.clear()
    tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path / "new"), max_zoom=17)
    try:
        tile._dds_populated_mipmaps = set(range(5, last + 1))
        assert tile._populate_dds_from_prebuilt(saved)
        assert tile.real_from() == 5
        data = tile._read_dds_bytes_budgeted(0, READ, getortho.TimeBudget(5))
        assert len(data) == READ
        assert net.submitted == []
        assert "base_level_old_one_image" in bumps
        assert not tile._header_painted_base

        mm4 = tile.dds.mipmap_list[4]
        tile._read_dds_bytes_budgeted(mm4.startpos, mm4.length, getortho.TimeBudget(5))
        assert net.zooms() == {13: 4}
        assert _built(tile) == list(range(4, last + 1))
        coarser = tile.dds.mipmap_list[5].startpos
        assert bytes(tile.dds.read_at(coarser, tile.dds.total_size - coarser)) == saved[coarser:]
    finally:
        tile.close()


# ----------------------------------------------------- the halved levels' looks


def _rgb565(c):
    return ((c >> 11) & 31) * 255 / 31, ((c >> 5) & 63) * 255 / 63, (c & 31) * 255 / 31


def _block_means(data):
    """Mean colour of each BC1 block."""
    out = []
    for at in range(0, len(data) - 7, 8):
        c0, c1, bits = struct.unpack_from("<HHI", data, at)
        p0, p1 = _rgb565(c0), _rgb565(c1)
        if c0 > c1:
            palette = [p0, p1,
                       tuple((2 * a + b) / 3 for a, b in zip(p0, p1)),
                       tuple((a + 2 * b) / 3 for a, b in zip(p0, p1))]
        else:
            palette = [p0, p1, tuple((a + b) / 2 for a, b in zip(p0, p1)), (0, 0, 0)]
        pixels = [palette[(bits >> (2 * p)) & 3] for p in range(16)]
        out.append(tuple(sum(px[k] for px in pixels) / 16 for k in range(3)))
    return out


@pytest.mark.parametrize("native", [False, True])
def test_the_halved_levels_look_like_the_zl12_ones(quiet, monkeypatch, tmp_path, native):
    """Levels 5 and coarser of an 8192 px texture halved from level 4 (its
    four ZL13 images) against the same levels built from a ZL12 image that
    is those four images halved, as the provider's is."""
    _native(monkeypatch, native)
    quadrants = {(i, j): _patchwork(i, j) for i in range(2) for j in range(2)}
    mosaic = AoImage.new("RGBA", (512, 512), (0, 0, 0))
    for (i, j), image in quadrants.items():
        mosaic.paste(image, (256 * i, 256 * j))
    images = {(i, j, 13): _encode(tmp_path, image) for (i, j), image in quadrants.items()}
    images[(0, 0, 12)] = _encode(tmp_path, mosaic.reduce_2())
    net = _network(monkeypatch, tmp_path, lambda c: images[(c.col, c.row, c.zoom)])

    levels = {}
    for old in (True, False):
        if old:
            monkeypatch.setenv(SWITCH, "1")
        else:
            monkeypatch.delenv(SWITCH)
        net.submitted.clear()
        tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path / str(old)), max_zoom=17)
        try:
            assert tile.get_mipmap(5, time_budget=getortho.TimeBudget(5))
            assert net.zooms() == ({12: 1} if old else {13: 4})
            assert tile._green_mipmaps == set()
            levels[old] = [
                bytes(tile.dds.read_at(mm.startpos, mm.length))
                for mm in tile.dds.mipmap_list[5:]
            ]
        finally:
            tile.close()

    worst = 0.0
    for level, (before, after) in enumerate(zip(levels[True], levels[False]), start=5):
        assert len(before) == len(after)
        old_means, new_means = _block_means(before), _block_means(after)
        diffs = [abs(a - b) for o, n in zip(old_means, new_means) for a, b in zip(o, n)]
        if not diffs:
            continue
        mean = sum(diffs) / len(diffs)
        assert mean < 3.0, f"level {level}: mean colour difference {mean:.2f}"
        worst = max(worst, max(diffs))
    assert worst < 24.0, f"largest block colour difference {worst:.1f}"


# ------------------------------------------------------------ the counters


def test_a_tail_read_is_noted_as_the_level_after_the_one_it_starts_in():
    mipmaps = [
        types.SimpleNamespace(startpos=s, endpos=e)
        for s, e in [(128, 1000), (1000, 1500), (1500, 1700), (1700, 1750)]
    ]
    end = mipmaps[-1].endpos
    assert read_pattern.tail_level(mipmaps, False, None, 1, end) == 2
    assert read_pattern.tail_level(mipmaps, False, None, 2, end) == 3
    assert read_pattern.tail_level(mipmaps, False, None, 3, end) is None  # no level after
    assert read_pattern.tail_level(mipmaps, True, None, 1, end) is None   # header
    assert read_pattern.tail_level(mipmaps, False, 2, 1, end) is None     # placed
    assert read_pattern.tail_level(mipmaps, False, None, 1, end - 1) is None  # not the end
    assert read_pattern.tail_level([], False, None, 0, 0) is None


def test_an_airport_texture_read_only_at_its_tail_counts_as_wanted(quiet, monkeypatch, tmp_path):
    """Most ZL18 airport textures were read only as the header chunk and
    the Windows read of the last 16 pages (X-Plane's own level-4 read then
    comes from Windows' cache): their ZL15 images were counted ``unread``."""
    ledger = download_ledger.DownloadLedger(idle_s=1.0)
    monkeypatch.setattr(getortho, "dl_ledger", ledger)
    monkeypatch.setattr(download_ledger, "ENABLED", True)
    tile = getortho.Tile(0, 0, "BI", 18, cache_dir=str(tmp_path), max_zoom=18)
    monkeypatch.setattr(tile, "get_bytes", lambda offset, length, time_budget=None: True)
    monkeypatch.setattr(tile, "get_mipmap", lambda mipmap=0, time_budget=None: True)
    try:
        key = (tile.row, tile.col, 18)
        base = getortho._ledger_base_level(key, 18)
        assert base == 3
        for col in (0, 1):
            for row in (0, 1):
                ledger.note_downloaded(key, 18, 15, col, row, 1000, "ter", 0.0, base_level=base)
        size = tile.dds.total_size
        tail = (-(-size // 4096) * 4096) - READ  # page aligned, inside level 3
        assert tile.find_mipmap_pos(tail) == 3
        tile._read_dds_bytes_budgeted(0, READ, getortho.TimeBudget(1))
        tile._read_dds_bytes_budgeted(tail, size - tail, getortho.TimeBudget(1))
        entry = ledger._entries[key]
        assert entry.wanted == 1 << (download_ledger.TAIL_SHIFT + 4)
        out = ledger.settle(time.monotonic() + 60.0)
        assert out["dl_class_chunks:wanted"] == 4
        assert "dl_class_chunks:unread" not in out
    finally:
        tile.close()


def test_native_reads_are_counted_by_the_level_they_wanted(monkeypatch):
    """``dds_native_wanted_l<level>``: drained once a second and at release,
    each read once."""
    from autoortho import autoortho_fuse

    counts = {}
    monkeypatch.setattr(
        getortho, "bump", lambda key, n=1: counts.__setitem__(key, counts.get(key, 0) + n)
    )

    class Texture:
        def note_wanted_level(self, level):
            pass

    class FakeNative:
        def __init__(self):
            self.pending = [(7, 4, 3), (8, 4, 2), (7, 1, 1), (9, 2, 0)]

        def drain(self):
            pending, self.pending = self.pending, []
            return pending

        def stats(self):
            return {}

        def unregister_counted(self, handle):
            return [(4, 1), (0, 2)], 6

        def release_table(self, table):
            pass

    monkeypatch.setattr(autoortho_fuse, "_native_registry", {7: Texture()})
    monkeypatch.setattr(autoortho_fuse, "_native_trace_levels", None)
    native = FakeNative()
    autoortho_fuse._drain_native_once(native, {})
    assert counts == {"dds_native_wanted_l4": 5, "dds_native_wanted_l1": 1}
    autoortho_fuse._drain_native_once(native, {})  # drained: nothing again
    assert counts == {"dds_native_wanted_l4": 5, "dds_native_wanted_l1": 1}
    direct = autoortho_fuse._DirectHandle(Texture(), native=7, native_reads=native)
    autoortho_fuse.AutoOrtho._unregister_native(None, direct)
    assert counts == {
        "dds_native_wanted_l4": 6, "dds_native_wanted_l1": 1, "dds_native_wanted_l0": 2,
    }
