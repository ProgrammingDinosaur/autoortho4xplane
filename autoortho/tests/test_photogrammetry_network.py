"""Shared byte budgets, on-path pressure, bounded decoding and provider faults."""
import asyncio
from contextlib import closing
import gzip
import math
import os
from types import SimpleNamespace as NS
import threading

import httpx
import pytest

from autoortho.tests.photo_curl import MockCurl

from autoortho import http2_broker as broker
from autoortho.photogrammetry import rocktree as r
from autoortho.photogrammetry.coordination import Gate, MAX_CREDIT, packet, unpack


class Stream(httpx.SyncByteStream):
    def __init__(self, amounts):
        self.amounts = amounts
        self.received = 0
        self.closed = False

    def __iter__(self):
        for n in self.amounts:
            self.received += n
            yield b"a"*n

    def close(self):
        self.closed = True


def client(code, stream=None, headers=None, check=lambda n: None):
    def handler(request):
        assert request.url.host == "kh.google.com"
        assert "key" not in request.url.params
        encoding = "identity" if "/NodeData/" in request.url.path else "gzip"
        assert request.headers["accept-encoding"] == encoding
        return httpx.Response(code, headers=headers, stream=stream or Stream([20]))
    return r.Transport(check, lambda n: None, MockCurl(handler))


@pytest.mark.parametrize("code", [301, 302, 401, 403, 429, 451])
def test_denial_is_terminal_and_does_not_follow_redirect(code):
    stream = Stream([1024])
    tx = client(code, stream, headers={"Location": "https://localhost/"})
    for _ in range(2):
        with pytest.raises(r.Denied):
            tx("PlanetoidMetadata")
    assert tx.requests == 1 and stream.closed and not stream.received
    tx.close()


@pytest.mark.parametrize(("status", "error"), [(404, r.Unavailable), (503, r.Retry)])
def test_provider_faults_have_one_retry_owner(status, error):
    tx = client(status)
    with pytest.raises(error):
        tx("BulkMetadata/pb=!1m2")
    assert tx.requests == 1 and not tx.denied
    tx.close()


def test_cancel_before_next_chunk():
    stream = Stream([16384]*10)
    calls = []

    def check(n):
        calls.append(n)
        if len(calls) == 3:
            raise r.Deferred("Imagery promotion")
    tx = client(200, stream, check=check)
    with pytest.raises(r.Deferred):
        tx("PlanetoidMetadata")
    assert stream.closed and tx.bytes == stream.received == 16384
    assert calls == [0, 16384, 16384]
    tx.close()


@pytest.mark.parametrize("headers", [{"content-encoding": "br"},
                                      {"content-encoding": "gzip, br"},
                                      {"content-length": "-1"},
                                      {"content-length": str(r.MAX_BODY+1)}])
def test_reject_headers_before_body(headers):
    stream = Stream([128])
    tx = client(200, stream, headers)
    with pytest.raises(ValueError):
        tx("PlanetoidMetadata")
    assert not stream.received
    tx.close()


def test_limit_body_even_without_declared_size():
    stream = Stream([16384]*1024)
    tx = client(200, stream)
    with pytest.raises(ValueError):
        tx("PlanetoidMetadata")
    assert tx.bytes == stream.received == r.MAX_BODY+16384
    assert stream.closed
    with pytest.raises(ValueError):
        tx("NodeData/pb=../../")
    tx.close()


class Payload(httpx.SyncByteStream):
    def __init__(self, data):
        self.data = data
        self.closed = False

    def __iter__(self):
        yield self.data

    def close(self):
        self.closed = True


def compressed_client(data, declared=True, **options):
    headers = {"Content-Encoding": "GZip"}
    if declared:
        headers["Content-Length"] = str(len(data))
    stream = Payload(data)
    grants, received = [], []

    def handler(request):
        assert request.headers["accept-encoding"] == "gzip"
        return httpx.Response(200, headers=headers, stream=stream)

    tx = r.Transport(grants.append, received.append, MockCurl(handler), **options)
    return tx, stream, grants, received


@pytest.mark.parametrize("declared", [False, True])
def test_gzip_charges_encoded_bytes_and_bounds_each_cpu_slice(monkeypatch, declared):
    data = os.urandom(40000) + bytes(200000)
    raw = gzip.compress(data)
    monkeypatch.setattr(r, "MAX_METADATA", len(data))
    checks = []
    tx, stream, grants, received = compressed_client(
        raw, declared, check_cpu=lambda: checks.append(True))
    with closing(tx):
        assert tx("BulkMetadata/pb=!1m2") == data
    assert stream.closed and len(checks) >= 4
    assert tx.bytes == sum(received) == len(raw) == tx.bytes_by_kind["BulkMetadata"]
    assert grants[0] == 0 and max(grants) <= 16384
    if declared:
        assert sum(grants) == len(raw)
    assert tx.gzip_responses == 1
    assert tx.gzip_wire_bytes == len(raw) and tx.gzip_decoded_bytes == len(data)


@pytest.mark.parametrize("bad", ["overflow", "corrupt", "truncated", "trailing", "multiple", "empty"])
def test_gzip_limits_and_integrity(monkeypatch, bad):
    monkeypatch.setattr(r, "MAX_METADATA", 65536)
    encoded = gzip.compress(bytes(65536))
    raw = dict(overflow=gzip.compress(bytes(65537)), corrupt=encoded[:-8]+b"badCRC!!",
               truncated=encoded[:-1], trailing=encoded+b"junk",
               multiple=encoded+gzip.compress(b""), empty=gzip.compress(b""))[bad]
    tx, stream, _, _ = compressed_client(raw, declared=False)
    with closing(tx), pytest.raises((r.Retry, ValueError)):
        tx("PlanetoidMetadata")
    assert stream.closed and tx.bytes == len(raw)
    assert tx.gzip_responses == tx.gzip_decoded_bytes == 0


def test_gzip_stops_on_pressure_deadline_and_wire_limit(monkeypatch):
    raw = gzip.compress(bytes(150000))
    checks = []

    def stop():
        checks.append(True)
        if len(checks) == 2:
            raise r.Deferred("imagery busy")

    tx, stream, _, _ = compressed_client(raw, check_cpu=stop)
    with closing(tx), pytest.raises(r.Deferred):
        tx("PlanetoidMetadata")
    assert len(checks) == 2 and stream.closed and not tx.gzip_responses
    now = [1.]

    def slow_cpu():
        now[0] = 14.

    tx, stream, _, _ = compressed_client(raw, clock=lambda: now[0], check_cpu=slow_cpu)
    with closing(tx), pytest.raises(r.Retry, match="deadline"):
        tx("PlanetoidMetadata")
    assert stream.closed and not tx.gzip_responses
    monkeypatch.setattr(r, "MAX_BODY", len(raw)-1)
    for declared in (False, True):
        tx, stream, grants, _ = compressed_client(raw, declared)
        with closing(tx), pytest.raises(ValueError):
            tx("PlanetoidMetadata")
        assert stream.closed and not tx.gzip_responses
        assert tx.bytes == (0 if declared else len(raw))


def test_mesh_stays_identity_and_refusal_precedes_gzip():
    for code, path, error in ((200, "NodeData/pb=!1m2", ValueError),
                              (403, "BulkMetadata/pb=!1m2", r.Denied)):
        stream = Stream([256])
        tx = client(code, stream, {"Content-Encoding": "gzip"})
        with closing(tx), pytest.raises(error):
            tx(path)
        assert not stream.received and stream.closed and tx.denied == (code == 403)


@pytest.mark.parametrize(("code", "headers", "pause"), [(404, {}, 60), (410, {"Retry-After": "90"}, 90)])
def test_missing_global_metadata_pauses_all_cells_once(code, headers, pause):
    from autoortho.photogrammetry.geo import Cell

    cell = Cell.at(40.7484, -73.9857)
    now = [10.]
    tx = client(code, headers=headers)
    tx.clock = lambda: now[0]
    source = r.Source(tx, tx.clock)
    with closing(tx):
        with pytest.raises(r.Retry, match="root metadata"):
            source.pieces(cell, 16)
        now[0] += pause-1
        with pytest.raises(r.Deferred):
            source.pieces(cell, 18)
        assert tx.requests == 1 and tx.until == 10+pause
        now[0] += 1
        with pytest.raises(r.Retry):
            source.pieces(cell, 16)
        assert tx.requests == 2


def test_wire_accounting_through_session_and_flight_report(tmp_path, monkeypatch):
    from autoortho.photogrammetry.geo import Cell
    from autoortho.photogrammetry.session import Session
    from tools.photogrammetry.flight_report import summarize

    root = b"\x0a\x02\x28\x01"
    bulk = b"\x0a\x02\x08\x00\x12\x02\x10\x01\x28\x01"
    mesh = b"private mesh"
    bodies = dict(PlanetoidMetadata=gzip.compress(root), BulkMetadata=gzip.compress(bulk),
                  NodeData=mesh)
    charges = []

    def reply(request):
        kind = request.url.path.split("/")[3]
        data = bodies[kind]
        headers = {"Content-Length": str(len(data))}
        if kind != "NodeData":
            headers["Content-Encoding"] = "gzip"
        return httpx.Response(200, headers=headers, stream=Payload(data))

    monkeypatch.setattr(r, "decode", lambda *_: [])
    with closing(Session(tmp_path, ())) as session:
        tx = session.builder.transport = r.Transport(
            charges.append, session.gate.receive, MockCurl(reply))
        src = session.builder.source = r.Source(tx)
        cell = Cell.at(19.43, -99.08)
        prefix = cell.path()[:-1]
        assert src.current_epoch() == 1
        node = src._bulk(prefix, 1)[prefix + "0"]
        assert src._bulk(prefix, 1)[prefix + "0"] == node
        for mask in (0, 0, 2):
            src._decode(node, mask, cell, lambda: None)
        key = bytes(16)
        status = unpack(packet(key, "status", status=session.status()), key)["status"]
        src.clear_geometry()
        report = summarize([status, session.status()])
        assert status["requests"] == 3 and session.status()["packet_bytes"] == 0
        assert report["source_bytes"] == sum(charges) == session.gate.transferred
        assert report["bytes_by_kind"] == {k: len(v) for k, v in bodies.items()}
        assert report["source_bytes"] == sum(report["bytes_by_kind"].values())
        assert report["gzip_wire_bytes"] == report["source_bytes"] - len(mesh)
        assert report["gzip_decoded_bytes"] == len(root) + len(bulk)
        assert report["gzip_responses"] == 2
        assert report["gzip_saved_bytes"] == len(root) + len(bulk) - report["gzip_wire_bytes"] < 0
        assert report["packet_hits"] == report["decoded_hits"] == report["bulk_hits"] == 1
        assert report["peak_sampled_packet_bytes"] == report["packet_reused_bytes"] == len(mesh)
        assert "private" not in str(report) and cell.path() not in str(status)
        assert summarize([{}])["bytes_by_kind"] == {}


def test_idle_credit_keeps_the_imagery_burst_and_never_sleeps():
    async def scenario():
        stamp = [0.]
        gate = broker._ByteRateLimiter(2_000_000, clock=lambda: stamp[0])
        assert gate.try_spare_bytes(MAX_CREDIT) == 100_000
        assert gate.try_spare_bytes(MAX_CREDIT) == 0
        async with gate._lock:
            stamp[0] = 1.
            assert gate.try_spare_bytes(1000) == 0
        await gate.consume(400_000)
        assert gate._tokens == 100_000
        gate.set_rate(100_000)
        assert gate.try_spare_bytes(500_000) <= 5000
    asyncio.run(scenario())


def test_idle_rule_includes_live_background_and_deferred_work():
    core = NS(_entries={}, _queue=NS(qsize=lambda: 0), _active_requests=0, _backlog={}, _rate=None)
    spare = broker._BrokerCore.spare_mesh_bytes
    assert spare(core, 32000) == 32000
    for key in ("_entries", "_active_requests", "_backlog"):
        setattr(core, key, 1)
        assert spare(core, 32000) == 0
        setattr(core, key, 0)
    core._queue.qsize = lambda: 1
    assert spare(core, 32000) == 0


def test_a_share_goes_beside_images_in_flight_but_never_before_a_waiting_one():
    core = NS(_entries={"a": 1}, _queue=NS(qsize=lambda: 0), _active_requests=9, _backlog={}, _rate=None)
    spare = broker._BrokerCore.spare_mesh_bytes
    assert spare(core, 32000) == 0 and spare(core, 32000, True) == 32000
    core._backlog = {"origin": [1]}
    assert spare(core, 32000, True) == 0
    core._backlog, core._queue.qsize = {}, lambda: 1
    assert spare(core, 32000, True) == 0
    # A download limit still keeps its reserve for imagery.
    core._queue.qsize, core._rate = lambda: 0, NS(try_spare_bytes=lambda n: 7)
    assert spare(core, 32000, True) == 7


def test_generation_change_draining_and_no_imagery_reconfiguration():
    class Peer:
        changing = False
        def mesh_credit(self, n, share, timeout):
            if self.changing:
                group._generation += 1
            return n

    agents = [Peer(), Peer()]
    group = broker.BrokerGroup(agents)
    assert group.mesh_credit(64000) == 64000
    agents[1].changing = True
    assert group.mesh_credit(64000) == 0
    group._draining.append(agents[1])
    assert group.mesh_credit(64000) == 0
    assert not group._last_config


def test_real_broker_debits_only_residual_bytes():
    with broker.HTTP2Broker(in_process=True, max_bytes_per_second=1_000_000) as server:
        assert 0 < server.mesh_credit(256000, timeout=1.) <= 50000
        assert server.server_stats()["entries"] == 0
        assert server.configure(max_bytes_per_second=400_000)
        server.server_stats()
        assert server.mesh_credit(256000, timeout=1.) <= 20000


@pytest.mark.parametrize("chosen,held,rate", [(0, math.inf, None), (6, math.inf, 6), (0, 20., 20), (6, 20., 6)])
def test_supervisor_reaches_but_never_exceeds_the_mesh_ceiling(chosen, held, rate):
    from autoortho.photogrammetry.adaptive import Brake
    from autoortho.photogrammetry.options import Options
    from autoortho.photogrammetry.supervisor import Supervisor
    assert broker.MAX_MESH_CREDIT == MAX_CREDIT
    with broker.HTTP2Broker(in_process=True) as server:
        # The real broker has to accept a full grant. It answers 0 or cuts it otherwise.
        assert server.mesh_credit(MAX_CREDIT, timeout=1.) == MAX_CREDIT
        server.mesh_credit = lambda n, share: broker.HTTP2Broker.mesh_credit(server, n, share=share, timeout=1.)
        s = Supervisor.__new__(Supervisor)
        s.mount, s.brake = NS(_download_broker=server), Brake()
        s.brake.limit = held
        s.last_credit = s.budget = s.issued = 0
        for i in range(1, 101):
            s._credit(MAX_CREDIT, i*.1, Options(max_mbps=chosen))
    if rate is None:
        assert s.issued == 100*MAX_CREDIT  # Everything that was asked for.
    else:
        assert rate*125000*10*.98 <= s.issued <= rate*125000*10


class Images:
    """Requests to one host, in made-up time."""
    def __init__(self):
        self.now = 100.
        self.watch = broker._Slowdown(clock=lambda: self.now)

    def load(self, count, seconds, host="a", size=14000):
        """Eight at a time."""
        for _ in range(count//8):
            open_now = [self.watch.begin(host) for _ in range(8)]
            self.now += seconds
            for ident in open_now:
                self.watch.end(ident, size)
        return self.watch.slow()


def test_images_that_take_longer_than_on_a_free_line_count_as_slow():
    images = Images()
    assert not images.load(80, .05) and not images.load(80, .08)
    assert images.load(80, .2) and not images.load(80, .05)
    images.now += 2.
    assert not images.watch.slow()  # Nothing is loading.
    # On a full line nothing even ends.
    stuck = [images.watch.begin("a") for _ in range(6)]
    assert not images.watch.slow()
    images.now += .3
    assert images.watch.slow()
    for ident in stuck:
        images.watch.end(ident)
    # Another host may be slow by nature, and a placeholder arrives sooner than any image.
    images.now += 2.
    assert not images.load(80, .3, host="b")
    images.load(80, .01, size=1000)
    images.now += 2.
    assert not images.load(80, .06)


def test_a_host_that_gets_slower_for_good_is_no_competition():
    images = Images()
    images.load(80, .05)
    assert images.load(80, .15)
    while images.now < 500.:
        images.load(80, .15)
    assert not images.load(80, .15) and images.load(80, .5)


def test_the_broker_says_with_each_grant_whether_images_are_slow():
    from concurrent.futures import ThreadPoolExecutor
    delay = [.02]

    async def answer(request):
        await asyncio.sleep(delay[0])
        return httpx.Response(200, content=bytes(14000))

    with broker.HTTP2Broker(in_process=True, transport=httpx.MockTransport(answer)) as server:
        def load(name):
            with ThreadPoolExecutor(8) as pool:
                list(pool.map(lambda i: server.get(f"https://images.invalid/{name}/{i}"), range(32)))
            return server.mesh_credit(MAX_CREDIT, share=True, timeout=1.), server.imagery_slow
        assert load("free") == (MAX_CREDIT, False)
        delay[0] = .3
        assert load("full") == (MAX_CREDIT, True)
        group = broker.BrokerGroup([server])
        assert group.mesh_credit(MAX_CREDIT, share=True, timeout=1.) == MAX_CREDIT and group.imagery_slow


def test_old_late_and_duplicate_credits_and_control_loss():
    t = [1.]
    gate = Gate(clock=lambda: t[0])
    gate.allow(True)
    assert gate.apply(1, 1., {}, 33000)
    assert not gate.apply(1, 1., {}, 33000)
    gate.check(threading.Event(), "network", amount=16384, max_wait=0)
    assert gate.apply(2, 1., {"network": ["alternate_eligible"]}, 1000)
    assert not gate.credit and gate.clear("cpu")
    assert gate.apply(3, 1., {}, 65000)
    t[0] += .5
    assert not gate.clear("cpu") and not gate.apply(4, 1., {}, 200)
    with pytest.raises(r.Deferred):
        gate.check(threading.Event(), "network", amount=10, max_wait=0)
    assert gate.apply(5, 1.5, {}, 0) and not gate.credit


def test_superseded_read_wakes_and_leaves_credit_for_next_view():
    from unittest.mock import patch

    gate = Gate(clock=lambda: 1.)
    gate.allow(True)
    assert gate.apply(1, 1., {}, 16384)
    stale = threading.Event()
    with patch.object(gate.lock, "notify_all", wraps=gate.lock.notify_all) as wake:
        gate.cancel(stale)
        wake.assert_called_once_with()
    with pytest.raises(r.Deferred, match="View superseded"):
        gate.check(stale, "network", amount=16384, max_wait=0)
    gate.check(threading.Event(), "network", amount=16384, max_wait=0)
    assert not gate.credit and gate.issued == 16384


def test_separate_worker_tokens_and_bounded_datagrams():
    key = os.urandom(16)
    data = packet(key, "status", state=1)
    assert unpack(data, key) == dict(kind="status", state=1)
    with pytest.raises(ValueError):
        unpack(data, os.urandom(16))
    with pytest.raises(ValueError):
        packet(key, "invalid", data="x"*8192)


def test_outage_circuit_is_provider_wide_and_one_success_restores_it():
    t = [1.]
    failing = [True]

    def response(request):
        assert "Cookie" not in request.headers
        return httpx.Response(503 if failing[0] else 200, stream=Stream([100]),
                              headers={"Set-Cookie": "unused=thing"})

    tx = r.Transport(lambda n: None, lambda n: None, MockCurl(response), lambda: t[0])
    for i in range(20):
        with pytest.raises(r.Retry):
            tx("PlanetoidMetadata")
    assert tx.until == 61.
    with pytest.raises(r.Deferred):
        tx("NodeData/pb=!1s023")
    assert tx.requests == 20
    t[0] = 61.
    with pytest.raises(r.Retry):
        tx("PlanetoidMetadata")
    assert tx.requests == 21 and tx.until == 181.
    failing[0] = False
    t[0] = 181.
    assert tx("PlanetoidMetadata") == b"a"*100
    assert tx.until == tx.cooldown == 0
    tx.close()


def test_retry_after_blocks_other_cells_but_missing_data_does_not():
    tx = client(503, headers={"Retry-After": "120"})
    tx.clock = lambda: 10.
    with pytest.raises(r.Retry):
        tx("PlanetoidMetadata")
    assert tx.until == 130.
    with pytest.raises(r.Deferred):
        tx("BulkMetadata/pb=!1m2")
    assert tx.requests == 1
    tx.close()
    tx = client(404)
    for i in range(23):
        with pytest.raises(r.Missing):
            tx("BulkMetadata/pb=!1m2")
    assert tx.until == 0
    tx.close()


def test_incompatible_revision_parks_after_ten_distinct_invalid_payloads():
    data = [bytes([0])]
    calls = []

    def read(resource):
        calls.append(resource)
        return data[0]

    source = r.Source(read)
    for i in range(2):
        with pytest.raises(ValueError):
            source._read_packet("PlanetoidMetadata", r.root_epoch)
    for i in range(12):
        with pytest.raises(r.Unavailable):
            source._read_packet("PlanetoidMetadata", r.root_epoch)
    assert len(calls) == 2
    assert len(source.invalid) == 1
    for i in range(1, 10):
        data[0] = bytes([0, i])
        with pytest.raises(r.Denied if i == 9 else ValueError):
            source._read_packet("NodeData/pb=!1s" + str(i), r.root_epoch)
    source.reset()
    with pytest.raises(r.Denied):
        source._read_packet("PlanetoidMetadata", r.root_epoch)
    assert len(calls) == 11


def test_active_mount_graphics_are_counted_once_and_fresh():
    from autoortho.photogrammetry.options import MiB
    from autoortho.photogrammetry.supervisor import Capacity
    meter = Capacity()
    meter.total_graphics, meter.graphics = 8192, 1024
    gauges = {12: (19., 3100*MiB), 34: (18., 4500*MiB), 45: (19., 6000*MiB)}
    assert meter.graphics_available(20., {12, 34}, gauges) == 176
    assert meter.imagery_mb == 7600 and meter.unknown_graphics == 0
    assert meter.graphics_available(20., {12, 34, 45}, gauges) == 0
    assert meter.graphics_available(20., {12, 67}, gauges) == 256
    assert meter.graphics_available(40., {12}, gauges) == 256
    assert meter.graphics_available(20., {12}, gauges) == 1024
    assert meter.graphics_available(40., {12, 34}, gauges) == 176


def test_capacity_unknown_and_reservations_block_new_work():
    from autoortho.photogrammetry.options import MiB
    from autoortho.photogrammetry.supervisor import Capacity
    cap = Capacity()
    def reasons(at, active=False):
        blocks = {k: set() for k in ("network", "cpu", "disk")}
        cap.guard(at, blocks, active)
        return blocks

    assert all("monitor unavailable" in r for r in reasons(100).values())
    cap.last, cap.system_free, cap.ram_limit = 99, 8192*MiB, 2048*MiB
    cap.rss = 1800*MiB
    assert all("memory reserve" in r for r in reasons(100).values())
    assert not any(reasons(100, True).values())
    cap.cpu = 99
    assert reasons(100, True)["cpu"] == {"CPU reserve"}
    cap.worker_rss = 875*MiB
    assert all("memory reserve" in r for r in reasons(100, True).values())


def test_another_busy_program_slows_3d_scenery_but_does_not_stop_it():
    """A full processor once stopped all building for 80 seconds over New York."""
    from autoortho.photogrammetry.options import MiB
    from autoortho.photogrammetry.supervisor import Capacity, PAUSE_S
    cap = Capacity()
    cap.system_free, cap.threads = 8192*MiB, 16

    def free(start, seconds):
        count = 0
        for i in range(int(4*seconds)):
            blocks = {k: set() for k in ("network", "cpu", "disk")}
            cap.last = start+i/4
            cap.guard(cap.last, blocks)
            count += not blocks["cpu"]
        return count/(4*seconds)

    cap.cpu, cap.used_cores = 100., 1.
    assert free(100., PAUSE_S) == 0  # First see whether a pause helps.
    assert free(100+PAUSE_S, 60) == pytest.approx(.5, abs=.05)
    cap.cpu = 50.
    assert free(200., 5) == 1
    cap.cpu, cap.used_cores = 100., 12.  # Imagery needs it, and that ends.
    assert free(300., 60) == 0


def test_controller_and_converters_have_distinct_priorities(monkeypatch):
    from unittest.mock import Mock
    from autoortho.photogrammetry import worker, workshop

    launch = NS(CREATE_NO_WINDOW=4, NORMAL_PRIORITY_CLASS=2, BELOW_NORMAL_PRIORITY_CLASS=1,
                Popen=lambda args, **kw: kw["creationflags"], DEVNULL=None)
    monkeypatch.setattr(workshop, "subprocess", launch)
    monkeypatch.setattr(workshop, "os", NS(name="nt", pathsep=";"))
    monkeypatch.setattr(workshop, "sys", NS(frozen=True, executable="python"))
    assert workshop.launch({"AO_PHOTO_PARENT": "parent"}) == launch.CREATE_NO_WINDOW | launch.NORMAL_PRIORITY_CLASS
    assert workshop.launch({workshop.ADDRESS: "helper"}) == launch.CREATE_NO_WINDOW | launch.BELOW_NORMAL_PRIORITY_CLASS

    # POSIX helpers lower themselves after exec, even with a normal parent.
    nice = Mock(return_value=0)
    env = {"AO_PHOTO_PARENT": ""}
    monkeypatch.setattr(worker, "os", NS(name="posix", environ=env, nice=nice))
    monkeypatch.setattr(workshop, "main", lambda: 0)
    assert worker.main() == 2
    nice.assert_not_called()
    env[workshop.ADDRESS] = "helper"
    assert worker.main() == 0
    nice.assert_called_with(5)


def _run_worker(tmp_path, monkeypatch, waiting, turns):
    """Run the worker on a scripted clock. Returns its session and when it left."""
    from unittest.mock import Mock
    from autoortho.photogrammetry import worker
    from autoortho.photogrammetry.session import Session

    key = bytes(16)
    now = [10.]
    sock = Mock()

    def receive(size):
        if waiting and waiting[0][0] <= now[0]:
            _, seq, at = waiting.pop(0)
            return packet(key, "control", seq=seq, at=at, grant=512, blocks={}), ("127.0.0.1", 13000)
        raise BlockingIOError

    sock.recvfrom.side_effect = receive
    monkeypatch.setattr(worker, "channel", lambda: sock)
    monkeypatch.setenv("AO_PHOTO_PARENT", "13000/"+key.hex())
    monkeypatch.setenv("AO_PHOTO_XPLANE", str(tmp_path))
    session = Mock(stopping=False, provider_stop=None, job=None)
    session.status.return_value = {}
    session.builder.wake = None
    session.gate = Gate(lambda: now[0])
    session.configure = lambda msg: Session.configure(session, msg)
    monkeypatch.setattr(worker, "time", NS(monotonic=lambda: now[0]))
    steps = iter(turns)

    def wake(*args):
        now[0] = next(steps)

    monkeypatch.setattr(worker, "select", NS(select=wake))
    assert worker.main(session_factory=lambda *a, **kw: session) == 0
    session.close.assert_called_once()
    return session, now[0]


@pytest.mark.parametrize("age, left", [(.8, 21.), (6.1, 16.5), (-1., 16.5)])
def test_delayed_control_proves_life_but_never_grants_credit(tmp_path, monkeypatch, age, left):
    session, end = _run_worker(tmp_path, monkeypatch, [(15.5, 1, 15.5-age)],
                               (10+.5*n for n in range(1, 40)))
    assert end == left
    assert not session.gate.credit and session.gate.seq == 0


@pytest.mark.parametrize("pause", [7., 10., 14.])
def test_a_pause_of_the_worker_is_not_the_silence_of_its_parent(tmp_path, monkeypatch, pause):
    """The driver of the graphics card held a flight for ten seconds. The oldest
    32 of 100 waiting messages looked like a parent that had gone."""
    woke = 10+pause
    waiting = [(10+.1*n, n, 10+.1*n) for n in range(1, int(pause*10)+1)]
    session, end = _run_worker(tmp_path, monkeypatch, waiting, (woke+.5*n for n in range(40)))
    assert not waiting  # Every message was read.
    assert end == woke+6.5  # Then the parent really went silent.


def test_a_parent_that_died_during_a_pause_is_still_noticed(tmp_path, monkeypatch):
    session, end = _run_worker(tmp_path, monkeypatch, [], (20+.5*n for n in range(40)))
    assert end == 25.5


def test_process_gauges_must_come_from_the_expected_launcher():
    from autoortho.photogrammetry.supervisor import _launcher
    assert _launcher(os.getpid(), {os.getpid()}) == (os.getpid(), None)
    for invalid in (-1, False, 0, "bad", 1 << 50, os.getpid()):
        with pytest.raises(ValueError):
            _launcher(invalid, ())


def test_geometry_trim_keeps_metadata_until_its_original_expiry(monkeypatch):
    from autoortho.photogrammetry.geo import Cell
    cell = Cell.at(19.43, -99.087)
    now, calls = [0.], []

    def get(url):
        calls.append(url.split("/")[0])
        return b"\n\x02\x28\x01"

    def tree(raw, prefix):
        path = cell.path()
        return {path[:i]: r.Node(path[:i], 1, 1, 0, 8 if i < 16 else 4) for i in range(1, 17)}

    monkeypatch.setattr(r, "parse_bulk", tree)
    source = r.Source(get, lambda: now[0])
    first = source.plan(cell, 16)
    assert calls == ["PlanetoidMetadata"] + ["BulkMetadata"]*4
    source.decoded = 99
    source.nodes["dummy"] = ([], 99)
    now[0] = 92.
    source.clear_geometry()
    assert not source.decoded and not source.nodes
    assert source.plan(cell, 16) == first and len(calls) == 5
    now[0] = 901.
    assert source.plan(cell, 16) == first and len(calls) == 6
    assert calls[-1] == "PlanetoidMetadata"
    source.reset()
    source.plan(cell, 16)
    assert len(calls) == 11


@pytest.mark.parametrize("kind", ["PlanetoidMetadata", "BulkMetadata", "NodeData"])
def test_terminal_status_identifies_request_without_storing_urls_or_headers(kind):
    from tools.photogrammetry.flight_report import summarize
    t = [5.]

    def reply(request):
        if t[0] == 5:
            return httpx.Response(200, stream=Stream([32]))
        return httpx.Response(403, headers={"Retry-After": "180", "Set-Cookie": "sensitive=value"},
                              stream=Stream([100]))

    tx = r.Transport(lambda n: None, lambda n: None, MockCurl(reply), lambda: t[0])
    tx("PlanetoidMetadata")
    t[0] += 91.125
    resource = kind if kind == "PlanetoidMetadata" else kind + "/pb=!1s012321"
    with pytest.raises(r.Denied, match="HTTP 403"):
        tx(resource)
    t[0] += 600.
    with pytest.raises(r.Denied):
        tx("PlanetoidMetadata")
    assert tx.bytes == 32 and tx.requests == 2
    assert tx.denial == dict(code=403, resource=kind, request=2, previous_gap_s=91.125,
                             retry_after=True)
    report = summarize([dict(request_counts=tx.request_counts, provider_stop=tx.denial)])
    assert report["provider_stop"] == tx.denial
    assert report["request_counts"] == tx.request_counts and sum(tx.request_counts.values()) == 2
    tx.close()


@pytest.mark.parametrize("code", [403, 429])
def test_preparation_refusal_reaches_live_camera_during_disk_veto(tmp_path, code):
    import time
    from autoortho.photogrammetry.builder import Preparation
    from autoortho.photogrammetry.session import Session
    from autoortho.tests.test_photogrammetry_refinement import CELL, CUSTOM, State, VIEW

    with closing(Session(tmp_path, ())) as s:
        b = s.builder
        tx = b.transport = client(code)
        b.source, b.airports = r.Source(tx), NS()
        s.gate.allow(True)
        s.gate.apply(1, time.monotonic(), {}, 0)
        b.preparation = Preparation((CELL,), (CELL.lat, CELL.lon))
        b._prepare()
        assert b.preparation.error.startswith("Denied") and tx.denied

        s.view, s.options, s.graphics, s.goal = VIEW, CUSTOM, 512, 512
        s.state = State(0, VIEW.epoch, 1, {}, {}, {})
        s.store.reconcile(s.state)
        s.start = s.last_view = time.monotonic()
        s.gate.apply(2, s.start, {"disk": ["busy"]}, 0)
        for _ in range(4):
            s.poll()
            status = s.status()
            assert not s.guard and status["denied"]
            assert status["provider_stop"]["code"] == code
            assert f"Google HTTP {code}" in status["message"] and "first" in status["message"]
        assert tx.requests == 1


@pytest.mark.parametrize("failure", [r.Retry, r.Missing])
def test_old_forecast_cannot_retry_a_failed_download(failure):
    keys = [f"NodeData/pb=!1s{i}" for i in range(4)]
    busy, failed, plain, neighbour = keys
    flight = r.Flight(None, keys[:1], {}, None)
    flight.growing = True
    src = r.Source(NS(flight=flight))
    src.split = True
    src.refreshed = src.clock()  # A second 404 goes back to the scheduler.
    src.plan = lambda *args, **kw: ()
    paths = {(1, 19): failed, (1, 18): plain, (2, 19): neighbour}
    src._outline = lambda cell, level: (paths[cell, level],)

    def fail(*args, **kw):
        raise failure("transfer failed")

    src._assemble = fail
    with pytest.raises(failure):
        src.pieces(1, 19)
    src.following = tuple(paths)  # From a job queued before the failure.
    src._send_ahead((), 0, {}, 0, 24)
    assert flight.paths == {busy, plain, neighbour}
    src.queued = ((1, 19),)  # The scheduler can still retry the upgrade.
    src._send_ahead((), 0, {}, 0, 24)
    assert flight.paths == set(keys)


@pytest.mark.parametrize("error", ["Retry", "Missing"])
def test_forecast_respects_retry_delay_for_a_failed_quarter(tmp_path, error):
    import time
    from autoortho.photogrammetry.builder import Job, Outcome
    from autoortho.photogrammetry.geo import Cell, below
    from autoortho.photogrammetry.planner import Pick
    from autoortho.photogrammetry.session import Session

    with closing(Session(tmp_path, ())) as session:
        area = Cell.at(22.3, 114.2).ident
        plan = session.demand
        plan.fitted.add(area)
        keys = plan.split.children[area] = below(area)
        for key in keys:
            plan.picks[key] = Pick(Cell.of(key), key, 19, 2048, 100., 1., 10.)
        pick = plan.picks[keys[0]]
        now = time.monotonic()
        assert (pick.cell, 19) in session._following(-1, now)
        job = session.job = Job(session.generation, pick, 19, 2048, None, whole=True)
        session._completed(Outcome(job, error=error))
        until = plan.retries[pick.key, 19][0]
        for at in (now+.01, until-.2):
            following = dict(session._following(-1, at))
            assert following[pick.cell] == 18
            assert all(following[Cell.of(k)] == 19 for k in keys[1:])
        assert (pick.cell, 19) in session._following(-1, until+.1)


def test_worker_error_counts_survive_other_completions(tmp_path):
    from autoortho.photogrammetry.builder import Job, Outcome
    from autoortho.photogrammetry.geo import Cell, below
    from autoortho.photogrammetry.planner import Pick
    from autoortho.photogrammetry.session import Session

    with closing(Session(tmp_path, ())) as session:
        keys = below(Cell.at(22.3, 114.2).ident)
        failures = [("ValueError", "Cell exceeds geometry budget"),
                    ("ValueError", "Too many mesh pieces"),
                    ("Retry", "Mesh transfer deadline"),
                    ("Nothing", "No geometry after terrain and airport protection")]
        for key, (error, why) in zip(keys, failures):
            pick = Pick(Cell.of(key), key, 19, 2048, 100., 1., 10.)
            session.demand.picks[key] = pick
            job = session.job = Job(session.generation, pick, 19, 2048, None, whole=True)
            session._completed(Outcome(job, error=error, why=why))
        status = session.status()
        assert status["last_error"] == failures[-1][1]
        assert status["skipped"] == 1 and status["errors"] == 3
        assert status["error_counts"] == {"Cell exceeds geometry budget": 1,
                                          "Too many mesh pieces": 1, "Retry": 1}


def test_initial_metadata_denial_stays_visible_during_simulator_guards(tmp_path):
    from autoortho.photogrammetry.builder import Job, Outcome
    from autoortho.photogrammetry.geo import Cell
    from autoortho.photogrammetry.scenery import Terrain
    from autoortho.photogrammetry.session import Session

    with closing(Session(tmp_path, ())) as session:
        stream = Stream([256])
        tx = session.builder.transport = client(403, stream)
        source = r.Source(tx)
        cell = Cell.at(19.43544, -99.08530)
        with pytest.raises(r.Denied) as refused:
            source.plan(cell, 16)
        pick = NS(key=cell.ident, cell=cell)
        session.demand.picks[pick.key] = pick
        session.job = Job(session.generation, pick, 16, 512, Terrain((0.,)*9))
        session.builder.results.put(Outcome(session.job, error="Denied", why=str(refused.value)))
        session._collect()
        for guard in ("Protecting simulator frame time", "Camera updates interrupted", "Models hidden", ""):
            session.guard = guard
            status = session.status()
            assert status["denied"] and "Google HTTP 403" in status["message"]
            assert "first" in status["message"] and "3D downloads stopped" in status["message"]
            assert guard in status["message"]
            assert status["provider_stop"]["retry_after"] is False
            assert status["request_counts"] == dict(PlanetoidMetadata=1, BulkMetadata=0, NodeData=0)
            assert status["requests"] == 1 and status["source_bytes"] == 0
        assert stream.closed and not stream.received
        # A later root refresh is not the initial request.
        session.provider_stop["request"] = 2
        assert "first" not in session.status()["message"]


@pytest.mark.parametrize("saving", [False, True])
def test_cancelled_job_still_stops_source_and_replacement_worker(saving):
    from unittest.mock import Mock
    from queue import Queue
    from autoortho.photogrammetry.builder import Outcome
    from autoortho.photogrammetry.session import Session
    now = 51.
    builder = NS(damaged=Queue(), results=Queue(), trim_buffers=threading.Event(),
                 transport=NS(denial={"resource": "NodeData", "code": 403}))
    job = NS(pick=NS(key=10), cancel=threading.Event(), away=False, restoring=False)
    job.cancel.set()
    builder.results.put(Outcome(job, error="Denied", why="Google HTTP 403"))
    original = NS(builder=builder, job=job, denied="", persistent=Mock() if saving else None, restoring={},
                  _room=lambda: False)
    original._completed = lambda outcome: Session._completed(original, outcome)
    Session._collect(original)
    assert original.denied == "Google HTTP 403" and builder.trim_buffers.is_set()
    assert original.provider_stop["code"] == 403
    replacement = NS(gate=Gate(clock=lambda: now), options=None, graphics=0, goal=0, view=None, store=NS(), builder=NS(),
                     persistent=Mock() if saving else None,
                     demand=NS(no_room=set(), regroup=False), stopping=False, denied="", spare_disk=0)
    Session.configure(replacement, dict(seq=1, at=now, blocks={}, grant=0,
                                        provider_stop=original.provider_stop,
                                        options={"enabled": True}, graphics=512, stop=False))
    assert replacement.denied == original.denied
    if saving:
        original.persistent.reset.assert_called_once_with(denied=True)
        replacement.persistent.reset.assert_called_once_with(denied=True)


def test_cache_only_miss_does_not_open_transport():
    from autoortho.photogrammetry.builder import Builder, Job, Outcome, CacheMiss
    from autoortho.photogrammetry.geo import Cell
    from autoortho.photogrammetry.scenery import Terrain
    # Use the actual revision and protection checks without starting any
    # worker threads or constructing a provider.
    ctx = Builder.__new__(Builder)
    ctx.converter = ctx.transport = None
    ctx.lanes = []
    ctx._airports = lambda epoch: NS(mask=lambda cell: None)
    ctx._check = lambda *a: None
    ctx.synthetic, ctx.store = False, NS(records={})
    job = Job(5, NS(cell=Cell.at(19.43, -99.087)), 18, 1024, Terrain((0.,)*9),
              b"x"*16, cache_only=True)
    with pytest.raises(CacheMiss):
        ctx._build(job, Outcome(job))
    assert ctx.stage == "checking terrain" and ctx.transport is None


def test_fresh_credit_request_advances_only_an_eligible_heartbeat():
    from autoortho.photogrammetry.supervisor import Supervisor
    s = Supervisor.__new__(Supervisor)
    s.request, s.last_seq, s.last_credit, s.provider_stop = 16384, 3, 10., {}
    assert s._control_due(10.11, 10.19, 2)
    assert not s._control_due(10.11, 10.19, 3)  # no new status
    assert s._control_due(10.06, 10.15, 2)
    assert not s._control_due(10.04, 10.15, 2)  # don't ask the broker faster
    s.request = 0
    assert not s._control_due(10.11, 10.19, 2)
    s.request, s.provider_stop = 16384, {"code": 403}
    assert not s._control_due(10.11, 10.19, 2)
    assert s._control_due(10.19, 10.19, 3)  # keep sending normal control


@pytest.mark.parametrize("path", [r"C:\Users\ExamplePilot\X-Plane 12\Output\tiles", "/Users/ExamplePilot/Output/tiles"])
def test_worker_startup_error_reaches_parent_without_the_profile(tmp_path, monkeypatch, caplog, path):
    from unittest.mock import Mock
    from autoortho.photogrammetry import supervisor, worker

    key, replies = bytes(16), []
    sock = Mock()
    sock.sendto.side_effect = lambda data, dest: replies.append((data, ("127.0.0.1", 13002)))
    monkeypatch.setattr(worker, "channel", lambda: sock)
    monkeypatch.setenv("AO_PHOTO_PARENT", "13000/"+key.hex())
    monkeypatch.setenv("AO_PHOTO_XPLANE", str(tmp_path))

    def denied(*args, **kwargs):
        raise PermissionError(13, "Access denied", path)

    assert worker.main(session_factory=denied) == 2
    monkeypatch.setattr(supervisor.install, "xplane_root", lambda _: tmp_path)
    monkeypatch.setattr(supervisor, "channel", Mock)
    parent = supervisor.Supervisor(NS(cfg=NS(paths=NS(xplane_path=str(tmp_path)))))
    parent.boot = key
    parent.child = NS(pid=os.getpid(), poll=lambda: 2)
    parent.sock.recvfrom.side_effect = [*replies, BlockingIOError(), BlockingIOError(), BlockingIOError()]
    parent._spawn = lambda: None
    parent._run()
    assert "ExamplePilot" not in str(replies) + caplog.text + parent.fault
    assert "tiles" in caplog.text and "13" in caplog.text and "workspace" in caplog.text


def test_worker_reports_refusal_before_another_poll_or_disk_write(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from autoortho.photogrammetry import builder, worker
    from autoortho.photogrammetry.session import Session

    key, reports = bytes(16), []
    sock = Mock()
    sock.recvfrom.side_effect = BlockingIOError
    sock.sendto.side_effect = lambda data, dest: reports.append(unpack(data, key)["status"])
    monkeypatch.setattr(worker, "channel", lambda: sock)
    monkeypatch.setenv("AO_PHOTO_PARENT", "13000/"+key.hex())
    monkeypatch.setenv("AO_PHOTO_XPLANE", str(tmp_path))
    monkeypatch.setattr(builder, "Transport", lambda *a, **kw: client(429))
    observed = []

    class Refused(Session):
        def poll(self, recorder):
            self.builder._open_source()
            with pytest.raises(r.Denied):
                self.builder.transport("PlanetoidMetadata")
            observed.append(reports[-1])
            raise OSError("disk full")

    assert worker.main(session_factory=Refused) == 1
    assert observed[0].get("provider_stop", {}).get("code") == 429
    assert "Google HTTP 429" in observed[0]["message"]


@pytest.mark.parametrize("queued", [0, 130])
def test_parent_keeps_last_refusal_sent_during_worker_exit(tmp_path, monkeypatch, queued):
    from unittest.mock import Mock
    from autoortho.photogrammetry import supervisor

    broker = NS(mesh_credit=Mock(return_value=8192))
    mount = NS(cfg=NS(paths=NS(xplane_path=str(tmp_path)), photogrammetry={"enabled": True}),
               _active_mountpoints=[], _download_broker=broker)
    monkeypatch.setattr(supervisor.install, "xplane_root", lambda _: tmp_path)
    now = [10.]
    monkeypatch.setattr(supervisor, "time", NS(monotonic=lambda: now[0]))
    published = []
    monkeypatch.setattr(supervisor, "publish", lambda **status: published.append(status))
    parent = supervisor.Supervisor(mount)
    parent.sock.close()
    parent.sock = Mock()
    parent.sock.getsockname.return_value = ("127.0.0.1", 13000)
    parent.observer = NS(blockers=lambda now, share=False: {k: set() for k in ("network", "cpu", "disk")})
    parent.capacity.measure = Mock()
    parent.capacity.system_free = 4 << 30
    parent.quit.wait = lambda delay: now.__setitem__(0, now[0]+delay)
    monkeypatch.setattr(supervisor, "select", NS(select=lambda *args: parent.quit.set()))
    refusal = dict(reason="Google HTTP 429", code=429, resource="PlanetoidMetadata", request=1)
    pending = []

    def receive(size):
        if not pending:
            raise BlockingIOError
        return pending.pop(0)

    def send(pid, seq, **status):
        pending.append((packet(parent.boot, "status", pid=pid, seq=seq, request=8192, at=now[0],
                               status=status), ("127.0.0.1", 15000+pid)))

    def launch(*args, **kw):
        pid = 1+parent.restarts
        send(pid, 1, message="Starting")
        parent.capacity.last = parent.last_measure = now[0]
        parent.last_credit = now[0]-.2

        exited = False

        def poll():
            nonlocal exited
            if exited:
                return 1
            if pid == 1:
                exited = True
                for i in range(queued):
                    send(pid, i+3, message="Working")
                send(pid, 2, denied=True, provider_stop=refusal, message="Google HTTP 429")
                return 1
            if parent.quit.is_set():
                return 0
        return NS(pid=pid, poll=poll)

    parent.sock.recvfrom.side_effect = receive
    monkeypatch.setattr(supervisor.subprocess, "Popen", launch)
    parent._run()
    assert parent.restarts == 1 and parent.provider_stop == refusal
    sent = unpack(parent.sock.sendto.call_args.args[0], parent.boot)
    assert sent["grant"] == 0 and sent["provider_stop"] == refusal
    broker.mesh_credit.assert_not_called()
    assert any("Google HTTP 429" in record["message"] for record in published)


def test_surviving_parent_refuses_credit_even_if_replacement_requests_it(tmp_path, monkeypatch):
    from unittest.mock import Mock
    import time
    from autoortho.photogrammetry import supervisor
    mount = NS(cfg=NS(paths=NS(xplane_path=str(tmp_path)), photogrammetry={"enabled": True}),
               _active_mountpoints=[], _download_broker=NS(mesh_credit=Mock(return_value=8192)))
    monkeypatch.setattr(supervisor.install, "xplane_root", lambda _: tmp_path)
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *a, **kw: NS(pid=os.getpid()))
    monkeypatch.setattr(supervisor, "publish", lambda **record: None)
    control = supervisor.Supervisor(mount)
    control.sock.close()
    control.sock = Mock()
    control.sock.getsockname.return_value = ("127.0.0.1", 13000)
    control.observer = NS(blockers=lambda now, share=False: {k: set() for k in ("network", "cpu", "disk")})
    denial = dict(reason="Google HTTP 403", code=403, resource="BulkMetadata")
    for generation, status in enumerate(({"provider_stop": denial}, {}, {"provider_stop": {}})):
        control._spawn()
        now = time.monotonic()
        control.capacity.last = control.last_measure = control.last_report = now
        control.capacity.system_free = 4 << 30
        control.last_credit = now-.2
        control.sock.recvfrom.side_effect = [
            (packet(control.boot, "status", pid=os.getpid(), request=8192, at=now,
                    seq=1, status=status), ("127.0.0.1", 15000+generation)), BlockingIOError(),
        ]
        control._receive()
        assert control.request == 8192 and control.provider_stop == denial
        control._control(time.monotonic(), False)
        data, _ = control.sock.sendto.call_args.args
        sent = unpack(data, control.boot)
        assert sent["provider_stop"] == denial and sent["grant"] == 0
        assert not any(sent["blocks"].values())
    mount._download_broker.mesh_credit.assert_not_called()


@pytest.mark.parametrize("block", ["guard", "turn", "credit", "stale", "cpu", "network", "disk"])
def test_wait_buckets_charge_each_sleep_once_even_on_cancel(monkeypatch, block):
    now = [10.]
    gate = Gate(clock=lambda: now[0])
    gate.allow(block != "guard")
    gate.apply(1, now[0], {block: ["busy"]} if block in ("cpu", "network", "disk") else {}, 0)
    gate.pause_starts(block in ("turn", "guard"))
    if block == "stale":
        now[0] += 1
    stop = threading.Event()

    def cancel(timeout):
        now[0] += timeout
        stop.set()

    monkeypatch.setattr(gate.lock, "wait", cancel)
    with pytest.raises(r.Deferred):
        gate.check(stop, "cpu", "disk", "network", amount=0)
    assert gate.wait_s[block] == pytest.approx(.1)
    assert sum(gate.wait_s.values()) == pytest.approx(.1)


@pytest.mark.parametrize("fault", ["none", "denial", "open", "body"])
def test_http_timers_exclude_grants_and_include_failed_calls(monkeypatch, fault):
    t = [10.]
    monkeypatch.setattr(r.time, "perf_counter", lambda: t[0])

    def wait(n):
        t[0] += 2.

    class SlowBody(Stream):
        def __iter__(self):
            t[0] += .25
            if fault == "body":
                raise httpx.ReadTimeout("body")
            yield b"ok"

    def send(req):
        t[0] += .125
        if fault == "open":
            raise httpx.ConnectTimeout("connect")
        return httpx.Response(403 if fault == "denial" else 200,
                              headers={"content-length": "2"}, stream=SlowBody([]))

    with closing(r.Transport(wait, lambda n: None, MockCurl(send))) as tx:
        if fault == "none":
            assert tx("PlanetoidMetadata") == b"ok"
        else:
            with pytest.raises(r.Denied if fault == "denial" else r.Retry):
                tx("PlanetoidMetadata")
        assert tx.http_open_s == .125
        assert tx.http_read_s == (0 if fault in ("denial", "open") else .25)
        assert tx.requests == 1


def test_receive_counts_only_time_waiting_for_the_background_group(tmp_path, monkeypatch):
    """A group spans two jobs. Both wait for it, only the second sees it finish."""
    from autoortho.photogrammetry.builder import Builder, Job, Outcome
    from autoortho.photogrammetry.scenery import Terrain
    from autoortho.photogrammetry.store import Store
    from autoortho.photogrammetry.geo import Cell
    from autoortho.photogrammetry.protocol import State

    now = [1.]
    gate = Gate(clock=lambda: now[0])
    with closing(Store(tmp_path, 1 << 30)) as store, closing(Builder(tmp_path, (), store, gate)) as b:
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        b._check = lambda *args: None
        b._airports = lambda epoch: NS(mask=lambda cell: None)
        b.transport = tx = client(200)
        a, z = "NodeData/pb=!1", "NodeData/pb=!2"
        flight = tx.flight = r.Flight(tx._wave, (a, z), {}, tx.receiving)
        monkeypatch.setattr(r.time, "perf_counter", lambda: now[0])
        wave = r._Wave(tx)
        wave.deliver = lambda response: None

        def arrive(timeout):
            now[0] += .25
            flight.arrive(flight.take(), b"body")

        monkeypatch.setattr(flight.lock, "wait", arrive)

        def receive(*args):
            path = a if a in flight.paths else z
            assert tx(path) == b"body"
            now[0] += .125  # Decode while the connection is still in use.
            if path == z:
                wave.finish()
            raise r.Unavailable()

        monkeypatch.setattr(b, "_receive", receive)
        try:
            for _ in range(2):
                j = Job(1, NS(cell=Cell.at(20, 30)), 16, 512, Terrain((0.,)*9))
                out = Outcome(j)
                with pytest.raises(r.Unavailable):
                    b._build(j, out)
                assert out.http_s == .25
                assert out.local_s == .125
        finally:
            tx.flight = None
        assert tx.http_open_s + tx.http_read_s == b.receiving_s == .75
        assert b.receive_local_s == .25
        tx.close()


def test_comparison_counts_repeated_wire_bytes_without_paths_in_reports(monkeypatch):
    monkeypatch.setenv("AO_PHOTO_FEED", "0")
    with closing(client(200)) as tx:
        for path in ("!1", "!2", "!1"):
            tx("NodeData/pb="+path)
        assert tx.bytes == 60 and tx.repeat_bytes == 20 and not tx.repeat_limit
    monkeypatch.delenv("AO_PHOTO_FEED")
    with closing(client(200)) as tx:
        tx("NodeData/pb=!1")
        assert tx.seen_nodes is None and not tx.repeat_bytes


def test_gate_reports_wait_time_of_the_caller_only(monkeypatch):
    now = [0.]
    gate = Gate(clock=lambda: now[0])
    stop = threading.Event()
    waits = []

    def wake(timeout):
        now[0] += .0625
        stop.set()

    def other_lane():
        with pytest.raises(r.Deferred):
            gate.check(stop, "network")
        waits.append(gate.waited_s)

    monkeypatch.setattr(gate.lock, "wait", wake)
    lane = threading.Thread(target=other_lane)
    lane.start()
    lane.join(2)
    assert waits == [.0625]
    assert gate.waited_s == 0.
    assert gate.wait_s["guard"] == .0625


def test_failed_receive_charges_only_exclusive_elapsed_time(tmp_path, monkeypatch):
    from autoortho.photogrammetry.builder import Builder, Job, Outcome
    from autoortho.photogrammetry.scenery import Terrain
    from autoortho.photogrammetry.store import Store
    from autoortho.photogrammetry.geo import Cell

    now = [1.]
    gate = Gate(clock=lambda: now[0])
    gate.allow(True)
    gate.apply(1, now[0], {}, 0)
    stop = threading.Event()
    with closing(Store(tmp_path, 1 << 30)) as store, closing(Builder(tmp_path, (), store, gate)) as b:
        from autoortho.photogrammetry.protocol import State
        store.reconcile(State(0, 1, 1, {}, {}, {}))
        b._check = lambda *args: None
        b._airports = lambda epoch: NS(mask=lambda cell: None)
        b.transport = tx = client(403)

        def wake(timeout):
            now[0] += .0625
            gate.apply(2, now[0], {}, 32768)

        def fail(*args):
            gate.check(stop, "network", amount=0)
            now[0] += .125
            tx.http_open_s += .125
            now[0] += .25
            tx.http_read_s += .25
            now[0] += .5
            raise r.Denied("Refused")

        monkeypatch.setattr(gate.lock, "wait", wake)
        monkeypatch.setattr(r.time, "perf_counter", lambda: now[0])
        monkeypatch.setattr(b, "_receive", fail)
        j = Job(1, NS(cell=Cell.at(20, 30)), 16, 512, Terrain((0.,)*9))
        out = Outcome(j)
        with pytest.raises(r.Denied):
            b._build(j, out)
        assert out.http_s == .375
        assert out.local_s == b.receive_local_s == .5
        assert out.wait_s == b.receive_wait_s == gate.wait_s["credit"] == .0625
        assert b.receiving_s == out.transfer_s == .9375
