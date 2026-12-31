"""A texture's base level waits for its chunk under every wait policy.

Ready-share plan, R18: under ``texture_wait_policy = smooth`` the base level
(one low-zoom chunk, built on X-Plane's header read of every new texture) got
a wait of 0 s, even on the loading screen. Its chunk was never on hand that
fast, so the base and every coarser level were painted ``missing_color``, and
X-Plane kept them until it opened the texture again: dark distant textures.
The old code waited ``far_wait_seconds`` (0.5 s) for that one chunk.
"""

import threading
import time

import pytest

from autoortho import getortho, streaming_options, wait_bands
from autoortho.aoimage import AoImage

CFG = streaming_options.CFG

CHUNK_DELAY_S = 0.1


@pytest.fixture
def policy(monkeypatch):
    """Set the policy; nothing is hand-set unless a test says so."""
    monkeypatch.setattr(CFG, "_explicit_options", {}, raising=False)
    monkeypatch.setattr(CFG.streaming, "band_max_wait_seconds", "6.0", raising=False)
    monkeypatch.setattr(CFG.streaming, "far_wait_seconds", "0.5", raising=False)
    monkeypatch.setattr(CFG.streaming, "near_wait_seconds", "60.0", raising=False)
    monkeypatch.setattr(CFG.autoortho, "strict_target_deadline_sec", 120.0, raising=False)
    monkeypatch.setattr(CFG.autoortho, "prefetch_quality_mode", "responsive", raising=False)

    def set_policy(value, hand_set=()):
        monkeypatch.setattr(CFG.streaming, "texture_wait_policy", value, raising=False)
        explicit = {}
        for name in hand_set:
            section, key = name.split(".", 1)
            explicit.setdefault(section, set()).add(key)
        monkeypatch.setattr(CFG, "_explicit_options", explicit, raising=False)

    return set_policy


# ------------------------------------------------------------ the wait itself


def test_base_wait_is_the_far_wait_under_every_policy(policy, monkeypatch):
    policy("smooth")
    # A far read in flight still waits for nothing...
    assert wait_bands.wait_seconds(wait_bands.FAR, False) == 0.0
    # ...but the base level waits the configured far wait.
    assert wait_bands.base_wait_seconds() == 0.5
    policy("balanced")
    assert wait_bands.base_wait_seconds() == 0.5
    policy("quality")
    # A policy may lengthen it, never shorten it.
    assert wait_bands.base_wait_seconds() == 120.0


def test_a_hand_set_far_wait_is_the_base_wait(policy, monkeypatch):
    monkeypatch.setattr(CFG.streaming, "far_wait_seconds", "2.0", raising=False)
    policy("smooth", hand_set=("streaming.far_wait_seconds",))
    assert wait_bands.base_wait_seconds() == 2.0
    # Set to nothing by hand: the user's choice, kept.
    monkeypatch.setattr(CFG.streaming, "far_wait_seconds", "0", raising=False)
    assert wait_bands.base_wait_seconds() == 0.0


# --------------------------------------------------------- through the tile


def _jpeg(tmp_path, colour=(30, 160, 200)):
    path = tmp_path / "chunk.jpg"
    AoImage.new("RGBA", (256, 256), colour).write_jpg(str(path))
    data = path.read_bytes()
    path.unlink()
    return data


@pytest.fixture
def in_flight(policy, monkeypatch, tmp_path):
    """A ZL16 tile in flight under ``smooth``, no DDS cache, no camera.

    Returns ``(tile, submitted, bumps)``; downloads go to
    ``submitted`` and nothing arrives unless a test says so.
    """
    policy("smooth")
    monkeypatch.setattr(getortho, "dynamic_dds_cache", None)
    monkeypatch.setattr(getortho, "current_camera", lambda: None)
    monkeypatch.setattr(getortho, "flight_is_starting", lambda near_read=False: False)
    monkeypatch.setattr(getortho, "_initial_load", lambda: False)
    monkeypatch.setattr(getortho, "_batch_read_cache_files", lambda paths: {})
    submitted = []
    monkeypatch.setattr(
        getortho.chunk_getter, "submit", lambda chunk, *a, **k: submitted.append(chunk)
    )
    bumps = []
    real_bump = getortho.bump
    monkeypatch.setattr(
        getortho, "bump",
        lambda name, *a, **k: (bumps.append(name), real_bump(name, *a, **k)),
    )
    tile = getortho.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=16)
    # Create the chunk store's database now: on a slow disk (a GitHub runner)
    # that took over 1 s and used up the wait these tests measure.
    store = getortho.chunk_store.store_for(str(tmp_path))
    if store is not None:
        store.get_many("BI", tile.min_zoom, [(0, 0)])
    try:
        yield tile, submitted, bumps
    finally:
        tile.close()


def _base(tile):
    # The load level, four ZL13 images for this 4096 px texture
    # (getortho._base_level; OrthoStreamXP gap plan, item 7).
    return tile.base_mipmap


def _chunks_arrive_after(monkeypatch, data, delay=CHUNK_DELAY_S):
    """Every submitted download lands ``delay`` seconds later with ``data``."""
    def land(chunk):
        chunk.data = data
        chunk.ready.set()

    monkeypatch.setattr(
        getortho.chunk_getter, "submit",
        lambda chunk, *a, **k: threading.Timer(delay, land, (chunk,)).start(),
    )


@pytest.fixture(params=["native", "python"])
def build_path(request, monkeypatch):
    """Both level builders: the native one and the Python one it falls
    back to."""
    native = request.param == "native"
    if native:
        native_dds = getortho._get_native_dds()
        if native_dds is None or not hasattr(native_dds, "build_single_mipmap"):
            pytest.skip("native level builder not available")
    monkeypatch.setattr(
        CFG.autoortho, "native_mipmap_enabled", native, raising=False,
    )
    return request.param


def _assert_real_base(tile, bumps, build_path=None):
    base = _base(tile)
    assert tile.dds.mipmap_list[base].retrieved
    assert tile._green_mipmaps == set()
    assert "lower_mipmaps_built_with_missing_color" not in bumps
    assert tile.real_from() <= base
    if build_path == "native":
        # Built by the native builder, not its Python fallback.
        assert "native_mipmap_threshold_miss" not in bumps


def test_header_read_waits_for_the_base_chunk(in_flight, build_path, monkeypatch, tmp_path):
    """The header read of a new texture in flight under ``smooth``: the base
    chunk lands 0.1 s later and the base is built from it, not painted."""
    tile, _submitted, bumps = in_flight
    _chunks_arrive_after(monkeypatch, _jpeg(tmp_path))
    start = time.monotonic()
    tile._ensure_base_mipmap()
    elapsed = time.monotonic() - start
    _assert_real_base(tile, bumps, build_path)
    assert elapsed < 1.0, f"waited {elapsed:.2f}s"


def test_base_build_with_a_spent_read_budget_still_waits(in_flight, build_path, monkeypatch, tmp_path):
    """A far read of the coarse tail that builds the base level itself (no
    header read first) has a read budget of 0 s under ``smooth``."""
    tile, _submitted, bumps = in_flight
    _chunks_arrive_after(monkeypatch, _jpeg(tmp_path))
    tile.get_mipmap(_base(tile), time_budget=getortho.TimeBudget(0.0))
    _assert_real_base(tile, bumps, build_path)
    assert "base_level_wait_floor" in bumps


def test_part_of_the_base_level_waits_too(in_flight, monkeypatch, tmp_path):
    """A read of part of the base level (a row build) waits for the chunk
    as a build of all of it does, instead of building a missing-colour
    row."""
    tile, _submitted, bumps = in_flight
    # The row path: otherwise the base level is built whole on its first
    # partial read (test_small_level_whole_build.py, which checks it waits).
    monkeypatch.setattr(CFG.streaming, "small_level_whole_build", False, raising=False)
    _chunks_arrive_after(monkeypatch, _jpeg(tmp_path))
    mm = tile.dds.mipmap_list[_base(tile)]
    tile.get_bytes(mm.startpos, max(1, mm.length // 2),
                   time_budget=getortho.TimeBudget(0.0))
    assert "base_level_wait_floor" in bumps
    assert "partial_rows_requested" in bumps  # the row path, not a full build
    assert "chunk_missing_count" not in bumps
    assert "lower_mipmaps_built_with_missing_color" not in bumps
    assert tile._green_mipmaps == set()


def test_the_base_wait_is_bounded(in_flight, build_path):
    """A base chunk that never comes is waited for ``far_wait_seconds``,
    then the levels are built as before (missing colour, marked green)."""
    tile, submitted, _bumps = in_flight
    start = time.monotonic()
    tile._ensure_base_mipmap()
    elapsed = time.monotonic() - start
    assert submitted, "the base chunk was not even asked for"
    assert 0.4 <= elapsed < 2.0, f"waited {elapsed:.2f}s"
    base = _base(tile)
    assert tile.dds.mipmap_list[base].retrieved
    assert base in tile._green_mipmaps


def test_finer_levels_under_smooth_still_do_not_wait(in_flight):
    """Only the base level waits: a middle read in flight is answered at
    once with what is at hand."""
    tile, _submitted, _bumps = in_flight
    finer = _base(tile) - 1
    assert tile._base_level_wait(finer) is None
    start = time.monotonic()
    tile.get_mipmap(finer, time_budget=getortho.TimeBudget(0.0))
    elapsed = time.monotonic() - start
    assert elapsed < 0.3, f"waited {elapsed:.2f}s"


def test_a_built_base_level_has_no_wait(in_flight, monkeypatch, tmp_path):
    tile, _submitted, _bumps = in_flight
    base = _base(tile)
    assert tile._base_level_wait(base) == 0.5
    _chunks_arrive_after(monkeypatch, _jpeg(tmp_path))
    tile._ensure_base_mipmap()
    assert tile._base_level_wait(base) is None


def test_balanced_waits_as_before(in_flight, policy, monkeypatch, tmp_path):
    """Under ``balanced`` the base already waited ``far_wait_seconds``."""
    tile, _submitted, bumps = in_flight
    policy("balanced")
    _chunks_arrive_after(monkeypatch, _jpeg(tmp_path))
    tile._ensure_base_mipmap()
    _assert_real_base(tile, bumps)
