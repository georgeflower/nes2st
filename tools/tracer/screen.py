"""Pictures of the NES screen from the tracer's PPU, for checking where a
trace is in the game.

The tracer's PPU only keeps registers and memory, so a picture is drawn
afterwards: the PPU state is copied at the start of the frame, the scroll
register writes during the frame are logged with their CPU cycle, and the
frame is then drawn line by line. That gets scroll splits (Zelda's status
bar) right to the line. Not modelled: writes to VRAM, palette or the mask
register in the middle of the frame, the 8-sprites-per-line limit, colour
emphasis and greyscale.
"""

import struct
import zlib

# a common 2C02 palette, RGB
NES_PALETTE = [int(h, 16) for h in """
7C7C7C 0000FC 0000BC 4428BC 940084 A80020 A81000 881400 503000 007800 006800 005800 004058 000000 000000 000000
BCBCBC 0078F8 0058F8 6844FC D800CC E40058 F83800 E45C10 AC7C00 00B800 00A800 00A844 008888 000000 000000 000000
F8F8F8 3CBCFC 6888FC 9878F8 F878F8 F85898 F87858 FCA044 F8B800 B8F818 58D854 58F898 00E8D8 787878 000000 000000
FCFCFC A4E4FC B8B8F8 D8B8F8 F8B8F8 F8A4C0 F0D0B0 FCE0A8 F8D878 D8F878 B8F8B8 B8F8D8 00FCFC F8D8F8 000000 000000
""".split()]


class FrameState:
    """What the PPU looks like at the start of a frame."""

    def __init__(self, nes):
        p = nes.ppu
        self.ctrl, self.mask = p.ctrl, p.mask
        self.t, self.fine_x, self.w = p.t, p.fine_x, p.w
        self.oam = bytes(p.oam)
        self.palette = bytes(p.palette)
        # the four nametables as the PPU sees them (mirroring applied)
        self.nt = bytes(p.vram_read(0x2000 + i) for i in range(0x1000))
        self.chr = bytes(p.vram_read(i) for i in range(0x2000))
        self.start = nes._frame_start
        self.cycles_per_line = nes.cycles_per_line


def _tile_row(chr_, base, tile, row):
    lo = chr_[base + tile * 16 + row]
    hi = chr_[base + tile * 16 + row + 8]
    return [((lo >> (7 - b)) & 1) | (((hi >> (7 - b)) & 1) << 1) for b in range(8)]


def render(st, log):
    """Draw a frame: returns 256*240 palette indices (0-63).
    `log` is [(cpu cycle, register, value)] for $2000/$2005/$2006 writes
    and $2002 reads (value None) during the frame."""
    events = log  # already in order
    ei = 0
    ctrl, t, fine_x, w = st.ctrl, st.t, st.fine_x, st.w
    v = t
    pal = st.palette
    backdrop = pal[0] & 0x3F
    out = bytearray([backdrop]) * (256 * 240)
    bg_opaque = bytearray(256 * 240)
    show_bg, show_spr = st.mask & 0x08, st.mask & 0x10
    for y in range(240):
        line_start = st.start + y * st.cycles_per_line
        while ei < len(events) and events[ei][0] < line_start:
            _, reg, val = events[ei]
            ei += 1
            if reg == 2:
                w = False
            elif reg == 0:
                ctrl = val
                t = (t & 0x73FF) | ((val & 3) << 10)
            elif reg == 5:
                if not w:
                    t = (t & 0x7FE0) | (val >> 3)
                    fine_x = val & 7
                else:
                    t = (t & 0x0C1F) | ((val & 7) << 12) | ((val & 0xF8) << 2)
                w = not w
            elif reg == 6:
                if not w:
                    t = (t & 0x00FF) | ((val & 0x3F) << 8)
                else:
                    t = (t & 0x7F00) | val
                    v = t
                w = not w
        if y == 0:
            v = t
        else:
            v = (v & ~0x041F) | (t & 0x041F)
        if show_bg:
            base = 0x1000 if ctrl & 0x10 else 0
            fy = (v >> 12) & 7
            cy = (v >> 5) & 31
            ntv = (v >> 11) & 1
            x_off = (v & 31) * 8 + fine_x + ((v >> 10) & 1) * 256
            row = y * 256
            for x in range(0 if st.mask & 0x02 else 8, 256):
                sx = (x_off + x) & 511
                nth = sx >> 8
                cx = (sx & 255) >> 3
                nt = (ntv << 1 | nth) * 0x400
                tile = st.nt[nt + cy * 32 + cx] if cy < 30 else 0
                attr = st.nt[nt + 0x3C0 + (cy >> 2) * 8 + (cx >> 2)] if cy < 30 else 0
                shift = ((cy & 2) << 1) | (cx & 2)
                pbits = (attr >> shift) & 3
                a = base + tile * 16 + fy
                bit = 7 - (sx & 7)
                c = ((st.chr[a] >> bit) & 1) | (((st.chr[a + 8] >> bit) & 1) << 1)
                if c:
                    out[row + x] = pal[pbits * 4 + c] & 0x3F
                    bg_opaque[row + x] = 1
        # next line: fine y, then coarse y (wrapping at 30 into the other table)
        if (v & 0x7000) != 0x7000:
            v += 0x1000
        else:
            v &= ~0x7000
            cy = (v >> 5) & 31
            if cy == 29:
                cy = 0
                v ^= 0x0800
            elif cy == 31:
                cy = 0
            else:
                cy += 1
            v = (v & ~0x03E0) | (cy << 5)
    if show_spr:
        tall = st.ctrl & 0x20
        sbase = 0x1000 if st.ctrl & 0x08 else 0
        # draw from the back so lower-numbered sprites end up in front
        for i in range(63, -1, -1):
            sy, tile, attr, sx = st.oam[i * 4:i * 4 + 4]
            sy += 1
            if sy >= 240:
                continue
            h = 16 if tall else 8
            for r in range(h):
                yy = sy + r
                if yy >= 240:
                    break
                rr = (h - 1 - r) if attr & 0x80 else r
                if tall:
                    base = 0x1000 if tile & 1 else 0
                    tt = (tile & 0xFE) + (rr >> 3)
                    bits = _tile_row(st.chr, base, tt, rr & 7)
                else:
                    bits = _tile_row(st.chr, sbase, tile, rr)
                if attr & 0x40:
                    bits.reverse()
                for b, c in enumerate(bits):
                    xx = sx + b
                    if not c or xx >= 256 or (xx < 8 and not st.mask & 0x04):
                        continue
                    k = yy * 256 + xx
                    if attr & 0x20 and bg_opaque[k]:
                        continue
                    out[k] = pal[0x10 + (attr & 3) * 4 + c] & 0x3F
    return out


def write_png(path, indices, scale=2, width=256, height=240):
    rows = []
    for y in range(height):
        line = bytearray()
        for x in range(width):
            rgb = NES_PALETTE[indices[y * width + x]]
            line += bytes(((rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255)) * scale
        rows.extend([b"\x00" + bytes(line)] * scale)
    raw = b"".join(rows)

    def chunk(kind, data):
        c = kind + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)
    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", width * scale, height * scale, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 6))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)
