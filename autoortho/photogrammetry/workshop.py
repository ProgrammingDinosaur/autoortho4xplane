"""Helper programs that turn received meshes into models.

One Python program does one thing at a time. Receiving, planning and building
kept it busy for 85 % of a loading phase, so each held up the others. Building
needs nothing from the rest, and it is the largest part. Without helpers, or
when one fails, the worker builds the model itself.
"""
import logging
from contextlib import closing
from multiprocessing.connection import Client, Listener
from multiprocessing.shared_memory import SharedMemory
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time

log = logging.getLogger(__name__)

ADDRESS, SECRET, THREADS = "AO_PHOTO_HELPER", "AO_PHOTO_HELPER_KEY", "AO_PHOTO_THREADS"
START_S = 15.  # A helper that has not come up by then never will.
STUCK_S = 30.  # The largest model takes about two seconds.
FAILURES = 3
BASE = 4
HELPER_MB = 256  # Includes the decoded input and the returned model during IPC.
RECOVER_S = 5.  # Avoid repeated child launches near the CPU or memory threshold.


def launch(env):
    """Start only the mesh worker entry point, including from a frozen app."""
    env["AO_RUN_MODE"] = "photogrammetry"
    args = [sys.executable]
    if not getattr(sys, "frozen", False):
        parent = str(Path(__file__).resolve().parents[2])
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (parent, env.get("PYTHONPATH"))))
        args.extend(("-m", "autoortho.photogrammetry.worker"))
    flags = 0
    if os.name == "nt":
        # A below-normal worker can miss every heartbeat behind normal jobs.
        # Keep the converters below normal, including when started under load.
        controller = env.get("AO_PHOTO_PARENT") and not env.get(ADDRESS)
        flags = subprocess.CREATE_NO_WINDOW | (subprocess.NORMAL_PRIORITY_CLASS if controller
                                              else subprocess.BELOW_NORMAL_PRIORITY_CLASS)
    return subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)


def helpers(*, peak=False):
    """Start at most four. Even under load use at most a quarter of the allowed threads."""
    threads = os.cpu_count() or 4
    allowed = min(threads, int(os.environ.get(THREADS) or 0) or threads)
    limit = max(1, allowed//4)
    return limit if peak else min(BASE, limit)


def extra_helpers(capacity, brake, reading, graphics, status):
    """How many more converters fit beside the imagery burst and the worker?"""
    from .admission import MESH_THREADS, READ_BURST
    if (graphics is None or not brake.roomy or brake.reason or status.get("admission") != "normal"
            or status.get("reductions") or capacity.threads < 4*(BASE+1)):
        return 0
    free = int(capacity.threads*(100-capacity.load())/100)
    ram = capacity.system_free >> 20
    if reading is not None and reading.shared:
        # One pot. The resident models are already in both readings.
        pending = max(0, graphics - (status.get("graphics_mb") or 0))
        ram = min(ram, reading.free) - pending
    elif reading is None and sys.platform == "darwin":
        return 0
    # Preserve Capacity.guard's system, process and worker reserves.
    room = ram-1024-384
    if capacity.ram_limit:
        room = min(room, ((capacity.ram_limit-capacity.rss) >> 20)-384)
    return max(0, min(capacity.threads//4-BASE, free-READ_BURST-MESH_THREADS,
                      room//HELPER_MB, (850-(capacity.worker_rss >> 20))//32))


class Broken(Exception):
    """This helper is gone. Its model can still be built here."""


def _pack(asset, block):
    """Pass the large byte strings through a helper-owned Windows mapping.

    The next job is the acknowledgement. Until then the helper cannot
    overwrite this reply. Windows releases the mapping with the last
    handle even on a forced stop. Keep the ordinary message on POSIX.
    """
    if sys.platform != "win32" or asset is None:
        return block, ()
    obj = len(asset.obj)
    day = obj + len(asset.dds)
    size = day + len(asset.lit)
    if not 1 << 20 <= size <= 24 << 20:
        return block, ()
    if block is None or block.size < size:
        if block is not None:
            block.close()
        try:
            block = SharedMemory(name="ao_" + secrets.token_hex(16), create=True, size=size)
        except (OSError, MemoryError):
            return None, ()  # Send the unmodified asset instead.
    block.buf[:obj] = asset.obj
    block.buf[obj:day] = asset.dds
    block.buf[day:size] = asset.lit
    asset.obj = asset.dds = asset.lit = b""
    return block, (block.name, obj, day, size)


class _Helper:
    def __init__(self):
        self.link = self.child = None
        self.starting = threading.Lock()
        self.retired = threading.Event()
        self.deadline = 0.
        self.late = False  # It still works on something that nobody waits for.

    def connect(self):
        key = secrets.token_bytes(32)
        env = os.environ.copy()
        with Listener(("127.0.0.1", 0), authkey=key) as door:
            env[ADDRESS], env[SECRET] = str(door.address[1]), key.hex()
            door._listener._socket.settimeout(START_S)
            with self.starting:
                if self.retired.is_set():
                    return
                self.child = launch(env)
            # The listener timeout covers accept, but not the handshake.
            self.deadline = time.monotonic()+START_S
            link = door.accept()
            self.deadline = 0.
            with self.starting:
                if self.retired.is_set():
                    link.close()
                else:
                    self.link = link

    def watch(self):
        # A stopped child can block send() or stop halfway through a
        # reply, where poll() cannot help us.
        delay = min(START_S, STUCK_S)
        while not self.retired.wait(delay):
            deadline = self.deadline
            delay = deadline-time.monotonic() if deadline else STUCK_S
            if delay <= 0:
                self.child.kill()  # The blocked caller sees EOF and reaps it.
                return

    def _transfer(self, action, *args):
        self.deadline = time.monotonic()+STUCK_S
        try:
            return action(*args)
        finally:
            self.deadline = 0.

    def _reply(self):
        reply = self.link.recv()
        if len(reply) == 5:
            asset = reply[1]
            name, obj, day, size = reply[4]
            # Take an independent copy before returning this helper to
            # the pool. Publication can outlast its next conversion.
            with closing(SharedMemory(name=name)) as block:
                if not 0 <= obj <= day <= size <= block.size:
                    raise Broken("Invalid helper reply size")
                asset.obj = block.buf[:obj].tobytes()
                asset.dds = block.buf[obj:day].tobytes()
                asset.lit = block.buf[day:size].tobytes()
            return reply[:4]
        return reply

    def build(self, check, job):
        try:
            if self.late:
                # Drain the cancelled reply here, outside the pool lock.
                self._transfer(self.link.recv)
                self.late = False
            self._transfer(self.link.send, job)
            self.until = time.monotonic()+STUCK_S
            while not self.link.poll(.05):
                self.late = True
                check()
                self.late = False
                if time.monotonic() > self.until:
                    raise Broken("No answer")
            return self._transfer(self._reply)
        except (OSError, EOFError) as exc:
            raise Broken(str(exc)) from exc

    def ready(self):
        """False while it is busy with a model that was given up."""
        try:
            if not self.late or self.link.poll():
                return True
            if time.monotonic() > self.until:
                raise Broken("No answer to cancelled job")
            return False
        except (OSError, EOFError) as exc:
            raise Broken(str(exc)) from exc

    def close(self):
        with self.starting:
            self.retired.set()
            if self.child:
                self.child.kill()  # It has no files or settings of its own.
                self.child.wait(2)
            if self.link:
                self.link.close()


class Workshop:
    """Models go to the first free helper. Several threads can ask at once."""

    def __init__(self, count=0):
        self.count = self.base = count
        self.maximum = helpers(peak=True) if count == BASE else count
        self.waiters = self.land_waiters = 0
        self.waiting_since = None
        self.last_full = self.grow_after = 0.
        self.trimmer = None
        self.free, self.all = [], []
        self.lock = threading.Condition()
        self.failures = self.built = 0
        self.closed = False

    def adjust(self, extra, now):
        """Only add a process for decoded models actually waiting for one.

        Called by the control loop. Never wait for a child to start or exit here.
        On pressure, lend out no more than the reduced number immediately.
        """
        if self.maximum <= self.base:
            return
        with self.lock:
            if self.closed or not self.count:
                return
            limit = min(self.maximum, self.base + max(0, extra))
            if self.free and not self.waiters:
                # A slow line can deliver one burst that occupies the whole
                # pool briefly. Let the existing helpers absorb those bursts.
                self.grow_after = max(self.grow_after, now+1.5)
                if now-self.last_full >= 3:
                    limit = min(limit, max(self.base, self.count-len(self.free)))
            else:
                self.last_full = now
            if self.count > limit:
                self.count = limit
                self.grow_after = now+RECOVER_S
                self._trim()
            if not self.waiters or self.count >= limit or now < self.grow_after:
                self.waiting_since = None
                return
            if self.waiting_since is None:
                self.waiting_since = now
            if (now-self.waiting_since < .2 or len(self.all) != self.count
                    or not all(h and h.link for h in self.all)):
                return
            self.count += 1
            self.grow_after = now+1
            self.waiting_since = None
        self.open()

    def _trim(self):
        """Retire only unused helpers. Busy ones finish their current model."""
        if len(self.all) > self.count and self.free and not self.trimmer:
            self.trimmer = threading.Thread(target=self._retire, name="PhotoRetire", daemon=True)
            self.trimmer.start()

    def _retire(self):
        while True:
            with self.lock:
                if self.closed or len(self.all) <= self.count or not self.free:
                    self.trimmer = None
                    self.lock.notify_all()
                    return
                helper = self.free.pop()
                self.all.remove(helper)
            helper.close()

    @property
    def pids(self):
        with self.lock:
            return [h.child.pid for h in self.all if h and h.link]

    def open(self):
        """Start them beside the loading screen, before the first model."""
        with self.lock:
            missing = self.count-len(self.all) if not self.closed else 0
            self.all.extend([None]*missing)
        for _ in range(missing):
            threading.Thread(target=self._start, name="PhotoHelper", daemon=True).start()

    def _start(self):
        helper = None
        try:
            helper = _Helper()
            with self.lock:
                if self.closed:
                    helper.close()
                    return
                # close() must see even a child that never connects.
                self.all[self.all.index(None)] = helper
            threading.Thread(target=helper.watch, name="PhotoWatch", daemon=True).start()
            helper.connect()
        except Exception as exc:
            if not self.closed:
                log.warning("A 3D scenery helper did not start: %s", exc)
            self._discard(helper)
            return
        self._back(helper)

    def _failed(self):
        self.failures += 1
        if self.failures >= FAILURES:
            self.count = 0

    def _take(self, check, land=False):
        """A free one, or None to build here because there are none (yet)."""
        if not land or self.base < BASE:
            return self._available(check, False)
        with self.lock:
            self.land_waiters += 1
        try:
            return self._available(check, True)
        finally:
            with self.lock:
                self.land_waiters -= 1
                self.lock.notify_all()

    def _available(self, check, land):
        while True:
            broken = None
            with self.lock:
                if self.closed or not self.count or not any(h and h.link for h in self.all):
                    return None
                for helper in reversed(self.free):
                    # Keep a place for each waiting land lane. Even with
                    # all three busy, one helper remains for close detail.
                    if not land and len(self.free) <= min(self.land_waiters, self.count-1):
                        break
                    if len(self.all)-len(self.free) >= self.count:
                        break
                    try:
                        if not helper.ready():
                            continue
                    except Broken:
                        self.free.remove(helper)
                        broken = helper
                        break
                    self.free.remove(helper)
                    return helper
                if broken is None:
                    self.waiters += 1
                    try:
                        self.lock.wait(.05)
                    finally:
                        self.waiters -= 1
            if broken is not None:
                self._discard(broken)  # Reaping a failed helper must not block control.
            check()

    def _discard(self, helper):
        with self.lock:
            if helper not in self.all:
                return  # close() already took it.
            self._failed()
            self.all.remove(helper)
            if helper in self.free:
                self.free.remove(helper)
            self.lock.notify_all()
        if helper:
            helper.close()

    def convert(self, build, check, *args, samples=None, profile=None, land=False, **options):
        """As scenery.convert, which is given as build. It may raise the same errors."""
        helper = self._take(check, land) if self.count else None
        if helper is not None:
            try:
                error, asset, found, result = helper.build(check, (args, samples is not None, profile, options))
            except Broken as exc:
                if self.closed:
                    check()
                log.warning("A 3D scenery helper stopped: %s", exc)
                self._discard(helper)
            else:
                self._back(helper)
                if error is not None:
                    raise error
                if samples is not None:
                    samples.extend(found)
                if profile is not None:
                    profile.result = result
                self.built += 1
                return asset
            finally:
                if helper.late:
                    self._back(helper)
            self.open()
        return build(*args, check=check, samples=samples, profile=profile, **options)

    def _back(self, helper):
        with self.lock:
            if helper in self.all and helper not in self.free:
                self.free.append(helper)
                self._trim()
                self.lock.notify_all()

    def close(self):
        with self.lock:
            self.closed = True
            trimmer = self.trimmer
            helpers, self.all, self.free = [h for h in self.all if h], [], []
            self.lock.notify_all()
        for helper in helpers:
            helper.close()
        if trimmer:
            trimmer.join(2)


def main():
    """One helper. It ends when the worker closes the connection, also by a crash."""
    from .scenery import convert
    link = Client(("127.0.0.1", int(os.environ.pop(ADDRESS))), authkey=bytes.fromhex(os.environ.pop(SECRET)))
    block = None
    try:
        while True:
            block = _convert(link, convert, block)
    except (EOFError, OSError):
        return 0
    finally:
        if block is not None:
            block.close()


def _convert(link, convert, block):
    args, wanted, profile, options = link.recv()
    samples, asset, error = [] if wanted else None, None, None
    try:
        asset = convert(*args, samples=samples, profile=profile, **options)
    except Exception as exc:
        error = exc.with_traceback(None)
        error.__cause__ = error.__context__ = None
    del args, options
    block, location = _pack(asset, block)
    reply = error, asset, samples, profile.result if profile is not None else None
    try:
        link.send((*reply, location) if location else reply)
    except (EOFError, OSError):
        raise
    except Exception:  # An error that cannot be sent.
        link.send((ValueError(f"{type(error).__name__}: {error}"[:130]), None, None, None))
    return block
