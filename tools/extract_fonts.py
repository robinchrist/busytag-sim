"""Extract the two bitmap fonts from a BusyTag firmware image (file_server.bin, v3.0).

    python tools/extract_fonts.py /path/to/file_server.bin > busytag_sim/assets/fonts.json

Addresses are for firmware 3.0 (ESP-IDF 5.5.1 build of 2026-07-07): the literal-pool
entries that display_draw_text_centered (0x42019758) and display_draw_toolbar
(0x42017ab0) load the font_t pointers from. font_t is {glyphs, glyph_count, bitmap,
ascent, descent, line_height}; glyph_t is {u16 codepoint; u8 w, h; s8 x_off, y_off;
u8 advance, pad; u16 bitmap_offset}; the bitmap is one coverage byte per pixel.
"""
import json
import struct
import sys

# (file offset, load address, size) of the image segments that hold the data.
SEGMENTS = [(0x20, 0x3C100020, 0x67208), (0x67230, 0x3FC9FB00, 0x8DE8),
            (0x70020, 0x42000020, 0xF5D20)]
FONT_LITERALS = {"ascii": 0x42001E64, "toolbar": 0x42001EDC}


def main(path: str) -> None:
    image = open(path, "rb").read()

    def read(addr: int, n: int) -> bytes:
        for off, base, size in SEGMENTS:
            if base <= addr and addr + n <= base + size:
                return image[off + addr - base:off + addr - base + n]
        raise ValueError(f"address {addr:#x} not mapped")

    def u32(addr: int) -> int:
        return struct.unpack("<I", read(addr, 4))[0]

    fonts = {}
    for name, literal in FONT_LITERALS.items():
        glyphs, count, bitmap, ascent, descent, line_height = struct.unpack(
            "<6i", read(u32(literal), 24))
        out = {}
        for i in range(count):
            cp, w, h, xo, yo, adv, _pad, off = struct.unpack(
                "<HBBbbBBH", read(glyphs + 10 * i, 10))
            out[str(cp)] = [w, h, xo, yo, adv, read(bitmap + off, w * h).hex() if w * h else ""]
        fonts[name] = {"ascent": ascent, "descent": descent, "line_height": line_height,
                       "glyphs": out}
    json.dump(fonts, sys.stdout, separators=(",", ":"))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main(sys.argv[1])
