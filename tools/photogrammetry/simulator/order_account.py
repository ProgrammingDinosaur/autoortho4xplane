"""Account for the available line, the view and waits, without network access.

python -m tools.photogrammetry.simulator.order_account RUN OUTPUT [--written TSV]

RUN is one city recording under runs/, with sibling reach/ and home/ folders
beside runs/. OUTPUT is a separate working directory. All bytes by model are
estimates. SDK R is a load request, not a request for a network packet.
"""
import argparse
from collections import defaultdict
import csv
import json
import math
from pathlib import Path

import numpy as np

from autoortho.photogrammetry.geo import Cell, above, axes
from .order_trace import Ground, Recording, half_angle, region


def write(path, rows):
    with path.open("w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


def sightlines(f, cell):
    """Range to the nearest edge and intersection with the horizontal sector."""
    lat, lon, width, height = cell.frame
    ex, ny = axes(lat)
    east, north = (lon-f[:, 14])*ex, (lat-f[:, 13])*ny
    dx, dy = width*ex/2, height*ny/2
    distance = np.hypot(np.maximum(0., abs(east)-dx), np.maximum(0., abs(north)-dy))
    angle = np.arctan2(east, north)-np.deg2rad(f[:, 16])
    gap = abs((angle+math.pi) % math.tau-math.pi)-half_angle(f)
    radius = math.hypot(dx, dy)
    return distance, np.hypot(east, north)*np.sin(np.clip(gap, 0, math.pi/2)) <= radius


def ledger(rec):
    """Sample the route at 4 Hz and also at the exact frames of each event."""
    fly = rec.fly
    sample = np.arange(fly[0, 1], fly[-1, 1], .25)
    path = np.searchsorted(fly[:, 1], sample)
    aircraft = fly[path].copy()
    aircraft[:, 13:15] = aircraft[:, 10:12]
    separate = not np.array_equal(aircraft[:, 13:15], fly[path, 13:15])
    for m in rec.models:
        stages = dict(ask=m.ask, made=m.made, request=m.request, loaded=m.loaded, placed=m.placed)
        indices = np.searchsorted(fly[:, 1], list(stages.values())).clip(0, len(fly)-1)
        distance, seen = sightlines(fly[np.r_[indices, path]], Cell.of(m.key))
        row = dict(key=hex(m.key), level=m.level, mb=m.mb)
        for i, (label, wall) in enumerate(stages.items()):
            row[label] = wall-fly[0, 1]
            row[label+"_m"] = round(distance[i]) if math.isfinite(wall) else None
            row[label+"_seen"] = int(seen[i]) if math.isfinite(wall) else None
        visible = sample[seen[len(indices):]]
        for label in stages:
            at = stages[label]
            later = visible[visible >= at]
            delay = 0 if row[label+"_seen"] else later[0]-at if len(later) else math.inf
            row[label+"_wait"] = delay
            for window in (10, 30, 60):
                row[f"{label}_{window}"] = int(delay <= window)
        row["ever_shown_in_view"] = int(bool(row["placed_seen"]) or any(
            np.any((visible >= begin) & (visible < end)) for begin, end in m.intervals))
        close = distance[len(indices):] < 1000
        if separate:
            close |= sightlines(aircraft, Cell.of(m.key))[0] < 1000
        row["near_later"] = int(np.any((sample >= m.ask) & close))
        yield row


def totals(rows):
    """Estimated MB. Future windows count off-screen arrivals only."""
    by_range = defaultdict(lambda: defaultdict(float))
    for row in rows:
        for stage in ("ask", "made", "request", "loaded", "placed"):
            distance = row[stage+"_m"]
            band = "absent" if distance is None else (
                "0-1" if distance < 1000 else "1-3" if distance < 3000 else "3-6" if distance < 6000
                else "6-12" if distance < 12000 else "12+")
            group = by_range[stage, row["level"], band]
            group["total"] += row["mb"]
            group["in_view"] += row["mb"]*bool(row[stage+"_seen"])
            group["while_placed"] += row["mb"]*row["ever_shown_in_view"]
            for s in (10, 30, 60):
                returned = row.get(f"{stage}_{s}") and not row[stage+"_seen"]
                group[f"enters_{s}"] += row["mb"]*bool(returned)
    for (stage, level, band), counts in sorted(by_range.items()):
        yield dict(stage=stage, level=level, km=band, **counts)


def readiness(ground, models):
    """First known sharp file, load request and placement over each square."""
    at = np.full((3, *ground.shape), math.inf)
    for m in models:
        if m.level >= 19:
            area = at[(slice(None), *ground.slice(*region(m.key)))]
            np.minimum(area, np.array([m.made, m.request, m.placed])[:, None, None], out=area)
    return at


def observe(rec, ground, levels):
    """Disjoint causes for every non-sharp route square in the near view."""
    first = readiness(ground, rec.models)
    for t, f in enumerate(rec.frames):
        area, d, seen = ground.distances(t, 12000)
        shown = levels[t][area]
        use = (ground.mapped[area] | (shown > 0)) & ~ground.void[area]
        use &= (d >= 3000) | (ground.best[area] > 0) | (shown > 0)
        near = use & (d < 3000)
        view = near & seen
        sharp = shown >= 19
        wait = view & ~sharp
        made, request, placed = first[(slice(None), *area)]
        w = f[1]

        def percent(mask, level):
            return 100*np.count_nonzero(mask & (shown >= level))/max(1, np.count_nonzero(mask))

        yield dict(s=t, view=percent(view, 19), v20=percent(view, 20), squares=view.sum(),
                   near19=percent(near & (d < 1000), 19), near20=percent(near & (d < 1000), 20),
                   ring19=percent(near & (d >= 1000), 19), ring18=percent(use & (d >= 3000) & (d < 6000), 18),
                   far18=percent(use & seen & (d >= 3000) & (d < 12000), 18),
                   no_file=np.count_nonzero(wait & np.isinf(made)),
                   later=np.count_nonzero(wait & (made > w) & np.isfinite(made)),
                   ready=np.count_nonzero(wait & (made <= w) & (request > w)),
                   loading=np.count_nonzero(wait & (request <= w) & (placed > w)),
                   lost=np.count_nonzero(wait & (placed <= w)),
                   behind18=np.count_nonzero(wait & (shown == 18)),
                   wanted=view.sum()-np.count_nonzero(view & sharp))


def extra_coverage(reward, release, slots, starts=None):
    """Assign spare writes to earlier L19 quarters with perfect foresight.

    A column is one quarter, a row one second. An assignment earns all its
    future missing visible squares, normalized by view area. A quarter only
    pays once. In the auction each free write bids for its best improvement
    over the next alternative (including doing nothing). The sum of prices
    and each write's best remaining net gain bounds any feasible assignment.
    """
    extra = np.zeros(len(reward))
    if not len(slots) or not len(release):
        return extra, 0.
    # Optimize the mean from 60 s, still report the earlier samples.
    gain = reward.copy()
    gain[:60] = 0
    gains = gain[::-1].cumsum(axis=0)[::-1][slots]
    gains[np.asarray(slots if starts is None else starts)[:, None] < release] = 0.
    owner = np.full(len(release), -1)
    price = np.zeros(len(release))
    free = list(range(len(slots)))
    # Less than .01 percentage points on the mean, even for 1,800 writes.
    while free:
        i = free.pop()
        net = gains[i]-price
        j = net.argmax()
        top = net[j]
        if top <= 0:
            continue
        net[j] = 0
        price[j] += top-net.max()+.001
        if owner[j] >= 0:
            free.append(owner[j])
        owner[j] = i
    for j, i in enumerate(owner):
        if i >= 0:
            start = slots[i]
            extra[start:] += reward[start:, j]
    ceiling = price.sum()+np.maximum(0., (gains-price).max(axis=1)).sum()
    return extra, ceiling/max(1, len(reward)-60)


def spare(rec, ground, levels, rows):
    """Leave every seen or close model in place. What could unused work buy?

    Pin every group that has an in-view or close member, and its ancestors.
    Only transfer otherwise unused L19+ builds. Their replacements can show
    as soon as written, without a sibling wait, cost one job per quarter,
    require an L18 parent already built and remain available forever.
    Also price whole groups on land known to reach L19. Pay four consecutive
    free writes, with the parent ready by the first, then wait a second.
    This sensitivity check misses unrecorded sources and ignores memory.
    """
    pinned, available = set(), {}
    for m, r in zip(rec.models, rows):
        if m.level == 18 and not m.key >> 32:
            available.setdefault(m.key, m.made)
        if m.key >> 40 and (r["ask_seen"] or r["ever_shown_in_view"] or r["near_later"]):
            pinned.update(above(m.key))
    released = {}
    slots = []
    for m in rec.models:
        if m.level >= 19 and m.level == Cell.of(m.key).sharpest and above(m.key)[0] not in pinned:
            t = np.searchsorted(rec.frames[:, 1], m.made)
            if t < len(rec.frames):
                slots.append(t)
    missing = defaultdict(lambda: np.zeros(len(rec.frames)))
    groups = defaultdict(lambda: np.zeros(len(rec.frames)))
    recorded = np.maximum(ground.best, levels.max(axis=0)) >= 19
    for t in rec.seconds:
        area, d, seen = ground.distances(t)
        shown = levels[t][area]
        known = ((ground.mapped[area] & (ground.best[area] > 0)) | (shown > 0)) & ~ground.void[area]
        view = known & seen & (d < 3000)
        j, i = np.nonzero(view & (shown < 19))
        quarters = ((j+area[0].start+ground.row)//4 << 24) + (i+area[1].start+ground.col)//4
        for q, n in zip(*np.unique(quarters, return_counts=True)):
            home = (q >> 25) << 16 | (q & 0xffffff) >> 1
            if home in available:
                released[q] = np.searchsorted(rec.frames[:, 1], available[home])
                missing[q][t] = 100*n/view.sum()
        possible = recorded[area][j, i]
        homes = (quarters >> 25) << 16 | (quarters & 0xffffff) >> 1
        for home, n in zip(*np.unique(homes[possible], return_counts=True)):
            if home in available:
                groups[home][t] = 100*n/view.sum()
    reward = np.array(list(missing.values())).reshape(-1, len(rec.frames)).T
    extra, upper = extra_coverage(reward, np.array(list(released.values())), slots)
    reward = np.array(list(groups.values())).reshape(-1, len(rec.frames)).T
    release = np.searchsorted(rec.frames[:, 1], [available[k] for k in groups])
    ends = [t+1 for t in slots[3::4] if t+1 < len(rec.frames)]
    grouped, _ = extra_coverage(reward, release, ends, slots[::4][:len(ends)])
    return len(slots), extra, upper, grouped


def foresight(rec, ground, levels):
    """Best-case L19 on this line, one job per quarter, ignoring exchange lag.

    Give every L19+ slot the next quarter needed in view or already sharp
    within 1 km, earliest first. This sacrifices L20+. Keep jobs forever,
    assume every quarter exists and can start at time zero. Report both
    a schedule and an independent upper bound on what can show each second.
    """
    footprints = []
    deadlines = {}
    for t in rec.seconds:
        area, d, seen = ground.distances(t)
        shown = levels[t][area]
        known = ((ground.mapped[area] & (ground.best[area] > 0)) | (shown > 0)) & ~ground.void[area]
        view = known & seen & (d < 3000)
        close = known & (d < 1000) & (shown >= 19)
        j, i = np.nonzero(view | close)
        quarters = ((j+area[0].start+ground.row)//4 << 24) + (i+area[1].start+ground.col)//4
        for key in np.unique(quarters):
            deadlines.setdefault(key, t)
        footprints.append(np.unique(quarters[view[j, i]], return_counts=True))
    rank = {key: i+1 for i, key in enumerate(deadlines)}
    slots = [m.made for m in rec.models if m.level >= 19 and m.level == Cell.of(m.key).sharpest]
    paid = np.searchsorted(slots, rec.frames[:, 1], side="right")
    for t, (keys, counts) in enumerate(footprints):
        cost = np.array([rank[k] for k in keys], dtype=int)
        size = max(1, counts.sum())
        yield dict(s=t, paid=paid[t], due=sum(v <= t for v in deadlines.values()),
                   edf=100*counts[cost <= paid[t]].sum()/size,
                   ceiling=100*np.sort(counts)[::-1][:paid[t]].sum()/size)


def account(rec, folder):
    ground = Ground(rec)
    levels = ground.paint(rec.models)
    rows = list(observe(rec, ground, levels))
    check = json.loads((rec.run/"score.json").read_text(encoding="utf-8"))["flights"][rec.city]["sharpness"]
    error = max(abs(rows[int(t)]["view"]-v["view 0-3km"]["19"]) for t, v in check.items())
    print(rec.run.name, "maximum difference from saved view scores, pp", round(error, 2))
    ledger_rows = list(ledger(rec))
    for row in ledger_rows:
        for label in ("ask", "made", "request", "loaded", "placed"):
            t = np.searchsorted(rec.frames[:, 1], row[label]+rec.fly[0, 1])
            row[label+"_wanted"] = rows[t]["wanted"] if t < len(rows) else None
    oracle = list(foresight(rec, ground, levels))
    jobs, extra, upper, grouped = spare(rec, ground, levels, ledger_rows)
    for row, gain, four in zip(oracle, extra, grouped):
        row.update(extra=gain, grouped=four)
    print("unseen groups, writes / gain / upper / in fours, pp",
          jobs, round(extra[60:].mean(), 3), round(upper, 3), round(grouped[60:].mean(), 3))
    folder.mkdir(exist_ok=True, parents=True)
    for table, data in (("models", ledger_rows), ("traffic", list(totals(ledger_rows))),
                        ("wait", rows), ("oracle", oracle)):
        write(folder/f"{rec.run.name}-{table}.csv", data)
    print("node MB / estimated dropped", round(rec.total), round(rec.dropped),
          "unmatched writes", rec.missing_writes)
    for label, group in (("actual", rows), ("open", oracle)):
        values = np.array([r["view" if label == "actual" else "edf"] for r in group[60:]])
        print(label, "from 60 s, mean / min", round(values.mean(), 2), round(values.min(), 2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--written", type=Path)
    args = parser.parse_args()
    account(Recording(args.run, args.written), args.output)
