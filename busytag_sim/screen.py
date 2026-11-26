"""The BusyTag display, ported from firmware v3.0 (./main/Display/image_display.c).

Two pixel buffers, both 240x280 RGB565 (stored here in native byte order):
- `fb`: the firmware's framebuffer. Images, AT+DC, the top bar and the status box are
  drawn into it.
- `lcd`: what the ST7789 panel shows. It changes only when the firmware pushes rows of
  the framebuffer (esp_lcd_panel_draw_bitmap), so the window shows exactly what the
  panel would, including the firmware's quirks (for example the top bar coming back up
  to 3 s after AT+DC, or a PNG shorter than 280 rows never being pushed).

Function names and behaviour follow the decompiled firmware; addresses are in
docs/protocol.md. One lock (`lock`, like the firmware's lcd_mutex but wider)
serialises all drawing.
"""
from __future__ import annotations

import json
import logging
import struct
import threading
import time
import urllib.parse
from array import array
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Callable

from . import images

log = logging.getLogger("busytag_sim.screen")

W, H = 240, 280
BAR_H = 30                      # top bar rows (0x1e)
STATUS_AREA_TOP = H - 66        # status backup: 34 rows from here
STATUS_AREA_ROWS = 34
WHITE, BLACK = 0xFFFF, 0x0000

# Wi-Fi icon states (toolbar_wifi_icon_t)
WIFI_OFFLINE, WIFI_CONNECTING, WIFI_ONLINE_NO_CLOUD, WIFI_ONLINE_CLOUD = 0, 1, 2, 3


# -- fonts --------------------------------------------------------------------------

@dataclass
class Glyph:
    width: int
    height: int
    x_offset: int
    y_offset: int
    advance: int
    bitmap: bytes


class Font:
    def __init__(self, d: dict):
        self.ascent = d["ascent"]
        self.descent = d["descent"]
        self.line_height = d["line_height"]
        self.glyphs = {int(cp): Glyph(w, h, xo, yo, adv, bytes.fromhex(bm))
                       for cp, (w, h, xo, yo, adv, bm) in d["glyphs"].items()}

    def width(self, text: str) -> int:
        """display_string_width"""
        return sum(g.advance for g in map(self.glyphs.get, map(ord, text)) if g)


def _load_fonts() -> tuple[Font, Font]:
    d = json.loads((resources.files("busytag_sim") / "assets" / "fonts.json").read_text())
    return Font(d["ascii"]), Font(d["toolbar"])


FONT_ASCII, FONT_TOOLBAR = _load_fonts()


# -- pixel helpers ------------------------------------------------------------------

def blend565(color: int, bg: int, alpha: int) -> int:
    """blend_rgb565: per channel (c * a + bg * (255 - a)) / 255."""
    inv = 255 - alpha
    return (((alpha * (color >> 11) + (bg >> 11) * inv) // 255) << 11
            | ((alpha * (color >> 5 & 0x3F) + (bg >> 5 & 0x3F) * inv) // 255) << 5
            | (alpha * (color & 0x1F) + (bg & 0x1F) * inv) // 255)


def fill565(r: int, g: int, b: int) -> int:
    """AT+DC colour conversion (rounded, unlike the image decoders)."""
    return ((r * 31 + 127) // 255) << 11 | ((g * 63 + 127) // 255) << 5 | (b * 31 + 127) // 255


def luminance565(p: int) -> int:
    """Per-pixel term of display_region_luminance (weights on the 5/6/5-bit channels)."""
    return ((p >> 5 & 0x3F) * 600 + (p >> 11) * 616 + (p & 0x1F) * 232) >> 8


# -- the display --------------------------------------------------------------------

@dataclass
class ToolbarData:
    """What toolbar_update_state reads: Wi-Fi state and chip temperature."""
    wifi_icon: int = WIFI_OFFLINE
    signal_level: int = 0
    rssi_dbm: int = 0
    temp_c: int = 0


class Display:
    def __init__(self, toolbar_source: Callable[[], ToolbarData] | None = None):
        self.lock = threading.RLock()
        self.fb = array("H", [0]) * (W * H)
        self.lcd = array("H", [0]) * (W * H)
        self.lcd_version = 0
        self.toolbar_source = toolbar_source or ToolbarData

        # Settings (applied by the device from its config).
        self.toolbar_enabled = True
        self.item_enabled = [True, False, True]
        self.item_right = [False, False, True]
        self.opacity = 20
        self.rssi_enabled = False
        self.status_messages_enabled = False

        # Toolbar state
        self.tb = ToolbarData()
        self.clock_text = ""
        self.toolbar_drawn = False
        self.toolbar_colors_valid = False
        self.toolbar_gif_backup_saved = False
        self.toolbar_prev_color = [0, 0, 0]
        self.toolbar_backup: array | None = None

        # Status overlay state
        self.status_line1 = ""
        self.status_line2 = ""
        self.status_active = False
        self.status_kind = 0
        self.status_overlay_drawn = False
        self.status_backup_saved = False
        self.status_colors_valid = False
        self.status_prev_color = 0
        self.status_backup: array | None = None

        # Decoder state
        self.decoder_running = False
        self.decoder_type: str | None = None     # "gif" | "png"
        self.gif_paused = False
        self.current_path = ""
        self.image_frame_drawn = False
        self.gif_needs_init = True               # set once at boot, never again
        self.gif_background = 0
        self.gif_loop = True
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self.qr_displayed = False
        self.update_toolbar_state()

    # -- panel ----------------------------------------------------------------------

    def push(self, y0: int = 0, y1: int = H) -> None:
        """esp_lcd_panel_draw_bitmap of rows y0..y1-1."""
        a, b = y0 * W, min(y1, H) * W
        self.lcd[a:b] = self.fb[a:b]
        self.lcd_version += 1

    def snapshot(self) -> tuple[int, bytes]:
        with self.lock:
            return self.lcd_version, self.lcd.tobytes()

    # -- primitives -------------------------------------------------------------------

    def blend_pixel(self, x: int, y: int, color: int, alpha: int) -> None:
        if 0 <= x < W and 0 <= y < H:
            i = y * W + x
            self.fb[i] = blend565(color, self.fb[i], alpha)

    def fill_rect(self, x: int, y: int, w: int, h: int, color: int) -> None:
        for py in range(max(y, 0), min(y + h, H)):
            for px in range(max(x, 0), min(x + w, W)):
                self.fb[py * W + px] = color

    def blend_rows(self, y0: int, y1: int, color: int, alpha: int) -> None:
        """Every pixel of rows y0..y1-1 blended with color (bar / status backing)."""
        inv = 255 - alpha
        cr, cg, cb = color >> 11, color >> 5 & 0x3F, color & 0x1F
        rt = [((alpha * cr + v * inv) // 255) << 11 for v in range(32)]
        gt = [((alpha * cg + v * inv) // 255) << 5 for v in range(64)]
        bt = [(alpha * cb + v * inv) // 255 for v in range(32)]
        a, b = max(y0, 0) * W, min(y1, H) * W
        fb = self.fb
        fb[a:b] = array("H", [rt[p >> 11] | gt[p >> 5 & 0x3F] | bt[p & 0x1F] for p in fb[a:b]])

    def draw_glyph(self, font: Font, x: int, baseline: int, cp: int, color: int) -> int:
        g = font.glyphs.get(cp)
        if g is None:
            return 0
        bm = g.bitmap
        for row in range(g.height):
            for col in range(g.width):
                a = bm[g.width * row + col]
                if a:
                    self.blend_pixel(g.x_offset + x + col, baseline - g.y_offset + row, color, a)
        return g.advance

    def draw_string(self, font: Font, x: int, baseline: int, text: str, color: int) -> None:
        for ch in text:
            x += self.draw_glyph(font, x, baseline, ord(ch), color)

    def draw_line(self, x0: int, y0: int, x1: int, y1: int, color: int) -> None:
        dx, dy = x1 - x0, y1 - y0
        steps = abs(dy)
        if steps <= abs(dx):
            steps = 1 if dx == 0 else abs(dx)
        for i in range(steps + 1):
            # C division truncates towards zero
            self.fill_rect(int(i * dx / steps) + x0, int(i * dy / steps) + y0 - 1, 1, 2, color)

    def region_luminance(self, x: int, y: int, w: int, h: int) -> int:
        total = n = 0
        for py in range(y, y + h, 2):
            if 0 <= py < H:
                for px in range(x, x + w, 2):
                    if 0 <= px < W:
                        total += luminance565(self.fb[py * W + px])
                        n += 1
        return total // n if n else 0

    # -- top bar ----------------------------------------------------------------------

    def _gif_playing(self) -> bool:
        return self.decoder_running and self.decoder_type == "gif" and not self.gif_paused

    def update_toolbar_state(self) -> None:
        """toolbar_update_state: Wi-Fi, temperature, clock (empty before 2020)."""
        self.tb = self.toolbar_source()
        t = time.localtime()
        self.clock_text = "" if t.tm_year < 2020 else "%02d:%02d" % (t.tm_hour, t.tm_min)

    def toolbar_backup_save(self) -> None:
        self.toolbar_backup = self.fb[:BAR_H * W]

    def toolbar_backup_restore(self) -> None:
        if self.toolbar_backup is not None:
            self.fb[:BAR_H * W] = self.toolbar_backup

    def pick_text_color(self, item: int, hysteresis: bool, x: int, y: int, w: int, h: int) -> int:
        lum = self.region_luminance(x, y, w, h)
        if not hysteresis:
            return WHITE if lum < 141 else BLACK
        if not self.toolbar_colors_valid:
            color = WHITE if lum < 141 else BLACK
        elif self.toolbar_prev_color[item] == BLACK:
            color = WHITE if lum < 125 else BLACK
        else:
            color = WHITE if lum < 156 else BLACK
        self.toolbar_prev_color[item] = color
        return color

    def draw_wifi_icon(self, x: int, level: int, state: int, color: int) -> None:
        lit = level * 3 if state in (WIFI_ONLINE_NO_CLOUD, WIFI_ONLINE_CLOUD) else 0
        for y in range(15, 28):
            dy = 27 - y
            for px in range(x, x + 19):
                dx = px - (x + 9)
                if abs(dx) <= dy:
                    d2 = dx * dx + dy * dy
                    if d2 < 145:
                        self.blend_pixel(px, y, color, 70 if lit * lit < d2 else 255)
        if state == WIFI_OFFLINE:
            self.draw_line(x + 1, 16, x + 17, 26, color)
        elif state == WIFI_ONLINE_NO_CLOUD:
            self.fill_rect(x + 20, 19, 1, 5, color)
            self.fill_rect(x + 20, 25, 1, 1, color)

    def draw_toolbar(self) -> None:
        """display_draw_toolbar"""
        gif_playing = self._gif_playing()
        if not self.toolbar_enabled or not any(self.item_enabled):
            if self.toolbar_drawn and not gif_playing:
                self.toolbar_backup_restore()
            self.toolbar_drawn = False
            return
        if not gif_playing:
            if not self.toolbar_drawn:
                self.toolbar_backup_save()
            else:
                self.toolbar_backup_restore()
        elif not self.toolbar_gif_backup_saved:
            self.toolbar_backup_save()
            self.toolbar_gif_backup_saved = True
        else:
            self.toolbar_backup_restore()
        self.blend_rows(0, BAR_H, BLACK, self.opacity * 255 // 100)

        tb = self.tb
        temp_text = "%d" % tb.temp_c
        degree = FONT_TOOLBAR.glyphs.get(0xB0)
        show_rssi = self.rssi_enabled and tb.wifi_icon in (WIFI_ONLINE_CLOUD, WIFI_ONLINE_NO_CLOUD)
        rssi_text = "%d" % tb.rssi_dbm if show_rssi else ""
        wifi_w = 24 if tb.wifi_icon == WIFI_ONLINE_NO_CLOUD else 18
        widths = [wifi_w + (FONT_TOOLBAR.width(rssi_text) + 3 + FONT_ASCII.width("dBm")
                            if show_rssi else 0),
                  FONT_TOOLBAR.width(temp_text) + (degree.advance if degree else 0)
                  + FONT_TOOLBAR.width("C"),
                  FONT_TOOLBAR.width(self.clock_text) if self.clock_text else 0]
        pos: list[int | None] = [None, None, None]
        x = 30
        for i in range(3):
            if self.item_enabled[i] and widths[i] and not self.item_right[i]:
                pos[i] = x
                x += widths[i] + 8
        total = 0
        for i in range(3):
            if self.item_enabled[i] and widths[i] and self.item_right[i]:
                total += (8 if total > 0 else 0) + widths[i]
        x = W - 30 - total
        for i in range(3):
            if self.item_enabled[i] and widths[i] and self.item_right[i]:
                pos[i] = x
                x += widths[i] + 8
        for i in range(3):
            x = pos[i]
            if x is None:
                continue
            color = self.pick_text_color(i, gif_playing, x, 0, widths[i], BAR_H)
            if i == 1:
                self.draw_string(FONT_TOOLBAR, x, 27, temp_text, color)
                w = FONT_TOOLBAR.width(temp_text)
                adv = self.draw_glyph(FONT_TOOLBAR, x + w, 27, 0xB0, color)
                self.draw_string(FONT_TOOLBAR, x + w + adv, 27, "C", color)
            elif i == 2:
                if self.clock_text:
                    self.draw_string(FONT_TOOLBAR, x, 27, self.clock_text, color)
            else:
                self.draw_wifi_icon(x, tb.signal_level, tb.wifi_icon, color)
                if show_rssi:
                    sx = wifi_w + x + 3
                    self.draw_string(FONT_TOOLBAR, sx, 27, rssi_text, color)
                    self.draw_string(FONT_ASCII, sx + FONT_TOOLBAR.width(rssi_text), 27, "dBm",
                                     color)
        self.toolbar_drawn = True
        if gif_playing:
            self.toolbar_colors_valid = True

    def refresh_toolbar(self) -> None:
        """display_refresh_toolbar: called by every toolbar setter."""
        with self.lock:
            if self._gif_playing():
                return
            if self.toolbar_enabled:
                self.update_toolbar_state()
            self.draw_toolbar()
            self.push(0, BAR_H)

    def toolbar_task_tick(self) -> None:
        """One iteration of toolbar_refresh_task (every 3 s)."""
        with self.lock:
            self.update_toolbar_state()
            if self.toolbar_enabled and not self._gif_playing():
                self.draw_toolbar()
                self.push(0, BAR_H)

    # -- status overlay ---------------------------------------------------------------

    def has_status_text(self) -> bool:
        return (self.status_messages_enabled and self.status_active
                and bool(self.status_line1 or self.status_line2))

    def status_backup_save_area(self) -> None:
        a = STATUS_AREA_TOP * W
        self.status_backup = self.fb[a:a + STATUS_AREA_ROWS * W]

    def status_backup_restore_area(self) -> None:
        if self.status_backup is not None:
            a = STATUS_AREA_TOP * W
            self.fb[a:a + STATUS_AREA_ROWS * W] = self.status_backup

    def draw_status_overlay(self) -> None:
        """display_draw_status_overlay"""
        if not self.has_status_text():
            self.status_backup_restore_area()
            return
        box_h = 34 if self.status_line2 else 20
        bottom = H - 32
        top = bottom - box_h
        backing = 0x8000 if self.status_kind == 1 else BLACK
        self.status_backup_restore_area()
        self.blend_rows(top, bottom, backing, self.opacity * 255 // 100)
        gif_playing = self._gif_playing()
        lum = self.region_luminance(0, top, W, box_h)
        if gif_playing and self.status_colors_valid:
            if self.status_prev_color == BLACK:
                color = WHITE if lum < 125 else BLACK
            else:
                color = WHITE if lum < 156 else BLACK
        else:
            color = WHITE if lum < 141 else BLACK
        if gif_playing:
            self.status_colors_valid = True
        self.status_prev_color = color
        for text, baseline in ((self.status_line1, top + 13), (self.status_line2, top + 27)):
            if text:
                tw = FONT_ASCII.width(text)
                x = 2 if W - tw < 4 else int((W - tw) / 2)
                self.draw_string(FONT_ASCII, x, baseline, text, color)

    @staticmethod
    def split_status(message: str) -> tuple[str, str]:
        """display_status_set_lines"""
        if len(message) < 41:
            return message[:39], ""
        split = 40
        for i in range(39, 29, -1):
            if message[i] == " ":
                split = i
                break
        rest = message[split:]
        if rest.startswith(" "):
            rest = rest[1:]
        return message[:split], rest[:39]

    def set_status(self, kind: int, text: str | None) -> None:
        """display_set_status_text (text None clears)."""
        with self.lock:
            if not self.status_messages_enabled:
                return
            if text is None:
                self.clear_status()
                return
            self.status_line1, self.status_line2 = self.split_status(text[:127])
            self.status_active = True
            self.status_kind = kind
            log.info("status: %r / %r", self.status_line1, self.status_line2)
            self.refresh()

    def clear_status(self) -> None:
        """display_clear_status_message"""
        with self.lock:
            self.status_line1 = self.status_line2 = ""
            self.status_active = False
            self.status_kind = 0
            self.refresh()

    def set_status_messages_enabled(self, on: bool) -> None:
        with self.lock:
            self.status_messages_enabled = on
            self.refresh()

    def refresh(self) -> None:
        """display_refresh"""
        with self.lock:
            if not self.decoder_running:
                if self.has_status_text() or self.status_overlay_drawn:
                    if not self.image_frame_drawn and not self.status_overlay_drawn:
                        self.fb[:] = array("H", [WHITE]) * (W * H)
                    if self.has_status_text() and not self.status_overlay_drawn:
                        self.status_backup_save_area()
                    self.draw_status_overlay()
                    self.status_overlay_drawn = self.has_status_text()
                    self.draw_toolbar()
                    self.push()
            elif self.decoder_type == "png" or self.gif_paused:
                self.draw_status_overlay()
                self.status_overlay_drawn = self.has_status_text()
                self.draw_toolbar()
                self.push()

    # -- settings ---------------------------------------------------------------------

    def set_toolbar_enabled(self, on: bool) -> None:
        with self.lock:
            self.toolbar_enabled = on
        self.refresh_toolbar()

    def set_toolbar_item(self, item: int, enabled: bool, right: bool) -> None:
        with self.lock:
            self.item_enabled[item] = enabled
            self.item_right[item] = right
        self.refresh_toolbar()

    def set_rssi_enabled(self, on: bool) -> None:
        with self.lock:
            self.rssi_enabled = on
        self.refresh_toolbar()

    def set_opacity(self, percent: int) -> None:
        with self.lock:
            self.opacity = min(percent, 100)
        self.refresh_toolbar()
        self.refresh()

    # -- whole-screen operations ------------------------------------------------------

    def overlay_state_reset(self) -> None:
        self.status_overlay_drawn = False
        self.toolbar_drawn = False
        self.toolbar_colors_valid = False
        self.toolbar_gif_backup_saved = False
        self.status_backup_saved = False
        self.status_colors_valid = False

    def push_framebuffer(self) -> None:
        """display_push_framebuffer: no top bar, no status box."""
        self.overlay_state_reset()
        self.push()

    def fill(self, rgb: tuple[int, int, int]) -> None:
        """AT+DC=RRGGBB (handle_sdc)"""
        self.stop_decoder()
        with self.lock:
            self.fb[:] = array("H", [fill565(*rgb)]) * (W * H)
            self.push_framebuffer()

    def clear_white(self) -> None:
        with self.lock:
            self.fb[:] = array("H", [WHITE]) * (W * H)
            self.push()

    def show_qr(self, text: str, caption: str) -> None:
        """qr_generate_and_display: scale 4, border 7, black on white, caption below."""
        import segno
        qr = segno.make(text, error="l", micro=False, boost_error=False)
        matrix = [list(row) for row in qr.matrix]
        n = len(matrix)
        size = n * 4 + 14
        self.stop_decoder()
        time.sleep(0.1)
        with self.lock:
            x0 = 0 if W - size < -1 else int((W - size) / 2)
            dy = H - size
            y0 = 0
            if dy > 0:
                y0 = dy // 4 if self.status_messages_enabled else dy // 2
            fb = self.fb
            fb[:] = array("H", [WHITE]) * (W * H)
            for my, row in enumerate(matrix):
                for mx, dark in enumerate(row):
                    if not dark:
                        continue
                    for sy in range(4):
                        py = 7 + my * 4 + sy
                        if py >= size or py + y0 >= H:
                            continue
                        for sx in range(4):
                            px = 7 + mx * 4 + sx
                            if px < size and px + x0 < W:
                                fb[(py + y0) * W + px + x0] = BLACK
            self.push_framebuffer()
            self.draw_text_centered(size + y0 + 2, caption, BLACK, WHITE)
            self.push_framebuffer()
            self.qr_displayed = True

    def draw_text_centered(self, y: int, text: str, color: int, bg: int) -> None:
        """display_draw_text_centered (font_ascii, glyph backgrounds unless bg is white)."""
        baseline = y + FONT_ASCII.ascent
        for line in text.split("\n"):
            tw = FONT_ASCII.width(line)
            x = 0 if W - tw < -1 else int((W - tw) / 2)
            for ch in line:
                g = FONT_ASCII.glyphs.get(ord(ch))
                adv = g.advance if g else 0
                if bg != WHITE and adv:
                    self.fill_rect(x, baseline - FONT_ASCII.ascent, adv, FONT_ASCII.line_height, bg)
                self.draw_glyph(FONT_ASCII, x, baseline, ord(ch), color)
                x += adv
            baseline += FONT_ASCII.line_height + 2

    # -- decoders ---------------------------------------------------------------------

    def is_running(self) -> bool:
        return self.decoder_running

    def stop_decoder(self) -> None:
        """image_decoder_stop"""
        t = self._thread
        if not self.decoder_running or t is None:
            return
        self._stop.set()
        t.join(0.6)
        with self.lock:
            self.decoder_running = False
            self.decoder_type = None
            self.current_path = ""
            self.status_backup = None
        self._thread = None

    def gif_pause(self) -> None:
        with self.lock:
            if self.decoder_type == "gif" and self.decoder_running:
                self.gif_paused = True

    def gif_resume(self) -> None:
        with self.lock:
            self.gif_paused = False

    def start(self, path: Path) -> bool:
        """image_display_start_decoder_task: .gif / .png only."""
        if self.decoder_running:
            self.stop_decoder()
            time.sleep(0.1)
        kind = path.suffix.lower()
        if not path.is_file() or kind not in (".gif", ".png"):
            return False
        try:
            data = path.read_bytes()
        except OSError:
            return False
        with self.lock:
            self.decoder_running = True
            self.decoder_type = kind[1:]
            self.overlay_state_reset()
            self.current_path = str(path)
            self.qr_displayed = False
        self._stop = threading.Event()
        target = self._run_gif if kind == ".gif" else self._run_png
        self._thread = threading.Thread(target=target, args=(data, self._stop), daemon=True,
                                        name=f"{kind[1:]}_decoder")
        self._thread.start()
        return True

    def _finish(self, stop: threading.Event) -> None:
        with self.lock:
            if stop is self._stop:
                self.decoder_running = False
                self.decoder_type = None
                self.current_path = ""
                self.status_backup = None

    def _run_png(self, data: bytes, stop: threading.Event) -> None:
        try:
            png = images.decode_png(data)
        except (images.ImageError, struct.error, IndexError) as e:
            log.warning("PNG decode failed: %s", e)
            self._finish(stop)
            return
        with self.lock:
            fb = self.fb
            for y, (row, drawn) in enumerate(zip(png.rows, png.drawn)):
                if stop.is_set():
                    break
                if drawn and y < H:
                    start = y * W
                    end = min(start + len(row), W * H)
                    fb[start:end] = array("H", row[:end - start])
                if y == H - 1:
                    # png_draw_callback, last panel row
                    self.status_backup_save_area()
                    self.draw_status_overlay()
                    self.status_overlay_drawn = self.has_status_text()
                    self.draw_toolbar()
                    self.image_frame_drawn = True
                    self.push()
        stop.wait()
        self._finish(stop)

    def _run_gif(self, data: bytes, stop: threading.Event) -> None:
        try:
            gif = images.decode_gif(data)
        except (images.ImageError, struct.error, IndexError) as e:
            log.warning("GIF decode failed: %s", e)
            self._finish(stop)
            return
        while not stop.is_set():
            for frame in gif.frames:
                while self.gif_paused and not stop.is_set():
                    stop.wait(0.05)
                if stop.is_set():
                    break
                t0 = time.monotonic()
                with self.lock:
                    self._gif_draw_frame(gif, frame)
                elapsed = int((time.monotonic() - t0) * 1000)
                stop.wait(max(1, max(1, frame.delay_ms) - elapsed) / 1000)
            if not self.gif_loop:
                break
        self._finish(stop)

    def _gif_draw_frame(self, gif: images.Gif, f: images.GifFrame) -> None:
        """GIFDraw for every line of one frame.

        The firmware pushes the frame to the panel in four 70-row chunks while it decodes
        (the top bar is drawn just before chunk 0 goes out) and the rest after the last
        line, together with the status box.
        """
        fb = self.fb
        if self.gif_needs_init:
            fb[:] = array("H", [0]) * (W * H)
            self.gif_background = f.palette[gif.background]
            self.gif_needs_init = False
        width = min(f.width, W)
        pal = f.palette
        chunks = 0
        toolbar_in_frame = False
        for src, line in zip(f.pixels, f.row_order):
            y = f.y + line
            if y >= H or f.x >= W:
                continue
            if line == 0 and f.disposal == 2:
                seg = array("H", [self.gif_background]) * f.width
                for r in range(f.height):
                    off = W * (f.y + r) + f.x
                    end = min(off + f.width, W * H)
                    if off < end:
                        fb[off:end] = seg[:end - off]
                    self._mirror_backups(f.y + r, f.x, f.width, seg)
            off = W * y + f.x
            if f.transparent is None:
                row = array("H", [pal[i] for i in src[:width]])
                end = min(off + width, W * H)
                fb[off:end] = row[:end - off]
                self._mirror_backups(y, f.x, width, row)
            else:
                t = f.transparent
                for idx in range(width):
                    i = src[idx]
                    if i != t and off + idx < W * H:
                        fb[off + idx] = pal[i]
                        self._mirror_pixel(y, f.x, width, idx, pal[i])
            if line == 0:
                chunks = 0
                toolbar_in_frame = False
            if chunks < 3 and (chunks + 1) * 70 - 1 <= y:
                if chunks == 0 and not toolbar_in_frame:
                    self.draw_toolbar()
                    toolbar_in_frame = True
                self.push(chunks * 70, chunks * 70 + 70)
                chunks += 1
            if line == f.height - 1:
                if not self.status_backup_saved:
                    self.status_backup_save_area()
                    self.status_backup_saved = self.status_backup is not None
                self.draw_status_overlay()
                if not toolbar_in_frame:
                    self.draw_toolbar()
                    toolbar_in_frame = True
                if chunks < 1:
                    self.push()
                else:
                    for c in range(chunks, 4):
                        self.push(c * 70, c * 70 + 70)
                self.image_frame_drawn = True

    def _row_slices(self, row: int, x: int, width: int):
        """toolbar_backup_row_ptr / status_backup_row_ptr: (buffer, offset, clipped width)."""
        if x < 0:
            return []
        w = W - x if width + x > W else width
        if w < 1:
            return []
        out = []
        if self.toolbar_backup is not None and 0 <= row < BAR_H:
            out.append((self.toolbar_backup, row * W + x, w))
        if (self.status_backup is not None
                and STATUS_AREA_TOP <= row < H - 32):
            out.append((self.status_backup, (row - STATUS_AREA_TOP) * W + x, w))
        return out

    def _mirror_backups(self, row: int, x: int, width: int, pixels: array) -> None:
        for buf, off, w in self._row_slices(row, x, width):
            n = min(w, len(pixels), len(buf) - off)
            if n > 0:
                buf[off:off + n] = pixels[:n]

    def _mirror_pixel(self, row: int, x: int, width: int, idx: int, c: int) -> None:
        for buf, off, w in self._row_slices(row, x, width):
            if idx < w and off + idx < len(buf):
                buf[off + idx] = c

    def run_toolbar_task(self, stop: threading.Event) -> None:
        while not stop.wait(3.0):
            self.toolbar_task_tick()


def qr_url(setup_url: str, device_id: str, ssid: str, password: str, name: str,
           firmware: str) -> str:
    """The setup URL encoded in the Wi-Fi QR code (FW 0x420225dc)."""
    q = urllib.parse.quote
    return (f"{setup_url or 'https://iot.busytag.com/s'}?v=1&id={device_id}&ssid={q(ssid)}"
            f"&pwd={q(password)}&n={q(name or ssid)}&fw={firmware}")

