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
                         [loc(self.lb, "t2a"), loc(self.lb, "t2b"), ("b2", 0x8000), ("b2", 0x8123)])

    def test_unresolved_call(self):
        # only reachable from the NMI, which can run under any bank
        sites = [l for l, _, _ in self.an.unresolved]
        self.assertEqual(sites, [loc(self.lb, "nmi_never")])

    def test_bank_in_effect(self):
        an = self.an
        self.assertEqual(an.flow_check[1], 0)
        self.assertGreater(an.flow_check[0], 0)
        # jt0 only runs after bank 2 was mapped
        self.assertIn((loc(self.lb, "jt0"), ("b2", 0x8123)), an.effect_resolved)
        # helper2 is called from bank 1 and bank 2 code
        self.assertEqual(an.bank_choice, {loc(self.lb, "h2x"): [1, 2]})
        self.assertEqual(an.site_banks[loc(self.lb, "h2x")], [("b1", 0x8200), ("b2", 0x8200)])

    def test_bank_after_tail_jump_into_banked_code(self):
        an = self.an
        self.assertEqual(an.bank_states[loc(self.lb, "after_h3")], {1})
        self.assertEqual(self.trace["mapped"][f"b3:{self.lb['after_h3']:04X}"], ["b1"])

    def test_bank_after_table_handler_jumps_into_banked_code(self):
        an = self.an
        self.assertEqual(self.trace["mapped"][f"b3:{self.lb['after_t3']:04X}"], ["b1"])
        # bank 1 from t3a; bank 2 if the other entry (t3b, a plain RTS) is taken
        self.assertEqual(an.bank_states[loc(self.lb, "after_t3")], {1, 2})
        self.assertEqual(an.flow_check[1], 0, an.flow_check[2])

    def test_bank_choice_drops_banks_where_target_is_data(self):
        an = self.an
        self.assertIn((loc(self.lb, "h2x2"), ("b1", 0x8250)), an.effect_resolved)
        self.assertEqual(an.dropped_banks[loc(self.lb, "h2x2")], [2])
        self.assertNotIn(("b2", 0x8250), an.instrs)

    def test_tracer_records_mapped_bank(self):
        mapped = self.trace["mapped"]
        self.assertEqual(mapped[f"b3:{self.lb['call_b1']:04X}"], ["b1"])
        self.assertEqual(mapped[f"b3:{self.lb['call_b2']:04X}"], ["b2"])

    def test_bank_inference(self):
        self.assertEqual(self.an.switch_routines, {loc(self.lb, "mmc1_prg")})
        self.assertEqual(self.an.bank_check[:2], (2, 0))  # both traced calls agree
        self.assertEqual(sorted(self.an.inferred),
                         sorted([(loc(self.lb, "jt0_call"), ("b2", 0x8000)),
                                 (loc(self.lb, "h3_jmp"), ("b1", 0x82F0)),
                                 (loc(self.lb, "t3_jmp"), ("b1", 0x82F0))]))

    def test_functions(self):
        f = self.an.functions
        for name in ("reset", "mmc1_prg", "tablejump", "addsub", "cmpsub", "nmi"):
            self.assertIn(loc(self.lb, name), f, name)
        self.assertIn(("b1", 0x8000), f)
        self.assertIn(("ram", 0x0300), f)
        self.assertEqual(len(self.an.callers[loc(self.lb, "mmc1_prg")]), 6)  # incl. the untaken path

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
        self.assertEqual(len(P["dropped_return"]), 3)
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


class UntracedTableCallTest(unittest.TestCase):
    """A call to a jump-table helper that no trace ran still drops its
    return address: the words after it are a table, not code."""

    def test_untraced_call_to_table_helper(self):
        from tests.romgen import Asm, ines
        a = Asm(0xC000)
        L, op = a.label, a.op
        L("reset"); op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
        op("LDA", "imm", 0)
        L("traced_call"); op("JSR", "abs", "tablejump")
        a.word("t0")
        L("t0"); op("LDA", "imm", 1); op("BEQ", "rel", "never")
        L("idle"); op("JMP", "abs", "idle")
        L("never"); op("LDA", "imm", 1)
        L("untraced_call"); op("JSR", "abs", "tablejump")
        a.word("u0", "u1")
        L("u0"); op("INC", "zp", 0x10); op("JMP", "abs", "idle")
        L("u1"); op("INC", "zp", 0x11); op("JMP", "abs", "idle")
        L("tablejump")
        op("ASL", "acc"); op("TAY")
        op("PLA"); op("STA", "zp", 0x00); op("PLA"); op("STA", "zp", 0x01)
        op("INY"); op("LDA", "indy", 0x00); op("STA", "zp", 0x02)
        op("INY"); op("LDA", "indy", 0x00); op("STA", "zp", 0x03)
        op("JMP", "ind", 0x0002)
        L("nmi"); op("RTI")
        code = a.assemble()
        bank = bytearray(0x4000)
        bank[:len(code)] = code
        lab = a.labels
        bank[0x3FFA:] = bytes([lab["nmi"] & 255, lab["nmi"] >> 8, lab["reset"] & 255,
                               lab["reset"] >> 8, lab["nmi"] & 255, lab["nmi"] >> 8])
        from tests.romgen import ines as mk
        rom = mk([bytes(bank)], 0)
        nes = NES(rom)
        t = Tracer(nes)
        for _ in range(5):
            nes.run_frame()
        an = Analysis(rom, t.to_json()).run()
        site = ("b0", lab["untraced_call"])
        self.assertIn(site, an.dropped)
        self.assertEqual(sorted(an.jump_tables[site]), [("b0", lab["u0"]), ("b0", lab["u1"])])
        self.assertIn(("b0", lab["u1"]), an.instrs)
        # the table words are not decoded as code
        self.assertNotIn(("b0", lab["untraced_call"] + 3), an.instrs)
