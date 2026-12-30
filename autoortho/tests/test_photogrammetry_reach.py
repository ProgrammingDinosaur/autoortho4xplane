"""The governor takes 3D scenery back only where that makes X-Plane faster."""
import random
from types import SimpleNamespace as NS

import pytest

from autoortho.photogrammetry.adaptive import Reach
from autoortho.photogrammetry.options import Options
from autoortho.photogrammetry.zone import GROW

SHOWN = 4000, 3000, 2000, 1100, 800, 500  # MiB on display after each step.


def fly(cost, seconds=600, shown=SHOWN, reach=None):
    """The steps over time, with a mean frame of cost(second, MiB) ms."""
    rnd, reach = random.Random(1), reach or Reach()
    now, frames, spent, used, steps = 100., 0, 0, shown[0]*.9, [(0, 0)]
    while now < 100+seconds:
        most = shown[reach.step]
        used += (most-used)*(.3 if most < used else .02)
        ms = cost(now-100, used)*rnd.uniform(.93, 1.07)
        count = max(1, int(100/ms))
        frames, spent, now = frames+count, spent+int(1000*count*ms), now+.1
        reach.observe(now, NS(moving=True, frames=frames, elapsed_us=spent, used_mb=used))
        if reach.step != steps[-1][1]:
            steps.append((now-100, reach.step))
    return reach, steps


def test_a_fast_simulator_keeps_everything():
    assert Reach().limits == (GROW, 1.) == Reach.STEPS[0]
    for cost in (lambda t, m: 12+m/3000, lambda t, m: 16.7, lambda t, m: (8 if t < 200 else 15)+m/3000):
        reach, steps = fly(cost)
        assert steps == [(0, 0)] and not reach.trials


def test_it_goes_as_far_as_needed_and_no_further():
    reach, steps = fly(lambda t, m: 20+m/150)
    assert reach.kept >= 2 and reach.step in (2, 3)
    assert all(b == a+1 or b == a-1 for (_, a), (_, b) in zip(steps, steps[1:]))
    assert steps[3][0] < 60  # Three steps within a minute.
    reach, _ = fly(lambda t, m: 18+m/60)
    assert reach.step >= 4


def test_buildings_come_back_at_once_when_they_were_not_the_reason():
    reach, steps = fly(lambda t, m: 40+m/3000)
    assert reach.step == 0 and reach.kept == 0
    away = [b[0]-a[0] for a, b in zip(steps, steps[1:]) if a[1]]
    assert max(away) < 25 and sum(away) < 60  # Of 600 seconds.
    starts = [t for (t, step), (_, before) in zip(steps[1:], steps) if step and not before]
    gaps = [b-a for a, b in zip(starts, starts[1:])]
    assert gaps == sorted(gaps) and gaps[0] > 100  # Less and less often.


def test_everything_returns_step_by_step():
    reach, steps = fly(lambda t, m: 12+m/3000+(m/150 if 100 < t < 200 else 0), 700)
    assert max(step for _, step in steps) >= 3 and reach.step == 0
    back = [t for (t, step), (_, before) in zip(steps[1:], steps) if step < before]
    assert len(back) >= 3 and min(b-a for a, b in zip(back, back[1:])) > 55


def test_a_step_that_changes_nothing_proves_nothing():
    """Early in a flight, no detail reaches so far out yet."""
    reach, _ = fly(lambda t, m: 20+m/90, shown=(2000, 2000, 1990, 1000, 700, 500))
    assert reach.step >= 3 and reach.kept


def test_little_scenery_is_never_blamed():
    reach, steps = fly(lambda t, m: 60., shown=(400,)*6)
    assert steps == [(0, 0)] and not reach.trials


@pytest.mark.parametrize("change", (dict(moving=False), None))
def test_a_pause_ends_a_trial_without_a_verdict(change):
    reach, _ = fly(lambda t, m: 40., 9.)
    assert reach.trial and reach.step == 1
    view = change and NS(frames=1, elapsed_us=1, used_mb=1, **change)
    reach.observe(200., view)
    assert not reach.trial and reach.step == 0 and not reach.samples and not reach.kept


def test_the_counters_of_a_new_plugin_start_again():
    reach, _ = fly(lambda t, m: 15., 30.)
    reach.observe(130.2, NS(moving=True, frames=3, elapsed_us=45000, used_mb=900))
    assert len(reach.samples) == 1 and not reach.mean


def test_session_storage_follows_the_drive():
    gib = 1 << 30
    assert Options().storage_gb == 0
    assert [Options().storage(free*gib)//gib for free in (0, 40, 100, 160, 900)] == [8, 8, 20, 32, 32]
    assert Options(storage_gb=5).storage(900*gib) == 5*gib
    assert Options.read(dict(storage_gb=-3)).storage_gb == 0
