"""Native builds get no more threads than the images they build, and the
teams freed after them are counted by priority (OrthoStreamXP gap plan,
CPU row: 7,046 builds of 16 images or fewer ran on 14 threads on ref1).

See ``getortho._threads_for_work``, ``_native_build_context`` and
``_settle_native_team``; test_native_team_policy.py has the team policy.
"""

import threading
import types

import pytest

from autoortho import getortho

ROW, COL, ZOOM = 21728, 34432, 16


@pytest.fixture
def counted(monkeypatch):
    bumps = {}

    def bump(name, n=1):
        bumps[name] = bumps.get(name, 0) + n

    def bump_many(counts):
        for name, n in counts.items():
            bump(name, n)

    monkeypatch.setattr(getortho, "bump", bump)
    monkeypatch.setattr(getortho, "bump_many", bump_many)
    monkeypatch.setattr(getortho, "_native_cpu_budget", lambda: 8)
    monkeypatch.setattr(getortho, "NATIVE_THREADS_BY_WORK", True)
    return bumps


# ------------------------------------------------------------ the cap itself


def test_no_more_threads_than_images(counted):
    assert getortho._threads_for_work(None, 1) == 1
    assert getortho._threads_for_work(None, 4) == 4
    assert getortho._threads_for_work(0, 3) == 3
    # The caller's own cap stays when the work is larger.
    assert getortho._threads_for_work(2, 16) == 2
    assert getortho._threads_for_work(2, 1) == 1
    assert counted["native_threads_capped_by_work"] == 4


def test_large_builds_keep_their_cap(counted):
    # Work at or above the budget (or the cap): nothing changes, nothing counted.
    assert getortho._threads_for_work(None, 256) is None
    assert getortho._threads_for_work(None, 8) is None
    assert getortho._threads_for_work(4, 4) == 4
    assert "native_threads_capped_by_work" not in counted


def test_an_unknown_count_and_the_switch_leave_the_cap(counted, monkeypatch):
    assert getortho._threads_for_work(2, None) == 2
    assert getortho._threads_for_work(None, "many") is None
    monkeypatch.setattr(getortho, "NATIVE_THREADS_BY_WORK", False)
    assert getortho._threads_for_work(None, 1) is None
    assert getortho._threads_for_work(2, 1) == 2
    assert "native_threads_capped_by_work" not in counted


def test_a_failing_counter_does_not_reach_the_build(counted, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("stats down")

    monkeypatch.setattr(getortho, "bump", broken)
    assert getortho._threads_for_work(None, 1) == 1


def test_the_build_context_grants_at_most_the_work(counted, monkeypatch):
    monkeypatch.setattr(getortho, "_settle_native_team", lambda threads: 0)
    with getortho._native_build_context(cap=getortho._threads_for_work(None, 1)) as threads:
        assert threads == 1
    with getortho._native_build_context(cap=getortho._threads_for_work(None, 3)) as threads:
        assert threads == 3
    with getortho._native_build_context(cap=getortho._threads_for_work(None, 64)) as threads:
        assert threads == 4  # the default share, half the budget


# ------------------------------------------------ _try_native_mipmap_build


class _FakeNative:
    """Records the threads each build was given; every build fails, so the
    tile is left as it was."""

    def __init__(self):
        self.threads = []

    def build_single_mipmap(self, jpeg_datas, max_threads=None, **kwargs):
        self.threads.append((len(jpeg_datas), max_threads))
        return types.SimpleNamespace(success=False, error="test", data=b"")


@pytest.fixture
def tile(tmp_path, counted, monkeypatch):
    native = _FakeNative()
    monkeypatch.setattr(getortho, "_get_native_dds", lambda: native)
    monkeypatch.setattr(getortho, "_settle_native_team", lambda threads: 0)
    monkeypatch.setattr(getortho.CFG.autoortho, "native_mipmap_enabled", True, raising=False)
    t = getortho.Tile(COL, ROW, "BI", ZOOM, cache_dir=str(tmp_path / "tiles"), max_zoom=ZOOM)
    t.native = native
    for level in range(0, t.max_mipmap + 1):
        for chunk in t._create_chunks(ZOOM - level).ensure_all():
            chunk.data = b"\xff\xd8 not decoded by the fake"
            chunk.ready.set()
    yield t
    t.refs = 0
    t.close()


@pytest.mark.parametrize(
    "level, thread_cap, expected",
    [
        (4, None, 1),   # one image: one thread, not half the CPU
        (3, None, 4),   # four images
        (3, 2, 2),      # the level builder's own cap stays below the work
        (2, 2, 2),
        (1, None, 4),   # 64 images: the default share (half of 8)
    ],
)
def test_a_level_build_gets_no_more_threads_than_its_images(tile, level, thread_cap, expected):
    assert not tile._try_native_mipmap_build(
        level, None, build_priority=getortho.PRIORITY_PREFETCH, thread_cap=thread_cap
    )
    ((images, threads),) = tile.native.threads
    assert images == 4 ** (tile.max_mipmap - level)
    assert threads == expected


def test_a_level_build_without_the_switch_uses_the_share(tile, monkeypatch):
    monkeypatch.setattr(getortho, "NATIVE_THREADS_BY_WORK", False)
    assert not tile._try_native_mipmap_build(4, None)
    assert tile.native.threads == [(1, 4)]


# -------------------------------------------------------- the team counters


@pytest.fixture
def released(monkeypatch, counted):
    calls = []
    native = types.SimpleNamespace(
        release_thread_team=lambda: calls.append(threading.get_ident()) or True
    )
    monkeypatch.setattr(getortho, "_get_native_dds", lambda: native)
    monkeypatch.setattr(getortho, "_native_team_mine", threading.local())
    monkeypatch.setattr(getortho, "_native_team_kept", 0)
    return calls


def test_a_freed_team_reports_its_workers(released, counted):
    # 4 workers is over a quarter of the budget of 8: freed.
    assert getortho._settle_native_team(5) == 4
    assert counted["native_teams_released"] == 1
    assert counted["native_team_workers_released"] == 4


def test_a_kept_team_reports_none(released, counted):
    assert getortho._settle_native_team(3) == 0   # kept: 2 workers
    assert getortho._settle_native_team(2) == 0   # fits in what it keeps
    assert getortho._settle_native_team(1) == 0
    assert released == []
    assert "native_team_workers_released" not in counted


def test_a_team_that_fails_to_free_reports_none(monkeypatch, counted):
    native = types.SimpleNamespace(release_thread_team=lambda: False)
    monkeypatch.setattr(getortho, "_get_native_dds", lambda: native)
    monkeypatch.setattr(getortho, "_native_team_mine", threading.local())
    monkeypatch.setattr(getortho, "_native_team_kept", 0)
    assert getortho._settle_native_team(8) == 0
    assert "native_teams_released" not in counted


@pytest.mark.parametrize(
    "priority, lane",
    [
        (getortho.PRIORITY_LIVE, "live"),
        (30, "live"),                          # a far band's live read
        (getortho.PRIORITY_READ_AHEAD, "live"),
        (getortho.PRIORITY_PREFETCH, "background"),
        (getortho.PRIORITY_CACHE_REPAIR, "background"),
    ],
)
def test_builds_and_freed_teams_are_counted_by_priority(monkeypatch, counted, priority, lane):
    monkeypatch.setattr(getortho, "_settle_native_team", lambda threads: threads - 1)
    with getortho._native_build_context(threads=3, priority=priority) as threads:
        assert threads == 3
    assert counted["native_builds"] == 1
    assert counted["native_build_threads_total"] == 3
    assert counted[f"native_teams_released_{lane}"] == 1
    other = "background" if lane == "live" else "live"
    assert f"native_teams_released_{other}" not in counted


def test_a_build_whose_team_stays_counts_no_release(monkeypatch, counted):
    monkeypatch.setattr(getortho, "_settle_native_team", lambda threads: 0)
    with getortho._native_build_context(threads=2):
        pass
    with getortho._native_build_context(threads=1, priority=getortho.PRIORITY_PREFETCH):
        pass
    assert counted["native_builds"] == 2
    assert counted["native_build_threads_total"] == 3
    assert not [name for name in counted if name.startswith("native_teams_released_")]


def test_a_failing_counter_does_not_reach_the_build_context(monkeypatch, counted):
    def broken(counts):
        raise RuntimeError("stats down")

    monkeypatch.setattr(getortho, "bump_many", broken)
    monkeypatch.setattr(getortho, "_settle_native_team", lambda threads: 2)
    with getortho._native_build_context(threads=3) as threads:
        assert threads == 3
    # The slots were given back.
    assert getortho._native_thread_load() == (0, 0)
