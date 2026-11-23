"""The Atari ST program: PRG layout, disk image, and the 68000 PPU and
renderer run in Unicorn against the tracer's picture of the same frame."""
import os
import struct
import tempfile
import unittest

from tests.romgen import Asm, ines
from tests.test_translator import trace_of
from tools.st.build import build_program, reloc_table
from tools.st.disk import make_disk, read_disk_file
from tools.st.harness import StHarness
from tools.st.runtime_st import st_colour
from tools.tracer.nes import NES
from tools.tracer.screen import FrameState, render

PALETTE = [0x0F, 0x16, 0x27, 0x18, 0x0F, 0x1A, 0x2A, 0x0A, 0x0F, 0x12, 0x22, 0x32,
           0x0F, 0x14, 0x24, 0x34,
           0x0F, 0x30, 0x21, 0x11, 0x0F, 0x16, 0x2A, 0x32, 0x0F, 0x27, 0x0A, 0x14,
           0x0F, 0x34, 0x18, 0x22]
TILES = [
    [0xFF] * 8 + [0x00] * 8,                     # 1: colour 1
    [0x00] * 8 + [0xFF] * 8,                     # 2: colour 2
    [0xFF] * 8 + [0xFF] * 8,                     # 3: colour 3
    [0xAA, 0x55] * 4 + [0xCC, 0x33] * 4,         # 4: mixed
    [0x18, 0x3C, 0x7E, 0xFF, 0x18, 0x18, 0x18, 0x00,
     0x00, 0x18, 0x3C, 0x18, 0x00, 0x18, 0x00, 0x00],   # 5: arrow (sprite)
    [0x81, 0x42, 0x24, 0x18, 0x18, 0x24, 0x42, 0x81,
     0xF0, 0xF0, 0xF0, 0xF0, 0x0F, 0x0F, 0x0F, 0x0F],   # 6: cross
]
SPRITES = [(40, 5, 0x00, 60), (80, 5, 0x41, 100), (120, 6, 0x82, 13), (150, 6, 0x03, 250),
           (60, 6, 0xC1, 129), (100, 5, 0x02, 0)]


def picture_rom(scroll_x=0, scroll_y=5, split_x=None):
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("CLD"); op("LDX", "imm", 0xFF); op("TXS")
    op("LDA", "imm", 0); op("STA", "abs", 0x2000); op("STA", "abs", 0x2001)
    for w in ("vw1", "vw2"):
        L(w); op("BIT", "abs", 0x2002); op("BPL", "rel", w)
    # palette
    op("LDA", "imm", 0x3F); op("STA", "abs", 0x2006); op("LDA", "imm", 0); op("STA", "abs", 0x2006)
    op("LDX", "imm", 0)
    L("pal"); op("LDA", "absx", "paldata"); op("STA", "abs", 0x2007); op("INX")
    op("CPX", "imm", 32); op("BNE", "rel", "pal")
    # tiles 1.. into CHR RAM
    op("LDA", "imm", 0x00); op("STA", "abs", 0x2006); op("LDA", "imm", 0x10); op("STA", "abs", 0x2006)
    op("LDX", "imm", 0)
    L("chr"); op("LDA", "absx", "tiledata"); op("STA", "abs", 0x2007); op("INX")
    op("CPX", "imm", 16 * len(TILES)); op("BNE", "rel", "chr")
    # nametable: diagonal stripes of tiles 1-4, 30 rows
    op("LDA", "imm", 0x20); op("STA", "abs", 0x2006); op("LDA", "imm", 0); op("STA", "abs", 0x2006)
    op("LDA", "imm", 0); op("STA", "zp", 0x10)            # row
    L("row"); op("LDX", "imm", 0)
    L("col"); op("TXA"); op("CLC"); op("ADC", "zp", 0x10); op("AND", "imm", 3)
    op("CLC"); op("ADC", "imm", 1); op("STA", "abs", 0x2007)
    op("INX"); op("CPX", "imm", 32); op("BNE", "rel", "col")
    op("INC", "zp", 0x10); op("LDA", "zp", 0x10); op("CMP", "imm", 30); op("BNE", "rel", "row")
    op("LDX", "imm", 64)
    L("attr"); op("LDA", "imm", 0xE4); op("STA", "abs", 0x2007); op("DEX"); op("BNE", "rel", "attr")
    # OAM in RAM
    op("LDX", "imm", 0); op("LDA", "imm", 0xFF)
    L("oamclr"); op("STA", "absx", 0x0200); op("INX"); op("BNE", "rel", "oamclr")
    op("LDX", "imm", 0)
    L("oamset"); op("LDA", "absx", "sprdata"); op("STA", "absx", 0x0200); op("INX")
    op("CPX", "imm", 4 * len(SPRITES)); op("BNE", "rel", "oamset")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    op("LDA", "imm", 0x1E); op("STA", "abs", 0x2001)
    if split_x is None:
        L("idle"); op("JMP", "abs", "idle")
    else:   # a status bar: wait for sprite 0, then scroll the rest
        L("main")
        L("s0c"); op("BIT", "abs", 0x2002); op("BVS", "rel", "s0c")
        L("s0s"); op("BIT", "abs", 0x2002); op("BVC", "rel", "s0s")
        op("LDA", "imm", split_x); op("STA", "abs", 0x2005)
        op("LDA", "imm", 0); op("STA", "abs", 0x2005)
        op("LDA", "imm", 0); op("STA", "zp", 0x11)
        L("wnmi"); op("LDA", "zp", 0x11); op("BEQ", "rel", "wnmi")
        op("JMP", "abs", "main")
    L("nmi")
    op("PHA")
    op("INC", "zp", 0x11)
    op("LDA", "imm", 2); op("STA", "abs", 0x4014)
    op("LDA", "abs", 0x2002)
    op("LDA", "imm", scroll_x); op("STA", "abs", 0x2005)
    op("LDA", "imm", scroll_y); op("STA", "abs", 0x2005)
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    op("PLA"); op("RTI")
    L("irq"); op("RTI")
    L("paldata"); a.byte(*PALETTE)
    L("tiledata"); a.byte(*[b for t in TILES for b in t])
    L("sprdata"); a.byte(*[b for s in SPRITES for b in s])
    code = a.assemble()
    bank = bytearray(0x4000)
    bank[:len(code)] = code
    lab = a.labels
    bank[0x3FFA:0x4000] = bytes([lab["nmi"] & 0xFF, lab["nmi"] >> 8, lab["reset"] & 0xFF,
                                 lab["reset"] >> 8, lab["irq"] & 0xFF, lab["irq"] >> 8])
    return ines([bytes(bank)], 0, chr_banks=0)


def expected_picture(rom, frames, top):
    """What the ST screen should show: the tracer's picture, cropped and
    put in the middle, as ST colours."""
    nes = NES(rom)
    for _ in range(frames - 1):
        nes.run_frame()
    st = FrameState(nes)
    nes.ppu.log = []
    nes.run_frame()
    idx = render(st, nes.ppu.log)
    back = st_colour(st.palette[0])
    out = [back] * (320 * 200)
    for y in range(200):
        for x in range(256):
            out[y * 320 + 32 + x] = st_colour(idx[(y + top) * 256 + x])
    return out


class StTest(unittest.TestCase):
    def check_picture(self, scroll_x, scroll_y, top=24, split_x=None):
        rom = picture_rom(scroll_x, scroll_y, split_x)
        prog = build_program(rom, trace_of(rom, 10), top=top, test=True)
        h = StHarness(prog)
        h.run_frames(6)
        got = h.rgb()
        want = expected_picture(rom, 6, top)
        bad = [i for i in range(len(got)) if got[i] != want[i]]
        if bad:
            path = os.path.join(tempfile.gettempdir(), f"st_{scroll_x}_{scroll_y}.png")
            h.save_png(path)
            i = bad[0]
            self.fail(f"{len(bad)} pixels differ, first at x={i % 320} y={i // 320}: "
                      f"${got[i]:03X} not ${want[i]:03X} (picture in {path})")

    def test_picture(self):
        self.check_picture(0, 5)

    def test_picture_fine_x(self):
        self.check_picture(3, 5)

    def test_picture_coarse_and_fine(self):
        self.check_picture(77, 200, top=0)

    def test_picture_split(self):
        self.check_picture(0, 0, split_x=21)

    def test_picture_split_from_top(self):
        self.check_picture(5, 9, top=0, split_x=40)

    def test_prg_file(self):
        rom = picture_rom()
        prog = build_program(rom, trace_of(rom, 10))
        data = prog.prg_bytes()
        magic, tlen, dlen, blen = struct.unpack(">HIII", data[:14])
        self.assertEqual(magic, 0x601A)
        self.assertEqual(tlen, len(prog.text))
        self.assertEqual(blen, prog.bss_len)
        # relocation table walks to exactly the offsets
        rt = data[28 + tlen:]
        o = int.from_bytes(rt[:4], "big")
        seen = [o]
        for b in rt[4:]:
            if b == 0:
                break
            if b == 1:
                o += 254
                continue
            o += b
            seen.append(o)
        self.assertEqual(seen, prog.relocs)

    def test_reloc_table_long_gaps(self):
        t = reloc_table([2, 2 + 600, 2 + 600 + 254])
        self.assertEqual(t, bytes([0, 0, 0, 2, 1, 1, 92, 254, 0]))

    def test_disk(self):
        data = os.urandom(70000)
        img = make_disk({"AUTO/GAME.PRG": data})
        self.assertEqual(len(img), 737280)
        self.assertEqual(read_disk_file(img, "AUTO/GAME.PRG"), data)


if __name__ == "__main__":
    unittest.main()
