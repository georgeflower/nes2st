"""Analyzer on the hand-built MMC1 test ROM."""
import os
import subprocess
import sys
import tempfile
import json
import unittest

from tests.test_tracer import build_rom
from tools.analyzer.analyze import Analysis, FC, FZ, FN, FV
from tools.tracer.nes import NES
from tools.tracer.trace import Tracer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def loc(labels, name, bank=3):
    return (f"b{bank}", labels[name])


class AnalyzerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rom, cls.lb = build_rom()
        nes = NES(cls.rom)
        tr = Tracer(nes)
        for _ in range(10):
            nes.run_frame()
        cls.trace = tr.to_json()
        cls.an = Analysis(cls.rom, cls.trace).run()

    def test_windows(self):
        self.assertEqual(self.an.fixed, {0x8000: None, 0xC000: 3})

    def test_jump_table(self):
        site = loc(self.lb, "jsr_table")
        self.assertEqual(self.an.jump_tables[site], [loc(self.lb, "jt0"), loc(self.lb, "jt1")])
        # the untaken entry was explored statically
        jt0 = self.an.instrs[loc(self.lb, "jt0")]
        self.assertTrue(jt0.static)
        # no fall-through into the table bytes
        self.assertNotIn((site[0], site[1] + 3), self.an.instrs)

    def test_jump_table_into_switched_bank(self):
        site = loc(self.lb, "jsr_tab2")
        self.assertEqual(self.an.jump_tables[site],
                         [loc(self.lb, "t2a"), loc(self.lb, "t2b"), ("b2", 0x8000), ("?", 0x8123)])
        msg = [m for m in self.an.problems["dropped_return"] if m.startswith(f"b3:{self.lb['jsr_tab2']:04X}")]
        self.assertIn("$8123", msg[0])

    def test_unresolved_call(self):
        sites = [l for l, _, _ in self.an.unresolved]
        self.assertEqual(sites, [loc(self.lb, "jt0")])

    def test_bank_inference(self):
        self.assertEqual(self.an.switch_routines, {loc(self.lb, "mmc1_prg")})
        self.assertEqual(self.an.bank_check[:2], (2, 0))  # both traced calls agree
        self.assertEqual(self.an.inferred, [(loc(self.lb, "jt0_call"), ("b2", 0x8000))])

    def test_functions(self):
        f = self.an.functions
        for name in ("reset", "mmc1_prg", "tablejump", "addsub", "cmpsub", "nmi"):
            self.assertIn(loc(self.lb, name), f, name)
        self.assertIn(("b1", 0x8000), f)
        self.assertIn(("ram", 0x0300), f)
        self.assertEqual(len(self.an.callers[loc(self.lb, "mmc1_prg")]), 3)  # incl. the untaken path

    def test_flag_liveness(self):
        lo = self.an.live_out
        # SEC's carry feeds the ADC inside addsub
        self.assertTrue(lo[loc(self.lb, "sec_in")] & FC)
        # CMP in cmpsub: only Z is read (by BEQ after the JSR)
        self.assertEqual(lo[loc(self.lb, "cmp_cmp")], FZ)
        # LDA before the CMP: its N/Z are dead
        self.assertEqual(lo[loc(self.lb, "cmp_lda")] & (FN | FZ), 0)
        needed, total = self.an.flag_stats()
        self.assertLess(needed, total / 4)

    def test_problems(self):
        P = self.an.problems
        self.assertEqual(len(P["rts_trick"]), 1)
        self.assertEqual(len(P["dropped_return"]), 2)
        self.assertEqual(len(P["ram_code"]), 1)
        self.assertIn(f"copied from b3:{self.lb['ramcode']:04X}", P["ram_code"][0])
        self.assertEqual(self.an.sprite0_polls,
                         [loc(self.lb, "s0clear"), loc(self.lb, "s0set"), loc(self.lb, "s0and")])
        self.assertEqual(self.an.vblank_waits, [loc(self.lb, "vbw")])
        ovl = [x for x in P["overlap"] if x.startswith(f"b3:{self.lb['ovl_c']:04X}")]
        self.assertEqual(len(ovl), 1)

    def test_cli(self):
        with tempfile.TemporaryDirectory() as d:
            rom, tj, out = (os.path.join(d, n) for n in ("t.nes", "t.json", "out"))
            with open(rom, "wb") as f:
                f.write(self.rom)
            with open(tj, "w") as f:
                json.dump(self.trace, f)
            subprocess.run([sys.executable, "-m", "tools.analyzer", rom, tj, tj, "--out-dir", out],
                           cwd=ROOT, check=True, capture_output=True)
            with open(os.path.join(out, "codemap.json")) as f:
                cm = json.load(f)
            self.assertEqual(cm["format"], "nes2st-codemap")
            with open(os.path.join(out, "hints.toml")) as f:
                self.assertIn(f"b3_{self.lb['jsr_table']:04X}:2", f.read())
            with open(os.path.join(out, "report.md")) as f:
                self.assertIn("# nes2st analysis", f.read())


if __name__ == "__main__":
    unittest.main()
