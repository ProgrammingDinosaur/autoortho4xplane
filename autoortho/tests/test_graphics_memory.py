"""One graphics card for X-Plane, satellite imagery and 3D scenery."""
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho import graphics_memory, hardware
from autoortho.graphics_memory import Reading, combine, margins, shared
from autoortho.hardware import apple_unified_vram
from autoortho.photogrammetry import protocol
from autoortho.photogrammetry.adaptive import Spare
from autoortho.photogrammetry.coordination import unpack
from autoortho.photogrammetry.options import AUTO_GRAPHICS_MB, MOST_GRAPHICS_MB, Options
from autoortho.ram_brake import RamBrake


def test_the_card_that_x_plane_uses_counts():
    cards = {"laptop": (128, 90), "card": (8188, 3000), "other": (12282, 100)}
    assert combine(cards, {}) == Reading(12282, 12182, None)
    ours = {"laptop": (16000, 0), "card": (7500, 2500), "other": (11500, 0)}
    assert combine(cards, ours) == Reading(8188, 5000, 2500)
    # Windows lowers the budget of X-Plane when others need their share.
    assert combine(cards, dict(ours, card=(4000, 2500))) == Reading(8188, 1500, 2500)
    assert combine(cards, dict(ours, card=(2000, 2500))) == Reading(8188, 0, 2500)
    assert combine({}, {}, (32768, 20000)) is None


@pytest.mark.parametrize("gigabytes", [8, 16, 24, 36, 64])
def test_shared_memory_is_the_free_ram_above_the_brake(gigabytes):
    """Apple processors and graphics built into the processor."""
    ram = gigabytes << 10
    keep = RamBrake.thresholds(ram << 20)[1] >> 20
    size = apple_unified_vram(ram << 20) >> 20
    assert shared((ram, keep+3000), size) == Reading(size, 3000, None, True)
    # 3D scenery gives way long before the brake stops the imagery.
    assert shared((ram, keep-1), size).free == 0
    assert shared((ram, ram), size).free <= size and shared((0, 0), size) is None
    # Windows and Linux: the budget of X-Plane counts as well.
    small = {"laptop": (128, 90)}
    assert combine(small, {"laptop": (15000, 4000)}, (ram, keep+3000)) == Reading(15000, 3000, 4000, True)
    assert combine(small, {"laptop": (5000, 4000)}, (ram, keep+3000)).free == 1000
    assert combine(small, {}, (ram, keep+3000)) == Reading(ram//2, 3000, None, True)


def test_the_plugin_accepts_every_share():
    """A larger one would make it ignore its orders, and the scenery would stand still."""
    folder = Path(graphics_memory.__file__).parent/"photogrammetry/plugin"
    limit = re.search(r"g->ceiling_mb <= (\d+)", (folder/"plugin.c").read_text(encoding="utf-8"))
    assert protocol.MAX_ROWS * sum(protocol.WholeRow.MOST[:2]) >> 20 <= MOST_GRAPHICS_MB <= int(limit[1])
    limit = re.search(r"#define MAX_ACTIVE (\d+)", (folder/"wire.h").read_text(encoding="utf-8"))
    assert protocol.MAX_ACTIVE == int(limit[1])


def test_a_mac_reads_its_ram(monkeypatch):
    monkeypatch.setattr(hardware.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(graphics_memory, "_ram", lambda: (16384, 9000))
    reading = graphics_memory._Mac().read(1.)
    assert reading.shared and reading.total == 16384*2//3 and reading.free == 9000-2560


def test_only_apple_silicon_and_rosetta_share_mac_ram(monkeypatch):
    monkeypatch.setattr(graphics_memory, "_ram", lambda: (32768, 24576))
    monkeypatch.setattr(hardware.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(hardware, "_run", lambda command: "0")
    assert graphics_memory._Mac().read(1.) is None
    monkeypatch.setattr(hardware, "_run", lambda command: "1")
    assert graphics_memory._Mac().read(2.) == shared((32768, 24576), 32768*2//3)


def drm(folder, **cards):
    for name, files in cards.items():
        for path, text in files.items():
            (folder/name/"device"/path).parent.mkdir(parents=True, exist_ok=True)
            (folder/name/"device"/path).write_text(text)
    return str(folder)


def test_linux_reads_what_its_drivers_tell(tmp_path, monkeypatch):
    monkeypatch.setattr(graphics_memory, "_ram", lambda: (32768, 16000))
    monkeypatch.setattr(graphics_memory.ct, "CDLL", lambda name: (_ for _ in ()).throw(OSError()))
    linux, MiB = graphics_memory._Linux, 1 << 20
    amd = {"vendor": "0x1002\n", "mem_info_vram_total": str(16368*MiB), "mem_info_vram_used": f"{5000*MiB}\n"}
    part = {"vendor": "0x1002\n", "mem_info_vram_total": str(512*MiB), "mem_info_vram_used": str(400*MiB)}
    intel, arc = {"vendor": "0x8086\n"}, {"vendor": "0x8086\n", "tile0/physical_vram_size_bytes": str(12 << 30)}
    assert linux(drm(tmp_path/"a", card0=part, card1=amd)).read(1.) == Reading(16368, 11368, None)
    keep = RamBrake.thresholds(32 << 30)[1] >> 20
    for name, cards in (("b", dict(card0=part)), ("c", dict(card0=intel))):
        assert linux(drm(tmp_path/name, **cards)).read(1.) == Reading(16384, 16000-keep, None, True)
    for name, cards in (("d", dict(card0=arc)), ("e", {})):
        with pytest.raises(OSError):
            linux(drm(tmp_path/name, **cards))


@pytest.mark.parametrize("bad", [None, "", "not a number", "-1"])
def test_a_failed_linux_counter_is_unknown_until_it_recovers(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(graphics_memory, "_ram", lambda: (32768, 24576))
    monkeypatch.setattr(graphics_memory.ct, "CDLL", lambda name: (_ for _ in ()).throw(OSError()))
    amd = {"mem_info_vram_total": str(8192 << 20), "mem_info_vram_used": str(8050 << 20)}
    card = graphics_memory._Linux(drm(tmp_path, card0=amd, card1={"vendor": "0x8086"}))
    path = tmp_path/"card0/device"
    assert card.read(1.) == Reading(8192, 142, None)
    for name in ("mem_info_vram_used", "mem_info_vram_total"):
        if bad is None:
            (path/name).unlink()
        else:
            (path/name).write_text(bad)
        assert card.read(2.) is None
    (path/"mem_info_vram_used").write_text("0")
    assert card.read(3.) is None
    (path/"mem_info_vram_total").write_text(amd["mem_info_vram_total"])
    assert card.read(4.) == Reading(8192, 8192, None)


def test_a_single_unreadable_linux_device_does_not_hide_a_good_discrete_card(tmp_path, monkeypatch):
    monkeypatch.setattr(graphics_memory.ct, "CDLL", lambda name: (_ for _ in ()).throw(OSError()))
    partial = {"mem_info_vram_total": str(8192 << 20)}
    good = {"mem_info_vram_total": str(4096 << 20), "mem_info_vram_used": str(3500 << 20)}
    card = graphics_memory._Linux(drm(tmp_path, card0=partial, card1=good))
    assert card.read(1.) == Reading(4096, 596, None)
    (tmp_path/"card0/device/mem_info_vram_used").write_text(str(6000 << 20))
    assert card.read(2.) == Reading(8192, 2192, None)


def test_a_failed_card_does_not_turn_into_the_integrated_gpu():
    card = graphics_memory._Linux.__new__(graphics_memory._Linux)
    card.handles, card.built_in, card.cards = [1], True, []
    card.nvml = NS(nvmlDeviceGetMemoryInfo=lambda handle, data: 1)
    assert card.read(1.) is None
    # Windows knows which adapter X-Plane is using even if its counter drops out.
    assert combine({"laptop": (128, 10)}, {"card": (8192, 7000)}, (32768, 20000)) is None


def test_windows_rejects_partial_counters_only_on_the_affected_card(monkeypatch):
    card = graphics_memory._Windows.__new__(graphics_memory._Windows)
    card.adapters = {"card_": (1, 8192), "other_": (2, 4096)}
    card._used = lambda: {"card_0": 100, "card_1": None, "other_0": 2048}
    monkeypatch.setattr(graphics_memory, "_ram", lambda: (32768, 24576))
    card._simulator = lambda now: {"card_": (8192, 7000)}
    assert card.read(1.) is None
    card._simulator = lambda now: {"other_": (4096, 1024)}
    assert card.read(2.) == Reading(4096, 2048, 1024)


@pytest.mark.parametrize("order", [("twin_", "card_", "chip_"), ("chip_", "card_", "twin_")])
def test_windows_reads_a_card_that_it_lists_twice(monkeypatch, order):
    """Without this a flight had no reading as soon as X-Plane ran, and a tenth of its detail."""
    card = graphics_memory._Windows.__new__(graphics_memory._Windows)
    sizes = {"twin_": (1, 32187), "card_": (2, 32187), "chip_": (3, 0)}
    card.adapters = {name: sizes[name] for name in order}
    used = {"card_phys_0": 10000, "chip_phys_0": 0}
    card._used = lambda: used
    monkeypatch.setattr(graphics_memory, "_ram", lambda: (196000, 160000))
    # The two are asked one after the other, so their numbers can differ a little.
    card._simulator = lambda now: {name: (31419, {"twin_": 8010, "card_": 8000, "chip_": 0}[name]) for name in order}
    assert card.read(1.) == Reading(32187, 22187, 8000)
    # It stands in for a silent entry of the same card only, never for a counter that fails.
    used["card_phys_0"] = None
    assert card.read(2.) is None
    # A card without any counter stays unknown beside one of another size.
    used["card_phys_0"], sizes["twin_"] = 10000, (1, 24564)
    card.adapters = {name: sizes[name] for name in order}
    assert card.read(3.) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Asks Windows about a running program")
def test_windows_still_answers_while_the_simulator_uses_the_card(monkeypatch):
    """Any program that draws can play X-Plane here."""
    psutil = pytest.importorskip("psutil")
    try:
        card = graphics_memory._Windows()
    except OSError:
        pytest.skip("no graphics counters")
    if (card.read(1.) or Reading(0, 0, None)).total < graphics_memory.INTEGRATED_MB:
        pytest.skip("no card of its own")
    card.process = None
    for process in psutil.process_iter(["name"]):
        if (process.info["name"] or "").lower() not in ("dwm.exe", "explorer.exe"):
            continue
        card.process = card.kernel.OpenProcess(0x400, False, process.pid)
        if card.process and any(use for _, use in card._simulator(2.).values()):
            reading = card.read(2.)
            assert reading and reading.simulator and 0 < reading.free <= reading.total
            return
    pytest.skip("no program that draws")


@pytest.mark.parametrize("total", [4096, 8188, 12282, 16376, 24564, 32187, 49000])
def test_margins_fit_the_card(total):
    m = margins(total)
    assert m.low == min(1024, max(512, total//16)) and m.roomy == 2*m.low and 128 <= m.step <= 512
    assert m.low <= total/8 and m.step < m.low


def test_a_pc_without_its_own_card_never_has_more_free_than_there_is():
    reading = shared((16379, 13136))
    assert reading.total == 8189 and 0 < reading.free <= reading.total


@pytest.mark.skipif(os.name != "nt", reason="Windows counters")
def test_a_real_reading_never_fails():
    reading = graphics_memory.read()
    assert reading is None or 0 <= reading.free <= reading.total


def test_only_scenery_needs_faster_card_readings(monkeypatch):
    calls = []
    source = NS(read=lambda now: calls.append(now) or Reading(24576, 8000, None))
    monkeypatch.setattr(graphics_memory, "_source", source)
    monkeypatch.setattr(graphics_memory, "_last", (-float("inf"), None))
    now = 100.
    monkeypatch.setattr(time, "monotonic", lambda: now)
    for now in (100., 100.25, 100.99, 101.):
        graphics_memory.read()
    assert calls == [100., 101.]
    spare = Spare()
    for now in (101., 101.25, 101.5):
        spare.graphics(now, Options(), 512, 0)
    assert calls == [100., 101., 101.25, 101.5]


def test_a_pc_without_a_reading_is_asked_once(monkeypatch):
    calls = []

    def source():
        calls.append(1)
        raise OSError
    monkeypatch.setattr(graphics_memory, "_source", None)
    monkeypatch.setattr(graphics_memory, "_last", (-float("inf"), None))
    monkeypatch.setattr(graphics_memory, "_Windows", source)
    monkeypatch.setattr(graphics_memory, "_Linux", source)
    monkeypatch.setattr(graphics_memory, "_Mac", source)
    assert [graphics_memory.read(now) for now in (10., 20., 30.)] == [None]*3 and len(calls) == 1


def fly(total, others, seconds=400, options=Options(), wants=MOST_GRAPHICS_MB, clear=lambda t: True, keeps=0., spare=None,
        budget=0, held=0):
    """A card with a simulator and imagery that use others(t), and models that follow the share."""
    used, freed, urgent, rows = 0., 0., 0, []
    spare = spare or Spare(None)
    spare.card = lambda: Reading(total, max(0, int(total-min(total, others(t)+used+keeps*freed))), None)
    base = max(1024, total-5120)//8
    for t in range(seconds):
        spare.update(t+100., clear(t))
        share = spare.graphics(t+100., options, min(base, options.graphics_mb), int(used), budget, held, base=base)
        before = used
        # As in the worker: coarser models take over, or with nothing left the rest just goes.
        urgent = urgent+1 if spare.urgent else 0
        used = min(share, wants, used+60) if used <= share else share if urgent > 5 else max(share, used-150)
        freed += max(0., before-used)
        rows.append((share, used, total-others(t)-used))
    return np.array(rows), spare


@pytest.mark.parametrize("total,others", [
    (32187, 9000), (32187, 22000), (24564, 9000), (16384, 5000), (12282, 5000),
    (8188, 4500), (8188, 6500), (6144, 2000), (4096, 1500)])
def test_grows_until_only_the_margin_is_left(total, others):
    rows, _ = fly(total, lambda t: others)
    low, roomy, step = margins(total)
    assert total-others-roomy-step < rows[-1, 0] <= total-others-roomy
    assert rows[-1, 2] >= roomy and (np.diff(rows[:, 0]) >= 0).all()


@pytest.mark.parametrize("total,start,full", [(32187, 15000, 28000), (12282, 5000, 9600), (8188, 3500, 6200)])
def test_gives_way_when_the_card_fills_up_and_comes_back(total, start, full):
    level = lambda t: np.interp(t, (0, 250, 280, 450, 460), (start, start, full, full, start))
    rows, spare = fly(total, level, 700)
    low, roomy, step = margins(total)
    share, _, free = rows.T
    assert share[449] < share[249] and share.min() >= min(384, share[0])
    # Never without memory for longer than a moment.
    assert (free[250:300] <= 0).sum() <= 12 and free[330:450].min() > low//4 and free[400:450].min() >= .9*low
    assert free[449] < roomy+2*step
    assert share[-1] > .9*share[249]
    # Once settled it stays, or models would come and go.
    assert len(set(share[360:450])) <= 2


def test_a_large_user_limit_and_a_small_session_drive_are_independent():
    options = Options.read(dict(quality="custom", graphics_budget_mb=15360, storage_gb=12)).effective()
    assert options.graphics_mb == 15360
    rows, _ = fly(32768, lambda t: 6000, options=options)
    assert rows[-1, 0] == 15360 and rows[:, 0].max() == 15360
    rows, _ = fly(32768, lambda t: 20000, options=options)
    assert rows[:, 0].max() <= 32768-20000-margins(32768).roomy


def test_an_unfilled_grant_cannot_spend_the_cushion():
    free = 2350
    spare = Spare(lambda: Reading(16384, free, None))
    spare.update(100., True)
    first = spare.graphics(100., Options(), 3072, 0)
    assert first <= free-margins(16384).roomy
    free = 12000
    for i in range(40):
        spare.update(101.+i, True)
        grant = spare.graphics(101.+i, Options(), 3072, 400, full=True)
        assert grant-400 <= free-margins(16384).roomy
    assert grant > 8192
    free = 1700
    assert spare.graphics(150., Options(), 3072, 400) <= 400+free-margins(16384).low


def test_cut_on_the_first_low_reading_and_count_releases_only_once():
    free = 2048
    spare = Spare(lambda: Reading(16384, free, None))
    spare.update(100., True)
    high = spare.graphics(100., Options(), 3072, 3072)
    free = 800
    cut = spare.graphics(100.5, Options(), 3072, high)
    assert high-margins(16384).step <= cut < high
    # Even if none of the requested exchanges has finished, this cut suffices.
    for i in range(1, 20):
        assert spare.graphics(100.5+.5*i, Options(), 3072, high) == cut
    # If the reading goes missing, use the estimate and let imagery decide.
    spare.card = lambda: None
    assert spare.graphics(111., Options(), 512, high) == 512
    assert not spare.spent and not spare.can_give(111.)


@pytest.mark.parametrize("free", [0, 230, 300])
def test_next_step_does_not_wait_six_seconds_for_an_insufficient_first_cut(free):
    used = 7500
    spare = Spare(lambda: Reading(16384, free, None))
    spare.share = used
    for i in range(4):
        grant = spare.graphics(100.+.3*i, Options(), 3072, used)
        # The worker begins exchanging distant models at 150 MiB/s.
        free += 45
        used -= 45
    assert free+used-grant >= margins(16384).low


def test_a_moment_without_memory_is_no_reason():
    rows, _ = fly(16376, lambda t: 9800 if 100 <= t < 102 else 8000, 140, wants=4400)
    assert (np.diff(rows[:, 0]) >= 0).all()


def test_stops_giving_when_it_brings_nothing():
    """X-Plane can keep what it once had, or sharpen its own textures with it."""
    others = lambda t: 5000 if t < 150 else 6300
    helps, _ = fly(12282, others, 400)
    kept, spare = fly(12282, others, 400, keeps=1.)
    assert helps[-1, 2] >= margins(12282).low and helps[-1, 0] > .8*helps[149, 0]
    assert spare.spent and not spare.can_give(500.)
    assert kept[-1, 0] > .6*kept[149, 0] and len(set(kept[250:, 0])) <= 3
    # With next to nothing left it goes on all the same.
    worse, _ = fly(12282, lambda t: 5000 if t < 150 else 12000, 400, keeps=1.)
    assert worse[-1, 0] == 384


def test_never_below_the_floor_and_the_imagery_has_to_help_then():
    rows, spare = fly(8188, lambda t: 7900, 100)
    assert rows[:, 0].min() == rows[-1, 0] == 383 and spare.spent and spare.urgent
    rows, spare = fly(32187, lambda t: 31900, 200)
    assert rows[-1, 0] == 32187//32 and spare.spent
    _, spare = fly(32187, lambda t: 9000, 100)
    assert spare.can_give(199.) and not spare.can_give(230.) and not spare.urgent


def test_a_number_in_the_settings_is_the_end_of_growth_but_not_a_right():
    options = Options(quality="custom", graphics_budget_mb=1000)
    rows, _ = fly(32187, lambda t: 9000, options=options)
    assert set(rows[:, 0]) == {1000}
    rows, _ = fly(12282, lambda t: 5000 if t < 100 else 11300, options=options)
    assert rows[99, 0] <= 1000 and rows[-1, 0] < 500


def test_the_users_limit_for_textures_holds_on_any_card():
    rows, _ = fly(32187, lambda t: 9000, budget=8000, held=4000)
    assert rows[-1, 0] == int(.95*8000)-4000
    rows, _ = fly(32187, lambda t: 9000, budget=8000, held=7900)
    assert rows[-1, 0] == 0


def test_grows_only_when_nobody_objects_and_it_is_used():
    rows, _ = fly(32187, lambda t: 9000, 100, clear=lambda t: False)
    assert set(rows[:, 0]) == {AUTO_GRAPHICS_MB}
    rows, _ = fly(32187, lambda t: 9000, 200, wants=1100)
    assert set(rows[:, 0]) == {AUTO_GRAPHICS_MB}
    # The number of areas can be used up long before the memory is.
    spare = Spare(lambda: Reading(32187, 20000, None))
    for t in range(100, 140):
        spare.update(t, True)
        share = spare.graphics(t, Options(), 3072, 1100, full=t > 110, base=3072)
        assert share == 3072 if t < 111 else share > 3072 or t < 114


def test_a_share_that_is_never_used_up_still_grows():
    """Exchanges and detail far out have their own part of it. With all else in place, 57 % is in use."""
    spare, share = Spare(lambda: Reading(8188, int(4188-.57*share), None)), 383
    for t in range(60):
        spare.update(100.+t, True)
        share = spare.graphics(100.+t, Options(), 383, int(.57*share), base=383)
    assert share >= 2300


def with_x_plane(seconds, own, before=8192, other=1900, options=Options()):
    """A card of 32 GB on which X-Plane holds own(t, free) MiB besides the models."""
    used, held, rows = float(before), own(0, 9e9), []
    spare = Spare(None)
    spare.share = spare.base = 3072
    spare.reading = Reading(32187, 20000, 0)
    spare.share = before
    for t in range(seconds):
        free = max(0, 32187-other-held-used)
        spare.card = lambda: Reading(32187, int(free), int(held+used))
        spare.update(t+100., True)
        share = spare.graphics(t+100., options, 3072, int(used), base=3072)
        used = min(share, used+60) if used <= share else max(share, used-150)
        held = own(t, free)
        rows.append((share, used, free, spare.urgent))
    return np.array(rows), spare


@pytest.mark.parametrize("part", (.42, .47, .49))
def test_the_share_keeps_growing_where_a_finished_plan_settles(part):
    """Recorded flights used 47 to 50 % of their share, and stayed there with 20 GB of the card free."""
    share = 12800
    spare = Spare(lambda: Reading(32607, 32607-9000-int(part*share), None))
    spare.share = share
    for step in range(200):
        spare.update(step/2, True)
        share = spare.graphics(step/2, Options(), 32607, int(part*share), base=3072)
    assert share > 20000


def test_x_plane_fills_the_card_and_goes_back_by_itself():
    """As recorded: 90 MB more per second for its own textures. Full, it halves them three times."""
    state = {"own": 8500., "full": None}

    def own(t, free):
        if state["full"] is None:
            state["own"] += 90*(t > 60)
            state["full"] = t if free < 400 else None
        elif t > state["full"]+35:  # It takes that long until the memory is free.
            state["own"] = max(8500., state["own"]-700)
        return state["own"]
    rows, spare = with_x_plane(400, own, options=Options(quality="custom", graphics_budget_mb=8192))
    share, _, free, urgent = rows.T
    assert free.min() < 512 and state["full"] and free[-1] > 10000
    assert share.min() > 7900 and share[-1] == 8192 and not urgent.any() and not spare.spent


def test_it_does_not_wait_for_ever_nor_for_other_programs():
    stays = lambda t, free: 8500 if t < 60 else min(21900, 8500+400*(t-60))
    share, _, free, _ = with_x_plane(400, stays)[0].T
    assert share[60:180].min() > 7900 and share[-1] < 7000 and free[-1] > margins(32187).low*.9
    # Less than X-Plane alone can give back is wanted at once.
    share = with_x_plane(120, lambda t, free: 20500+min(1500, 100*max(0, t-30)))[0][:, 0]
    assert share[50] < 8192


def test_a_browser_can_interrupt_the_simulators_own_texture_cycle():
    used, held, other = 8192, 8000, 1000
    spare = Spare(lambda: Reading(24576, 24576-held-other-used, held+used))
    spare.share = spare.base = used
    options = Options(quality="custom", graphics_budget_mb=used)
    for now in range(100, 152):
        held = min(14600, 8000+150*(now-100))
        assert spare.graphics(now, options, 3072, used) == used
    assert spare.waiting
    other += 600
    assert spare.graphics(152., options, 3072, used) < used and not spare.waiting


@pytest.mark.parametrize("gb", [4, 6, 8, 12, 16, 24, 32])
def test_the_quick_rise_of_imagery_is_not_a_texture_cycle(gb):
    total = gb*1024
    low, roomy, step = margins(total)
    used = (total-roomy)//2
    own = total-roomy-used
    spare = Spare(lambda: Reading(total, max(0, total-own-used), own+used))
    spare.share = used
    options = Options(quality="custom", graphics_budget_mb=used)
    assert spare.graphics(100., options, 512, used) == used
    # r01-m-off1, 20.18 to 25.21 seconds, card_mb samples relative to 9,624 MiB.
    for i, rise in enumerate((256, 768, 1024, 1280, 1536), 1):
        own = total-roomy-used+rise
        grant = spare.graphics(100.+i, options, 512, used)
        if rise > low:
            assert grant < used and not spare.waiting


@pytest.mark.parametrize("gb", [8, 16, 24, 32, 64])
def test_shared_ram_brake_and_imagery_can_recover_together(gb):
    total = gb*1024
    size = apple_unified_vram(total << 20) >> 20
    engage, release = (v >> 20 for v in RamBrake.thresholds(total << 20))
    available = release+3000
    spare = Spare(lambda: shared((total, available), size))
    options = Options()
    # The cache, scenery and X-Plane are all already in available.
    grant = spare.graphics(100., options, 3072, 1000, held=2000)
    assert grant == min(3072, 1000+3000-margins(size).roomy)
    available = engage-1
    for i in range(60):
        now = 100.25+i*.25
        spare.update(now, False)  # Brake has vetoed new work.
        before = grant
        grant = spare.graphics(now, options, 3072, grant, held=2000)
        assert grant <= before
    assert spare.spent and not spare.can_give(115.)
    available = release+3000
    for now in range(116, 166):
        spare.update(now, now >= 155)
        grant = spare.graphics(now, options, 3072, grant, held=2000)
        if now < 155:
            assert grant == before
    assert not spare.spent and grant > before


def test_worker_does_not_cap_grants_at_three_quarters_of_the_disk_or_postpone_releases(monkeypatch):
    from autoortho.photogrammetry import session

    worker = NS(gate=NS(apply=lambda *a: True), denied=False, spare_disk=100 << 30, store=NS(),
                goal=0, graphics=0, view=NS(used_mb=0), options=None, stopping=False,
                demand=NS(no_room=set()))
    now = 100.
    monkeypatch.setattr(session.time, "monotonic", lambda: now)

    def grant(mb, urgent=False):
        session.Session.configure(worker, dict(seq=1, at=now, blocks={}, grant=0, stop=False,
                                               options=dict(enabled=True), graphics=mb, urgent=urgent))

    grant(16384)
    assert worker.goal == worker.graphics == 16384 and worker.store.limit == 10 << 30
    worker.view.used_mb = 16384
    grant(15872, True)
    end = worker.give_by
    now += .5
    grant(15360, True)
    assert worker.goal == 15360 and worker.give_by == end
    now = end+.1
    grant(14848, True)
    assert worker.graphics == worker.goal == 14848


@pytest.fixture
def displayed(tmp_path, monkeypatch):
    """Two displayed models, a real store and catalogs, no worker threads or sends."""
    from contextlib import closing
    from unittest.mock import Mock
    from autoortho.photogrammetry import session
    from autoortho.photogrammetry.coordination import Gate

    sock = Mock()
    sock.getsockname.return_value = ("127.0.0.1", 13000)
    monkeypatch.setattr(session, "channel", lambda: sock)
    with closing(session.Session(tmp_path, (), synthetic=True)) as s:
        now = 100.
        monkeypatch.setattr(time, "monotonic", lambda: now)
        s.gate = Gate(lambda: now)
        s.options = Options(enabled=True).effective()
        s.goal = s.graphics = 512
        s.view = NS(lat=19., lon=-99., flags=1, moving=True, used_mb=512, pending=0,
                    seq=1, snapshot=1, frame_ms=16.)
        s.generation = 7
        rows = tuple(protocol.Row(i, bytes([i])*16, lat, -99., 10., 16, 1 << 20, 1 << 20, 100)
                     for i, lat in enumerate((19., 19.06), 1))
        for row in rows:
            s.store.records[row.asset] = NS(row=row, valid=True, size=row.weight)
            s.demand.ready[row.key] = row
            s.demand.validated.add(row.key)
            s.demand.picks[row.key] = NS(keep=row.key, level=row.level)
        s.demand.view, s.demand.options = s.view, s.options
        s.state = s.placed = protocol.State(0, s.generation, 1, {r.key: r.asset for r in rows}, {}, {})
        s.store.reconcile(s.state)
        s.need_publish = True
        s._publish(now)
        assert s.mode == protocol.SHOW and s.offered == rows
        s.state.applied = s.seq
        s.store.reconcile(s.state)

        def control(at, mb, urgent=True):
            nonlocal now
            now = s.last_view = at
            s.configure(dict(seq=s.gate.seq+1, at=now, blocks={}, grant=0, stop=False,
                             options=dict(enabled=True), graphics=mb, urgent=urgent))
            s.guard = s._budget(now)
            s.gate.allow(not s.guard, s.guard)
            s._publish(now)
            s._display(now)
            catalog = (s.store.root/"catalog.bin").read_bytes()
            assert catalog == protocol.catalog(s.token, s.seq, s.generation, s.mode, s.offered)
            grant = protocol.GRANT.unpack(sock.sendto.call_args.args[0])
            assert grant[4] == s.seq
            return grant[6:]

        yield s, rows, control


@pytest.mark.parametrize("urgent, delay", [(True, 5.), (False, 20.)])
def test_zero_graphics_releases_far_first_then_clears_and_can_resume(displayed, urgent, delay):
    s, rows, control = displayed
    held = {r.asset for r in rows}
    assert control(101., 0, urgent) == (0, 0, 0)
    assert s.mode == protocol.SHOW and s.offered == rows
    end = 101.+delay
    assert control(end-.5, 0, urgent) == (0, 0, 0)
    assert s.mode == protocol.SHOW and s.offered == rows[:1]
    assert control(end, 0, urgent) == (0, 0, 0)
    assert s.mode == protocol.CLEAR and not s.offered
    assert held <= s.store.pins() and not s.cleared
    seq = s.seq
    control(end+300, 0, urgent)
    assert s.seq == seq
    s.state = s.placed = protocol.State(seq, s.generation, 2, {}, {}, {})
    s.store.reconcile(s.state)
    assert s.cleared and not s.store.pins()
    s.view.used_mb, s.view.snapshot = 0, 2
    assert control(end+301, 512)[2] > 0
    assert s.seq > seq and s.mode == protocol.SHOW and s.offered == rows


def test_a_confirmed_zero_replaces_show_even_if_no_view_arrived_during_the_grace(displayed):
    s, rows, control = displayed
    control(101., 0)
    assert control(107., 0) == (0, 0, 0)
    assert s.mode == protocol.CLEAR and not s.offered and not s.cleared
    assert s.store.pins() == {r.asset for r in rows}


def test_a_failed_clear_is_retried_without_releasing_the_files(displayed, monkeypatch):
    s, rows, control = displayed
    seq = s.seq
    control(101., 0)
    with monkeypatch.context() as patch:
        def busy(*args):
            raise OSError
        patch.setattr(protocol, "atomic", busy)
        control(107., 0)
        assert s.seq == seq and s.mode == protocol.SHOW
    control(108., 0)
    assert s.seq > seq and s.mode == protocol.CLEAR and not s.cleared
    assert s.store.pins() == {r.asset for r in rows}


def test_last_second_protects_the_aircraft_and_camera_but_not_waiting_successors(displayed):
    s, rows, control = displayed
    s.view.flags = 9
    s.view.aircraft_lat, s.view.aircraft_lon = rows[1].lat, rows[1].lon
    control(101., 0)
    control(105.5, 0)
    assert s.offered == rows
    control(107., 512)
    s.placed.waiting = frozenset([rows[0].key])
    control(108., 0)
    control(112.5, 0)
    assert s.offered == rows[1:]


def test_brief_zero_or_missing_information_keeps_the_scene(displayed):
    s, rows, control = displayed
    seq = s.seq
    control(101., 0)
    control(102., 512)
    control(110., 0)
    assert control(113., None) == (0, 0, 0)
    assert control(130., None) == (0, 0, 0)
    control(131., 0)
    s._publish(140.)  # No fresh instruction from the supervisor.
    assert s.seq == seq and s.offered == rows
    control(141., 0)
    assert s.mode == protocol.CLEAR


def test_short_zero_restores_the_reserve_for_exchanges_too(displayed):
    s, rows, control = displayed
    s.view.used_mb = sum(row.weight for row in rows) >> 20
    spare = Spare(lambda: Reading(8192, 3000, None))
    spare.share = s.graphics
    seq = s.seq
    control(101., spare.graphics(101., s.options, 0, s.view.used_mb, budget=4096, held=3900))
    control(102., spare.graphics(102., s.options, 512, s.view.used_mb, budget=4096, held=1000))
    assert s.seq == seq and s.offered == rows


def test_a_short_zero_does_not_shrink_a_large_scene_to_the_starting_share():
    spare = Spare(lambda: Reading(8192, 3000, None))
    spare.share = 2400
    options = Options(enabled=True).effective()
    assert spare.graphics(100., options, 0, 2400, budget=4096, held=3900) == 0
    assert spare.graphics(101., options, 512, 2400, budget=4096, held=1000) == 2400


def test_zero_allowance_can_recover_while_the_worker_is_waiting():
    spare = Spare(lambda: Reading(8192, 3000, None))
    options = Options(enabled=True).effective()
    spare.update(100., False)
    assert spare.graphics(100., options, 0, 512, budget=4096, held=3900) == 0
    assert not spare.can_give(100.)
    # No 'normal' admission report until the worker has an allowance again.
    assert spare.graphics(101., options, 512, 0, budget=4096, held=1000) == 512


def test_missing_card_after_pressure_clears_the_supervisor_warning():
    low = Reading(8192, 240, None)
    readings = iter((low, low, None, low))
    spare = Spare(lambda: next(readings))
    for now in (100., 103.):
        spare.graphics(now, Options(), 512, 512)
    assert spare.spent

    # It keeps what was left to it.
    assert spare.graphics(106., Options(), 512, 512) == 384
    assert not spare.spent and not spare.can_give(106.) and not spare.urgent
    # Once the card can be read again, one low sample is enough to give way.
    assert spare.graphics(109., Options(), 512, 512) < 512
    assert spare.urgent


def test_losing_the_counter_cannot_increase_a_reduced_grant():
    spare = Spare(lambda: Reading(8192, 100, None))
    before = spare.graphics(100., Options(), 1024, 384)
    assert before == 384
    spare.card = lambda: None
    for t in (101., 110., 130.):
        assert spare.graphics(t, Options(), 1024, 384) == before
        assert not spare.can_give(t)
    assert spare.graphics(131., Options(), 256, 384) == 256


def test_an_unknown_card_keeps_the_estimate():
    spare = Spare(lambda: None)
    for t in range(100, 140):
        spare.update(t, True)
        assert spare.graphics(t, Options(), 700, 690, base=3072) == 700
    assert not spare.can_give(139.) and not spare.urgent


@pytest.mark.parametrize("limit,reserve", [(False, False), (True, False), (False, True)])
def test_the_real_parts_fit_together(tmp_path, monkeypatch, limit, reserve):
    """Limits, 3D scenery and the imagery governor, each as in the program."""
    from unittest.mock import Mock
    from autoortho.autoortho import AOMount
    from autoortho.limits import Limits
    from autoortho.photogrammetry import supervisor
    limits = Limits(ram_gb=5, vram_gb=8, bandwidth_mbps=None, cpu_cores=6, custom=frozenset(["vram_gb"][:limit]))
    asked = []
    cfg = NS(paths=NS(xplane_path=str(tmp_path)), photogrammetry={"enabled": True},
             is_custom=lambda section, key: asked.append((section, key)) or reserve)
    mount = NS(cfg=cfg, _active_mountpoints=[], _download_broker=NS(mesh_credit=Mock(return_value=0)),
               _resource_limits=lambda: limits)
    monkeypatch.setattr(supervisor.install, "xplane_root", lambda _: tmp_path)
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *a, **kw: NS(pid=os.getpid()))
    monkeypatch.setattr(supervisor, "publish", lambda **record: None)
    monkeypatch.setattr(graphics_memory, "read", lambda now=None: Reading(12282, 6000, 3000))
    control = supervisor.Supervisor(mount)
    try:
        control.limits = mount._resource_limits()
        control.sock.close()
        control.sock = Mock()
        control.sock.getsockname.return_value = ("127.0.0.1", 13000)
        control._spawn()
        control.peer = "127.0.0.1", 15000
        control.observer = NS(blockers=lambda now, share=False: {k: set() for k in ("network", "cpu", "disk")})
        now = time.monotonic()
        control.capacity.measure(now, (), NS(_broker_process=None), NS(pid=os.getpid()), limits)
        control.capacity.last = control.last_measure = control.last_report = now
        control.spare.graphics = Mock(return_value=777)
        control._control(now, False)
        budget = control.spare.graphics.call_args.args[4]
        assert budget == (8192 if limit or reserve else 0)
        sent = unpack(control.sock.sendto.call_args.args[0], control.boot)
        assert sent["graphics"] == 777 and sent["urgent"] is False
        # Long frames take nothing away. In a flight they came from elsewhere, and half of the card was free.
        before = control.spare.graphics.call_args.args
        control.latest = {**control.latest, "frame_over_50": 900, "frame_over_100": 90}
        control._control(now+.5, False)
        assert control.spare.graphics.call_args.args[1:] == before[1:]
        # The option exists under this name.
        assert limit or asked[-1] == ("guards", "xplane_vram_reserve_gb")
        app = NS(_photo_supervisor=control)
        assert AOMount._graphics_card(app) == (12282 << 20, 6000 << 20, False, False)
        assert AOMount._graphics_card(NS())[2] is False
        # Stale mount counters still constrain admission, but cannot empty the view.
        control.spare = Spare(lambda: None)
        control.slots = {1: 0}
        for stamp, expected in ((now, 0 if limit or reserve else None), (now-13, None)):
            control.graphics_gauges[1] = stamp, 7900 << 20
            control._control(now+.6, False)
            packet = unpack(control.sock.sendto.call_args.args[0], control.boot)
            assert packet["graphics"] == expected
    finally:
        control.sock.close()


def test_the_packaged_worker_does_not_load_the_whole_program():
    """There the main module is called autoortho, and this folder is not a package."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import photogrammetry.adaptive, photogrammetry.demand; "
            "print(*sorted(m for m in sys.modules if m.split('.')[0] in ('autoortho', 'aoconfig', 'getortho')))")
    folder = Path(graphics_memory.__file__).parent
    done = subprocess.run([sys.executable, "-c", code, str(folder)], cwd=folder, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and not done.stdout.strip(), done.stdout+done.stderr
