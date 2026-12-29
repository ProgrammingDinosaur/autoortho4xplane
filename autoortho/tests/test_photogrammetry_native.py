"""The number work in C gives what Python gives, for good data and for bad."""
import itertools
from types import SimpleNamespace as NS

import numpy as np
import pytest

from autoortho.photogrammetry import native, rocktree as r, scenery
from autoortho.photogrammetry.elevation import SIDE, Profile
from autoortho.photogrammetry.geo import Cell
from tools.photogrammetry.simulator.packets import City

LIB = native.engine()
pytestmark = pytest.mark.skipif(LIB is None, reason="Build the mesh helper")
AT = 19.43, -99.13
CELL = Cell.at(*AT)


@pytest.fixture(scope="module")
def packets():
    city = City(AT, 2240., 0, blocks=True, packet_kib=64, closeup=True)

    def get(depth):
        for suffix in itertools.product("01234567", repeat=depth):
            code, body = city.respond(f"NodeData/pb=!1m2!1s{CELL.path()}{''.join(suffix)}!2u1!2e6!3u1")
            if code == 200:
                yield bytes(body)
    return [*get(0), *get(1), *itertools.islice(get(2), 24)]


def both(monkeypatch, work):
    """The result or the error of each version."""
    results = []
    for lib in (None, LIB):
        monkeypatch.setattr(native, "engine", lambda lib=lib: lib)
        try:
            results.append(work())
        except ValueError as exc:
            results.append(str(exc))
    return results


def same(a, b):
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str)
    return len(a) == len(b) and all(
        np.array_equal(x.faces, y.faces) and np.array_equal(x.uv, y.uv) and x.jpeg == y.jpeg
        and np.abs(x.xyz-y.xyz).max(initial=0.) < .01
        and (x.octants is None) == (y.octants is None)
        and (x.octants is None or np.array_equal(x.octants, y.octants)) for x, y in zip(a, b))


@pytest.mark.parametrize("mask", (0, 1, 0x55, 0xff))
@pytest.mark.parametrize("keep", (False, True))
def test_packets(packets, monkeypatch, mask, keep):
    assert len(packets) > 10
    for packet in packets:
        a, b = both(monkeypatch, lambda: list(r.decode(packet, mask, CELL, retain_octants=keep)))
        assert not isinstance(a, str) and same(a, b)


def test_damaged_packets_are_refused_like_before(packets, monkeypatch):
    """Whatever a changed byte does, no version may read past its data or accept what the other refuses."""
    rng = np.random.default_rng(3)
    refused = 0
    for turn in range(300):
        packet = bytearray(packets[turn % len(packets)])
        # The mesh comes first and last. A change in the picture between them has no effect.
        for at in rng.integers(0, min(len(packet), 6000), 1+turn % 4):
            packet[at] = rng.integers(256)
        if turn % 5 == 0:
            packet = packet[:rng.integers(1, len(packet))]
        a, b = both(monkeypatch, lambda: list(r.decode(bytes(packet), 0, CELL)))
        refused += isinstance(a, str)
        assert same(a, b), (turn, a if isinstance(a, str) else "", b if isinstance(b, str) else "")
    assert refused > 30


def convert(parts, **kwargs):
    ground = scenery.Terrain((2240.,)*(SIDE*SIDE))
    return scenery.convert(CELL, parts, ground, 512, profile=Profile(), **kwargs)


@pytest.mark.parametrize("n", (0, 1, 256, 45001, r.MAX_VERTICES))
def test_seam_ids_follow_the_same_byte_order(n, monkeypatch):
    rng = np.random.default_rng(12)
    points = rng.uniform(-1500, 1500, (n, 3)).astype("f4")
    if n >= 256:
        points[1::2] = points[:2*(n//2):2]
        points[:4] = [[-.0004, 0., .0004], [0., 0., 0.], [-1., 256., 1.], [1., 256., -1.]]
    a, b = both(monkeypatch, lambda: scenery.positions(points[::-1]))
    assert a.dtype == b.dtype == np.int32 and np.array_equal(a, b)


def test_models_are_the_same_to_the_byte(packets, monkeypatch):
    parts = [p for packet in packets[:12] for p in r.decode(packet, 0, CELL)]
    a, b = both(monkeypatch, lambda: convert(parts))
    assert a.obj == b.obj and a.dds == b.dds and a.obj.count(b"\nVT") > 500


def replace_points(part):
    return NS(xyz=part.xyz.copy(), faces=part.faces.copy())


def test_text_of_awkward_numbers(monkeypatch):
    rng = np.random.default_rng(5)
    points = np.concatenate([rng.normal(0, s, (200, 3)) for s in (1e-4, 1., 700.)]).astype("f4")
    points[:4] = [[0., -0., 0.], [.0005, -.0005, .0015], [-.0004, 999.9996, -999.9995], [1e-9, -1e-9, 0.]]
    uv = rng.random((len(points), 2))
    uv[:2] = [[0., 1.], [1., 0.]]
    faces = rng.integers(0, len(points), (500, 3)).astype("i4")
    faces[7] = faces[7, 0]  # Without an area.
    parts = [NS(xyz=points.copy(), faces=faces[:300]), NS(xyz=points[:0], faces=faces[:0]),
             NS(xyz=points.copy(), faces=faces[300:])]
    coords = np.concatenate([uv, uv])
    a, b = both(monkeypatch, lambda: scenery.obj8([replace_points(p) for p in parts], coords))
    assert a == b and a[1] > 300
    a, b = both(monkeypatch, lambda: scenery.obj8([replace_points(p) for p in parts], coords, added=1))
    assert a == b and a[1] > 300


def test_a_model_without_any_area_is_refused(monkeypatch):
    line = np.zeros((3, 3), "f4")
    part = NS(xyz=line, faces=np.array([[0, 1, 2]], "i4"))
    for lib in (None, LIB):
        monkeypatch.setattr(native, "engine", lambda lib=lib: lib)
        with pytest.raises(r.Unavailable):
            scenery.obj8([part], np.zeros((3, 2)))
        with pytest.raises(scenery.NoVisibleGeometry):
            scenery.obj8([part], np.zeros((3, 2)), added=1)


def test_without_the_library_python_does_it(packets, monkeypatch, caplog):
    native.engine.cache_clear()
    monkeypatch.setattr(native, "LIBRARY", "missing.dll")
    try:
        assert native.engine() is None and "longer" in caplog.text
        assert list(r.decode(packets[0], 0, CELL))
    finally:
        native.engine.cache_clear()
