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
        # CHR ROM that the mapper banks during the frame: a copy of the
        # mapper, fed the mapper writes logged during the frame
        self.mapper = None
        if not nes.cart.chr_ram and type(nes.mapper).__name__ not in ("NROM", "UxROM", "AxROM"):
            self.mapper = _clone(nes.mapper)
            self.chr_rom = (bytes(nes.cart.chr) if isinstance(nes.cart.chr, bytearray)
                            else nes.cart.chr)     # (CHR RAM next to the ROM: as it is now)
        self.start = nes._frame_start
        self.cycles_per_line = nes.cycles_per_line


def _clone(m):
    import copy
    c = copy.copy(m)
    for k, v in vars(m).items():
        if isinstance(v, list):
            setattr(c, k, list(v))
    return c


def render(st, log):
    """Draw a frame: returns 256*240 palette indices (0-63).
    `log` is [(cpu cycle, register, value)] for $2000/$2005/$2006 writes,
    $2002 reads (value None) and mapper writes (register "map") during the
    frame."""
    m = getattr(st, "mapper", None)
    if m is not None and hasattr(m, "ppu_fetch"):
        # MMC2 latches keep what the last frame's fetches left in them; the
        # tracer does not draw every frame, so take them from this frame
        # drawn once (the same tiles a frame earlier, as a rule)
        first = _clone(m)
        st.mapper = first
        _render(st, log)
        start = _clone(m)
        start.latch = first.latch if isinstance(first.latch, int) else list(first.latch)
        st.mapper = start
    return _render(st, log)


def _render(st, log):
    events = log  # already in order
    ei = 0
    ctrl, t, fine_x, w = st.ctrl, st.t, st.fine_x, st.w
    v = t
    pal = st.palette
    backdrop = pal[0] & 0x3F
    out = bytearray([backdrop]) * (256 * 240)
    bg_opaque = bytearray(256 * 240)
    show_bg, show_spr = st.mask & 0x08, st.mask & 0x10
    m = getattr(st, "mapper", None)
    if m is None:
        chr_ = st.chr

        def fetch(a):
            return chr_[a]
    else:
        rom = st.chr_rom
        latch = getattr(m, "ppu_fetch", None)

        def fetch(a):
            b = rom[m.chr_offset(a)]
            if latch is not None:
                latch(a)
            return b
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
            elif reg == "map" and m is not None:
                m.write(val[0], val[1], val[2])
        if y == 0:
            v = t
        else:
            v = (v & ~0x041F) | (t & 0x041F)
        row = y * 256
        if show_bg:
            base = 0x1000 if ctrl & 0x10 else 0
            fy = (v >> 12) & 7
            cy = (v >> 5) & 31
            ntv = (v >> 11) & 1
            x_off = (v & 31) * 8 + fine_x + ((v >> 10) & 1) * 256
            first = 0 if st.mask & 0x02 else 8
            # the 33 tiles the line touches, fetched in order
            for k in range(33):
                sx0 = (x_off - fine_x + k * 8) & 511
                nth = sx0 >> 8
                cx = (sx0 & 255) >> 3
                nt = (ntv << 1 | nth) * 0x400
                tile = st.nt[nt + cy * 32 + cx] if cy < 30 else 0
                attr = st.nt[nt + 0x3C0 + (cy >> 2) * 8 + (cx >> 2)] if cy < 30 else 0
                shift = ((cy & 2) << 1) | (cx & 2)
                pb = ((attr >> shift) & 3) * 4
                a = base + tile * 16 + fy
                lo = fetch(a)
                hi = fetch(a + 8)
                for bx in range(8):
                    x = k * 8 + bx - fine_x
                    if x < first or x > 255:
                        continue
                    bit = 7 - bx
                    c = ((lo >> bit) & 1) | (((hi >> bit) & 1) << 1)
                    if c:
                        out[row + x] = pal[pb + c] & 0x3F
                        bg_opaque[row + x] = 1
        if show_spr:
            _sprites_line(st, y, ctrl, fetch, out, bg_opaque)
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
    return out


def _sprites_line(st, y, ctrl, fetch, out, bg_opaque):
    """The sprites on line y (all of them, no 8-a-line limit); lower-numbered
    sprites in front."""
    tall = ctrl & 0x20
    h = 16 if tall else 8
    sbase = 0x1000 if ctrl & 0x08 else 0
    row = y * 256
    rows = []
    for i in range(64):
        sy, tile, attr, sx = st.oam[i * 4:i * 4 + 4]
        r = y - (sy + 1)
        if not 0 <= r < h:
            continue
        rr = (h - 1 - r) if attr & 0x80 else r
        if tall:
            base = 0x1000 if tile & 1 else 0
            a = base + ((tile & 0xFE) + (rr >> 3)) * 16 + (rr & 7)
        else:
            a = sbase + tile * 16 + rr
        rows.append((sx, attr, fetch(a), fetch(a + 8)))
    for sx, attr, lo, hi in reversed(rows):
        for b in range(8):
            bit = b if attr & 0x40 else 7 - b
            c = ((lo >> bit) & 1) | (((hi >> bit) & 1) << 1)
            xx = sx + b
            if not c or xx >= 256 or (xx < 8 and not st.mask & 0x04):
                continue
            k = row + xx
            if attr & 0x20 and bg_opaque[k]:
                continue
            out[k] = st.palette[0x10 + (attr & 3) * 4 + c] & 0x3F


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
