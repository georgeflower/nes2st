"""blargg's instr_test-v5 official_only.nes: a real MMC1 program (256 KB,
32 KB banking, self-modifying RAM code, RTI tricks). Checks that the tracer
runs it to a pass and that the analyzer gets through its trace.

Takes about a minute. The ROM is not stored in the repo. Get it once with:
  curl -L -o tests/.cache/official_only.nes \
    https://raw.githubusercontent.com/christopherpow/nes-test-roms/master/instr_test-v5/official_only.nes
"""
import os
import unittest

from tools.analyzer.analyze import Analysis
from tools.tracer.nes import NES
from tools.tracer.trace import Tracer

ROM = os.path.join(os.path.dirname(__file__), ".cache", "official_only.nes")


@unittest.skipUnless(os.path.exists(ROM), "blargg test ROM not downloaded")
class BlarggTest(unittest.TestCase):
    def test_official_only(self):
        with open(ROM, "rb") as f:
            rom = f.read()
        nes = NES(rom, region="ntsc")
        tr = Tracer(nes)
        w = nes.bus.wram
        for frame in range(4000):
            nes.run_frame()
            if frame > 10 and w[1:4] == b"\xDE\xB0\x61" and w[0] < 0x80:
                break
        text = bytes(w[4:w.index(0, 4)]).decode(errors="replace")
        self.assertEqual(w[0], 0, text)
        self.assertIn("passed", text)

        an = Analysis(rom, tr.to_json(), region="ntsc").run()
        self.assertIsNone(an.fixed[0xC000])  # 32 KB banking detected
        self.assertTrue(an.pair32)
        self.assertGreater(sum(1 for i in an.instrs.values() if i.traced), 9000)
        needed, total = an.flag_stats()
        self.assertLess(needed, total / 3)


if __name__ == "__main__":
    unittest.main()
