"""Isolated entry point. No configuration, UI or imagery imports."""
import json
import os
from pathlib import Path
import select
import sys
import time

from .coordination import MAX_PACKET, address, channel, packet, unpack


def main():
    target = os.environ.pop("AO_PHOTO_PARENT", "")
    if not target:
        return 2
    parent, key = address(target)
    root = Path(os.environ.pop("AO_PHOTO_XPLANE"))
    mounts = json.loads(os.environ.pop("AO_PHOTO_MOUNTS", "[]"))
    pid = os.getpid()
    seq = 0
    session = None
    sock = channel()

    def report(request=0, fatal=""):
        nonlocal seq
        seq += 1
        status = session.status() if session and not fatal else {"message": fatal or "Starting"}
        msg = packet(key, "status", seq=seq, at=time.monotonic(), pid=pid, request=request,
                     status=status, fatal=fatal)
        try:
            sock.sendto(msg, parent)
        except OSError:
            pass

    try:
        report()
        from .session import Session
        from .install import SetupError
        try:
            session = Session(root, mounts,
                              synthetic=os.environ.get("AO_PHOTO_TEST_SOURCE") == "fixture",
                              max_test_cells=int(os.environ.get("AO_PHOTO_TEST_CELLS", "0")))
        except (SetupError, OSError) as exc:
            report(fatal=str(exc)[:200])
            return 2
        next_report = last_report = stop_at = 0.
        last = time.monotonic()
        while True:
            now = time.monotonic()
            if now-last > 6:
                # A crashed parent is not an instruction to clear the scene.
                # Keep files pinned until a new full simulator snapshot arrives.
                return 0
            for _ in range(32):
                try:
                    data, sender = sock.recvfrom(MAX_PACKET+1)
                except OSError:
                    break
                if sender != parent:
                    continue
                try:
                    msg = unpack(data, key)
                    if msg["kind"] == "control":
                        session.configure(msg)
                        last = session.gate.stamp
                except (ValueError, KeyError, TypeError, OverflowError):
                    continue
            session.poll()
            if session.stopping:
                stop_at = stop_at or now+1.3
                if session.cleared or not session.view or now >= stop_at:
                    break
            if not session.builder.thread.is_alive():
                raise RuntimeError("Converter stopped")
            need = session.gate.needed()
            if now >= next_report or (need and now-last_report >= .06):
                report(need)
                last_report = now
                next_report = now + (.1 if need else .5)
            # Block on control or simulator packets. No timer per cell.
            select.select([sock, session.sock], [], [], .035 if session.job else .09)
        report()
        return 0
    except Exception as exc:
        import traceback
        # Keep paths, provider URLs and local credentials out of the supervisor log.
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        summary = f"{type(exc).__name__} in {Path(frame.filename).name} line {frame.lineno}"
        if isinstance(exc, ImportError):
            report(fatal=f"Missing photogrammetry dependency ({exc.name})")
        else:
            report(fatal="" if session else summary)
            if os.environ.get("AO_PHOTO_TEST_DEBUG"):
                traceback.print_exc(file=sys.stderr)
        return 1
    finally:
        if session:
            session.close()
        sock.close()


if __name__ == "__main__":
    sys.exit(main())
