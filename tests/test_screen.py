"""Display port (busytag_sim.screen / images): pixel-level checks against the firmware's
arithmetic."""
import struct
import tempfile
import time
import unittest
import zlib
from pathlib import Path

from busytag_sim import images
from busytag_sim.screen import (FONT_ASCII, FONT_TOOLBAR, H, W, Display, ToolbarData,
                                blend565, fill565)


def png(width, height, color_type, depth, rows, plte=b"", trns=None):
    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b))
    raw = b"".join(b"\0" + r for r in rows)
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth,
                                                          color_type, 0, 0, 0))
    if plte:
        out += chunk(b"PLTE", plte)
    if trns is not None:
        out += chunk(b"tRNS", trns)
    return out + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def gif(width, height, palette, frames, bg=0):
    """frames: (x, y, w, h, pixels, disposal, transparent, delay_cs); 4-colour palette."""
    out = b"GIF89a" + struct.pack("<HHBBB", width, height, 0x81, bg, 0)
    out += b"".join(bytes(c) for c in palette)
    for x, y, w, h, pixels, disposal, transparent, delay in frames:
        flags = disposal << 2 | (1 if transparent is not None else 0)
        out += b"\x21\xf9\x04" + struct.pack("<BHB", flags, delay, transparent or 0) + b"\0"
        out += b"\x2c" + struct.pack("<HHHHB", x, y, w, h, 0)
        # Uncompressed LZW: a clear code before every pixel keeps the code size at 3 bits.
        bits, nbits = 0, 0
        for code in [c for p in pixels for c in (4, p)] + [5]:
            bits |= code << nbits
            nbits += 3
        data = bits.to_bytes((nbits + 7) // 8, "little")
        out += b"\x02" + b"".join(bytes([len(data[i:i + 255])]) + data[i:i + 255]
                                  for i in range(0, len(data), 255)) + b"\0"
    return out + b";"


class Arithmetic(unittest.TestCase):
    def test_fill_rounds(self):
        self.assertEqual(fill565(255, 255, 255), 0xFFFF)
        self.assertEqual(fill565(0x80, 0x80, 0x80), (16 << 11) | (32 << 5) | 16)

    def test_blend(self):
        self.assertEqual(blend565(0, 0xFFFF, 51), (24 << 11) | (50 << 5) | 24)
        self.assertEqual(blend565(0xFFFF, 0, 255), 0xFFFF)

    def test_fonts(self):
        self.assertEqual(len(FONT_ASCII.glyphs), 95)
        self.assertEqual(len(FONT_TOOLBAR.glyphs), 26)
        self.assertEqual(FONT_TOOLBAR.width("12:34"), 49)
        self.assertEqual(FONT_ASCII.width("dBm"), 7 + 7 + 10)


class Decoders(unittest.TestCase):
    def test_png_truecolour_truncates_and_ignores_alpha(self):
        p = images.decode_png(png(2, 1, 6, 8, [bytes([255, 128, 7, 0, 8, 4, 255, 255])]))
        self.assertEqual(p.rows[0], [(31 << 11) | (32 << 5) | 0, (1 << 11) | (1 << 5) | 31])

    def test_png_palette_alpha_premultiplied(self):
        p = images.decode_png(png(2, 1, 3, 8, [b"\x00\x01"], plte=bytes([255, 255, 255] * 2),
                                  trns=b"\x00"))
        self.assertEqual(p.rows[0], [0, 0xFFFF])     # transparent entry -> black

    def test_png_grey16_draws_nothing(self):
        p = images.decode_png(png(1, 1, 0, 16, [b"\xff\xff"]))
        self.assertEqual(p.drawn, [False])

    def test_gif_frames(self):
        g = images.decode_gif(gif(2, 2, [(0, 0, 0), (255, 0, 0), (0, 255, 0), (0, 0, 255)],
                                  [(0, 0, 2, 2, [1, 2, 3, 0], 0, None, 10)]))
        self.assertEqual(g.frames[0].pixels, [b"\x01\x02", b"\x03\x00"])
        self.assertEqual(g.frames[0].delay_ms, 100)


class Screen(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Display(lambda: ToolbarData(temp_c=34))
        self.d.update_toolbar_state()

    def tearDown(self):
        self.d.stop_decoder()
        self.tmp.cleanup()

    def write(self, name, data):
        p = Path(self.tmp.name) / name
        p.write_bytes(data)
        return p

    def wait_frame(self):
        deadline = time.monotonic() + 3
        v = self.d.lcd_version
        while self.d.lcd_version == v and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_dc_overwrites_bar_until_next_tick(self):
        self.d.fill((0, 0, 255))
        self.assertEqual(set(self.d.lcd), {0x001F})
        self.d.toolbar_task_tick()
        bar = self.d.lcd[:30 * W]
        self.assertNotEqual(set(bar), {0x001F})            # bar back (darkened, clock)
        self.assertEqual(set(self.d.lcd[30 * W:]), {0x001F})
        self.assertEqual(self.d.lcd[0], blend565(0, 0x001F, 20 * 255 // 100))

    def test_clock_position(self):
        self.d.fill((0, 0, 0))
        self.d.toolbar_task_tick()
        w = FONT_TOOLBAR.width(self.d.clock_text)
        x0 = W - 30 - w
        cols = {i % W for i in range(30 * W) if self.d.lcd[i] == 0xFFFF}
        self.assertTrue(cols)
        self.assertGreaterEqual(min(cols), 30)          # Wi-Fi slash on the left
        right = {c for c in cols if c >= 120}
        self.assertGreaterEqual(min(right), x0)
        self.assertLess(max(right), W - 30)

    def test_status_box(self):
        self.d.status_messages_enabled = True
        self.d.clear_white()
        self.d.set_status(0, "Hello")
        lcd = self.d.lcd
        box_top, box_bottom = H - 32 - 20, H - 32
        grey = blend565(0, 0xFFFF, 51)
        self.assertEqual(lcd[(box_top - 1) * W], 0xFFFF)
        self.assertEqual(lcd[box_top * W], grey)
        self.assertEqual(lcd[(box_bottom - 1) * W], grey)
        self.assertEqual(lcd[box_bottom * W], 0xFFFF)
        text = [i for i in range(box_top * W, box_bottom * W) if lcd[i] not in (grey,)]
        self.assertTrue(text)                    # black text on the light box
        self.d.clear_status()
        self.assertEqual(lcd[box_top * W], 0xFFFF)

    def test_status_split(self):
        self.assertEqual(Display.split_status("x" * 40), ("x" * 39, ""))
        msg = "Receiving: a_rather_long_name.png (42%) 97.3 KB/s"
        l1, l2 = Display.split_status(msg)
        self.assertEqual(l1, "Receiving: a_rather_long_name.png (42%)")
        self.assertEqual(l2, "97.3 KB/s")

    def test_png_shown_top_left_unscaled(self):
        rows = [bytes([255, 0, 0] * 10)] * 280
        self.d.start(self.write("a.png", png(10, 280, 2, 8, rows)))
        self.wait_frame()
        self.assertEqual(self.d.fb[100 * W + 5], 0xF800)
        self.assertEqual(self.d.fb[100 * W + 10], 0)       # rest of the row untouched

    def test_short_png_not_pushed(self):
        self.d.clear_white()
        v = self.d.lcd_version
        self.d.start(self.write("s.png", png(4, 4, 2, 8, [bytes(12)] * 4)))
        time.sleep(0.3)
        self.assertEqual(self.d.lcd_version, v)
        self.assertEqual(self.d.fb[0], 0)                  # framebuffer has it

    def test_gif_transparency_and_disposal(self):
        pal = [(0, 0, 0), (255, 0, 0), (0, 255, 0), (0, 0, 255)]
        data = gif(240, 280, pal, [
            (0, 0, 240, 280, [1] * (240 * 280), 0, None, 50),
            (0, 100, 2, 1, [0, 2], 0, 0, 50),     # index 0 transparent
        ])
        self.d.toolbar_enabled = False
        self.d.start(self.write("g.gif", data))
        deadline = time.monotonic() + 5
        while self.d.lcd[100 * W + 1] != 0x07E0 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.d.lcd[100 * W + 1], 0x07E0)
        self.assertEqual(self.d.lcd[100 * W + 0], 0xF800)  # transparent: red kept


if __name__ == "__main__":
    unittest.main()
