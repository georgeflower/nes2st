"""FCEUX .fm2 movies as input."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

from tests.test_tracer import build_rom
from tools.tracer.movie import read_fm2, MovieError
from tools.tracer.nes import BUTTONS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

HEADER = """version 3
emuVersion 22020
rerecordCount 5
palFlag 1
romFilename zelda
romChecksum base64:AAAAAAAAAAAAAAAAAAAAAA==
guid 00000000-0000-0000-0000-000000000000
fourscore 0
microphone 0
port0 1
port1 1
port2 0
FDS 0
NewPPU 0
"""


def fm2(lines, header=HEADER):
    return header + "".join(f"|{c}|{p1}|{p2}||\n" for c, p1, p2 in lines)


class MovieTest(unittest.TestCase):
    def test_buttons(self):
        m = read_fm2(fm2([(0, "........", "........"),
                          (0, "R......A", "........"),
                          (0, ".L..T...", "........"),
                          (0, "..DU.SB.", "........")]))
        self.assertTrue(m.pal)
        self.assertEqual(m.frames, [0, BUTTONS["RIGHT"] | BUTTONS["A"],
                                    BUTTONS["LEFT"] | BUTTONS["START"],
                                    BUTTONS["DOWN"] | BUTTONS["UP"] | BUTTONS["SELECT"]
                                    | BUTTONS["B"]])
        self.assertEqual(m.notes, [])

    def test_spaces_count_as_released(self):
        m = read_fm2(fm2([(0, "   U    ", "")]))
        self.assertEqual(m.frames, [BUTTONS["UP"]])

    def test_events_and_offset(self):
        m = read_fm2(fm2([(0, "........", "")] * 3 + [(0, ".......A", "")] * 2
                         + [(0, "........", "")]))
        a = BUTTONS["A"]
        self.assertEqual(m.events(), [(0, 0), (3, a), (5, 0)])
        self.assertEqual(m.events(2), [(2, 0), (5, a), (7, 0)])
        self.assertEqual(m.events(-4), [(0, a), (1, 0)])

    def test_refuses_savestate_and_binary(self):
        with self.assertRaises(MovieError):
            read_fm2(fm2([(0, "........", "")], HEADER + "savestate base64:AAAA\n"))
        with self.assertRaises(MovieError):
            read_fm2(HEADER + "binary 1\n")

    def test_notes(self):
        m = read_fm2(fm2([(0, "........", "........"), (1, "........", ".......A")]))
        self.assertEqual(len(m.notes), 2)   # player 2 used, a reset

    def test_tracer_and_bench_take_fm2(self):
        rom, _ = build_rom()
        movie = [(0, "........", "")] * 5 + [(0, "...T...A", "")] * 3 + [(0, "........", "")] * 12
        with tempfile.TemporaryDirectory() as d:
            rp, mp = os.path.join(d, "t.nes"), os.path.join(d, "t.fm2")
            with open(rp, "wb") as f:
                f.write(rom)
            with open(mp, "w") as f:
                f.write(fm2(movie))
            tp = os.path.join(d, "t.json")
            r = subprocess.run([sys.executable, "-m", "tools.tracer", "run", rp, "--input", mp,
                                "--out", tp], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("20 frames, recorded on PAL", r.stdout + r.stderr)
            with open(tp, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["frames"], 80)   # movie + 60
            r = subprocess.run([sys.executable, "-m", "tools.bench", rp, tp, "--input", mp,
                                "--nmis", "10"], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
