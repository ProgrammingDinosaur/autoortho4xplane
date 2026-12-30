"""Real curl-cffi callbacks against a private loopback HTTP server."""
from contextlib import closing
import gzip
import os

import pytest

from autoortho.photogrammetry import rocktree as r
from autoortho.tests.photo_curl import local_server


def send(h, payload, code=200, **headers):
    h.send_response(code)
    h.send_header("Content-Length", str(len(payload)))
    for k, v in headers.items():
        h.send_header(k.replace("_", "-"), v)
    h.end_headers()
    h.wfile.write(payload)


def test_native_transfer_reuses_socket_without_cookies_and_counts_wire_bytes(monkeypatch):
    from curl_cffi import Curl

    profiles = []
    original = Curl.impersonate

    def record_profile(self, target, default_headers):
        profiles.append((target, default_headers))
        return original(self, target, default_headers=default_headers)

    monkeypatch.setattr(Curl, "impersonate", record_profile)
    data = os.urandom(72000) + bytes(200000)
    packed = gzip.compress(data)
    mesh = os.urandom(97000)

    def reply(h):
        if "NodeData" in h.path:
            send(h, mesh)
        else:
            h.wfile.write(b"HTTP/1.1 103 Early Hints\r\nContent-Encoding: br\r\n\r\n")
            send(h, packed, Content_Encoding="gzip", Set_Cookie="private=value")

    grants, charges = [], []
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    with local_server(monkeypatch, reply) as calls, closing(r.Transport(grants.append, charges.append)) as tx:
        assert tx("PlanetoidMetadata") == data
        assert tx("NodeData/pb=!1") == mesh
        assert tx("BulkMetadata/pb=!2") == data
        assert len(calls) == 3 and len({a for a, _, _ in calls}) == 1
        assert profiles == [("firefox155", True)] * 3
        for _, _, h in calls:
            assert h["User-Agent"].endswith("Firefox/155.0")
            assert h.get_all("Sec-Fetch-Dest") == ["empty"]
            assert h.get_all("Sec-Fetch-Mode") == ["cors"]
            assert h.get_all("TE") == ["trailers"]
            assert "Priority" not in h
            for key, value in r.BROWSER_HEADERS.items():
                assert h.get_all(key) == [value]
        assert all("Cookie" not in h for _, _, h in calls)
        assert [h["Accept-Encoding"] for _, _, h in calls] == ["gzip", "identity", "gzip"]
        assert tx.gzip_wire_bytes == 2*len(packed) and tx.gzip_decoded_bytes == 2*len(data)
        assert tx.bytes == sum(charges) == sum(grants) == len(mesh) + 2*len(packed)
        assert max(grants) <= r.CHUNK and grants.count(0) == 3
        assert tx.http_read_s > 0 and tx.http_open_s > 0
        assert tx.client.connections == 1
        assert tx.http1_responses == 3 and tx.http2_responses == 0
        tx.window, tx.stream_limit = 288, lambda: 288
        assert tx.width() == tx.depth() == 1
        with pytest.raises(ValueError):
            tx.mesh_wave(["NodeData/pb=!1", "NodeData/pb=!2"])
        assert len(calls) == 3


@pytest.mark.parametrize("code", [302, 401, 403, 429, 451])
def test_native_status_veto_stops_the_session_before_body(monkeypatch, code):
    def reply(h):
        send(h, bytes(200000), code, Location="/other", Retry_After="120", Content_Encoding="br")

    grants = []
    with local_server(monkeypatch, reply) as calls, closing(r.Transport(grants.append, pytest.fail)) as tx:
        with pytest.raises(r.Denied):
            tx("BulkMetadata/pb=!1")
        with pytest.raises(r.Denied):
            tx("NodeData/pb=!2")
        assert len(calls) == tx.requests == 1 and tx.bytes == 0 and grants == [0]
        assert tx.denial == dict(code=code, resource="BulkMetadata", request=1,
                                 previous_gap_s=None, retry_after=True)


@pytest.mark.parametrize("fault", ["wire", "decoded", "encoding", "corrupt", "truncated", "cancel"])
def test_native_abort_releases_callback_and_next_transfer_works(monkeypatch, fault):
    data = b"z" * 200000
    wire = gzip.compress(data)
    if fault == "wire":
        monkeypatch.setattr(r, "MAX_BODY", 1024)
    if fault == "decoded":
        monkeypatch.setattr(r, "MAX_METADATA", len(data)-1)

    def reply(h):
        if "NodeData" in h.path:
            send(h, b"ok")
        elif fault == "wire":
            h.send_response(200)
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            h.wfile.write(b"800\r\n"+bytes(2048)+b"\r\n0\r\n\r\n")
        elif fault == "truncated":
            h.send_response(200)
            h.send_header("Content-Length", "1000")
            h.send_header("Connection", "close")
            h.end_headers()
            h.wfile.write(b"short")
        elif fault == "cancel":
            send(h, data)
        elif fault == "encoding":
            send(h, wire, Content_Encoding="br")
        else:
            send(h, wire if fault == "decoded" else wire+b"bad", Content_Encoding="gzip")

    received = []

    def grant(n):
        if fault == "cancel" and n and received:
            raise r.Deferred("View superseded")

    with local_server(monkeypatch, reply) as calls, closing(r.Transport(grant, received.append)) as tx:
        error = {"cancel": r.Deferred, "truncated": r.Retry}.get(fault, ValueError)
        with pytest.raises(error):
            tx("PlanetoidMetadata")
        if fault == "cancel":
            assert 0 < tx.bytes <= r.CHUNK
            received.clear()
        assert not tx.gzip_responses and tx("NodeData/pb=!1") == b"ok"
        assert tx.requests == len(calls) == 2


def test_native_chunked_response_charges_once_with_trailers(monkeypatch):
    chunks = [b"a", b"b"*471, b"c"*16401, b"d"*32768]

    def reply(h):
        h.send_response(200)
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        for chunk in chunks:
            h.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
        h.wfile.write(b"0\r\nX-End: yes\r\n\r\n")

    grants, received = [], []
    with local_server(monkeypatch, reply), closing(r.Transport(grants.append, received.append)) as tx:
        assert tx("NodeData/pb=!1") == b"".join(chunks)
        assert tx.bytes == sum(received) == sum(map(len, chunks))
        assert max(grants) <= r.CHUNK and sum(grants) - tx.bytes <= r.CHUNK


@pytest.mark.parametrize("case", ["no headers", "partial", "cancel"])
def test_silent_peer_deadline_and_cancellation(monkeypatch, case):
    import threading
    import time

    blocked, done = threading.Event(), threading.Event()

    def reply(h):
        if "NodeData" in h.path:
            send(h, b"next")
            return
        if case != "no headers":
            h.send_response(200)
            h.send_header("Content-Length", "65536")
            h.end_headers()
            h.wfile.write(bytes(16000))
        blocked.set()
        done.wait(5)

    def cancelled():
        return case == "cancel" and blocked.is_set() and not done.is_set()

    with local_server(monkeypatch, reply), closing(r.Transport(
            lambda n: None, lambda n: None, cancelled=cancelled)) as tx:
        start = time.monotonic()
        try:
            with pytest.raises(r.Deferred if case == "cancel" else r.Retry):
                tx("PlanetoidMetadata")
            elapsed = time.monotonic()-start
            assert blocked.is_set()
            if case == "cancel":
                assert elapsed < 1
            else:
                assert 2.35 <= elapsed <= 3.5
                assert tx.bytes == (16000 if case == "partial" else 0)
        finally:
            done.set()
        assert tx("NodeData/pb=!2") == b"next"
