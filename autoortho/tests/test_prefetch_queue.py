import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(
    0,
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
)

import getortho


class FakeChunk:
    def __init__(self, chunk_id, *, prefetch=False, priority=0):
        self.chunk_id = chunk_id
        self.tile_id = "tile"
        self.prefetch = prefetch
        self.priority = priority
        self.ready = threading.Event()
        self.data = None
        self.permanent_failure = False
        self.failure_reason = None
        self.fetchtime = None
        self.url = None
        self.in_queue = False
        self.in_flight = False
        self.cancelled = False
        self._profile_queued_at = None

    def __lt__(self, other):
        return (self.priority, self.chunk_id) < (
            other.priority,
            other.chunk_id,
        )

    def cancel(self):
        self.cancelled = True
        self.ready.set()


@pytest.fixture(autouse=True)
def clear_chunk_coalescing():
    getortho.ChunkGetter._queued_chunk_ids.clear()
    getortho.ChunkGetter._queued_chunk_objs.clear()
    getortho.ChunkGetter._queued_chunk_waiters.clear()
    yield
    getortho.ChunkGetter._queued_chunk_ids.clear()
    getortho.ChunkGetter._queued_chunk_objs.clear()
    getortho.ChunkGetter._queued_chunk_waiters.clear()


def test_prefetch_is_rejected_until_flight_connection(monkeypatch):
    monkeypatch.setattr(
        getortho, "is_prefetch_runtime_allowed", lambda: False
    )
    getter = getortho.ChunkGetter(0)
    prefetch = FakeChunk("prefetch", prefetch=True, priority=100)
    live = FakeChunk("live")

    assert getter.submit(prefetch) is False
    assert getter.submit(live) is True
    assert getter.queue_depths() == {"live": 1, "prefetch": 0}


@pytest.fixture
def loading_screen(monkeypatch):
    """X-Plane is loading scenery: the flight gate is closed, prefetch is
    switched on, and there is no live pressure unless a test sets it."""
    state = {"flight": False, "pressure": False, "tokens": 0}
    monkeypatch.setattr(getortho, "is_flight_runtime_allowed", lambda: state["flight"])
    monkeypatch.setattr(getortho, "_prefetch_switched_on", lambda: True)
    controller = getortho.live_pressure_controller
    monkeypatch.setattr(
        controller, "is_under_pressure", lambda kind="network": state["pressure"]
    )

    def allow_imminent(consume=False):
        if state["tokens"] <= 0:
            return False
        if consume:
            state["tokens"] -= 1
        return True

    monkeypatch.setattr(controller, "allow_imminent", allow_imminent)
    monkeypatch.setattr(controller, "refund_imminent", lambda: None, raising=False)
    return state


def _load_ahead_chunk(chunk_id, priority=getortho.PRIORITY_PREFETCH + 50):
    chunk = FakeChunk(chunk_id, prefetch=True, priority=priority)
    chunk.prefetch_imminent = True
    chunk.prefetch_load_ahead = True
    return chunk


def test_the_load_ahead_alone_may_run_before_the_flight(loading_screen):
    assert getortho.is_load_ahead_allowed() is True
    assert getortho.is_prefetch_runtime_allowed(imminent=True) is False
    assert getortho._prefetch_allowed_for(_load_ahead_chunk("ter")) is True
    guess = FakeChunk("corridor", prefetch=True)
    guess.prefetch_imminent = True
    assert getortho._prefetch_allowed_for(guess) is False


def test_under_live_pressure_the_load_ahead_takes_the_imminent_share(loading_screen):
    """Live reads go first on the loading screen too."""
    loading_screen["pressure"] = True
    assert getortho.is_load_ahead_allowed() is False
    loading_screen["tokens"] = 1
    assert getortho.is_load_ahead_allowed(consume_token=True) is True
    assert getortho.is_load_ahead_allowed() is False


def test_switching_prefetch_off_stops_the_load_ahead(loading_screen, monkeypatch):
    monkeypatch.setattr(getortho, "_prefetch_switched_on", lambda: False)
    assert getortho.is_load_ahead_allowed() is False


def test_before_the_flight_only_load_ahead_downloads_are_queued_and_taken(loading_screen):
    getter = getortho.ChunkGetter(0)
    loading_screen["flight"] = True
    guess = FakeChunk("corridor", prefetch=True, priority=getortho.PRIORITY_PREFETCH + 1)
    guess.prefetch_imminent = True
    assert getter.submit(guess)
    loading_screen["flight"] = False  # back on a loading screen
    later_guess = FakeChunk("corridor-2", prefetch=True, priority=getortho.PRIORITY_PREFETCH + 2)
    later_guess.prefetch_imminent = True
    assert getter.submit(later_guess) is False
    ter = _load_ahead_chunk("ter")
    assert getter.submit(ter)

    work_queue, item = getter._get_next_work()

    assert work_queue is getter.prefetch_queue and item[0] is ter
    assert getter._get_next_work() == (None, None), "the guess waits for the flight"
    assert getter.queue_depths()["prefetch"] == 1


def test_prefetch_policy_requires_a_valid_connected_flight(monkeypatch):
    monkeypatch.setattr(
        getortho.datareftracker, "has_ever_connected", False
    )
    monkeypatch.setattr(getortho.datareftracker, "running", True)
    monkeypatch.setattr(getortho.datareftracker, "connected", False)
    monkeypatch.setattr(getortho.datareftracker, "data_valid", False)
    assert getortho.is_prefetch_runtime_allowed() is False

    monkeypatch.setattr(
        getortho.datareftracker, "has_ever_connected", True
    )
    monkeypatch.setattr(getortho.datareftracker, "connected", True)
    monkeypatch.setattr(getortho.datareftracker, "data_valid", True)
    monkeypatch.setattr(getortho, "is_live_building", lambda: False)
    assert getortho.is_prefetch_runtime_allowed() is True


def test_worker_prefetch_uses_parent_shared_flight_state(monkeypatch):
    monkeypatch.setattr(getortho.datareftracker, "running", False)
    monkeypatch.setattr(
        getortho.datareftracker, "has_ever_connected", False
    )
    monkeypatch.setattr(getortho.datareftracker, "connected", False)
    monkeypatch.setattr(getortho.datareftracker, "data_valid", False)
    monkeypatch.setattr(getortho, "is_live_building", lambda: False)
    monkeypatch.setattr(
        getortho,
        "get_stat",
        lambda key: {
            "connected": True,
            "data_valid": True,
            "has_ever_connected": True,
            "lat": 20.5,
            "lon": -99.5,
            "alt": 1000.0,
            "hdg": 90.0,
            "spd": 80.0,
            "local_time_sec": 36000.0,
            "pressure_alt": 5000.0,
            "sun_pitch": 20.0,
            "timestamp": getortho.time.time(),
        }
        if key == "flight_state"
        else 0,
    )
    monkeypatch.setattr(
        getortho, "_shared_flight_state_last_poll", 0.0
    )
    monkeypatch.setattr(
        getortho, "_shared_flight_state_allowed", False
    )

    assert getortho.is_prefetch_runtime_allowed() is True
    assert getortho.datareftracker.lat == 20.5
    assert getortho.datareftracker.spd == 80.0


def test_live_admission_is_not_bounded_by_prefetch_capacity(monkeypatch):
    monkeypatch.setattr(
        getortho, "is_prefetch_runtime_allowed", lambda: False
    )
    getter = getortho.ChunkGetter(0)

    for index in range(2_000):
        assert getter.submit(FakeChunk(f"live-{index}")) is True

    assert getter.queue_depths()["live"] == 2_000


def test_prefetch_queue_capacity_is_independent_from_admission_burst(monkeypatch):
    monkeypatch.setattr(
        getortho, "is_prefetch_runtime_allowed", lambda: True
    )
    monkeypatch.setattr(
        getortho.CFG.autoortho, "prefetch_max_chunks", 32
    )
    getter = getortho.ChunkGetter(0)

    capacity = getter._prefetch_queue_capacity
    accepted = [
        getter.submit(
            FakeChunk(f"prefetch-{index}", prefetch=True, priority=100)
        )
        for index in range(capacity + 1)
    ]

    assert capacity != 32
    assert accepted.count(True) == capacity
    assert accepted[-1] is False
    assert getter.submit(FakeChunk("live")) is True
    assert getter.queue_depths() == {
        "live": 1,
        "prefetch": capacity,
    }


def test_live_work_is_selected_before_prefetch(monkeypatch):
    monkeypatch.setattr(
        getortho, "is_prefetch_runtime_allowed", lambda: True
    )
    getter = getortho.ChunkGetter(0)
    prefetch = FakeChunk("prefetch", prefetch=True, priority=100)
    live = FakeChunk("live")
    assert getter.submit(prefetch)
    assert getter.submit(live)

    work_queue, item = getter._get_next_work()

    assert work_queue is getter.live_queue
    assert item[0] is live
    assert getter.queue_depths()["prefetch"] == 1


def test_paused_prefetch_is_not_dequeued_or_requeued(monkeypatch):
    allowed = {"value": True}
    monkeypatch.setattr(
        getortho,
        "is_prefetch_runtime_allowed",
        lambda: allowed["value"],
    )
    getter = getortho.ChunkGetter(0)
    prefetch = FakeChunk("prefetch", prefetch=True, priority=100)
    assert getter.submit(prefetch)
    allowed["value"] = False

    work_queue, item = getter._get_next_work()

    assert work_queue is None
    assert item is None
    assert getter.queue_depths()["prefetch"] == 1


def test_live_duplicate_promotes_queued_prefetch(monkeypatch):
    monkeypatch.setattr(
        getortho, "is_prefetch_runtime_allowed", lambda: True
    )
    getter = getortho.ChunkGetter(0)
    queued = FakeChunk("same", prefetch=True, priority=100)
    live_waiter = FakeChunk("same", prefetch=False, priority=0)
    assert getter.submit(queued)

    assert getter.submit(live_waiter)

    assert queued.prefetch is False
    assert getter.queue_depths() == {"live": 1, "prefetch": 0}
    _priority, _args, _kwargs = getter.live_queue.get_nowait()
    assert _priority is queued


def test_cancelling_prefetch_does_not_remove_live_work(monkeypatch):
    monkeypatch.setattr(
        getortho, "is_prefetch_runtime_allowed", lambda: True
    )
    getter = getortho.ChunkGetter(0)
    prefetch = FakeChunk("prefetch", prefetch=True, priority=100)
    live = FakeChunk("live")
    assert getter.submit(prefetch)
    assert getter.submit(live)

    assert getter.cancel_prefetch_work("live pressure") == 1

    assert prefetch.cancelled is True
    assert live.cancelled is False
    assert getter.queue_depths() == {"live": 1, "prefetch": 0}


def test_strict_target_disables_live_lower_zoom_fallback(monkeypatch):
    monkeypatch.setattr(
        getortho.CFG.autoortho,
        "prefetch_quality_mode",
        "strict_target",
        raising=False,
    )
    tile = getortho.Tile.__new__(getortho.Tile)
    assert tile._get_fallback_level() == 0
    assert tile.get_fallback_level() == 0


def test_predictive_builder_rejects_degraded_target_data():
    ready = FakeChunk("ready")
    ready.data = b"exact"
    ready.ready.set()
    missing = FakeChunk("missing")
    missing.ready.set()

    class FakeTile:
        id = "degraded"
        max_zoom = 17
        chunks = {17: [ready, missing]}

    builder = getortho.BackgroundDDSBuilder(None)
    assert builder.submit(FakeTile()) is False
    assert builder.queue_size == 0


def test_predictive_builder_accepts_complete_exact_target_data():
    chunks = [FakeChunk(f"ready-{index}") for index in range(2)]
    for chunk in chunks:
        chunk.data = b"exact"
        chunk.ready.set()

    class FakeTile:
        id = "exact"
        max_zoom = 17

        def __init__(self, exact_chunks):
            self.chunks = {17: exact_chunks}

    builder = getortho.BackgroundDDSBuilder(None)
    try:
        assert builder.submit(FakeTile(chunks)) is True
        assert builder.queue_size == 1
    finally:
        builder.stop()


def test_coordinator_exact_build_is_admitted_before_full_grid_materialization():
    class SparseGrid:
        logical_length = 4

        @staticmethod
        def materialized():
            return ()

    class FakeTile:
        id = "exact-from-cache"
        max_zoom = 17
        chunks = {17: SparseGrid()}

    builder = getortho.BackgroundDDSBuilder(None)
    assert builder.submit(FakeTile()) is False
    assert builder.submit(FakeTile(), exact_target=True) is True
    assert builder.queue_size == 1
    builder.stop()


def test_predictive_builder_parks_memory_without_executor_work():
    class Grid:
        logical_length = 128

    class Tile:
        max_zoom = 17

        def __init__(self, tile_id):
            self.id = tile_id
            self.chunks = {17: Grid()}

    builder = getortho.BackgroundDDSBuilder(None)
    builder._byte_budget = 64 * 1024 * 1024
    try:
        assert builder.submit(Tile("one"), exact_target=True)
        assert builder.submit(Tile("two"), exact_target=True)
        assert builder.submit(Tile("three"), exact_target=True)
        assert builder._requests["three"].state == (
            getortho._DDSBuildState.WAITING_FOR_MEMORY
        )
        assert builder._active_builds == 0
        assert builder.queue_size == 3
    finally:
        builder.stop()


def test_predictive_builder_parks_once_during_live_pressure():
    class Grid:
        logical_length = 1

        @staticmethod
        def ensure_all():
            return []

    class Tile:
        id = "pressure"
        max_zoom = 17
        chunks = {17: Grid()}
        _closed = False
        _is_live = False
        _predictive_complete_at = None

        @staticmethod
        def _clear_mm0_promotion_pin():
            return None

    builder = getortho.BackgroundDDSBuilder(None, build_interval_sec=0.01)
    for _ in range(6):
        getortho.live_pressure_controller.live_read_start()
    try:
        builder.start()
        assert builder.submit(Tile(), exact_target=True)
        deadline = time.monotonic() + 1.0
        while not builder._waiting_live and time.monotonic() < deadline:
            time.sleep(0.005)
        assert list(builder._waiting_live) == ["pressure"]
        assert builder._active_builds == 0
        assert builder._queue.qsize() == 0
    finally:
        builder.stop()
        for _ in range(6):
            getortho.live_pressure_controller.live_read_end()


def _live_reads_pause_prefetch(monkeypatch):
    """These tests pin the controller's mechanics with live reads counting as
    network pressure, the behavior of ``prefetch_during_live_reads = False``."""
    original = getortho.streaming_options.flag
    monkeypatch.setattr(
        getortho.streaming_options,
        "flag",
        lambda name: False if name == "prefetch_during_live_reads" else original(name),
    )


def test_imminent_background_share_is_bounded_and_refilled(monkeypatch):
    _live_reads_pause_prefetch(monkeypatch)
    controller = getortho.LivePressureController(
        imminent_share=0.10,
        token_capacity=2,
    )
    controller.live_read_start()
    try:
        assert controller.allow_imminent(consume=True)
        assert controller.allow_imminent(consume=True)
        assert not controller.allow_imminent(consume=True)
        for _ in range(10):
            controller.note_provider_completion()
        assert controller.imminent_tokens() == 1
        assert controller.allow_imminent(consume=True)
        assert not controller.allow_imminent(consume=True)
    finally:
        controller.live_read_end()


def test_imminent_prefetch_keeps_a_share_of_the_slots_under_live_downloads(monkeypatch):
    original = getortho.streaming_options.number
    share = {"value": 0.25}
    monkeypatch.setattr(
        getortho.streaming_options, "number",
        lambda name: share["value"] if name == "prefetch_live_share" else original(name),
    )
    controller = getortho.LivePressureController(token_capacity=1)
    controller.update_download_pressure(True, prefetch_in_flight=0, slots=64)
    assert controller.is_under_pressure("network")
    # Below 16 of 64 slots: allowed, and no token is spent on it.
    for used in (0, 10, 15):
        controller.update_download_pressure(True, prefetch_in_flight=used)
        assert controller.allow_imminent(consume=True)
    assert controller.imminent_tokens() == 1
    # The share is used up: by tokens, as before.
    controller.update_download_pressure(True, prefetch_in_flight=16)
    assert controller.allow_imminent(consume=True)
    assert not controller.allow_imminent(consume=True)
    # The setting is bounded: half the slots at most.
    share["value"] = 5.0
    controller.update_download_pressure(True, prefetch_in_flight=31)
    assert controller.allow_imminent()
    controller.update_download_pressure(True, prefetch_in_flight=32)
    assert not controller.allow_imminent()


def test_build_pressure_hysteresis_clears_while_network_remains_live(monkeypatch):
    _live_reads_pause_prefetch(monkeypatch)
    controller = getortho.LivePressureController(
        build_threshold=2,
        clearance_hysteresis=0.25,
    )
    stop = threading.Event()
    completed = threading.Event()
    controller.live_read_start()
    controller.live_read_start()
    waiter = threading.Thread(
        target=lambda: (
            controller.wait_until_clear(stop, kind="build"),
            completed.set(),
        )
    )
    waiter.start()
    controller.live_read_end()
    try:
        assert completed.wait(0.6)
        assert controller.is_under_pressure("network")
        assert not controller.is_under_pressure("build")
    finally:
        stop.set()
        controller.notify_state_change()
        controller.live_read_end()
        waiter.join(1.0)


def test_dsf_prefetch_reports_pressure_without_advancing_cursor(monkeypatch):
    class RejectingCoordinator:
        max_candidates = 2

        @staticmethod
        def make_key(*args):
            return args

        @staticmethod
        def publish(*args, **kwargs):
            return False

        @staticmethod
        def is_known(key):
            return False

    monkeypatch.setattr(
        getortho, "is_prefetch_runtime_allowed", lambda: True
    )
    monkeypatch.setattr(
        getortho,
        "get_tiles_for_dsf",
        lambda path: [(1, 2, "BI", 17), (3, 4, "BI", 17)],
    )
    monkeypatch.setattr(
        getortho, "prefetch_coordinator", RejectingCoordinator()
    )
    monkeypatch.setattr(
        getortho.spatial_prefetcher,
        "_tile_cacher",
        SimpleNamespace(
            _get_target_zoom_level=lambda zoom, row, col: zoom
        ),
    )
    monkeypatch.setattr(
        getortho.spatial_prefetcher,
        "_get_maptype_filter",
        lambda: None,
    )

    result = getortho.prefetch_dsf("/tmp/+00+000.dsf")

    assert result == {
        "submitted": 0,
        "complete": False,
        "pressure": True,
        "cursor": 0,
    }


def test_dsf_prefetch_reports_runtime_pressure_as_deferred(monkeypatch):
    monkeypatch.setattr(
        getortho, "is_prefetch_runtime_allowed", lambda: False
    )

    assert getortho.prefetch_dsf("/tmp/+00+000.dsf", cursor=7) == {
        "submitted": 0,
        "complete": False,
        "pressure": True,
        "cursor": 7,
    }


def _live_tile(*grids):
    tile = getortho.Tile.__new__(getortho.Tile)
    tile.id = "live"
    tile._is_live = False
    tile._lock = threading.RLock()
    tile._read_band = None
    tile._live_transition_event = threading.Event()
    tile.chunks = dict(enumerate(grids))
    return tile


@pytest.mark.parametrize("active", [False, True])
def test_live_transition_updates_only_own_downloads_and_coalesced_owner(
    monkeypatch, active,
):
    monkeypatch.setattr(getortho, "_prefetch_allowed_for", lambda obj: True)
    monkeypatch.setattr(getortho, "prefetch_coordinator", None)
    getter = getortho.ChunkGetter(0)
    monkeypatch.setattr(getortho, "chunk_getter", getter)
    owner, waiter, nearby, unrelated = [
        FakeChunk(k, prefetch=True, priority=100)
        for k in ("shared", "shared", "nearby", "other")
    ]
    for chunk in (owner, waiter, nearby, unrelated):
        assert getter.submit(chunk)
    if active:
        assert getter.prefetch_queue.remove(owner.chunk_id)
        owner.in_queue, owner.in_flight = False, True
        owner._broker_request_id = "in-progress"

    sent = []

    def promote(obj, priority):
        assert not getter._queued_lock.locked()
        sent.append((obj, priority))

    monkeypatch.setattr(getter, "_async_stage", SimpleNamespace(promote=promote))
    tile = _live_tile([waiter], [nearby, waiter])
    tile.mark_live()
    tile.mark_live()
    assert tile._live_transition_event.is_set()
    assert sent == [(owner, 0), (nearby, 0)]
    assert not owner.prefetch and not waiter.prefetch and not nearby.prefetch
    assert unrelated.prefetch and unrelated.priority == 100
    assert getter.queue_depths() == {"live": 1 if active else 2, "prefetch": 1}
    if active:
        assert owner._broker_request_id == "in-progress"
        owner.data = b"original"
        owner.ready.set()
        getter._settle_chunk(owner, True)
        assert waiter.ready.is_set() and waiter.data == owner.data


def test_live_transition_skips_reused_id_and_preserves_higher_priority(monkeypatch):
    monkeypatch.setattr(getortho, "_prefetch_allowed_for", lambda obj: True)
    monkeypatch.setattr(getortho, "prefetch_coordinator", None)
    getter = getortho.ChunkGetter(0)
    monkeypatch.setattr(getortho, "chunk_getter", getter)
    stale = FakeChunk("reused", prefetch=True, priority=100)
    stale.in_queue = True
    new = FakeChunk("reused", prefetch=True, priority=100)
    urgent = FakeChunk("urgent", priority=-1)
    assert getter.submit(new)
    assert getter.submit(urgent)
    sent = []
    monkeypatch.setattr(getter, "_async_stage", SimpleNamespace(
        promote=lambda c, p: sent.append((c, p)),
    ))
    _live_tile([stale, urgent]).mark_live()
    assert sent == [(urgent, -1)]
    assert getter.prefetch_queue.get_nowait()[0] is new
    assert new.prefetch and new.priority == 100


def test_mark_live_checks_coordinator_even_when_tile_is_already_live(
    monkeypatch,
):
    promoted = []
    monkeypatch.setattr(
        getortho,
        "prefetch_coordinator",
        SimpleNamespace(promote_tile=lambda tile: promoted.append(tile)),
    )
    tile = getortho.Tile.__new__(getortho.Tile)
    tile._is_live = True

    tile.mark_live()

    assert promoted == [tile]


def _parent_state(**overrides):
    state = {
        "connected": True, "data_valid": True, "has_ever_connected": True,
        "lat": 20.5, "lon": -99.5, "alt": 1000.0, "hdg": 90.0, "spd": 80.0,
        "local_time_sec": 36000.0, "pressure_alt": 5000.0, "sun_pitch": 20.0,
        "timestamp": getortho.time.time(),
    }
    state.update(overrides)
    return state


def test_worker_says_why_it_has_no_flight_position(monkeypatch, caplog):
    """Each reason the parent's flight state cannot be used is counted
    (flight_state_<reason>) and logged, once a minute while it lasts."""
    bumps = []
    monkeypatch.setattr(getortho, "bump", lambda name, n=1: bumps.append(name))
    monkeypatch.setattr(getortho.datareftracker, "running", False)
    monkeypatch.setattr(getortho, "_flight_state_reason", None)
    monkeypatch.setattr(getortho, "_flight_state_reason_logged_at", 0.0)
    current = {"state": None}
    monkeypatch.setattr(
        getortho, "get_stat",
        lambda key: current["state"] if key == "flight_state" else 0,
    )

    def sync(state):
        current["state"] = state
        monkeypatch.setattr(getortho, "_shared_flight_state_last_poll", 0.0)
        return getortho._sync_shared_flight_state()

    caplog.set_level("INFO", logger=getortho.log.name)
    assert sync(None) is False
    assert sync(_parent_state(timestamp=getortho.time.time() - 30)) is False
    assert sync(_parent_state(connected=False)) is False
    assert sync(_parent_state(data_valid=False)) is False
    assert sync(_parent_state()) is True
    assert bumps == [
        "flight_state_missing", "flight_state_stale",
        "flight_state_not_connected", "flight_state_invalid",
    ]
    text = caplog.text
    assert "No flight position from the parent: missing" in text
    assert "No flight position from the parent: stale (age 30" in text
    assert "available again" in text

    # The same reason again within a minute: counted, not logged again.
    caplog.clear()
    getortho._note_flight_state("stale", None, now=getortho._flight_state_reason_logged_at)
    getortho._note_flight_state("stale", None, now=getortho._flight_state_reason_logged_at + 1)
    assert caplog.text.count("No flight position") == 1
    assert bumps[-2:] == ["flight_state_stale", "flight_state_stale"]


@pytest.mark.parametrize("active", [False, True])
def test_next_row_raises_only_existing_owner_then_live_waiter_inherits(monkeypatch, active):
    monkeypatch.setattr(getortho, "_imminent_promotion", True)
    monkeypatch.setattr(getortho, "_prefetch_allowed_for", lambda obj: True)
    getter = getortho.ChunkGetter(0)
    grid = SimpleNamespace(col=10, row=20, zoom=17, width=3, height=10,
                           closed=False, maptype="BI")
    owner = FakeChunk("10_21_17_BI", prefetch=True, priority=100)
    cancelled = FakeChunk("11_21_17_BI", prefetch=True, priority=100)
    far = FakeChunk("10_22_17_BI", prefetch=True, priority=100)
    waiter = FakeChunk(owner.chunk_id, prefetch=True, priority=100)
    for chunk in (owner, cancelled, far, waiter):
        assert getter.submit(chunk)
    cancelled.cancelled = True
    calls = []
    if active:
        assert getter.prefetch_queue.remove(owner.chunk_id)
        owner.in_queue, owner.in_flight = False, True
        owner._broker_request_id = "original"
    stage = SimpleNamespace(promote=lambda c, p: calls.append((c, p)) or active)
    monkeypatch.setattr(getter, "_async_stage", stage)
    assert getter.promote_next_row(grid, 1) == 1
    assert getter.promote_next_row(grid, 1) == 0
    assert getter.promote(waiter, 0)
    assert calls == [(owner, 1), (owner, 0)]
    assert far.priority == cancelled.priority == 100
    assert getter._queued_chunk_waiters[owner.chunk_id] == [waiter]
    assert getter.queue_depths() == {"live": int(not active), "prefetch": 2}
    owner.data = b"late JPEG"
    owner.ready.set()
    getter._settle_chunk(owner, True)
    assert waiter.ready.is_set() and waiter.data == owner.data
    assert getter.promote_next_row(grid, 1) == 0
    assert not getter._queued_chunk_waiters
