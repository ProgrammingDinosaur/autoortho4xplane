"""Helper programs that turn received meshes into models.

One Python program does one thing at a time. Receiving, planning and building
kept it busy for 85 % of a loading phase, so each held up the others. Building
needs nothing from the rest, and it is the largest part. Without helpers, or
when one fails, the worker builds the model itself.
"""
import logging
from multiprocessing.connection import Client, Listener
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


def launch(env):
    """Start only the mesh worker entry point, including from a frozen app."""
    env["AO_RUN_MODE"] = "photogrammetry"
    args = [sys.executable]
    if not getattr(sys, "frozen", False):
        parent = str(Path(__file__).resolve().parents[2])
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (parent, env.get("PYTHONPATH"))))
        args.extend(("-m", "autoortho.photogrammetry.worker"))
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
             if os.name == "nt" else 0)
    return subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)


def helpers():
    """A quarter of the threads that AutoOrtho may use. More than four gain nothing."""
    threads = int(os.environ.get(THREADS) or 0) or os.cpu_count() or 4
    return min(4, max(1, threads//4))


class Broken(Exception):
    """This helper is gone. Its model can still be built here."""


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
            return self._transfer(self.link.recv)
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
        self.count = count
        self.free, self.all = [], []
        self.lock = threading.Condition()
        self.failures = self.built = 0
        self.closed = False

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
        with self.lock:
            if not self.closed:
                self.free.append(helper)
                self.lock.notify_all()

    def _failed(self):
        self.failures += 1
        if self.failures >= FAILURES:
            self.count = 0

    def _take(self, check):
        """A free one, or None to build here because there are none (yet)."""
        while True:
            with self.lock:
                if self.closed or not any(h and h.link for h in self.all):
                    return None
                for helper in reversed(self.free):
                    try:
                        if not helper.ready():
                            continue
                    except Broken:
                        self._discard(helper)
                        break
                    self.free.remove(helper)
                    return helper
                self.lock.wait(.05)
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

    def convert(self, build, check, *args, samples=None, profile=None, **options):
        """As scenery.convert, which is given as build. It may raise the same errors."""
        helper = self._take(check) if self.count else None
        if helper is not None:
            try:
                error, asset, found, result = helper.build(check, (args, samples is not None, profile, options))
            except Broken as exc:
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
                self.lock.notify_all()

    def close(self):
        with self.lock:
            self.closed = True
            helpers, self.all, self.free = [h for h in self.all if h], [], []
            self.lock.notify_all()
        for helper in helpers:
            helper.close()


def main():
    """One helper. It ends when the worker closes the connection, also by a crash."""
    from .scenery import convert
    link = Client(("127.0.0.1", int(os.environ.pop(ADDRESS))), authkey=bytes.fromhex(os.environ.pop(SECRET)))
    while True:
        try:
            args, wanted, profile, options = link.recv()
        except (EOFError, OSError):
            return 0
        samples, asset, error = [] if wanted else None, None, None
        try:
            asset = convert(*args, samples=samples, profile=profile, **options)
        except Exception as exc:
            error = exc.with_traceback(None)
            error.__cause__ = error.__context__ = None
        del args, options
        try:
            link.send((error, asset, samples, profile.result if profile is not None else None))
        except (EOFError, OSError):
            return 0
        except Exception:  # An error that cannot be sent.
            link.send((ValueError(f"{type(error).__name__}: {error}"[:130]), None, None, None))
        del asset, samples, error, profile
