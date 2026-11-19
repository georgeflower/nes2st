"""Screen pictures drawn from the tracer's PPU state."""
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

from tests.test_tracer import build_rom
from tools.tracer.screen import render, write_png

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def state(**kw):
    chr_ = bytearray(0x2000)
    for r in range(8):              # tile 1: colour 1 everywhere
        chr_[16 + r] = 0xFF
    for r in range(8):              # tile 2: colour 3 everywhere
        chr_[32 + r] = chr_[40 + r] = 0xFF
    nt = bytearray(0x1000)
    nt[0] = 1                       # top-left tile of nametable 0
    nt[1] = 2
    pal = bytearray(32)
    pal[0], pal[1], pal[3] = 0x0F, 0x16, 0x2A
    pal[0x11] = 0x30
    st = SimpleNamespace(ctrl=0, mask=0x1E, t=0, fine_x=0, w=False, oam=bytes([0xFF] * 256),
                         palette=bytes(pal), nt=bytes(nt), chr=bytes(chr_), start=0.0,
                         cycles_per_line=100.0)
    for k, v in kw.items():
        setattr(st, k, v)
    return st


class ScreenTest(unittest.TestCase):
    def test_background(self):
        img = render(state(), [])
        self.assertEqual(img[0], 0x16)
        self.assertEqual(img[8], 0x2A)
        self.assertEqual(img[16], 0x0F)            # backdrop
        self.assertEqual(img[8 * 256], 0x0F)       # second tile row is empty

    def test_scroll_split(self):
        nt = bytearray(state().nt)
        nt[13 * 32], nt[13 * 32 + 1] = 1, 2      # tile row 13 = lines 104-111
        st = state(nt=bytes(nt))
        self.assertEqual(render(st, [])[104 * 256], 0x16)
        # $2005 = 8, 0 written during line 99, as after Zelda's status bar:
        # from line 100 the picture is moved 8 pixels left
        log = [(9950.0, 2, None), (9960.0, 5, 8), (9970.0, 5, 0)]
        img = render(st, log)
        self.assertEqual(img[104 * 256], 0x2A)
        self.assertEqual(img[0], 0x16)            # lines above the split keep x = 0
        # the same writes during vblank, before the frame: the whole frame moves
        log = [(-50.0, 2, None), (-40.0, 5, 8), (-30.0, 5, 0)]
        self.assertEqual(render(st, log)[0], 0x2A)

    def test_sprite(self):
        oam = bytearray([0xFF] * 256)
        oam[0:4] = bytes([49, 1, 0, 100])          # tile 1 at x 100, y 50
        img = render(state(oam=bytes(oam)), [])
        self.assertEqual(img[50 * 256 + 100], 0x30)
        self.assertEqual(img[50 * 256 + 108], 0x0F)

    def test_png(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.png")
            write_png(p, render(state(), []), scale=1)
            with open(p, "rb") as f:
                self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")

    def test_tracer_shots(self):
        rom, _ = build_rom()
        with tempfile.TemporaryDirectory() as d:
            rp = os.path.join(d, "t.nes")
            with open(rp, "wb") as f:
                f.write(rom)
            sd = os.path.join(d, "shots")
            r = subprocess.run([sys.executable, "-m", "tools.tracer", "run", rp, "--frames", "10",
                                "--shots", "5", "--shots-dir", sd, "--out",
                                os.path.join(d, "t.json"), "-q"],
                               cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(sorted(os.listdir(sd)), ["frame000000.png", "frame000005.png"])


if __name__ == "__main__":
    unittest.main()
