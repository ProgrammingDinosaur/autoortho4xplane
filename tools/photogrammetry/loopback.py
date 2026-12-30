"""Private TLS / HTTP/2 server shared by Photo Lab and the transfer tests."""
from collections import Counter
import socket
import ssl
import subprocess
import threading
import time


def certificate(root, openssl):
    cert, key = root / "cert.pem", root / "key.pem"
    config = root / "openssl.cnf"
    config.write_text("[req]\ndistinguished_name = dn\n[dn]\n")
    subprocess.run([openssl, "req", "-config", str(config), "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    return cert, key


class Fixture:
    """Complete simultaneous streams in reverse order without blocking the reader."""
    def __init__(self, files, respond=None, *, rate=0, trace=None, connection_rate=0):
        # Optional shared body bytes/s. Keep the original reverse-order
        # completion test independent of the paced, first-in-first-out line.
        self.rate, self.trace = rate, trace
        self.connection_rate = connection_rate
        self.lock = threading.Lock()
        self.available = 0.
        self.clients = []
        self.peaks = []
        self.disconnect = set()
        self.respond = respond
        self.ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl.load_cert_chain(*files)
        self.ssl.set_alpn_protocols(["h2"])
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen()
        self.socket.settimeout(.1)
        self.url = f"https://127.0.0.1:{self.socket.getsockname()[1]}/"
        self.delay = .035
        self.responses = {}
        self.paths = Counter()
        self.active = self.peak = self.connections = 0
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def close(self):
        self.done.set()
        self.thread.join(2)
        self.socket.close()
        assert not self.thread.is_alive()
        for thread in self.clients:
            thread.join(3)
            assert not thread.is_alive()

    def run(self):
        while not self.done.is_set():
            try:
                client, _ = self.socket.accept()
            except TimeoutError:
                continue
            index = len(self.clients)
            thread = threading.Thread(target=self._client, args=(client, index), daemon=True)
            self.clients.append(thread)
            self.peaks.append(0)
            thread.start()

    def _client(self, client, index):
        try:
            with client:
                client.settimeout(2.)
                client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 << 20)
                with self.ssl.wrap_socket(client, server_side=True) as conn:
                    with self.lock:
                        self.connections += 1
                    self.serve(conn, index)
        except (ConnectionError, ssl.SSLEOFError, TimeoutError):
            pass

    def serve(self, conn, index):
        from h2.config import H2Configuration
        from h2.connection import H2Connection
        from h2.events import RequestReceived, StreamReset, ConnectionTerminated

        h = H2Connection(config=H2Configuration(client_side=False, header_encoding="ascii"))
        h.initiate_connection()
        conn.sendall(h.data_to_send())
        paced = self.rate or self.connection_rate
        interval = .001 if paced else .004
        if paced:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.settimeout(interval)
        pending = {}
        available = 0.
        # HTTP/2 stream IDs repeat on each connection.
        base = index << 32
        while not self.done.is_set() and index not in self.disconnect:
            try:
                data = conn.recv(65536)
                if not data:
                    return
                for ev in h.receive_data(data):
                    if isinstance(ev, RequestReceived):
                        path = dict(ev.headers)[":path"][1:]
                        with self.lock:
                            self.paths[path] += 1
                            if self.trace is not None:
                                self.trace.append((time.monotonic(), base+ev.stream_id, path))
                        if self.respond:
                            code, body, *extra = self.respond(path)
                        else:
                            code, body, *extra = self.responses.get(path, (200, path.encode()))
                        pending[ev.stream_id] = [time.monotonic()+self.delay, code, body, 0, extra]
                        with self.lock:
                            self.peaks[index] = max(self.peaks[index], len(pending))
                            self.peak = max(self.peak, len(pending))
                    elif isinstance(ev, StreamReset):
                        pending.pop(ev.stream_id, None)
                    elif isinstance(ev, ConnectionTerminated):
                        return
            except (socket.timeout, ssl.SSLWantReadError):
                pass
            ended = []
            for sid in (list(pending) if paced else reversed(list(pending))):
                due, code, payload, pos, extra = pending[sid]
                now = time.monotonic()
                if now < due:
                    if paced:
                        break
                    continue
                if paced:
                    # Never accumulate credit during a gap between groups.
                    available = max(due, available)
                    if available > now or self.available > now:
                        break
                if code:
                    headers = [(":status", str(code)), ("content-length", str(len(payload))), *extra]
                    if payload.startswith(b"\x1f\x8b"):
                        headers.append(("content-encoding", "gzip"))
                    h.send_headers(sid, headers)
                    pending[sid][1] = 0
                while pos < len(payload):
                    count = min(h.local_flow_control_window(sid), h.max_outbound_frame_size, len(payload)-pos)
                    if not count:
                        break
                    if self.rate:
                        with self.lock:
                            if self.available > now:
                                break
                            self.available = max(due, self.available) + count / self.rate
                    h.send_data(sid, payload[pos:pos+count], end_stream=pos+count == len(payload))
                    pos += count
                    if paced:
                        if self.connection_rate:
                            available += count / self.connection_rate
                        if available > now or self.available > now:
                            break
                if pos == len(payload):
                    del pending[sid]
                    if self.trace is not None:
                        ended.append(base+sid)
                else:
                    pending[sid][3] = pos
                    if paced and (available > now or self.available > now):
                        break
            data = h.data_to_send()
            if data:
                conn.settimeout(2.)
                conn.sendall(data)
                conn.settimeout(interval)
                if ended:
                    sent = time.monotonic()
                    self.trace.extend((sent, sid, None) for sid in ended)
