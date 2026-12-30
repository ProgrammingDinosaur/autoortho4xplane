"""Exercise byte grants at the real view cadence with no sockets or disk I/O."""
from collections import deque
from types import SimpleNamespace as NS

import pytest

from autoortho.photogrammetry import protocol as wire
from autoortho.photogrammetry.geo import above
from autoortho.photogrammetry.options import MiB
from autoortho.photogrammetry.session import Session, UPLOAD_PACE


JOINED, SINGLE, TINY = 11_184_952, 699_192, 174_904


def queue(*textures, slow=True):
    s = object.__new__(Session)
    s.view = NS(seq=1, snapshot=1, pending=0, used_mb=0, frame_ms=20.)
    s.state = s.placed = NS(revision=1, active={}, pending={}, warming={}, failed={})
    s.options, s.sent = NS(far_m=12000), []
    s.gate, s.governor = NS(clear=lambda _: True), NS(level=int(slow))
    s.frames, s.pace_after, s.scene_start = deque(maxlen=24), 0., 0.
    s.last_budget, s.pace, s.credit = 100., UPLOAD_PACE[0 if slow else 1], 4*MiB
    s.reported, s.allowed, s.slow_until = 100., set(), 0.
    s.for_first = 0.
    s.guard, s.mode, s.graphics = "", wire.SHOW, 4096
    s.offered = [NS(key=i, asset=i.to_bytes(16, "little"), texture=t, weight=t+MiB)
                 for i, t in enumerate(textures, 1)]
    s.token, s.generation, s.seq = bytes(16), 1, 1
    s._send = s.sent.append
    return s


def grant(s, dt=.125):
    s.view.seq += 1
    s._display(s.last_budget+dt)
    *_, amount, _, allowed = wire.GRANT.unpack(s.sent[-1])
    assert amount <= wire.MAX_GRANT and allowed <= wire.MAX_LOADS
    return allowed, amount


def test_slow_upload_can_ever_afford_the_largest_joined_model():
    for size in (JOINED, wire.WholeRow.MOST[0]):
        s = queue(size)
        for i in range(1, 2401):
            allowed, amount = grant(s)
            if allowed:
                break
        assert (allowed, amount) == (1, size)
        # Accrue at 4 MiB/s, never borrow from the future.
        assert size <= 4*MiB + i*.125*UPLOAD_PACE[0]
        assert i <= 24


@pytest.mark.parametrize("small", [TINY, SINGLE, 2_796_216])
def test_oldest_upload_makes_progress_alongside_a_stream_of_smaller_ones(small):
    s = queue(JOINED, small)
    calls = [grant(s) for _ in range(96)]
    assert calls[0] == (1, small)
    assert all(c in ((0, 0), (1, small), (1, JOINED)) for c in calls)
    assert calls.count((1, JOINED)) >= 2
    assert calls.count((1, small)) >= 3
    for i in range(1, len(calls)+1):
        assert sum(x for _, x in calls[:i]) <= 4*MiB + i*.125*UPLOAD_PACE[0]


def test_slow_upload_does_not_dump_saved_credit_into_a_different_queue():
    s = queue(JOINED, *([SINGLE]*12))
    for _ in range(28):
        grant(s)
    s.offered.pop(0)
    s.governor.level = 0
    for _ in range(9):
        allowed, amount = grant(s)
        assert amount <= 4*MiB and allowed*SINGLE == amount
    assert allowed


@pytest.mark.parametrize("reason", ["disk", "pending", "guard", "slow", "stale", "full"])
def test_saving_for_one_upload_obeys_every_veto(reason):
    s = queue(JOINED, SINGLE)
    if reason == "disk":
        s.gate.clear = lambda _: False
    if reason == "pending":
        s.view.pending = 1
    if reason == "guard":
        s.guard = "Simulator not ready"
    if reason == "slow":
        s.slow_until = 300.
    if reason == "stale":
        s.view.snapshot = 2
        s.reported = 0.
    if reason == "full":
        s.view.used_mb = s.graphics
    assert all(grant(s) == (0, 0) for _ in range(120))


def test_fast_upload_retains_the_existing_byte_and_slot_limits():
    s = queue(*([2*MiB]*20), slow=False)
    assert grant(s) == (wire.MAX_LOADS, wire.MAX_GRANT)
    assert grant(s) == (6, 12*MiB)


def test_a_ready_block_of_bare_land_gets_a_slot_before_distant_singles():
    s = queue(TINY, TINY, 2_796_216, TINY, 2_796_216, slow=False)
    near, first, sharp, second, block = s.offered
    for row in s.offered:
        row.level = 16
    sharp.level = 19
    block.key = (2 << 32) + 5
    parts = {(r << 16) + c: bytes([4*r+c])*16 for r in range(4) for c in range(20, 24)}
    rows = tuple(s.offered)
    singles = {row.key: row for row in rows[:-1]}
    singles.update({k: NS(key=k, asset=a, level=16) for k, a in parts.items()})
    picks = {key: NS(distance=7000, zone=7000) for key in singles}
    picks[near.key].distance = 2500
    s.options.near_m = 3000
    s.store = NS(records={})
    s.demand = NS(zone=True, picks=picks, under=set(), rows=lambda *args: singles, settled=None, filled=None)
    s.joins = NS(active={}, begun=set(), assets={block.asset: NS(parts=parts)},
                 savings=lambda: 0, arrange=lambda *args, **kw: rows)
    chosen, offered = s._catalog(100.)
    assert chosen is singles
    assert offered == (near, block, sharp, first, second)

    # With one load permitted, cover sixteen cells in place of one.
    s.offered = offered
    s.governor.level = 1
    s.state.active[near.key] = near.asset
    assert grant(s) == (1, block.texture)
    assert s.allowed == {block.asset}

    # A partly shown group is an exchange, not sixteen new cells.
    s.state.active[20] = parts[20]
    assert s._catalog(101.)[1] == rows
    s.state.active.clear()
    s.state.active[above(20)[0]] = b"parent"
    assert s._catalog(102.)[1] == rows
    s.state.active.clear()
    s.demand.under.update((first.key, second.key))
    assert s._catalog(103.)[1] == rows
    s.demand.under.clear()
    s.joins.begun.add(block.asset)
    assert s._catalog(104.)[1] == rows
