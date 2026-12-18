"""Retry temporary imagery failures without changing an active texture."""
import threading
import types
from concurrent.futures import Future

import pytest

from autoortho import getortho as g
from autoortho.aoimage import AoImage


@pytest.fixture
def retry(monkeypatch):
    clock = types.SimpleNamespace(now=0)
    registry = g.UnansweredChunks(clock=lambda: clock.now)
    monkeypatch.setattr(g, "unanswered_chunks", registry)
    monkeypatch.setattr(g, "tile_completion_tracker", None)
    monkeypatch.setattr(g, "dynamic_dds_cache", None)
    monkeypatch.setattr(g, "is_prefetch_runtime_allowed", lambda: True)
    monkeypatch.setattr(g, "is_shutdown_requested", lambda: False)
    monkeypatch.setattr(g, "current_camera", lambda: None)
    monkeypatch.setattr(g, "flight_is_starting", lambda near_read=False: False)
    monkeypatch.setattr(g, "_initial_load", lambda: False)
    return registry, clock


def failure(chunk):
    # Use real broker timeout handling, without waiting for a socket.
    for _ in range(g.MAX_BROKER_TIMEOUT_ATTEMPTS):
        request = chunk.begin_network_attempt()
        assert isinstance(request, g._NetworkRequest)
        outcome = chunk.finish_network_attempt(
            request, error=g.BrokerTimeoutError("controlled timeout"))
    assert outcome.resolved and chunk.failure_reason == "broker_timeout"
    chunk.mark_settled()


def jpeg(path, colour, size=(256, 256)):
    im = AoImage.new("RGBA", size, colour)
    try:
        im.write_jpg(str(path), quality=95)
        return path.read_bytes()
    finally:
        im.close()


@pytest.mark.parametrize("reason", ["broker_timeout", "unanswered"])
def test_grid_replaces_only_expired_failures(retry, tmp_path, reason):
    registry, clock = retry
    grid = g.ChunkGrid(col=1, row=2, width=3, height=1, zoom=15,
                       maptype="BI", cache_dir=str(tmp_path), tile_id="tile")
    original, no_tile, good = grid.ensure_all()
    if reason == "broker_timeout":
        failure(original)
    else:
        registry.note(original)
        original._settle_unanswered()
    no_tile._settle_no_imagery()
    good.set_cached_data(b"kept")
    clock.now = 299
    assert grid.ensure_all() == [original, no_tile, good]
    clock.now = 301
    new = grid.get(0)
    assert new is not original and not new.ready.is_set()
    assert not new.permanent_failure and new.attempt == 0
    assert original.ready.is_set() and original.failure_reason == reason
    assert grid.ensure_all() == [new, no_tile, good]


@pytest.mark.parametrize("level", [0, 1, 3])
def test_reopen_restores_texture_after_cooldown(retry, tmp_path, monkeypatch, level):
    registry, clock = retry
    tile = g.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=17)
    tile._is_live = True
    mm = tile.dds.mipmap_list[level]
    grid = tile._get_chunk_grid(tile.max_zoom - level)
    # The next coarser zoom supplies a fallback. The original zoom has
    # exactly one failed image in the first row.
    target = jpeg(tmp_path / "target.jpg", (180, 90, 50))
    parent = jpeg(tmp_path / "parent.jpg", (30, 70, 140))
    chunks = grid.ensure_all()
    # Whole levels release their grid. Model the already saved images
    # returning in the normal batch lookup when a fresh grid opens.
    saved = {c.cache_path: target for c in chunks[1:]}
    monkeypatch.setattr(g, "_batch_read_cache_files",
                        lambda paths: {p: saved[p] for p in paths if p in saved})
    for chunk in chunks[1:]:
        chunk.set_cached_data(target)
    failure(chunks[0])
    for chunk in tile._get_chunk_grid(grid.zoom - 1).ensure_all():
        chunk.set_cached_data(parent)
    asks = []

    def submit(chunk, **kwargs):
        asks.append(chunk.chunk_id)
        chunk.set_cached_data(target)
        return True

    # No spare repair capacity. Exercise a real reopen on live demand.
    monkeypatch.setattr(g, "chunk_getter", types.SimpleNamespace(submit=submit))
    monkeypatch.setattr(tile, "_read_ahead_level", lambda *a: None)
    monkeypatch.setattr(tile, "_warm_fallback_mipmap_chunks", lambda: None)
    monkeypatch.setattr(g.CFG.autoortho, "native_mipmap_enabled", False, raising=False)
    try:
        size = mm.length // grid.height

        def read():
            assert tile.get_bytes(mm.startpos, size, time_budget=g.TimeBudget(1))
            tile._read_with_mm0_sealing(mm.startpos, size)
            return bytes(tile.dds.read_at(mm.startpos, size))

        fallback = read()
        assert not asks
        if level:
            assert level in tile._standin_mipmaps
        else:
            assert not tile._mm0_rows.manifest(0).is_exact
        clock.now = 60
        tile.prepare_for_reopen()
        assert read() == fallback and not asks
        clock.now = 301
        if level == 1:
            # A continuation starts in the last 128 bytes of the old row.
            # Even the *retryable* old row must stay fixed for this open.
            assert tile.get_bytes(mm.startpos + size - 128, size, time_budget=g.TimeBudget(1))
            assert not asks and read() == fallback
        # Keep what an active handle already saw until the next open.
        assert read() == fallback and not asks
        assert tile.prepare_for_reopen() >= 1
        recovered = read()
        assert asks == [chunks[0].chunk_id]
        assert recovered != fallback
        if level:
            assert tile._served_level_is_real(level, mm.startpos, mm.startpos + size)
        else:
            assert tile._mm0_rows.manifest(0).is_exact
        assert level not in tile._standin_mipmaps
        # Compare the recovered block with an exact neighbour in this row.
        assert recovered[:512] == recovered[512:1024]
    finally:
        tile.close()


def test_permanent_no_imagery_stays_stretched(retry, tmp_path):
    tile = g.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=17)
    try:
        for chunk in tile._get_chunk_grid(14).ensure_all():
            chunk._settle_no_imagery()
        tile._note_mipmaps_built([3], set(), standin=True)
        tile.dds.mipmap_list[3].retrieved = True
        retry[1].now = 600
        assert tile.prepare_for_reopen() == 0
        assert tile.dds.mipmap_list[3].retrieved
        assert 3 in tile._standin_mipmaps
    finally:
        tile.close()


def test_probe_is_bounded_and_only_success_releases_hold(retry, tmp_path, monkeypatch):
    registry, clock = retry
    a, b = [g.Chunk(x, 2, "BI", 13, cache_dir=str(tmp_path)) for x in [1, 2]]
    failure(a)
    failure(b)
    probes = []

    def submit(chunk, **kw):
        assert chunk.prefetch and chunk.priority == g.PRIORITY_NETWORK_HEALING
        assert kw["max_attempts"] == 1
        assert not registry.holds(chunk)
        probes.append(chunk)
        return g.PrefetchSubmitStatus.ACCEPTED

    getter = types.SimpleNamespace(submit_prefetch=submit)
    registry.probe_one(getter)
    assert not probes
    clock.now = 60
    monkeypatch.setattr(g, "is_prefetch_runtime_allowed", lambda: False)
    registry.probe_one(getter)
    assert not probes
    monkeypatch.setattr(g, "is_prefetch_runtime_allowed", lambda: True)
    registry.probe_one(getter)
    clock.now += 60
    registry.probe_one(getter)
    assert len(probes) == 1 and registry.holds(a)
    probes[0].cancel()
    probes[0].mark_settled()
    assert registry.holds(a)
    registry.probe_one(getter)
    assert len(probes) == 2
    probes[1].set_cached_data(b"jpeg")
    probes[1].mark_settled()
    assert not registry.holds(b) and registry.holds(a)
    clock.now += 60
    registry.probe_one(getter)
    assert len(probes) == 2


def test_probe_never_clears_a_newer_hold(retry, tmp_path):
    registry, clock = retry
    a = g.Chunk(1, 2, "BI", 13, cache_dir=str(tmp_path))
    failure(a)
    probes = []

    def submit(chunk, **kwargs):
        probes.append(chunk)
        return g.PrefetchSubmitStatus.ACCEPTED
    clock.now = 31
    registry.probe_one(types.SimpleNamespace(submit_prefetch=submit))
    clock.now += 1
    registry.note(a)
    probes[0].set_cached_data(b"late")
    probes[0].mark_settled()
    assert registry.holds(a)


@pytest.mark.parametrize("probe_succeeds", [True, False])
def test_broker_recovery_through_queue_and_cache(retry, tmp_path, monkeypatch, probe_succeeds):
    # Real queue, retry timer, broker completion, JPEG persistence, slot swap.
    # Only the HTTP exchange and elapsed time are simulated.
    registry, clock = retry
    target = jpeg(tmp_path / "provider.jpg", (190, 90, 60))
    sent = []

    class Broker:
        def submit_async(self, url, *, request_id, **kwargs):
            sent.append(request_id)
            future = Future()
            future.request_id = request_id
            if len(sent) <= 3 or (len(sent) == 4 and not probe_succeeds):
                future.set_exception(g.BrokerTimeoutError("controlled stall"))
            else:
                future.set_result(types.SimpleNamespace(
                    status_code=200, content=target, headers={}, close=lambda: None))
            return future

    monkeypatch.setattr(g, "_get_http2_client", lambda: Broker())
    monkeypatch.setattr(g, "_submit_bounded_cache_write", lambda *a, **kw: False)
    monkeypatch.setattr(g.ChunkGetter, "_create_async_stage",
                        lambda self: g._BrokerDownloadStage(self, 4, workers=1))
    getter = g.ChunkGetter(2)
    stage = getter._async_stage
    schedule = stage._schedule
    monkeypatch.setattr(stage, "_schedule", lambda delay, fn, *a: schedule(0, fn, *a))
    grid = g.ChunkGrid(col=11, row=12, width=1, height=1, zoom=16,
                       maptype="BI", cache_dir=str(tmp_path), tile_id="test")
    original = grid.get(0)
    settled = threading.Event()
    original.add_settled_callback(lambda _: settled.set())
    done = threading.Event()
    submit = getter.submit_prefetch

    def monitor(probe, **kw):
        probe.add_settled_callback(lambda _: done.set())
        return submit(probe, **kw)

    monkeypatch.setattr(getter, "submit_prefetch", monitor)
    try:
        assert getter.submit(original) and settled.wait(4)
        assert original.failure_reason == "broker_timeout" and registry.holds(original)
        assert len(sent) == 3
        clock.now = 25
        registry.probe_one(getter)
        assert done.wait(4) and len(sent) == 4
        if not probe_succeeds:
            assert grid.get(0) is original and registry.holds(original)
            clock.now = 301
        fresh = grid.get(0)
        assert fresh is not original
        if not probe_succeeds:
            assert getter.submit(fresh) and fresh.ready.wait(4)
        assert fresh.data == target
        assert len(sent) == (4 if probe_succeeds else 5)
        assert registry._active_probe is None
    finally:
        getter.stop()
        grid.close()


def test_probe_respects_shutdown_and_rejection_keeps_hold(retry, tmp_path, monkeypatch):
    registry, clock = retry
    original = g.Chunk(3, 4, "BI", 14, cache_dir=str(tmp_path))
    failure(original)
    attempts = []

    def refuse(probe, **kw):
        attempts.append(probe)
        return g.PrefetchSubmitStatus.NO_CAPACITY

    getter = types.SimpleNamespace(submit_prefetch=refuse)
    clock.now = 30
    monkeypatch.setattr(g, "is_shutdown_requested", lambda: True)
    registry.probe_one(getter)
    assert not attempts
    monkeypatch.setattr(g, "is_shutdown_requested", lambda: False)
    registry.probe_one(getter)
    registry.probe_one(getter)
    assert len(attempts) == 1 and registry._active_probe is None
    assert registry.holds(original)
    clock.now = 301
    assert not registry.holds(original)


def test_level_zero_healing_leaves_held_and_no_imagery_slots_alone(retry, tmp_path, monkeypatch):
    tile = g.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=17)
    try:
        chunks = tile._get_chunk_grid(17).ensure_rows(0, 0)
        failure(chunks[0])
        chunks[1]._settle_no_imagery()
        requests = []
        getter = types.SimpleNamespace(
            prefetch_capacity_snapshot=lambda: types.SimpleNamespace(
                admission_available=5, live_pressure=False),
            submit_prefetch=lambda c: requests.append(c),
        )
        monkeypatch.setattr(g, "chunk_getter", getter)
        manifest = types.SimpleNamespace(
            row_index=0, is_exact=False,
            sources=[g.MipmapSource.LOWER_MIPMAP_MEMORY] * 2
            + [g.MipmapSource.TARGET_PROVIDER] * (len(chunks) - 2),
        )
        tile._schedule_future_cache_healing(manifest)
        assert not requests
        assert chunks[0].failure_reason == "broker_timeout"
        assert chunks[1].failure_reason == "no_imagery"
    finally:
        tile.close()

@pytest.mark.parametrize("recovered", [False, True])
def test_only_one_extra_probe_after_a_transport_timeout(retry, tmp_path, recovered):
    registry, clock = retry
    original = g.Chunk(1, 2, "BI", 17, cache_dir=str(tmp_path))
    failure(original)
    attempts = []

    def submit(probe, **kwargs):
        assert kwargs == {"max_attempts": 1}
        attempts.append(probe)
        if len(attempts) == 2 and recovered:
            probe.set_cached_data(b"jpeg")
        else:
            probe.broker_timeout_count = 1
        probe.mark_settled()
        return g.PrefetchSubmitStatus.ACCEPTED

    getter = types.SimpleNamespace(submit_prefetch=submit)
    for clock.now, count in [(15, 1), (59, 1), (60, 2), (290, 2)]:
        registry.probe_one(getter)
        assert len(attempts) == count
        assert registry.holds(original) == (count == 1 or not recovered)
    assert not registry._probes and not registry._active_probe
    clock.now = 300
    assert not registry.holds(original)


def test_fast_attempts_require_healthy_flight_prefetch(retry, monkeypatch):
    stage = g._BrokerDownloadStage.__new__(g._BrokerDownloadStage)
    stage._lock = threading.Lock()
    stage._fast_bi_responses = g.deque(maxlen=16)
    stage._bi_timeouts = g.deque(maxlen=4)
    obj = types.SimpleNamespace(prefetch=True, maptype="BI", attempt=1, priority=111, data=b"jpeg")
    regular = (5, 10)

    def budget(offset=0):
        return stage._prefetch_timeout(obj, regular, g.time.monotonic() + offset)

    assert budget() == regular
    for _ in range(16):
        stage._note_bi_result(obj, None, 80)
    assert budget() == (3, 4)
    assert budget(13) == regular
    for priority in (1, 100, 109, 161, 500, 600):
        obj.priority = priority
        assert budget() == regular
    obj.priority = 111
    obj.attempt = 2
    assert budget() == (3, 4)
    obj.attempt = 3
    assert budget() == regular
    obj.attempt = 1
    obj.prefetch = False
    assert budget() == regular
    obj.prefetch = True
    monkeypatch.setattr(g, "_initial_load", lambda: True)
    assert budget() == regular
    monkeypatch.setattr(g, "_initial_load", lambda: False)
    for _ in range(4):
        stage._note_bi_result(obj, g.BrokerTimeoutError("timeout"), 7000)
    assert budget() == regular
    stage._bi_timeouts.clear()
    stage._note_bi_result(obj, None, 1500)
    assert budget() == regular


def test_timeout_retry_uses_another_active_pool_and_preserves_owner():
    class Pool:
        alive = True

        def submit_async(self, url, headers, request_id):
            future = Future()
            future.request_id = request_id
            return future

    a, b = Pool(), Pool()
    broker = g.MultiBrokerClient([a, b], balanced=False)
    url = "https://example.test/tile"
    home = broker._client_for(url)
    alternate = a if home is b else b
    retry = broker.submit_async(url, request_id="retry", retry_offset=1)
    assert broker._owner("retry") is alternate
    retry.set_result(None)
    assert broker._owner("retry") is None
    alternate.alive = False
    assert broker._client_for(url, 1) is home
    assert broker._client_for(url) is home


@pytest.mark.parametrize("answer", [
    "exact", "primary_first", "timeout", "truncated", "malformed", "wrong_size",
    "no_tile", "busy", "shutdown",
    "capacity", "cooldown", "cancelled", "many_timeouts", "slow_link", "queued",
])
@pytest.mark.parametrize("live", [False, True])
def test_rescue_keeps_the_primary_until_a_good_result(answer, live, tmp_path):
    import queue
    from collections import deque

    class Pool:
        alive = True

        def __init__(self):
            self.pending = {}
            self.cancelled = []

        def pending_count(self):
            return len(self.pending) + int(answer == "busy")

        def submit_async(self, url, headers=None, *, request_id, **kwargs):
            if answer == "capacity" and request_id != "primary":
                raise g.BrokerCapacityError("full")
            future = Future()
            future.request_id = request_id
            self.pending[request_id] = future
            future.add_done_callback(lambda f: self.pending.pop(f.request_id))
            return future

        def cancel(self, request_id):
            self.cancelled.append(request_id)
            self.pending[request_id].set_exception(g.BrokerCancelledError("cancelled"))

    now = g.time.monotonic()
    a, b = Pool(), Pool()
    broker = g.MultiBrokerClient([a, b])
    stage = g._BrokerDownloadStage.__new__(g._BrokerDownloadStage)
    stage._rescue = None
    stage._next_base_rescue = now + 5 if answer == "cooldown" or live else 0
    # The second live rescue must remain available despite a nearby timeout.
    stage._live_rescues = deque([now] * (2 if answer == "cooldown" else 1), maxlen=2)
    stage._stopping = threading.Event()
    if answer == "shutdown":
        stage._stopping.set()
    stage._fast_bi_responses = deque([now] * (1 if answer == "slow_link" else 16), maxlen=16)
    count = 4 if answer == "many_timeouts" else int(live)
    stage._bi_timeouts = deque([now] * count, maxlen=4)
    stage._lock = threading.Lock()
    stage._completions = queue.SimpleQueue()
    request = types.SimpleNamespace(url="https://example.test/base", headers={})
    started = None if answer == "queued" else now - (0.6 if live else 2)
    state = types.SimpleNamespace(obj=types.SimpleNamespace(cancelled=answer == "cancelled"),
                                  request=request, primary_future=types.SimpleNamespace(started_at=started))
    stage._active = {"primary": state}
    primary = broker.submit_async(request.url, request_id="primary")
    primary.add_done_callback(stage._on_future_done)
    owner = broker._owner("primary")
    other = b if owner is a else a
    stage._try_rescue("primary", broker, live)
    expected = primary
    if answer in (
        "exact", "primary_first", "timeout", "truncated", "malformed", "wrong_size", "no_tile",
    ):
        alternate, = other.pending.values()
        stage._try_rescue("primary", broker, live)
        assert len(other.pending) == 1
        if answer == "primary_first":
            primary.set_result("primary")
            assert other.cancelled == [alternate.request_id]
        elif answer == "timeout":
            alternate.set_exception(g.BrokerTimeoutError("timeout"))
        else:
            headers = {"X-VE-Tile-Info": "no-tile"} if answer == "no_tile" else {}
            if answer == "malformed":
                # The signature and end marker alone do not prove decodability.
                data = b"\xff\xd8\xffpayload\xff\xd9"
            else:
                size = (128, 128) if answer == "wrong_size" else (256, 256)
                data = jpeg(tmp_path / "alternate.jpg", (90, 80, 70), size)
                if answer == "truncated":
                    data = data[:-2]
            alternate.set_result(types.SimpleNamespace(status_code=200, content=data, headers=headers))
        if answer == "exact":
            assert owner.cancelled == ["primary"]
            expected = alternate
        elif answer != "primary_first":
            assert not owner.cancelled and not primary.done()
            assert stage._completions.empty()
    else:
        assert not other.pending
    if not primary.done():
        primary.set_result("primary")
    assert stage._completions.get_nowait() == (state, expected)
    assert stage._completions.empty()
    assert not stage._active and not stage._rescue and not broker._owners

    if live and answer == "exact":
        assert len(stage._live_rescues) == 2


@pytest.mark.parametrize("result", ["timeout", "504", "permanent", "busy", "exhausted"])
def test_served_row_probe_after_release(retry, tmp_path, monkeypatch, result):
    registry, clock = retry
    monkeypatch.setattr(g, "dynamic_dds_cache", object())
    monkeypatch.setattr(g.CFG.autoortho, "persist_partial_dds_cache", True, raising=False)
    tile = g.Tile(0, 0, "BI", 16, cache_dir=str(tmp_path), max_zoom=17)
    chunk = tile._get_chunk_grid(17).ensure_rows(3, 3)[2]
    failure(chunk)
    sources = [g.MipmapSource.TARGET_PROVIDER] * tile.chunks_per_row
    sources[2] = g.MipmapSource.LOWER_MIPMAP_MEMORY
    registry.remember_row(tile, types.SimpleNamespace(row_index=3, sources=sources))
    tile.close()
    attempts, jobs = [], []

    def schedule(row, *args):
        jobs.append((row, args))
        return result != "busy" or len(jobs) > 1

    monkeypatch.setattr(g._TimeoutRow, "schedule", schedule)

    def submit(probe, **kwargs):
        attempts.append(probe._probe_route)
        req = probe.begin_network_attempt()
        if len(attempts) == 3 and result != "exhausted":
            probe.set_cached_data(b"original")
        elif len(attempts) == 2 and result in ("504", "permanent"):
            status = 504 if result == "504" else 404
            probe.finish_network_attempt(req, types.SimpleNamespace(
                status_code=status, headers={}, content=b""))
        else:
            probe.finish_network_attempt(req, error=g.BrokerTimeoutError("timeout"))
        probe.mark_settled()
        return g.PrefetchSubmitStatus.ACCEPTED

    getter = types.SimpleNamespace(submit_prefetch=submit)
    for clock.now in (15, 59, 60, 149):
        registry.probe_one(getter)
    assert attempts == [1, 2] and not jobs
    for clock.now in (150, 151, 299):
        registry.probe_one(getter)
    assert not registry._rows and not registry._probes and not registry._deferred_rows
    if result in ("permanent", "exhausted"):
        assert len(attempts) == (2 if result == "permanent" else 3)
        assert not jobs and registry.holds(chunk)
        clock.now = 300
        assert not registry.holds(chunk)
    else:
        assert attempts == [1, 2, 3] and not registry.holds(chunk)
        row, args = jobs[0]
        assert row.index == 3 and row.first_col == 0 and row.width == 32
        assert args == (str(tmp_path), 17, 3, 2, b"original")
        assert jobs[1:] == ([(row, args[:-1])] if result == "busy" else [])


@pytest.mark.parametrize("source", ["good", "absent", "corrupt", "painted"])
def test_recovered_row_requires_all_original_images(retry, tmp_path, monkeypatch, source):
    data = jpeg(tmp_path / "tile.jpg", (50, 120, 80))
    writes = []
    monkeypatch.setattr(g, "dynamic_dds_cache", types.SimpleNamespace(
        append_partial_row=lambda *a, **kw: writes.append((a, kw)) or True))
    # A live change can lower the grant below the OpenMP startup default.
    monkeypatch.setenv("AO_CPU_THREAD_LIMIT", "4")
    monkeypatch.setattr(g, "_live_cpu_threads", 1)
    thread_limits = []

    def build(**kwargs):
        thread_limits.append(kwargs.get("max_threads"))
        return types.SimpleNamespace(success=True, data=b"x" * 65536)

    native = types.SimpleNamespace(build_partial_mipmap=build)
    monkeypatch.setattr(g, "_get_native_dds", lambda: native)
    monkeypatch.setattr(g, "painted_missing_chunks", lambda *a: [0] if source == "painted" else [])

    def local(paths):
        assert len(paths) == 1 and paths[0].endswith("1_0_17_BI.jpg")
        if source == "absent":
            return {}
        return {paths[0]: data if source != "corrupt" else data[:5]}

    monkeypatch.setattr(g, "_batch_read_cache_files", local)
    row = g._TimeoutRow("0_0_BI_16", 0, 0, "BI", 16, 0, 0, 2)
    row._repair(str(tmp_path), 17, 0, 0, data)
    if source in ("good", "painted"):
        assert thread_limits == [1]
    else:
        assert not thread_limits
    assert g._native_thread_load() == (0, 0)
    if source != "good":
        assert not writes
    else:
        (args, kwargs), = writes
        assert kwargs["fill_missing_only"] and kwargs["manifest"].is_exact
        assert kwargs["manifest"].validate_data(args[4])
