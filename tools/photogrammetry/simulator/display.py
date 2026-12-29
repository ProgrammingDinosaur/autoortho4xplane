"""A native viewport with a small, optional overlay. No UI calls in the worker."""
from PySide6.QtCore import Qt, QRect
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QWindow
from PySide6.QtOpenGL import QOpenGLPaintDevice

from .renderer import STYLES


class Window(QWindow):
    def __init__(self, pilot):
        super().__init__()
        self.setTitle("Photo Lab   /   AutoOrtho  ·  XPLM host")
        self.setMinimumWidth(720)
        self.setMinimumHeight(405)
        self.pilot = pilot
        self.mouse = [0., 0.]
        self.drag = None
        self.keys = set()
        self.exit = self.snap = self.help = False
        self.overlay = True
        self.renderer = None
        self.gpu = "—"

    def keyPressEvent(self, event):
        if event.isAutoRepeat():
            return
        key = QKeySequence(event.key()).toString()
        if event.key() == Qt.Key_Shift:
            key = "Shift"
        self.keys.add(key)
        pilot = self.pilot
        if key == "Esc":
            self.exit = True
        elif key == "Space":
            pilot.paused = not pilot.paused
        elif key == "C":
            pilot.mode = {"route": "chase", "chase": "free", "free": "route"}[pilot.mode]
        elif key == "F":
            pilot.mode = "free"
        elif key == "R":
            pilot.mode, pilot.now, pilot.held = "route", 0., None
        elif key in ("0", "1", "2", "3", "4", "5", "6", "7", "8", "9"):
            pilot.name = ("district", "hotel", "chase", "orbit", "turn", "zoom", "tour",
                          "flyin", "refocus", "frontage")[int(key)]
            pilot.tape, pilot.mode, pilot.now = None, "route", 0.
        elif key == "F1":
            self.help = not self.help
        elif key == "H":
            self.overlay = not self.overlay
        elif key == "P":
            self.snap = True
        elif self.renderer and key == "L":
            r = self.renderer
            r.style = STYLES[(STYLES.index(r.style)+1) % len(STYLES)]
        elif self.renderer and key == "G":
            self.renderer.enabled = not self.renderer.enabled
        elif self.renderer and key == "V":
            self.renderer.plane = not self.renderer.plane

    def keyReleaseEvent(self, event):
        if not event.isAutoRepeat():
            key = "Shift" if event.key() == Qt.Key_Shift else QKeySequence(event.key()).toString()
            self.keys.discard(key)

    def focusOutEvent(self, event):
        self.keys.clear()
        self.drag = None

    def mousePressEvent(self, event):
        self.drag = event.position()
        self.pilot.mode = "free"

    def mouseMoveEvent(self, event):
        if self.drag is not None:
            movement = event.position()-self.drag
            self.mouse[0] += movement.x()
            self.mouse[1] += movement.y()
            self.drag = event.position()

    def mouseReleaseEvent(self, event):
        self.drag = None

    def closeEvent(self, event):
        self.exit = True
        event.ignore()  # Keep the GL surface alive for cleanup.

    def present(self, ctx, source, row, latest, credit):
        ratio = self.devicePixelRatio()
        width, height = int(self.width()*ratio), int(self.height()*ratio)
        r = self.renderer
        if min(width, height) < 1 or not self.isExposed():
            return
        gl = r.gl
        gl.BindFramebuffer(0x8CA9, ctx.defaultFramebufferObject())
        gl.ClearColor(.035, .07, .11, 1.)
        gl.Clear(0x4000)
        sw, sh = r.size
        k = min(width/sw, height/sh)
        mx, my = round((width-sw*k)*.5), round((height-sh*k)*.5)
        gl.BlitFramebuffer(0, 0, sw, sh, mx, my, width-mx, height-my, 0x4000, 0x2601)
        gl.BindFramebuffer(0x8D40, ctx.defaultFramebufferObject())
        device = QOpenGLPaintDevice(width, height)
        p = QPainter(device)
        try:
            p.scale(ratio, ratio)
            if self.overlay:
                top = 16
                self.card(p, QRect(16, top, 409, 118))
                mode = "PAUSE" if self.pilot.paused else self.pilot.mode.upper()
                self.label(p, 32, top+25, f"PHOTO LAB     /     {source.upper()}    •    {mode}", 13, "#63e2d3", True)
                self.label(p, 32, top+48, f'{row["active"]} active     {row["submitted"]} submitted     '
                           f'{row["triangles"]:,} tris     {r.style if r.enabled else "hidden"}', 14)
                self.label(p, 32, top+70, f'{row["agl"]:.0f} m AGL     {row["speed"]:.0f} m/s     '
                           f'{row["t"]:.1f} s     GPU {self.gpu}', 13, "#beccdb")
                status = latest.get("message", "Starting local worker")
                if source == "recorded" and "offline replay" in status:
                    status = f'Local flight   /   {latest.get("reused", 0)} verified   /   {latest.get("stage", "")}'
                self.label(p, 32, top+99, status[:57], 13, "#ffd489" if latest.get("denied") else "#e2edf5")
                self.card(p, QRect(self.width()-185, 16, 169, 34))
                self.label(p, self.width()-172, 38, "F1  Controls     P  Capture", 13)
            if self.help:
                self.card(p, QRect(16, 146, 409, 214))
                for i, line in enumerate(("1  Hotel      2  Chase      3  Orbit      4  Pan      5  Zoom",
                                          "6  Tour    7  Fly in    8  Refocus    9  Frontage    0  District",
                                          "F  Free camera      C  Cycle camera      Drag  Look",
                                          "WASD  Move      Q / E  Down / up      Shift  Fast",
                                          "Arrows  Look      Z / X  Zoom      V  Show aircraft",
                                          "L  Cycle shading      G  Show or hide meshes",
                                          "H  Overlay    P  Capture    R  Restart    Space  Pause    Esc  End")):
                    self.label(p, 32, 173+i*28, line, 14)
            if credit:
                self.card(p, QRect(10, self.height()-36, min(self.width()-20, 16+len(credit)*7), 27))
                self.label(p, 18, self.height()-17, credit, 12)
        finally:
            p.end()
        ctx.swapBuffers(self)

    @staticmethod
    def label(p, x, y, text, size, colour="#ffffff", bold=False):
        font = QFont("Segoe UI")
        font.setPixelSize(size)
        font.setBold(bold)
        p.setFont(font)
        p.setPen(QColor(colour))
        p.drawText(x, y, text)

    @staticmethod
    def card(p, rect):
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(9, 22, 34, 217))
        p.drawRoundedRect(rect, 8, 8)
