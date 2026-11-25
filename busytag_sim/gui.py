"""Qt window that draws the simulated BusyTag: body from the SVG, the LCD content,
the toolbar, and the LED light diffusing through the translucent rim."""
from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from importlib import resources

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import (QColor, QFont, QImage, QMovie, QPainter, QPainterPath, QPen,
                           QRadialGradient)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from .device import Device, Snapshot, to_hex

SVG_NS = "{http://www.w3.org/2000/svg}"
MARGIN = 80.0          # SVG units around the body, room for the halo
RIM_GLOW_RADIUS = 120.0
HALO_RADIUS = 150.0
SCREEN_W, SCREEN_H = 240, 280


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
    def __init__(self, device: Device, minimal: bool = False):
        super().__init__()
        self.dev = device
        # Minimal: the front plate only, no halo and no room around it.
        self.minimal = minimal
        self.margin = 0.0 if minimal else MARGIN
        svg = (resources.files("busytag_sim") / "assets" / "busytag.svg").read_bytes()
        self.svg = QSvgRenderer(svg)
        self.geo = Geometry(svg)
        self.snap: Snapshot = device.snapshot()
        self._media_key: tuple[str, int] | None = None
        self._image: QImage | None = None
        self._movie: QMovie | None = None
        w, h = self.geo.size
        m = self.margin
        self.setMinimumSize(int((w + 2 * m) * 0.4), int((h + 2 * m) * 0.4))
        self.resize(int(w + 2 * m), int(h + 2 * m))
        timer = QTimer(self)
        timer.timeout.connect(self.refresh)
        timer.start(16)

    def sizeHint(self) -> QSize:
        w, h = self.geo.size
        return QSize(int(w + 2 * self.margin), int(h + 2 * self.margin))

    # -- state -----------------------------------------------------------------

    def refresh(self) -> None:
        self.snap = self.dev.snapshot()
        key = (self.snap.image, self.snap.image_version)
        if key != self._media_key:
            self._media_key = key
            self._load_media()
        self.update()

    def _load_media(self) -> None:
        if self._movie:
            self._movie.stop()
            self._movie = None
        self._image = None
        path = self.snap.storage_dir / self.snap.image
        if not path.is_file():
            return
        if path.suffix.lower() == ".gif":
            movie = QMovie(str(path))
            if movie.isValid():
                movie.setCacheMode(QMovie.CacheMode.CacheAll)
                movie.start()
                self._movie = movie
                return
        img = QImage(str(path))
        self._image = None if img.isNull() else img

    def _frame(self) -> QImage | None:
        if self._movie:
            return self._movie.currentImage()
        return self._image

    # -- painting --------------------------------------------------------------

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.fillRect(self.rect(), QColor("#0d0d11"))

        w, h = self.geo.size
        m = self.margin
        scale = min(self.width() / (w + 2 * m), self.height() / (h + 2 * m))
        p.translate((self.width() - w * scale) / 2, (self.height() - h * scale) / 2)
        p.scale(scale, scale)

        leds = [QColor(*c) for c in self.snap.leds]
        lit = [(pos, c) for pos, c in zip(self.geo.leds, leds) if c.rgb() & 0xFFFFFF]

        # Halo: light escaping the rim onto the surroundings.
        if not self.minimal:
            self._glow(p, lit, HALO_RADIUS, 0.45, None)
        self.svg.render(p, QRectF(0, 0, w, h))
        self._screen(p)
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

    def _screen(self, p: QPainter) -> None:
        s = self.geo.screen
        snap = self.snap
        p.save()
        p.setClipPath(s.path())
        p.fillRect(s.rect, Qt.GlobalColor.black)
        if snap.receiving is not None:
            self._receiving(p, s.rect, *snap.receiving)
        elif snap.display_mode == "color":
            # AT+DC writes the framebuffer directly: no image, no toolbar.
            p.fillRect(s.rect, QColor(*snap.fill_color))
        elif snap.display_mode == "qr":
            self._qr(p, s.rect)
        else:
            frame = self._frame()
            if frame is not None and not frame.isNull():
                # Fit the 240x280 panel; other sizes are scaled to fit, centred.
                fs = frame.size().scaled(int(s.rect.width()), int(s.rect.height()),
                                         Qt.AspectRatioMode.KeepAspectRatio)
                target = QRectF(0, 0, fs.width(), fs.height())
                target.moveCenter(s.rect.center())
                p.drawImage(target, frame)
            if snap.toolbar:
                self._toolbar(p, s.rect)
        dim = 1.0 - snap.backlight / 100.0
        if dim > 0:
            p.fillRect(s.rect, QColor(0, 0, 0, int(255 * dim)))
        p.restore()

    def _receiving(self, p: QPainter, screen: QRectF, name: str, pct: int) -> None:
        k = screen.height() / SCREEN_H
        font = QFont("Noto Sans")
        font.setPixelSize(int(15 * k))
        p.setFont(font)
        p.setPen(QColor("#f0f0f0"))
        p.drawText(screen.adjusted(10 * k, 0, -10 * k, -20 * k),
                   Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                   f"Receiving: {name} ({pct}%)")
        bar = QRectF(screen.left() + 30 * k, screen.center().y() + 20 * k,
                     screen.width() - 60 * k, 6 * k)
        p.fillRect(bar, QColor("#333"))
        p.fillRect(QRectF(bar.left(), bar.top(), bar.width() * pct / 100, bar.height()),
                   QColor("#f0f0f0"))

    def _qr(self, p: QPainter, screen: QRectF) -> None:
        """Stand-in for the firmware's QR code; its content is not known."""
        p.fillRect(screen, Qt.GlobalColor.white)
        n = 25
        size = min(screen.width(), screen.height()) * 0.7
        cell = size / n
        x0 = screen.center().x() - size / 2
        y0 = screen.top() + (screen.height() - size) / 2 - 12 * cell / 5
        finders = [(0, 0), (n - 7, 0), (0, n - 7)]

        def in_finder(x: int, y: int) -> bool | None:
            for fx, fy in finders:
                if fx <= x < fx + 7 and fy <= y < fy + 7:
                    dx, dy = x - fx, y - fy
                    ring = min(dx, dy, 6 - dx, 6 - dy)
                    return ring != 1
            return None

        for y in range(n):
            for x in range(n):
                f = in_finder(x, y)
                dark = f if f is not None else ((x * 7 + y * 13 + x * y) % 5 < 2)
                if dark:
                    p.fillRect(QRectF(x0 + x * cell, y0 + y * cell, cell + 0.5, cell + 0.5),
                               Qt.GlobalColor.black)
        font = QFont("Noto Sans")
        font.setPixelSize(int(cell * 2.4))
        p.setFont(font)
        p.setPen(QColor("#555"))
        p.drawText(QRectF(screen.left(), y0 + size + cell, screen.width(), cell * 4),
                   Qt.AlignmentFlag.AlignCenter, "QR placeholder")

    def _toolbar(self, p: QPainter, screen: QRectF) -> None:
        k = screen.height() / SCREEN_H
        bar = QRectF(screen.left(), screen.top(), screen.width(), 26 * k)
        p.fillRect(bar, QColor(0, 0, 0, int(255 * self.snap.bar_opacity / 100)))
        font = QFont("Noto Sans")
        font.setPixelSize(int(14 * k))
        font.setBold(True)
        p.setFont(font)
        p.setPen(QColor("#f0f0f0"))
        texts = {0: "◔ Wi-Fi", 1: time.strftime("%H:%M"), 2: "34°C"}
        pad = 22 * k
        left, right = bar.left() + pad, bar.right() - pad
        for item, (enabled, side) in sorted(self.snap.toolbar_items.items()):
            text = texts.get(item)
            if not enabled or text is None:
                continue
            tw = p.fontMetrics().horizontalAdvance(text)
            if side == 0:
                p.drawText(QRectF(left, bar.top(), tw, bar.height()),
                           Qt.AlignmentFlag.AlignVCenter, text)
                left += tw + 10 * k
            else:
                p.drawText(QRectF(right - tw, bar.top(), tw, bar.height()),
                           Qt.AlignmentFlag.AlignVCenter, text)
                right -= tw + 10 * k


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
    def __init__(self, device: Device, port: str, minimal: bool = False):
        super().__init__()
        self.setWindowTitle(f"BusyTag simulator - {device.name}")
        self.setStyleSheet("background:#0d0d11; color:#bbb;")
        self.view = DeviceView(device, minimal)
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
        self.status.setText(f"{self.port}  {s.display_mode}={s.image}  backlight={s.backlight}  "
                            f"pattern={'playing' if s.playing else 'stopped'}")


def run(device: Device, port: str, minimal: bool = False) -> int:
    app = QApplication.instance() or QApplication([])
    win = Window(device, port, minimal)
    win.show()
    return app.exec()
