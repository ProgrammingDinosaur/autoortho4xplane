"""Neighbours that become one model in X-Plane. Everything else still sees single ones."""
from collections import Counter
import io
import json
import threading
import time
from types import SimpleNamespace as NS

import numpy as np
from PIL import Image
import pytest

from autoortho.photogrammetry import join as joining, joins, native, protocol as wire, session
from autoortho.photogrammetry.bc1 import DAY_SIDES, LIT_DIRECTIVE, LIT_SIZES, byte_count, dds_bc1, night_sizes
from autoortho.photogrammetry.geo import Cell, above, below
from autoortho.photogrammetry.join import _levels, _pack, fits, frame, join, sheet
from autoortho.photogrammetry.obj8 import obj8
from autoortho.photogrammetry.store import FILES, Store


MB = 1 << 20
AREA = Cell.at(19.43, -99.13).parent(14)


def cells(area=AREA, level=16):
    n = 1 << level-area.level
    return [Cell(area.row*n+i, area.col*n+j, level) for i in range(n) for j in range(n)]


def picture(side, seed):
    """Noise in blocks. Each level then has its own content."""
    small = np.random.default_rng(seed).integers(0, 256, (side//4, side//4, 3), "u1")
    return Image.fromarray(small.repeat(4, 0).repeat(4, 1))


def model(seed=0, side=512, lit=128, altitude=2240., points=40):
    rng = np.random.default_rng(seed)
    v = np.c_[rng.uniform(-300, 300, (points, 3)), rng.normal(size=(points, 3)), rng.uniform(0, 1, (points, 2))]
    v[:, 3:6] /= np.linalg.norm(v[:, 3:6], axis=1)[:, None]
    index = rng.integers(0, points, 3*(points+1))
    whole = len(index)//10*10
    text = "I\n800\nOBJ\n\nTEXTURE texture.dds\n"+(LIT_DIRECTIVE.decode() if lit else "")
    text += f"POINT_COUNTS {points} 0 0 {len(index)}\n"
    text += "".join("VT %.3f %.3f %.3f %.4f %.4f %.4f %.6f %.6f\n" % tuple(p) for p in v)
    text += "".join("IDX10 "+" ".join(map(str, row))+"\n" for row in index[:whole].reshape(-1, 10))
    text += "".join(f"IDX {i}\n" for i in index[whole:])+f"TRIS 0 {len(index)}\n"
    return NS(obj=text.encode("ascii"), dds=dds_bc1(picture(side, seed)),
              lit=dds_bc1(picture(lit, seed+1000)) if lit else b"", altitude=altitude, triangles=len(index)//3,
              low=float(np.floor(10*v[:, 1].min())/10), high=float(np.ceil(10*v[:, 1].max())/10))


def world(cell, altitude, obj, triangles):
    v, index = obj8(obj, triangles)
    at, axes = frame(cell.lat, cell.lon, altitude)
    return at+v[:, :3].astype(float) @ axes, v[:, 3:6], v[:, 6:], index


@pytest.mark.parametrize("engine", ("native", "python"))
@pytest.mark.parametrize("sides", ((512,)*16, (2048, 512, 1024, 512, 512), (1024,)*3))
def test_a_joined_model_has_the_same_triangles_and_picture(engine, sides, monkeypatch):
    if engine == "python":
        monkeypatch.setattr(native, "engine", lambda: None)
    elif native.engine() is None:
        pytest.skip("Needs the native helper")
    parts = [(cell, model(i, side, side//4, 2200.+3*i)) for i, (cell, side) in enumerate(zip(cells(), sides))]
    result = join(AREA, parts)
    where, normals, uv, index = world(AREA, result.altitude, result.obj, result.triangles)
    # The plugin hides a model by these heights, so no point may lie outside.
    v, _ = obj8(result.obj, result.triangles)
    assert result.low <= v[:, 1].min() and v[:, 1].max() <= result.high
    assert result.high-result.low < np.ptp(v[:, 1])+40
    width, height = sheet(sides)
    assert result.triangles == sum(m.triangles for _, m in parts) and result.dds[:4] == b"DDS "
    with Image.open(io.BytesIO(result.dds)) as image:
        assert image.size == (width, height)
        day = np.asarray(image.convert("RGB"))
    first = begin = 0
    for (cell, part), (x, y) in zip(parts, _pack(sides)):
        old, old_normals, old_uv, old_index = world(cell, part.altitude, part.obj, part.triangles)
        n = len(old)
        # Both files round to a millimetre.
        assert np.abs(where[first:first+n]-old).max() < .002 and (normals[first:first+n] == old_normals).all()
        assert (index[begin:begin+len(old_index)]-first == old_index).all()
        side = int.from_bytes(part.dds[12:16], "little")
        pixel = uv[first:first+n]*(width, height)-(x, height-y-side)
        assert np.abs(pixel-old_uv*side).max() < .01  # Of a point
        with Image.open(io.BytesIO(part.dds)) as image:
            assert (day[y:y+side, x:x+side] == np.asarray(image.convert("RGB"))).all()
        first, begin = first+n, begin+len(old_index)
    assert first == len(where) and begin == len(index)


@pytest.mark.parametrize("engine", ("native", "python"))
def test_a_damaged_model_is_not_joined(engine, monkeypatch):
    if engine == "python":
        monkeypatch.setattr(native, "engine", lambda: None)
    parts = [(cell, model(i)) for i, cell in enumerate(cells()[:2])]
    good = b"POINT_COUNTS 40 0 0 123\n"
    assert good in parts[1][1].obj
    parts[1][1].obj = parts[1][1].obj.replace(good, b"POINT_COUNTS 40 0 0 122\n")
    with pytest.raises(ValueError):
        join(AREA, parts)


@pytest.mark.parametrize("engine", ("native", "python"))
@pytest.mark.parametrize("footer", (123, 120))
def test_join_rejects_three_undeclared_indices(engine, footer, monkeypatch):
    if engine == "python":
        monkeypatch.setattr(native, "engine", lambda: None)
    elif native.engine() is None:
        pytest.skip("Needs the native helper")
    parts = [(cell, model(i)) for i, cell in enumerate(cells()[:2])]
    part = parts[1][1]
    part.obj = part.obj.replace(b"0 0 123\n", b"0 0 120\n").replace(b"TRIS 0 123\n", b"TRIS 0 %d\n" % footer)
    part.triangles = 40
    with pytest.raises(ValueError):
        join(AREA, parts)


@pytest.mark.parametrize("points, indices", ((1_000_001, 123), (40, 1_200_003), (900_000, 123), (40, 900_000)))
def test_join_bounds_counts_before_allocation(points, indices, monkeypatch):
    obj = model().obj.replace(b"40 0 0 123\n", b"%d 0 0 %d\n" % (points, indices))
    obj = obj.replace(b"TRIS 0 123\n", b"TRIS 0 %d\n" % indices)
    monkeypatch.setattr(np, "empty", lambda *args: pytest.fail("Allocated using untrusted counts"))
    with pytest.raises(ValueError):
        joining._part(object(), obj, joining._HEADER.match(obj), None, None, 0)


def test_each_level_of_the_pictures_is_copied_block_by_block():
    sides = (1024, 512, 512, 512)
    parts = [(cell, model(i, side, side//4)) for i, (cell, side) in enumerate(zip(cells(level=15), sides))]
    result = join(AREA, parts)
    corners = _pack(sides)
    assert sheet(sides) == (2048, 1024)
    for data, of, share in ((result.dds, "dds", 1), (result.lit, "lit", 4)):
        start, width, height = 128, 2048//share, 1024//share
        for level in range(8):
            w, h = max(1, width >> level+2), max(1, height >> level+2)
            blocks = np.frombuffer(data, "V8", w*h, start).reshape(h, w)
            for (_, part), (x, y), side in zip(parts, corners, sides):
                own = side//share >> level
                if own >= 4:
                    x0, y0, n = x//share >> level+2, y//share >> level+2, own >> 2
                    assert (blocks[y0:y0+n, x0:x0+n] == _levels(getattr(part, of))[own]).all()
            start += 8*w*h
        assert len(data) == 128+sum(8*max(1, width >> i+2)*max(1, height >> i+2) for i in range(width.bit_length()))


def test_night_pictures_stay_exactly_as_they_are():
    a, b, dark = cells(level=15)[:3]
    result = join(AREA, [(a, model(1, 1024, 256)), (b, model(2, 1024, 256)), (dark, model(3, 1024, 0))])
    assert LIT_DIRECTIVE in result.obj[:128]
    with Image.open(io.BytesIO(result.lit)) as image:
        night = np.asarray(image.convert("RGB"))
    x, y = (v//4 for v in _pack((1024,)*3)[2])
    assert not night[y:y+256, x:x+256].any() and night.any()
    with pytest.raises(ValueError, match="sharpness"):
        join(AREA, [(a, model(1, 1024, 256)), (b, model(2, 1024, 512))])
    assert not join(AREA, [(a, model(1, lit=0)), (b, model(2, lit=0))]).lit


def test_squares_fill_a_sheet_without_overlap():
    for days in ((512,)*16, (2048, 1024, 512, 512, 1024, 512, 512, 1024), (512, 2048, 512), (1024, 512)):
        width, height = sheet(days)
        used = np.zeros((height//512, width//512), int)
        for (x, y), day in zip(_pack(days), days):
            assert x % day == y % day == 0
            used[y//512:(y+day)//512, x//512:(x+day)//512] += 1
        assert used.max() == 1 and used.sum()*512*512 == sum(d*d for d in days) > width*height/2


def row(cell, name, level=16, texture=byte_count(512)+byte_count(128), geometry=200_000, triangles=2000):
    return wire.Row(cell.ident, name.encode().ljust(16, b"."), cell.lat, cell.lon, 2240., level,
                    texture, geometry, triangles)


def test_limits():
    rows = [row(cell, str(i)) for i, cell in enumerate(cells())]
    assert fits(rows) and not fits(rows[:1])
    sharp = byte_count(2048)+byte_count(512)
    near = [row(c, str(i), 18, sharp, 9*MB, 90_000) for i, c in enumerate(cells(level=15))]
    assert fits(near) and not fits([*near, rows[0]])  # More than one sheet
    assert not fits([row(Cell.of(r.key), "x", 18, sharp, 9*MB, 110_000) for r in near])
    mixed = [row(cells()[0], "a", 18, byte_count(1024)+byte_count(256)),
             row(cells()[1], "b", 18, byte_count(1024)+byte_count(512))]
    assert not fits(mixed)


def test_saved_scenery_keeps_its_own_rules():
    """The saved 3D models are checked with these. Joined ones must never pass for one of them."""
    assert set(DAY_SIDES.values()) == {512, 1024, 2048} and set(LIT_SIZES) == set(DAY_SIDES)
    cell = AREA
    data = dict(key=cell.ident, asset=b"x"*16, lat=cell.lat, lon=cell.lon, altitude=2240., level=16,
                texture=byte_count(2048), geometry=MB, triangles=300_000)
    assert wire.WholeRow(**data).pack()
    with pytest.raises(ValueError):
        wire.Row(**data).pack()
    with pytest.raises(ValueError):
        wire.Row(**dict(data, triangles=1000)).pack()  # Another level than its area
    assert wire.Row(**dict(data, triangles=1000, level=14)).pack()
    for wrong in (dict(triangles=400_001), dict(texture=15*MB), dict(level=13), dict(level=23), dict(geometry=49*MB)):
        with pytest.raises(ValueError):
            wire.WholeRow(**dict(data, **wrong)).pack()
    assert night_sizes(byte_count(4096)) == (byte_count(1024), byte_count(2048)) and night_sizes(1000) == ()


@pytest.fixture
def store(tmp_path):
    (tmp_path/"Output").mkdir()
    with Store(tmp_path, 1 << 30, free_space=0) as result:
        result.reconciled = True
        yield result


def written(store, some, first=0, **kw):
    rows = {}
    for i, cell in enumerate(some):
        r = store.write(cell, cell.ident, cell.level if cell.level <= 16 else cell.level+1, model(first+i, **kw), "test", {})
        rows[r.key] = r
    return rows


@pytest.mark.parametrize("member", (*FILES[:2], joins.LIT_FILE))
def test_join_checks_each_source_checksum(store, member):
    row = next(iter(written(store, cells()[:1]).values()))
    path = store.folder(row.asset) / member
    data = bytearray(path.read_bytes())
    data[-2] ^= 1
    path.write_bytes(data)
    with pytest.raises(ValueError):
        joins.Joins._files(NS(store=store), row)


def test_a_part_without_heights_leaves_the_joined_model_without():
    parts = [(cell, model(i)) for i, cell in enumerate(cells()[:4])]
    parts[2][1].low = parts[2][1].high = 0.
    whole = join(AREA, parts)
    assert whole.low == whole.high == 0.


def test_a_joined_model_survives_verification_and_a_restart(store, tmp_path):
    rows = written(store, cells())
    parts = [(Cell.of(k), joins.Joins._files(NS(store=store), r)) for k, r in rows.items()]
    whole = store.write(AREA, AREA.ident, 16, join(AREA, parts), "joined", {"joined": [r.asset.hex() for r in rows.values()]})
    assert type(whole) is wire.WholeRow and whole.pack() and store.verify(whole.asset)
    assert type(store.records[next(iter(rows.values())).asset].row) is wire.Row
    assert whole.low < -200 and whole.high > 200
    store.close()
    with Store(tmp_path, 1 << 30, free_space=0) as again:
        kept = again.records[whole.asset].row
        assert kept == whole and (kept.low, kept.high) == (whole.low, whole.high) and again.verify(whole.asset)
        assert all(again.records[r.asset].row == r for r in rows.values())


class Host:
    """The plugin: takes over each catalog at once."""
    def __init__(self, joined):
        self.joins, self.seq, self.active = joined, 0, {}

    def report(self, **more):
        self.seq += 1
        state = wire.State(self.seq, 1, self.seq, dict(self.active), more.get("pending", {}), more.get("failed", {}),
                           frozenset(more.get("waiting", ())), more.get("warming", {}))
        return self.joins.expand(state)


@pytest.fixture
def city(store):
    joined = joins.Joins(store, NS(clear=lambda *a: True), True)
    host = Host(joined)
    clock = [100.]

    def publish(rows, settled=lambda key, row: True, seconds=.25, room=1 << 34, filled=lambda area: False):
        clock[0] += seconds
        catalog = joined.arrange(rows, settled, clock[0], room, filled)
        store.kept = joined.pins(rows, catalog)
        host.active = {r.key: r.asset for r in catalog}
        return catalog, host.report()

    def built(n=1):
        until = time.monotonic()+8
        count = joined.count+len(joined.done)
        while joined.count+len(joined.done) < count+n and time.monotonic() < until:
            time.sleep(.01)
        assert joined.count+len(joined.done) >= count+n

    yield NS(joins=joined, host=host, publish=publish, built=built, store=store)
    joined.close()


def test_quiet_neighbours_become_one_and_nobody_notices(city):
    rows = written(city.store, cells())
    catalog, state = city.publish(rows)
    assert set(catalog) == set(rows.values())
    city.publish(rows)
    assert not city.joins.asked  # They only just came.
    city.publish(rows, seconds=joins.QUIET)
    city.built()
    catalog, state = city.publish(rows)
    assert len(catalog) == 1 and type(catalog[0]) is wire.WholeRow and catalog[0].key == AREA.ident
    # The planner, the saved scenery and the exclusions see the single models on display.
    assert state.active == {k: r.asset for k, r in rows.items()} and not state.waiting
    assert all(state.displayed(k, r.asset) for k, r in rows.items())
    assert {r.asset for r in rows.values()} < city.store.pins() | city.store.kept
    assert city.joins.outside({k: r.asset for k, r in rows.items()}) == {AREA.ident: catalog[0].asset}
    status = city.joins.status()
    assert (status["joined"], status["joined_parts"], status["joined_failures"]) == (1, 16, 0)


def joined_city(city):
    rows = written(city.store, cells())
    city.publish(rows)
    city.publish(rows)
    city.publish(rows, seconds=joins.QUIET)
    city.built()
    catalog, _ = city.publish(rows)
    assert len(catalog) == 1
    return rows, catalog[0]


def test_a_finished_area_is_joined_before_x_plane_sees_its_parts(city):
    rows = written(city.store, cells())
    begun = {r.key: r.asset for r in list(rows.values())[:5]}
    city.host.report(pending=begun)

    def offer(now=100.):
        return city.joins.arrange(rows, lambda key, row: True, now, 1 << 34, lambda area: area == AREA.ident)
    # What X-Plane already loads goes on. The others come with the group.
    assert {r.key: r.asset for r in offer()} == begun
    city.built()
    assert [r.key for r in offer()] == [AREA.ident]


def test_replanning_during_a_join_does_not_build_it_twice(city, monkeypatch):
    rows = written(city.store, cells())
    started, resume = threading.Event(), threading.Event()

    def slow(area, models, **kwargs):
        started.set()
        assert resume.wait(8.)
        return join(area, models, **kwargs)

    monkeypatch.setattr(joins, "join", slow)
    try:
        city.publish(rows, filled=lambda area: True)
        assert started.wait(8.)
        # A new view can rank the very same parts in the opposite order.
        city.publish(dict(reversed(rows.items())), seconds=1., filled=lambda area: True)
        assert not city.joins.asked
        # A different revision of one part still needs a new join.
        changed = {**rows, **written(city.store, cells()[:1], first=100)}
        city.publish(changed, seconds=1., filled=lambda area: True)
        assert list(city.joins.asked) == [AREA.ident]
    finally:
        resume.set()


def test_a_join_finishing_during_the_plan_does_not_offer_the_parts(city):
    rows = written(city.store, cells())
    group = [(Cell.of(r.key), r) for r in rows.values()]
    result = join(AREA, [(c, city.joins._files(r)) for c, r in group])
    whole = city.store.write(AREA, AREA.ident, 16, result, "joined", {"joined": [r.asset.hex() for _, r in group]})

    def finished(key):
        # Simulate completion after _take, before the plan assigns the queue.
        city.joins.done.append((key, group, whole))
        return True

    catalog, _ = city.publish(rows, filled=finished)
    assert not city.joins.asked and not catalog
    catalog, _ = city.publish(rows)
    assert catalog == (whole,)


def test_parts_do_not_wait_long_for_their_group(city):
    rows = written(city.store, cells())
    city.joins.gate.clear = lambda *a: False

    def offer(now):
        return city.joins.arrange(rows, lambda key, row: True, now, 1 << 34, lambda area: area == AREA.ident)
    assert not offer(100.) and set(offer(100.+joins.HOLD)) == set(rows.values())


def test_what_is_on_display_never_waits_for_a_group(city):
    """Its successor would be missing from the catalog, and the plugin takes away what is not in it."""
    rows = written(city.store, cells())
    city.publish(rows)
    some = cells()[:6]
    newer = rows | written(city.store, some, first=50)
    city.joins.gate.clear = lambda *a: False
    for _ in range(12):
        catalog, state = city.publish(newer, seconds=.5, filled=lambda area: True)
        assert set(catalog) == set(newer.values()) and len(state.active) == 16
    # The same with an area that opens into quarters, and one that closes again.
    a = cells()[0]
    parts = {k: v for k, v in rows.items() if k != a.ident} | written(city.store, [Cell.of(k) for k in below(a.ident)], first=70)
    for models in (parts, rows, parts):
        for _ in range(3):
            assert set(city.publish(models, seconds=.5, filled=lambda area: True)[0]) == set(models.values())


def test_what_was_handed_over_is_not_taken_back(city):
    """Its arrival is only known with the next report. It showed for two images and was gone."""
    rows = written(city.store, cells())
    few = dict(list(rows.items())[:7])

    def offer(models, now, done):
        return city.joins.arrange(models, lambda key, row: True, now, 1 << 34, lambda area: done)
    city.joins.gate.clear = lambda *a: False
    assert set(offer(few, 100., False)) == set(few.values())
    assert set(offer(rows, 101., True)) == set(few.values())  # The others wait for their group.


def test_a_part_waits_only_once(city):
    rows = written(city.store, cells())
    city.joins.gate.clear = lambda *a: False
    seen = [len(city.publish(rows, seconds=.5, filled=lambda area, on=on: on)[0]) for on in (True, False, True, False, True, True)]
    assert seen[0] == 0 and seen[-1] == 16


def test_nothing_is_joined_with_little_storage_left(city):
    rows = written(city.store, cells())
    needed = sum(city.store.records[r.asset].size for r in rows.values())
    city.store.limit = int(needed/joins.ROOM)
    for _ in range(3):
        assert set(city.publish(rows, seconds=joins.QUIET, filled=lambda area: True)[0]) == set(rows.values())
    assert not city.joins.asked and not city.joins.count
    city.store.limit = int(2.1*needed/joins.ROOM)
    city.publish(rows, seconds=.6, filled=lambda area: True)
    city.built()


def test_a_joined_model_goes_when_better_detail_needs_the_storage(city):
    rows, whole = joined_city(city)
    city.publish(rows)
    city.store.limit = int(city.joins.needed/joins.TIGHT)-1
    city.publish(rows, seconds=.6)
    catalog, _ = city.publish(rows)
    assert set(catalog) == set(rows.values()) and whole.asset in city.store.retired
    assert whole.asset not in city.store.kept


def test_sharp_neighbours_show_at_once_each_on_its_own(city):
    home = cells(level=15)[0]
    rows = {r.key: r for r in (city.store.write(c, c.ident, 18, model(i), "test", {}) for i, c in enumerate(cells(home)))}
    assert set(city.publish(rows, filled=lambda area: True)[0]) == set(rows.values()) and not city.joins.asked


def test_better_detail_goes_before_a_mere_saving(city):
    rows, whole = joined_city(city)
    city.host.active = {k: r.asset for k, r in rows.items()}
    city.host.report()
    far = AREA.row+5
    new = [row(Cell(far*4+i, AREA.col*4+j), f"n{i}{j}", geometry=2_000_000) for i in range(4) for j in range(4)]
    for r in new:
        city.store.records[r.asset] = NS(valid=True, row=r, size=1)
    both = {r.key: r for r in (*rows.values(), *new)}

    def offer(now):
        return city.joins.arrange(both, lambda key, row: False, now, 1 << 34)
    city.joins.earned = 0
    assert offer(200.) == (*new, whole)
    # A fifth of the bytes goes to it, however much more there is to load.
    for i, r in enumerate(new):
        due = sum(n.weight for n in new[:i]) >= joins.TURN*whole.weight
        assert (offer(201.+i)[0] == whole) == due
        city.host.active[r.key] = r.asset
        city.host.report()
    assert due
    city.host.active = {whole.key: whole.asset, **{r.key: r.asset for r in new}}
    city.host.report()
    assert 0 <= city.joins.earned < 2*joins.TURN*whole.weight


def test_an_area_comes_apart_in_groups_when_a_part_gets_better(city):
    rows, whole = joined_city(city)
    cell = cells()[5]
    better = city.store.write(cell, cell.ident, 18, model(77, 1024, 256), "test", {})
    changed = rows | {cell.ident: better}
    catalog, state = city.publish(changed, lambda key, row: key != cell.ident)
    assert catalog == (whole,) and state.active[cell.ident] == rows[cell.ident].asset  # Until the groups are ready
    city.built(3)
    city.publish(changed, lambda key, row: key != cell.ident)
    catalog, state = city.publish(changed, lambda key, row: key != cell.ident, seconds=joins.HOLD)
    kinds = Counter(type(r) for r in catalog)
    assert kinds == {wire.WholeRow: 3, wire.Row: 4} and better in catalog
    assert state.active == {k: r.asset for k, r in changed.items()}


def test_a_late_group_does_not_hold_up_better_detail(city):
    rows, whole = joined_city(city)
    cell = cells()[5]
    changed = rows | {cell.ident: city.store.write(cell, cell.ident, 18, model(77, 1024, 256), "test", {})}
    city.joins.gate.clear = lambda *a: False  # Nothing can be built now.
    assert city.publish(changed)[0] == (whole,)
    assert set(city.publish(changed, seconds=joins.HOLD)[0]) == set(changed.values())


def test_parts_that_leave_the_range_do_not_reload_the_others(city):
    rows, whole = joined_city(city)
    kept = dict(list(rows.items())[:12])
    assert city.publish(kept)[0] == (whole,)
    few = dict(list(rows.items())[:4])
    city.publish(few)
    assert whole not in city.publish(few, seconds=joins.HOLD)[0]


def test_a_damaged_or_withdrawn_part_goes_at_once(city):
    rows, whole = joined_city(city)
    key, bad = next(iter(rows.items()))
    city.store.records[bad.asset].valid = False
    rest = {k: r for k, r in rows.items() if k != key}
    catalog, state = city.publish(rest)
    assert whole not in catalog and set(catalog) == set(rest.values()) and key not in state.active


def test_a_model_that_x_plane_refuses_comes_back_in_parts(city):
    rows, whole = joined_city(city)
    city.joins.failed([whole.asset])
    assert city.joins.fresh and set(city.publish(rows)[0]) == set(rows.values())
    for _ in range(4):
        catalog, _ = city.publish(rows, seconds=joins.SMALL)
        assert whole not in catalog
    assert not any(len(group) == 16 for group in city.joins.asked.values())


def test_no_joined_model_takes_memory_that_is_not_there(city):
    rows, whole = joined_city(city)
    kept = dict(list(rows.items())[:12])
    room = sum(r.weight for r in kept.values())+1000
    assert set(city.publish(kept, room=room)[0]) == set(kept.values())


def test_better_detail_to_come_keeps_a_model_on_its_own(city):
    rows = written(city.store, cells())
    busy = cells()[0].ident
    for _ in range(6):
        catalog, _ = city.publish(rows, lambda key, row: key != busy, seconds=joins.QUIET)
        time.sleep(.3)
    single = [r for r in catalog if type(r) is wire.Row]
    assert len(single) == 4 and busy in {r.key for r in single} and len(catalog) == 7


def test_quarters_and_whole_areas_go_together(city):
    home = cells(level=15)[0]
    a, b, c, d = cells(home)
    quarters = [Cell.of(k) for k in below(a.ident)]
    rows = written(city.store, quarters) | written(city.store, (b, c, d), first=20)
    for _ in range(4):
        catalog, state = city.publish(rows, seconds=joins.QUIET)
        time.sleep(.4)
    assert [r.key for r in catalog] == [home.ident] and set(state.active) == set(rows)


def test_a_loaded_successor_is_not_on_display_yet(city):
    rows, whole = joined_city(city)
    city.host.active = {**{k: r.asset for k, r in rows.items()}, whole.key: whole.asset}
    state = city.host.report(waiting={whole.key})
    assert state.active == {k: r.asset for k, r in rows.items()} and not state.waiting
    city.host.active = {whole.key: whole.asset}
    state = city.host.report(waiting={whole.key})
    assert state.waiting == set(rows)
    state = city.host.report(pending={whole.key: whole.asset}, warming={whole.key: whole.asset})
    assert not state.pending and not state.warming and wire.State.displayed(state, *next(iter(state.active.items())))


@pytest.fixture
def loading():
    """A session that only hands out loads, with ten models of 1 MiB waiting."""
    s = object.__new__(session.Session)
    rows = [NS(key=i, asset=bytes([i])*16, texture=1 << 20, weight=1 << 20) for i in range(10)]
    s.view = NS(seq=1, snapshot=5, pending=0, used_mb=0)
    s.state = s.placed = NS(revision=5, active={}, pending={}, warming={}, failed={})
    s.options, s.gate, s.sent = NS(far_m=12000), NS(clear=lambda name: True), []
    s.last_budget, s.pace, s.credit, s.reported, s.allowed = 100., 96 << 20, 16 << 20, 100., set()
    s.slow_until = 0.
    s.guard, s.mode, s.graphics, s.offered = "", wire.SHOW, 4096, rows
    s.token, s.generation, s.seq = bytes(16), 1, 1
    s._slots, s._send = (lambda v, now: wire.MAX_LOADS), s.sent.append

    def view(now, *, snapshot, pending=0):
        s.view = NS(seq=s.view.seq+1, snapshot=snapshot, pending=pending, used_mb=0)
        s._display(now)
        *_, amount, _, allowed = wire.GRANT.unpack(s.sent[-1])
        return allowed, amount >> 20
    s.next = view
    return s


def test_loads_go_on_while_the_report_is_a_step_behind(loading):
    assert loading.next(100.1, snapshot=5, pending=5) == (3, 3)
    # Three are on their way and one has arrived. No report tells which yet.
    assert loading.next(100.2, snapshot=6, pending=4) == (4, 4)
    assert loading.next(100.3, snapshot=8, pending=2) == (3, 3)  # Only three were never allowed.
    assert loading.next(100.4, snapshot=9) == (0, 0)
    loading.state = loading.placed = NS(revision=9, pending={}, warming={}, failed={},
                                        active={r.key: r.asset for r in loading.offered[:6]})
    assert loading.next(100.5, snapshot=9) == (4, 4)  # What it did not take is allowed again.


def test_a_long_frame_holds_back_what_x_plane_has_to_load(loading):
    loading.slow_until = 100.3
    assert loading.next(100.2, snapshot=5) == (0, 0)
    assert loading.next(100.3, snapshot=5)[0] == wire.MAX_LOADS


def test_an_old_report_allows_nothing(loading):
    assert loading.next(100.+session.STATE_AGE, snapshot=6) == (0, 0)
    assert loading.next(100.+session.STATE_AGE, snapshot=5)[0] == wire.MAX_LOADS


def test_places_saved_by_a_join_are_returned_before_it_comes_apart(city):
    from autoortho.photogrammetry.demand import MOST_MODELS, Demand
    from autoortho.photogrammetry.options import Options
    from autoortho.photogrammetry.planner import Pick

    parts, whole = joined_city(city)
    city.joins.gate.clear = lambda *a: False
    d = Demand(False)
    d.options = Options(max_cells=2000, far_m=30000)
    d.view = NS(lat=AREA.lat, lon=AREA.lon)
    d.ready = dict(parts)
    # Fill to eight places short with complete families on other ground.
    for i in range((MOST_MODELS-8)//4):
        home = Cell(AREA.row*4+5+i//40, AREA.col*4+i%40-20)
        for child in below(home.ident):
            r = row(Cell.of(child), str(child), level=19)
            d.ready[child] = r
            city.store.records[r.asset] = NS(valid=True, row=r, size=r.weight)
    d.validated.update(d.ready)
    for i, key in enumerate(d.ready):
        d.picks[key] = Pick(Cell.of(key), key, d.ready[key].level, 512, i, i, 60.)
    s = NS(demand=d, store=city.store, joins=city.joins, graphics=16384, state=city.host.report())
    chosen, offered = session.Session._catalog(s, 150.)
    assert chosen.keys() == d.ready.keys()
    assert whole in offered and len(offered) == len(chosen)-15 <= MOST_MODELS
    cell = cells()[5]
    better = city.store.write(cell, cell.ident, 18, model(77, 1024, 256), "test", {})
    d.ready[cell.ident] = better
    session.Session._catalog(s, 151.)
    chosen, offered = session.Session._catalog(s, 152.+joins.HOLD)
    assert len(offered) == MOST_MODELS <= wire.MAX_ACTIVE < wire.MAX_ROWS
    assert better in offered and whole not in offered and set(parts) <= chosen.keys()
    assert set(offered) == set(chosen.values())
    assert all(set(below(above(k)[0])) <= chosen.keys() for k in chosen if k >> 40)


def test_a_full_display_keeps_the_join_until_all_members_fit(city):
    parts, whole = joined_city(city)
    city.joins.gate.clear = lambda *a: False
    c = cells()[5]
    parts[c.ident] = city.store.write(c, c.ident, 18, model(77, 1024, 256), "test", {})

    def offer(t, free):
        return city.joins.arrange(parts, lambda *a: False, t, 1 << 34, places=free)

    assert offer(200., 14) == (whole,)
    assert offer(202., 14) == (whole,) and city.joins.waiting
    assert set(offer(203., 15)) == set(parts.values())


def test_incomplete_quarters_wait_inside_the_join_that_covers_them(city):
    parts, whole = joined_city(city)
    # The plugin cannot warm a child under a parent it sees only as
    # part of a larger join. On frame 3946 of r14-small three appeared.
    home = cells()[5]
    children = written(city.store, [Cell.of(k) for k in below(home.ident)], first=77)
    pending = parts | dict(list(children.items())[:3])
    city.joins.gate.clear = lambda *a: False
    for _ in range(2):
        catalog, state = city.publish(pending, seconds=joins.HOLD+1)
        assert catalog == (whole,)
        assert home.ident in state.active and not children.keys() & state.active.keys()
    complete = parts | children
    del complete[home.ident]
    city.publish(complete)
    catalog, state = city.publish(complete, seconds=joins.HOLD+1)
    assert set(children) <= state.active.keys() and home.ident not in state.active


def test_unreleased_files_can_outgrow_the_handoff_reserve(city):
    rows = written(city.store, cells())
    old = rows.pop(next(iter(rows)))
    city.store.offer(1, [old])
    for row in rows.values():
        city.store.release(row.asset)
    city.store.release(old.asset)
    city.store.limit = 100*MB
    city.store.records[old.asset].size = 25*MB
    city.store.used = 88*MB
    singles = sum(city.store.records[r.asset].size for r in rows.values())
    city.joins.pins(rows, tuple(rows.values()))
    assert city.joins.needed == singles+15*MB
    city.store.offer(2, list(rows.values()))
    city.store.reconcile(wire.State(2, 2, 2, {}, {}, {}))
    city.joins.pins(rows, tuple(rows.values()))
    assert city.joins.needed == singles


def test_small_joins_continue_after_sixty_percent_of_storage(city):
    rows = written(city.store, cells())
    city.joins.needed = int(.72*city.store.limit)
    city.publish(rows, filled=lambda area: True)
    city.built()
    catalog, state = city.publish(rows)
    assert len(catalog) == 1 and len(state.active) == len(rows)


def test_needing_three_quarters_of_storage_does_not_multiply_objects(city):
    rows, whole = joined_city(city)
    city.joins.needed = int(.78*city.store.limit)
    city.publish(rows, seconds=1.)
    catalog, _ = city.publish(rows)
    assert catalog == (whole,) and whole.asset not in city.store.retired


def test_expensive_duplicates_leave_space_for_cheap_neighbours(city):
    # At one end of the city the same number of objects costs much more.
    small = written(city.store, cells())
    other = Cell(AREA.row+1, AREA.col, AREA.level)
    expensive = written(city.store, cells(other), first=100)
    for r in expensive.values():
        city.store.records[r.asset].size = 6*MB
    rows = small | expensive
    city.joins.needed = int(.45*city.store.limit)
    city.joins.gate.clear = lambda *_: False
    catalog, _ = city.publish(rows, filled=lambda area: True)
    assert set(catalog) == set(expensive.values())


def test_a_storage_cut_cannot_undo_a_join_owned_by_the_plugin(city):
    rows, whole = joined_city(city)
    city.store.offer(1, [whole])
    city.store.reconcile(wire.State(1, 1, 1, {whole.key: whole.asset}, {}, {}))
    city.store.limit = city.joins.needed-1
    city.publish(rows, seconds=1.)
    catalog, state = city.publish(rows)
    assert catalog == (whole,) and state.active == {k: r.asset for k, r in rows.items()}
    assert whole.asset in city.store.kept and whole.asset not in city.store.retired


def test_a_busy_trim_does_not_stop_a_small_join(city):
    rows = written(city.store, cells())
    city.joins.needed = int(.76*city.store.limit)
    city.store.draining = True
    city.publish(rows, filled=lambda area: True)
    city.built()
    assert len(city.publish(rows)[0]) == 1


def test_cheap_joins_can_use_a_full_workspace_before_the_trim_margin(city):
    rows = written(city.store, cells())
    city.joins.needed = int(.86*city.store.limit)
    city.publish(rows, filled=lambda area: True)
    city.built()
    assert len(city.publish(rows)[0]) == 1


def test_a_passing_join_is_not_written_again_on_every_lap(city):
    rows, whole = joined_city(city)
    city.publish({})
    city.joins.needed = int(.78*city.store.limit)
    city.publish({}, seconds=joins.UNUSED+1)
    assert whole.asset in city.store.retired
    city.joins.gate.clear = lambda *a: False
    result, _ = city.publish(rows, seconds=1., filled=lambda area: True)
    assert set(result) == set(rows.values())
    assert not city.joins.asked


def test_a_held_join_cannot_lose_the_area_that_turned_into_quarters(city):
    rows, whole = joined_city(city)
    home = cells()[5]
    children = written(city.store, [Cell.of(k) for k in below(home.ident)], first=77)
    # The new offer fits, the previous join no longer does. Splitting
    # the held join into surviving parts alone would lose home entirely.
    current = dict(list(rows.items())[:4]) | children
    room = sum(r.weight for r in current.values())
    assert room < whole.weight
    city.joins.gate.clear = lambda *a: False
    catalog, state = city.publish(current, room=room)
    assert set(children) <= state.active.keys()
    assert set(current) == state.active.keys()
    assert sum(r.weight for r in catalog) <= room
