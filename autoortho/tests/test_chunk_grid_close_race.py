"""ChunkGrid.close() racing ensure_range (prefetch KeyError, AutoOrtho 3.4.2).

Prefetch admission materializes chunks on a tile's max-zoom grid while the
tile can finish mipmap 0 on another thread, which drops and closes that grid.
ensure_range used to read ``_slots`` again after its disk-cache probe, outside
the lock, and raised ``KeyError: <index>`` when close() emptied it meanwhile.
"""

import threading
from types import SimpleNamespace

from autoortho import getortho
from autoortho.prefetch import (
    CandidateState,
    PrefetchBatchReason,
    PrefetchCapacitySnapshot,
    PrefetchCoordinator,
    PrefetchSource,
    PrefetchSubmitStatus,
)


class ProbeGate:
    """Stand-in for the disk read in ChunkGrid._probe_chunks that can be held."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.armed = False

    def __call__(self, paths):
        if self.armed:
            self.entered.set()
            assert self.release.wait(5), "probe was never released"
        return {}


def _grid(monkeypatch, tmp_path, gate=None, width=16, height=16, zoom=16):
    monkeypatch.setattr(
        getortho, "_batch_read_cache_files", gate or (lambda paths: {})
    )
    monkeypatch.setattr(getortho.Chunk, "get_cache", lambda self: False)
    return getortho.ChunkGrid(
        col=100,
        row=200,
        width=width,
        height=height,
        zoom=zoom,
        maptype="BI",
        cache_dir=str(tmp_path),
        tile_id="tile",
    )


def _close_during_probe(grid, gate, call):
    """Run ``call`` and close ``grid`` while call is inside the cache probe."""
    outcome = {}

    def caller():
        try:
            outcome["value"] = call()
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            outcome["error"] = exc

    def closer():
        assert gate.entered.wait(5), "ensure_range never reached the probe"
        grid.close()
        gate.release.set()

    gate.armed = True
    threads = [threading.Thread(target=caller), threading.Thread(target=closer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not any(thread.is_alive() for thread in threads)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def test_close_during_cache_probe_does_not_raise_key_error(monkeypatch, tmp_path):
    gate = ProbeGate()
    grid = _grid(monkeypatch, tmp_path, gate)
    existing = grid.ensure_range(0, 64)

    chunks = _close_during_probe(grid, gate, lambda: grid.ensure_range(60, 70))

    assert len(chunks) == 10
    assert chunks[:4] == existing[60:64]
    assert [(chunk.col, chunk.row) for chunk in chunks] == [
        (100 + index % 16, 200 + index // 16) for index in range(60, 70)
    ]
    assert grid.closed
    assert grid.materialized() == ()


def test_closed_grid_does_not_fill_up_again(monkeypatch, tmp_path):
    grid = _grid(monkeypatch, tmp_path)
    grid.ensure_range(0, 4)
    grid.close()

    chunks = grid.ensure_range(0, 8)

    assert len(chunks) == 8
    assert all(chunk.zoom == 16 for chunk in chunks)
    assert grid.materialized() == ()
    assert grid.peek(100, 200) is None


def test_close_releases_every_materialized_chunk(monkeypatch, tmp_path):
    grid = _grid(monkeypatch, tmp_path)
    chunks = grid.ensure_range(0, 16)
    for chunk in chunks:
        chunk.data = b"jpeg"

    grid.close()

    assert all(chunk.data is None for chunk in chunks)
    assert grid.materialized() == ()


# --- Prefetch admission on a real ChunkGrid ----------------------------------


class Tile:
    def __init__(self, grid):
        self.row = 1
        self.col = 2
        self.maptype = "BI"
        self.tilename_zoom = 16
        self.max_zoom = grid.zoom
        self.id = "1_2_BI_16"
        self._closed = False
        self.chunks = {grid.zoom: grid}
        self.dds = None

    def _get_chunk_grid(self, zoom):
        return self.chunks[zoom]

    def finish_mipmap_zero(self):
        """What Tile.get_mipmap(0) does at the end of a full build."""
        self.dds = SimpleNamespace(mipmap_list=[SimpleNamespace(retrieved=True)])
        self._dds_needs_healing = False
        self._dds_missing_indices = []
        self._dds_fallback_indices = []
        self.chunks.pop(self.max_zoom).close()


class Cacher:
    def __init__(self, tile):
        self.tile = tile

    def _resolve_maptype(self, row, col, maptype, zoom):
        return "BI"

    def _open_tile(self, row, col, maptype, terrain_zoom):
        return self.tile

    def _close_tile(self, row, col, maptype, terrain_zoom):
        pass


class Getter:
    def __init__(self):
        self.submitted = []

    def prefetch_capacity_snapshot(self):
        return PrefetchCapacitySnapshot(
            queue_available=64,
            stage_available=64,
            deferred_available=64,
            broker_background_available=64,
        )

    def queue_depths(self):
        return {"live": 0, "prefetch": 0}

    def submit_prefetch(self, chunk, **kwargs):
        self.submitted.append(chunk)
        return PrefetchSubmitStatus.ACCEPTED


def test_prefetch_admission_survives_mipmap_zero_closing_the_grid(
    monkeypatch, tmp_path
):
    gate = ProbeGate()
    grid = _grid(monkeypatch, tmp_path, gate)
    grid.ensure_range(0, 8)  # live rows already materialized some chunks
    tile = Tile(grid)
    getter = Getter()
    metrics = {}
    coordinator = PrefetchCoordinator(
        tile_cacher=Cacher(tile),
        chunk_getter=getter,
        scenery_id="test",
        admission_burst=16,
        max_candidates=8,
        max_tile_leases=4,
        max_materialized_chunks=64,
        max_jpeg_bytes=64 * 1024 * 1024,
        metric=lambda name, value: metrics.__setitem__(
            name, metrics.get(name, 0) + value
        ),
    )
    key = coordinator.make_key(1, 2, 16, 16, "BI")
    coordinator.publish(
        key,
        source=PrefetchSource.VELOCITY,
        generation=1,
        distance_meters=100,
        eta_seconds=10,
        quality_class=2,
    )
    candidate = coordinator._candidates[key]

    # The race from the report: mipmap 0 finishes and closes the grid while
    # admission is inside ensure_range's cache probe.
    gate.armed = True
    outcome = {}

    def admit():
        try:
            outcome["result"] = coordinator._admit(candidate)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    def build_finishes():
        assert gate.entered.wait(5)
        tile.finish_mipmap_zero()
        gate.release.set()

    threads = [threading.Thread(target=admit), threading.Thread(target=build_finishes)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert "error" not in outcome, repr(outcome.get("error"))
    result = outcome["result"]
    assert result.reason == PrefetchBatchReason.TARGET_COMPLETE
    assert candidate.state == CandidateState.COMPLETE
    assert getter.submitted == []
    assert grid.materialized() == ()
    assert metrics.get("prefetch_grid_closed_during_admission") == 1
