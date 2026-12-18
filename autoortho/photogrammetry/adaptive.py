"""Reduce the cost of new mesh work without dropping displayed scenery."""
from collections import deque
import math


class Governor:
    """A soft limit behind the per-resource hard vetoes and graphics ceiling.

    The simulator reports its slowest frame each telemetry interval. Compare
    like samples across recovery windows, not absolute FPS against a monitor's
    refresh rate. A blocked transfer never gains permission from this class.
    """
    def __init__(self):
        self.frames = deque(maxlen=40)
        self.busy_since = self.quiet_since = self.probe_at = None
        self.window = self.losses = self.level = self.transitions = 0
        self.previous = self.baseline = 0.
        self.delay = 30.
        self.state, self.reason = "idle", ""
        self.changed_at = 0.

    @property
    def far_fraction(self):
        return .9 ** max(0, self.level-1)

    @property
    def p95(self):
        return sorted(self.frames)[math.ceil(.95*len(self.frames))-1] if self.frames else 0.

    def _state(self, now, name, reason):
        if (self.state, self.reason) != (name, reason):
            self.transitions += 1
            self.changed_at = now
            self.state, self.reason = name, reason

    def observe(self, now, view, guard, blocks, queue_age, sample):
        if view is None or not view.moving or guard in (
                "Models hidden", "Camera updates interrupted", "Protecting takeoff or landing"):
            self.busy_since = self.quiet_since = self.probe_at = None
            self.frames.clear()
            self._state(now, "idle", guard)
            return
        if sample and view.frame_ms > 0:
            self.frames.append(view.frame_ms)
        reasons = [r for k in ("cpu", "network", "disk") for r in blocks.get(k, ())
                   if r not in ("settling", "hidden")]
        critical = next((r for r in reasons if r in (
            "ram_brake", "memory reserve", "disk_brake", "monitor unavailable",
            "stale_worker", "missing_worker", "stopping")), None)
        reason = critical or guard or (reasons[0] if reasons else "")
        if self.probe_at is not None:
            dt = now-self.probe_at
            if (2 <= dt <= 10 and self.baseline > 0 and len(self.frames) >= 6
                    and self.p95 > self.baseline * 1.05):
                self.level = min(3, self.level+1)
                self.delay = min(300., self.delay*2)
                self.quiet_since = now
                self.probe_at = None
                self._state(now, "recovering", "frame regression")
                return
            if dt > 10:
                self.probe_at = None
                self.delay = 30.
        if reason:
            self.quiet_since = None
            if self.busy_since is None:
                self.busy_since = now
                self.window = self.losses = 0
            duration = now-self.busy_since
            # Evaluate sustained pressure in successive five-second windows.
            # Stop after two ineffective reductions on the same constraint.
            window = int(duration / 5)
            if window > self.window and self.losses < 2:
                measure = self.p95 if guard == "Protecting simulator frame time" else max(1., queue_age)
                if self.window and measure >= .97*self.previous:
                    self.losses += 1
                else:
                    self.losses = 0
                self.window, self.previous = window, measure
                self.level = min(3, self.level+1)
            if critical:
                self.level = max(1, self.level)
            state = "critical" if critical else "constrained" if self.level else "busy"
            self._state(now, state, reason)
            return
        self.busy_since = None
        if self.quiet_since is None:
            self.quiet_since = now
        quiet = now-self.quiet_since
        if self.level and quiet >= self.delay and not any(blocks.values()):
            self.level -= 1
            self.baseline = self.p95
            self.frames.clear()
            self.probe_at = self.quiet_since = now
        if self.level or self.probe_at is not None or quiet < 2 or any(blocks.values()):
            self._state(now, "recovering", "")
        else:
            self._state(now, "normal", "")
