"""Isolated entry point. No configuration, UI or imagery imports."""
from itertools import count
import json
import os
from pathlib import Path, PureWindowsPath
import select
import sys
import time

from . import workshop
from .cache_paths import SetupError
from .coordination import MAX_PACKET, address, channel, packet, unpack


def error_detail(operation, exc):
    """Keep the profile path out of both the worker packet and the parent log."""
    code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
    filename = getattr(exc, "filename", None)
    if isinstance(exc, SetupError):
        # Some setup checks include the rejected path in the message.
        filename = str(exc)
        if "/" not in filename and "\\" not in filename:
            return filename[:200]
    detail = type(exc).__name__
    if code is not None:
        detail += f" {code}"
    if filename:
        detail += f" ({PureWindowsPath(os.fsdecode(filename)).name})"
    return f"{operation} failed. {detail}"[:200]


def _status_packet(key, status, **fields):
    """Keep the coordinator alive even with full diagnostic samples."""
    try:
        return packet(key, "status", status=status, **fields)
    except ValueError:
        # Preserve credit, protection, provider refusals and the disk snapshot.
        # Only the optional high-cardinality trace samples may be shed.
        status = dict(status)
        for name in ("projected_levels", "nearby_levels", "merged_failures", "unexpected",
                     "latest", "last_target", "last_promotion_failure"):
            status.pop(name, None)
        try:
            return packet(key, "status", status=status, **fields)
        except ValueError:
            essential = ("protocol", "message", "linked", "camera", "stage", "source_bytes", "admission",
                         "building_request", "reductions", "graphics_mb", "areas_full", "provider_stop",
                         "denied", "helpers", "saved_3d", "disk_mb", "reserved_mb", "protected_mb",
                         "graphics_limit_mb", "source", "active", "loading", "load_failures", "frame_over_50")
            return packet(key, "status", status={k: status[k] for k in essential if k in status}, **fields)


def main(*, session_factory=None):
    if os.name == "posix" and os.environ.get(workshop.ADDRESS):
        # Only converters lower their priority. The worker must keep up with
        # the parent's short-lived permits even on a full processor.
        try:
            os.nice(max(0, 5-os.nice(0)))
        except OSError:
            pass
    if os.environ.get(workshop.ADDRESS):
        return workshop.main()
    target = os.environ.pop("AO_PHOTO_PARENT", "")
    if not target:
        return 2
    parent, key = address(target)
    root = Path(os.environ.pop("AO_PHOTO_XPLANE"))
    mounts = json.loads(os.environ.pop("AO_PHOTO_MOUNTS", "[]"))
    pid = os.getpid()
    seq = count(1)
    session = recorder = None
    sock = channel()

    def report(request=0, fatal="", refusal=None):
        if refusal:
            # Called on the receiver thread. Never wait for disk, a job
            # completion or the next poll to warn the surviving parent.
            status = dict(denied=True, provider_stop=refusal,
                          message=refusal["reason"]+". 3D downloads stopped for this session.")
        else:
            status = session.status() if session and not fatal else {"message": fatal or "Starting"}
            if session and not fatal and not session_factory:
                source = session.builder.source
                if source and getattr(source.get, "seen_nodes", None) is not None:
                    status.update(repeat_node_bytes=source.get.repeat_bytes,
                                  repeat_limit=source.get.repeat_limit,
                                  ahead_dropped_bytes=source.ahead_dropped_bytes,
                                  receive_http_s=round(session.builder.receive_http_s, 4))
        msg = _status_packet(key, status, seq=next(seq), at=time.monotonic(), pid=pid,
                             request=request, fatal=fatal)
        try:
            sock.sendto(msg, parent)
        except OSError:
            pass

    try:
        report()
        from .session import Session
        try:
            factory = session_factory or Session
            session = factory(root, mounts,
                              synthetic=os.environ.get("AO_PHOTO_TEST_SOURCE") == "fixture",
                              max_test_cells=int(os.environ.get("AO_PHOTO_TEST_CELLS", "0")))
        except (SetupError, OSError) as exc:
            report(fatal=error_detail("Opening the 3D workspace", exc))
            return 2
        if not session_factory and os.environ.pop("AO_PHOTO_INDEX_ACTIVE", "") == "1":
            session.index_allowed = True
        cache = os.environ.pop("AO_PHOTO_SAVED_ROOT", "")
        if cache and not session_factory and not os.environ.get("AO_PHOTO_CACHE_OFF"):
            from .cache_policy import EARTH
            try:
                limit = int(os.environ.pop("AO_PHOTO_SAVED_BYTES", "0"))
                if 0 < limit <= (100_000 << 30):
                    session.cache_generation = os.environ.pop("AO_PHOTO_SAVED_GENERATION", "")[:16]
                    session.enable_cache(cache, limit, EARTH, exclude=mounts)
            except (TypeError, ValueError, OverflowError):
                session.cache_problem = "Invalid saved 3D allowance"
        session.builder.on_denied = lambda: report(refusal=session._latch_denial())
        session.builder.shop = workshop.Workshop(workshop.helpers())
        if folder := os.environ.get("AO_PHOTO_VIEW_TRACE"):
            from .capture import CameraTrace
            recorder = CameraTrace(folder)
        next_report = last_report = stop_at = 0.
        stop_reported = False
        last = turn = time.monotonic()
        while True:
            now = time.monotonic()
            # After a pause of this process, the oldest waiting messages come
            # first. Its own silence is not the parent's.
            last += max(0., now-turn-1.)
            turn = now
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
                        # A delayed heartbeat still proves life at send time.
                        # Only Gate.apply can renew a permit or spendable credit.
                        if last < msg["at"] <= time.monotonic():
                            last = msg["at"]
                except (ValueError, KeyError, TypeError, OverflowError):
                    continue
            if now-last > 6:
                # A crashed parent is not an instruction to clear the scene.
                # Keep files pinned until a new full simulator snapshot arrives.
                return 0
            session.poll(recorder)
            if session.stopping:
                stop_at = stop_at or now+1.3
                if session.cleared or not session.view or now >= stop_at:
                    break
            if not session.builder.thread.is_alive() or not session.builder.converter.is_alive():
                raise RuntimeError("Converter stopped")
            need = session.gate.needed()
            if (now >= next_report or (need and now-last_report >= .04)
                    or (session.provider_stop and not stop_reported)):
                report(need)
                stop_reported = bool(session.provider_stop)
                last_report = now
                next_report = now + (.1 if need else .5)
            # Block on control or simulator packets. No timer per cell.
            wake = getattr(session.builder, "wake", None)
            select.select([sock, session.sock, *([wake] if wake else ())], [], [],
                          .02 if session.gate.streaming else .035 if session.job else .09)
            if wake:
                session.builder.rouse()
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
        if recorder:
            recorder.close()
        if session:
            session.close()
        sock.close()


if __name__ == "__main__":
    sys.exit(main())
