"""Feed deterministic in-memory HTTP fixtures to the real photo callbacks."""
from contextlib import closing, contextmanager

import httpx
from curl_cffi import CurlError

from autoortho.photogrammetry.coordination import CHUNK


class MockCurl:
    def __init__(self, handler):
        self.handler = handler

    def get(self, url, lines, receiver):
        head, write = receiver.header, receiver.write
        headers = [tuple(line.split(b": ", 1)) for line in lines]
        request = httpx.Request("GET", url, headers=headers)
        receiver.resume()
        try:
            with closing(self.handler(request)) as response:
                head(f"HTTP/2 {response.status_code}\r\n".encode())
                for key, value in response.headers.raw:
                    head(key + b": " + value + b"\r\n")
                head(b"\r\n")
                for chunk in response.iter_raw(chunk_size=CHUNK):
                    write(chunk)
        except httpx.HTTPError as exc:
            raise CurlError("Mock transfer failed", 28) from exc

    def close(self):
        pass


@contextmanager
def local_server(monkeypatch, respond):
    """Run real libcurl over loopback only. Keep every response on the test PC."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from autoortho.photogrammetry import rocktree

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def handle(self):
            try:
                super().handle()
            except (ConnectionError, TimeoutError):
                # The receiver deliberately aborts on a veto or bad header.
                pass

        def do_GET(self):
            self.server.calls.append((self.client_address, self.path, self.headers))
            respond(self)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.calls = []
        monkeypatch.setattr(rocktree, "BASE", f"http://127.0.0.1:{server.server_port}/rt/earth/")
        thread = Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        try:
            yield server.calls
        finally:
            server.shutdown()
            thread.join()
