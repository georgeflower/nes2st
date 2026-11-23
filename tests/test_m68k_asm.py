"""The 68000 assembler against Capstone's disassembler (skipped without
capstone: pip install capstone)."""
import os
import unittest

from tools.m68k.asm import AsmError, assemble

try:
    import capstone
except ImportError:
    capstone = None

CASES = os.path.join(os.path.dirname(__file__), "m68k_cases.txt")


@unittest.skipUnless(capstone, "capstone not installed")
class AsmTest(unittest.TestCase):
    def setUp(self):
        self.md = capstone.Cs(capstone.CS_ARCH_M68K,
                              capstone.CS_MODE_BIG_ENDIAN | capstone.CS_MODE_M68K_000)

    def test_each_instruction_decodes_as_one(self):
        with open(CASES) as f:
            cases = [c for c in f.read().splitlines() if c.strip()]
        for c in cases:
            code, _ = assemble("    " + c, base=0x1000, symbols={"prg": 0x100000, "near": 0x1010})
            dis = list(self.md.disasm(code, 0x1000))
            self.assertEqual(len(dis), 1, c)
            self.assertEqual(dis[0].size, len(code), c)
            want = c.split()[0].split(".")[0].replace("movea", "move")
            got = dis[0].mnemonic.split(".")[0].replace("movea", "move")
            self.assertEqual(got, want, c)

    def test_branches_and_labels(self):
        code, sym = assemble("start:\n    bne.w there\n    bra.s start\n.loc:\n    beq.w .loc\n"
                             "there:\n    rts", base=0x2000)
        dis = [(i.mnemonic, i.op_str) for i in self.md.disasm(code, 0x2000)]
        self.assertEqual(dis, [("bne.w", "$200a"), ("bra.b", "$2000"), ("beq.w", "$2006"), ("rts", "")])
        self.assertEqual(sym["start.loc"], 0x2006)

    def test_errors(self):
        with self.assertRaises(AsmError):
            assemble("    moveq #300,d0")
        with self.assertRaises(AsmError):
            assemble("    bra.w nowhere")


if __name__ == "__main__":
    unittest.main()
