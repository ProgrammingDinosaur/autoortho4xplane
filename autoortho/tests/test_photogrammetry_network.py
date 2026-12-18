"""Shared byte budgets, on-path pressure, bounded decoding and provider faults."""
import asyncio
import os
from types import SimpleNamespace as NS
import threading

import httpx
import pytest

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
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(code, headers=headers, stream=stream or Stream([20]))
    return r.Transport(check, lambda n: None, httpx.MockTransport(handler))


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
        tx("PlanetoidMetadata")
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


@pytest.mark.parametrize("headers", [{"content-encoding": "gzip"},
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


def test_generation_change_draining_and_no_imagery_reconfiguration():
    class Peer:
        changing = False
        def mesh_credit(self, n, timeout):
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

    tx = r.Transport(lambda n: None, lambda n: None, httpx.MockTransport(response), lambda: t[0])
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
            tx("PlanetoidMetadata")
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


def test_process_gauges_must_come_from_the_expected_launcher():
    from autoortho.photogrammetry.supervisor import _launcher
    assert _launcher(os.getpid(), {os.getpid()}) == (os.getpid(), None)
    for invalid in (-1, False, 0, "bad", 1 << 50, os.getpid()):
        with pytest.raises(ValueError):
            _launcher(invalid, ())
