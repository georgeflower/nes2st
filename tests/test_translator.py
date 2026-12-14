"""Translator and test bench: the translated 68000 code must leave NES RAM
exactly as the 6502 does."""
import os
import random
import subprocess
import sys
import tempfile
import unittest

from tests.romgen import Asm, ines
from tests.test_tracer import build_rom
from tools.bench.bench import run, build
from tools.tracer.nes import NES
from tools.tracer.trace import Tracer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def trace_of(rom, frames=10):
    nes = NES(rom)
    tr = Tracer(nes)
    for _ in range(frames):
        nes.run_frame()
    return tr.to_json()


READS = ["LDA", "LDX", "LDY", "AND", "ORA", "EOR", "ADC", "SBC", "CMP", "CPX", "CPY", "BIT"]
RMW = ["INC", "DEC", "ASL", "LSR", "ROL", "ROR"]
IMPLIED = ["TAX", "TAY", "TXA", "TYA", "INX", "INY", "DEX", "DEY", "CLC", "SEC", "CLV",
           "ASL", "LSR", "ROL", "ROR", "PHA", "PLA", "PHP", "PLP", "TSX"]
MODES = {
    "LDA": ["imm", "zp", "zpx", "abs", "absx", "absy", "indy", "indx"],
    "LDX": ["imm", "zp", "zpy", "abs", "absy"],
    "LDY": ["imm", "zp", "zpx", "abs", "absx"],
    "AND": ["imm", "zp", "zpx", "abs", "absx", "indy"],
    "ORA": ["imm", "zp", "abs", "absy", "indx"],
    "EOR": ["imm", "zp", "zpx", "abs", "indy"],
    "ADC": ["imm", "zp", "zpx", "abs", "absx", "indy"],
    "SBC": ["imm", "zp", "zpx", "abs", "absy", "indy"],
    "CMP": ["imm", "zp", "zpx", "abs", "absx", "indy"],
    "CPX": ["imm", "zp", "abs"],
    "CPY": ["imm", "zp", "abs"],
    "BIT": ["zp", "abs"],
    "STA": ["zp", "zpx", "abs", "absx", "absy", "indy", "indx"],
    "STX": ["zp", "zpy", "abs"],
    "STY": ["zp", "zpx", "abs"],
    "INC": ["zp", "zpx", "abs", "absx"],
    "DEC": ["zp", "zpx", "abs", "absx"],
    "ASL": ["zp", "zpx", "abs", "absx"],
    "LSR": ["zp", "zpx", "abs", "absx"],
    "ROL": ["zp", "zpx", "abs", "absx"],
    "ROR": ["zp", "zpx", "abs", "absx"],
}
BRANCH_FOR = {"N": ["BMI", "BPL"], "Z": ["BEQ", "BNE"], "C": ["BCC", "BCS"], "V": ["BVC", "BVS"]}
KILL = {"N": ["PHA", "PLA"], "Z": ["PHA", "PLA"], "C": ["CLC"], "V": ["CLV"]}
SETS = {"LDA": "NZ", "LDX": "NZ", "LDY": "NZ", "AND": "NZ", "ORA": "NZ", "EOR": "NZ",
        "ADC": "NZCV", "SBC": "NZCV", "CMP": "NZC", "CPX": "NZC", "CPY": "NZC", "BIT": "NZV",
        "INC": "NZ", "DEC": "NZ", "ASL": "NZC", "LSR": "NZC", "ROL": "NZC", "ROR": "NZC",
        "TAX": "NZ", "TAY": "NZ", "TXA": "NZ", "TYA": "NZ", "INX": "NZ", "INY": "NZ",
        "DEX": "NZ", "DEY": "NZ", "PLA": "NZ", "TSX": "NZ"}


def fuzz_rom(seed, n_ops=180):
    """Random instructions, each followed by a dump of A, X, Y and P to RAM.
    Some are followed by a branch over an INY, then an instruction that
    makes the branch's flag dead, so the flag only lives until the branch."""
    rng = random.Random(seed)
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("CLD"); op("LDX", "imm", 0xFF); op("TXS")
    for zp in range(0x10, 0x40):
        op("LDA", "imm", rng.randrange(256)); op("STA", "zp", zp)
    op("LDA", "imm", 0x00); op("STA", "zp", 0x20)
    op("LDA", "imm", 0x02); op("STA", "zp", 0x21)       # ($20) -> $0200
    op("LDA", "imm", 0x10); op("STA", "zp", 0x30)
    op("LDA", "imm", 0x02); op("STA", "zp", 0x31)       # ($30) -> $0210
    for i in range(0, 0x100, 7):
        op("LDA", "imm", rng.randrange(256)); op("STA", "abs", 0x0200 + i)
    op("LDA", "imm", rng.randrange(256)); op("LDX", "imm", rng.randrange(256))
    op("LDY", "imm", rng.randrange(256))
    depth = 0

    def operand(mode):
        if mode in ("zp", "zpx", "zpy"):
            return rng.randrange(0x10, 0x40)
        if mode in ("abs", "absx", "absy"):
            return 0x0200 + rng.randrange(0x100) if mode == "abs" else 0x0200
        if mode == "indy":
            return 0x20
        if mode == "indx":
            return 0x30
        return rng.randrange(256)

    for i in range(n_ops):
        kind = rng.random()
        if kind < 0.45:
            mn = rng.choice(READS)
            mode = rng.choice(MODES[mn])
            if mode == "indx":
                op("LDX", "imm", 0)
            op(mn, mode, operand(mode))
        elif kind < 0.6:
            mn = rng.choice(RMW)
            mode = rng.choice(MODES[mn])
            op(mn, mode, operand(mode))
        elif kind < 0.7:
            mn = rng.choice(["STA", "STX", "STY"])
            mode = rng.choice(MODES[mn])
            if mode == "indx":
                op("LDX", "imm", 0)
            op(mn, mode, operand(mode))
        else:
            mn = rng.choice(IMPLIED)
            if mn == "PHA" or mn == "PHP":
                if depth > 8:
                    continue
                depth += 1
            if mn == "PLA" or mn == "PLP":
                if depth == 0:
                    continue
                depth -= 1
            op(mn, "acc" if mn in RMW else "imp")
        if mn in SETS and rng.random() < 0.5:
            f = rng.choice(SETS[mn])
            br = rng.choice(BRANCH_FOR[f])
            op(br, "rel", f"skip{i}")
            op("INY")
            L(f"skip{i}")
            # make the branch's flag dead, and sometimes every flag the op sets
            kill = set(SETS[mn]) if rng.random() < 0.5 else {f}
            ops = []
            for g in "NZCV":
                if g in kill:
                    ops += [k for k in KILL[g] if k not in ops]
            for k in ops:
                op(k)
        # dump the registers and flags
        op("PHP")
        op("STA", "abs", 0x0400 + i)
        op("STX", "abs", 0x0500 + i)
        op("STY", "abs", 0x0600 + i)
        op("PLA")
        op("STA", "abs", 0x0700 + i)
        op("PHA")
        op("LDA", "abs", 0x0400 + i)
        op("PLP")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("idle"); op("JMP", "abs", "idle")
    L("nmi"); op("RTI")
    code = bytearray(a.assemble())
    assert len(code) < 0x3FFA, len(code)
    code += bytes(0x4000 - len(code))
    code[0x3FFA:0x4000] = bytes((a.labels["nmi"] & 0xFF, a.labels["nmi"] >> 8,
                                 a.labels["reset"] & 0xFF, a.labels["reset"] >> 8,
                                 a.labels["nmi"] & 0xFF, a.labels["nmi"] >> 8))
    return ines([bytes(code)], mapper=0)


def long_nmi_rom():
    """An NMI that runs past the end of the frame (with the NMI switched off
    meanwhile) and reads the controller after the frame ended, like
    Zelda's while loading."""
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
    L("vw"); op("BIT", "abs", 0x2002); op("BPL", "rel", "vw")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("idle"); op("JMP", "abs", "idle")
    L("nmi")
    op("LDA", "imm", 0); op("STA", "abs", 0x2000)
    # work before the controller read: it lands in the next frame
    op("LDY", "imm", 8)
    L("pre_o"); op("LDX", "imm", 0)
    L("pre_i"); op("DEX"); op("BNE", "rel", "pre_i")
    op("DEY"); op("BNE", "rel", "pre_o")
    op("LDA", "imm", 1); op("STA", "abs", 0x4016)
    op("LDA", "imm", 0); op("STA", "abs", 0x4016)
    op("LDX", "imm", 8)
    L("rd"); op("LDA", "abs", 0x4016); op("LSR", "acc"); op("ROL", "zp", 0x10)
    op("DEX"); op("BNE", "rel", "rd")
    op("INC", "zp", 0x11)
    op("LDY", "imm", 10)
    L("outer"); op("LDX", "imm", 0)
    L("inner"); op("DEX"); op("BNE", "rel", "inner")
    op("DEY"); op("BNE", "rel", "outer")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    op("RTI")
    code = bytearray(a.assemble())
    code += bytes(0x4000 - len(code))
    n, r = a.labels["nmi"], a.labels["reset"]
    code[0x3FFA:0x4000] = bytes((n & 0xFF, n >> 8, r & 0xFF, r >> 8, n & 0xFF, n >> 8))
    return ines([bytes(code)], mapper=0)


def big_mmc1_rom():
    """8 x 16 KB MMC1: the fixed bank (7) starts at offset $1C000 in PRG, so
    reads of fixed-bank data need more than 16 bits of offset."""
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
    op("LDA", "abs", "table"); op("STA", "zp", 0x10)
    op("LDX", "imm", 3)
    L("copy"); op("LDA", "absx", "table"); op("STA", "zpx", 0x20)
    op("DEX"); op("BPL", "rel", "copy")
    L("vw"); op("BIT", "abs", 0x2002); op("BPL", "rel", "vw")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("idle"); op("JMP", "abs", "idle")
    L("nmi"); op("INC", "zp", 0x11); op("RTI")
    L("table"); a.byte(0x5A, 0x6B, 0x7C, 0x8D)
    code = bytearray(a.assemble())
    code += bytes(0x4000 - len(code))
    n, r = a.labels["nmi"], a.labels["reset"]
    code[0x3FFA:0x4000] = bytes((n & 0xFF, n >> 8, r & 0xFF, r >> 8, n & 0xFF, n >> 8))
    # the same address in the other banks holds different bytes
    other = bytearray(range(256)) * 64
    return ines([bytes(other)] * 7 + [bytes(code)], mapper=1)


def tricks_rom():
    """Stack tricks from Faxanadu: a far call through a helper that reads the
    target from data after the JSR and pushes its own return address, a jump
    table through PHA/PHA/RTS, and waits for the NMI that compare RAM with
    RAM (and one through a JSR)."""
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
    L("vw"); op("BIT", "abs", 0x2002); op("BPL", "rel", "vw")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("main")
    op("JSR", "abs", "far"); a.word("tgt-1")            # far call: target in data
    op("INC", "zp", 0x30)                                # comes back here
    op("LDA", "zp", 0x31); op("INC", "zp", 0x31); op("AND", "imm", 1); op("ASL", "acc")
    op("TAY"); op("LDA", "absy", "tab+1"); op("PHA"); op("LDA", "absy", "tab"); op("PHA")
    op("RTS")                                            # jump table
    L("back")
    op("LDA", "zp", 0x11); op("CLC"); op("ADC", "imm", 2); op("STA", "zp", 0x12)
    L("w1"); op("LDA", "zp", 0x11); op("CMP", "zp", 0x12); op("BCC", "rel", "w1")
    L("w2"); op("JSR", "abs", "chk"); op("BCC", "rel", "w2")
    op("INC", "zp", 0x33)
    op("JMP", "abs", "main")
    L("chk"); op("LDA", "zp", 0x11); op("SEC"); op("SBC", "zp", 0x12); op("CMP", "imm", 3)
    op("RTS")
    L("far")
    op("PLA"); op("STA", "zp", 0xE0); op("PLA"); op("STA", "zp", 0xE1)
    op("LDA", "zp", 0xE0); op("CLC"); op("ADC", "imm", 2); op("STA", "zp", 0xE2)
    op("LDA", "zp", 0xE1); op("ADC", "imm", 0); op("PHA"); op("LDA", "zp", 0xE2); op("PHA")
    op("LDY", "imm", 1); op("LDA", "indy", 0xE0); op("STA", "zp", 0xE3)
    op("INY"); op("LDA", "indy", 0xE0); op("STA", "zp", 0xE4)
    op("LDA", "imm", ">epi-1"); op("PHA"); op("LDA", "imm", "<epi-1"); op("PHA")
    op("LDA", "zp", 0xE4); op("PHA"); op("LDA", "zp", 0xE3); op("PHA")
    op("RTS")
    L("epi"); op("INC", "zp", 0x34); op("RTS")
    L("tgt"); op("INC", "zp", 0x35); op("RTS")
    L("j0"); op("INC", "zp", 0x36); op("JMP", "abs", "back")
    L("j1"); op("INC", "zp", 0x37); op("JMP", "abs", "back")
    L("nmi"); op("INC", "zp", 0x11); op("RTI")
    L("tab"); a.word("j0-1", "j1-1")
    code = bytearray(a.assemble())
    code += bytes(0x4000 - len(code))
    n, r = a.labels["nmi"], a.labels["reset"]
    code[0x3FFA:0x4000] = bytes((n & 0xFF, n >> 8, r & 0xFF, r >> 8, n & 0xFF, n >> 8))
    return ines([bytes(code)], mapper=0)


def busy_rom():
    """Kid Icarus's main loop: it keeps working until the NMI sets a flag
    (the NES interrupts it; the ST must let the NMI in where the tracer saw
    it come in), and the work loop pushes its own return address and leaves
    through a branch to an RTS that only ever jumps."""
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
    L("vw"); op("BIT", "abs", 0x2002); op("BPL", "rel", "vw")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("main")
    op("JSR", "abs", "work"); op("LDA", "zp", 0x40); op("BPL", "rel", "main")
    op("LDA", "imm", 0); op("STA", "zp", 0x40); op("INC", "zp", 0x41)
    op("JMP", "abs", "main")
    L("work")
    op("LDX", "imm", 0)
    L("wl"); op("LDA", "imm", ">cont-1"); op("PHA"); op("LDA", "imm", "<cont-1"); op("PHA")
    op("LDA", "zpx", 0x50); op("BEQ", "rel", "r1")
    op("LDA", "imm", 2); op("STA", "zpx", 0x60); op("RTS")
    L("r1"); op("LDA", "imm", 1); op("STA", "zpx", 0x60); op("RTS")
    L("cont"); op("INX"); op("CPX", "imm", 3); op("BCC", "rel", "wl")
    op("RTS")
    L("nmi"); op("SEC"); op("ROR", "zp", 0x40); op("INC", "zp", 0x51); op("RTI")
    code = bytearray(a.assemble())
    code += bytes(0x4000 - len(code))
    n, r = a.labels["nmi"], a.labels["reset"]
    code[0x3FFA:0x4000] = bytes((n & 0xFF, n >> 8, r & 0xFF, r >> 8, n & 0xFF, n >> 8))
    return ines([bytes(code)], mapper=0)


def tasks_rom():
    """Little Nemo's scheduler: tasks with their own stacks in page 1; a
    task gives way with JSR yield (which keeps S and jumps back to the
    scheduler), and the scheduler carries on with a task by TXS + RTS. One
    task yields from inside a subroutine."""
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
    L("vw"); op("BIT", "abs", 0x2002); op("BPL", "rel", "vw")
    op("LDA", "imm", 8); op("STA", "zp", 0x00); op("STA", "zp", 0x04)   # two new tasks
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("sched"); op("LDX", "imm", 0xFF); op("TXS"); op("LDY", "imm", 0)
    L("look"); op("LDA", "zpy" if False else "absy", 0x0000); op("CMP", "imm", 4)
    op("BCS", "rel", "run")
    op("INY"); op("INY"); op("INY"); op("INY"); op("CPY", "imm", 8); op("BNE", "rel", "look")
    op("LDA", "imm", 0); op("STA", "zp", 0x13)
    L("wait"); op("LDA", "zp", 0x13); op("BEQ", "rel", "wait")
    op("JMP", "abs", "sched")
    L("run"); op("STY", "zp", 0x12); op("CMP", "imm", 8); op("BEQ", "rel", "start")
    op("LDA", "imm", 2); op("STA", "absy", 0x0000)
    op("LDX", "absy", 0x0002); op("TXS"); op("RTS")
    L("start"); op("LDA", "imm", 2); op("STA", "absy", 0x0000)
    op("TYA"); op("ASL", "acc"); op("ASL", "acc"); op("ASL", "acc"); op("ORA", "imm", 0x1F)
    op("TAX"); op("TXS")
    op("LDA", "absy", "entries"); op("STA", "zp", 0x10)
    op("LDA", "absy", "entries+1"); op("STA", "zp", 0x11)
    op("JMP", "ind", 0x0010)
    L("yield"); op("PHA"); op("LDY", "zp", 0x12); op("LDA", "imm", 1); op("STA", "absy", 0x0000)
    op("PLA"); op("STA", "absy", 0x0001); op("TSX"); op("TXA"); op("STA", "absy", 0x0002)
    op("JMP", "abs", "sched")
    L("taskA"); op("INC", "zp", 0x20); op("LDA", "imm", 1); op("JSR", "abs", "yield")
    op("INC", "zp", 0x21); op("LDA", "imm", 2); op("JSR", "abs", "yield"); op("JMP", "abs", "taskA")
    L("taskB"); op("JSR", "abs", "sub"); op("LDA", "imm", 3); op("JSR", "abs", "yield")
    op("JMP", "abs", "taskB")
    L("sub"); op("INC", "zp", 0x22); op("LDA", "imm", 1); op("JSR", "abs", "yield")
    op("INC", "zp", 0x23); op("RTS")
    L("nmi"); op("PHA"); op("TXA"); op("PHA")
    op("LDX", "imm", 0)
    L("tick"); op("LDA", "zpx", 0x00); op("CMP", "imm", 1); op("BNE", "rel", "nt")
    op("DEC", "zpx", 0x01); op("BNE", "rel", "nt"); op("LDA", "imm", 4); op("STA", "zpx", 0x00)
    L("nt"); op("INX"); op("INX"); op("INX"); op("INX"); op("CPX", "imm", 8); op("BNE", "rel", "tick")
    op("INC", "zp", 0x13)
    op("PLA"); op("TAX"); op("PLA"); op("RTI")
    L("entries"); a.word("taskA", 0, "taskB", 0)
    code = bytearray(a.assemble())
    code += bytes(0x4000 - len(code))
    n, r = a.labels["nmi"], a.labels["reset"]
    code[0x3FFA:0x4000] = bytes((n & 0xFF, n >> 8, r & 0xFF, r >> 8, n & 0xFF, n >> 8))
    return ines([bytes(code)], mapper=0)


def fill_rom():
    """VRAM fill loops (STA/STX $2007; DEX/DEY; BNE), which the translator
    does in one ppu_fill call: VRAM, the registers and the flags afterwards
    must come out as on the NES. One loop starts at 0 (256 writes)."""
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
    L("vw"); op("BIT", "abs", 0x2002); op("BPL", "rel", "vw")
    op("LDA", "imm", 0x20); op("STA", "abs", 0x2006); op("LDA", "imm", 0x10); op("STA", "abs", 0x2006)
    op("LDA", "imm", 0x5A); op("LDX", "imm", 40)
    L("f1"); op("STA", "abs", 0x2007); op("DEX"); op("BNE", "rel", "f1")
    op("PHP"); op("PLA"); op("STA", "zp", 0x30); op("STX", "zp", 0x31)
    op("LDA", "imm", 0x23); op("STA", "abs", 0x2006); op("LDA", "imm", 0x00); op("STA", "abs", 0x2006)
    op("LDX", "imm", 0x77); op("LDY", "imm", 0)
    L("f2"); op("STX", "abs", 0x2007); op("DEY"); op("BNE", "rel", "f2")
    op("STY", "zp", 0x32); op("STX", "zp", 0x33)
    op("LDA", "imm", 0x20); op("STA", "abs", 0x2006); op("LDA", "imm", 0x0E); op("STA", "abs", 0x2006)
    op("LDA", "abs", 0x2007); op("LDY", "imm", 0)
    L("rd"); op("LDA", "abs", 0x2007); op("STA", "absy", 0x0300); op("INY"); op("BNE", "rel", "rd")
    op("LDA", "imm", 0x23); op("STA", "abs", 0x2006); op("LDA", "imm", 0xF8); op("STA", "abs", 0x2006)
    op("LDA", "abs", 0x2007); op("LDY", "imm", 0)
    L("rd2"); op("LDA", "abs", 0x2007); op("STA", "absy", 0x0400); op("INY"); op("CPY", "imm", 16)
    op("BNE", "rel", "rd2")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("main"); op("JMP", "abs", "main")
    L("nmi"); op("INC", "zp", 0x41); op("RTI")
    code = bytearray(a.assemble())
    code += bytes(0x4000 - len(code))
    n, r = a.labels["nmi"], a.labels["reset"]
    code[0x3FFA:0x4000] = bytes((n & 0xFF, n >> 8, r & 0xFF, r >> 8, n & 0xFF, n >> 8))
    return ines([bytes(code)], mapper=0)


def nmi_in_switched_bank_rom():
    """Tetris: MMC1 with 2 x 16 KB, the NMI vector points into $8000-$BFFF
    (the switched window), where bank 0 sits from power-on."""
    lo = Asm(0x8000)
    lo.label("pad"); lo.byte(0, 0, 0, 0, 0)
    lo.label("nmi"); lo.op("INC", "zp", 0x11); lo.op("LDA", "zp", 0x11)
    lo.op("STA", "zp", 0x12); lo.op("RTI")
    low = bytearray(lo.assemble()); low += bytes(0x4000 - len(low))
    a = Asm(0xC000)
    L, op = a.label, a.op
    L("reset")
    op("SEI"); op("LDX", "imm", 0xFF); op("TXS")
    L("vw"); op("BIT", "abs", 0x2002); op("BPL", "rel", "vw")
    op("LDA", "imm", 0x80); op("STA", "abs", 0x2000)
    L("idle"); op("JMP", "abs", "idle")
    code = bytearray(a.assemble())
    code += bytes(0x4000 - len(code))
    n, r = 0x8005, a.labels["reset"]
    code[0x3FFA:0x4000] = bytes((n & 0xFF, n >> 8, r & 0xFF, r >> 8, n & 0xFF, n >> 8))
    return ines([bytes(low), bytes(code)], mapper=1)


class TranslatorTest(unittest.TestCase):
    def test_nmi_handler_in_switched_bank(self):
        rom = nmi_in_switched_bank_rom()
        tr = trace_of(rom, 10)
        built = build(rom, tr)
        self.assertEqual(built[1].entry_labels().get("nmi"), "b0_8005")
        res = run(rom, tr, 6, lambda f: 0, built=built)
        self.assertIsNone(res.error)
        self.assertTrue(res.ok, "\n".join(res.lines))
        from tools.st.build import build_program
        build_program(rom, tr)          # used to stop: "the nmi handler was not found"

    def test_vram_fill_idiom(self):
        rom = fill_rom()
        tr = trace_of(rom, 10)
        built = build(rom, tr)
        self.assertEqual(len(built[1].idioms), 2)
        res = run(rom, tr, 6, lambda f: 0, built=built)
        self.assertIsNone(res.error)
        self.assertTrue(res.ok, "\n".join(res.lines))

    def test_tasks_with_their_own_stacks(self):
        rom = tasks_rom()
        tr = trace_of(rom, 40)
        res = run(rom, tr, 30, lambda f: 0)
        self.assertIsNone(res.error)
        self.assertTrue(res.ok, "\n".join(res.lines))

    def test_nmi_comes_in_on_a_busy_loop(self):
        rom = busy_rom()
        tr = trace_of(rom, 40)
        self.assertTrue(tr.get("nmi_loops"))
        res = run(rom, tr, 30, lambda f: 0)
        self.assertIsNone(res.error)
        self.assertTrue(res.ok, "\n".join(res.lines))
        self.assertEqual(res.nmis, 30)

    def test_stack_tricks(self):
        rom = tricks_rom()
        res = run(rom, trace_of(rom, 40), 30, lambda f: 0)
        self.assertIsNone(res.error)
        self.assertTrue(res.ok, "\n".join(res.lines))

    def test_fixed_bank_data_past_64k(self):
        rom = big_mmc1_rom()
        res = run(rom, trace_of(rom, 4), 3, lambda f: 0)
        self.assertIsNone(res.error)
        self.assertTrue(res.ok, "\n".join(res.lines))

    def test_long_nmi_buttons(self):
        rom = long_nmi_rom()
        res = run(rom, trace_of(rom, 4), 6, lambda f: (f * 37) & 0xFF)
        self.assertIsNone(res.error)
        self.assertTrue(res.ok, "\n".join(res.lines))

    def test_test_rom(self):
        rom, _ = build_rom()
        res = run(rom, trace_of(rom), 8, lambda f: 0)
        self.assertIsNone(res.error)
        self.assertTrue(res.ok, "\n".join(res.lines))
        self.assertEqual(res.nmis, 8)

    def test_random_instructions(self):
        for seed in range(6):
            with self.subTest(seed=seed):
                rom = fuzz_rom(seed)
                res = run(rom, trace_of(rom, 3), 2, lambda f: 0)
                self.assertIsNone(res.error)
                self.assertTrue(res.ok, f"seed {seed}:\n" + "\n".join(res.lines))

    def test_interpreter_test_rom(self):
        rom, _ = build_rom()
        tr = trace_of(rom)
        near = []
        for n in (1, 2, 3, 4):
            with self.subTest(omit_every=n):
                built = build(rom, tr, omit_every=n)
                # branches to untranslated code go through a jmp: the stubs
                # sit after all the code, out of branch range in a big game
                src = built[1].source
                near.append(".near:" in src)
                res = run(rom, tr, 8, lambda f: 0, built=built)
                self.assertIsNone(res.error)
                self.assertTrue(res.ok, "\n".join(res.lines))
                self.assertGreater(res.interp_count, 0)
        self.assertTrue(any(near))

    def test_interpreter_random_instructions(self):
        # everything but the busy-waits left to the interpreter
        for seed in range(6):
            with self.subTest(seed=seed):
                rom = fuzz_rom(seed)
                tr = trace_of(rom, 3)
                res = run(rom, tr, 2, lambda f: 0, built=build(rom, tr, omit_every=1))
                self.assertIsNone(res.error)
                self.assertTrue(res.ok, f"seed {seed}:\n" + "\n".join(res.lines))
                self.assertGreater(res.interp_count, 1000)

    def test_cli(self):
        rom, _ = build_rom()
        with tempfile.TemporaryDirectory() as d:
            rp = os.path.join(d, "t.nes")
            with open(rp, "wb") as f:
                f.write(rom)
            tp = os.path.join(d, "t.json")
            subprocess.run([sys.executable, "-m", "tools.tracer", "run", rp, "--frames", "10",
                            "--out", tp, "-q"], cwd=ROOT, check=True, capture_output=True)
            out = os.path.join(d, "t.s")
            subprocess.run([sys.executable, "-m", "tools.translator", rp, tp, "--out", out, "-q"],
                           cwd=ROOT, check=True, capture_output=True)
            with open(out, encoding="utf-8") as f:
                self.assertIn("disp_table:", f.read())
            r = subprocess.run([sys.executable, "-m", "tools.bench", rp, tp, "--nmis", "6"],
                               cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("match", r.stdout)


if __name__ == "__main__":
    unittest.main()
