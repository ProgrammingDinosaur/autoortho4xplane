"""Parity checks for the private native lighting helper, with no external data."""
import numpy as np
import pytest

from autoortho.photogrammetry import geo, night
from autoortho.tests.test_photogrammetry_night_usage import (
    CELL, FACES, UV, WALL, helper, hint, model, pixels,  # noqa: F401
)


def test_sparse_uvs_match_rescan_with_gaps_shared_edges_and_a_roof():
    # In this child the neighbourhood grid fits the two small charts, but
    # not the middle one. The roof overlaps part of the first chart.
    cell = geo.Cell(8*CELL.row, 8*CELL.col, 19)
    walls = [WALL+[0, 0, z] for z in (-24, 0, 24)]
    roof = WALL[:, [0, 2, 1]].copy()
    roof[:, 1] = 26
    points = np.vstack([*walls, roof, WALL*[1, .0625, 1]])
    uv = np.vstack([UV*6+2, UV*96+16, UV*6+118, UV*3+2, UV*0])/128
    faces = np.vstack([FACES, FACES+12, FACES+4, FACES+8])
    rows = [hint(z=z+8, ident=i+1) for i, z in enumerate((-24, 0, 24))]

    def render(indices):
        stats = {}
        result = night.render(*model(points, uv, indices, cell=cell), uses=rows, stats=stats)
        assert result and stats["matched_ids"] == (1, 2, 3)
        assert stats["matched_walls"] == 3
        return result

    # Additional low support has no UV area, colour vote or effect on an
    # already accepted wall. Its face headers exhaust the same small grid.
    padding = np.tile(FACES+16, (48, 1))
    expected = render(np.vstack([faces, padding]))
    assert render(faces) == render(faces[::-1]) == expected
    assert render(np.vstack([faces[:2], padding[:2], faces[2:]])) == expected


def test_low_support_counts_even_without_two_bright_texels():
    # The second triangle reaches 1.625 m, below the colour survey cutoff.
    # It supplies the second vote for the wall, with no UV samples itself.
    points = np.vstack([WALL, WALL*[1, .0625, 1]])
    uv = np.vstack([(UV+32)/128, UV*0])
    faces = np.vstack([FACES[0], FACES[1]+4])
    stats = {}
    assert night.render(*model(points, uv, faces), uses=[hint()], stats=stats) is None
    assert stats["matched_ids"] == (253,) and stats["matched_walls"] == 1


def test_wall_only_pass_charges_the_whole_uv_budget():
    with pytest.raises(ValueError, match="excessive"):
        night.render(*model(faces=np.tile(FACES, (34, 1))), uses=[hint()])


@pytest.mark.parametrize("uses", [(), (hint(height=40),)])
def test_pale_wall_keeps_its_lower_wash_below_a_40m_top(uses):
    points = WALL.copy()
    points[2:, 1] = 40
    result = night.render(*model(points, colour=(209, 192, 181)), brightness=.73, uses=uses)
    # The central strip at 12–20 m is above the ground glow. The stone
    # still contributes there even between windows, fading by h=34 m.
    assert result and result[0] == 128
    assert pixels(result)[64:88, 56:72, 0].min() > 0
