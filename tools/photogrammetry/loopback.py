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
    def __init__(self, files, respond=None):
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

    def run(self):
        while not self.done.is_set():
            try:
                client, _ = self.socket.accept()
                # As much as is on its way on a real line. A reader that is busy
                # for a moment must not hold up the other streams.
                client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 << 20)
                with client, self.ssl.wrap_socket(client, server_side=True) as conn:
                    self.connections += 1
                    self.serve(conn)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, ssl.SSLEOFError):
                pass
            except TimeoutError:
                pass

    def serve(self, conn):
        from h2.config import H2Configuration
        from h2.connection import H2Connection
        from h2.events import RequestReceived, StreamReset, ConnectionTerminated

        h = H2Connection(config=H2Configuration(client_side=False, header_encoding="ascii"))
        h.initiate_connection()
        conn.sendall(h.data_to_send())
        conn.settimeout(.004)
        pending = {}
        while not self.done.is_set():
            try:
                data = conn.recv(65536)
                if not data:
                    return
                for ev in h.receive_data(data):
                    if isinstance(ev, RequestReceived):
                        path = dict(ev.headers)[":path"][1:]
                        self.paths[path] += 1
                        if self.respond:
                            code, body = self.respond(path)
                        else:
                            code, body = self.responses.get(path, (200, path.encode()))
                        pending[ev.stream_id] = [time.monotonic()+self.delay, code, body, 0]
                        self.peak = max(self.peak, len(pending))
                    elif isinstance(ev, StreamReset):
                        pending.pop(ev.stream_id, None)
                    elif isinstance(ev, ConnectionTerminated):
                        return
            except (socket.timeout, ssl.SSLWantReadError):
                pass
            for sid in reversed(list(pending)):
                due, code, payload, pos = pending[sid]
                if time.monotonic() < due:
                    continue
                if code:
                    headers = [(":status", str(code)), ("content-length", str(len(payload)))]
                    if payload.startswith(b"\x1f\x8b"):
                        headers.append(("content-encoding", "gzip"))
                    h.send_headers(sid, headers)
                    pending[sid][1] = 0
                while pos < len(payload):
                    count = min(h.local_flow_control_window(sid), h.max_outbound_frame_size, len(payload)-pos)
                    if not count:
                        break
                    h.send_data(sid, payload[pos:pos+count], end_stream=pos+count == len(payload))
                    pos += count
                if pos == len(payload):
                    del pending[sid]
                else:
                    pending[sid][3] = pos
            data = h.data_to_send()
            if data:
                conn.settimeout(2.)
                conn.sendall(data)
                conn.settimeout(.004)
