"""Qt window that draws the simulated BusyTag: body from the SVG, the LCD content,
and the LED light diffusing through the translucent rim.

The LCD is the panel buffer of busytag_sim.screen (what the firmware pushed to the
ST7789), drawn pixel-exact: each panel pixel becomes a k x k block of device pixels
(k an integer, nearest-neighbour, aligned to the device pixel grid). The window
picks the largest k that fits; below k = 1 it falls back to smooth scaling.
"""
from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from importlib import resources

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import (QColor, QFont, QImage, QPainter, QPainterPath, QPen,
                           QRadialGradient, QTransform)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from .device import Device, Snapshot, to_hex
from .screen import H as LCD_H, W as LCD_W

MARGIN = 80.0          # SVG units around the body, room for the halo
RIM_GLOW_RADIUS = 120.0
HALO_RADIUS = 150.0


@dataclass
class RoundRect:
    rect: QRectF
    r: float

    def path(self) -> QPainterPath:
        p = QPainterPath()
        p.addRoundedRect(self.rect, self.r, self.r)
        return p


class Geometry:
    """Shapes and LED positions read from the SVG, in SVG units."""

    def __init__(self, svg: bytes):
        root = ET.fromstring(svg)
        vb = [float(v) for v in root.get("viewBox", "0 0 352 448").split()]
        self.size = (vb[2], vb[3])
        by_id = {el.get("id"): el for el in root.iter() if el.get("id")}

        def num(i: str, k: str) -> float:
            return float(by_id[i].get(k) or 0)

        def rr(i: str) -> RoundRect:
            return RoundRect(QRectF(*(num(i, k) for k in ("x", "y", "width", "height"))),
                             num(i, "rx"))

        self.body, self.face, self.screen = rr("body"), rr("face"), rr("screen")
        self.leds = [QPointF(num(f"led{i}", "cx"), num(f"led{i}", "cy")) for i in range(7)]
        self.rim = self.body.path().subtracted(self.face.path())


class DeviceView(QWidget):
    def __init__(self, device: Device, minimal: bool = False, scale: int = 2):
        super().__init__()
        self.dev = device
        # Minimal: the front plate only, no halo and no room around it.
        self.minimal = minimal
        self.margin = 0.0 if minimal else MARGIN
        svg = (resources.files("busytag_sim") / "assets" / "busytag.svg").read_bytes()
        self.svg = QSvgRenderer(svg)
        self.geo = Geometry(svg)
        self.snap: Snapshot = device.snapshot()
        self._lcd_version = -1
        self._lcd = QImage()
        # SVG units per panel pixel
        self.unit = self.geo.screen.rect.width() / LCD_W
        self.setMinimumSize(self._size_for(0.4))
        self.resize(self._size_for(scale))
        timer = QTimer(self)
        timer.timeout.connect(self.refresh)
        timer.start(16)

    def _total(self) -> tuple[float, float]:
        w, h = self.geo.size
        return w + 2 * self.margin, h + 2 * self.margin

    def _size_for(self, k: float) -> QSize:
        """Window size (logical pixels) that shows the LCD at k device pixels per pixel."""
        tw, th = self._total()
        s = k / self.unit / max(self.devicePixelRatioF(), 1.0)
        return QSize(math.ceil(tw * s), math.ceil(th * s))

    def sizeHint(self) -> QSize:
        return self._size_for(2)

    # -- state -----------------------------------------------------------------------

    def refresh(self) -> None:
        self.snap = self.dev.snapshot()
        if self.snap.lcd_version != self._lcd_version:
            self._lcd_version = self.snap.lcd_version
            self._lcd = QImage(self.snap.lcd, LCD_W, LCD_H, LCD_W * 2,
                               QImage.Format.Format_RGB16).copy()
        self.update()

    # -- painting --------------------------------------------------------------------

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor("#0d0d11"))

        # Work in device pixels so the LCD lands on the pixel grid.
        dpr = self.devicePixelRatioF()
        p.scale(1 / dpr, 1 / dpr)
        dw, dh = self.width() * dpr, self.height() * dpr
        tw, th = self._total()
        fit = min(dw / tw, dh / th) * self.unit     # device px per panel px
        k = math.floor(fit) if fit >= 1 else fit
        s = k / self.unit                           # device px per SVG unit
        m = self.margin
        sx, sy = self.geo.screen.rect.x(), self.geo.screen.rect.y()
        lcd_x = math.floor((dw - tw * s) / 2 + (m + sx) * s)
        lcd_y = math.floor((dh - th * s) / 2 + (m + sy) * s)
        p.translate(lcd_x - sx * s, lcd_y - sy * s)
        p.scale(s, s)

        w, h = self.geo.size
        leds = [QColor(*c) for c in self.snap.leds]
        lit = [(pos, c) for pos, c in zip(self.geo.leds, leds) if c.rgb() & 0xFFFFFF]

        # Halo: light escaping the rim onto the surroundings.
        if not self.minimal:
            self._glow(p, lit, HALO_RADIUS, 0.45, None)
        self.svg.render(p, QRectF(0, 0, w, h))
        self._screen(p, lcd_x, lcd_y, k)
        # Rim: the translucent plastic scatters each LED's light along the edge.
        self._glow(p, lit, RIM_GLOW_RADIUS, 1.0, self.geo.rim)
        p.end()

    def _glow(self, p: QPainter, lit, radius: float, strength: float,
              clip: QPainterPath | None) -> None:
        if not lit:
            return
        p.save()
        if clip is not None:
            p.setClipPath(clip)
        # Plus: overlapping LEDs add up like light does.
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
        p.setPen(Qt.PenStyle.NoPen)
        for pos, color in lit:
            g = QRadialGradient(pos, radius)
            for stop, a in ((0.0, 1.0), (0.15, 0.8), (0.45, 0.35), (1.0, 0.0)):
                c = QColor(color)
                c.setAlphaF(a * strength)
                g.setColorAt(stop, c)
            p.setBrush(g)
            p.drawEllipse(pos, radius, radius)
        p.restore()

    def _screen(self, p: QPainter, lcd_x: int, lcd_y: int, k: float) -> None:
        """The panel, in device pixels: k x k blocks per panel pixel."""
        p.save()
        p.setClipPath(self.geo.screen.path())   # rounded panel corners (SVG units)
        # Back to device pixels (not identity: that would be logical pixels when dpr != 1).
        dpr = self.devicePixelRatioF()
        p.setTransform(QTransform.fromScale(1 / dpr, 1 / dpr))
        integer = k >= 1 and k == int(k)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, not integer)
        target = QRect(lcd_x, lcd_y, round(LCD_W * k), round(LCD_H * k))
        p.drawImage(target, self._lcd)
        # Backlight PWM: below 100 % the whole panel is darker.
        dim = 1.0 - self.snap.backlight / 100.0
        if dim > 0:
            p.fillRect(target, QColor(0, 0, 0, round(255 * dim)))
        p.restore()


class LedStrip(QWidget):
    """Raw LED values, numbered by mask bit: a readout independent of the rendering."""

    def __init__(self, view: DeviceView):
        super().__init__()
        self.view = view
        self.setFixedHeight(54)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor("#0d0d11"))
        leds = self.view.snap.leds
        step = self.width() / len(leds)
        font = QFont("Noto Sans Mono")
        font.setPixelSize(10)
        p.setFont(font)
        for i, c in enumerate(leds):
            cx = step * (i + 0.5)
            p.setPen(QPen(QColor("#555"), 1))
            p.setBrush(QColor(*c))
            p.drawEllipse(QPointF(cx, 16), 10, 10)
            p.setPen(QColor("#aaa"))
            p.drawText(QRectF(cx - step / 2, 30, step, 20), Qt.AlignmentFlag.AlignCenter,
                       f"{i}:{to_hex(c)}")


class Window(QWidget):
    def __init__(self, device: Device, port: str, minimal: bool = False, scale: int = 2):
        super().__init__()
        self.setWindowTitle(f"BusyTag simulator - {device.name}")
        self.setStyleSheet("background:#0d0d11; color:#bbb;")
        self.view = DeviceView(device, minimal, scale)
        self.strip = LedStrip(self.view)
        self.status = QLabel()
        self.status.setStyleSheet("padding:4px; font-family:monospace;")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.view, 1)
        layout.addWidget(self.strip)
        layout.addWidget(self.status)
        self.strip.setVisible(not minimal)
        self.status.setVisible(not minimal)
        self.port = port
        timer = QTimer(self)
        timer.timeout.connect(self._status)
        timer.start(200)

    def _status(self) -> None:
        s = self.view.snap
        self.strip.update()
        self.status.setText(f"{self.port}  image={s.image}  backlight={s.backlight}  "
                            f"pattern={'playing' if s.playing else 'stopped'}")


def run(device: Device, port: str, minimal: bool = False, scale: int = 2) -> int:
    app = QApplication.instance() or QApplication([])
    win = Window(device, port, minimal, scale)
    win.show()
    return app.exec()
