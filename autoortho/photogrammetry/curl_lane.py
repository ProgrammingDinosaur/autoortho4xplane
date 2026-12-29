"""One bounded libcurl multi handle for the admitted mesh streams."""
import os
import time

from curl_cffi import Curl, CurlError, CurlInfo, CurlMOpt, CurlOpt, CurlHttpVersion, ffi, lib

from .coordination import CHUNK, FAST_FEED, MAX_CONNECTIONS, MAX_STREAMS


READ_TIMEOUT = 2.5
POLL_MS = 100
_CURLMSG_DONE = 1


class _Slot:
    """What one handle calls. The handle stays set up, only the response changes."""
    def __init__(self, headers):
        self.headers, self.response = headers, None

    def header(self, line):
        return self.response.header(line)

    def write(self, chunk):
        return self.response.write(chunk)


class CurlLane:
    name = "curl-cffi"
    # Suppress the Firefox profile's extra Priority header.
    header_suppressions = (b"priority:",)

    def __init__(self):
        self.connections = 0
        setting = os.environ.get("AO_PHOTO_CONNECTIONS")  # Comparison flight only.
        limit = int(setting) if setting in ("1", "2", "3") else MAX_CONNECTIONS
        self.capacity = limit * MAX_STREAMS
        self.easy = Curl()
        self.pool = [self.easy]
        self.slots = {}  # Of the handles that are ready for another request like their last one.
        multi = lib.curl_multi_init()
        if multi == ffi.NULL:
            self.easy.close()
            raise CurlError("Cannot initialize the mesh transfer lane")
        self.multi = ffi.gc(multi, lib.curl_multi_cleanup)
        for option, value in ((CurlMOpt.MAX_HOST_CONNECTIONS, limit),
                              (CurlMOpt.MAX_TOTAL_CONNECTIONS, limit),
                              (CurlMOpt.MAX_CONCURRENT_STREAMS, MAX_STREAMS)):
            # curl_cffi exposes libcurl's variadic long as a void* slot.
            # Pass the number itself. A pointer to a long sets the address.
            if lib.curl_multi_setopt(multi, option, ffi.cast("void *", value)):
                self.close()
                raise CurlError("Cannot limit the mesh connection pool")
        self.running = ffi.new("int *")
        self.left = ffi.new("int *")

    def close(self):
        for handle in self.pool:
            handle.close()
        self.pool.clear()
        self.slots.clear()
        self.multi = None

    def get(self, url, headers, response):
        self.get_many([(url, headers, response)])

    def _prepare(self, curl, url, headers, response):
        # Setting up a handle takes as long as receiving a packet, and each
        # call can lose the interpreter lock. After a good transfer it is
        # kept for the next one with the same headers.
        slot = self.slots.get(curl)
        if slot is not None:
            if slot.headers is headers:
                slot.response = response
                curl.setopt(CurlOpt.URL, url)
                return
            self._recycle(curl)
        # reset() clears the profile. RockTree supplies fetch headers and
        # selects the encoding for each resource.
        slot = _Slot(headers)
        slot.response = response
        if curl.impersonate("firefox155", default_headers=True) != 0:
            raise RuntimeError("curl_cffi lacks the Firefox 155 profile")
        # Keep certificate and hostname verification. No cookies, proxy,
        # redirects, automatic decoding, or asynchronous body queue.
        curl.setopt(CurlOpt.URL, url)
        curl.setopt(CurlOpt.PROXY, b"")
        curl.setopt(CurlOpt.FOLLOWLOCATION, 0)
        curl.setopt(CurlOpt.HTTP_VERSION, CurlHttpVersion.V2TLS)
        curl.setopt(CurlOpt.PIPEWAIT, 1)
        curl.setopt(CurlOpt.MAXAGE_CONN, 30)
        curl.setopt(CurlOpt.CONNECTTIMEOUT_MS, 5000)
        curl.setopt(CurlOpt.TIMEOUT_MS, 12000)
        curl.setopt(CurlOpt.BUFFERSIZE, CHUNK)
        curl.setopt(CurlOpt.HTTP_CONTENT_DECODING, 0)
        curl.setopt(CurlOpt.HTTPHEADER, headers)
        curl.setopt(CurlOpt.HEADERFUNCTION, slot.header)
        curl.setopt(CurlOpt.WRITEFUNCTION, slot.write)
        # Match Curl.perform's certificate setup and callback propagation.
        curl._ensure_cacert()
        self.slots[curl] = slot

    def get_many(self, requests, streams=MAX_STREAMS):
        """Take requests in order and open the next one as soon as one ends.

        An iterator can admit each request at the moment that it is opened,
        and end the group early. It is asked again whenever a stream is free,
        also after it had nothing. Never more than the given streams are open.
        """
        if self.multi is None or not 1 <= streams <= self.capacity:
            raise CurlError("Invalid mesh lane or stream count")
        active, idle = {}, list(reversed(self.pool))
        queue = iter(requests)

        def feed():
            added = False
            while len(active) < streams:
                item = next(queue, None)
                if item is None:
                    break
                url, headers, response = item
                if not idle:
                    self.pool.append(Curl())
                    idle.append(self.pool[-1])
                curl = idle.pop()
                try:
                    self._prepare(curl, url, headers, response)
                    if lib.curl_multi_add_handle(self.multi, curl._curl):
                        raise CurlError("Cannot add mesh request")
                except BaseException:
                    self._recycle(curl)
                    raise
                active[curl._curl] = curl, response
                response.resume()
                added = True
            return added

        def done(curl, good):
            if good:
                self.slots[curl].response = None
            else:
                self._recycle(curl)
            idle.append(curl)

        try:
            if feed():
                self._drive(active, feed, done)
        finally:
            # A single refusal or superseded view cancels every sibling.
            for curl, response in active.values():
                self._remove(curl, response)
                self._recycle(curl)
            while lib.curl_multi_info_read(self.multi, self.left) != ffi.NULL:
                pass

    def _recycle(self, curl):
        self.slots.pop(curl, None)
        curl.clean_handles_and_buffers()
        curl.reset()

    def _remove(self, curl, response):
        response.pause()
        lib.curl_multi_remove_handle(self.multi, curl._curl)
        self.connections += curl.getinfo(CurlInfo.NUM_CONNECTS)

    def _drive(self, active, feed=lambda: False, done=lambda curl, good: None):
        failure = None
        while active:
            code = lib.curl_multi_perform(self.multi, self.running)
            if code not in (0, -1):
                raise CurlError("Mesh transfer loop failed", code)
            while (msg := lib.curl_multi_info_read(self.multi, self.left)) != ffi.NULL:
                if msg.msg != _CURLMSG_DONE or msg.easy_handle not in active:
                    raise CurlError("Invalid mesh completion")
                result = int(msg.data.result)
                curl, response = active.pop(msg.easy_handle)
                self._remove(curl, response)
                error = curl._get_callback_exception()
                done(curl, error is None and not result)
                if error is not None:
                    raise error
                if result:
                    # A lost socket need not discard successful streams on
                    # another one. Drain the current round before reporting
                    # the failure. A veto from a callback still wins at once.
                    failure = CurlError("Mesh request failed", result)
                    continue
                complete = getattr(response, "complete", None)
                if complete:
                    complete()
            # A stopped callback can precede its DONE message. Observe
            # every such veto before admitting any more requests.
            for curl, response in active.values():
                if response.stamp is None:
                    error = curl._get_callback_exception()
                    if error is not None:
                        raise error
                    response.check_status()
                    raise CurlError("Mesh callback stopped without a completion")
            if failure is None and feed():
                continue
            if not active:
                if failure is not None:
                    raise failure
                return
            if not self.running[0]:
                raise CurlError("Missing mesh completion")
            timeout = POLL_MS
            # A wave shares both the cancellation signal and the clock
            # that excludes waits for local credit. Deadlines are per stream.
            first = next(iter(active.values()))[1]
            wave = getattr(first, "wave", None)
            now = time.perf_counter() - (wave.blocked if wave else 0.)
            for curl, response in active.values():
                if response is first or wave is None:
                    response.check_cancelled()
                # Before the headers, connection setup only extends the
                # deadline. Query curl once it could affect this poll. Doing
                # it for every young stream gives up the GIL on each call.
                left = READ_TIMEOUT - (now - response.stamp)
                if FAST_FEED and left > POLL_MS / 1000:
                    continue
                if not response.reading:
                    elapsed = curl.getinfo(CurlInfo.PRETRANSFER_TIME)
                    if not elapsed:
                        continue
                    left += elapsed
                if left <= 0:
                    raise CurlError("Mesh read timed out", 28)
                timeout = min(timeout, max(1, int(left * 1000)))
            if lib.curl_multi_poll(self.multi, ffi.NULL, 0, timeout, ffi.NULL):
                raise CurlError("Mesh socket poll failed")
