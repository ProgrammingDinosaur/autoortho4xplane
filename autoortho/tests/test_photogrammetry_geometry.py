"""Independent golden geometry, strip, texture and airport fixtures."""
import io
import math
import struct

import numpy as np
import pytest

pytest.importorskip("PIL", minversion="13")
shapely = pytest.importorskip("shapely", minversion="2")
from PIL import Image

from autoortho.photogrammetry import airports, geo, rocktree, scenery
from autoortho.photogrammetry.fixtures import boxes
from autoortho.photogrammetry.rocktree import Piece, Unavailable
from autoortho.photogrammetry.scenery import Terrain


CELL = geo.Cell.at(40.7484, -73.9857)
FLAT = Terrain((15.,) * 225)


def sphere(lat, lon, altitude):
    phi, theta = math.radians(lat), math.radians(lon)
    r = geo.RADIUS + altitude
    return np.array([math.cos(phi)*math.cos(theta), math.cos(phi)*math.sin(theta),
                     math.sin(phi)]) * r


def test_world_grid_and_tangent_axes():
    assert CELL.key == "5cfa4b63"
    assert CELL.path() == "2102321123322031"
    east, north = geo.axes(CELL.lat)
    assert 84_000 < east < 85_000 and 111_000 < north < 111_200
    p = [sphere(*CELL.offset(x, z), 24) for x, z in ((0, 0), (100, 0), (0, 100))]
    actual = geo.tangent(p, CELL)
    np.testing.assert_allclose(actual, [[0, 24, 0], [100, 24, 0], [0, 24, 100]], atol=.003)
    with pytest.raises(ValueError):
        geo.tangent([sphere(70, 30, 1500)], CELL)
    with pytest.raises(ValueError):
        geo.tangent([sphere(CELL.lat, CELL.lon, 15000)], CELL)


@pytest.mark.parametrize("lat", [-89.9, -78.75, -45, -1, 0, 44.999, 61, 77, 89.98])
def test_date_line_and_sector_edges(lat):
    left = geo.Cell.at(lat, 179.99999)
    right = geo.Cell.at(lat, -180)
    assert right == geo.Cell.at(lat, 180)
    assert left.path() != right.path()
    assert len(left.path()) == len(right.path()) == 16
    p = [sphere(left.lat, -180, 22)]
    a, b = geo.tangent(p, left)[0], geo.tangent(p, right)[0]
    assert a[0] == pytest.approx(-b[0], abs=.001)
    np.testing.assert_allclose(a[1:], b[1:], atol=.001)
    # Polar sectors span many degrees. Tangent X is the projected chord,
    # whereas size is the length of the arc along a parallel.
    half = math.radians(geo.cell_width(left.row)) / 2
    assert a[0]*2 == pytest.approx(left.size[0]*math.sin(half)/half, abs=.01)


def var(n):
    return bytes([n]) if n < 128 else bytes([128 | (n & 127)]) + var(n >> 7)


def field(number, blob):
    return var(number*8+2) + var(len(blob)) + blob


def test_independent_node_decode_and_replacement_masks():
    matrix = np.eye(4)
    matrix[:3, 3] = sphere(CELL.lat, CELL.lon, 20)
    world = field(1, matrix.T.astype("<f8").tobytes())
    # Four vertices, one strip, two triangles. All three axes are delta coded.
    vertices = bytes([0, 1, 255, 1, 0, 0, 1, 0, 0, 0, 0, 0])
    uv = struct.pack("<HH", 255, 255) + bytes([0, 255, 1, 255, 0, 0, 255, 0]) + bytes(8)
    strip = bytes([4, 0, 0, 0, 0])
    jpg = boxes(CELL, 16)[0].jpeg
    mesh = (field(1, vertices) + field(3, strip) + field(6, field(1, jpg)) +
            field(7, uv) + field(8, b"\x01\x04"))
    packet = world + field(2, mesh)
    p, = rocktree.decode(packet, 0, CELL)
    assert p.jpeg == jpg
    np.testing.assert_array_equal(p.faces, [[0, 1, 2], [2, 1, 3]])
    np.testing.assert_allclose(p.uv, [[.5/256, .5/256], [255.5/256, .5/256],
                                     [.5/256, 255.5/256], [255.5/256, 255.5/256]])
    assert list(rocktree.decode(packet, 1, CELL)) == []
    for bad in (packet[:-1], field(1, bytes(55)), world + field(2, field(1, b"x"))):
        with pytest.raises(ValueError):
            list(rocktree.decode(bad, 0, CELL))


def test_strip_backreferences_and_limits():
    data = var(132) + bytes(131) + var(130)
    assert rocktree._strip(data, 131).tolist() == list(range(131)) + [1]
    for bad in (b"\x03\x00\x00\x80", b"\x03\x01\x02\x03", var(500001), bytes(15)):
        with pytest.raises(ValueError):
            rocktree._strip(bad, 4)
    for bad in (b"\x02\x03", b"\x01\x05", b"\x01\x02", b""):
        with pytest.raises(ValueError):
            rocktree._triangles(np.arange(3), bad, 1)


@pytest.mark.parametrize("level,size,count", [(16, 512, 90), (18, 1024, 250)])
def test_obj_winding_uv_normals_and_complete_bc1_chain(level, size, count):
    pieces = boxes(CELL, level)
    result = scenery.convert(CELL, pieces, FLAT, size, synthetic=True)
    assert result.triangles == count and result.altitude == 15
    lines = result.obj.decode("ascii").splitlines()
    assert lines[:5] == ["I", "800", "OBJ", "", "TEXTURE texture.dds"]
    assert lines[-1] == "TRIS 0 %d" % (count*3)
    points = np.array([[float(s) for s in row.split()[1:]] for row in lines if row.startswith("VT ")])
    faces = np.array([int(s) for row in lines if row.startswith("IDX")
                      for s in row.split()[1:]]).reshape(-1, 3)
    assert lines[5] == f"POINT_COUNTS {len(points)} 0 0 {faces.size}"
    assert np.all((points[:, 6:] > 0.) & (points[:, 6:] < 1.))
    assert points[0, 7] < points[2, 7]
    np.testing.assert_allclose(np.linalg.norm(points[:, 3:6], axis=1), 1., atol=.001)
    a, b, c = points[faces, :3].transpose(1, 0, 2)
    assert np.all(np.sum(np.cross(b - a, c - a) * points[faces[:, 0], 3:6], axis=1) < 0)
    data = result.dds
    assert data[:4] == b"DDS " and data[84:88] == b"DXT1"
    assert struct.unpack_from("<II", data, 12) == (size, size)
    assert struct.unpack_from("<I", data, 28) == (size.bit_length(),)
    assert len(data) == 128 + sum(8*max(1, (1 << i)//4)**2 for i in range(size.bit_length()))
    with Image.open(io.BytesIO(data)) as img:
        assert img.size == (size, size)
        assert img.getpixel((0, 0)) == img.getpixel((8, 8))


@pytest.mark.parametrize("case", ["bad_index", "negative", "nan", "uv", "outside"])
def test_bad_geometry_fails_before_writing(case):
    p, = boxes(CELL, 16)
    if case == "bad_index":
        p.faces[0, 0] = len(p.xyz)
    elif case == "negative":
        p.faces[1, 1] = -1
    elif case == "nan":
        p.xyz[0, 1] = np.nan
    elif case == "uv":
        p.uv[0, 1] = np.inf
    else:
        p.xyz[0, 0] = 3000
    with pytest.raises(ValueError):
        scenery.convert(CELL, [p], FLAT, 512, synthetic=True)


def triangle(xyz):
    return Piece(np.array(xyz, np.float32), np.zeros((3, 2), np.float32),
                 np.array([[0, 1, 2]], np.int32), b"")


def test_narrow_channel_with_dry_vertices_and_bridge():
    wet = Terrain(FLAT.heights, water=1 << 112)
    vertices = [[-160, 2, -140], [160, 2, -140], [0, 2, 180]]
    p = triangle(vertices)
    assert not np.any(wet.sample(p.xyz[:, (0, 2)], CELL)[1])
    with pytest.raises(Unavailable, match="No geometry"):
        scenery.fit(CELL, [p], wet, synthetic=True)
    p.xyz[:, 1] += 3
    fitted, _, _, removed, _ = scenery.fit(CELL, [p], wet, synthetic=True)
    assert len(fitted) == 1 and removed == 0


@pytest.mark.parametrize("level", [16, 18])
def test_airport_crossing_and_whole_sector_removal(level):
    p = triangle([[-150, 40, -2], [150, 40, -2], [0, 40, 80]])
    protected = shapely.box(-125, -5, -115, 5)
    assert not shapely.intersects_xy(protected, *p.xyz.mean(axis=0)[[0, 2]])
    with pytest.raises(Unavailable, match="No geometry"):
        scenery.fit(CELL, [p], FLAT, protected, synthetic=True)
    original = boxes(CELL, level)
    safe, _, _, removed, _ = scenery.fit(CELL, original, FLAT, shapely.box(-10, -10, 10, 10), True)
    assert 0 < removed < len(original[0].faces)
    for piece in safe:
        triangles = shapely.polygons(piece.xyz[piece.faces][..., (0, 2)])
        assert not shapely.intersects(shapely.box(-10, -10, 10, 10), triangles).any()


def test_vertical_fit_does_not_pull_roofs_or_shift_seams():
    ground = []
    for x in np.linspace(-.5, .5, 17):
        for z in np.linspace(-.5, .5, 17):
            x0, z0 = (x, z) * np.array(CELL.size)
            ground.append(triangle([[x0, 17, z0], [x0, 17, z0+1], [x0+1, 17, z0]]))
    roof = triangle([[0, 80, 0], [0, 80, 1], [1, 80, 0]])
    with pytest.raises(Unavailable, match="ground"):
        scenery.fit(CELL, [roof], FLAT)
    parts = ground + [roof]
    v = np.concatenate([p.xyz for p in parts])
    dy, corrected, raw = scenery._offset(CELL, parts, v, v[:, 1]-15, np.zeros(len(v), bool))
    assert raw == 2 and corrected <= 2
    assert dy[0] == pytest.approx(0., abs=.001)
    assert dy[-1] == pytest.approx(-2)
    assert np.max(np.abs(dy)) <= 3


def polygon_row(tag, x, z, handle=None):
    a, b = CELL.offset(x, z)
    extra = ""
    if handle:
        h, k = CELL.offset(*handle)
        extra = f" {h} {k}"
    return f"{tag} {a} {b}{extra}\n"


def boundary():
    nodes = [(111, -220, -220), (112, 220, -220, (230, -120)),
             (111, 220, 220), (113, -220, 220), (111, -80, -80),
             (111, -80, 80), (111, 80, 80), (113, 80, -80)]
    return "1 0 0 0 TEST Airport\n130 Boundary\n" + "".join(polygon_row(*p) for p in nodes)


def test_airport_curves_holes_and_malformed_boundary():
    poly, = airports.parse(boundary().encode(), CELL.lat, CELL.lon)
    assert poly.is_valid and not shapely.contains_xy(poly, 0, 0)
    assert shapely.contains_xy(poly, 0, -150)
    with pytest.raises(ValueError, match="Open"):
        airports.parse(boundary().replace("113 ", "111 ").encode(), CELL.lat, CELL.lon)


def test_runway_overruns_and_nonfinite_input():
    a, b = CELL.offset(-150, 0)
    c, d = CELL.offset(150, 0)
    row = (f"100 45 1 0 0.25 1 2 1 09 {a} {b} 50 200 3 1 1 0 "
           f"27 {c} {d} 0 150 3 1 1 0\n").encode()
    strip = airports.parse(row, CELL.lat, CELL.lon)[0]
    assert shapely.contains_xy(strip, -400, 0) and shapely.contains_xy(strip, 340, 0)
    assert not shapely.contains_xy(strip, 520, 0)
    with pytest.raises(ValueError):
        airports.parse(row.replace(b"45 ", b"NaN "), CELL.lat, CELL.lon)


def test_airport_index_priority_integrity_and_freshness(tmp_path):
    custom = tmp_path / "Custom Scenery"
    paths = []
    for name in ("Active", "Skipped", "z_ao_us", "Mounted/Folder", "Global"):
        path = (custom / name if name != "Global" else tmp_path / "Global Scenery/Global Airports")
        path = path / "Earth nav data/apt.dat"
        path.parent.mkdir(parents=True)
        text = boundary() if name == "Active" else "1 0 0 0 TEST Distant\n102 H1 40 -77 0 12 12\n"
        path.write_bytes(("I\n1200 Airport\n" + text + "99\n").encode())
        paths.append(path)
    (custom / "scenery_packs.ini").write_text(
        "SCENERY_PACK Custom Scenery/Active/\nSCENERY_PACK_DISABLED Custom Scenery/Skipped/\n"
        "SCENERY_PACK Custom Scenery/z_ao_us/\nSCENERY_PACK Custom Scenery/Mounted/Folder/\n"
        "SCENERY_PACK *GLOBAL_AIRPORTS*\n", encoding="utf-8")
    found = airports.active_paths(tmp_path, [custom / "Mounted"])
    assert found == [paths[0], paths[-1]]
    folder = tmp_path / "index"
    db = airports.Airports(found, folder)
    assert db.count == 1
    assert db.mask(CELL) is not None
    saved = {p: p.read_bytes() for p in folder.glob("*.idx")}
    assert len(saved) == 2
    for path, raw in saved.items():
        path.write_bytes(raw[:-1] + b"\x7f")
    db = airports.Airports(found, folder)
    assert all(path.read_bytes() == raw for path, raw in saved.items())
    paths[0].write_bytes(b"Invalid")
    with pytest.raises(Unavailable, match="changed"):
        db.mask(CELL)
