"""Texture detail, material isolation and resource bounds without provider data."""
import io
import struct

import numpy as np
import pytest

pytest.importorskip("PIL", minversion="13")
from PIL import Image

from autoortho.photogrammetry import scenery
from autoortho.photogrammetry.rocktree import MAX_PARTS, Piece


def patch(image, points):
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=98, subsampling=0)
    return Piece(np.zeros((3, 3)), np.array(points, np.float32), np.array([[0, 1, 2]]),
                 buf.getvalue())


def read_mip(data, level):
    size = struct.unpack_from("<I", data, 12)[0]
    offset = 128 + sum(8 * max(1, size >> (i+2))**2 for i in range(level))
    n = size >> level
    length = 8 * max(1, n // 4)**2
    header = bytearray(data[:128])
    struct.pack_into("<IIII", header, 12, n, n, length, 0)
    struct.pack_into("<I", header, 28, 1)
    with Image.open(io.BytesIO(header + data[offset:offset+length])) as im:
        return np.asarray(im)


@pytest.mark.parametrize("mode", ["RGB", "L", "CMYK"])
@pytest.mark.parametrize("w,h,left,top,right,bottom", [
    (29, 15, 8, 8, 23, 31), (7, 21, 9, 0, 0, 11), (1, 1, 0, 7, 25, 0),
    (13, 16, 0, 0, 0, 0), (1, 5, 8, 8, 501, 17),
])
def test_chart_edges_and_corners_match_padded_pixels(mode, w, h, left, top, right, bottom):
    image = Image.frombytes(mode, (w, h), np.random.default_rng(139).bytes(w*h*len(mode)))
    pad = np.pad(np.asarray(image.convert("RGB")),
                 ((top, bottom), (left, right), (0, 0)), mode="edge")
    width, height = w+left+right, h+top+bottom
    atlas = Image.new("RGB", (width+12, height+10), (132, 0, 161))
    expected = atlas.copy()
    expected.paste(Image.fromarray(pad), (3, 7))
    scenery._paste_chart(atlas, image, 3, 7, width, height, left, top)
    assert atlas.tobytes() == expected.tobytes()


def test_day_mips_match_box_rounding_and_share_the_opaque_top_level(monkeypatch):
    from autoortho.photogrammetry import bc1
    image = Image.frombytes("RGB", (512, 512), np.random.default_rng(11).bytes(512*512*3))
    seen, shared = [], []
    monkeypatch.setattr(bc1, "_encoder", lambda: object())
    monkeypatch.setattr(bc1, "_compress", lambda _, raw, *args: seen.append(raw))
    monkeypatch.setattr(bc1, "_portable", lambda im, n: seen.append(im.tobytes()) or bytes(n))
    bc1.dds_bc1(image, rgba_out=shared)
    assert shared == [seen[0]]
    for i in range(10):
        assert seen[i] == image.convert("RGBA").tobytes()
        if image.width > 1:
            image = image.resize((image.width//2, image.height//2), Image.Resampling.BOX)
    assert len(seen) == 10


def test_day_mips_reuse_packed_pixels_without_changing_any_level(monkeypatch):
    from autoortho.photogrammetry import bc1, native
    if not hasattr(native.engine(), "ao_mesh_half_v1") or bc1._encoder() is None:
        pytest.skip("Build the mesh helper and BC1 encoder")
    # Nonopaque padding in an RGB image must never leak into the lighting pass.
    image = Image.new("RGB", (256, 256), (15, 31, 254, 0))
    pixels = np.random.default_rng(5).bytes(245*253*3)
    image.paste(Image.frombytes("RGB", (245, 253), pixels), (3, 1))
    with monkeypatch.context() as m:
        m.setattr(native, "engine", lambda: None)
        expected = bc1.dds_bc1(image)
    shared = []
    monkeypatch.setattr(Image.Image, "reduce", lambda *a: pytest.fail("Rebuilt a packed mip"))
    assert bc1.dds_bc1(image, rgba_out=shared) == expected
    assert shared == [image.convert("RGBA").tobytes()]


def test_cropped_materials_keep_their_coordinates_and_native_detail():
    # Two quarter-width charts fit at native resolution. A square grid
    # would have shrunk each full source to 240 px before sampling.
    row, col = np.indices((384, 512))
    rgb = np.stack([col//2, row//2, np.full_like(row, 52)], axis=-1).astype("uint8")
    first = patch(Image.fromarray(rgb), [[.04, .04], [.24, .9], [.24, .04]])
    second = patch(Image.fromarray(255-rgb), [[.72, .1], [.94, .1], [.84, .85]])
    parts = [first, second]
    original = np.vstack([p.uv for p in parts])
    atlas, uv = scenery.atlas(parts, 512)
    assert atlas.size == (512, 512)
    x, y = ((uv*[1, -1]+[0, 1]) * 512).T
    assert x[2]-x[0] == pytest.approx(.2*512, abs=.01)
    assert y[1]-y[0] == pytest.approx(.86*384, abs=.01)
    pixels = np.asarray(atlas)[y.astype(int), x.astype(int)].astype(float)
    expected = np.c_[original[:, 0]*256, original[:, 1]*192, np.full(6, 52)]
    expected[3:] = 255-expected[3:]
    np.testing.assert_allclose(pixels, expected, atol=4)
    np.testing.assert_array_equal(np.vstack([p.uv for p in parts]), original)
    assert np.all((uv > 0) & (uv < 1))


@pytest.mark.parametrize("limit", [512, 1024, 2048])
def test_contrasting_charts_and_odd_dimensions_across_mips(limit):
    colors = [(254, 4, 3), (3, 245, 14), (10, 9, 245)]
    parts = [patch(Image.new("RGB", (513, 255), color),
                   [[-.001, .05], [.27, 1.01], [.27, .05]]) for color in colors]
    atlas, uv = scenery.atlas(parts, limit)
    data = scenery.dds_bc1(atlas)
    assert len(data) == 128 + sum(8*max(1, (limit >> i)//4)**2 for i in range(limit.bit_length()))
    assert scenery.BC1_SIDES[len(data)] == limit
    for level in range(3):
        image = read_mip(data, level)
        x, y = ((uv*[1, -1]+[0, 1]) * len(image)).astype(int).T
        np.testing.assert_allclose(image[y, x, :3], np.repeat(colors, 3, axis=0), atol=9)
        assert (image[:, :, 3] == 255).all()


def test_no_dark_shelf_gaps_in_distant_mips():
    image = Image.new("RGB", (512, 512), (177, 177, 177))
    parts = [patch(image, [[.12, .12], [.22, .45], [.28, .88]]),
             patch(image, [[0., .05], [1., .05], [.4, .16]])]
    data = scenery.dds_bc1(scenery.atlas(parts, 512)[0])
    for level in range(10):
        np.testing.assert_allclose(read_mip(data, level)[:, :, :3], 177, atol=4)


def test_dense_grid_fallback_and_early_cancellation():
    part = patch(Image.new("RGB", (384, 384), (20, 230, 40)), [[0, 0], [1, 0], [1, 1]])
    atlas, uv = scenery.atlas([part]*4, 512)
    assert atlas.size == (512, 512)
    np.testing.assert_allclose(uv[:3]*512, [[8, 504], [248, 504], [248, 264]])

    def cancel():
        raise InterruptedError

    with pytest.raises(InterruptedError):
        scenery.atlas([part]*MAX_PARTS, 512, cancel)
    with pytest.raises(ValueError, match="Atlas limits"):
        scenery.atlas([part]*(MAX_PARTS+1), 2048)


def test_shelves_do_not_overlap_or_exceed_the_texture_budget():
    rng = np.random.default_rng(91)
    for count in (2, 11, 37, 64, MAX_PARTS):
        for size in (512, 1024, 2048):
            step = size // int(np.ceil(np.sqrt(count)))
            charts = [(512, (0, 0, int(w), int(h))) for w, h in rng.integers(2, 350, (count, 2))]
            positions = scenery._layout(charts, size, step-16)
            if step-16 >= 512:
                assert positions is None  # the grid already preserves the full source
                continue
            assert positions
            occupancy = np.zeros((size//16, size//16), np.uint8)
            for x, y, width, height, w, h in positions:
                assert min(width-w, height-h) >= 16
                assert x+width <= size and y+height <= size
                assert not any(v%16 for v in (x, y, width, height))
                occupancy[y//16:(y+height)//16, x//16:(x+width)//16] += 1
            assert np.all(occupancy == 1)


@pytest.mark.parametrize("count", [2, 3, 10, 37])
def test_regular_grid_fills_partial_rows_and_remainders(count):
    # Full-square charts cannot be improved by cropping. Padding must
    # still cover every pixel or coarse mips blend the edge with black.
    part = patch(Image.new("RGB", (512, 512), (177,)*3), [[0., 0.], [1., 0.], [1., 1.]])
    atlas, uv = scenery.atlas([part]*count, 512)
    assert np.asarray(atlas).min() >= 176
    assert np.all((uv > 0) & (uv < 1))
    dds = scenery.dds_bc1(atlas)
    for level in range(10):
        np.testing.assert_allclose(read_mip(dds, level)[:, :, :3], 177, atol=4)


def _facades():
    # 37 materials was the median in the detailed MMMX cells. Use synthetic
    # contrast and colour ramps to make downsampling and UV drift measurable.
    rng = np.random.default_rng(81)
    spans = [(.44, .96), (.96, .35), (.55, .78), (.2, .46), (.82, .43)]
    for i in range(37):
        w, h = [(256, 512), (256, 256), (256, 256), (512, 512)][i % 4]
        y, x = np.mgrid[:h, :w]
        pattern = (np.sin(x/2.3)*np.sin(y/3)+1)/2
        light = 40 + 80*((x//4 + y//4) % 2) + 40*pattern
        rgb = np.stack((light+x/w*70, light+y/h*65, light+40), axis=2).astype(np.uint8)
        stream = io.BytesIO()
        Image.fromarray(rgb).save(stream, "JPEG", quality=96, subsampling=0)
        span = np.array(spans[i % len(spans)])
        uv = ((1-span)*rng.random((1, 2)) + span*rng.random((129, 2))).astype(np.float32)
        yield Piece(np.zeros((len(uv), 3), np.float32), uv, np.arange(len(uv)).reshape(-1, 3),
                    stream.getvalue())


def _bilinear(rgb, uv):
    h, w = rgb.shape[:2]
    xy = np.clip(uv * [w, h] - .5, [0, 0], [w-1, h-1])
    origin = np.minimum(xy.astype(int), [w-2, h-2])
    x, y = origin.T
    a, b = (xy-origin).T[:, :, None]
    return ((1-a)*((1-b)*rgb[y, x] + b*rgb[y+1, x]) +
            a*((1-b)*rgb[y, x+1] + b*rgb[y+1, x+1]))


def test_facade_samples_survive_packing_and_bc1_compression():
    parts = list(_facades())
    reference = []
    for part in parts:
        with Image.open(io.BytesIO(part.jpeg)) as src:
            reference.append(_bilinear(np.asarray(src), part.uv))
    for side, threshold in ((1024, 17.), (2048, 9.)):
        atlas, uv = scenery.atlas(parts, side)
        pixels = read_mip(scenery.dds_bc1(atlas), 0)[:, :, :3]
        error = _bilinear(pixels, uv*[1, -1]+[0, 1]) - np.vstack(reference)
        assert error.shape == (4773, 3)
        # Baseline regular grid had errors of 26.14 and 12.01 respectively.
        # Leave headroom for variation in JPEG implementations across hosts.
        assert np.sqrt(np.mean(error**2)) < threshold
        assert np.max(np.abs(np.mean(error, axis=0))) < 1.5


def test_refinement_preserves_base_sampling_and_uses_free_child_space():
    points = [(0., 0.), (1., 0.), (0., 1.)]
    original = patch(Image.new("RGB", (256, 256), "red"), points)
    child = patch(Image.new("RGB", (496, 496), "blue"), points)
    image, uv = scenery.atlas([original]*15 + [child]*4, 2048, added=4, base_count=16)
    assert image.size == (2048, 2048)
    spans = np.ptp(uv.reshape(-1, 3, 2), axis=1)*2048
    np.testing.assert_allclose(spans[:15], 256)
    np.testing.assert_allclose(spans[15:], 496)


def test_refinement_cannot_shrink_dense_base_to_make_room():
    full = patch(Image.new("RGB", (512, 512), "blue"), [(0., 0.), (1., 0.), (0., 1.)])
    with pytest.raises(scenery.Unavailable, match="reduce base texture detail"):
        scenery.atlas([full]*19, 2048, added=4, base_count=16)


@pytest.mark.parametrize("order", ["height", "long", "short"])
def test_partition_guillotine_cuts_cover_no_more_or_less_than_the_atlas(order):
    # A full range of tall and wide UV spans, partial rows and near misses.
    rng = np.random.default_rng(81317)
    accepted = turned = declined = 0
    for n in (1, 4, 23, 47, 56, 60, 96):
        for _ in range(50):
            upper = int(rng.integers(110, 610))
            rects = [(int(h), int(w), i) for i, (h, w) in enumerate(rng.integers(4, upper, (n, 2)))]
            placed = scenery._partition(rects, 2048, order=order)
            if placed is None:
                declined += 1
                continue
            accepted += 1
            count = np.zeros((128, 128), np.int16)
            assert scenery._partition(rects, 2048, order=order) == placed
            for i, (x, y, a, b, w, h, orientation) in enumerate(placed):
                assert (h, w, i) == rects[i]
                if orientation:
                    w, h = h, w
                    turned += 1
                assert min(a-w, b-h) >= 16 and x+a <= 2048 and y+b <= 2048
                assert not any(k%16 for k in (x, y, a, b))
                count[y//16:(y+b)//16, x//16:(x+a)//16] += 1
            assert count.min() == count.max() == 1
    assert accepted > 100 and turned > 30 and declined > 10


def test_transposed_texture_preserves_directions_uv_and_bc1(monkeypatch):
    y, x = np.indices((480, 256))
    rgb = np.stack([x, y//2, np.full_like(x, 101)], axis=2).astype("uint8")
    original = patch(Image.fromarray(rgb), [[.05, .04], [.94, .92], [.94, .04]])
    original.level = 21
    # Force the alternative placement without changing the chart extents.
    def place(charts, size, *_):
        assert size == 2048
        _, (l, t, r, b) = charts[0]
        return [[0, 0, size//2, size, r-l, b-t, True],
                [size//2, 0, size//2, size, r-l, b-t, False]]
    monkeypatch.setattr(scenery, "_deep_layout", place)
    bitmap, uv = scenery.atlas([original, original], 2048, added=1, deep=1, base_count=1)
    dds = scenery.dds_bc1(bitmap)
    expected = np.tile(original.uv*[256, 240], (2, 1))
    for level in range(3):
        image = read_mip(dds, level)
        ix, iy = ((uv*[1., -1.]+[0., 1.])*len(image)).astype(int).T
        np.testing.assert_allclose(image[iy, ix, :2], expected, atol=11)


def test_closeup_can_fit_in_a_dense_two_k_atlas_without_reducing_parent_density():
    # Generated mix of full panels, narrow strips, walls, and cropped remnants.
    def chart(w, h, full):
        return (full, (0, 0, w, h))
    charts = ([chart(256, 512, 512)]*14 + [chart(256, k, 512) for k in (330, 346, 443, 504, 482)] +
              [chart(256, k, 256) for k in (26, 140, 113, 92, 55, 160, 243, 247, 151, 181, 124, 229, 121, 48, 124)] +
              [chart(256, 512, 512)]*4 + [chart(256, k, 256) for k in (239, 160, 107, 107, 31)] +
              [chart(512, 512, 512)]*3 + [chart(512, 512, 512)]*2 + [chart(456, 432, 512),
              chart(140, 32, 512), chart(226, 21, 256)] + [chart(512, 512, 512)] +
              [chart(256, 512, 512)]*3 + [chart(256, k, 256) for k in (78, 100, 94, 125, 179)])
    assert len(charts) == 60
    pos = scenery._deep_layout(charts, 2048, 325, 26, 14, 9)
    assert pos
    for i, ((source, (_, _, w, h)), box) in enumerate(zip(charts, pos)):
        target = 325 if i < 46 else 512 if i < 51 else 320
        assert min(box[4]/w, box[5]/h) >= min(1., target/source)
    assert scenery._deep_layout([chart(512, 512, 512)]*60, 2048, 325, 26, 14, 9) is None


@pytest.mark.parametrize("turned", [False, True])
def test_shelf_slack_respects_orientation_directions_and_guards(turned):
    rng = np.random.default_rng(203)
    enlarged = 0
    for sx, sy, scale, dx, dy in rng.integers(1, 512, (300, 5)):
        w, h = (sx*scale+511)//512, (sy*scale+511)//512
        width, height = w+16+dx, h+16+dy
        a, b = (height, width) if turned else (width, height)
        u, v = scenery._fill_chart(a, b, w, h, sx, sy, turned)
        assert w <= u <= sx and h <= v <= sy
        assert width-u >= 16 and height-v >= 16
        assert abs(u*sy-v*sx) < max(sx, sy)  # less than one texel of rounding
        enlarged += int(u*h > w*h)
    assert enlarged > 100


@pytest.mark.parametrize("side", [32, 64, 512, 1024, 2048])
def test_opaque_bc1_contract_matches_portable_chain(monkeypatch, side):
    from autoortho.photogrammetry import bc1
    image = Image.new("RGB", (side, side), (191, 87, 14))
    encoded = bc1.dds_bc1(image)
    monkeypatch.setattr(bc1, "_encoder", lambda: None)
    portable = bc1.dds_bc1(image)
    assert len(encoded) == len(portable)
    assert encoded[:128] == portable[:128]
    assert encoded[-184:] == portable[-184:]  # portable 16, 8, 4, 2, 1
    assert encoded[:4] == b"DDS " and encoded[84:88] == b"DXT1"
    assert struct.unpack_from("<I", encoded, 28)[0] == side.bit_length()
    if side >= 512:
        assert scenery.BC1_SIDES[len(encoded)] == side
    for source in (encoded, portable):
        for level in range(side.bit_length()):
            pixels = read_mip(source, level)
            assert pixels.shape[:2] == (side >> level,)*2
            assert np.all(pixels[:, :, 3] == 255)
            np.testing.assert_allclose(pixels[0, 0, :3], (191, 87, 14), atol=8)


@pytest.mark.parametrize("platform,library", [
    ("win32", "windows/ispc_texcomp.dll"),
    ("linux", "linux/libispc_texcomp.so"),
    ("darwin", "macos/libispc_texcomp.dylib"),
])
def test_frozen_photo_worker_uses_bundled_encoder(monkeypatch, tmp_path, platform, library):
    from types import SimpleNamespace
    from autoortho.photogrammetry import bc1
    encoder = SimpleNamespace()
    calls = []

    def load(path):
        calls.append(path)
        return SimpleNamespace(CompressBlocksBC1=encoder)

    monkeypatch.setattr(bc1, "sys", SimpleNamespace(platform=platform, frozen=True,
                                                    _MEIPASS=str(tmp_path)))
    monkeypatch.setattr(bc1, "__file__", str(tmp_path/"photogrammetry"/"bc1.py"))
    monkeypatch.setattr(bc1.ctypes, "CDLL", load)
    bc1._encoder.cache_clear()
    try:
        assert bc1._encoder() is bc1._encoder() is encoder
        assert calls == [str(tmp_path/"autoortho"/"lib"/library)]
    finally:
        bc1._encoder.cache_clear()


def test_bc1_unavailable_library_falls_back_without_loading_mount(monkeypatch):
    from autoortho.photogrammetry import bc1
    calls = []

    def unavailable(path):
        calls.append(path)
        raise OSError("no native encoder")

    bc1._encoder.cache_clear()
    try:
        monkeypatch.setattr(bc1.ctypes, "CDLL", unavailable)
        image = Image.new("RGB", (64, 64), "blue")
        for _ in range(2):
            assert tuple(read_mip(bc1.dds_bc1(image), 0)[0, 0]) == (0, 0, 255, 255)
        assert len(calls) <= 1
    finally:
        bc1._encoder.cache_clear()


@pytest.mark.parametrize("size", [(0, 0), (32, 16), (44, 44), (4096, 4096)])
def test_invalid_atlas_never_reaches_native_encoder(size):
    from types import SimpleNamespace
    with pytest.raises(ValueError):
        scenery.dds_bc1(SimpleNamespace(width=size[0], height=size[1]))


@pytest.mark.parametrize("dims", [
    [(111, 81), (147, 397), (141, 412), (40, 37), (359, 506), (433, 363),
     (238, 378), (34, 393), (380, 370), (392, 447), (349, 430)],
    [(454, 445), (440, 46), (158, 262), (506, 149), (48, 277),
     (399, 457), (418, 322), (183, 294), (423, 264)],
])
def test_tighter_material_layout_preserves_every_chart_and_mip_gutter(dims):
    charts = [(512, (0, 0, w, h)) for w, h in dims]
    shelves = scenery._layout(charts, 1024, 1024//int(np.ceil(np.sqrt(len(charts))))-16)
    packed = scenery._denser_layout(charts, 1024, shelves)
    assert packed is not shelves and any(p[6] for p in packed)
    cover = np.zeros((64, 64), np.int16)
    before = after = 0
    for (w, h), box, p in zip(dims, shelves, packed):
        x, y, width, height, cw, ch, rotated = p
        assert all(n%16 == 0 for n in p[:4])
        cover[y//16:(y+height)//16, x//16:(x+width)//16] += 1
        old = scenery._fill_chart(*box[2:6], w, h, False)
        new = scenery._fill_chart(width, height, cw, ch, w, h, rotated)
        assert old[0] <= new[0] <= w and old[1] <= new[1] <= h
        assert new[int(rotated)]+16 <= width and new[1-int(rotated)]+16 <= height
        before += old[0]*old[1]
        after += new[0]*new[1]
    assert cover.min() == cover.max() == 1 and after >= before*1.02
    assert scenery._denser_layout(charts, 512, shelves) is shelves
    assert scenery._denser_layout(charts, 1024, None) is None


@pytest.mark.parametrize("deep,fine", [(0, 0), (4, 0), (4, 4)])
def test_finer_group_can_reach_native_without_taking_room_from_its_neighbours(deep, fine):
    sizes = [(512, 512), (512, 256), (496, 512), (350, 512), (256, 256), (256, 128)]
    charts = [(512, (0, 0, *sizes[i%6])) for i in range(21)]
    shelves = scenery._layout(charts, 2048, 2048//5-16)
    normal = scenery._denser_layout(charts, 2048, shelves)
    final = scenery._denser_layout(charts, 2048, shelves, added=4, deep=deep, fine=fine)
    assert normal != final
    cover = np.zeros((128, 128), np.int16)
    for i, (a, b) in enumerate(zip(normal, final)):
        w, h = sizes[i%6]
        cw, ch = scenery._fill_chart(*a[2:6], w, h, len(a) > 6 and a[6])
        x, y, width, height, pw, ph, turned = b
        nw, nh = scenery._fill_chart(width, height, pw, ph, w, h, turned)
        assert cw <= nw <= w and ch <= nh <= h
        if i >= len(charts)-4:
            assert (nw, nh) == (w, h)
        assert x+width <= 2048 and y+height <= 2048
        if turned:
            nw, nh = nh, nw
        assert width-nw >= 16 and height-nh >= 16
        cover[y//16:(y+height)//16, x//16:(x+width)//16] += 1
    assert cover.min() == cover.max() == 1


def test_dense_l20_uses_other_shelf_direction_without_resizing_parents():
    charts = ([(512, (0, 0, 256, 512))]*15 + [(256, (0, 0, 256, 161))]*18
              + [(512, (0, 0, 512, 512))]*10)
    assert scenery._pack_charts(charts, 2048, 325, added=10, child_side=325,
                                deep=3, leaf_side=512) is None
    placed = scenery._deep_layout(charts, 2048, 325, 10, 3)
    assert placed and len(placed) == len(charts)
    for i, (p, (side, (_, _, w, h))) in enumerate(zip(placed, charts)):
        assert min(p[4]/w, p[5]/h) >= min(1., (512 if i >= 40 else 325)/side)
        assert p[0]+p[2] <= 2048 and p[1]+p[3] <= 2048


def test_street_packing_protects_base_focal_leaves_and_closeups():
    rng = np.random.default_rng(2307)
    fitted = crowded = rejected = 0
    for _ in range(60):
        n = int(rng.integers(25, 66))
        base = 2048//int(np.ceil(np.sqrt(n-20)))-16
        fine = int(rng.integers(0, 10))
        deep = 6+fine
        heavy = [(512, (0, 0, 512, 512))]*int(rng.integers(2, 18))
        charts = [(512, (0, 0, int(w), int(h))) for w, h in rng.integers(64, 513, (n-len(heavy), 2))]
        charts.extend(heavy)
        side = {n-deep, n-deep+2}
        placed = scenery._street_layout(charts, 2048, base, deep, fine, side)
        if placed is None:
            rejected += 1
            continue
        fitted += 1
        for i, (_, _, _, _, x, y, _) in enumerate(placed):
            src, (_, _, w, h) = charts[i]
            floor = base if i < n-deep else 448 if i >= n-fine else 320 if i in side else 512
            assert min(x/w, y/h) >= min(1., floor/src)
            assert x <= w and y <= h
            if i in side and (x < w or y < h):
                crowded += 1
    assert fitted and rejected and crowded


def test_full_l20_and_base_can_share_a_crowded_l19_atlas():
    charts = ([(512, (0, 0, 256, 512))]*6 + [(256, (0, 0, 256, 184))]*16
              + [(512, (0, 0, 512, 512))]*13)
    for partition, transpose in [(False, False), (False, True), (True, False)]:
        assert scenery._pack_charts(charts, 2048, 393, added=13, child_side=393, deep=2,
                                    leaf_side=512, partition=partition, transpose=transpose) is None
    positions = scenery._deep_layout(charts, 2048, 393, 13, 2)
    assert positions
    for i, (rect, (source, (_, _, w, h))) in enumerate(zip(positions, charts)):
        target = 393 if i < 22 else 512 if i >= len(charts)-2 else 393*7/8
        assert min(rect[4]/w, rect[5]/h) >= min(1., target/source)


def test_crowded_first_l20_pass_spends_texels_on_raised_walls_first():
    import random
    rng = random.Random(10)
    charts = [(rng.choice((256, 512)), (0, 0, 256, rng.choice((128, 192, 224, 256)))) for _ in range(22)]
    charts += [(512, (0, 0, rng.choice((256, 512)), 512)) for _ in range(20)]
    charts += [(512, (0, 0, 512, 512))]*4
    assert scenery._deep_layout(charts, 2048, 393, 24, 4) is None
    placement = scenery._street_layout(charts, 2048, 393, 4, 0, {42, 43}, promoted=24)
    assert placement and placement[42][4] == 384
    occupied = np.zeros((128, 128), dtype=bool)
    for i, (x, y, w, h, a, b, turned) in enumerate(placement):
        source, (_, _, u, v) = charts[i]
        required = 393 if i < 22 else 352 if i < 42 else 384 if i < 44 else 512
        assert min(a/u, b/v) >= min(1., required/source)
        assert w >= (b if turned else a)+16 and h >= (a if turned else b)+16
        assert not ((x|y|w|h) & 15) and 0 <= x < x+w <= 2048 and 0 <= y < y+h <= 2048
        region = occupied[y//16:(y+h)//16, x//16:(x+w)//16]
        assert not region.any()
        region[:] = True
    assert occupied.all()
