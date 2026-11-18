"""Runs a hand-built MMC1 test ROM through the tracer and checks that every
pattern the analyzer depends on is detected."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

from tests.romgen import Asm, ines
from tools.tracer.nes import NES
from tools.tracer.trace import Tracer, merge

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def build_rom():
    # --- fixed bank (bank 3 at $C000) ------------------------------------
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("CLD"); op("LDX", "imm", 0xFF); op("TXS")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x8000)        # MMC1 reset
    op("LDA", "imm", 1); op("JSR", "abs", "mmc1_prg")
    L("call_b1"); op("JSR", "abs", 0x8000)
    op("LDA", "imm", 2); op("JSR", "abs", "mmc1_prg")
    L("call_b2"); op("JSR", "abs", 0x8000)
    # jump table through JSR + PLA PLA + JMP ()
    op("LDA", "imm", 1)
    L("jsr_table"); op("JSR", "abs", "tablejump")
    a.word("jt0", "jt1")
    # never taken: one call with no way to know the bank, one after a bank switch
    L("jt0"); op("JSR", "abs", 0x8123)
    op("LDA", "imm", 2); op("JSR", "abs", "mmc1_prg")
    L("jt0_call"); op("JSR", "abs", 0x8000)
    op("JMP", "abs", "jt0")
    L("jt1")
    # RTS trick
    op("LDA", "imm", ">rts_target-1"); op("PHA")
    op("LDA", "imm", "<rts_target-1"); op("PHA")
    L("rts_trick"); op("RTS")
    L("rts_target")
    # carry passed into a subroutine, Z passed back out of one
    L("sec_in"); op("SEC"); op("JSR", "abs", "addsub")
    op("JSR", "abs", "cmpsub"); op("BEQ", "rel", "after_cmp")
    L("after_cmp")
    # BIT used to skip a 2-byte instruction
    op("LDA", "imm", 0); op("BEQ", "rel", "ovl_b")
    op("LDA", "imm", 7); a.byte(0x2C)
    L("ovl_c"); op("LDA", "imm", 9); op("JMP", "abs", "ovl_done")
    L("ovl_b"); op("JMP", "abs", "ovl_c")
    L("ovl_done")
    # copy code to RAM and run it
    op("LDX", "imm", 0)
    L("copy"); op("LDA", "absx", "ramcode"); op("STA", "absx", 0x0300)
    op("INX"); op("CPX", "imm", 5); op("BNE", "rel", "copy")
    op("JSR", "abs", 0x0300)
    # (zp),Y reading ROM and RAM through the same instruction
    op("LDA", "imm", 0x00); op("STA", "zp", 0x20)
    op("LDA", "imm", 0xC0); op("STA", "zp", 0x21)
    op("LDY", "imm", 0)
    op("JSR", "abs", "readptr")
    op("LDA", "imm", 0x03); op("STA", "zp", 0x21)
    op("JSR", "abs", "readptr")
    # sprite 0 at line 20, rendering on
    op("LDA", "imm", 20); op("STA", "abs", 0x0200)
    op("LDA", "imm", 2); op("STA", "abs", 0x4014)
    op("LDA", "imm", 0x18); op("STA", "abs", 0x2001)
    op("JSR", "abs", "do_tab2")
    # a table handler switches to bank 1 and jumps into banked code; that
    # code's RTS returns here, past the routine that owns the table
    op("LDA", "imm", 2); op("JSR", "abs", "mmc1_prg")
    op("JSR", "abs", "do_tab3")
    L("after_t3"); op("JSR", "abs", 0x82F0)
    # helper3 switches to bank 1 and jumps into banked code; that code's RTS
    # comes back here with bank 1 mapped
    op("JSR", "abs", "helper3")
    L("after_h3"); op("JSR", "abs", 0x82F0)
    # NMI on, then wait for vblank; from here on the work happens per frame
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("vbw"); op("BIT", "abs", 0x2002); op("BPL", "rel", "vbw")
    L("main")
    L("s0clear"); op("BIT", "abs", 0x2002); op("BVS", "rel", "s0clear")
    L("s0set"); op("BIT", "abs", 0x2002); op("BVC", "rel", "s0set")
    L("s0and"); op("LDA", "abs", 0x2002); op("AND", "imm", 0x40); op("BEQ", "rel", "s0and")
    op("INC", "zp", 0x12)
    op("JMP", "abs", "main")

    L("addsub"); op("LDA", "imm", 1); op("ADC", "imm", 1); op("STA", "zp", 0x16); op("RTS")
    L("cmpsub"); L("cmp_lda"); op("LDA", "zp", 0x16); L("cmp_cmp"); op("CMP", "imm", 3); op("RTS")
    # jump table with entries into the switched bank: one the trace takes
    # (bank 2 is mapped), one it never takes
    L("do_tab2"); op("LDA", "imm", 2)
    L("jsr_tab2"); op("JSR", "abs", "tablejump")
    a.word("t2a", "t2b", 0x8000, 0x8123)
    L("t2a"); op("RTS")
    L("t2b"); op("RTS")
    L("do_tab3"); op("LDA", "imm", 0); op("JSR", "abs", "tablejump")
    a.word("t3a", "t3b")
    L("t3a"); op("LDA", "imm", 1); op("JSR", "abs", "mmc1_prg")
    L("t3_jmp"); op("JMP", "abs", 0x82F0)
    L("t3b"); op("RTS")
    L("helper3"); op("LDA", "imm", 1); op("JSR", "abs", "mmc1_prg")
    L("h3_jmp"); op("JMP", "abs", 0x82F0)
    L("readptr"); op("LDA", "indy", 0x20); op("RTS")

    L("mmc1_prg")
    for i in range(5):
        op("STA", "abs", 0xE000)
        if i < 4:
            op("LSR", "acc")
    op("RTS")

    L("tablejump")
    op("ASL", "acc"); op("TAY")
    op("PLA"); op("STA", "zp", 0x00); op("PLA"); op("STA", "zp", 0x01)
    op("INY"); op("LDA", "indy", 0x00); op("STA", "zp", 0x02)
    op("INY"); op("LDA", "indy", 0x00); op("STA", "zp", 0x03)
    L("table_jmp"); op("JMP", "ind", 0x0002)

    L("ramcode"); a.byte(0xA9, 0x42, 0x85, 0x13, 0x60)       # LDA #$42 / STA $13 / RTS

    L("nmi"); op("INC", "zp", 0x11)
    op("LDA", "imm", 0); op("BNE", "rel", "nmi_never")
    op("RTI")
    L("nmi_never"); op("JSR", "abs", 0x8456); op("RTI")   # NMI: any bank can be mapped
    # called from bank 1 and bank 2 code; its untaken call depends on the caller
    L("helper2"); op("LDA", "imm", 0); op("BNE", "rel", "h2x"); op("RTS")
    L("h2x"); op("JSR", "abs", 0x8200)
    L("h2x2"); op("JSR", "abs", 0x8250); op("RTS")   # $8250: code in bank 1, data in bank 2
    L("irq"); op("RTI")
    fixed = bytearray(a.assemble())
    fixed += bytes(0x4000 - len(fixed))
    fixed[0x3FFA:0x4000] = bytes((a.labels["nmi"] & 0xFF, a.labels["nmi"] >> 8,
                                  a.labels["reset"] & 0xFF, a.labels["reset"] >> 8,
                                  a.labels["irq"] & 0xFF, a.labels["irq"] >> 8))

    def banked(ops, at_8250):
        b = Asm(0x8000)
        b.extern = a.labels
        for o in ops:
            b.op(*o)
        out = bytearray(b.assemble())
        out += bytes(0x300 - len(out))
        for off in (0x123, 0x200, 0x2F0):
            out[off] = 0x60  # RTS at $8123, $8200, $82F0
        out[0x250] = at_8250
        return bytes(out)
    b1 = banked([("JSR", "abs", "helper2"), ("LDA", "imm", 0x11), ("STA", "zp", 0x14), ("RTS",)], 0x60)
    b2 = banked([("JSR", "abs", "helper2"), ("INC", "zp", 0x15), ("INC", "zp", 0x15), ("RTS",)], 0x02)
    rom = ines([bytes(16), b1, b2, bytes(fixed)], mapper=1)
    return rom, a.labels


def L(labels, name, bank=3):
    return f"b{bank}:{labels[name]:04X}"


class TracerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rom, cls.labels = build_rom()
        nes = NES(cls.rom, region="pal")
        tracer = Tracer(nes)
        for _ in range(10):
            nes.run_frame()
        cls.nes = nes
        cls.data = tracer.to_json()

    def test_program_ran(self):
        ram = self.nes.bus.ram
        self.assertEqual(ram[0x14], 0x11, "bank 1 routine")
        self.assertEqual(ram[0x15], 4, "bank 2 routine (direct and through the table)")
        self.assertEqual(ram[0x13], 0x42, "RAM routine")
        self.assertGreaterEqual(ram[0x11], 8, "NMI once per frame")
        self.assertGreaterEqual(ram[0x12], 8, "sprite-0 loop once per frame")

    def test_banks_and_ram_code(self):
        ex = self.data["executed"]
        self.assertIn("8000", ex["b1"])
        self.assertIn("8000", ex["b2"])
        self.assertIn("0300", ex["ram"])
        self.assertNotIn("b0", ex)

    def test_calls_into_switched_banks(self):
        self.assertEqual(self.data["calls"][L(self.labels, "call_b1")], ["b1:8000"])
        self.assertEqual(self.data["calls"][L(self.labels, "call_b2")], ["b2:8000"])

    def test_jump_table(self):
        lb = self.labels
        self.assertEqual(self.data["indirect_jumps"][L(lb, "table_jmp")],
                         ["b2:8000", L(lb, "jt1"), L(lb, "t3a")])
        self.assertIn(L(lb, "jsr_table"), self.data["dropped_returns"])

    def test_rts_trick(self):
        lb = self.labels
        self.assertEqual(self.data["rts_jumps"], {L(lb, "rts_trick"): [L(lb, "rts_target")]})

    def test_interrupts(self):
        self.assertEqual(self.data["interrupts"], {"nmi": [L(self.labels, "nmi")]})
        self.assertEqual(self.data["rti_jumps"], {})

    def test_bank_writes(self):
        sites = self.data["bank_writes"]
        self.assertEqual(len(sites), 6)  # reset write + 5 serial writes

    def test_io_and_regions(self):
        lb = self.labels
        s0 = L(lb, "s0set")
        self.assertIn("r2002", self.data["io"][s0])
        self.assertEqual(self.data["mem_regions"][L(lb, "readptr")], ["ram", "rom"])

    def test_merge_and_cli(self):
        m = merge(self.data, self.data)
        self.assertEqual(m["frames"], 20)
        site = L(self.labels, "nmi")
        self.assertEqual(m["executed"]["b3"][site.split(":")[1]],
                         2 * self.data["executed"]["b3"][site.split(":")[1]])
        with tempfile.TemporaryDirectory() as d:
            rom = os.path.join(d, "t.nes")
            with open(rom, "wb") as f:
                f.write(self.rom)
            inp = os.path.join(d, "in.txt")
            with open(inp, "w") as f:
                f.write("0 -\n3 START+A\n5 -\n")
            out = os.path.join(d, "t.json")
            subprocess.run([sys.executable, "-m", "tools.tracer", "run", rom,
                            "--frames", "8", "--input", inp, "--out", out],
                           cwd=ROOT, check=True, capture_output=True)
            with open(out) as f:
                data = json.load(f)
            self.assertEqual(data["format"], "nes2st-trace")
            self.assertEqual(data["frames"], 8)


if __name__ == "__main__":
    unittest.main()
