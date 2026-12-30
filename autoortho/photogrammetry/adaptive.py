"""Reduce the cost of new mesh work without dropping displayed scenery."""
from collections import deque
from functools import partial
import math

if __package__.startswith("autoortho."):
    from autoortho.graphics_memory import margins, read as read_card
else:
    from graphics_memory import margins, read as read_card
from .geo import distance
from .options import MOST_GRAPHICS_MB
from .zone import GROW


# A queue can drain before the final write finishes. Both indicators veto
# work until settled. Neither alone indicates mesh contention before startup.
_STARTUP_BLOCKS = ("startup", "row_queue_bytes", "row_writing")
# After a loading screen the simulator and the imagery catch up by themselves.
# The vetoes hold everything meanwhile. It says nothing about the cost of 3D.
LOADING_GRACE = 20.


class Governor:
    """A soft limit behind the per-resource hard vetoes and graphics ceiling.

    The simulator reports its slowest frame each telemetry interval. Compare
    like samples across recovery windows, not absolute FPS against a monitor's
    refresh rate. A blocked transfer never gains permission from this class.
    """
    def __init__(self, *, resumed_at=-math.inf):
        self.frames = deque(maxlen=40)
        self.timing = deque(maxlen=64)
        self.cautious = False
        self.busy_since = self.quiet_since = self.probe_at = None
        self.window = self.losses = self.level = self.transitions = 0
        self.previous = self.baseline = 0.
        self.resumed_at = resumed_at
        self.delay = 30.
        self.state, self.reason = "idle", ""
        self.changed_at = 0.
        self.live_pressure = False
        self.resume_detail = False
        self.detail_blocked = False
        self.detail_since = None
        self.detail_baseline = self.detail_samples = 0

    def startup_detail(self, now):
        """A pre-flight imagery backlog can shrink reach before any model exists.

        Keep that smaller footprint. After two quiet seconds let the closest
        upgrades use their intended texture without fetching any extra nodes.
        A real contention event or frame regression cancels this exception.
        """
        return (self.level > 0 and not self.live_pressure and self.quiet_since is not None
                and now-self.quiet_since >= 2 and self.probe_at is None)

    @property
    def far_fraction(self):
        return .9 ** max(0, self.level-1)

    @property
    def p95(self):
        return sorted(self.frames)[math.ceil(.95*len(self.frames))-1] if self.frames else 0.

    def _smooth(self, now, view, sample):
        """Use every frame over the last two seconds, not just each report's worst."""
        if sample:
            if self.timing and (view.frames < self.timing[-1][1] or view.elapsed_us < self.timing[-1][2]
                                or now-self.timing[-1][0] > 1.):
                self.timing.clear()
            self.timing.append((now, view.frames, view.elapsed_us))
        while self.timing and now-self.timing[0][0] > 2.:
            self.timing.popleft()
        if not self.timing or now-self.timing[-1][0] > .5:
            return False
        then, frames, elapsed = self.timing[0]
        count = view.frames-frames
        return (self.timing[-1][0]-then >= 1.5 and count > 0
                and 0 < view.elapsed_us-elapsed <= Reach.SMOOTH*1000*count)

    def _state(self, now, name, reason):
        if (self.state, self.reason) != (name, reason):
            self.transitions += 1
            self.changed_at = now
            self.state, self.reason = name, reason

    def observe(self, now, view, guard, blocks, queue_age, sample):
        self.resume_detail = False
        if view is None or not view.moving or guard in ("Models hidden", "Camera updates interrupted"):
            self.busy_since = self.quiet_since = self.probe_at = self.resumed_at = None
            self.frames.clear()
            self.timing.clear()
            self.detail_since = None
            if self.level:
                self.detail_blocked = True
            self._state(now, "idle", guard)
            return
        if self.resumed_at is None:
            self.resumed_at = now
        if sample and view.frame_ms > 0:
            self.frames.append(view.frame_ms)
        reasons = [r for k in ("cpu", "network", "disk") for r in blocks.get(k, ())
                   if r not in ("settling", "hidden")]
        critical = next((r for r in reasons if r in (
            "ram_brake", "memory reserve", "disk_brake", "monitor unavailable",
            "stale_worker", "missing_worker", "stopping")), None)
        reason = critical or guard or (reasons[0] if reasons else "")
        smooth = self._smooth(now, view, sample)
        if self.probe_at is not None:
            dt = now-self.probe_at
            if (2 <= dt <= 10 and self.baseline > 0 and len(self.frames) >= 6
                    and self.p95 > self.baseline * 1.05 and not smooth):
                self.level = min(3, self.level+1)
                self.live_pressure = True
                self.cautious = True
                self.delay = min(300., self.delay*2)
                self.quiet_since = now
                self.probe_at = None
                self._state(now, "recovering", "frame regression")
                return
            if dt > 10:
                self.probe_at = None
                self.delay = 30.
        if reason:
            self.quiet_since = self.detail_since = None
            loading = not critical and now-self.resumed_at < LOADING_GRACE
            if self.busy_since is None or loading:
                if not self.level and self.probe_at is None:
                    self.detail_blocked = False
                    self.detail_baseline = self.p95
                self.busy_since = now
                self.window = self.losses = 0
            if guard or any(r not in _STARTUP_BLOCKS for r in reasons):
                self.detail_blocked = True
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
                if self.level > 1:
                    self.detail_blocked = True
            if critical:
                self.level = max(1, self.level)
            if self.level and (critical or guard):
                self.cautious = True
            if self.level and (guard or view.active or view.pending or view.placements or queue_age > 0
                               or any(r not in _STARTUP_BLOCKS for r in reasons)):
                self.live_pressure = True
            state = "critical" if critical else "constrained" if self.level else "busy"
            self._state(now, state, reason)
            return
        self.busy_since = None
        if self.quiet_since is None:
            self.quiet_since = now
        quiet = now-self.quiet_since
        # A short scenery load can interrupt the last part of a displayed
        # hotel. Require a fresh interval after *all* settling signals, and
        # stable frames relative to the pre-load baseline. Never expand the
        # radius, stream cap or general texture budget on this exception.
        if (self.level != 1 or self.delay != 30. or self.probe_at is not None
                or self.detail_blocked or not self.detail_baseline or any(blocks.values())):
            self.detail_since = None
        else:
            if self.detail_since is None:
                self.detail_since, self.detail_samples = now, 0
            if sample and view.frame_ms > 0:
                self.detail_samples += 1
                if view.frame_ms > 40:
                    self.detail_since, self.detail_samples = now, 0
            self.resume_detail = (now-self.detail_since >= 5. and self.detail_samples >= 12
                                  and 0 < self.p95 <= min(38., 1.05*self.detail_baseline))
        # A drained imagery queue can refill long before a 30 s timeout.
        # Try one step after two clean seconds with a measured smooth flight.
        # A brake, failed trial or missing frame counters keeps the long wait.
        delay = 2. if smooth and not self.cautious else self.delay
        if self.level and quiet >= delay and not any(blocks.values()):
            self.level -= 1
            self.resume_detail = False
            if not self.level:
                self.live_pressure = self.cautious = False
            self.baseline = self.p95
            self.frames.clear()
            self.probe_at = self.quiet_since = now
        if self.level or self.probe_at is not None or quiet < 2 or any(blocks.values()):
            self._state(now, "recovering", "")
        else:
            self._state(now, "normal", "")


class Reach:
    """How far out 3D scenery may go, by what it costs X-Plane.

    The governor above limits new work. This limits what is on display, from
    the outside inwards: first the sharp models in the distance, then the draw
    distance. A slow frame does not say what made it slow. So this takes one
    step, measures again, and goes back if that was no help.
    """
    # Close models in ordinary reaches, and the part of the draw distance.
    STEPS = (GROW, 1.), (.75*GROW, 1.), (.5*GROW, 1.), (1., 1.), (1., .6), (1., .35)
    # A recorded flight went from 80 to 52 images per second over the city on its
    # own. Taking detail away for that would be the only thing anyone notices.
    SLOW, SMOOTH = 33., 25.  # ms of a mean frame: always slow, and never.
    WORSE = 1.25    # Slow as well, against the best of the last minutes.
    GAIN = .95      # A step that brings less than this was not the reason,
    MATTERS = .85   # unless it left more than this on display. That proves nothing.
    LEAST_MB = 512  # Less than this on display cannot cost much.
    SPAN = 6.       # Seconds of frames in one measurement.
    SETTLE = 4.     # Seconds until the models of a step are gone.
    BACK, LEAVE, MOST = 30., 120., 900.

    def __init__(self):
        self.samples = deque()
        self.step = 0
        self.best = self.mean = 0.
        self.trial = None      # The step before, its frame time and MiB, and the time of the change.
        self.slow_since = self.calm_since = None
        self.stepped = -math.inf  # The last step back out.
        self.rest = -math.inf  # Leave everything alone until then.
        self.leave, self.back = self.LEAVE, self.BACK
        self.trials = self.kept = 0

    @property
    def limits(self):
        return self.STEPS[self.step]

    def _measure(self, now, view):
        """Mean frame time in ms, or 0 while there is too little to tell."""
        if self.samples and (view.frames < self.samples[-1][1] or now-self.samples[-1][0] > 2):
            self.samples.clear()
        self.samples.append((now, view.frames, view.elapsed_us))
        while now-self.samples[0][0] > self.SPAN:
            self.samples.popleft()
        first = self.samples[0]
        if now-first[0] < .8*self.SPAN or view.frames <= first[1]:
            return 0.
        return (view.elapsed_us-first[2])/1000/(view.frames-first[1])

    def observe(self, now, view, guard=""):
        """Once per view."""
        if view is None or not view.moving or guard:
            # A pause, a menu or a loading screen says nothing about flying.
            self.samples.clear()
            self.slow_since = self.calm_since = None
            if self.trial:
                self.step, self.trial = self.trial[0], None
            return
        self.mean = mean = self._measure(now, view)
        if self.trial:
            before, slow, used, at = self.trial
            if now-at < self.SETTLE:
                self.samples.clear()
            elif mean:
                if mean <= self.GAIN*slow:
                    self.trial = self.slow_since = None
                    self.kept += 1
                    self.leave = self.LEAVE
                elif view.used_mb > self.MATTERS*used and self.step+1 < len(self.STEPS):
                    self.step += 1
                    self.trial = before, slow, used, now
                    self.samples.clear()
                else:
                    self.trial = self.slow_since = None
                    self.step = before
                    self.rest = now+self.leave
                    self.leave = min(self.MOST, 2*self.leave)
            return
        if not mean:
            return
        # The best fades within minutes. Other land has other frame times.
        self.best = min(mean, self.best*1.0005) if self.best else mean
        slow = mean > self.SLOW or mean > max(self.SMOOTH, self.WORSE*self.best)
        if not slow:
            self.slow_since = None
            if self.step and mean < .9*self.SLOW:
                self.calm_since = self.calm_since or now
                if now-self.calm_since >= self.back:
                    self.step -= 1
                    if not self.step:
                        self.back = self.BACK
                    self.stepped, self.calm_since = now, now
            else:
                self.calm_since = None
            return
        self.calm_since = None
        self.slow_since = self.slow_since or now
        if (now-self.slow_since < self.SPAN/2 or now < self.rest or view.used_mb < self.LEAST_MB
                or self.step+1 == len(self.STEPS)):
            return
        if now-self.stepped < 30:
            # Slow again right after a step back out. Wait longer the next time.
            self.back, self.stepped = min(self.MOST, 2*self.back), -math.inf
        self.trials += 1
        self.trial = self.step, mean, view.used_mb, now
        self.step += 1
        self.samples.clear()


class Brake:
    """No speed limit for 3D scenery, until it takes something from the rest.

    Two things count. Satellite images take longer to arrive than on a free
    line, or the processor fills up. Each building costs about the same, so
    fewer downloads also mean less work. The limit then falls in steps, and
    rises again until it has no effect. The veto at 90 % of the processor
    still stops new buildings altogether.
    """
    HIGH, SEVERE, LOW = 80., 88., 70.  # Percent of the whole processor.
    STEP = .5   # Seconds between two decisions.
    CALM = 1.   # Seconds without a reason before the limit rises.
    LEAST = .2  # Of the best speed so far. Buildings never stop completely.

    def __init__(self):
        self.limit = math.inf  # Mbit/s
        self.best = self.rate = self.load = 0.
        self.reason = ""
        self.held_at = self.stepped = -math.inf
        self.issued = 0

    def measure(self, load):
        """Once per measurement of the processor in percent."""
        self.load = max(.5*(self.load+load), load if load >= self.SEVERE else 0.)

    def update(self, now, issued, crowded):
        """issued: bytes granted so far. crowded: imagery is slower than on a free line."""
        if now-self.stepped < self.STEP:
            return
        if now-self.stepped < 4*self.STEP:
            self.rate = (issued-self.issued)*8e-6/(now-self.stepped)
            self.best = max(self.best, self.rate)
        self.issued, self.stepped = issued, now
        self.reason = "imagery" if crowded else "processor" if self.load >= self.HIGH else ""
        if self.reason:
            self.held_at = now
            cut = .6 if crowded or self.load >= self.SEVERE else .85
            self.limit = max(4., self.LEAST*self.best, cut*min(self.limit, max(self.rate, .5*self.best)))
        elif now-self.held_at >= self.CALM and self.load < self.LOW:
            self.limit *= 1.6
            if self.limit > 1.5*self.best:
                self.limit = math.inf

    @property
    def roomy(self):
        """Room for 3D scenery and imagery at the same time."""
        return self.load < self.LOW


def nearby_models(view, placed, records, radius):
    """Keep actual instances around camera and aircraft until the last moment.

    Use the plugin's snapshot before joins are expanded. A pending replacement
    must neither take its predecessor's place nor require a new load here.
    """
    for key, asset in placed.active.items():
        rec = records.get(asset)
        if key in placed.waiting or not rec or not rec.valid or rec.row.key != key:
            continue
        row = rec.row
        if (distance(view.lat, view.lon, row.lat, row.lon) <= radius or
                view.flags & 8 and distance(view.aircraft_lat, view.aircraft_lon, row.lat, row.lon) <= radius):
            yield row


class Spare:
    """The part of the graphics memory that 3D scenery may use now.

    The parent decides, since it sees the satellite imagery, the simulator and
    the graphics card. Only 3D scenery can give memory back within seconds, so
    it follows what is really free. It grows while the card has room and its
    last step is used up, and gives way as soon as the card is nearly full.

    Except when X-Plane filled it. With room on the card, X-Plane doubles the
    detail of its own textures every few minutes, until nothing is left. Then it
    goes back by itself. In a recorded flight that took 14 GB more and a minute,
    and all that 3D scenery gave away meanwhile had been for nothing.

    Long frames do not count here. A rule that took models away for them cost a
    flight most of its detail with 17 GB free, and the long frames stayed.
    """
    QUIET = 2.
    LOOK = .25    # Seconds between two readings. The card can fill by 1 GiB in 2.5 s.
    GROW_S = 1.   # Give back quickly, grow more slowly.
    SETTLE = 6.   # After giving way, until the card shows what it brought.
    REST = 30.    # No growth for so long after giving way.
    # Of the share so far. Exchanges and detail far out have their own part of
    # it. In flights its use settled at 47 to 50 %. It must grow from there.
    USED = .4
    PATIENCE = 120.  # Seconds for X-Plane to take its own textures back.

    def __init__(self, card=partial(read_card, max_age=.2)):
        self.card = card
        self.reading = None
        self.share = self.base = None  # MiB now, and the ordinary share it started from.
        self.before = 0      # MiB it had when a limit took all of it.
        self.since = self.grow_at = 0.
        self.looked = -math.inf
        self.short = 0       # Readings in a row with too little free.
        self.gave = None     # When it last gave way, its use and the free memory before, and others' use after.
        self.useless = 0     # Times in a row that this brought nothing.
        self.enough = None   # Free memory at which giving more had stopped helping,
        self.again = 0.      # until then.
        self.urgent = self.clear = False
        self.least = math.inf   # MiB that X-Plane held at least, without the models.
        self.outside = None     # What other programs used when there was room.
        self.full_since = None  # Since when the card is full by its doing,
        self.waiting = False    # and whether it still has time to go back.

    def update(self, now, clear):
        """clear: imagery, simulator and PC have no objection at all."""
        if not clear:
            self.since = now
        self.clear = clear and now-self.since >= self.QUIET

    @property
    def spent(self):
        """The card is short of memory and 3D scenery cannot help any further."""
        # The imagery governor also reads this while the supervisor samples.
        share, reading = self.share, self.reading
        return (self.short > 0 and share is not None and reading is not None
                and (self.enough is not None or share <= self._floor(reading)))

    def can_give(self, now):
        """3D scenery still has memory to give, so nobody else has to."""
        return (bool(self.share) and self.reading is not None and now-self.looked < 4*self.LOOK
                and not self.spent)

    def _floor(self, reading=None):
        return min(self.base, max(384, (reading or self.reading).total//32))

    def graphics(self, now, options, limit, used, budget=0, held=0, full=False, base=None):
        """MiB for models. limit is the ordinary share as far as estimates tell.

        budget is a limit for all textures that the user has set, with held MiB
        of it in satellite imagery. Without one, base is the ordinary share and
        only the card itself decides how far it can go.
        A number in the settings is never exceeded, but a full card takes from
        it as well. full: the number of areas is used up. It grows with this
        budget, and small areas can reach it long before they fill the memory.
        """
        fresh = now-self.looked >= self.LOOK
        if fresh:
            self.looked, self.reading = now, self.card()
        most = options.graphics_budget_mb or MOST_GRAPHICS_MB
        if budget:
            # Only an explicit limit is shared with the imagery estimate.
            # Live free memory already accounts for all resident textures.
            most = min(most, max(0, int(.95*budget)-held))
        if self.reading is None:
            self.short = 0
            self.least, self.full_since, self.waiting = math.inf, None, False
            self.gave, self.enough, self.useless = None, None, 0
            self.urgent = False
            # What it had to give is no more its own because nobody can tell now.
            reduced = self.share if self.share is not None and self.share < (self.base or 0) else math.inf
            return min(options.graphics_mb, limit, most, reduced)
        total, free = self.reading[:2]
        most = min(most, total)
        self.base = min(options.graphics_mb, limit if budget or base is None else base, most)
        # A worker waiting at zero cannot report normal admission. On its
        # return it gets back what it had, as far as that still fits.
        if not most and self.share:
            self.before = self.share
        if self.share == 0 and most:
            self.share = min(self.before, most, used+max(0, free-margins(total).roomy)) or None
        if self.share is None:
            self.share, self.gave, self.enough, self.useless = self.base, None, None, 0
            # Even the first allowance has to fit beside what is already on the card.
            available = used+free-margins(total).roomy
            self.share = min(self.share, available if available >= 128 else self._floor())
        self.share = min(self.share, most)
        if fresh:
            self._look(now, used, most, full)
        self.urgent = free < margins(total).low and not self.waiting
        return self.share

    def _by_itself(self, now, used, roomy):
        """X-Plane has filled the card with its own textures, and can empty it again."""
        held = self.reading.simulator
        if held is None or self.reading.shared:
            self.least, self.full_since, self.outside = math.inf, None, None
            return False
        total, free = self.reading[:2]
        outside = max(0, total-free-held)
        if self.outside is None or free >= roomy:
            self.outside = outside
        self.least = min(self.least, max(0, held-used))
        # The recorded texture cycle added 14 GiB. Ordinary imagery alone
        # can add 1.5 GiB in five seconds. Never wait for a browser to close.
        if not self.short or held-used-self.least < 2048 or outside-self.outside >= roomy//4:
            self.full_since = None
            return False
        self.full_since = self.full_since or now
        return now-self.full_since < self.PATIENCE

    def _look(self, now, used, most, full):
        total, free = self.reading[:2]
        low, roomy, step = margins(total)
        self.short = self.short+1 if free < low else 0
        self.waiting = self._by_itself(now, used, roomy)
        if self.waiting:
            self.share = min(self.share, max(used, self._floor()))
            return
        if not self.short:
            self.gave, self.enough, self.useless = None, None, 0
            # The plugin charges both sides of an exchange to this same
            # grant, including pending and warming loads. Count the unused
            # part once, even if no new model has been reported yet.
            left = free-max(0, self.share-used)
            if free < roomy and left < low:
                self.share = min(self.share, max(self._floor(), used+free-low))
            elif (now >= self.grow_at and left >= step+roomy and self.clear
                  and (full or used >= self.USED*self.share)):
                self.share = min(most, self.share+step)
                self.grow_at = now+self.GROW_S
            return
        full_up = free < low//4
        coming = max(0, used-self.share)
        if free+coming >= low:
            return  # That will do.
        if full_up:
            # A saturated counter hides how much more is missing.
            self.gave, self.enough, self.useless = None, None, 0
        elif self.gave:
            at, before, then, settled = self.gave
            # Grade a release only after asking for enough to fill the
            # original deficit. New pressure can require another step now.
            if free < then or then < low//4:
                self.gave = None
        if self.gave and (self.useless or before-self.share >= low-then):
            others = total-free-used
            if not coming and settled is None:
                self.gave = now, before, then, others
            if coming or settled is None or now-at < self.SETTLE:
                return  # Still at it, or the card does not show it yet.
            self.gave = None
            # X-Plane may keep what it once had, or sharpen its own textures
            # with it. More of the same would only cost buildings. It proves
            # nothing while others are still filling the card.
            if free-then >= (before-used)//4:
                self.useless = 0
            elif others-settled < step//4:
                self.useless += 1
            if self.useless > 1:
                # Try again now and then, ever more rarely.
                self.enough, self.again = free, now+self.REST*(1 << min(6, self.useless-1))
        if self.enough is not None:
            if now < self.again and free >= self.enough-low//4:
                return
            self.enough = None
        now_used = min(self.share, max(used, self._floor()))
        share = max(self._floor(), now_used-step)
        if share < self.share:
            self.gave = now, *(self.gave[1:3] if self.gave else (used, free)), None
            self.share, self.grow_at = share, now+self.REST
