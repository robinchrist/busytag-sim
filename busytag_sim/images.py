"""PNG and GIF decoding as the firmware's decoders do it (PNGdec / AnimatedGIF, v3.0).

Both decoders hand raw data to the display code, which writes it into the RGB565
framebuffer. The conversions follow the firmware:

PNG (PNGRGB565 with background 0xFFFFFFFF, i.e. no blending; FW 0x42024bb8):
- truecolour and truecolour+alpha: channels truncated (r>>3, g>>2, b>>3), alpha ignored
- greyscale: 8-bit only (other depths draw nothing); grey+alpha: grey premultiplied by alpha
- palette: truncated; 8-bit palette with tRNS: premultiplied by alpha (transparent = black)
- 1-bit palette: the loop steps 4 pixels per byte but writes 8, so each row writes twice
  its width (the extra pixels come from the bytes after the row; here zeros)
- interlaced PNGs are not supported by PNGdec: nothing is drawn

GIF (AnimatedGIF with an RGB565 palette, one draw call per line; FW 0x42018338): frames
are returned raw (rectangle, palette indices, disposal, transparency, delay); the
compositing is done by the display code exactly as GIFDraw does it.
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass


def rgb565(r: int, g: int, b: int) -> int:
    return (r >> 3) << 11 | (g >> 2) << 5 | (b >> 3)


class ImageError(ValueError):
    pass


# -- PNG ----------------------------------------------------------------------------

@dataclass
class Png:
    width: int
    height: int
    rows: list[list[int]]     # RGB565 pixels per row, as written to the framebuffer
    drawn: list[bool]         # False: PNGRGB565 writes nothing for this row type


def _unfilter(raw: bytes, width: int, height: int, bpp_bits: int) -> list[bytes]:
    stride = (width * bpp_bits + 7) // 8
    bpp = max(1, bpp_bits // 8)
    rows = []
    prev = bytearray(stride)
    pos = 0
    for _ in range(height):
        if pos + 1 + stride > len(raw):
            raise ImageError("truncated PNG data")
        ftype = raw[pos]
        line = bytearray(raw[pos + 1:pos + 1 + stride])
        pos += 1 + stride
        if ftype == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else b if pb <= pc else c
                line[i] = (line[i] + pred) & 0xFF
        elif ftype != 0:
            raise ImageError(f"bad PNG filter {ftype}")
        rows.append(bytes(line))
        prev = line
    return rows


def decode_png(data: bytes) -> Png:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ImageError("not a PNG")
    pos = 8
    ihdr = None
    palette = b""
    trns: bytes | None = None
    idat = bytearray()
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", body)
        elif ctype == b"PLTE":
            palette = body
        elif ctype == b"tRNS":
            trns = body
        elif ctype == b"IDAT":
            idat += body
        elif ctype == b"IEND":
            break
    if ihdr is None:
        raise ImageError("no IHDR")
    width, height, depth, ctype_px, _comp, _filt, interlace = ihdr
    if interlace:
        raise ImageError("interlaced PNG not supported")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype_px)
    if channels is None:
        raise ImageError(f"bad colour type {ctype_px}")
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error as e:
        raise ImageError(str(e)) from None
    lines = _unfilter(raw, width, height, depth * channels)
    has_alpha = ctype_px in (4, 6) or trns is not None

    pal = [(palette[i], palette[i + 1], palette[i + 2]) for i in range(0, len(palette) - 2, 3)]
    pal += [(0, 0, 0)] * (256 - len(pal))
    alpha = list(trns or b"")[:256] if ctype_px == 3 else []
    alpha += [255] * (256 - len(alpha))
    pal565 = [rgb565(*c) for c in pal]
    pal565_alpha = [((r * a) & 0xF800) | (((g * a) >> 10) << 5) | ((b * a) >> 11)
                    for (r, g, b), a in zip(pal, alpha)]

    rows: list[list[int]] = []
    drawn: list[bool] = []
    for line in lines:
        out: list[int] = []
        ok = True
        if ctype_px == 6:
            # Firmware loop: stride 4 regardless of bit depth.
            out = [rgb565(line[i], line[i + 1], line[i + 2])
                   for i in range(0, min(len(line), width * 4) - 3, 4)]
        elif ctype_px == 2:
            out = [rgb565(line[i], line[i + 1], line[i + 2])
                   for i in range(0, min(len(line), width * 3) - 2, 3)]
        elif ctype_px == 0:
            if depth == 8:
                out = [rgb565(v, v, v) for v in line[:width]]
            else:
                ok = False
        elif ctype_px == 4:
            out = [rgb565(*(((line[i] * line[i + 1]) >> 8),) * 3)
                   for i in range(0, min(len(line), width * 2) - 1, 2)]
        else:  # palette
            if depth == 8:
                table = pal565_alpha if has_alpha else pal565
                out = [table[v] for v in line[:width]]
            elif depth == 4:
                for x in range(0, width, 2):
                    v = line[x // 2] if x // 2 < len(line) else 0
                    out += [pal565[v >> 4], pal565[v & 15]]
            elif depth == 2:
                for x in range(0, width, 4):
                    v = line[x // 4] if x // 4 < len(line) else 0
                    out += [pal565[(v >> s) & 3] for s in (6, 4, 2, 0)]
            elif depth == 1:
                for k in range((width + 3) // 4):
                    v = line[k] if k < len(line) else 0
                    out += [pal565[(v >> s) & 1] for s in range(7, -1, -1)]
            else:
                ok = False
        rows.append(out)
        drawn.append(ok)
    return Png(width, height, rows, drawn)


# -- GIF ----------------------------------------------------------------------------

@dataclass
class GifFrame:
    x: int
    y: int
    width: int
    height: int
    palette: list[int]          # RGB565
    pixels: list[bytes]         # palette indices, one entry per row, in draw order
    row_order: list[int]        # frame row of each entry (interlaced GIFs differ)
    disposal: int
    transparent: int | None
    delay_ms: int


@dataclass
class Gif:
    width: int
    height: int
    background: int             # logical screen background index
    frames: list[GifFrame]


def _lzw(data: bytes, min_size: int, count: int) -> bytes:
    clear = 1 << min_size
    end = clear + 1
    size = min_size + 1
    table: list[bytes] = [bytes([i]) for i in range(clear)] + [b"", b""]
    out = bytearray()
    prev: bytes | None = None
    bitpos = 0
    nbits = len(data) * 8
    while bitpos + size <= nbits and len(out) < count:
        byte = bitpos >> 3
        chunk = int.from_bytes(data[byte:byte + 3], "little")
        code = (chunk >> (bitpos & 7)) & ((1 << size) - 1)
        bitpos += size
        if code == clear:
            size = min_size + 1
            table = table[:clear + 2]
            prev = None
            continue
        if code == end:
            break
        if code < len(table):
            entry = table[code]
            if prev is not None:
                table.append(prev + entry[:1])
        elif prev is not None:
            entry = prev + prev[:1]
            table.append(entry)
        else:
            break
        out += entry
        prev = entry
        if len(table) == (1 << size) and size < 12:
            size += 1
    if len(out) < count:
        out += bytes(count - len(out))
    return bytes(out[:count])


def decode_gif(data: bytes) -> Gif:
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        raise ImageError("not a GIF")
    width, height, flags, bg, _aspect = struct.unpack("<HHBBB", data[6:13])
    pos = 13
    gct: list[int] = []
    if flags & 0x80:
        n = 2 << (flags & 7)
        gct = [rgb565(data[pos + 3 * i], data[pos + 3 * i + 1], data[pos + 3 * i + 2])
               for i in range(n)]
        pos += 3 * n
    frames: list[GifFrame] = []
    disposal, transparent, delay = 0, None, 0
    while pos < len(data):
        block = data[pos]
        pos += 1
        if block == 0x3B:
            break
        if block == 0x21:
            label = data[pos]
            pos += 1
            if label == 0xF9 and data[pos] >= 4:
                pflags, delay_cs, tindex = struct.unpack("<BHB", data[pos + 1:pos + 5])
                disposal = (pflags >> 2) & 7
                transparent = tindex if pflags & 1 else None
                delay = delay_cs * 10
            while pos < len(data) and data[pos]:
                pos += data[pos] + 1
            pos += 1
        elif block == 0x2C:
            fx, fy, fw, fh, fflags = struct.unpack("<HHHHB", data[pos:pos + 9])
            pos += 9
            palette = gct
            if fflags & 0x80:
                n = 2 << (fflags & 7)
                palette = [rgb565(data[pos + 3 * i], data[pos + 3 * i + 1], data[pos + 3 * i + 2])
                           for i in range(n)]
                pos += 3 * n
            min_size = data[pos]
            pos += 1
            lzw = bytearray()
            while pos < len(data) and data[pos]:
                lzw += data[pos + 1:pos + 1 + data[pos]]
                pos += data[pos] + 1
            pos += 1
            pixels = _lzw(bytes(lzw), min_size, fw * fh)
            rows = [pixels[r * fw:(r + 1) * fw] for r in range(fh)]
            if fflags & 0x40:
                order = (list(range(0, fh, 8)) + list(range(4, fh, 8)) + list(range(2, fh, 4))
                         + list(range(1, fh, 2)))
            else:
                order = list(range(fh))
            palette = palette + [0] * (256 - len(palette))
            frames.append(GifFrame(fx, fy, fw, fh, palette, rows, order, disposal,
                                   transparent, delay))
            disposal, transparent, delay = 0, None, 0
        else:
            raise ImageError(f"bad GIF block {block:#x}")
    if not frames:
        raise ImageError("GIF has no frames")
    return Gif(width, height, bg, frames)
