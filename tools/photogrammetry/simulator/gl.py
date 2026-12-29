"""Small OpenGL 3.3 binding for the PySide6 context already shipped with AutoOrtho."""
from collections import deque
import ctypes as c

from PySide6.QtGui import QGuiApplication, QOffscreenSurface, QOpenGLContext, QSurface, QSurfaceFormat


U, I, F, B, P = c.c_uint, c.c_int, c.c_float, c.c_ubyte, c.c_void_p
A = c.POINTER(U)
RGBA, RGBA8, BYTE, FLOAT = 0x1908, 0x8058, 0x1401, 0x1406
TEX, ARRAY, ELEMENT, STATIC = 0x0DE1, 0x8892, 0x8893, 0x88E4
FBO, COLOR0, DEPTH, RBO = 0x8D40, 0x8CE0, 0x8D00, 0x8D41
COLOR_BIT, DEPTH_BIT, CULL, DEPTH_TEST = 0x4000, 0x0100, 0x0B44, 0x0B71
LINEAR, CLAMP, FILTER, MIN_FILTER = 0x2601, 0x812F, 0x2800, 0x2801
TIME_ELAPSED, RESULT, AVAILABLE = 0x88BF, 0x8866, 0x8867


def context(window=None):
    app = QGuiApplication.instance() or QGuiApplication(["Photo Lab"])
    fmt = QSurfaceFormat()
    fmt.setVersion(3, 3)
    fmt.setProfile(QSurfaceFormat.CoreProfile)
    fmt.setSwapInterval(0)
    fmt.setDepthBufferSize(24)
    ctx = QOpenGLContext()
    ctx.setFormat(fmt)
    if not ctx.create() or ctx.isOpenGLES():
        raise RuntimeError("Desktop OpenGL 3.3 required. Use --logic-only for CPU tests.")
    surface = window or QOffscreenSurface()
    if window:
        window.setSurfaceType(QSurface.OpenGLSurface)
    surface.setFormat(ctx.format())
    surface.create()
    if not ctx.makeCurrent(surface):
        raise RuntimeError("Could not make OpenGL context current")
    return app, ctx, surface


class GL:
    def __init__(self, ctx):
        def bind(name, out, *args):
            ptr = ctx.getProcAddress(("gl"+name).encode())
            if not ptr:
                raise RuntimeError(f"Missing OpenGL entry point gl{name}")
            setattr(self, name, c.CFUNCTYPE(out, *args)(int(ptr)))

        for key in ("Textures", "Buffers", "VertexArrays", "Framebuffers", "Renderbuffers", "Queries"):
            bind("Gen"+key, None, I, A)
            bind("Delete"+key, None, I, A)
        bind("GetString", c.c_char_p, U)
        bind("GetError", U)
        bind("GetFloatv", None, U, c.POINTER(F))
        bind("GetRenderbufferParameteriv", None, U, U, c.POINTER(I))
        bind("GetQueryiv", None, U, U, c.POINTER(I))
        bind("BeginQuery", None, U, U)
        bind("EndQuery", None, U)
        bind("GetQueryObjectuiv", None, U, U, A)
        bind("GetQueryObjectui64v", None, U, U, c.POINTER(c.c_uint64))
        bind("Clear", None, U)
        bind("ClearColor", None, F, F, F, F)
        bind("ClearBufferfv", None, U, I, c.POINTER(F))
        bind("Enable", None, U)
        bind("Disable", None, U)
        bind("FrontFace", None, U)
        bind("CullFace", None, U)
        bind("DepthFunc", None, U)
        bind("DepthMask", None, B)
        bind("Viewport", None, I, I, I, I)
        bind("UseProgram", None, U)
        bind("CreateProgram", U)
        bind("CreateShader", U, U)
        bind("ShaderSource", None, U, I, c.POINTER(c.c_char_p), P)
        bind("CompileShader", None, U)
        bind("AttachShader", None, U, U)
        bind("LinkProgram", None, U)
        for key in ("Shader", "Program"):
            bind("Get"+key+"iv", None, U, U, c.POINTER(I))
            bind("Get"+key+"InfoLog", None, U, I, P, P)
            bind("Delete"+key, None, U)
        bind("GetUniformLocation", I, U, c.c_char_p)
        bind("UniformMatrix4fv", None, I, I, B, P)
        bind("Uniform1i", None, I, I)
        bind("Uniform1f", None, I, F)
        bind("Uniform3f", None, I, F, F, F)
        bind("Uniform4f", None, I, F, F, F, F)
        bind("BindBuffer", None, U, U)
        bind("BufferData", None, U, c.c_ssize_t, P, U)
        bind("BindVertexArray", None, U)
        bind("EnableVertexAttribArray", None, U)
        bind("VertexAttribPointer", None, U, I, U, B, I, P)
        bind("DrawElements", None, U, I, U, P)
        bind("ActiveTexture", None, U)
        bind("BindTexture", None, U, U)
        bind("TexParameteri", None, U, U, I)
        bind("TexParameterf", None, U, U, F)
        bind("TexImage2D", None, U, I, I, I, I, I, U, U, P)
        bind("GenerateMipmap", None, U)
        bind("CompressedTexImage2D", None, U, I, U, I, I, I, I, P)
        bind("BindFramebuffer", None, U, U)
        bind("BindRenderbuffer", None, U, U)
        bind("RenderbufferStorage", None, U, U, I, I)
        bind("RenderbufferStorageMultisample", None, U, I, U, I, I)
        bind("FramebufferTexture2D", None, U, U, U, U, I)
        bind("FramebufferRenderbuffer", None, U, U, U, U)
        bind("CheckFramebufferStatus", U, U)
        bind("DrawBuffers", None, I, A)
        bind("ReadBuffer", None, U)
        bind("ReadPixels", None, I, I, I, I, U, U, P)
        bind("BlitFramebuffer", None, *([I]*8), U, U)
        bind("Flush", None)
        bind("Finish", None)
        self.gpu = self.GetString(0x1f01).decode()
        self.version = self.GetString(0x1f02).decode()
        self.anisotropy = F(1.)
        if ctx.hasExtension(b"GL_EXT_texture_filter_anisotropic"):
            self.GetFloatv(0x84ff, c.byref(self.anisotropy))
        if not ctx.hasExtension(b"GL_EXT_texture_compression_s3tc"):
            raise RuntimeError("Native BC1 sampling is unavailable. Use --logic-only.")
        self.check()

    def alloc(self, kind):
        val = U()
        getattr(self, "Gen"+kind)(1, c.byref(val))
        return val.value

    def free(self, kind, *ids):
        getattr(self, "Delete"+kind)(len(ids), (U*len(ids))(*ids))

    def check(self):
        error = self.GetError()
        if error:
            raise RuntimeError(f"OpenGL failure 0x{error:04x}")

    def program(self, vs, fs):
        program = self.CreateProgram()

        def checked(key, obj, prop):
            ok = I()
            getattr(self, "Get"+key+"iv")(obj, prop, c.byref(ok))
            if not ok.value:
                log = c.create_string_buffer(4096)
                getattr(self, "Get"+key+"InfoLog")(obj, len(log), None, log)
                raise RuntimeError(log.value.decode(errors="replace"))

        for stage, src in ((0x8B31, vs), (0x8B30, fs)):
            shader = self.CreateShader(stage)
            self.ShaderSource(shader, 1, c.byref(c.c_char_p(src.encode())), None)
            self.CompileShader(shader)
            checked("Shader", shader, 0x8B81)
            self.AttachShader(program, shader)
            self.DeleteShader(shader)
        self.LinkProgram(program)
        checked("Program", program, 0x8B82)
        return program


class Timers:
    """Bounded asynchronous elapsed queries. Never call Finish on the flight loop."""
    def __init__(self, gl):
        self.gl = gl
        self.pool = []
        self.pending = deque()
        self.open = None
        self.dropped = 0
        bits = I()
        gl.GetQueryiv(TIME_ELAPSED, 0x8864, c.byref(bits))
        self.bits = bits.value

    def begin(self, row, field):
        if not self.bits or len(self.pending) >= 96:
            self.dropped += 1
            return
        q = self.pool.pop() if self.pool else self.gl.alloc("Queries")
        self.gl.BeginQuery(TIME_ELAPSED, q)
        self.open = (q, row, field)

    def end(self):
        if self.open:
            self.gl.EndQuery(TIME_ELAPSED)
            self.pending.append(self.open)
            self.open = None

    def collect(self, wait=False):
        while self.pending:
            q, row, field = self.pending[0]
            if not wait:
                ready = U()
                self.gl.GetQueryObjectuiv(q, AVAILABLE, c.byref(ready))
                if not ready.value:
                    break
            elapsed = c.c_uint64()
            self.gl.GetQueryObjectui64v(q, RESULT, c.byref(elapsed))
            row[field] = round(elapsed.value/1e6, 6)
            self.pending.popleft()
            self.pool.append(q)

    def close(self):
        self.collect(wait=True)
        self.gl.free("Queries", *self.pool)
