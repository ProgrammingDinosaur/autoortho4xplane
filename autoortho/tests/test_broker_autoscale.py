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


def _group(published, max_brokers=4, entries=0):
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


def test_loading_starts_at_the_first_dsf_open_and_holds_after_the_last():
    now = [0.0]
    opens = Opens()
    position = [(False, -1.0)]
    watch = LoadingWatch(opens, lambda: position[0], hold_seconds=180.0, clock=lambda: now[0])
    assert not watch()  # nothing opened yet
    opens.n = 1
    assert watch()
    now[0] += 100.0
    opens.n = 12  # more DSFs: the hold counts from the last
    assert watch()
    now[0] += 179.0
    assert watch()
    now[0] += 2.0
    assert not watch()


def test_a_moving_aircraft_is_not_loading():
    now = [0.0]
    opens = Opens()
    position = [(True, 60.0)]
    watch = LoadingWatch(opens, lambda: position[0], clock=lambda: now[0])
    opens.n = 3  # the scenery moving with the aircraft
    assert not watch()
    # It stopped: those opens started no hold.
    position[0] = (True, 0.0)
    now[0] += 1.0
    assert not watch()
    # A new flight: DSFs open while it stands.
    opens.n = 15
    assert watch()
    # It took off.
    position[0] = (True, 30.0)
    assert not watch()
    # A position not valid yet is not moving.
    position[0] = (False, 30.0)
    assert watch()


def test_loading_survives_counters_that_start_again_and_errors():
    now = [0.0]
    opens = Opens()
    watch = LoadingWatch(opens, None, clock=lambda: now[0])
    opens.n = 10
    assert watch()
    now[0] += 200.0
    opens.n = 2  # the store started again
    assert not watch()
    opens.n = 3
    assert watch()

    def broken():
        raise RuntimeError("no store")

    assert not LoadingWatch(broken, clock=lambda: now[0])()
    bad_position = LoadingWatch(opens, lambda: 1 / 0, clock=lambda: now[0])
    opens.n = 4
    assert bad_position()  # a position that fails is no position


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
    assert counted == ["broker_prestarted"] * 3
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
    # Any failure to answer in time, not only the broker's own timeout.
    group = _group_with(SlowBroker(TimeoutError()))
    assert BrokerAutoscaler(group, timeout_is_pressure=True).pressured() is True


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
