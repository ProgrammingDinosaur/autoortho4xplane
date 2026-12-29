"""Tiny functional fixtures only. Never run a timed comparison in pytest."""
from collections import defaultdict
import json
import os
from pathlib import Path

import pytest

from autoortho.photogrammetry import fixtures, night, night_context
from autoortho.photogrammetry.bc1 import byte_count
from autoortho.photogrammetry.geo import Cell
from tools.photogrammetry import night_isolation as iso


def samples():
    for i, k, side, arm in iso.schedule():
        yield dict(repeat=i, sample=k, grid=f"{k:x}", atlas=side, arm=arm, day=byte_count(side),
                   day_mesh=f"mesh-{k}-{side}", emitted=byte_count(side//4), lit_hash=arm,
                   lookup_ms=0., helper_ms=1., bc1_ms=1., convert_ms=20.+(arm == "D"),
                   thread_cpu_ms=12.+(arm == "D"), matched=int(arm == "D"))


def test_balanced_same_inputs_and_aggregate_thread_cpu(tmp_path, monkeypatch):
    rows = list(samples())
    orders = defaultdict(list)
    for x in rows:
        orders[x["sample"], x["atlas"]].append(x["arm"])
    assert len(orders) == 24
    assert set(map("".join, orders.values())) == {"ADDAADDA", "DAADDAAD"}
    summary = iso.summarise(rows)
    assert [s["tier"] for s in summary] == [512, 1024, 2048]
    for s in summary:
        assert s["gate"] == "review" and s["shared"] == 32 and s["unique_shared"] == 8
        assert s["cpu_change_pct"] == pytest.approx(100/12)
        assert s["repeats"] == [1.]*4 and s["material_ms"] == 0.

    # Walk the entire output path with synthetic rows. Six warm-ups must
    # stay outside the measured sample. Do not load or time a DLL here.
    for folder in ("A", "D"):
        (tmp_path/folder).mkdir()
        (tmp_path/folder/"aophotonight.dll").write_text(folder)
    out = tmp_path/"isolated"
    iso.prepare(out, tmp_path/"A", tmp_path/"D")
    monkeypatch.setattr(iso, "_engines", lambda spec: {"A": None, "D": None})
    monkeypatch.setattr(iso, "fixture", lambda k, t, jpeg: (k, t))
    measured = iter(rows)
    warm = []

    def fake(inputs, arm, engine, index):
        if len(warm) < 6:
            warm.append((inputs, arm))
            return {}
        record = next(measured).copy()
        assert (record.pop("sample"), record["atlas"]) == inputs and record["arm"] == arm
        record.pop("repeat")
        return record

    monkeypatch.setattr(iso, "_bake", fake)
    assert iso.run(out) == 0
    assert len(warm) == 6 and next(measured, None) is None
    assert json.loads((out/"results.json").read_bytes()) == summary
    assert len((out/"bakes.csv").read_text().splitlines()) == 193
    with pytest.raises(ValueError):
        iso.run(out)


@pytest.mark.parametrize("change", ["day_mesh", "lit_hash", "emitted", "day", "matched", "arm"])
def test_uncomparable_input_stops_the_report(change):
    rows = list(samples())
    rows[-1][change] = "other" if change in ("arm", "day_mesh", "lit_hash") else 999
    with pytest.raises(ValueError):
        iso.summarise(rows)


def test_plan_never_loads_a_helper_and_changed_inputs_refuse_to_start(tmp_path, monkeypatch):
    dirs = [tmp_path/"A", tmp_path/"D"]
    for d in dirs:
        d.mkdir()
        (d/"aophotonight.dll").write_bytes(d.name.encode())
    out = tmp_path/"plan"
    monkeypatch.setattr(iso, "_engines", lambda *a: pytest.fail("unexpected helper load"))
    iso.prepare(out, *dirs)
    assert list(out.iterdir()) == [out/"plan.json"]
    assert len(json.loads((out/"plan.json").read_bytes())["sequence"]) == 192
    (dirs[1]/"aophotonight.dll").write_bytes(b"edited")
    with pytest.raises(ValueError):
        iso.run(out)
    assert not (out/"started").exists()


def test_one_parent_and_two_quarters_use_actual_sizes_and_keep_the_day_assets():
    folders = [os.getenv(k) for k in ("AO_TEST_PHOTO_NIGHT_V5", "AO_TEST_PHOTO_NIGHT")]
    if not all(folders):
        pytest.skip("Needs both private lighting helpers")
    engines = iso._engines(iso.plan(*(Path(d).parent for d in folders)))
    original = night.LIBRARY
    index = night_context.Index(iso.night_study.generated(iso.HOTEL, 3))
    jpeg = fixtures.boxes(Cell.at(*iso.HOTEL), 16)[0].jpeg
    for k, side in ((0, 512), (1, 1024), (3, 2048)):
        inputs = iso.fixture(k, side, jpeg)
        a, d = [iso._bake(inputs, arm, engines[arm], index) for arm in "AD"]
        assert a["day_mesh"] == d["day_mesh"] and a["day"] == d["day"] == byte_count(side)
        assert a["emitted"] == d["emitted"] and a["lit_hash"] != d["lit_hash"]
        assert not a["matched"] and d["matched"] > 0
        assert night.LIBRARY == original
