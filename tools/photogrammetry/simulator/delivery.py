"""Join worker publications, SDK loads and first visibility by immutable asset ID."""
from collections import Counter, defaultdict
import csv
import json

from .capture import percentiles


def milliseconds(seconds):
    return round(1000*seconds, 4)


def events(path):
    with path.open(encoding="utf-8") as f:
        for line in f:
            yield json.loads(line)


def profile(out, began):
    intervals = defaultdict(list)
    publications = defaultdict(list)
    grants = Counter()
    granted = 0
    for event in events(out/"worker.jsonl"):
        if event["kind"] == "terrain" and event["hit"]:
            intervals["terrain"].append(milliseconds(event["elapsed"]))
        elif event["kind"] == "display":
            grants[event["reason"]] += 1
            granted += event["amount"]
        elif event["kind"] == "ready":
            for key in ("download", "wait", "http", "local", "convert"):
                if not event["reused"]:
                    intervals[key].append(milliseconds(event[key+"_s"]))
            if event.get("asset"):
                publications[event["asset"]].append((event["at"]-began, event))

    entries = {}
    for event in events(out/"objects.jsonl"):
        ident = event["id"]
        action = event["action"]
        row = entries.setdefault(ident, {"id": ident})
        t = event["wall_s"]
        if action == "request":
            row["request_s"] = t
        elif action == "loaded":
            row.update(grid=event["grid"], level=event["level"], asset=event["asset"], loaded_s=t,
                       triangles=event["triangles"], atlas=event["atlas"])
            for ready, details in reversed(publications[event["asset"]]):
                if ready <= row["request_s"]:
                    row.update(ready_s=round(ready, 7), reused=int(details["reused"]))
                    intervals["catalog"].append(milliseconds(row["request_s"]-ready))
                    break
        elif action == "place" and "place_s" not in row:
            row["place_s"] = t
            intervals["placement"].append(milliseconds(t-row["request_s"]))
        elif action in ("invalid", "injected_failure", "reference_failure", "drop"):
            row["end"] = action
            row["end_s"] = t

    first_pixels = {}
    if (out/"pixels.csv").is_file():
        with (out/"pixels.csv").open(encoding="utf-8") as f:
            for v in csv.DictReader(f):
                if int(v["pixels"]):
                    first_pixels.setdefault(int(v["id"]), int(v["frame"]))
    wanted = defaultdict(list)
    for key, n in first_pixels.items():
        wanted[n].append(key)

    with (out/"frames.csv").open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            t = float(r["wall_s"])
            for key in r["draw_ids"].split():
                entries[int(key)].setdefault("submitted_s", t)
            for key in wanted.get(int(r["frame"]), ()):
                entry = entries[key]
                entry["visible_s"] = t
                intervals["visibility"].append(milliseconds(t-entry["place_s"]))

    with (out/"delivery.csv").open("x", encoding="utf-8", newline="") as f:
        cols = ("id", "grid", "level", "triangles", "atlas", "asset", "reused", "ready_s", "request_s",
                "loaded_s", "place_s", "submitted_s", "visible_s", "end_s", "end")
        writer = csv.DictWriter(f, fieldnames=cols)
        writer.writeheader()
        writer.writerows(entries.values())

    return dict(grants=dict(grants), granted_bytes=granted, intervals={k: percentiles(v) for k, v in intervals.items()}, requested=len(entries),
                placed=sum("place_s" in v for v in entries.values()),
                submitted=sum("submitted_s" in v for v in entries.values()),
                visible=len(first_pixels) if (out/"pixels.csv").is_file() else None)


def coverage(out, count, size):
    """At most 1,600 binned points. Average coverage within each bin."""
    width = max(1, (count+1599)//1600)
    bins = []
    with (out/"pixels.csv").open(encoding="utf-8") as f:
        rows = csv.DictReader(f)
        if "pixels20" not in (rows.fieldnames or ()):
            return []
        columns = ["pixels16", "pixels18", "pixels19", "pixels20", "mixed"]
        if "pixels17" in rows.fieldnames:
            columns.insert(1, "pixels17")
        if "pixels22" in rows.fieldnames:
            columns[-1:-1] = ["pixels21", "pixels22"]
        for row in rows:
            k = int(row["frame"])//width
            if k == len(bins):
                bins.append([round(float(row["t"]), 3)]+[0]*len(columns))
            for i, level in enumerate(columns, 1):
                bins[k][i] += int(row[level])
    for j, values in enumerate(bins):
        total = min(width, count-j*width)*size[0]*size[1]
        values[1:] = [round(n*100/total, 4) for n in values[1:]]
    return bins
