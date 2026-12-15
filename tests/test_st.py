"""The Atari ST program: PRG layout, disk image, and the 68000 PPU and
renderer run in Unicorn against the tracer's picture of the same frame."""
import os
import shutil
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

TOS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "emutos-512k-0.9.12", "etos512k.img")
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
SPRITES = [(40, 5, 0x00, 60), (80, 5, 0x41, 100), (20, 6, 0x82, 56), (150, 6, 0x03, 250),
           (60, 6, 0xE1, 129), (100, 5, 0x22, 0)]


def picture_rom(scroll_x=0, scroll_y=5, split_x=None, moving=False, tall=False, sideways=False,
                cycle=False, sky=False):
    """sky: rows 3-10 empty (tile 0), the odd ones with a tile every 8
    columns, as Super Mario Bros.' sky."""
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
    op("CLC"); op("ADC", "imm", 1)
    if sky:
        op("STA", "zp", 0x12)
        op("LDA", "zp", 0x10); op("CMP", "imm", 3); op("BCC", "rel", "put")
        op("CMP", "imm", 11); op("BCS", "rel", "put")
        op("AND", "imm", 1); op("BEQ", "rel", "zero")
        op("TXA"); op("AND", "imm", 7); op("BEQ", "rel", "put")
        L("zero"); op("LDA", "imm", 0); op("STA", "zp", 0x12)
        L("put"); op("LDA", "zp", 0x12)
    op("STA", "abs", 0x2007)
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
    op("LDA", "imm", 0xA0 if tall else 0x80); op("STA", "abs", 0x2000)
    op("LDA", "imm", 0x1E); op("STA", "abs", 0x2001)
    if split_x is None:
        L("idle"); op("JMP", "abs", "idle")
    else:   # a status bar: wait for sprite 0, then scroll the rest
        L("main")
        L("s0c"); op("BIT", "abs", 0x2002); op("BVS", "rel", "s0c")
        L("s0s"); op("BIT", "abs", 0x2002); op("BVC", "rel", "s0s")
        op("LDA", "imm", split_x); op("STA", "abs", 0x2005)
        op("LDA", "imm", 0); op("STA", "abs", 0x2005)
        op("LDA", "imm", 0); op("STA", "zp", 0x16)
        L("wnmi"); op("LDA", "zp", 0x16); op("BEQ", "rel", "wnmi")
        op("JMP", "abs", "main")
    L("nmi")
    op("INC", "zp", 0x11); op("INC", "zp", 0x16)
    if moving:
        # a tile a frame, an attribute byte every 4th, two sprites move,
        # the scroll changes every 8th frame
        op("LDA", "zp", 0x12); op("CLC"); op("ADC", "imm", 1); op("CMP", "imm", 30)
        op("BNE", "rel", "rowok"); op("LDA", "imm", 0)
        L("rowok"); op("STA", "zp", 0x12)
        op("LDA", "zp", 0x13); op("CLC"); op("ADC", "imm", 7); op("AND", "imm", 31)
        op("STA", "zp", 0x13)
        op("LDA", "abs", 0x2002)
        op("LDA", "zp", 0x12); op("LSR", "acc"); op("LSR", "acc"); op("LSR", "acc")
        op("CLC"); op("ADC", "imm", 0x20); op("STA", "abs", 0x2006)
        op("LDA", "zp", 0x12); op("AND", "imm", 7)
        for _ in range(5):
            op("ASL", "acc")
        op("ORA", "zp", 0x13); op("STA", "abs", 0x2006)
        op("LDA", "zp", 0x11); op("AND", "imm", 3); op("CLC"); op("ADC", "imm", 3)
        op("STA", "abs", 0x2007)
        op("LDA", "zp", 0x11); op("AND", "imm", 3); op("BNE", "rel", "noattr")
        op("LDA", "imm", 0x23); op("STA", "abs", 0x2006)
        op("LDA", "zp", 0x11); op("LSR", "acc"); op("LSR", "acc"); op("AND", "imm", 0x3F)
        op("ORA", "imm", 0xC0); op("STA", "abs", 0x2006)
        op("LDA", "zp", 0x11); op("STA", "abs", 0x2007)
        L("noattr")
        if cycle:       # a sprite colour and a sprite pattern row change
            op("LDA", "imm", 0x3F); op("STA", "abs", 0x2006)
            op("LDA", "imm", 0x11); op("STA", "abs", 0x2006)
            op("LDA", "zp", 0x11); op("LSR", "acc"); op("LSR", "acc"); op("AND", "imm", 0x2F)
            op("STA", "abs", 0x2007)
            op("LDA", "imm", 0x00); op("STA", "abs", 0x2006)
            op("LDA", "zp", 0x11); op("AND", "imm", 7); op("ORA", "imm", 0x50)
            op("STA", "abs", 0x2006)
            op("LDA", "zp", 0x11); op("STA", "abs", 0x2007)
        op("INC", "abs", 0x0207); op("INC", "abs", 0x0207); op("INC", "abs", 0x0207)
        op("INC", "abs", 0x0208); op("INC", "abs", 0x0208)
        if sideways in ("byte", "byte_back"):  # 8 pixels every 2nd frame
            op("LDA", "zp", 0x11); op("AND", "imm", 0xFE); op("ASL", "acc"); op("ASL", "acc")
            if sideways == "byte_back":
                op("EOR", "imm", 0xF8)
            op("STA", "zp", 0x15)
        elif sideways in ("px4", "px2", "px1"):     # 4 (2, 1) pixels every frame
            op("LDA", "zp", 0x11)
            if sideways != "px1":
                op("ASL", "acc")
            if sideways == "px4":
                op("ASL", "acc")
            op("STA", "zp", 0x15)
        elif sideways in ("stopgo", "stopback"):
            # 3 pixels a frame for 7 frames, then 9 frames still (21 a
            # cycle, so it stops between steps; the picture is drawn
            # exactly once the scroll has stood still)
            op("LDA", "zp", 0x11); op("AND", "imm", 0x0F); op("CMP", "imm", 7)
            op("BCC", "rel", "sg1"); op("LDA", "imm", 7)
            L("sg1"); op("STA", "zp", 0x14); op("ASL", "acc"); op("CLC"); op("ADC", "zp", 0x14)
            op("STA", "zp", 0x14)
            op("LDA", "zp", 0x11); op("LSR", "acc"); op("LSR", "acc"); op("LSR", "acc")
            op("LSR", "acc"); op("STA", "zp", 0x16); op("ASL", "acc"); op("ASL", "acc")
            op("STA", "zp", 0x17); op("ASL", "acc"); op("ASL", "acc"); op("CLC")
            op("ADC", "zp", 0x17); op("CLC"); op("ADC", "zp", 0x16)
            op("CLC"); op("ADC", "zp", 0x14)
            if sideways == "stopback":
                op("EOR", "imm", 0xFF)
            op("STA", "zp", 0x15)
        elif sideways == "byte3":           # 24 pixels every 4th frame
            op("LDA", "zp", 0x11); op("AND", "imm", 0xFC); op("STA", "zp", 0x14)
            op("ASL", "acc"); op("CLC"); op("ADC", "zp", 0x14); op("ASL", "acc")
            op("STA", "zp", 0x15)
        elif sideways:  # 16 pixels every 4th frame, only sideways
            op("LDA", "zp", 0x11); op("LSR", "acc"); op("LSR", "acc")
            for _ in range(4):
                op("ASL", "acc")
            if sideways == "back":
                op("EOR", "imm", 0xF0)
            op("STA", "zp", 0x15)
        else:
            op("LDA", "zp", 0x11); op("LSR", "acc"); op("LSR", "acc"); op("LSR", "acc")
            op("STA", "zp", 0x14); op("ASL", "acc"); op("ASL", "acc"); op("CLC")
            op("ADC", "zp", 0x14); op("STA", "zp", 0x15)
        op("LDA", "imm", 2); op("STA", "abs", 0x4014)
        op("LDA", "abs", 0x2002)
        op("LDA", "zp", 0x15); op("STA", "abs", 0x2005)
        if sideways:
            op("LDA", "imm", scroll_y); op("STA", "abs", 0x2005)
        else:
            op("LDA", "zp", 0x11); op("LSR", "acc"); op("AND", "imm", 0x1F)   # vertical too
            op("CLC"); op("ADC", "imm", scroll_y); op("STA", "abs", 0x2005)
        op("LDA", "imm", 0xA0 if tall else 0x80); op("STA", "abs", 0x2000)
        op("RTI")
    op("LDA", "imm", 2); op("STA", "abs", 0x4014)
    op("LDA", "abs", 0x2002)
    op("LDA", "imm", scroll_x); op("STA", "abs", 0x2005)
    op("LDA", "imm", scroll_y); op("STA", "abs", 0x2005)
    op("LDA", "imm", 0xA0 if tall else 0x80); op("STA", "abs", 0x2000)
    op("RTI")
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

    def check_moving(self, split_x=None, frames=40, tall=False, sideways=False, cycle=False,
                     sky=False, hstep=1):
        rom = picture_rom(0, 5, split_x, moving=True, tall=tall, sideways=sideways, cycle=cycle,
                          sky=sky)
        top = 24
        prog = build_program(rom, trace_of(rom, 10), top=top, test=True, hstep=hstep)
        h = StHarness(prog)
        nes = NES(rom)
        for k in range(frames):
            h.run_frames(1)
            c = h.peek("nes_ram", 1, 0x11)[0]
            if c < 2 or (hstep > 1 and c < 9):   # (the scroll is rounded until it has stood still)
                continue
            if hstep > 1 and sideways in ("stopgo", "stopback") and (c & 15) < 14:
                continue    # rounded while it moves: exact from 6 frames after it stops
            while nes.bus.ram[0x11] != c:
                nes.run_frame()
            st = FrameState(nes)
            nes.ppu.log = []
            nes.run_frame()
            idx = render(st, nes.ppu.log)
            back = st_colour(st.palette[0])
            got = h.rgb()
            for y in range(200):
                for x in range(320):
                    want = st_colour(idx[(y + top) * 256 + x - 32]) if 32 <= x < 288 else back
                    if got[y * 320 + x] != want:
                        path = os.path.join(tempfile.gettempdir(), "st_moving.png")
                        h.save_png(path)
                        self.fail(f"frame {k} (count {c}): x={x} y={y} ${got[y * 320 + x]:03X} "
                                  f"not ${want:03X} (picture in {path})")
        if hstep == 8 and split_x is None and sideways in ("byte", "byte_back", "byte3"):
            # images of the background: every move is by whole words
            self.assertNotEqual(h.peek("rg_keep", 2), b"\0\0")
            self.assertEqual(h.peek("rg_bym", 1), b"\0")
        elif sideways in ("px4", "px2", "px1") and hstep == 1:   # exact: pixel shifts
            self.assertNotEqual(h.peek("rg_pix", 1), b"\0")
        elif sideways in ("px4", "px2"):    # smooth steps: words, with fine x
            self.assertNotEqual(h.peek("rg_keep", 2), b"\0\0")
            self.assertEqual(h.peek("rg_bym", 1), b"\0")
        elif hstep == 1 and sideways in ("byte", "byte_back", "byte3"):   # moved by bytes
            self.assertNotEqual(h.peek("rg_bym", 1), b"\0")
        elif sideways in ("stopgo", "stopback"):
            pass
        elif sideways and hstep == 1:  # the lines were really moved by words, not redrawn
            self.assertNotEqual(h.peek("rg_keep", 2), b"\0\0")

    def test_moving_picture(self):
        """Changing tiles, attributes, sprites and scroll: only what changed
        is redrawn, and the result must still match every frame."""
        self.check_moving()

    def test_moving_tall_sprites(self):
        self.check_moving(tall=True)

    def test_moving_picture_split(self):
        self.check_moving(split_x=30)

    def test_moving_sideways(self):
        """16-pixel steps sideways: lines moved by whole words, new columns
        drawn, a tile written somewhere every frame."""
        self.check_moving(frames=80, sideways=True)

    def test_sprite_cache_follows_colours_and_patterns(self):
        """A sprite colour and a sprite pattern row change every frame: the
        sprite cache must not keep the old lines."""
        self.check_moving(frames=40, cycle=True)

    def test_moving_sideways_back(self):
        self.check_moving(frames=80, sideways="back")

    def test_moving_sideways_bytes(self):
        """8-pixel steps (the usual --hscroll-step 8 case): lines moved by
        bytes with movep, empty lines not moved."""
        for kind in ("byte", "byte_back", "byte3"):
            for sky in (False, True):
                with self.subTest(kind=kind, sky=sky):
                    self.check_moving(frames=70, sideways=kind, sky=sky)

    def test_moving_sideways_images(self):
        """--hscroll-step 8 keeps two images of the background (one for each
        8-pixel phase inside a word): an image is moved by whole words, the
        rows written while it was away are drawn when it comes back, and the
        picture must match every frame."""
        for kind in ("byte", "byte_back", "byte3"):
            for sky in (False, True):
                with self.subTest(kind=kind, sky=sky):
                    self.check_moving(frames=70, sideways=kind, sky=sky, hstep=8)
        with self.subTest(split=True):
            self.check_moving(split_x=30, frames=70, sideways="byte", hstep=8)

    def test_moving_sideways_smooth(self):
        """--hscroll-step 4 and 2 (4 and 8 images): fine x scroll moved by
        whole words, the new columns drawn shifted."""
        for step, kind in ((4, "px4"), (2, "px2"), (2, "px4")):
            for sky in (False, True):
                with self.subTest(step=step, kind=kind, sky=sky):
                    self.check_moving(frames=70, sideways=kind, sky=sky, hstep=step)

    def test_images_give_way_to_memory(self):
        """The copies of the background are given up, with a note, when the
        program would not fit: the step goes up first, then one image."""
        from tools.progress import Log
        rom = picture_rom(0, 5, None, moving=True, sideways="px4")
        tr = trace_of(rom, 10)
        notes = []

        class Notes(Log):
            def info(self, msg, *a, **k):
                notes.append(msg)
        big = build_program(rom, tr, top=24, hstep=2, mem_limit=10000, log=Notes(quiet=True))
        self.assertEqual([n for n in notes if "image" in n], [])
        mid = build_program(rom, tr, top=24, hstep=2, mem_limit=300, log=Notes(quiet=True))
        self.assertIn("4 image(s)", notes[-1])
        self.assertIn("you asked for 2", notes[-1])
        notes.clear()
        one = build_program(rom, tr, top=24, hstep=8, mem_limit=150, log=Notes(quiet=True))
        self.assertIn("1 image(s)", notes[-1])
        self.assertGreater(big.info["memory"], mid.info["memory"])
        self.assertGreater(mid.info["memory"], one.info["memory"])

    def test_moving_sideways_pixels(self):
        """Fine x changes (exact scrolling, and the exact picture when a
        rounded scroll stops): the lines are shifted by pixels (1-3 by bit
        chains, more with masks) and only the edge word is drawn."""
        for kind, step in (("px1", 1), ("px2", 1), ("px4", 1), ("stopgo", 8),
                           ("stopback", 8), ("stopgo", 4), ("stopgo", 1)):
            for sky in (False, True):
                with self.subTest(kind=kind, step=step, sky=sky):
                    self.check_moving(frames=70, sideways=kind, sky=sky, hstep=step)

    def test_moving_sideways_sky(self):
        """Words and vertical moves over empty lines (lblank)."""
        self.check_moving(frames=80, sideways=True, sky=True)
        self.check_moving(frames=40, sky=True)

    def test_moving_sideways_split(self):
        self.check_moving(split_x=30, frames=80, sideways=True)

    def test_still_picture_with_hscroll_step(self):
        """Rounding the sideways scroll only while it moves: a still
        picture with fine x must stay exact."""
        rom = picture_rom(3, 5, 37)
        prog = build_program(rom, trace_of(rom, 10), top=24, test=True, hstep=16)
        h = StHarness(prog)
        h.run_frames(14)            # (exact again after a few frames)
        self.assertEqual(h.rgb(), expected_picture(rom, 14, 24))

    def test_ram_matches_6502(self):
        """The ST's own PPU, mapper and controller code against the 6502."""
        from tests.test_tracer import build_rom
        from tools.progress import Log
        from tools.st.build import translate
        from tools.st.compare import compare_run
        for rom in (build_rom()[0], picture_rom(3, 5, 21)):
            t = translate(rom, trace_of(rom, 10), Log(quiet=True))
            ok, n, lines, _ = compare_run(rom, t, 100, lambda f: 0, Log(quiet=True))
            self.assertTrue(ok, "\n".join(lines))

    def test_fatal_reports_address(self):
        """Code nobody traced that is not code: the program stops and says where."""
        from tools.st.harness import HarnessError
        a = Asm(0xC000)
        L, op = a.label, a.op
        L("reset"); op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
        op("LDA", "imm", 0x02); op("STA", "abs", 0x0400)
        op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
        L("lp"); op("LDA", "zp", 0x10); op("BEQ", "rel", "lp")
        op("LDA", "imm", 0); op("STA", "zp", 0x10)
        op("INC", "zp", 0x11); op("LDA", "zp", 0x11); op("CMP", "imm", 30)
        op("BNE", "rel", "lp"); op("JMP", "abs", 0x0400)
        L("nmi"); op("INC", "zp", 0x10); op("RTI")
        code = a.assemble()
        bank = bytearray(0x4000)
        bank[:len(code)] = code
        lab = a.labels
        bank[0x3FFA:] = bytes([lab["nmi"] & 255, lab["nmi"] >> 8, lab["reset"] & 255,
                               lab["reset"] >> 8, lab["nmi"] & 255, lab["nmi"] >> 8])
        rom = ines([bytes(bank)], 0)
        h = StHarness(build_program(rom, trace_of(rom, 10), test=True))
        with self.assertRaises(HarnessError) as cm:
            h.run_frames(60)
        self.assertIn("$0400", str(cm.exception))

    @unittest.skipUnless(shutil.which("hatari") and os.path.exists(TOS), "needs hatari and EmuTOS")
    def test_runs_in_hatari(self):
        from tools.st import hatari
        rom = picture_rom(0, 5, 30, moving=True)
        prog = build_program(rom, trace_of(rom, 10))
        d = tempfile.mkdtemp()
        prg = os.path.join(d, "MOV.PRG")
        with open(prg, "wb") as f:
            f.write(prog.prg_bytes())
        with open(os.path.join(d, "MOV.sym"), "w") as f:
            for k, v in prog.syms.items():
                if "." not in k:
                    f.write(f"{v:08x} T {k}\n")
        counts, prof, out = hatari.run(prg, os.path.join(d, "MOV.sym"), TOS, 600, 650)
        self.assertEqual(len(counts), 2, out[-1500:])
        self.assertGreater(counts[1] - counts[0], 10)    # more than 10 frames in 50 VBLs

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

    def test_too_big_for_512k_goes_to_1mb(self):
        rom = picture_rom()
        tr = trace_of(rom, 10)
        small = build_program(rom, tr, mem_limit=400, big_limit=900)
        self.assertEqual(small.info["machine"], "512 KB")
        need = small.info["memory"] // 1024
        # (the smaller sprite cache saves 12 KB first)
        big = build_program(rom, tr, mem_limit=need - 30, big_limit=900)
        self.assertEqual(big.info["machine"], "1 MB")
        none = build_program(rom, tr, mem_limit=need - 30, big_limit=need - 25)
        self.assertEqual(none.info["machine"], "more than 1 MB")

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


def sound_rom(seed=1, frames=48):
    """Each NMI writes a few APU registers from a table (random, fixed)."""
    import random
    rnd = random.Random(seed)
    regs = [0, 1, 2, 3, 4, 5, 6, 7, 8, 0x0A, 0x0B, 0x0C, 0x0E, 0x0F]
    data = []
    for f in range(frames):
        w = [(0x15, 0x0F)] if f % 16 == 0 else []
        for _ in range(rnd.randint(0, 4)):
            r = rnd.choice(regs)
            v = rnd.randint(0, 255)
            if r in (3, 7, 0x0B):
                v &= 0x3F       # low pitches, long notes: keep them audible
            w.append((r, v))
        if f % 16 == 9:
            w.append((0x15, rnd.randint(0, 15)))
        data.append(len(w))
        for r, v in w:
            data += [r, v]
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset"); op("SEI"); op("CLD"); op("LDX", "imm", 0xFF); op("TXS")
    op("LDA", "imm", "<data"); op("STA", "zp", 0x20)
    op("LDA", "imm", ">data"); op("STA", "zp", 0x21)
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("idle"); op("JMP", "abs", "idle")
    L("nmi")
    op("INC", "zp", 0x11); op("INC", "zp", 0x16)
    op("LDY", "imm", 0); op("LDA", "indy", 0x20); op("TAX"); op("INY")
    L("lp"); op("CPX", "imm", 0); op("BEQ", "rel", "done")
    op("LDA", "indy", 0x20); op("STA", "zp", 0x10); op("INY")
    op("LDA", "indy", 0x20); op("INY"); op("STY", "zp", 0x12)
    op("LDY", "zp", 0x10); op("STA", "absy", 0x4000); op("LDY", "zp", 0x12)
    op("DEX"); op("JMP", "abs", "lp")
    L("done"); op("TYA"); op("CLC"); op("ADC", "zp", 0x20); op("STA", "zp", 0x20)
    op("LDA", "zp", 0x21); op("ADC", "imm", 0); op("STA", "zp", 0x21)
    op("CMP", "imm", ">dend"); op("BNE", "rel", "ok")
    op("LDA", "zp", 0x20); op("CMP", "imm", "<dend"); op("BNE", "rel", "ok")
    op("LDA", "imm", "<data"); op("STA", "zp", 0x20)
    op("LDA", "imm", ">data"); op("STA", "zp", 0x21)
    L("ok"); op("RTI")
    L("data"); a.byte(*data)
    L("dend")
    code = a.assemble()
    bank = bytearray(0x4000)
    bank[:len(code)] = code
    lab = a.labels
    bank[0x3FFA:] = bytes([lab["nmi"] & 255, lab["nmi"] >> 8, lab["reset"] & 255,
                           lab["reset"] >> 8, lab["nmi"] & 255, lab["nmi"] >> 8])
    return ines([bytes(bank)], 0)


class SoundTest(unittest.TestCase):
    def test_ym_registers_follow_the_model(self):
        """The 68000 APU code against tools/st/apu.py, frame by frame."""
        from tools.st.apu import Apu
        for seed in (1, 2, 3):
            rom = sound_rom(seed)
            nes = NES(rom)
            groups = {}
            nes.bus.on_io = lambda addr, w, v: groups.setdefault(nes.bus.ram[0x11], []).append(
                (addr, v)) if w and 0x4000 <= addr < 0x4018 and addr not in (0x4014, 0x4016) else None
            for _ in range(110):
                nes.run_frame()
            h = StHarness(build_program(rom, trace_of(rom, 10), test=True))
            model = Apu()
            model.frame()
            for j in range(1, 100):
                h.run_nmis(1)
                got = list(h.peek("ym_shadow", 11))
                want = model.ym()
                self.assertEqual(got, want, f"seed {seed}, after NMI {j}: YM {got} not {want}")
                for addr, v in groups.get(j, []):
                    model.write(addr, v)
                model.frame()


def banks_rom():
    """UxROM, 4 banks: every NMI reads bytes from the three switched banks
    (each holds different bytes) into RAM."""
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
    L("vw"); op("BIT", "abs", 0x2002); op("BPL", "rel", "vw")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("idle"); op("JMP", "abs", "idle")
    L("nmi")
    op("INC", "zp", 0x10)
    for b in (0, 2, 1, 0):
        op("LDA", "imm", b); op("STA", "abs", "bankv+%d" % b)   # bus conflict safe
        op("LDX", "zp", 0x10)
        op("LDA", "absx", 0x8000 + b * 0x1111 & 0xBF00)
        op("LDY", "zp", 0x10); op("STA", "absy", 0x0300 + b * 0x40)
    op("RTI")
    L("bankv"); a.byte(0, 1, 2, 3)
    code = bytearray(a.assemble())
    code += bytes(0x4000 - len(code))
    n, r = a.labels["nmi"], a.labels["reset"]
    code[0x3FFA:0x4000] = bytes((n & 0xFF, n >> 8, r & 0xFF, r >> 8, n & 0xFF, n >> 8))
    banks = []
    for b in range(3):
        banks.append(bytes(((i * (b + 3) + b * 77) ^ (i >> 7)) & 0xFF for i in range(0x4000)))
    return ines(banks + [bytes(code)], mapper=2)


class PackedBankTest(unittest.TestCase):
    def test_lz_round_trip(self):
        from tools.st.lz import pack, unpack
        for data in (bytes(0x4000), bytes(range(256)) * 64, banks_rom()[16:0x4010],
                     bytes((i * 7919) >> 3 & 0xFF for i in range(0x4000))):
            self.assertEqual(unpack(pack(data), len(data)), data)

    def test_packed_banks(self):
        """Banks kept packed and unpacked into one slot when mapped: the
        same RAM as the 6502 every NMI, with every switch an unpack."""
        from tools.st.build import translate
        from tools.st.compare import compare_run
        from tools.progress import Log
        rom = banks_rom()
        tr = trace_of(rom, 6)
        log = Log(quiet=True)
        trn = translate(rom, tr, log)
        for plan in ({"cold": [0, 1, 2], "slots": 1}, {"cold": [1, 2], "slots": 2}):
            with self.subTest(plan=plan):
                ok, n, lines, _ = compare_run(rom, trn, 12, lambda f: 0, log, bank_plan=plan)
                self.assertTrue(ok, "\n".join(lines))
                self.assertEqual(n, 12)


def mmc2_rom():
    """MMC2: 8 KB PRG banks (the NMI maps a different one each frame and
    copies bytes from it), 4 KB CHR banks picked by the latches: tile $FD
    and $FE in the nametable switch the background's half, a sprite with
    tile $FD the sprites' half from its line down."""
    a = Asm(0xE000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("CLD"); op("LDX", "imm", 0xFF); op("TXS")
    op("LDA", "imm", 0); op("STA", "abs", 0x2000); op("STA", "abs", 0x2001)
    for w in ("vw1", "vw2"):
        L(w); op("BIT", "abs", 0x2002); op("BPL", "rel", w)
    for reg, v in ((0xB000, 0), (0xC000, 1), (0xD000, 2), (0xE000, 3), (0xF000, 0)):
        op("LDA", "imm", v); op("STA", "abs", reg)
    op("LDA", "imm", 0x3F); op("STA", "abs", 0x2006); op("LDA", "imm", 0); op("STA", "abs", 0x2006)
    op("LDX", "imm", 0)
    L("pal"); op("LDA", "absx", "paldata"); op("STA", "abs", 0x2007); op("INX")
    op("CPX", "imm", 32); op("BNE", "rel", "pal")
    op("LDA", "imm", 0x20); op("STA", "abs", 0x2006); op("LDA", "imm", 0); op("STA", "abs", 0x2006)
    op("LDA", "imm", 0); op("STA", "zp", 0x11)            # row
    L("row"); op("LDX", "imm", 0)
    L("col"); op("TXA"); op("CLC"); op("ADC", "zp", 0x11); op("AND", "imm", 3)
    op("CLC"); op("ADC", "imm", 1)
    op("CPX", "imm", 0); op("BNE", "rel", "put")           # column 0: a latch tile on some rows
    op("LDY", "zp", 0x11); op("CPY", "imm", 6); op("BNE", "rel", "r18"); op("LDA", "imm", 0xFD)
    L("r18"); op("CPY", "imm", 18); op("BNE", "rel", "put"); op("LDA", "imm", 0xFE)
    L("put"); op("STA", "abs", 0x2007)
    op("INX"); op("CPX", "imm", 32); op("BNE", "rel", "col")
    op("INC", "zp", 0x11); op("LDA", "zp", 0x11); op("CMP", "imm", 30); op("BNE", "rel", "row")
    op("LDX", "imm", 64)
    L("attr"); op("LDA", "imm", 0xE4); op("STA", "abs", 0x2007); op("DEX"); op("BNE", "rel", "attr")
    op("LDX", "imm", 0); op("LDA", "imm", 0xFF)
    L("oamclr"); op("STA", "absx", 0x0200); op("INX"); op("BNE", "rel", "oamclr")
    op("LDX", "imm", 0)
    L("oamset"); op("LDA", "absx", "sprdata"); op("STA", "absx", 0x0200); op("INX")
    op("CPX", "imm", 4 * 5); op("BNE", "rel", "oamset")
    op("LDA", "imm", 0x00); op("STA", "abs", 0x2005); op("STA", "abs", 0x2005)
    op("LDA", "imm", 0x90); op("STA", "abs", 0x2000)     # NMI, background at $1000
    op("LDA", "imm", 0x1E); op("STA", "abs", 0x2001)
    L("idle"); op("JMP", "abs", "idle")
    L("nmi")
    op("LDA", "imm", 2); op("STA", "abs", 0x4014)
    op("INC", "zp", 0x10); op("LDA", "zp", 0x10); op("AND", "imm", 3); op("STA", "abs", 0xA000)
    op("LDX", "zp", 0x10); op("LDA", "absx", 0x8000); op("STA", "absx", 0x0300)
    op("LDA", "absx", 0x9F00); op("STA", "absx", 0x0400)
    op("LDA", "imm", 0); op("STA", "abs", 0x2005); op("STA", "abs", 0x2005)
    op("RTI")
    L("irq"); op("RTI")
    L("paldata"); a.byte(*PALETTE)
    # (y, tile, attributes, x): above the marker, the marker ($FD at line 91), below it
    L("sprdata"); a.byte(40, 1, 0x00, 60, 60, 2, 0x01, 100, 90, 0xFD, 0x00, 8,
                         120, 3, 0x02, 140, 160, 4, 0x41, 200)
    code = bytearray(a.assemble())
    code += bytes(0x2000 - len(code))
    lab = a.labels
    code[0x1FFA:0x2000] = bytes([lab["nmi"] & 0xFF, lab["nmi"] >> 8, lab["reset"] & 0xFF,
                                 lab["reset"] >> 8, lab["irq"] & 0xFF, lab["irq"] >> 8])
    banks8 = [bytes(((i * (b + 3) + b * 77) ^ (i >> 7)) & 0xFF for i in range(0x2000))
              for b in range(7)] + [bytes(code)]
    prg = [banks8[i] + banks8[i + 1] for i in range(0, 8, 2)]
    chr_ = bytearray()
    for k in range(4):                  # 4 KB banks: tiles 1-4 differ from bank to bank
        bank = bytearray(0x1000)
        for t in range(1, 5):
            for r in range(8):
                bank[t * 16 + r] = (t * 37 + k * 91 + r * 13) & 0xFF
                bank[t * 16 + 8 + r] = (t * 59 + k * 17 + r * 7) & 0xFF
        chr_ += bank
    rom = bytearray(ines(prg, mapper=9))
    rom[5] = len(chr_) // 0x2000
    return bytes(rom + chr_)


def mmc1_chr_rom():
    """MMC1 with 16 KB of CHR ROM (Tetris): 4 KB mode, the background from
    one bank and the sprites from another; the NMI switches the background
    bank, and later goes to 8 KB mode."""
    a = Asm(0xC000)
    L, op = a.label, a.op

    def mmc1(reg, v):
        op("LDA", "imm", v)
        for i in range(5):
            op("STA", "abs", reg)
            if i < 4:
                op("LSR", "acc")
    L("reset")
    op("SEI"); op("CLD"); op("LDX", "imm", 0xFF); op("TXS")
    op("LDA", "imm", 0); op("STA", "abs", 0x2000); op("STA", "abs", 0x2001)
    for w in ("vw1", "vw2"):
        L(w); op("BIT", "abs", 0x2002); op("BPL", "rel", w)
    op("LDA", "imm", 0x80); op("STA", "abs", 0x8000)       # reset the shift register
    mmc1(0x8000, 0x1E)                                     # 4 KB CHR, PRG fix last, mirroring h
    mmc1(0xA000, 1)
    mmc1(0xC000, 3)
    op("LDA", "imm", 0x3F); op("STA", "abs", 0x2006); op("LDA", "imm", 0); op("STA", "abs", 0x2006)
    op("LDX", "imm", 0)
    L("pal"); op("LDA", "absx", "paldata"); op("STA", "abs", 0x2007); op("INX")
    op("CPX", "imm", 32); op("BNE", "rel", "pal")
    op("LDA", "imm", 0x20); op("STA", "abs", 0x2006); op("LDA", "imm", 0); op("STA", "abs", 0x2006)
    op("LDA", "imm", 0); op("STA", "zp", 0x11)
    L("row"); op("LDX", "imm", 0)
    L("col"); op("TXA"); op("CLC"); op("ADC", "zp", 0x11); op("AND", "imm", 3)
    op("CLC"); op("ADC", "imm", 1); op("STA", "abs", 0x2007)
    op("INX"); op("CPX", "imm", 32); op("BNE", "rel", "col")
    op("INC", "zp", 0x11); op("LDA", "zp", 0x11); op("CMP", "imm", 30); op("BNE", "rel", "row")
    op("LDX", "imm", 64)
    L("attr"); op("LDA", "imm", 0xE4); op("STA", "abs", 0x2007); op("DEX"); op("BNE", "rel", "attr")
    op("LDX", "imm", 0); op("LDA", "imm", 0xFF)
    L("oamclr"); op("STA", "absx", 0x0200); op("INX"); op("BNE", "rel", "oamclr")
    op("LDX", "imm", 0)
    L("oamset"); op("LDA", "absx", "sprdata"); op("STA", "absx", 0x0200); op("INX")
    op("CPX", "imm", 4 * 4); op("BNE", "rel", "oamset")
    op("LDA", "imm", 0x00); op("STA", "abs", 0x2005); op("STA", "abs", 0x2005)
    op("LDA", "imm", 0x88); op("STA", "abs", 0x2000)     # NMI, sprites at $1000
    op("LDA", "imm", 0x1E); op("STA", "abs", 0x2001)
    L("idle"); op("JMP", "abs", "idle")
    L("nmi")
    op("LDA", "imm", 2); op("STA", "abs", 0x4014)
    op("INC", "zp", 0x10); op("LDA", "zp", 0x10); op("CMP", "imm", 4); op("BNE", "rel", "n4")
    mmc1(0xA000, 2)                                        # background from bank 2
    L("n4"); op("LDA", "zp", 0x10); op("CMP", "imm", 10); op("BNE", "rel", "same")
    mmc1(0x8000, 0x0E)                                     # 8 KB mode: chr0 = 1 -> banks 0, 1
    mmc1(0xA000, 1)
    L("same")
    op("LDA", "imm", 0); op("STA", "abs", 0x2005); op("STA", "abs", 0x2005)
    op("RTI")
    L("irq"); op("RTI")
    L("paldata"); a.byte(*PALETTE)
    L("sprdata"); a.byte(40, 1, 0x00, 60, 60, 2, 0x01, 100, 120, 3, 0x02, 140, 160, 4, 0x41, 200)
    code = bytearray(a.assemble())
    code += bytes(0x4000 - len(code))
    lab = a.labels
    code[0x3FFA:0x4000] = bytes([lab["nmi"] & 0xFF, lab["nmi"] >> 8, lab["reset"] & 0xFF,
                                 lab["reset"] >> 8, lab["irq"] & 0xFF, lab["irq"] >> 8])
    chr_ = bytearray()
    for k in range(4):                  # 4 KB banks: tiles 1-4 differ from bank to bank
        bank = bytearray(0x1000)
        for t in range(1, 5):
            for r in range(8):
                bank[t * 16 + r] = (t * 37 + k * 91 + r * 13) & 0xFF
                bank[t * 16 + 8 + r] = (t * 59 + k * 17 + r * 7) & 0xFF
        chr_ += bank
    rom = bytearray(ines([bytes(0x4000), bytes(code)], mapper=1))
    rom[5] = len(chr_) // 0x2000
    return bytes(rom + chr_)


class Mmc1ChrTest(unittest.TestCase):
    def test_picture(self):
        rom = mmc1_chr_rom()
        h = StHarness(build_program(rom, trace_of(rom, 20), test=True))
        done = 0
        for frames in (4, 9, 16):           # (pictures that stay the same a few frames)
            with self.subTest(frames=frames):
                h.run_frames(frames - done)
                done = frames
                got = h.rgb()
                want = expected_picture(rom, frames, 24)
                bad = [i for i in range(len(got)) if got[i] != want[i]]
                if bad:
                    path = os.path.join(tempfile.gettempdir(), "st_mmc1chr.png")
                    h.save_png(path)
                    i = bad[0]
                    self.fail(f"{len(bad)} pixels differ, first at x={i % 320} y={i // 320}: "
                              f"${got[i]:03X} not ${want[i]:03X} (picture in {path})")


class Mmc2Test(unittest.TestCase):
    def test_picture(self):
        rom = mmc2_rom()
        for kw in ({}, {"chr_plan": {"cold": [1, 2, 3], "slots": 4},
                        "bank_plan": {"cold": [0, 1, 2, 3], "slots": 1}}):
            with self.subTest(kw=list(kw)):
                h = StHarness(build_program(rom, trace_of(rom, 10), test=True, **kw))
                h.run_frames(6)
                got = h.rgb()
                want = expected_picture(rom, 6, 24)
                bad = [i for i in range(len(got)) if got[i] != want[i]]
                if bad:
                    path = os.path.join(tempfile.gettempdir(), "st_mmc2.png")
                    h.save_png(path)
                    i = bad[0]
                    self.fail(f"{len(bad)} pixels differ, first at x={i % 320} y={i // 320}: "
                              f"${got[i]:03X} not ${want[i]:03X} (picture in {path})")

    def test_ram(self):
        from tools.st.build import translate
        from tools.st.compare import compare_run
        from tools.progress import Log
        rom = mmc2_rom()
        log = Log(quiet=True)
        trn = translate(rom, trace_of(rom, 8), log)
        for plan in (None, {"cold": [0, 1, 2, 3], "slots": 1}):
            with self.subTest(plan=plan):
                ok, n, lines, _ = compare_run(rom, trn, 12, lambda f: 0, log, bank_plan=plan)
                self.assertTrue(ok, "\n".join(lines))
                self.assertEqual(n, 12)


def mmc3_rom():
    """MMC3: the NMI maps different 8 KB banks at $8000 and $A000 every frame
    and copies bytes from both; the background's 2 KB CHR banks change in
    the scanline IRQ at line 100 (the split)."""
    a = Asm(0xE000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("CLD"); op("LDX", "imm", 0xFF); op("TXS")
    op("LDA", "imm", 0); op("STA", "abs", 0x2000); op("STA", "abs", 0x2001)
    for w in ("vw1", "vw2"):
        L(w); op("BIT", "abs", 0x2002); op("BPL", "rel", w)
    for r, v in ((0, 0), (1, 2), (2, 8), (3, 9), (4, 10), (5, 11)):
        op("LDA", "imm", r); op("STA", "abs", 0x8000); op("LDA", "imm", v); op("STA", "abs", 0x8001)
    op("LDA", "imm", 0); op("STA", "abs", 0xA000)          # vertical mirroring
    op("LDA", "imm", 0x3F); op("STA", "abs", 0x2006); op("LDA", "imm", 0); op("STA", "abs", 0x2006)
    op("LDX", "imm", 0)
    L("pal"); op("LDA", "absx", "paldata"); op("STA", "abs", 0x2007); op("INX")
    op("CPX", "imm", 32); op("BNE", "rel", "pal")
    op("LDA", "imm", 0x20); op("STA", "abs", 0x2006); op("LDA", "imm", 0); op("STA", "abs", 0x2006)
    op("LDA", "imm", 0); op("STA", "zp", 0x11)
    L("row"); op("LDX", "imm", 0)
    L("col"); op("TXA"); op("CLC"); op("ADC", "zp", 0x11); op("AND", "imm", 3)
    op("CLC"); op("ADC", "imm", 1); op("STA", "abs", 0x2007)
    op("INX"); op("CPX", "imm", 32); op("BNE", "rel", "col")
    op("INC", "zp", 0x11); op("LDA", "zp", 0x11); op("CMP", "imm", 30); op("BNE", "rel", "row")
    op("LDX", "imm", 64)
    L("attr"); op("LDA", "imm", 0xE4); op("STA", "abs", 0x2007); op("DEX"); op("BNE", "rel", "attr")
    op("LDX", "imm", 0); op("LDA", "imm", 0xFF)
    L("oamclr"); op("STA", "absx", 0x0200); op("INX"); op("BNE", "rel", "oamclr")
    op("LDX", "imm", 0)
    L("oamset"); op("LDA", "absx", "sprdata"); op("STA", "absx", 0x0200); op("INX")
    op("CPX", "imm", 4 * 3); op("BNE", "rel", "oamset")
    op("LDA", "imm", 0); op("STA", "abs", 0x2005); op("STA", "abs", 0x2005)
    op("LDA", "imm", 0x88); op("STA", "abs", 0x2000)     # NMI, sprites at $1000
    op("LDA", "imm", 0x1E); op("STA", "abs", 0x2001)
    op("CLI")
    L("idle"); op("JMP", "abs", "idle")
    L("nmi")
    op("PHA"); op("TXA"); op("PHA")
    op("LDA", "imm", 2); op("STA", "abs", 0x4014)
    op("LDA", "imm", 0); op("STA", "abs", 0x8000); op("STA", "abs", 0x8001)   # BG: R0 = 0
    op("LDA", "imm", 1); op("STA", "abs", 0x8000); op("LDA", "imm", 2); op("STA", "abs", 0x8001)
    op("INC", "zp", 0x10)
    op("LDA", "imm", 6); op("STA", "abs", 0x8000); op("LDA", "zp", 0x10); op("AND", "imm", 3)
    op("STA", "abs", 0x8001)
    op("LDA", "imm", 7); op("STA", "abs", 0x8000); op("LDA", "zp", 0x10); op("AND", "imm", 1)
    op("CLC"); op("ADC", "imm", 4); op("STA", "abs", 0x8001)
    op("LDX", "zp", 0x10); op("LDA", "absx", 0x8000); op("STA", "absx", 0x0300)
    op("LDA", "absx", 0xA100); op("STA", "absx", 0x0400)
    op("LDA", "imm", 100); op("STA", "abs", 0xC000); op("STA", "abs", 0xC001)
    op("STA", "abs", 0xE001)
    op("LDA", "imm", 0); op("STA", "abs", 0x2005); op("STA", "abs", 0x2005)
    op("PLA"); op("TAX"); op("PLA")
    op("RTI")
    L("irq")
    op("PHA")
    op("LDA", "imm", 0); op("STA", "abs", 0x8000); op("LDA", "imm", 4); op("STA", "abs", 0x8001)
    op("STA", "abs", 0xE000)                               # off and acknowledged
    op("LDA", "imm", 1); op("STA", "abs", 0x8000); op("LDA", "imm", 6); op("STA", "abs", 0x8001)
    op("INC", "zp", 0x12)
    op("PLA")
    op("RTI")
    L("paldata"); a.byte(*PALETTE)
    L("sprdata"); a.byte(40, 1, 0x00, 60, 150, 2, 0x01, 100, 180, 3, 0x02, 200)
    code = bytearray(a.assemble())
    code += bytes(0x2000 - len(code))
    lab = a.labels
    code[0x1FFA:0x2000] = bytes([lab["nmi"] & 0xFF, lab["nmi"] >> 8, lab["reset"] & 0xFF,
                                 lab["reset"] >> 8, lab["irq"] & 0xFF, lab["irq"] >> 8])
    banks8 = [bytes(((i * (b + 3) + b * 77) ^ (i >> 7)) & 0xFF for i in range(0x2000))
              for b in range(7)] + [bytes(code)]
    prg = [banks8[i] + banks8[i + 1] for i in range(0, 8, 2)]
    chr_ = bytearray()
    for k in range(16):                 # 1 KB pages: tiles 1-4 differ from page to page
        page = bytearray(0x400)
        for t in range(1, 5):
            for r in range(8):
                page[t * 16 + r] = (t * 37 + k * 91 + r * 13) & 0xFF
                page[t * 16 + 8 + r] = (t * 59 + k * 17 + r * 7) & 0xFF
        chr_ += page
    rom = bytearray(ines(prg, mapper=4))
    rom[5] = len(chr_) // 0x2000
    return bytes(rom + chr_)


class Mmc3Test(unittest.TestCase):
    def test_picture(self):
        rom = mmc3_rom()
        for kw in ({}, {"chr_plan": {"cold": list(range(16)), "slots": 16},
                        "bank_plan": {"cold": [0, 1, 2, 3, 4, 5], "slots": 2}}):
            with self.subTest(kw=list(kw)):
                h = StHarness(build_program(rom, trace_of(rom, 10), test=True, **kw))
                h.run_frames(6)
                got = h.rgb()
                want = expected_picture(rom, 6, 24)
                bad = [i for i in range(len(got)) if got[i] != want[i]]
                if bad:
                    path = os.path.join(tempfile.gettempdir(), "st_mmc3.png")
                    h.save_png(path)
                    i = bad[0]
                    self.fail(f"{len(bad)} pixels differ, first at x={i % 320} y={i // 320}: "
                              f"${got[i]:03X} not ${want[i]:03X} (picture in {path})")

    def test_ram(self):
        from tools.st.build import translate
        from tools.st.compare import compare_run
        from tools.progress import Log
        rom = mmc3_rom()
        log = Log(quiet=True)
        trn = translate(rom, trace_of(rom, 8), log)
        for plan in (None, {"cold": [0, 1, 2, 3, 4, 5], "slots": 2}):
            with self.subTest(plan=plan):
                ok, n, lines, _ = compare_run(rom, trn, 12, lambda f: 0, log, bank_plan=plan)
                self.assertTrue(ok, "\n".join(lines))
                self.assertEqual(n, 12)


class SourceTest(unittest.TestCase):
    def test_written_source_assembles_to_the_program(self):
        from tools.m68k.asm import assemble
        for rom in (mmc3_rom(), mmc2_rom()):
            prog = build_program(rom, trace_of(rom, 8))
            with tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "GAME.ROM")
                with open(path, "wb") as f:
                    f.write(prog.parts[1])
                code, syms = assemble(prog.source(path), base=0, incdir=d)
            self.assertEqual(code, prog.text)
            self.assertEqual(syms["stack_top"], prog.syms["stack_top"])


def restart_rom():
    """Codemasters style: the main loop saves S inside a subroutine; the NMI
    handler does its work, puts S back (LDX saved / TXS) and jumps into the
    main loop again: it never returns, and the code it threw away never
    finishes. The main loop then returns from the subroutine it was in."""
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
    L("vw"); op("BIT", "abs", 0x2002); op("BPL", "rel", "vw")
    op("JSR", "abs", "outer")
    L("never"); op("JMP", "abs", "never")
    L("outer"); op("TSX"); op("STX", "zp", 0x21)     # S inside outer
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("main"); op("INC", "zp", 0x30)
    op("LDA", "zp", 0x31); op("CMP", "imm", 3); op("BCC", "rel", "spin")
    op("LDA", "imm", 0); op("STA", "zp", 0x31); op("JSR", "abs", "inner")
    L("spin"); op("JMP", "abs", "spin")         # idle until the NMI
    L("inner"); op("INC", "zp", 0x33); op("RTS")
    L("nmi"); op("INC", "zp", 0x31); op("INC", "zp", 0x34)
    op("LDX", "zp", 0x21); op("TXS"); op("JMP", "abs", "main")
    code = bytearray(a.assemble())
    code += bytes(0x4000 - len(code))
    n, r = a.labels["nmi"], a.labels["reset"]
    code[0x3FFA:0x4000] = bytes((n & 0xFF, n >> 8, r & 0xFF, r >> 8, n & 0xFF, n >> 8))
    return ines([bytes(code)], mapper=0)


class NmiRestartTest(unittest.TestCase):
    def test_nmi_that_never_returns(self):
        from tools.st.build import translate
        from tools.st.compare import compare_run
        from tools.progress import Log
        rom = restart_rom()
        log = Log(quiet=True)
        tr = trace_of(rom, 20)
        self.assertTrue(tr.get("int_dropped"))
        trn = translate(rom, tr, log)
        ok, n, lines, h = compare_run(rom, trn, 15, lambda f: 0, log)
        self.assertTrue(ok, "\n".join(lines))
        self.assertEqual(n, 15)


class RomOutsideTest(unittest.TestCase):
    def test_dat_file_holds_the_rom_data(self):
        from tools.st.lz import unpack
        rom = picture_rom()
        prog = build_program(rom, trace_of(rom, 10))
        data, dat = prog.rom_outside("GAME.DAT")
        code_len = (prog.info["code"] + 3) & ~3
        magic, tlen, dlen, blen = struct.unpack(">HIII", data[:14])
        self.assertEqual(tlen, code_len)
        self.assertEqual(blen, prog.bss_len + len(prog.text) - code_len)
        out, i = b"", 0
        while i < len(dat):
            n = int.from_bytes(dat[i:i + 4], "big")
            want = min(0x4000, len(prog.text) - code_len - len(out))
            out += unpack(dat[i + 4:i + 4 + n], want)
            i += 4 + n
        self.assertEqual(out, prog.text[code_len:])
        flag = prog.syms["rom_flag"]
        self.assertEqual(data[28 + flag:28 + flag + 2], b"\x00\x01")


class Mapper165TracerTest(unittest.TestCase):
    def test_latch_and_chr_ram(self):
        from tools.tracer.nes import MMC3Latch, Cartridge
        rom = bytearray(ines([bytes(0x4000)] * 2, mapper=165))
        rom[5] = 4
        rom = bytes(rom) + b"".join(bytes([b]) * 0x2000 for b in range(4))
        cart = Cartridge(rom)
        m = MMC3Latch(cart)
        for r, v in ((0, 0), (1, 4), (2, 8), (4, 12)):
            m.write(0x8000, r, False)
            m.write(0x8001, v, False)
        self.assertTrue(m.chr_writable(0x0123))          # R0 = 0: CHR RAM
        self.assertEqual(cart.chr[m.chr_offset(0x1000)], 1)   # R2 = 8 -> 4 KB bank 2 (8 KB bank 1)
        m.ppu_fetch(0x1FE3)                                # tile $FE of $1000: latch FE
        self.assertEqual(cart.chr[m.chr_offset(0x0000)], 0)   # R1 = 4 -> 4 KB bank 1
        self.assertEqual(cart.chr[m.chr_offset(0x1000)], 1)   # R4 = 12 -> 4 KB bank 3
        m.ppu_fetch(0x0FD3)                                # the $0000 table does not count
        self.assertFalse(m.chr_writable(0x0000))
