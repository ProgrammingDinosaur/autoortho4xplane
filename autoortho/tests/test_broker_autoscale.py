"""Performance plan, item 5: download brokers started and retired with the load."""

import threading
import time

import pytest

from autoortho.http2_broker import BrokerAutoscaler, BrokerGroup, MultiBrokerClient


class FakeBroker:
    count = 0

    def __init__(self, entries=0):
        FakeBroker.count += 1
        self.n = FakeBroker.count
        self.entries = entries
        self.started = False
        self.stopped = False
        self.configured = []

    def start(self):
        self.started = True

    def stop(self, timeout=5.0):
        self.stopped = True

    def client_environment(self):
        return {
            "AO_HTTP2_BROKER_ADDR": f"tcp://127.0.0.1:{9000 + self.n}",
            "AO_HTTP2_BROKER_TOKEN": f"t{self.n}",
        }

    def server_stats(self, timeout=5.0):
        return {"entries": self.entries}

    def configure(self, **kwargs):
        self.configured.append(kwargs)
        return True

    @property
    def pid(self):
        return 100 + self.n


def _group(published, max_brokers=4, entries=0, routing_settle_s=0.0):
    created = []

    def factory():
        broker = FakeBroker(entries=entries)
        created.append(broker)
        return broker

    group = BrokerGroup(
        [FakeBroker(entries=entries)],
        factory=factory,
        max_brokers=max_brokers,
        publish=published.append,
        routing_settle_s=routing_settle_s,
    )
    group.start()
    return group, created


def test_group_grows_to_its_maximum_and_publishes_each_change():
    published = []
    group, created = _group(published, max_brokers=2)
    assert group.client_environment()["AO_HTTP2_BROKER_DYNAMIC"] == "1"
    assert group.add_broker()
    assert not group.add_broker()  # at the maximum
    assert len(group.brokers) == 2 and created[0].started
    assert published[-1]["addresses"] == [
        b.client_environment()["AO_HTTP2_BROKER_ADDR"] for b in group.brokers
    ]


def test_rate_is_shared_again_after_scaling():
    published = []
    group, created = _group(published)
    group.configure(max_bytes_per_second=1000.0)
    group.add_broker()
    assert created[0].configured[-1]["max_bytes_per_second"] == 500.0


def test_retire_drains_first_and_never_stops_the_first_broker():
    published = []
    group, created = _group(published)
    group.add_broker()
    extra = created[0]
    extra.entries = 3

    def empty_later():
        time.sleep(0.3)
        extra.entries = 0

    threading.Thread(target=empty_later).start()
    started = time.monotonic()
    assert group.retire_broker(poll=0.05)
    assert time.monotonic() - started >= 0.25  # waited for its requests
    # Marked draining before it was stopped.
    address = extra.client_environment()["AO_HTTP2_BROKER_ADDR"]
    assert any(address in table["draining"] for table in published)
    assert extra.stopped
    assert address not in published[-1]["addresses"]
    assert not group.retire_broker()  # one broker always stays


def test_autoscaler_adds_after_sustained_pressure_and_retires_after_calm():
    published = []
    group, _created = _group(published)
    now = [0.0]
    scaler = BrokerAutoscaler(group, clock=lambda: now[0], calm_seconds=300.0)
    assert scaler.tick(pressured=True) is None
    now[0] += 1.0
    assert scaler.tick(pressured=True) is None
    now[0] += 1.0
    assert scaler.tick(pressured=True) == "add"
    assert len(group.brokers) == 2
    now[0] += 100.0
    assert scaler.tick(pressured=False) is None
    now[0] += 250.0
    assert scaler.tick(pressured=False) == "retire"


def test_pressure_starts_a_second_broker_within_three_seconds():
    published = []
    group, _created = _group(published, entries=100)
    scaler = BrokerAutoscaler(group, interval=0.2)
    scaler.start()
    try:
        deadline = time.monotonic() + 3.0
        while len(group.brokers) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(group.brokers) >= 2
    finally:
        scaler.stop()


# --------------------------------------------------------------- the workers


class FakeClient:
    def __init__(self, address):
        self.address = address
        self.stopped = False
        self.requests = []

    def get(self, url, headers=None, request_id=None, **kwargs):
        self.requests.append(url)
        return self.address

    def stop(self, timeout=5.0):
        self.stopped = True

    def pending_count(self):
        return 0


def test_client_follows_the_routing_table():
    first = FakeClient("a")
    connected = {}

    def connector(address, token):
        connected[address] = FakeClient(address)
        return connected[address]

    client = MultiBrokerClient([first], addresses=["a"], connector=connector)
    assert client.apply_routing({"generation": 1, "addresses": ["a", "b"], "tokens": ["x", "y"], "draining": []})
    urls = [f"https://t/{i}" for i in range(200)]
    owners = {client.get(url) for url in urls}
    assert owners == {"a", "b"}

    # b drains: no new request goes to it, it stays connected.
    client.apply_routing({"generation": 2, "addresses": ["a", "b"], "tokens": ["x", "y"], "draining": ["b"]})
    before = len(connected["b"].requests)
    assert {client.get(url) for url in urls} == {"a"}
    assert len(connected["b"].requests) == before
    assert not connected["b"].stopped

    # b is gone: its connection closes.
    client.apply_routing({"generation": 3, "addresses": ["a"], "tokens": ["x"], "draining": []})
    assert connected["b"].stopped
    # The same generation again changes nothing.
    assert not client.apply_routing({"generation": 3, "addresses": ["a"], "tokens": ["x"], "draining": []})


def test_client_watch_polls_the_table():
    tables = [{"generation": 1, "addresses": ["a", "b"], "tokens": ["x", "y"], "draining": []}]
    client = MultiBrokerClient(
        [FakeClient("a")], addresses=["a"], connector=lambda a, t: FakeClient(a)
    )
    client.watch_routing(lambda: tables[-1], interval=0.05)
    deadline = time.monotonic() + 2
    while len(client.clients) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    client.stop()
    assert len(client.clients) == 2


# ---------------------------------------------- brokers ready for the burst
# (OrthoStreamXP gap plan, round 3, item 2)

from autoortho.http2_broker import (  # noqa: E402
    BrokerShutdownError,
    BrokerTimeoutError,
    LoadingWatch,
)


class Opens:
    def __init__(self):
        self.n = 0

    def __call__(self):
        return self.n


def _watch(position=None, **kwargs):
    now = [0.0]
    opens = Opens()
    valid = [False] if position is None else position
    kwargs.setdefault("hold_seconds", 180.0)
    watch = LoadingWatch(opens, lambda: valid[0], clock=lambda: now[0], **kwargs)
    return watch, opens, valid, now


def test_the_first_load_begins_at_the_first_dsf_open_before_any_position():
    watch, opens, valid, now = _watch()
    assert not watch()  # nothing opened yet
    opens.n = 1
    assert watch()
    assert watch.reason == "first_load" and watch.loads == {"first_load": 1}
    now[0] += 100.0
    opens.n = 12  # more DSFs of the same load: no new one
    assert watch()
    now[0] += 79.0
    assert watch()
    now[0] += 2.0  # 181 s after it began: over
    assert not watch()
    assert watch.loads == {"first_load": 1}
    # A single DSF open later, still with no position: no second first load.
    opens.n = 13
    now[0] += 1.0
    assert not watch()


def test_a_valid_position_ends_the_load_and_the_first_start():
    watch, opens, valid, now = _watch()
    opens.n = 4
    assert watch()
    now[0] += 30.0
    valid[0] = True  # the flight began
    assert not watch()
    # In flight DSF opens never load, whatever the speed (a slow helicopter
    # or one hovering is in flight too).
    for _ in range(5):
        now[0] += 1.0
        opens.n += 3
        assert not watch()
    assert watch.loads == {"first_load": 1}


def test_a_position_valid_from_the_start_never_loads():
    watch, opens, valid, now = _watch(position=[True])
    opens.n = 20  # AutoOrtho started in flight: a burst, but a position
    assert not watch()
    assert watch.loads == {}


def test_a_short_feed_drop_in_flight_is_not_a_load():
    watch, opens, valid, now = _watch(position=[True])
    assert not watch()
    valid[0] = False  # X-Plane stalled while it loads a row of DSFs
    opens.n = 3
    now[0] += 1.0
    assert not watch()
    now[0] += 1.0
    opens.n = 6  # 6 within 20 s: under the burst
    assert not watch()
    assert watch.loads == {}


def test_a_burst_with_no_position_is_a_reload():
    watch, opens, valid, now = _watch(position=[True])
    assert not watch()
    valid[0] = False  # a new flight: the feed went silent
    for _ in range(4):
        now[0] += 2.0
        opens.n += 2
        loading = watch()
    assert loading and watch.reason == "reload"
    assert watch.loads == {"reload": 1}
    # More opens of the same load start no other.
    now[0] += 5.0
    opens.n += 10
    assert watch()
    assert watch.loads == {"reload": 1}
    valid[0] = True
    assert not watch()
    # A burst spread wider than the window is no reload.
    valid[0] = False
    for _ in range(8):
        now[0] += 6.0
        opens.n += 1
        assert not watch()
    assert watch.loads == {"reload": 1}


def test_with_no_feed_a_burst_after_the_first_load_is_a_reload():
    watch, opens, valid, now = _watch()
    opens.n = 1
    assert watch()
    now[0] += 200.0
    assert not watch()  # the first load is over
    opens.n += 8  # a new flight loads (no feed to say so)
    assert watch()
    assert watch.loads == {"first_load": 1, "reload": 1}


def test_loading_survives_counters_that_start_again_and_errors():
    watch, opens, valid, now = _watch(position=None)
    opens.n = 10
    assert watch()
    now[0] += 200.0
    opens.n = 2  # the store started again: 2 new opens, no burst
    assert not watch()

    def broken():
        raise RuntimeError("no store")

    assert not LoadingWatch(broken, clock=lambda: now[0])()
    opens2 = Opens()
    bad_position = LoadingWatch(opens2, lambda: 1 / 0, clock=lambda: now[0])
    opens2.n = 4
    assert bad_position()  # a position that fails is no position
    no_feed = LoadingWatch(Opens(), None, clock=lambda: now[0])
    assert not no_feed.valid_position()


def test_the_brokers_start_one_a_round_while_loading_and_retire_after():
    published = []
    group, _created = _group(published, max_brokers=4)
    now = [0.0]
    counted = []
    scaler = BrokerAutoscaler(
        group, clock=lambda: now[0], calm_seconds=300.0,
        metric=lambda name, n: counted.append(name),
    )
    assert scaler.tick(pressured=False, loading=True) == "add"
    now[0] += 1.0
    assert scaler.tick(pressured=False, loading=True) == "add"
    now[0] += 1.0
    assert scaler.tick(pressured=False, loading=True) == "add"
    assert len(group.brokers) == 4
    now[0] += 1.0
    assert scaler.tick(pressured=False, loading=True) is None  # at the maximum
    assert scaler.prestarted == 3
    assert counted == ["broker_prestart_load"] + ["broker_prestarted"] * 3
    # A long load: nothing retires while it lasts.
    now[0] += 1000.0
    assert scaler.tick(pressured=False, loading=True) is None
    assert len(group.brokers) == 4
    # Calm counts from the end of the load.
    now[0] += 299.0
    assert scaler.tick(pressured=False, loading=False) is None
    now[0] += 2.0
    assert scaler.tick(pressured=False, loading=False) == "retire"


def test_the_loading_check_is_asked_each_round():
    published = []
    group, _created = _group(published, max_brokers=2)
    calls = []

    def loading():
        calls.append(1)
        return True

    scaler = BrokerAutoscaler(group, loading=loading)
    assert scaler.tick(pressured=False) == "add"
    assert calls
    # Without one, nothing starts but pressure.
    group2, _ = _group([], max_brokers=2)
    plain = BrokerAutoscaler(group2)
    assert plain.tick(pressured=False) is None
    assert len(group2.brokers) == 1

    def failing():
        raise RuntimeError("no state")

    group3, _ = _group([], max_brokers=2)
    assert BrokerAutoscaler(group3, loading=failing).tick(pressured=False) is None


class SlowBroker(FakeBroker):
    def __init__(self, error):
        super().__init__()
        self.error = error

    def server_stats(self, timeout=5.0):
        raise self.error


def _group_with(broker, max_brokers=2):
    group = BrokerGroup(
        [broker], factory=lambda: FakeBroker(), max_brokers=max_brokers, publish=lambda t: None,
    )
    group.start()
    return group


def test_a_stats_call_that_times_out_is_pressure():
    counted = []
    group = _group_with(SlowBroker(BrokerTimeoutError("late")))
    scaler = BrokerAutoscaler(
        group, timeout_is_pressure=True, metric=lambda name, n: counted.append(name)
    )
    assert scaler.pressured() is True
    assert scaler.stats_timeouts == 1
    assert counted == ["broker_stats_timeouts"]


def test_a_stats_timeout_as_calm_with_the_switch_off(monkeypatch):
    group = _group_with(SlowBroker(BrokerTimeoutError("late")))
    scaler = BrokerAutoscaler(group, timeout_is_pressure=False)
    assert scaler.pressured() is False
    assert scaler.stats_timeouts == 1
    monkeypatch.setenv("AO_BROKER_STATS_TIMEOUT_PRESSURE", "0")
    assert BrokerAutoscaler(group).timeout_is_pressure is False
    monkeypatch.delenv("AO_BROKER_STATS_TIMEOUT_PRESSURE")
    assert BrokerAutoscaler(group).timeout_is_pressure is True


def test_a_stopped_broker_is_not_pressure():
    group = _group_with(SlowBroker(BrokerShutdownError("stopped")))
    scaler = BrokerAutoscaler(group, timeout_is_pressure=True)
    assert scaler.pressured() is False
    assert scaler.stats_timeouts == 0


# ---------------------------------------------- bounded-load routing


class LoadedClient(FakeClient):
    def __init__(self, address, pending=0):
        super().__init__(address)
        self.pending = pending

    def pending_count(self):
        return self.pending


def _clients(*pending, balanced=True):
    clients = [LoadedClient(chr(ord("a") + i), p) for i, p in enumerate(pending)]
    multi = MultiBrokerClient(clients, addresses=[c.address for c in clients], balanced=balanced)
    return multi, clients


def _home_of(multi, url):
    import zlib

    return multi._clients[zlib.crc32(url.encode()) % len(multi._clients)]


def test_a_url_goes_home_while_the_load_is_even():
    multi, clients = _clients(80, 80, 80, 80)
    urls = [f"https://t/{i}" for i in range(100)]
    assert all(multi._client_for(u) is _home_of(multi, u) for u in urls)
    assert multi.routed_away == 0
    # And at a low load whatever the spread.
    multi, clients = _clients(8, 0, 0, 0)
    assert all(multi._client_for(u) is _home_of(multi, u) for u in urls)


def test_a_loaded_home_sends_the_url_to_the_least_loaded_broker():
    counted = []
    multi, clients = _clients(0, 0, 0, 0)
    multi.metric = lambda name, n: counted.append(name)
    url = "https://t/1"
    home = _home_of(multi, url)
    home.pending = 120
    others = [c for c in clients if c is not home]
    others[0].pending, others[1].pending, others[2].pending = 70, 40, 90
    assert multi._client_for(url) is others[1]
    assert multi.routed_away == 1
    assert counted == ["broker_routed_away"]
    # The bound is 1.1 times the mean after this request.
    for client in clients:
        client.pending = 80
    home.pending = 97  # bound (97 + 240 + 1) / 4 * 1.1 = 92.95
    assert multi._client_for(url) is not home
    home.pending = 92  # bound 91.58
    assert multi._client_for(url) is not home
    home.pending = 88  # bound 90.48
    assert multi._client_for(url) is home
    assert multi.routed_away == 3


def test_routing_by_hash_alone_with_the_switch_off(monkeypatch):
    multi, clients = _clients(500, 0, 0, 0, balanced=False)
    urls = [f"https://t/{i}" for i in range(50)]
    assert all(multi._client_for(u) is _home_of(multi, u) for u in urls)
    monkeypatch.setenv("AO_BROKER_BALANCED_ROUTING", "0")
    assert MultiBrokerClient([LoadedClient("a")]).balanced is False
    monkeypatch.delenv("AO_BROKER_BALANCED_ROUTING")
    assert MultiBrokerClient([LoadedClient("a")]).balanced is True


def test_routing_spreads_a_skewed_burst():
    # A burst whose URLs all hash to one broker: bounded loads spread it,
    # the hash alone does not.
    multi, clients = _clients(0, 0, 0, 0)
    target = clients[0]
    urls = [u for u in (f"https://t/{i}" for i in range(4000)) if _home_of(multi, u) is target][:320]
    for url in urls:
        multi._client_for(url).pending += 1
    # The home stops at the bound (1.1 times the mean of 80), the rest
    # share the remainder evenly.
    assert target.pending <= 90
    assert min(c.pending for c in clients) >= 76
    plain, plain_clients = _clients(0, 0, 0, 0, balanced=False)
    for url in urls:
        plain._client_for(url).pending += 1
    assert max(c.pending for c in plain_clients) == 320


def test_a_failing_load_count_routes_home():
    class Broken(LoadedClient):
        def pending_count(self):
            raise RuntimeError("gone")

    clients = [Broken("a"), LoadedClient("b")]
    multi = MultiBrokerClient(clients, addresses=["a", "b"], balanced=True)
    for i in range(20):
        url = f"https://t/{i}"
        assert multi._client_for(url) is _home_of(multi, url)


# ---------------------------------------------- the parent's wiring


def test_the_parent_builds_the_loading_watch():
    from autoortho import autoortho as mod

    watch = mod._broker_loading_watch({})
    assert watch is not None and watch.hold_seconds == 180.0
    assert mod._broker_loading_watch({"AO_BROKER_PRESTART": "0"}) is None
    held = mod._broker_loading_watch({"AO_BROKER_PRESTART_HOLD_S": "60"})
    assert held.hold_seconds == 60.0
    assert mod._broker_loading_watch({"AO_BROKER_PRESTART_HOLD_S": "x"}).hold_seconds == 180.0



def test_the_parent_watch_reads_the_feeds_position(monkeypatch):
    from autoortho import autoortho as mod
    from autoortho.datareftrack import dt

    watch = mod._broker_loading_watch({})
    monkeypatch.setattr(dt, "connected", True)
    monkeypatch.setattr(dt, "data_valid", True)
    assert watch.valid_position() is True
    monkeypatch.setattr(dt, "data_valid", False)
    assert watch.valid_position() is False
    monkeypatch.setattr(dt, "data_valid", True)
    monkeypatch.setattr(dt, "connected", False)
    assert watch.valid_position() is False


# ------------------------------------- review fixes (2026-12-15), items 1-5

from autoortho.http2_broker import (  # noqa: E402
    BrokerQueueTimeoutError,
    BrokerRetiredError,
    _ClientDispatcher,
)


# Item 1: retiring a broker never cascades into the other brokers.


class TimedBroker(FakeBroker):
    def __init__(self, entries=0):
        super().__init__(entries)
        self.asked_at = []

    def server_stats(self, timeout=5.0):
        self.asked_at.append(time.monotonic())
        return super().server_stats(timeout)


def test_retire_waits_two_routing_polls_after_draining_before_it_drains():
    published = []
    extra = TimedBroker()
    group = BrokerGroup(
        [FakeBroker()], factory=lambda: extra, max_brokers=2,
        publish=lambda table: published.append((time.monotonic(), table)),
        routing_settle_s=0.3,
    )
    group.start()
    assert group.add_broker()
    address = extra.client_environment()["AO_HTTP2_BROKER_ADDR"]
    assert group.retire_broker(poll=0.05)
    drained_at = next(at for at, table in published if address in table["draining"])
    # Its first "how many do you hold" came after the workers saw it draining.
    assert extra.asked_at and extra.asked_at[0] - drained_at >= 0.29
    removed_at = next(at for at, table in published if address not in table["addresses"] and at > drained_at)
    assert removed_at - drained_at >= 0.29 and extra.stopped


def test_retirement_rechecks_deadline_after_an_early_timer_tick(monkeypatch):
    extra = TimedBroker()
    group = BrokerGroup([FakeBroker()], factory=lambda: extra, max_brokers=2,
                        routing_settle_s=0.3)
    group.start()
    assert group.add_broker()
    now = [0.0]
    waits = []

    def early_once(seconds):
        waits.append(seconds)
        now[0] += seconds - (0.015 if len(waits) == 1 else 0)
        return False

    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(group._stop_event, "wait", early_once)
    assert group.retire_broker()
    assert waits == pytest.approx([0.3, 0.015])
    assert extra.asked_at == pytest.approx([0.3])


def test_the_default_settle_is_two_worker_polls():
    from autoortho import http2_broker

    assert http2_broker.ROUTING_SETTLE_S == pytest.approx(2.5)
    group = BrokerGroup([FakeBroker()])
    assert group.routing_settle_s == pytest.approx(2.5)


def test_stopping_the_group_ends_a_retire_that_waits():
    group = BrokerGroup(
        [FakeBroker()], factory=FakeBroker, max_brokers=2,
        publish=lambda table: None, routing_settle_s=30.0,
    )
    group.start()
    group.add_broker()
    extra = group.brokers[-1]
    retired = []
    thread = threading.Thread(target=lambda: retired.append(group.retire_broker()))
    thread.start()
    time.sleep(0.1)
    started = time.monotonic()
    group.stop()
    thread.join(5.0)
    assert not thread.is_alive() and time.monotonic() - started < 5.0
    assert retired == [True] and extra.stopped


def _dispatcher():
    return _ClientDispatcher(
        ctx=None,
        address="inproc://ao-test",
        cancel_factory=lambda rid: {"type": "CANCEL", "id": rid},
        max_pending=8,
        reserved_live_slots=0,
        live_priority_threshold=10,
        max_request_bytes=1 << 20,
    )


def _submit(dispatcher, request_id):
    return dispatcher.submit(
        {"type": "REQUEST", "id": request_id},
        priority=0,
        deadline=time.monotonic() + 60.0,
        network_timeout=30.0,
    )


def test_a_retired_clients_requests_settle_as_retryable():
    dispatcher = _dispatcher()
    future = _submit(dispatcher, "r1")
    dispatcher.mark_retiring()
    dispatcher.stop(timeout=0.1)
    error = future.exception(timeout=1.0)
    assert isinstance(error, BrokerRetiredError)
    assert isinstance(error, BrokerQueueTimeoutError)  # retried, not a shutdown
    assert not isinstance(error, BrokerShutdownError)
    # And one sent after it stopped.
    with pytest.raises(BrokerRetiredError):
        _submit(dispatcher, "r2")


def test_a_client_that_is_not_retiring_still_shuts_down():
    dispatcher = _dispatcher()
    future = _submit(dispatcher, "r1")
    dispatcher.stop(timeout=0.1)
    assert isinstance(future.exception(timeout=1.0), BrokerShutdownError)


def test_a_retired_brokers_shutdown_reply_is_retryable():
    dispatcher = _dispatcher()
    future = _submit(dispatcher, "r1")
    dispatcher.mark_retiring()
    dispatcher._handle_reply({
        "type": "ERROR", "id": "r1",
        "error": {"type": "BrokerShutdownError", "message": "broker is shutting down"},
    })
    assert isinstance(future.exception(timeout=1.0), BrokerRetiredError)
    # Not retiring: the server's shutdown stays a shutdown.
    other = _dispatcher()
    future = _submit(other, "r2")
    other._handle_reply({
        "type": "ERROR", "id": "r2",
        "error": {"type": "BrokerShutdownError", "message": "broker is shutting down"},
    })
    assert isinstance(future.exception(timeout=1.0), BrokerShutdownError)
    other.stop(timeout=0.1)
    dispatcher.stop(timeout=0.1)


class RetiringClient(FakeClient):
    def __init__(self, address, pending=0):
        super().__init__(address)
        self.pending = pending
        self.events = []

    def pending_count(self):
        return self.pending

    def mark_retiring(self):
        self.events.append("retiring")

    def stop(self, timeout=5.0):
        self.events.append("stop")
        super().stop(timeout)


def test_draining_and_removed_clients_are_marked_retiring_before_they_stop():
    counted = []
    connected = {}

    def connector(address, token):
        connected[address] = RetiringClient(address)
        return connected[address]

    first = RetiringClient("a")
    multi = MultiBrokerClient([first], addresses=["a"], connector=connector)
    multi.metric = lambda name, n: counted.append((name, n))
    multi.apply_routing({"generation": 1, "addresses": ["a", "b"], "tokens": ["x", "y"], "draining": []})
    b = connected["b"]
    assert b.events == []
    multi.apply_routing({"generation": 2, "addresses": ["a", "b"], "tokens": ["x", "y"], "draining": ["b"]})
    assert b.events == ["retiring"]  # its broker may stop with requests held
    b.pending = 3
    multi.apply_routing({"generation": 3, "addresses": ["a"], "tokens": ["x"], "draining": []})
    assert b.events[-2:] == ["retiring", "stop"]
    assert ("broker_retired_requests", 3) in counted
    assert first.events == []


def test_a_retired_request_is_retried_at_once_without_a_client_reset(tmp_path, monkeypatch):
    from autoortho import getortho

    monkeypatch.setattr(getortho, "tile_completion_tracker", None, raising=False)
    resets = []
    monkeypatch.setattr(getortho, "_reset_http2_client", lambda *a, **k: resets.append(a))
    bumped = []
    monkeypatch.setattr(getortho, "bump", lambda name, n=1: bumped.append(name))
    chunk = getortho.Chunk(1, 2, "BI", 13, cache_dir=str(tmp_path), tile_id="tile-1")
    request = chunk.begin_network_attempt()
    assert isinstance(request, getortho._NetworkRequest)
    for wrapped in (False, True):
        error = BrokerRetiredError("broker client is shutting down; its broker left the group")
        if wrapped:
            try:
                raise getortho.requests.exceptions.Timeout(str(error)) from error
            except getortho.requests.exceptions.Timeout as exc:
                error = exc
        outcome = chunk.finish_network_attempt(request, error=error)
        assert outcome.resolved is False and outcome.requeue_delay == 0.0
    assert resets == []
    assert bumped.count("chunk_broker_retired") == 2
    assert chunk.permanent_failure is False and chunk.broker_timeout_count == 0
    # A real shutdown still resets the client.
    chunk.finish_network_attempt(request, error=BrokerShutdownError("stopped"))
    assert len(resets) == 1


def test_a_stopped_broker_is_never_the_least_loaded():
    counted = []
    multi, clients = _clients(0, 0, 0, 0)
    multi.metric = lambda name, n: counted.append(name)
    url = "https://t/1"
    home = _home_of(multi, url)
    home.pending = 120
    others = [c for c in clients if c is not home]
    others[0].pending, others[1].pending, others[2].pending = 70, 0, 90
    others[1].alive = False  # stopped: it holds nothing because it takes nothing
    assert multi._client_for(url) is others[0]
    # None usable: home.
    others[0].alive = others[2].alive = False
    assert multi._client_for(url) is home
    assert multi.routed_away == 1


def test_a_draining_broker_is_never_the_least_loaded_even_as_a_fallback():
    multi, clients = _clients(0, 0, 0, 0)
    url = "https://t/1"
    home = _home_of(multi, url)
    home.pending = 120
    others = [c for c in clients if c is not home]
    others[0].pending, others[1].pending, others[2].pending = 70, 0, 90
    multi._draining_clients = {others[1]}
    multi._active = []  # the fallback: every client
    assert multi._client_for(url) is others[0]


def test_routed_away_counts_from_many_threads():
    multi, clients = _clients(0, 0, 0, 0)
    url = "https://t/1"
    home = _home_of(multi, url)
    home.pending = 1000
    barrier = threading.Barrier(8)

    def route():
        barrier.wait()
        for _ in range(500):
            multi._client_for(url)

    threads = [threading.Thread(target=route) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert multi.routed_away == 4000


# Item 2: only a stats call that times out on a running broker is pressure.


class DeadBroker(SlowBroker):
    alive = False


def test_other_stats_errors_are_not_pressure():
    counted = []
    for error in (TimeoutError(), ValueError("bad reply"), RuntimeError("decode")):
        group = _group_with(SlowBroker(error))
        scaler = BrokerAutoscaler(
            group, timeout_is_pressure=True, metric=lambda name, n: counted.append(name)
        )
        assert scaler.pressured() is False
        assert scaler.stats_timeouts == 0
    assert counted == ["broker_stats_errors"] * 3


def test_a_dead_broker_is_never_pressure():
    broker = DeadBroker(BrokerTimeoutError("late"))
    group = _group_with(broker)
    scaler = BrokerAutoscaler(group, timeout_is_pressure=True)
    assert scaler.pressured() is False
    assert scaler.stats_timeouts == 0


def test_a_broker_that_dies_while_asked_is_not_pressure():
    class DiesWhileAsked(SlowBroker):
        def __init__(self):
            super().__init__(BrokerTimeoutError("late"))
            self.alive = True

        def server_stats(self, timeout=5.0):
            self.alive = False
            raise self.error

    group = _group_with(DiesWhileAsked())
    scaler = BrokerAutoscaler(group, timeout_is_pressure=True)
    assert scaler.pressured() is False
    assert scaler.stats_timeouts == 0


# Item 3: a broker that fails to start ends the pre-start of that load.


class FailingFactory:
    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        raise RuntimeError("no process")


def test_a_failed_prestart_stops_prestarting_for_that_load():
    factory = FailingFactory()
    group = BrokerGroup([FakeBroker()], factory=factory, max_brokers=4, publish=lambda t: None)
    group.start()
    counted = []
    now = [0.0]
    scaler = BrokerAutoscaler(
        group, clock=lambda: now[0], metric=lambda name, n: counted.append(name)
    )
    assert scaler.tick(pressured=False, loading=True) is None
    for _ in range(10):
        now[0] += 1.0
        assert scaler.tick(pressured=False, loading=True) is None
    assert factory.calls == 1
    assert scaler.prestart_failures == 1
    assert counted.count("broker_prestart_failed") == 1
    # The next load tries again.
    now[0] += 1.0
    scaler.tick(pressured=False, loading=False)
    now[0] += 1.0
    scaler.tick(pressured=False, loading=True)
    assert factory.calls == 2 and scaler.prestart_failures == 2


def test_a_failed_start_under_pressure_does_not_raise():
    factory = FailingFactory()
    group = BrokerGroup([FakeBroker()], factory=factory, max_brokers=4, publish=lambda t: None)
    group.start()
    counted = []
    now = [0.0]
    scaler = BrokerAutoscaler(
        group, clock=lambda: now[0], metric=lambda name, n: counted.append(name)
    )
    for _ in range(3):
        assert scaler.tick(pressured=True) is None
        now[0] += 1.0
    assert factory.calls == 1
    assert counted == ["broker_start_failed"]


def test_each_load_is_counted_with_its_reason():
    published = []
    group, _created = _group(published, max_brokers=2)
    watch, opens, valid, now = _watch()
    counted = []
    scaler = BrokerAutoscaler(
        group, clock=lambda: now[0], loading=watch,
        metric=lambda name, n: counted.append(name),
    )
    opens.n = 2
    assert scaler.tick(pressured=False) == "add"
    now[0] += 1.0
    assert scaler.tick(pressured=False) is None  # at the maximum
    assert counted == ["broker_prestart_first_load", "broker_prestarted"]
    valid[0] = True  # the flight began
    now[0] += 1.0
    assert scaler.tick(pressured=False) is None
    opens.n += 3  # in flight: nothing
    now[0] += 1.0
    assert scaler.tick(pressured=False) is None
    assert counted == ["broker_prestart_first_load", "broker_prestarted"]


# Item 4: once the group stops, no broker starts again.


def test_no_broker_starts_after_the_group_stopped():
    created = []

    def factory():
        created.append(FakeBroker())
        return created[-1]

    group = BrokerGroup([FakeBroker()], factory=factory, max_brokers=4, publish=lambda t: None)
    group.start()
    group.stop()
    assert group.add_broker() is False
    assert created == []
    assert group.retire_broker() is False


def test_a_broker_starting_while_the_group_stops_is_stopped_too():
    entered = threading.Event()
    release = threading.Event()

    class SlowStart(FakeBroker):
        def start(self):
            entered.set()
            release.wait(5.0)
            super().start()

    created = []

    def factory():
        created.append(SlowStart())
        return created[-1]

    first = FakeBroker()
    group = BrokerGroup([first], factory=factory, max_brokers=4, publish=lambda t: None)
    group.start()
    adder = threading.Thread(target=group.add_broker)
    adder.start()
    assert entered.wait(5.0)
    stopper = threading.Thread(target=group.stop)
    stopper.start()
    time.sleep(0.1)
    assert stopper.is_alive()  # waits for the start under way
    release.set()
    adder.join(5.0)
    stopper.join(5.0)
    assert created and created[0].stopped and first.stopped
    assert group.add_broker() is False


# One wake for a burst of requests (2026-12-15).


def test_a_burst_sends_one_wake_until_the_outbox_was_empty():
    dispatcher = _dispatcher()
    wakes = []
    dispatcher._wake = lambda: wakes.append(len(dispatcher._outbox))
    for number in range(4):
        _submit(dispatcher, f"r{number}")
    assert wakes == [1]

    class Dealer:
        sent = []

        def send(self, payload, flags):
            self.sent.append(payload)

    dispatcher._dealer = Dealer()
    dispatcher._flush_outbox()
    assert len(Dealer.sent) == 4
    _submit(dispatcher, "r4")
    assert len(wakes) == 2
    # Queued while the dispatcher sends: its next look finds it.
    send = Dealer.send

    def submit_meanwhile(self, payload, flags):
        send(self, payload, flags)
        if len(self.sent) == 5:
            _submit(dispatcher, "r5")

    Dealer.send = submit_meanwhile
    dispatcher._flush_outbox()
    assert len(Dealer.sent) == 6 and len(wakes) == 2
    _submit(dispatcher, "r6")
    assert len(wakes) == 3
