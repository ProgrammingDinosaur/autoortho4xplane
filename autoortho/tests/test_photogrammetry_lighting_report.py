"""Post-processing only. Never start a simulator or a timer."""
import pytest

from autoortho.photogrammetry.bc1 import byte_count
from tools.photogrammetry import lighting_report as report


def job(grid, elapsed, light=1, tier=512, day="a", size=120):
    return dict(grid=grid, atlas=tier, day_mesh=day, day=byte_count(tier), emitted=size,
                lookup_ms=0., helper_ms=light, bc1_ms=0., convert_ms=elapsed)


def test_quarter_placement_separates_dropped_unfinished_and_offscreen_loads():
    quarter = dict(id="1", grid="1014dd23989", level="19", asset="a",
                   loaded_s="15.7", place_s="", visible_s="", end="", end_s="")
    rows = [dict(quarter, grid="4dd23989"), dict(quarter, grid="", loaded_s=""),
            dict(quarter, end="drop", end_s="16.7"), dict(quarter, id="2"),
            dict(quarter, id="3", place_s="16.3", end_s="17.5", end="drop"),
            dict(quarter, id="4", asset="b", place_s="15.7", visible_s="16")]
    loads = list(report.placements(rows))
    assert [r["outcome"] for r in loads] == ["dropped_before_placement", "unfinished",
                                            "placed", "placed"]
    assert [r["id"] for r in loads] == ["1", "2", "3", "4"]
    assert not loads[2]["visible_s"] and loads[3]["visible_s"] == "16"
    for bad in (dict(place_s="15"), dict(end="drop"), dict(end="drop", end_s="15")):
        with pytest.raises(ValueError, match="lifetime"):
            list(report.placements([dict(quarter, **bad)]))


def test_similar_models_and_extra_attempts_cannot_change_the_pair_count():
    a = [job(1, 1), job(1, 10), job(2, 100)]
    b = [job(1, 2), job(1, 200, tier=1024), job(2, 1, day="b")]
    result = report.breakdown(report._pairs(a, b, 512))
    assert result["shared"] == result["distinct"] == 1
    assert result["full_ms"] == 1 and result["material_ms"] == 0
    assert result["changed_texture_sizes"] == 0
    assert result["base_lit_bytes"] == result["trial_lit_bytes"] == 120


def test_pair_cost_is_computed_before_aggregation():
    a = [job(1, 10, 1), job(2, 20, 1), job(3, 200, 2)]
    b = [job(1, 11, 2), job(2, 50, 1), job(3, 201, 3, size=0)]
    result = report.breakdown(report._pairs(a, b, 512))
    assert result["full_ms"] == 1  # medians of the two populations differ by 30
    assert result["material_ms"] == 1
    assert result["outside_material_ms"] == 0 and result["changed_texture_sizes"] == 1
    assert "base_thread_cpu_ms" not in result
    a[0]["thread_cpu_ms"] = 0
    with pytest.raises(ValueError, match="Incomplete"):
        report.breakdown(report._pairs(a, b, 512))
    for x, y in zip(a, b):
        x["thread_cpu_ms"], y["thread_cpu_ms"] = 10., 12.
    measured = report.breakdown(report._pairs(a, b, 512))
    assert measured["base_thread_cpu_ms"] == 30 and measured["trial_thread_cpu_ms"] == 36


@pytest.mark.parametrize("value", ["nan", "inf", -1])
def test_invalid_subtimer_is_not_an_inexpensive_bake(value):
    with pytest.raises(ValueError):
        report.breakdown([(job(1, 12), job(1, 9, value))])


def test_different_day_length_is_an_integrity_failure():
    with pytest.raises(ValueError):
        report.breakdown([(job(1, 1), dict(job(1, 2), day=2999))])


def test_four_way_effects_use_the_identical_population():
    groups = {k: [job(1, v), job(2, v + 2)] for k, v in zip("ABCD", (20, 23, 31, 29))}
    groups["A"].append(job(3, 500))
    result = report.factorial(groups, 512)
    assert result["shared"] == result["distinct"] == 2
    assert result["effects"]["convert_ms"] == {
        "B-A": 3, "D-C": -2, "C-A": 11, "D-B": 6, "D-B-C+A": -5}
    assert report.factorial(groups, 1024)["effects"]["convert_ms"] is None


def pixel(frame, level, count):
    return dict(frame=frame, pixels=count, **{
        f"pixels{n}": count if level == n else 0 for n in range(16, 23)})


def test_proportions_can_fall_when_a_second_building_arrives():
    data = [pixel(2, 18, 30), pixel(4, 18, 30), pixel(4, 16, 70), pixel(9, 22, 20)]
    result = report.detail_counts(data, 1, 10)
    assert result["checkpoints"]["2"] == {"model": 30, "l18": 30, "l19": 0}
    assert result["checkpoints"]["4"] == {"model": 100, "l18": 30, "l19": 0}
    assert result["first_l19_s"] == 9 and result["last_l19_pct"] == 100
    assert report.detail_counts([], 1, 10)["last_l19_pct"] is None


def test_discard_inconsistent_pixel_counts():
    with pytest.raises(ValueError):
        report.detail_counts([dict(pixel(2, 16, 7), pixels=8)], 1, 10)


def test_arrival_requires_actual_display_on_the_threshold_frame():
    sample = dict(grid="1", ready_s="3.32", request_s="6", visible_s="6.0333333")
    continuous = [sample, dict(sample, visible_s=""), dict(sample, visible_s="6.0666667")]
    assert report.arrivals(continuous, None, 30) == []
    assert report.arrivals(continuous, 6.033333, 30) == [
        dict(grid="1", ready=3.32, request=6., visible=6.0333333)]
