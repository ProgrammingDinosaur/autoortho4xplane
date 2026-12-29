"""Local TLS / HTTP/2 fixture for the real native transfer loop."""
from contextlib import closing
import os
import shutil
import time

import pytest

from tools.photogrammetry.loopback import Fixture, certificate

from autoortho.photogrammetry import rocktree as r


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("OpenSSL CLI required for the temporary loopback certificate")
    root = tmp_path_factory.mktemp("h2")
    return certificate(root, openssl)


@pytest.fixture
def endpoint(tls, monkeypatch):
    from curl_cffi import Curl, CurlOpt

    def use_test_ca(handle):
        handle.setopt(CurlOpt.CAINFO, os.fsencode(tls[0]))

    monkeypatch.setattr(Curl, "_ensure_cacert", use_test_ca)
    with closing(Fixture(tls)) as server:
        monkeypatch.setattr(r, "BASE", server.url)
        yield server


def paths(n):
    return [f"NodeData/pb=!1s{i}" for i in range(n)]


def test_three_connections_fill_only_when_needed(endpoint, monkeypatch):
    monkeypatch.setenv("AO_PHOTO_CONNECTIONS", "3")
    endpoint.delay = .18
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        assert tx.width() == 1
        tx("PlanetoidMetadata")
        tx.stream_limit, tx.window, tx.more = lambda: 288, 288, lambda: True
        for width, peaks in ((96, [96]), (192, [96, 96]), (288, [96, 96, 96])):
            group = paths(width)
            assert tx.mesh_wave(group) == {p: p.encode() for p in group}
            assert endpoint.peaks == peaks
            assert endpoint.connections == tx.client.connections == len(peaks)


@pytest.mark.parametrize("count", [1, 2, 3])
def test_connection_limit_and_cooldown_probe(endpoint, monkeypatch, count):
    monkeypatch.setenv("AO_PHOTO_CONNECTIONS", str(count))
    endpoint.delay = .15
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        tx.stream_limit, tx.window, tx.more = lambda: 288, 288, lambda: True
        assert tx.width() == 96*count
        assert len(tx.mesh_wave(paths(96*count))) == 96*count
        assert endpoint.peaks == [96]*count
        tx.window = 288  # A full line before the pause.
        tx.until = time.monotonic()-1
        assert tx.width() == 1
        assert tx("PlanetoidMetadata") == b"PlanetoidMetadata"
        assert tx.width() == 96*count
        assert len(tx.mesh_wave(paths(96*count))) == 96*count
        assert endpoint.peaks == [96]*count


def test_refusal_on_one_of_three_connections_stops_the_receiver(endpoint, monkeypatch):
    monkeypatch.setenv("AO_PHOTO_CONNECTIONS", "3")
    endpoint.delay = .2
    events = []
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        tx.on_denied = lambda: events.append((tx.requests, tx.bytes))
        tx.stream_limit, tx.window, tx.more = lambda: 288, 288, lambda: True
        endpoint.responses[paths(96)[-1]] = 403, b"no"
        flight = running(tx, 900, 288)
        assert flight.done.wait(5) and isinstance(flight.error, r.Denied)
        assert endpoint.peaks == [96]*3 and tx.denial["code"] == 403
        with pytest.raises(r.Denied):
            tx("PlanetoidMetadata")
        assert events == [(tx.requests, tx.bytes)]
        assert tx.requests < 901


@pytest.mark.parametrize("order", ["before", "after", "expired"])
def test_only_a_new_probe_can_clear_retry_after(monkeypatch, order):
    now = [10.]
    with closing(r.Transport(lambda n: None, lambda n: None, clock=lambda: now[0])) as tx:
        tx.h2, tx.window, tx.stream_limit, tx.more = True, 8, lambda: 8, lambda: True

        def finish(requests, streams):
            good, busy, *_ = [next(requests)[2] for _ in range(8)]
            good.header(b"HTTP/2 200 OK\r\n")
            good.header(b"\r\n")
            good.write(b"data")
            if order == "before":
                good.complete()
            busy.header(b"HTTP/2 503 Busy\r\n")
            busy.header(b"Retry-After: 120\r\n")
            with pytest.raises(r.Retry) as error:
                busy.header(b"\r\n")
            if order == "expired":
                now[0] = 131.
            if order != "before":
                good.complete()
            assert tx.until == 130.
            assert next(requests, None) is None
            raise error.value

        monkeypatch.setattr(tx.client, "get_many", finish)
        batch = paths(16)
        with pytest.raises(r.Retry):
            tx._wave(batch, r.Flight(None, batch, {}, None))
        assert tx.until == 130. and tx.requests == 8 and tx.width() == 1


@pytest.mark.parametrize("index", [0, 95, 191, 287])
def test_retry_after_holds_every_connection_until_a_serial_probe(endpoint, monkeypatch, index):
    monkeypatch.setenv("AO_PHOTO_CONNECTIONS", "3")
    endpoint.delay = .15
    now = [10.]
    with closing(r.Transport(lambda n: None, lambda n: None, clock=lambda: now[0])) as tx:
        tx("PlanetoidMetadata")
        tx.stream_limit, tx.window, tx.more = lambda: 288, 288, lambda: True
        endpoint.responses[paths(288)[index]] = 503, b"busy", ("retry-after", "120")
        flight = running(tx, 900, 288)
        assert flight.done.wait(5) and isinstance(flight.error, r.Retry)
        assert endpoint.peaks == [96]*3 and tx.until == 130.
        sent = tx.requests
        for resource in ("PlanetoidMetadata", paths(1)[0]):
            with pytest.raises(r.Deferred):
                tx(resource)
        assert sent == tx.requests and tx.width() == 1
        now[0] = 130.
        assert tx("PlanetoidMetadata") == b"PlanetoidMetadata"
        assert tx.requests == sent+1 and not tx.until and tx.width() == 2


@pytest.mark.parametrize("code", [401, 403, 429, 451])
def test_refusal_on_the_probe_stays_final(endpoint, code):
    now = [10.]
    with closing(r.Transport(lambda n: None, lambda n: None, clock=lambda: now[0])) as tx:
        endpoint.responses["PlanetoidMetadata"] = 503, b"busy", ("retry-after", "120")
        for start in (10., 130.):
            now[0] = start
            with pytest.raises(r.Retry):
                tx("PlanetoidMetadata")
            assert tx.until == start+120
        endpoint.responses["PlanetoidMetadata"] = code, b"stop"
        for start in (250., 1000.):
            now[0] = start
            with pytest.raises(r.Denied):
                tx("PlanetoidMetadata")
        assert tx.requests == 3 and tx.denial["code"] == code


def test_pause_while_waiting_to_open_also_stops_first_request(endpoint):
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx.before_read = lambda n: tx._retry_after("120")
        with pytest.raises(r.Deferred):
            tx("PlanetoidMetadata")
        assert not endpoint.paths and not tx.requests


def test_stopped_callback_is_handled_before_any_refill(monkeypatch):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import curl_lane as lane

    handle = NS(_get_callback_exception=lambda: r.Retry("Busy"))
    client = object.__new__(lane.CurlLane)
    client.multi, client.running, client.left = None, [1], None
    monkeypatch.setattr(lane, "lib", NS(curl_multi_perform=lambda *a: 0,
                                        curl_multi_info_read=lambda *a: lane.ffi.NULL))
    with pytest.raises(r.Retry, match="Busy"):
        client._drive({1: (handle, NS(stamp=None))}, feed=lambda: pytest.fail("Refilled after abort"))


def test_broken_connection_preserves_other_streams(endpoint, monkeypatch):
    monkeypatch.setenv("AO_PHOTO_CONNECTIONS", "3")
    endpoint.delay = .35
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        tx.stream_limit, tx.window, tx.more = lambda: 288, 288, lambda: True
        flight = running(tx, 400, 288)
        while endpoint.peaks != [96]*3:
            assert not flight.done.wait(.005)
        endpoint.disconnect.add(1)
        assert flight.done.wait(5) and isinstance(flight.error, r.Retry)
        bodies = flight.collect()
        assert len(bodies) >= 192 and all(v == k.encode() for k, v in bodies.items())
        assert tx("PlanetoidMetadata") == b"PlanetoidMetadata"


@pytest.mark.parametrize("mbps,maximum", [(10, 16), (25, 40), (50, 80), (100, 96), (1000, 288)])
@pytest.mark.parametrize("latency", [.03, .15])
def test_growth_requires_a_full_round_at_speed(monkeypatch, mbps, maximum, latency):
    """One response per slot, each carrying four 16 KiB chunks."""
    from types import SimpleNamespace as NS

    now = 10.
    clock = lambda: now
    monkeypatch.setattr(r, "time", NS(perf_counter=clock, monotonic=clock))
    chunk = bytes(r.CHUNK)
    widths = []

    def serve(requests, streams):
        nonlocal now
        active = []
        line = now
        while True:
            while len(active) < streams and (item := next(requests, None)):
                response = item[2]
                response.resume()
                active.append((now+latency, response))
            if not active:
                return
            widths.append(len(active))
            due, response = active.pop(0)
            line = now = max(due, line) + 4*len(chunk)/(125000*mbps)
            response.header(b"HTTP/2 200\r\n")
            response.header(b"Content-Length: 65536\r\n")
            response.header(b"\r\n")
            for _ in range(4):
                response.write(chunk)
            response.pause()
            response.complete()

    lane = NS(get_many=serve, capacity=288)
    tx = r.Transport(lambda n: None, lambda n: None, transport=lane, clock=clock)
    tx.h2, tx.window, tx.stream_limit, tx.more = True, 8, lambda: 288, lambda: True
    group = paths(24)
    flight = r.Flight(tx._wave, group, {}, lambda active: None)
    flight.waiting.extend(paths(850)[24:])
    tx._wave(group, flight)
    assert len(flight.collect()) == 850 and not flight.held
    assert max(widths) <= maximum
    if mbps == 1000:
        assert max(widths) == 288
        assert widths.index(96) < widths.index(192) < widths.index(288)
        tx.pace = 100*125000  # A user or governor limit applies even to a warm receiver.
        assert tx.width() == 96


def test_rate_cut_blocks_refill_before_the_old_round_ends():
    from types import SimpleNamespace as NS

    def serve(requests, streams):
        active = [next(requests)[2] for _ in range(288)]
        assert next(requests, None) is None
        tx.pace = 100*125000
        while active:
            response = active.pop()
            response.resume()
            response.header(b"HTTP/2 200\r\n")
            response.header(b"\r\n")
            response.write(b"m")
            response.complete()
            following = next(requests, None)
            if len(active) >= 96:
                assert following is None and tx.parallel_requests == 288
            elif following:
                active.append(following[2])

    lane = NS(get_many=serve, capacity=288)
    tx = r.Transport(lambda n: None, lambda n: None, transport=lane)
    tx.h2, tx.window, tx.stream_limit, tx.more = True, 288, lambda: 288, lambda: True
    group = paths(300)
    flight = r.Flight(tx._wave, group, {}, lambda active: None)
    tx._wave(group, flight)
    assert len(flight.collect()) == 300


@pytest.mark.parametrize("width", [2, 4, 8])
def test_overlap_on_one_verified_connection(endpoint, width):
    charged = []
    with closing(r.Transport(charged.append, lambda n: None)) as tx:
        assert tx("PlanetoidMetadata") == b"PlanetoidMetadata"
        assert tx.h2 and tx.width() == 4
        tx.stream_limit = lambda: width
        tx.window = width
        for p in paths(width):
            endpoint.responses[p] = 200, p.encode()*4300
        start = time.perf_counter()
        data = tx.mesh_wave(paths(width))
        elapsed = time.perf_counter()-start
        assert data == {k: v[1] for k, v in endpoint.responses.items()}
        assert endpoint.connections == tx.client.connections == 1
        assert endpoint.peak == width
        assert tx.http2_responses == width+1
        assert tx.bytes == sum(charged) and max(charged) <= r.CHUNK
        assert tx.http_open_s + tx.http_read_s < elapsed + .2
        assert max(endpoint.paths.values()) == 1


@pytest.mark.parametrize("code", [403, 429])
def test_wave_refusal_is_terminal(endpoint, code):
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        endpoint.responses[paths(2)[1]] = code, b"denied"
        with pytest.raises(r.Denied):
            tx.mesh_wave(paths(2))
        assert tx.denial["code"] == code and tx.denial["request"] == 3
        with pytest.raises(r.Denied):
            tx.mesh_wave(paths(2))
        with pytest.raises(r.Denied):
            tx("PlanetoidMetadata")
        assert tx.requests == sum(endpoint.paths.values()) == 3


def test_paced_loopback_measures_streams_on_one_shared_line(endpoint):
    trace = []
    endpoint.trace, endpoint.rate = trace, 1_000_000
    group = paths(4)
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        for path in group:
            endpoint.responses[path] = 200, b"x"*100_000
        assert tx.mesh_wave(group) == {p: endpoint.responses[p][1] for p in group}
    assert endpoint.connections == 1
    starts = {sid: (at, path) for at, sid, path in trace if path in group}
    ends = {sid: at for at, sid, path in trace if path is None and sid in starts}
    assert starts.keys() == ends.keys()
    assert {path for _, path in starts.values()} == set(group)
    # The last frame can be handed to the socket at the beginning of its slot.
    assert max(ends.values())-min(starts.values())[0] >= .38


def test_loopback_charges_each_socket_and_the_whole_line(endpoint, monkeypatch):
    monkeypatch.setenv("AO_PHOTO_CONNECTIONS", "2")
    endpoint.trace, endpoint.rate, endpoint.connection_rate = [], 6_000_000, 4_000_000
    endpoint.delay = .15
    payload = bytes(12000)
    endpoint.respond = lambda p: (200, payload)
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        endpoint.trace.clear()
        tx.stream_limit, tx.window = lambda: 192, 192
        assert len(tx.mesh_wave(paths(192))) == 192
    opened = {sid: t for t, sid, path in endpoint.trace if path}
    ended = {sid: t for t, sid, path in endpoint.trace if path is None and sid in opened}
    assert endpoint.peaks == [96, 96] and opened.keys() == ended.keys()
    for socket in (0, 1, None):
        ids = [sid for sid in opened if socket is None or sid >> 32 == socket]
        rate = endpoint.rate if socket is None else endpoint.connection_rate
        span = max(ended[sid] for sid in ids)-min(opened[sid] for sid in ids)
        assert span >= endpoint.delay + (len(ids)-1)*len(payload)/rate


def test_adaptation_and_fallback(endpoint, monkeypatch):
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        assert tx.width() == 1
        tx("PlanetoidMetadata")
        tx.mesh_wave(paths(2))
        assert tx.width() == 4
        tx.stream_limit = lambda: 1
        assert tx.width() == 1
        with pytest.raises(r.Deferred):
            tx.mesh_wave(paths(2))
        assert tx.requests == 3
        tx.stream_limit = lambda: 4
        tx.before_read = lambda n: time.sleep(.025) if n else None
        tx.mesh_wave(paths(4))
        assert tx.width() == 2
        tx.until = time.monotonic()+60
        with pytest.raises(r.Deferred):
            tx.mesh_wave(paths(2))
        assert tx.requests == 7
        tx.until = 0
        tx.h2 = False
        assert tx.width() == 1


@pytest.mark.parametrize("failure", ["aggregate", "missing", "cancel"])
def test_group_fault_drains_completions_and_allows_clean_recovery(endpoint, monkeypatch, failure):
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        if failure == "aggregate":
            monkeypatch.setattr(r, "WAVE_BODY", 20)
            exc = ValueError
        elif failure == "missing":
            endpoint.responses[paths(2)[1]] = 404, b"missing"
            exc = r.Missing
        else:
            tx.cancelled = lambda: True
            exc = r.Deferred
        with pytest.raises(exc):
            tx.mesh_wave(paths(2))
        tx.cancelled = lambda: False
        assert tx("PlanetoidMetadata") == b"PlanetoidMetadata"
        assert not tx.denied


def test_real_mesh_packets_and_parent_reuse_over_multiplexed_tls(endpoint):
    import numpy as np
    from autoortho.tests.test_photogrammetry_refinement import CELL, District

    data = District()
    endpoint.delay = .01
    work = data.plan(CELL, 18)
    for node, _ in work:
        endpoint.responses[node.resource()] = 200, data.fetch(node.resource())
    expected = District().pieces(CELL, 18)
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        data.get = tx
        data.pieces(CELL, 16)
        pieces = data.pieces(CELL, 18)
        assert endpoint.connections == 1 and endpoint.peak == 4
        assert tx.parallel_requests == 20 and data.packet_hits == 1
        assert max(endpoint.paths.values()) == 1
        assert len(pieces) == len(expected)
        for a, b in zip(pieces, expected):
            assert a.jpeg == b.jpeg
            for attr in ("xyz", "faces", "uv"):
                np.testing.assert_array_equal(getattr(a, attr), getattr(b, attr))


@pytest.mark.parametrize("streams", (8, 16, 32, 64, r.MAX_STREAMS))
def test_streams_refill_as_they_end_without_exceeding_the_limit(endpoint, streams):
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        tx.stream_limit, tx.window, tx.more = (lambda: streams), streams, lambda: True
        size = 3*streams
        assert tx.width() == streams and tx.depth() == size <= r.MAX_WAVE
        for i, p in enumerate(paths(size)):
            endpoint.responses[p] = 200, p.encode()*(300+900*(i % 5))
        data = tx.mesh_wave(paths(size))
        assert list(data) == paths(size)
        assert data == {p: endpoint.responses[p][1] for p in paths(size)}
        assert endpoint.peak == tx.peak_streams == streams and tx.waves == 1
        assert endpoint.connections == tx.client.connections == 1 and len(tx.client.pool) == streams
        assert max(endpoint.paths.values()) == 1 and tx.request_counts["NodeData"] == size
        # Fewer streams for any reason ends the long groups as well.
        tx.window = 4
        assert tx.depth() == 4
        with pytest.raises(r.Deferred, match="reduced"):
            tx.mesh_wave(paths(8))


def test_slow_background_round_leaves_the_model_in_progress(endpoint):
    """The next batch was sized before the previous one reduced the window."""
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        jobs = paths(8)
        tx.window = 4
        tx.launch(jobs[:4], {})
        assert tx.flight.done.wait(3) and not tx.flight.error
        tx.window = 2  # Observed on the 10 Mbit/s replay after waiting for imagery.
        assert list(tx.mesh_wave(jobs[4:])) == jobs[4:6]
        assert list(tx.mesh_wave(jobs[6:])) == jobs[6:]
        assert max(endpoint.paths.values()) == 1


def test_group_ends_early_instead_of_waiting_for_permission(endpoint):
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        left = [5]
        tx.stream_limit, tx.window = (lambda: 8), 8
        tx.more = lambda: left.append(left.pop()-1) or left[0] >= 0
        for p in paths(24):
            endpoint.responses[p] = 200, p.encode()*400
        data = tx.mesh_wave(paths(24))
        assert list(data) == paths(13)          # Eight at the start, five more.
        assert set(endpoint.paths) == {"PlanetoidMetadata", *paths(13)}
        assert tx.width() == 8 and not tx.denied
        # One refusal still ends the session, whichever stream receives it.
        tx.more = lambda: True
        endpoint.responses[paths(24)[11]] = 403, b"no"
        with pytest.raises(r.Denied):
            tx.mesh_wave(paths(24))
        before = tx.requests
        with pytest.raises(r.Denied):
            tx.mesh_wave(paths(2))
        assert tx.requests == before and tx.denial["code"] == 403


def running(tx, count, first=24):
    """One group that grows to so many packets, like the receiver fills it."""
    todo = paths(count)
    tx.launch(tuple(todo[:first]), {})
    while not tx.flight.extend(tuple(todo[first:]), {}):
        assert not tx.flight.done.wait(.001)
    return tx.flight


def test_a_running_group_gets_more_streams_as_long_as_the_line_takes_them(endpoint):
    """Groups take seconds. The streams of their start would leave the line half empty."""
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        tx.stream_limit, tx.window, tx.more = (lambda: r.MAX_STREAMS), r.BUSY, lambda: True
        flight = running(tx, 600)
        assert flight.done.wait(20) and not flight.error and len(flight.collect()) == 600
        assert tx.waves == 1 and tx.peak_streams == tx.window == r.MAX_STREAMS
        # How many overlap at the server depends on its speed. It has to be far more than at the start.
        assert 4*r.BUSY < endpoint.peak <= r.MAX_STREAMS
        assert endpoint.connections == 1 and max(endpoint.paths.values()) == 1


def test_a_running_group_follows_a_lower_limit(endpoint):
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        limit = [r.MAX_STREAMS]
        tx.stream_limit, tx.window, tx.more = (lambda: limit[0]), r.MAX_STREAMS, lambda: True
        flight = running(tx, 900, 192)
        while len(flight.bodies) < 200:
            assert not flight.done.wait(.001)
        limit[0] = 16
        while len(flight.bodies) < 500:  # The round that is on its way ends first.
            assert not flight.done.wait(.001)
        endpoint.peak = 0
        assert flight.done.wait(20) and not flight.error
        assert 1 <= endpoint.peak <= 16


def test_a_running_group_gives_way_and_comes_back(endpoint):
    """Waiting for permission takes streams away at once, and they return as fast."""
    wait = [0.]
    with closing(r.Transport(lambda n: n and time.sleep(wait[0]), lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        tx.stream_limit, tx.window, tx.more = (lambda: 64), 64, lambda: True
        flight = running(tx, 1200, 192)
        while len(flight.bodies) < 200:
            assert not flight.done.wait(.001)
        wait[0] = .01
        least = 64
        until = time.monotonic()+15
        while least > r.BUSY and time.monotonic() < until:
            assert not flight.done.wait(.001)
            least = min(least, tx.window)
        assert least == r.BUSY
        wait[0] = 0.
        assert flight.done.wait(20) and not flight.error
        # On a busy computer the group can end before it also grows to MAX_STREAMS.
        assert tx.waves == 1 and tx.window >= 64


def test_a_running_group_does_not_queue_up_on_a_slow_line(endpoint):
    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        endpoint.respond = lambda path: time.sleep(.04) or (200, path.encode())
        tx.stream_limit, tx.window, tx.more = (lambda: 64), r.BUSY, lambda: True
        flight = running(tx, 80)
        assert flight.done.wait(30) and not flight.error
        assert r.BUSY <= tx.peak_streams <= 32


def test_poll_skips_pretransfer_queries_until_a_timeout_is_possible(monkeypatch):
    """A new stream cannot be late yet, even on an already open connection."""
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import curl_lane as lane

    asked = []
    response = NS(stamp=10., reading=False, check_cancelled=lambda: None)
    handle = NS(getinfo=lambda info: asked.append(info) or .25)
    client = object.__new__(lane.CurlLane)
    client.multi, client.running, client.left = None, [1], None
    active = {1: (handle, response)}
    now = [10.1]

    def poll(multi, extra, n, timeout, ready):
        assert timeout == lane.POLL_MS
        active.clear()

    monkeypatch.setattr(lane.time, "perf_counter", lambda: now[0])
    monkeypatch.setattr(lane, "lib", NS(curl_multi_perform=lambda *a: 0, curl_multi_poll=poll,
                                        curl_multi_info_read=lambda *a: lane.ffi.NULL))
    client._drive(active)
    assert not asked
    now[0] = 10. + lane.READ_TIMEOUT + .125
    active[1] = handle, response
    client._drive(active)
    assert asked == [lane.CurlInfo.PRETRANSFER_TIME]
    now[0] += .25
    with pytest.raises(lane.CurlError, match="timed out"):
        client._drive({1: (handle, response)})


def test_paused_callback_propagates_before_libcurl_reports_done(monkeypatch):
    """A deferred credit callback can precede the HTTP/2 completion message."""
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import curl_lane as lane

    pending = r.Deferred("Waiting for imagery")
    response = NS(stamp=None, reading=True)
    handle = NS(_get_callback_exception=lambda: pending)
    client = object.__new__(lane.CurlLane)
    client.multi, client.running, client.left = None, [1], None
    monkeypatch.setattr(lane, "lib", NS(curl_multi_perform=lambda *a: 0,
                                        curl_multi_info_read=lambda *a: lane.ffi.NULL))
    with pytest.raises(r.Deferred) as error:
        client._drive({1: (handle, response)})
    assert error.value is pending


def test_wave_deadlines_exclude_grant_waits_but_age_each_stream(monkeypatch):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import curl_lane as lane

    now, probes = [10.], []
    clock = NS(perf_counter=lambda: now[0])
    monkeypatch.setattr(r, "time", clock)
    monkeypatch.setattr(lane, "time", clock)
    tx = r.Transport(lambda n: now.__setitem__(0, now[0]+3), lambda n: None, transport=NS(),
                     cancelled=lambda: probes.append(now[0]))
    wave = r._Wave(tx)
    a, b = wave.responses = [r._Response(tx, "NodeData", 0., 0., wave) for _ in range(2)]
    a.reading = b.reading = True
    a.resume()
    wave.reserve(1)  # Both the socket and the timer were suspended for three seconds.
    now[0] += 1.
    b.resume()
    client = object.__new__(lane.CurlLane)
    client.multi, client.running, client.left = None, [1], None
    active = {1: (None, b), 2: (None, a)}
    monkeypatch.setattr(lane, "lib", NS(curl_multi_perform=lambda *args: 0, curl_multi_poll=lambda *args: active.clear(),
                                        curl_multi_info_read=lambda *args: lane.ffi.NULL))
    client._drive(active)
    assert probes == [14.]
    now[0] = 15.6
    active.update({1: (None, b), 2: (None, a)})
    with pytest.raises(lane.CurlError, match="timed out"):
        client._drive(active)


@pytest.mark.parametrize("fail_at", [1, 4, 7])
def test_mid_wave_credit_interruption_keeps_the_lane_reusable(endpoint, fail_at):
    # Abort from a real curl-cffi body or header callback. The same session
    # must still be able to make an ordinary request after a fresh grant.
    count = 0
    def check(n):
        nonlocal count
        if n:
            count += 1
            if count == fail_at:
                raise r.Deferred("Imagery is busy")

    with closing(r.Transport(lambda n: None, lambda n: None)) as tx:
        tx("PlanetoidMetadata")
        for p in paths(4):
            endpoint.responses[p] = (200, b"a" * (84*1024))
        tx.window = 4
        tx.before_read = check
        with pytest.raises(r.Deferred, match="Imagery is busy"):
            tx.mesh_wave(paths(4))
        assert not tx.denied and not tx.until
        tx.before_read = lambda n: None
        assert tx("PlanetoidMetadata") == b"PlanetoidMetadata"


@pytest.mark.parametrize("code", [200, 403, 429, 404])
def test_credit_hint_requires_real_mesh_traffic_and_always_ends(endpoint, code):
    seen, charged = [], []
    with closing(r.Transport(charged.append, lambda n: None)) as tx:
        tx.opening = seen.append
        endpoint.responses["PlanetoidMetadata"] = 200, b"M"*(40*1024)
        tx("PlanetoidMetadata")
        assert not seen
        tx.mesh_wave(paths(2))
        assert not any(seen)
        for p in paths(2):
            endpoint.responses[p] = 200, b"x"*(84*1024)
        tx.mesh_wave(paths(2))
        assert not any(seen)
        seen.clear()
        tx.stream_limit = lambda: 1
        with pytest.raises(r.Deferred):
            tx.mesh_wave(paths(2))
        assert not seen
        tx.stream_limit = lambda: 2
        if code == 200:
            tx.mesh_wave(paths(2))
            assert tx.bytes == sum(charged)
        else:
            endpoint.responses[paths(2)[0]] = code, b"no"
            with pytest.raises(r.Missing if code == 404 else r.Denied):
                tx.mesh_wave(paths(2))
        assert seen == [True, False]
        assert tx.denied == (code in (403, 429))
