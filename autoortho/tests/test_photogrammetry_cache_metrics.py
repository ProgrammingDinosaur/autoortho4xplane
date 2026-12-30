"""The speed comparison must not reward dropped frames or lower requested detail."""
from tools.photogrammetry import cache_validation as validation


def log(path, rows, headings=("90",)*5):
    path.mkdir()
    frames = "t,cam_lat,cam_lon,cam_alt,heading,pitch,roll,fov,zoom,width,height,style,rgba_sha256\n"
    for i, heading in enumerate(headings):
        frames += f"{i},19,-99,2500,{heading},-30,0,60,1,960,540,day,hash{i}\n"
    (path/"frames.csv").write_text(frames, encoding="utf-8")
    pixels = "frame,grid,pixels16,pixels18,pixels19,pixels20,pixels21,pixels22\n"
    for frame, a, b in rows:
        pixels += f"{frame},west,0,{a},0,0,0,0\n{frame},east,500,0,0,0,0,{b}\n"
    (path/"pixels.csv").write_text(pixels, encoding="utf-8")


def test_coverage_caps_each_model_counts_sharper_pixels_and_includes_empty_frames(tmp_path):
    log(tmp_path/"off", [(3, 60, 40), (4, 60, 40)])
    log(tmp_path/"repeat", [(0, 120, 0), (1, 60, 40), (3, 61, 35), (4, 60, 40)])
    runs = validation._visuals(tmp_path, ["off", "repeat"], "off", 18)
    repeat = runs["repeat"]
    assert repeat["target_pixels"] == 100 and repeat["target_grids"] == 2
    assert repeat["t50_s"] == 0. and repeat["t95_s"] == 1.
    assert repeat["samples"]["2"] == 0. and repeat["stable95_s"] == 3.
    assert repeat["final_fraction"] == 1. and repeat["equal_tail"] == 5


def test_moving_view_or_empty_last_frame_has_no_fixed_target(tmp_path):
    log(tmp_path/"early", [(3, 60, 40)])
    log(tmp_path/"moving", [(4, 60, 40)], ("90", "90", "60", "90", "90"))
    for baseline in ("early", "moving"):
        metrics = validation._visuals(tmp_path, ["early", "moving"], baseline, 18)
        assert all("stable95_s" not in result for result in metrics.values())


def test_unserved_grid_remains_in_denominator():
    served = {"a": dict(ready_s="1.2", place_s="1.4", visible_s="1.6")}
    metrics = validation._coverage(served, {"a", "b"})
    assert metrics["ready"]["t50_s"] == 1.2
    assert metrics["place"]["t95_s"] is None
    assert metrics["visible"]["counts"]["60"] == 1
    assert metrics["visible"]["target"] == 2


def test_analytic_surfaces_have_shared_edges_and_real_wet_samples():
    import pytest
    pytest.importorskip("PIL")
    pytest.importorskip("shapely")
    from autoortho.photogrammetry.geo import Cell
    from tools.photogrammetry.simulator.data import District

    centre = (19.42, -99.12)
    origin = Cell.at(*centre)
    west = Cell(origin.row, origin.col-1)
    north = Cell(origin.row+1, origin.col)
    for shape in ("ridge", "coast"):
        city = District(centre)
        city.generate_terrain(shape, 3)
        assert len(city.patches) == 49
        a, b, c = (city.patches[key] for key in (origin, west, north))
        assert a.heights[::15] == b.heights[14::15]
        assert a.heights[:15] == c.heights[-15:]
        assert all(((a.water >> (i*15)) & 1) == ((b.water >> (i*15+14)) & 1) for i in range(15))
        assert (a.water & 32767) == c.water >> 210
        if shape == "coast":
            assert any(0 < patch.water < (1 << 225)-1 for patch in city.patches.values())
        else:
            assert not any(p.water for p in city.patches.values())
            heights = [h for p in city.patches.values() for h in p.heights]
            assert max(heights)-min(heights) > 70
