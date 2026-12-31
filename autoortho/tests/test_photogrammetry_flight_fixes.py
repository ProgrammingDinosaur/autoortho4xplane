"""Registration, ownership and view regressions from a recorded city flight."""
from dataclasses import replace
from types import SimpleNamespace as NS

import numpy as np
import pytest
import shapely

from autoortho import hardware, limits
from autoortho.photogrammetry import building_pack as pack, building_dsf as dsf, building_regions as regions
from autoortho.photogrammetry import detail, placement_index as pi, planner, scenery, supervisor
from autoortho.photogrammetry.geo import Cell
from autoortho.photogrammetry.options import Options, MiB
from autoortho.tests.test_photogrammetry_exclusions import INI, ini, managed, xp  # noqa: F401
from autoortho.tests.test_photogrammetry_planner import V


def test_missing_owned_entry_is_recreated_only_before_startup(xp, monkeypatch):
    pack.arm(xp, True)
    registered = ini(xp).read_bytes()
    ini(xp).write_bytes(INI)
    with pytest.raises(pack.MissingLayer):
        pack.inspect(xp)
    with monkeypatch.context() as m:
        m.setattr(pack.install, "_running", lambda: True)
        with pytest.raises(pack.MissingLayer):
            pack.arm(xp, True, follow=True)
        assert ini(xp).read_bytes() == INI
    pack.arm(xp, True, follow=True)
    assert ini(xp).read_bytes() == registered
    assert not pack._owned(managed(xp))[1]
    altered = INI + b"\r\nSCENERY_PACK Custom Scenery/Third party/\r\n"
    ini(xp).write_bytes(altered)
    with pytest.raises(pack.SetupError, match="priority"):
        pack.arm(xp, True, follow=True)
    assert ini(xp).read_bytes() == altered


def test_auto_uses_gpu_but_keeps_custom_budget(monkeypatch):
    hw = hardware.HardwareInfo(16, 8, 32*1024*MiB, 16*1024*MiB)
    config = NS(guards=NS(xplane_vram_reserve_gb=6))
    s = NS(limits=limits.from_config(config, replace(hw, vram=None)), mount=NS(cfg=config))
    monkeypatch.setattr(hardware, "cached", lambda: hw)
    supervisor.Supervisor._graphics_limits(s)
    assert s.limits.vram_gb == 10
    s.limits = replace(s.limits, vram_gb=3)
    supervisor.Supervisor._graphics_limits(s)
    assert s.limits.vram_gb == 3


def test_narrow_view_promotes_a_distant_block_without_expanding_the_whole_ring():
    opts = Options(enabled=True, quality="custom", max_level=22)
    v = replace(V, lat=19.42758, lon=-99.088, agl=169., fov=4.44, width=2560,
                height=1440, heading=277.48, pitch=-.77, roll=0.)
    tower = Cell.at(19.4338, -99.1406)
    picks = planner.select(v, opts)
    assert picks[0].cell == tower and picks[0].level == 18 and picks[0].texture == 2048
    assert picks[0].distance > opts.near_m
    assert 1 <= sum(p.magnification > 1 for p in picks) <= 4
    plan = detail.split(v, picks, opts, {}, {tower.ident}, set(), set(), {}, 256*MiB)
    assert plan.sharp and tower.ident in plan.children
    assert not any(p.magnification > 1 for p in planner.select(replace(v, fov=80.), opts))
    assert all(p.level == 16 for p in planner.select(v, replace(opts, max_level=16)))
    assert tower not in {p.cell for p in planner.select(v, replace(opts, far_m=4000))}


def test_exact_both_sides_or_no_rule():
    c = Cell.at(19.435, -99.085)
    next_cell = Cell(c.row, c.col+1)
    corners = tuple(c.offset(c.size[0]/2+x, y)[::-1] for x, y in
                    ((-16, -12), (-16, 12), (16, 12), (16, -12)))
    row = dsf.Placement("fac", corners, block=True)
    owners = regions._block_cells(row)
    assert owners == {c, next_cell}
    left = {c.ident: (b"x"*16, [0])}
    both = {**left, next_cell.ident: (b"y"*16, [0])}
    assert not list(regions._backing([row], left))
    assert set(dict(regions._backing([row], both))[0]) == {c.ident, next_cell.ident}
    layer = pi.Layer((19, -100), "xworld", bytes(32))
    bounds = (-100., 19., -99., 20.)
    assert pi.decode(layer, bounds, pi.encode(layer, bounds, [row]), lambda: None) == [row]
    with pytest.raises(ValueError):
        pi.encode(replace(layer, role="native"), bounds, [row])


def test_facade_requires_roof_walls_and_airport_clearance():
    c = Cell.at(19.435, -99.085)
    xy = [(-20., -12.), (-20., 12.), (20., 12.), (20., -12.)]
    row = dsf.Placement("fac", tuple(c.offset(*p)[::-1] for p in xy), block=True)
    ground = scenery.Terrain((0.,)*225)
    vertices = np.array([(x, h, z) for h in (12., 0.) for x, z in xy])
    triangles = vertices[[[0,1,2],[2,3,0],[0,4,1],[1,5,2],[2,6,3],[3,7,0]]]
    def found(parts, mask=None):
        return regions._blocks(c, [parts], ground, [(1, row)], NS(mask=lambda _: mask), lambda: None)
    assert found(triangles) == [1]
    assert not found(triangles[:2])
    assert not found(triangles[2:])
    assert not found(triangles, shapely.box(18, 0, 50, 50))
