"""Render only the current XPLM instances. No directory scan or implicit LOD substitution."""
import ctypes as ct
import time

import numpy as np

from . import geometry, shaders
from .mesh import mips
from .gl import (ARRAY, BYTE, CLAMP, COLOR0, COLOR_BIT, CULL, DEPTH, DEPTH_BIT, DEPTH_TEST,
                 ELEMENT, F, FBO, FILTER, FLOAT, GL, LINEAR, MIN_FILTER, RBO, RGBA, RGBA8,
                 STATIC, TEX, Timers, U)


STYLES = ("day", "unlit", "levels", "density", "normals", "dusk", "night", "ambient")


class Geometry:
    def __init__(self, gl, vertices, indices):
        self.gl = gl
        self.vao = gl.alloc("VertexArrays")
        gl.BindVertexArray(self.vao)
        self.vbo, self.ibo = gl.alloc("Buffers"), gl.alloc("Buffers")
        for kind, buf, data in ((ARRAY, self.vbo, vertices), (ELEMENT, self.ibo, indices)):
            gl.BindBuffer(kind, buf)
            gl.BufferData(kind, data.nbytes, data.ctypes.data, STATIC)
        for slot, width, offset in ((0, 3, 0), (1, 3, 12), (2, 2, 24)):
            gl.EnableVertexAttribArray(slot)
            gl.VertexAttribPointer(slot, width, FLOAT, 0, 32, offset)
        gl.BindVertexArray(0)
        self.count = indices.size
        self.tex = self.lit = 0

    def draw(self):
        gl = self.gl
        gl.BindTexture(TEX, self.tex)
        gl.BindVertexArray(self.vao)
        gl.DrawElements(4, self.count, 0x1405, None)

    def close(self):
        self.gl.free("VertexArrays", self.vao)
        self.gl.free("Buffers", self.vbo, self.ibo)
        if self.tex:
            self.gl.free("Textures", self.tex)
        if self.lit:
            self.gl.free("Textures", self.lit)


def texture(gl, aniso=1):
    tex = gl.alloc("Textures")
    gl.BindTexture(TEX, tex)
    gl.TexParameteri(TEX, 0x2802, CLAMP)
    gl.TexParameteri(TEX, 0x2803, CLAMP)
    gl.TexParameteri(TEX, FILTER, LINEAR)
    gl.TexParameteri(TEX, MIN_FILTER, 0x2703)  # trilinear
    if gl.anisotropy.value > 1:
        gl.TexParameterf(TEX, 0x84fe, min(gl.anisotropy.value, aniso))
    return tex


class Renderer:
    def __init__(self, ctx, size, district, satellite=None, style="day", aniso=16, samples=1):
        self.ctx, self.size = ctx, size
        gl = self.gl = GL(ctx)
        self.aniso = min(aniso, gl.anisotropy.value)
        self.style, self.enabled, self.plane = style, True, True
        self.program = gl.program(shaders.VERTEX, shaders.FRAGMENT)
        self.u = {name: gl.GetUniformLocation(self.program, name.encode()) for name in
                  ("placement", "camera", "kind", "style", "handle", "level", "quarter", "midStart", "fineStart", "childStart", "leafStart", "start21", "start22", "eye", "imagery",
                   "image", "lightMap", "lit")}
        self.timers = Timers(gl)
        self.models = {}
        self.fbo = gl.alloc("Framebuffers")
        gl.BindFramebuffer(FBO, self.fbo)
        self.outputs = []
        for i in range(2):
            tex = texture(gl)
            gl.TexParameteri(TEX, MIN_FILTER, LINEAR)
            gl.TexImage2D(TEX, 0, RGBA8, *size, 0, RGBA, BYTE, None)
            gl.FramebufferTexture2D(FBO, COLOR0+i, TEX, tex, 0)
            self.outputs.append(tex)
        self.depth = gl.alloc("Renderbuffers")
        gl.BindRenderbuffer(RBO, self.depth)
        gl.RenderbufferStorage(RBO, 0x81A6, *size)  # DEPTH_COMPONENT24
        gl.FramebufferRenderbuffer(FBO, DEPTH, RBO, self.depth)
        if gl.CheckFramebufferStatus(FBO) != 0x8cd5:
            raise RuntimeError("Incomplete frame buffer")
        self.samples = 1
        self.msaa = 0
        if samples > 1:
            self.msaa = gl.alloc("Framebuffers")
            gl.BindFramebuffer(FBO, self.msaa)
            self.attachments = []
            for point, kind in ((COLOR0, RGBA8), (DEPTH, 0x81A6)):
                buf = gl.alloc("Renderbuffers")
                self.attachments.append(buf)
                gl.BindRenderbuffer(RBO, buf)
                gl.RenderbufferStorageMultisample(RBO, samples, kind, *size)
                gl.FramebufferRenderbuffer(FBO, point, RBO, buf)
            actual = ct.c_int()
            gl.GetRenderbufferParameteriv(RBO, 0x8CAB, ct.byref(actual))
            self.samples = actual.value
            if gl.CheckFramebufferStatus(FBO) != 0x8cd5 or self.samples < 2:
                raise RuntimeError("MSAA unavailable. Run with --samples 1.")
        self.ground = Geometry(gl, *geometry.ground(district, satellite[1] if satellite else None))
        self.aircraft = Geometry(gl, *geometry.aircraft())
        if satellite:
            img = np.ascontiguousarray(satellite[0])
            self.ground.tex = texture(gl, self.aniso)
            gl.TexImage2D(TEX, 0, 0x8051, img.shape[1], img.shape[0], 0, 0x1907, BYTE, img.ctypes.data)
            gl.GenerateMipmap(TEX)
        self.identity = np.eye(4, dtype="f4")
        self.visible = []
        self._active = None
        gl.check()

    def upload(self, ident, m, row):
        gl = self.gl
        low, high = m.vertices[:, :3].min(axis=0), m.vertices[:, :3].max(axis=0)
        gl.ActiveTexture(0x84c0)
        self.timers.begin(row, "upload_gpu_ms")
        item = Geometry(gl, m.vertices, m.indices)
        item.tex = texture(gl, self.aniso)
        data = ct.cast(ct.c_char_p(m.dds), ct.c_void_p).value
        for level, (width, height, offset, length) in enumerate(m.levels):
            gl.CompressedTexImage2D(TEX, level, 0x83F0, width, height, 0, length, data+offset)
        if m.lit:
            item.lit = texture(gl, self.aniso)
            data = ct.cast(ct.c_char_p(m.lit), ct.c_void_p).value
            for level, (width, height, offset, length) in enumerate(
                    mips(m.lit, emissive=True, joined=bool(m.meta.get("joined")))):
                gl.CompressedTexImage2D(TEX, level, 0x83F0, width, height, 0, length, data+offset)
        self.timers.end()
        gl.check()
        item.meta = m.meta
        item.centre = np.array([*((low+high)*.5), 1.], dtype="f4")
        item.radius = np.linalg.norm((high-low)*.5)
        self.models[ident] = item
        self._active = None

    def release(self, ident):
        self.models.pop(ident).close()
        self._active = None

    def matrix(self, name, mat):
        self.gl.UniformMatrix4fv(self.u[name], 1, 1, mat.ctypes.data)

    def select(self, poses, vp):
        if not self.enabled or not poses:
            return []
        if poses is not self._active:
            self._active = poses
            self._items = []
            bounds = []
            for k, pose in poses.items():
                item = self.models[k]
                mat = geometry.model(*pose)
                self._items.append((k, item, mat))
                bounds.append([*(mat @ item.centre), item.radius])
            self._bounds = np.array(bounds, dtype="f4")
        distances = self._bounds[:, :4] @ geometry.planes(vp).T
        return [self._items[i] for i in np.flatnonzero((distances >= -self._bounds[:, 4:]).all(axis=1))]

    def draw(self, host, frame, poses, row, *, diagnostic=False, pixel_centres=False):
        gl = self.gl
        self.timers.collect()
        # The optional material comparison needs colour and model IDs from
        # identical samples. Normal playback keeps its multisample resolve.
        msaa = self.msaa if not pixel_centres else 0
        gl.BindFramebuffer(FBO, msaa or self.fbo)
        gl.Enable(0x809D)
        self._scene(host, frame, poses, row, diagnostic and not msaa)
        if msaa:
            gl.BindFramebuffer(0x8CA9, self.fbo)
            gl.DrawBuffers(1, (U*1)(COLOR0))
            gl.BlitFramebuffer(0, 0, *self.size, 0, 0, *self.size, COLOR_BIT, 0x2600)
            gl.BindFramebuffer(FBO, self.fbo)
            if diagnostic:
                # A multisample resolve would average neighbouring IDs.
                # Re-run the identical geometry at pixel centres into attachment 1.
                self._scene(host, frame, poses, {}, True, ids_only=True)
        gl.Flush()
        gl.check()

    def _scene(self, host, frame, poses, row, diagnostic, ids_only=False):
        gl, u = self.gl, self.u
        gl.Viewport(0, 0, *self.size)
        gl.DrawBuffers(2 if diagnostic else 1, (U*2)(0 if ids_only else COLOR0, COLOR0+1))
        gl.Disable(0x0BE2)  # blending
        gl.Disable(0x0C11)  # scissor
        gl.Disable(0x0BD0)  # dithering would corrupt diagnostic IDs
        gl.Disable(0x8DB9)  # framebuffer sRGB
        gl.Enable(DEPTH_TEST)
        gl.DepthMask(1)
        gl.DepthFunc(0x201)
        gl.Disable(CULL)
        dark = self.style in ("dusk", "night", "ambient")
        sky = (.30, .34, .44) if self.style == "dusk" else (.028, .049, .089)
        gl.ClearColor(*(sky if dark else (.754, .825, .875)), 1.)
        gl.Clear(COLOR_BIT | DEPTH_BIT)
        if diagnostic:
            gl.ClearBufferfv(0x1800, 1, (F*4)())
        gl.ActiveTexture(0x84c0)
        gl.UseProgram(self.program)
        eye = host.local(frame.cam_lat, frame.cam_lon, frame.cam_alt)
        vp = geometry.camera(eye, frame, self.size)
        self.matrix("camera", vp)
        gl.Uniform3f(u["eye"], *eye)
        gl.Uniform1i(u["image"], 0)
        gl.Uniform1i(u["lightMap"], 1)
        gl.Uniform1i(u["style"], STYLES.index(self.style))
        gl.Uniform1i(u["imagery"], int(bool(self.ground.tex)))
        self.matrix("placement", self.identity)
        gl.Uniform1i(u["kind"], 0)
        self.timers.begin(row, "base_gpu_ms")
        self.ground.draw()
        if self.plane:
            gl.Uniform1i(u["kind"], 1)
            self.matrix("placement", geometry.model(*host.local(frame.lat, frame.lon, frame.alt),
                                                   frame.track, frame.climb, frame.bank))
            self.aircraft.draw()
        self.timers.end()
        start = time.perf_counter()
        self.visible = self.select(poses, vp)
        row["submitted"] = len(self.visible)
        row["triangles"] = sum(item.meta["triangles"] for _, item, _ in self.visible)
        if self.visible:
            gl.Uniform1i(u["kind"], 2)
            gl.Enable(CULL)
            gl.FrontFace(0x0900)  # clockwise
            gl.CullFace(0x0405)
            self.timers.begin(row, "photo_gpu_ms")
            for k, item, mat in self.visible:
                if dark:
                    gl.Uniform1i(u["lit"], int(bool(item.lit)))
                    gl.ActiveTexture(0x84c1)
                    gl.BindTexture(TEX, item.lit)
                    gl.ActiveTexture(0x84c0)
                gl.Uniform1i(u["handle"], k)
                gl.Uniform1i(u["level"], item.meta["level"])
                # A quarter has one level. What its parent still covers in it
                # counts as that level too. The test city has no such rest.
                quarter = len(item.meta["grid"]) > 10
                gl.Uniform1i(u["quarter"], int(quarter))
                if item.meta["level"] >= 18:
                    mid, fine = item.meta.get("base_starts") or (0, 0)
                    gl.Uniform1i(u["midStart"], mid)
                    gl.Uniform1i(u["fineStart"], fine)
                if item.meta["level"] > 18 and not quarter:
                    starts = item.meta["detail_starts"] or (-1, -1)
                    child, leaf = starts[:2]
                    gl.Uniform1i(u["start21"], starts[2] if len(starts) > 2 else 2147483647)
                    gl.Uniform1i(u["start22"], starts[3] if len(starts) > 3 else 2147483647)
                    gl.Uniform1i(u["childStart"], child)
                    gl.Uniform1i(u["leafStart"], leaf)
                self.matrix("placement", mat)
                item.draw()
            self.timers.end()
        row["photo_cpu_ms"] = round((time.perf_counter()-start)*1000, 5)
        gl.BindVertexArray(0)
        gl.UseProgram(0)
        gl.Disable(CULL)
        gl.Disable(DEPTH_TEST)
        gl.ReadBuffer(COLOR0)

    def snapshot(self, rgb=True, pixels=True):
        gl = self.gl
        buffers = []
        for i, enabled in enumerate((rgb, pixels)):
            if not enabled:
                buffers.append(None)
                continue
            result = np.empty((self.size[1], self.size[0], 4), dtype="u1")
            gl.ReadBuffer(COLOR0+i)
            gl.ReadPixels(0, 0, *self.size, RGBA, BYTE, result.ctypes.data)
            buffers.append(result[::-1])
        gl.ReadBuffer(COLOR0)
        gl.check()
        return tuple(buffers)

    def blit(self, size):
        gl = self.gl
        gl.BindFramebuffer(0x8CA9, self.ctx.defaultFramebufferObject())
        gl.BlitFramebuffer(0, 0, *self.size, 0, 0, *size, COLOR_BIT, LINEAR)
        gl.BindFramebuffer(FBO, self.ctx.defaultFramebufferObject())

    def close(self):
        self.timers.close()
        for item in [*self.models.values(), self.ground, self.aircraft]:
            item.close()
        self.gl.DeleteProgram(self.program)
        if self.msaa:
            self.gl.free("Framebuffers", self.msaa)
            self.gl.free("Renderbuffers", *self.attachments)
        self.gl.free("Framebuffers", self.fbo)
        self.gl.free("Renderbuffers", self.depth)
        self.gl.free("Textures", *self.outputs)
        self.gl.check()
