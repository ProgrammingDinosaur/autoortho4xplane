"""Persistent libcurl multi driver for the world scanner. Only the owner calls perform."""
from concurrent.futures import Future
from io import BytesIO
from queue import SimpleQueue, Empty
from threading import Thread
from time import perf_counter
from types import SimpleNamespace

from curl_cffi import Curl, CurlInfo as I, CurlMOpt as M, CurlOpt as O, ffi, lib
from curl_cffi.requests.impersonate import DEFAULT_FIREFOX

from . import coverage_map as cm
from .world_coverage import ScanError, TemporaryError, _check_edition, _received


class _Handle:
    """Reuse the configured easy handle and its buffers without a cookie engine."""

    def __init__(self, options):
        self.body, self.headers = BytesIO(), BytesIO()
        self.curl = c = Curl()
        if c.impersonate(DEFAULT_FIREFOX, default_headers=False):
            raise ScanError("Cannot configure Firefox transport.")
        c.setopt(O.HTTPHEADER, [f"{k}: {v}".encode("ascii") for k, v in options["headers"].items()])
        c.setopt(O.HTTP_VERSION, options["http_version"])
        c.setopt(O.ACCEPT_ENCODING, options["accept_encoding"])
        c.setopt(O.FOLLOWLOCATION, 0)
        c.setopt(O.PROXY, b"")
        c.setopt(O.CONNECTTIMEOUT_MS, options["timeout"][0]*1000)
        c.setopt(O.TIMEOUT_MS, sum(options["timeout"])*1000)
        c.setopt(O.MAXFILESIZE_LARGE, cm.MAX_TILE)
        c.setopt(O.WRITEDATA, self.body)
        c.setopt(O.HEADERDATA, self.headers)
        c._ensure_cacert()

    def start(self, url):
        for stream in (self.body, self.headers):
            stream.seek(0)
            stream.truncate()
        self.curl.setopt(O.URL, url)

    def response(self, code, tile):
        c = self.curl
        status = c.getinfo(I.RESPONSE_CODE)
        if code and not (400 <= status < 600):
            error = TemporaryError if code in (28, 52, 56) else ScanError
            raise error(f"Transfer failed at {tile} (curl {code}).")
        headers = {"Content-Type": (c.getinfo(I.CONTENT_TYPE) or b"").decode("ascii", "replace")}
        if status != 200:
            for line in self.headers.getvalue().splitlines():
                if line.lower().startswith(b"retry-after:"):
                    headers["Retry-After"] = line.split(b":", 1)[1].decode("ascii", "replace").strip()
        return SimpleNamespace(status_code=status, headers=headers, content=self.body.getvalue(),
                               infos={key: c.getinfo(key) for key in (
                                   I.NUM_CONNECTS, I.QUEUE_TIME_T, I.TOTAL_TIME_T,
                                   I.PRETRANSFER_TIME_T, I.STARTTRANSFER_TIME_T)})


def _check(code):
    if code:
        raise ScanError(f"Coverage multi transport failed ({code}).")


class Multi:
    """One native scheduler, one host and a fixed maximum number of live transfers."""

    def __init__(self, connections, width):
        self.width = width
        self.inbox = SimpleQueue()
        self.multi = lib.curl_multi_init()
        if self.multi == ffi.NULL:
            raise ScanError("Cannot initialize coverage pool.")
        self.active = {}
        self.free = []
        self.broken = False
        try:
            streams = (width+connections-1)//connections
            for k, v in ((M.MAX_HOST_CONNECTIONS, connections), (M.MAX_TOTAL_CONNECTIONS, connections),
                         (M.MAX_CONCURRENT_STREAMS, streams)):
                _check(lib.curl_multi_setopt(self.multi, k, ffi.cast("void *", v)))
            self.thread = Thread(target=self._drive, name="world-multi")
            self.thread.start()
        except BaseException:
            lib.curl_multi_cleanup(self.multi)
            raise

    def _send(self, job):
        self.inbox.put(job)
        lib.curl_multi_wakeup(self.multi)

    def get(self, url, **options):
        result = Future()
        self._send((result, None, None, None, url, options))
        return result.result()

    def submit_tile(self, pipeline, tile, edition):
        result = Future()
        self._send((result, pipeline, tile, edition, None, None))
        return result

    def _start(self, job):
        result, pipeline, tile, edition, url, options = job
        try:
            if self.broken:
                raise ScanError("Coverage multi transport stopped.")
            if pipeline:
                if pipeline.failed.is_set():
                    result.set_exception(ScanError("Scan stopped after a failed tile."))
                    return
                _check_edition(edition)
                url, options = pipeline.layer.request(tile)
            slot = self.free.pop() if self.free else _Handle(options)
            slot.start(url)
            key = slot.curl._curl
            _check(lib.curl_multi_add_handle(self.multi, key))
            started = pipeline.stats.stream(1) if pipeline else None
            self.active[key] = (slot, result, pipeline, tile, edition, started)
        except Exception:
            if pipeline:
                pipeline.failed.set()
                pipeline.permanent.set()
            result.set_exception(ScanError(f"Cannot start coverage transfer at {tile}."))

    @staticmethod
    def _decoded(done, result):
        try:
            result.set_result(done.result())
        except BaseException as error:
            result.set_exception(error)

    def _finish(self, key, code):
        _check(lib.curl_multi_remove_handle(self.multi, key))
        slot, result, pipeline, tile, edition, started = self.active.pop(key)
        self.free.append(slot)
        try:
            ended = pipeline.stats.stream(-1) if pipeline else None
            reply = slot.response(code, tile)
            if pipeline is None:
                result.set_result(reply)
                return
            pipeline.stats.transfer(reply, ended-started)
            raw = pipeline.layer.content(tile, reply)
            after = _received(edition)
            worker = pipeline.workers.submit(pipeline._parse, tile, raw, after, perf_counter())
            worker.add_done_callback(lambda done: self._decoded(done, result))
        except Exception as exc:
            if pipeline:
                pipeline.failed.set()
                if not isinstance(exc, TemporaryError):
                    pipeline.permanent.set()
            result.set_exception(exc if isinstance(exc, ScanError) else
                                 ScanError(f"Coverage transfer failed at {tile}."))

    def _drive(self):
        running = ffi.new("int *")
        left = ffi.new("int *")
        while True:
            try:
                if not self.active:
                    job = self.inbox.get()
                    if job is None:
                        return
                    self._start(job)
                while len(self.active) < self.width:
                    try:
                        job = self.inbox.get_nowait()
                    except Empty:
                        break
                    if job is None:
                        return
                    self._start(job)
                if not self.active:
                    continue
                _check(lib.curl_multi_perform(self.multi, running))
                while (msg := lib.curl_multi_info_read(self.multi, left)) != ffi.NULL:
                    self._finish(msg.easy_handle, int(msg.data.result))
                if self.active and (self.inbox.empty() or len(self.active) >= self.width):
                    _check(lib.curl_multi_poll(self.multi, ffi.NULL, 0, 50, ffi.NULL))
            except Exception:
                self.broken = True
                for key, (slot, result, pipeline, *_) in self.active.items():
                    lib.curl_multi_remove_handle(self.multi, key)
                    self.free.append(slot)
                    if pipeline:
                        pipeline.permanent.set()
                        pipeline.failed.set()
                    result.set_exception(ScanError("Coverage multi transport failed."))
                self.active.clear()

    def close(self):
        # The writer drains all submitted futures before closing the transport.
        self._send(None)
        self.thread.join()
        lib.curl_multi_cleanup(self.multi)
        for slot in self.free:
            slot.curl.close()
