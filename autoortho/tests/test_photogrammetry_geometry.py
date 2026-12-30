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


def test_vertex_compaction_preserves_source_order_across_clipped_faces():
    # First use need not be in vertex order. Gaps include both ends and
    # several whole runs where neighbouring triangles have been removed.
    faces = np.array([[9000, 12, 99], [99, 12, 10], [12, 10, 11]], dtype="i4")
    for selected in (faces, faces[::-1], faces[:1], faces[:0]):
        used, remap = scenery._compact(selected, 10000)
        indices, expected = np.unique(selected.ravel(), return_inverse=True)
        np.testing.assert_array_equal(used, indices)
        np.testing.assert_array_equal(remap, expected.reshape(-1, 3))


def test_quarter_checks_only_the_surviving_octant_of_its_parent():
    cell = geo.Cell.of(geo.below(geo.below(CELL.ident)[0])[0])
    # The decoder masks triangles and leaves the full parent vertex buffer.
    xyz = np.array([[0., 15., 0.], [1.5*cell.size[0], 25., 0.],
                    [10., 15., 0.], [0., 25., 0.]], "f4")
    uv = np.arange(8, dtype="f4").reshape(4, 2)/8
    piece = Piece(xyz, uv, np.array([[0, 2, 3]], "i4"), b"", level=17)
    land = Terrain(FLAT.heights, place=cell.place)
    (kept,), *_ = scenery.fit(cell, [piece], land, synthetic=True)
    np.testing.assert_array_equal(kept.xyz[kept.faces], xyz[piece.faces])
    np.testing.assert_array_equal(kept.uv[kept.faces], uv[piece.faces])
    assert len(piece.xyz) == 4 and piece.faces.tolist() == [[0, 2, 3]]
    piece.faces[0, 2] = 1
    with pytest.raises(ValueError, match="Inconsistent sector transform"):
        scenery.fit(cell, [piece], land, synthetic=True)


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


def _node_world():
    matrix = np.eye(4)
    matrix[:3, 3] = sphere(CELL.lat, CELL.lon, 20)
    return field(1, matrix.T.astype("<f8").tobytes())


def _node_packet():
    # Four vertices, one strip, two triangles. All three axes are delta coded.
    vertices = bytes([0, 1, 255, 1, 0, 0, 1, 0, 0, 0, 0, 0])
    uv = struct.pack("<HH", 255, 255) + bytes([0, 255, 1, 255, 0, 0, 255, 0]) + bytes(8)
    strip = bytes([4, 0, 0, 0, 0])
    jpg = boxes(CELL, 16)[0].jpeg
    mesh = (field(1, vertices) + field(3, strip) + field(6, field(1, jpg)) +
            field(7, uv) + field(8, b"\x01\x04"))
    return _node_world() + field(2, mesh), jpg


def test_independent_node_decode_and_replacement_masks():
    packet, jpg = _node_packet()
    p, = rocktree.decode(packet, 0, CELL)
    assert p.jpeg == jpg
    np.testing.assert_array_equal(p.faces, [[0, 1, 2], [2, 1, 3]])
    np.testing.assert_allclose(p.uv, [[.5/256, .5/256], [255.5/256, .5/256],
                                     [.5/256, 255.5/256], [255.5/256, 255.5/256]])
    assert list(rocktree.decode(packet, 1, CELL)) == []
    for bad in (packet[:-1], field(1, bytes(55)), _node_world() + field(2, field(1, b"x"))):
        with pytest.raises(ValueError):
            list(rocktree.decode(bad, 0, CELL))


@pytest.mark.parametrize("children", [1, 4, 8])
def test_parent_packet_reuse_preserves_detail_replacement(monkeypatch, children):
    data, _ = _node_packet()
    path = CELL.path()
    calls = []

    def fetch(resource):
        calls.append(resource.split("/")[0])
        return b"\x0a\x02\x28\x01" if resource == "PlanetoidMetadata" else data

    def tree(raw, prefix):
        nodes = {path[:i]: rocktree.Node(path[:i], 1, 1, 0, 8 if i < 16 else 0)
                 for i in range(1, 17)}
        for i in range(children):
            child = path+str(i)
            nodes[child] = rocktree.Node(child, 1, 1, 0, 0)
            nodes[child+"0"] = rocktree.Node(child+"0", 1, 1, 0, 4)
        return nodes

    monkeypatch.setattr(rocktree, "parse_bulk", tree)
    # Detail-only descendants must not evict the parent during the walk.
    monkeypatch.setattr(rocktree, "MAX_PACKETS", 1)

    def run(budget):
        monkeypatch.setattr(rocktree, "PACKET_BUDGET", budget)
        calls.clear()
        source = rocktree.Source(fetch)
        results = []
        for level in (16, 16, 18, 18):
            parts = source.pieces(CELL, level)
            results.append([(p.xyz.tobytes(), p.uv.tobytes(), p.faces.tobytes(), p.jpeg)
                            for p in parts])
        return source, results, calls.count("NodeData")

    original, expected, baseline = run(0)
    improved, actual, after = run(8 << 20)
    assert expected == actual and len(actual[2]) == children
    assert after == 1 + 2 * children
    assert baseline - after == improved.packet_hits == int(children < 8)
    assert improved.packet_reused_bytes == improved.packet_hits * len(data)
    assert improved.packet_bytes == len(data)
    assert original.packet_bytes == 0 and improved.decoded_hits == original.decoded_hits
    assert improved.bulk_hits and calls.count("PlanetoidMetadata") == 1


def test_packet_limits_lru_and_epoch(monkeypatch):
    data, _ = _node_packet()
    now, version, calls = [0.], [1], []
    path = CELL.path()

    def get(key):
        if key == "PlanetoidMetadata":
            return b"\x0a\x02\x28"+bytes(version)
        calls.append(key)
        return data

    s = rocktree.Source(get, lambda: now[0])
    s.current_epoch()
    nodes = [rocktree.Node(path, epoch, 1, imagery, 16)
             for epoch, imagery in ((1, 1), (1, 2), (2, 1))]
    a, b, c = nodes
    monkeypatch.setattr(rocktree, "MAX_PACKETS", 2)
    for node, mask in ((a, 0), (b, 0), (a, 2), (c, 0)):
        s._decode(node, mask, CELL, lambda: None)
    assert list(s.packets) == [a.resource(), c.resource()]
    assert len(set(calls)) == len(calls) == 3
    assert s.packet_bytes == 2*len(data) and s.packet_hits == 1
    now[0] = 901.
    s.current_epoch()
    s._decode(a, 4, CELL, lambda: None)
    assert s.packet_hits == 2
    version[0] += 1
    now[0] += 901.
    s.current_epoch()
    assert not s.packets and not s.nodes and not s.packet_bytes
    monkeypatch.setattr(rocktree, "PACKET_BUDGET", len(data))
    for node in nodes:
        s._decode(node, 0, CELL, lambda: None)
    assert list(s.packets) == [c.resource()] and s.packet_bytes == len(data)
    assert len(calls) == 6
    s.clear_geometry()
    assert not s.nodes and not s.packets and s.packet_bytes == s.decoded == 0
    monkeypatch.setattr(rocktree, "PACKET_BUDGET", len(data)-1)
    s._decode(a, 0, CELL, lambda: None)
    assert not s.packets and not s.packet_bytes
    monkeypatch.setattr(rocktree, "PACKET_BUDGET", len(data)*2)
    monkeypatch.setattr(rocktree, "GEOMETRY_BUDGET", s.decoded + len(data))
    s._decode(b, 0, CELL, lambda: None)
    assert len(s.nodes) == 1
    assert s.decoded + s.packet_bytes == rocktree.GEOMETRY_BUDGET


def test_cancelled_and_invalid_parent_packets(monkeypatch):
    packet, _ = _node_packet()
    node = rocktree.Node(CELL.path(), 1, 1, 0, 0)
    source = rocktree.Source(lambda _: packet)

    def cancel():
        raise rocktree.Deferred("pressure")

    with pytest.raises(rocktree.Deferred):
        source._decode(node, 0, CELL, cancel)
    assert not source.packets and not source.quarantine
    source._decode(node, 0, CELL, lambda: None)
    with pytest.raises(rocktree.Deferred):
        source._decode(node, 2, CELL, cancel)
    assert source.packet_bytes == len(packet) and not source.packet_hits

    def invalid(*args):
        raise ValueError("invalid replacement data")

    monkeypatch.setattr(rocktree, "decode", invalid)
    for _ in range(2):
        with pytest.raises(ValueError, match="Invalid Google scenery"):
            source._decode(node, 2, CELL, lambda: None)
        assert not source.packets and not source.packet_bytes
    with pytest.raises(Unavailable):
        source._decode(node, 2, CELL, lambda: None)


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
    heights = [float(line.split()[2]) for line in result.obj.splitlines() if line.startswith(b"VT ")]
    assert result.low <= min(heights) <= result.low+.2 and result.high-.2 <= max(heights) <= result.high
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


@pytest.mark.parametrize("corner", [0, 1], ids=["both-roof-faces", "one-roof-face"])
def test_airport_splits_roof_across_materials_without_losing_neighbour(corner):
    # Hard normals and separate materials duplicate the roof positions.
    # The neighbour shares a foundation corner, but no elevated vertices.
    p, = boxes(CELL, 18)
    xyz = p.xyz[:20].copy()
    xyz[:, 0] -= xyz[:, 0].min()
    xyz[:, 2] -= xyz[:, 2].min()
    width = xyz[:, 0].max()
    roof = Piece(xyz[:4], p.uv[:4], p.faces[:2], p.jpeg)
    walls = Piece(xyz[4:], p.uv[4:20], p.faces[2:10]-4, p.jpeg)
    other = Piece(xyz + np.array([width, 0, 0], np.float32), p.uv[:20], p.faces[:10], p.jpeg)
    other.xyz[other.xyz[:, 1] > 0, 1] += 5
    pieces = [roof, walls, other]
    z = xyz[corner, 2]
    mask = shapely.box(-1, z-1, 1, z+1)
    fitted, _, _, removed, _ = scenery.fit(CELL, pieces, FLAT, mask, synthetic=True)
    assert removed == 10
    intact, = fitted
    np.testing.assert_array_equal(intact.xyz, other.xyz)
    np.testing.assert_array_equal(intact.faces, other.faces)
    np.testing.assert_array_equal(intact.uv, other.uv)
    with pytest.raises(Unavailable, match="No geometry"):
        scenery.fit(CELL, [roof, walls], FLAT, mask, synthetic=True)
    asset = scenery.convert(CELL, pieces, FLAT, 512, mask, synthetic=True)
    assert asset.triangles == 10 and asset.removed == 10


@pytest.mark.parametrize("edge", [False, True], ids=["beyond-fringe", "adjacent-cell"])
def test_airport_does_not_strip_extended_structures(edge):
    # The cut touches the first triangle. Its connected neighbour either
    # runs inland for a long distance or reaches the next streamed cell.
    x = CELL.size[0] / 2 - 20 if edge else 0.
    end = x + (20 if edge else 125)
    p = triangle([[x, 12, 0], [x+4, 12, 8], [x+8, 12, 0]])
    q = triangle([[x+8, 12, 0], [x+4, 12, 8], [end, 12, 4]])
    mask = shapely.box(x-1, -1, x+1, 1)
    fitted, _, _, removed, _ = scenery.fit(CELL, [p, q], FLAT, mask, synthetic=True)
    assert removed == 1
    intact, = fitted
    np.testing.assert_allclose(intact.xyz, q.xyz)


def test_airport_cut_is_local_and_does_not_bridge_through_water():
    wet = Terrain(FLAT.heights, water=1 << 112)
    a = triangle([[-80, 8, 0], [-75, 8, 10], [-75, 8, 0]])
    bridge = triangle([[-75, 8, 0], [-75, 8, 10], [-60, 8, 0]])
    crossing = triangle([[-60, 8, 0], [-30, 0, 5], [0, 8, 0]])
    b = triangle([[0, 8, 0], [5, 8, 10], [5, 8, 0]])
    mask = shapely.box(-81, -1, -79, 1)
    pieces = [b, crossing, bridge, a]
    fitted, _, _, removed, _ = scenery.fit(CELL, pieces, wet, mask, synthetic=True)
    assert removed == 3
    intact, = fitted
    np.testing.assert_array_equal(intact.xyz, b.xyz)


def test_vertical_fit_does_not_pull_roofs_or_shift_seams():
    ground = []
    for x in np.linspace(-.5, .5, 17):
        for z in np.linspace(-.5, .5, 17):
            x0, z0 = (x, z) * np.array(CELL.size)
            ground.append(triangle([[x0, 17, z0], [x0, 17, z0+10], [x0+10, 17, z0]]))
    roof = triangle([[0, 80, 0], [0, 80, 1], [1, 80, 0]])
    with pytest.raises(Unavailable, match="ground"):
        scenery.fit(CELL, [roof], FLAT)
    parts = ground + [roof]
    v = np.concatenate([p.xyz for p in parts])
    dy, corrected, raw = scenery._alignment(CELL, parts, FLAT, v, v[:, 1]-15, np.zeros(len(v), bool),
                                            scenery.Profile())
    assert raw == pytest.approx(2, abs=.06) and corrected < .06
    # The same shift up to the edges, which the next area continues.
    np.testing.assert_allclose(dy, -2, atol=.06)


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


def test_a_heliport_protects_its_pad_and_not_the_blocks_around_it():
    pad = "102 H1 34.05 -118.25 0 15.2 15.2 1 0 0 0.25 0\n"
    parse = airports.parse
    roof = shapely.union_all(parse(f"17 260 0 0 XX01 [H] Roof\n{pad}".encode(), 34.05, -118.25))
    assert 45 < roof.bounds[2] < 55
    airport = shapely.union_all(parse(f"1 260 0 0 XX02 Field\n{pad}".encode(), 34.05, -118.25))
    unknown = shapely.union_all(parse(b"17 260 0 0 XX03 [H] No pad\n", 34.05, -118.25))
    assert airport.bounds[2] == pytest.approx(250) and unknown.bounds[2] == pytest.approx(250)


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
    assert db.mask(CELL) is not None and db.mask(CELL) is db.mask(CELL)  # Worked out only once.
    saved = {p: p.read_bytes() for p in folder.glob("*.idx")}
    assert len(saved) == 2
    for path, raw in saved.items():
        path.write_bytes(raw[:-1] + b"\x7f")
    db = airports.Airports(found, folder)
    assert all(path.read_bytes() == raw for path, raw in saved.items())
    paths[0].write_bytes(b"Invalid")
    with pytest.raises(Unavailable, match="changed"):
        db.mask(CELL)


def test_empty_cell_rechecks_source_version_before_another_download(monkeypatch):
    """A pause can drop the decoded nodes even while the airport mask is unchanged."""
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry.builder import Builder, Job, Outcome, CacheMiss

    now, calls, version = [0.], [], [1]
    protected = [None]

    def packet(resource):
        calls.append(resource.split("/")[0])
        return b"\n\x02\x28" + bytes(version)

    def tree(raw, prefix):
        path = CELL.path()
        return {path[:i]: rocktree.Node(path[:i], version[0], 1, 0, 8 if i < 16 else 4)
                for i in range(1, 17)}

    # Three upward ground patches pass the terrain fit. No raised surface survives.
    xyz = np.array([(x+dx, 15., dz) for x in (-180., 0., 180.)
                    for dx, dz in ((0, 0), (0, 18), (18, 0))], "f4")
    ground = Piece(xyz, np.zeros((9, 2), "f4"), np.arange(9).reshape(-1, 3), b"")
    monkeypatch.setattr(rocktree, "decode", lambda *_: [ground])
    monkeypatch.setattr(rocktree, "parse_bulk", tree)
    source = rocktree.Source(packet, lambda: now[0])
    store = NS(reserve=lambda n: None, release_space=lambda n: None)
    builder = Builder(None, (), store, None)
    builder.source = source
    builder._airports = lambda epoch: NS(mask=lambda cell: protected[0])
    builder._check = lambda *_: None
    job = Job(3, NS(cell=CELL), 16, 512, FLAT)

    def filtered():
        with pytest.raises(Unavailable, match="No geometry"):
            builder._build(job, Outcome(job))

    try:
        filtered()
        assert calls == ["PlanetoidMetadata"] + ["BulkMetadata"]*4 + ["NodeData"]
        source.clear_geometry()
        job.epoch += 1
        now[0] = 30.
        filtered()
        assert len(calls) == 6 and not source.nodes
        now[0] = 901.
        job.cache_only = True
        with pytest.raises(CacheMiss):
            builder._build(job, Outcome(job))
        assert len(calls) == 6
        job.cache_only = False
        filtered()
        assert calls[6:] == ["PlanetoidMetadata"]
        # Even a sub-centimetre height change must restore the ordinary fit.
        job.terrain = Terrain((15.001,)*225)
        filtered()
        assert calls.count("NodeData") == 2
        source.clear_geometry()
        protected[0] = shapely.box(90, 90, 100, 100)
        filtered()
        assert calls.count("NodeData") == 3
        source.clear_geometry()
        job.terrain = Terrain(job.terrain.heights, 1)
        filtered()
        assert calls.count("NodeData") == 4
        version[0] = 2
        now[0] = 1802.
        filtered()
        assert calls.count("NodeData") == 5 and source.epoch == 2
        source.clear_geometry()
        now[0] = 2703.

        def refuse(resource):
            raise rocktree.Denied("Refused")

        source.get = refuse
        with pytest.raises(rocktree.Denied):
            builder._build(job, Outcome(job))
    finally:
        builder.close()


def test_empty_sharp_packet_does_not_discard_a_visible_plain_quarter(monkeypatch):
    cell = geo.Cell.of(geo.below(CELL.ident)[0])
    path = cell.path()+"00"
    tree = {path[:i]: rocktree.Node(path[:i], 1, 1, 0, 8 if i < 18 else 0)
            for i in range(1, 20)}
    monkeypatch.setattr(rocktree, "parse_bulk", lambda *_: tree)
    plain, _ = _node_packet()
    calls = []

    def fetch(resource):
        if resource == "PlanetoidMetadata":
            return b"\x0a\x02\x28\x01"
        if resource.startswith("BulkMetadata"):
            return b"index"
        calls.append(resource)
        # The finer node masks the only strip in its parent but has no mesh.
        return _node_world() if path in resource else plain

    source = rocktree.Source(fetch)
    source.split = True
    with pytest.raises(rocktree.NoFiner, match="Empty mesh"):
        source.pieces(cell, cell.sharpest)
    part, = source.pieces(cell, cell.base)
    assert len(part.faces) == 2 and len(calls) == 2


def test_clipped_sharp_quarter_still_checks_the_plain_mesh():
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry.builder import Builder, Job, Outcome
    from autoortho.photogrammetry.elevation import LEVEL

    cell = geo.Cell.of(geo.below(CELL.ident)[0])
    terrain = Terrain(FLAT.heights, place=cell.place)
    store = NS(reserve=lambda n: None, release_space=lambda n: None)
    builder = Builder(None, (), store, None)
    calls = []

    def pieces(cell, level, check):
        calls.append(level)
        return [triangle([[-5, 27, 0], [4, 27, 0], [4, 15, 0]])]

    builder.source = NS(pieces=pieces, epoch=1, current_epoch=lambda: 1)
    builder._airports = lambda _: NS(mask=lambda cell: shapely.box(-10, -10, 10, 10))
    builder._check = lambda *_: None
    job = Job(1, NS(cell=cell), cell.sharpest, 2048, terrain, whole=True)
    builder.alignment.settle(job, CELL, LEVEL)
    try:
        for _ in range(2):
            with pytest.raises(rocktree.NoFiner, match="No geometry"):
                builder._build(job, Outcome(job))
        job.level, job.texture = cell.base, 1024
        with pytest.raises(rocktree.Nothing, match="No geometry"):
            builder._build(job, Outcome(job))
        assert calls == [cell.sharpest, cell.base] and builder.filtered_hits == 1
    finally:
        builder.close()


def test_filtered_history_is_bounded_and_excludes_uncertain_results(monkeypatch):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import builder as module

    store = NS(reserve=lambda n: None, release_space=lambda n: None)
    builder = module.Builder(None, (), store, None)
    builder.source = NS(pieces=lambda *_: [], epoch=1, current_epoch=lambda: 1)
    builder._airports = lambda _: NS(mask=lambda cell: None)
    builder._check = lambda *_: None
    job = module.Job(1, NS(cell=CELL), 16, 512, FLAT)
    failure = Unavailable("Insufficient ground coverage")

    def convert(*args, **kwargs):
        raise failure

    monkeypatch.setattr(module, "convert", convert)

    def attempt():
        with pytest.raises(Unavailable):
            builder._build(job, module.Outcome(job))

    try:
        attempt()
        assert not builder.filtered
        failure = scenery.NoVisibleGeometry("Empty result")
        job.cancel.set()
        attempt()
        assert not builder.filtered
        job.cancel.clear()
        for i in range(256):
            job.terrain = Terrain((float(i),)*9)
            attempt()
        job.terrain = Terrain((0.,)*9)
        attempt()
        assert builder.filtered_hits == 1
        job.terrain = Terrain((256.,)*9)
        attempt()
        assert len(builder.filtered) == 256
        job.terrain = Terrain((1.,)*9)
        attempt()
        assert builder.filtered_hits == 1
        job.terrain = Terrain((0.,)*9)
        attempt()
        assert builder.filtered_hits == 2
    finally:
        builder.close()


def _islands(parts):
    from tools.photogrammetry.islands import inspect_mesh

    xyz = np.concatenate([piece.xyz for piece in parts])
    offsets = np.cumsum([0] + [len(p.xyz) for p in parts[:-1]])
    faces = np.concatenate([piece.faces+offset for piece, offset in zip(parts, offsets)])
    return inspect_mesh(CELL, xyz, faces, xyz[:, 1])


def test_disconnected_geometry_tracks_support_across_materials_and_water():
    top = triangle([[0, 12, 0], [4, 12, 0], [4, 16, 0]])
    post = triangle([[0, 12, 0], [-.5, 0, 0], [.5, 0, 0]])
    ground = triangle([[-.5, 0, 0], [0, 0, 1], [.5, 0, 0]])
    source = [top, post, ground]
    assert not _islands(source)
    dry, _, _, removed, _ = scenery.fit(CELL, source, FLAT, synthetic=True)
    assert removed == 1 and not _islands(dry)
    wet = Terrain(FLAT.heights, 1 << 112)
    clipped, _, _, removed, _ = scenery.fit(CELL, source, wet, synthetic=True)
    isolated, = _islands(clipped)
    assert removed == 2 and not isolated.nearby_surface
    assert isolated.min_agl == 12 and isolated.faces == 1
    # A separately authored elevated panel looks identical once exported.
    assert _islands([top]) == [isolated]


@pytest.mark.parametrize("where", ["near", "boundary", "airport", "isolated"])
def test_geometry_audit_separates_ambiguous_cases(where):
    from tools.photogrammetry.islands import inspect_mesh

    x = CELL.size[0]/2-1 if where == "boundary" else 0.
    verts = np.array([[x, 9, 0], [x-3, 12, 0], [x-3, 9, 0],
                      [0, 0, 0], [0, 8, 0], [1, 8, 0]], float)
    faces = np.array([[0, 1, 2], [3, 4, 5]])
    if where != "near":
        verts[3:, 0] += 30
    mask = shapely.box(1, 0, 3, 1) if where == "airport" else None
    item, = inspect_mesh(CELL, verts, faces, verts[:, 1], protected=mask, mask_known=True)
    assert item.nearby_surface == (where == "near")
    assert item.near_boundary == (where == "boundary")
    assert item.near_airport == (where == "airport")


def test_geometry_audit_saved_obj_integrity_and_uv_seams(tmp_path, monkeypatch):
    import hashlib
    import json
    from tools.photogrammetry.islands import inspect_export

    pieces = boxes(CELL, 18)
    panel = triangle([[30, 12, 0], [35, 12, 0], [35, 16, 0]])
    panel = Piece(panel.xyz, panel.uv, panel.faces, pieces[0].jpeg)
    assert not _islands(pieces)
    cleaned = scenery.convert(CELL, pieces+[panel], FLAT, 1024, synthetic=True)
    assert cleaned.triangles == sum(len(p.faces) for p in pieces)
    # Emulate a historical export to keep the audit independent of repair.
    monkeypatch.setattr(scenery, "repair", lambda *args, **kwargs: ())
    model = scenery.convert(CELL, pieces+[panel], FLAT, 1024, synthetic=True)
    assert model.triangles == cleaned.triangles+1
    obj = tmp_path/"mesh.obj"
    obj.write_bytes(model.obj)
    inputs = dict(terrain=FLAT.heights, water="0x0", airport=hashlib.sha256(b"").hexdigest())
    row = dict(lat=CELL.lat, lon=CELL.lon, altitude=15, triangles=model.triangles)
    meta = dict(row=row, inputs=inputs, obj=hashlib.sha256(model.obj).hexdigest())
    (tmp_path/"manifest.json").write_text(json.dumps(meta))
    found, = inspect_export(tmp_path)
    assert found.min_agl == 12 and found.near_airport is None and not found.nearby_surface
    obj.write_bytes(model.obj + b"bad")
    with pytest.raises(ValueError, match="manifest"):
        inspect_export(tmp_path)
