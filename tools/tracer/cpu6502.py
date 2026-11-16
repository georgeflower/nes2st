"""NMOS 6502 core for the nes2st tracer.

Accuracy goal: instruction-exact (registers, flags, memory, cycle counts
including page-cross and branch penalties). Not cycle-stepped inside an
instruction; the tracer only needs per-instruction behaviour.

The NES 2A03 has no decimal mode, so decimal is off by default. It can be
switched on to run the Klaus Dormann functional test.
"""

C, Z, I, D, B, U, V, N = 1, 2, 4, 8, 16, 32, 64, 128

# Addressing modes
IMP, ACC, IMM, ZP, ZPX, ZPY, ABS, ABSX, ABSY, IND, INDX, INDY, REL = range(13)
MODE_LEN = {IMP: 1, ACC: 1, IMM: 2, ZP: 2, ZPX: 2, ZPY: 2, ABS: 3, ABSX: 3,
            ABSY: 3, IND: 3, INDX: 2, INDY: 2, REL: 2}
MODE_NAME = {IMP: "imp", ACC: "acc", IMM: "imm", ZP: "zp", ZPX: "zpx",
             ZPY: "zpy", ABS: "abs", ABSX: "absx", ABSY: "absy", IND: "ind",
             INDX: "indx", INDY: "indy", REL: "rel"}

# Ops that take the +1 page-cross penalty on indexed reads
READ_OPS = {"ADC", "AND", "CMP", "EOR", "LDA", "LDX", "LDY", "ORA", "SBC", "NOP"}


def _build_table():
    t = [None] * 256

    def op(code, mn, mode, cyc):
        assert t[code] is None, hex(code)
        t[code] = (mn, mode, cyc)

    # cc=01 group: ORA AND EOR ADC STA LDA CMP SBC
    group1 = ["ORA", "AND", "EOR", "ADC", "STA", "LDA", "CMP", "SBC"]
    modes1 = [(INDX, 6), (ZP, 3), (IMM, 2), (ABS, 4),
              (INDY, 5), (ZPX, 4), (ABSY, 4), (ABSX, 4)]
    for aaa, mn in enumerate(group1):
        for bbb, (mode, cyc) in enumerate(modes1):
            code = (aaa << 5) | (bbb << 2) | 1
            if mn == "STA":
                if mode == IMM:
                    op(code, "NOP", IMM, 2)  # unofficial $89
                    continue
                cyc = {ABSY: 5, ABSX: 5, INDY: 6}.get(mode, cyc)
            op(code, mn, mode, cyc)

    # shifts / inc / dec
    for mn, base in (("ASL", 0x00), ("ROL", 0x20), ("LSR", 0x40), ("ROR", 0x60)):
        op(base | 0x0A, mn, ACC, 2)
        op(base | 0x06, mn, ZP, 5)
        op(base | 0x16, mn, ZPX, 6)
        op(base | 0x0E, mn, ABS, 6)
        op(base | 0x1E, mn, ABSX, 7)
    for mn, base in (("DEC", 0xC0), ("INC", 0xE0)):
        op(base | 0x06, mn, ZP, 5)
        op(base | 0x16, mn, ZPX, 6)
        op(base | 0x0E, mn, ABS, 6)
        op(base | 0x1E, mn, ABSX, 7)

    for code, mn in ((0x10, "BPL"), (0x30, "BMI"), (0x50, "BVC"), (0x70, "BVS"),
                     (0x90, "BCC"), (0xB0, "BCS"), (0xD0, "BNE"), (0xF0, "BEQ")):
        op(code, mn, REL, 2)

    op(0x24, "BIT", ZP, 3); op(0x2C, "BIT", ABS, 4)
    op(0x00, "BRK", IMP, 7)
    op(0xE0, "CPX", IMM, 2); op(0xE4, "CPX", ZP, 3); op(0xEC, "CPX", ABS, 4)
    op(0xC0, "CPY", IMM, 2); op(0xC4, "CPY", ZP, 3); op(0xCC, "CPY", ABS, 4)
    op(0x4C, "JMP", ABS, 3); op(0x6C, "JMP", IND, 5)
    op(0x20, "JSR", ABS, 6)
    op(0xA2, "LDX", IMM, 2); op(0xA6, "LDX", ZP, 3); op(0xB6, "LDX", ZPY, 4)
    op(0xAE, "LDX", ABS, 4); op(0xBE, "LDX", ABSY, 4)
    op(0xA0, "LDY", IMM, 2); op(0xA4, "LDY", ZP, 3); op(0xB4, "LDY", ZPX, 4)
    op(0xAC, "LDY", ABS, 4); op(0xBC, "LDY", ABSX, 4)
    op(0x86, "STX", ZP, 3); op(0x96, "STX", ZPY, 4); op(0x8E, "STX", ABS, 4)
    op(0x84, "STY", ZP, 3); op(0x94, "STY", ZPX, 4); op(0x8C, "STY", ABS, 4)
    for code, mn, cyc in ((0x48, "PHA", 3), (0x08, "PHP", 3), (0x68, "PLA", 4),
                          (0x28, "PLP", 4), (0x40, "RTI", 6), (0x60, "RTS", 6),
                          (0x18, "CLC", 2), (0x38, "SEC", 2), (0x58, "CLI", 2),
                          (0x78, "SEI", 2), (0xB8, "CLV", 2), (0xD8, "CLD", 2),
                          (0xF8, "SED", 2), (0xCA, "DEX", 2), (0x88, "DEY", 2),
                          (0xE8, "INX", 2), (0xC8, "INY", 2), (0xAA, "TAX", 2),
                          (0xA8, "TAY", 2), (0xBA, "TSX", 2), (0x8A, "TXA", 2),
                          (0x9A, "TXS", 2), (0x98, "TYA", 2), (0xEA, "NOP", 2)):
        op(code, mn, IMP, cyc)

    # Unofficial NOPs (seen in a few commercial games)
    for code in (0x1A, 0x3A, 0x5A, 0x7A, 0xDA, 0xFA):
        op(code, "NOP", IMP, 2)
    for code in (0x80, 0x82, 0xC2, 0xE2):
        op(code, "NOP", IMM, 2)
    for code in (0x04, 0x44, 0x64):
        op(code, "NOP", ZP, 3)
    for code in (0x14, 0x34, 0x54, 0x74, 0xD4, 0xF4):
        op(code, "NOP", ZPX, 4)
    op(0x0C, "NOP", ABS, 4)
    for code in (0x1C, 0x3C, 0x5C, 0x7C, 0xDC, 0xFC):
        op(code, "NOP", ABSX, 4)
    return t


TABLE = _build_table()


class IllegalOpcode(Exception):
    def __init__(self, pc, opcode):
        super().__init__(f"illegal opcode ${opcode:02X} at ${pc:04X}")
        self.pc = pc
        self.opcode = opcode


class CPU:
    def __init__(self, bus, decimal=False):
        self.bus = bus
        self.read = bus.read
        self.write = bus.write
        self.decimal = decimal
        self.a = self.x = self.y = 0
        self.sp = 0xFD
        self.p = I | U
        self.pc = 0
        self.op_pc = 0  # address of the instruction being executed
        self.cycles = 0
        self.nmi_pending = False
        self.irq_line = False
        # hook(pc, opcode, mnemonic, mode, ea, sp_before) after each instruction
        self.hook = None
        # hook_int(kind, from_pc, vector_target) when NMI/IRQ is taken
        self.hook_int = None
        self._crossed = False

    def reset(self):
        self.pc = self.read(0xFFFC) | (self.read(0xFFFD) << 8)
        self.sp = (self.sp - 3) & 0xFF
        self.p |= I

    # -- helpers -------------------------------------------------------
    def _nz(self, v):
        self.p = (self.p & ~(N | Z)) | (v & N) | (0 if v else Z)

    def push(self, v):
        self.write(0x100 | self.sp, v & 0xFF)
        self.sp = (self.sp - 1) & 0xFF

    def pull(self):
        self.sp = (self.sp + 1) & 0xFF
        return self.read(0x100 | self.sp)

    def _read16_zp(self, zp):
        return self.read(zp & 0xFF) | (self.read((zp + 1) & 0xFF) << 8)

    def _interrupt(self, vector, kind):
        from_pc = self.pc
        self.push(self.pc >> 8)
        self.push(self.pc)
        self.push((self.p & ~B) | U)
        self.p |= I
        self.pc = self.read(vector) | (self.read(vector + 1) << 8)
        self.cycles += 7
        if self.hook_int:
            self.hook_int(kind, from_pc, self.pc)

    # -- effective address --------------------------------------------
    def _ea(self, mode):
        pc = self.pc
        rd = self.read
        if mode == IMM:
            self.pc = (pc + 1) & 0xFFFF
            return pc
        if mode == ZP:
            self.pc = (pc + 1) & 0xFFFF
            return rd(pc)
        if mode == ZPX:
            self.pc = (pc + 1) & 0xFFFF
            return (rd(pc) + self.x) & 0xFF
        if mode == ZPY:
            self.pc = (pc + 1) & 0xFFFF
            return (rd(pc) + self.y) & 0xFF
        if mode == ABS:
            self.pc = (pc + 2) & 0xFFFF
            return rd(pc) | (rd((pc + 1) & 0xFFFF) << 8)
        if mode == ABSX or mode == ABSY:
            self.pc = (pc + 2) & 0xFFFF
            base = rd(pc) | (rd((pc + 1) & 0xFFFF) << 8)
            ea = (base + (self.x if mode == ABSX else self.y)) & 0xFFFF
            self._crossed = (base ^ ea) & 0xFF00 != 0
            return ea
        if mode == INDX:
            self.pc = (pc + 1) & 0xFFFF
            return self._read16_zp(rd(pc) + self.x)
        if mode == INDY:
            self.pc = (pc + 1) & 0xFFFF
            base = self._read16_zp(rd(pc))
            ea = (base + self.y) & 0xFFFF
            self._crossed = (base ^ ea) & 0xFF00 != 0
            return ea
        if mode == IND:
            self.pc = (pc + 2) & 0xFFFF
            ptr = rd(pc) | (rd((pc + 1) & 0xFFFF) << 8)
            hi_ptr = (ptr & 0xFF00) | ((ptr + 1) & 0xFF)  # NMOS page-wrap bug
            return rd(ptr) | (rd(hi_ptr) << 8)
        if mode == REL:
            self.pc = (pc + 1) & 0xFFFF
            off = rd(pc)
            if off & 0x80:
                off -= 256
            return (self.pc + off) & 0xFFFF
        return None  # IMP / ACC

    # -- arithmetic ----------------------------------------------------
    def _adc(self, m):
        a = self.a
        c = self.p & C
        if self.decimal and self.p & D:
            # NMOS decimal behaviour (6502.org appendix)
            al = (a & 0x0F) + (m & 0x0F) + c
            if al >= 0x0A:
                al = ((al + 0x06) & 0x0F) + 0x10
            s = (a & 0xF0) + (m & 0xF0) + al
            binary = (a + m + c) & 0xFF
            p = self.p & ~(N | Z | V | C)
            if binary == 0:
                p |= Z
            p |= s & N
            if ~(a ^ m) & (a ^ s) & 0x80:
                p |= V
            if s >= 0xA0:
                s += 0x60
            if s >= 0x100:
                p |= C
            self.p = p
            self.a = s & 0xFF
            return
        s = a + m + c
        r = s & 0xFF
        p = self.p & ~(N | Z | V | C)
        if s > 0xFF:
            p |= C
        if ~(a ^ m) & (a ^ r) & 0x80:
            p |= V
        p |= r & N
        if r == 0:
            p |= Z
        self.p = p
        self.a = r

    def _sbc(self, m):
        if self.decimal and self.p & D:
            a = self.a
            c = self.p & C
            self.p &= ~D
            self._adc(m ^ 0xFF)  # flags are the binary ones on NMOS
            self.p |= D
            self.a = a  # restore, then compute the decimal result
            al = (a & 0x0F) - (m & 0x0F) + c - 1
            if al < 0:
                al = ((al - 0x06) & 0x0F) - 0x10
            s = (a & 0xF0) - (m & 0xF0) + al
            if s < 0:
                s -= 0x60
            self.a = s & 0xFF
            return
        self._adc(m ^ 0xFF)

    def _cmp(self, reg, m):
        r = (reg - m) & 0xFF
        self.p = (self.p & ~(N | Z | C)) | (r & N) | (0 if r else Z) | (C if reg >= m else 0)

    def _rmw(self, ea, f):
        """Read-modify-write on memory: dummy write of the old value first,
        like the real CPU (MMC1 relies on this)."""
        old = self.read(ea)
        self.write(ea, old)
        new = f(old)
        self.bus.rmw_second_write = True
        self.write(ea, new)
        self.bus.rmw_second_write = False
        return new

    # -- step ------------------------------------------------------------
    def step(self):
        if self.nmi_pending:
            self.nmi_pending = False
            self._interrupt(0xFFFA, "nmi")
            return
        if self.irq_line and not self.p & I:
            self._interrupt(0xFFFE, "irq")
            return

        pc = self.pc
        self.op_pc = pc
        opcode = self.read(pc)
        ent = TABLE[opcode]
        if ent is None:
            raise IllegalOpcode(pc, opcode)
        mn, mode, cyc = ent
        self.pc = (pc + 1) & 0xFFFF
        self._crossed = False
        sp_before = self.sp
        ea = self._ea(mode)
        if self._crossed and mn in READ_OPS:
            cyc += 1

        rd = self.read
        if mn == "LDA":
            self.a = rd(ea); self._nz(self.a)
        elif mn == "STA":
            self.write(ea, self.a)
        elif mn == "LDX":
            self.x = rd(ea); self._nz(self.x)
        elif mn == "LDY":
            self.y = rd(ea); self._nz(self.y)
        elif mn == "STX":
            self.write(ea, self.x)
        elif mn == "STY":
            self.write(ea, self.y)
        elif mn in ("BPL", "BMI", "BVC", "BVS", "BCC", "BCS", "BNE", "BEQ"):
            p = self.p
            take = {"BPL": not p & N, "BMI": p & N, "BVC": not p & V,
                    "BVS": p & V, "BCC": not p & C, "BCS": p & C,
                    "BNE": not p & Z, "BEQ": p & Z}[mn]
            if take:
                cyc += 1
                if (self.pc ^ ea) & 0xFF00:
                    cyc += 1
                self.pc = ea
        elif mn == "JMP":
            self.pc = ea
        elif mn == "JSR":
            ret = (self.pc - 1) & 0xFFFF
            self.push(ret >> 8)
            self.push(ret)
            self.pc = ea
        elif mn == "RTS":
            lo = self.pull()
            hi = self.pull()
            self.pc = (((hi << 8) | lo) + 1) & 0xFFFF
        elif mn == "RTI":
            self.p = (self.pull() & ~B) | U
            lo = self.pull()
            hi = self.pull()
            self.pc = (hi << 8) | lo
        elif mn == "ADC":
            self._adc(rd(ea))
        elif mn == "SBC":
            self._sbc(rd(ea))
        elif mn == "AND":
            self.a &= rd(ea); self._nz(self.a)
        elif mn == "ORA":
            self.a |= rd(ea); self._nz(self.a)
        elif mn == "EOR":
            self.a ^= rd(ea); self._nz(self.a)
        elif mn == "CMP":
            self._cmp(self.a, rd(ea))
        elif mn == "CPX":
            self._cmp(self.x, rd(ea))
        elif mn == "CPY":
            self._cmp(self.y, rd(ea))
        elif mn == "BIT":
            m = rd(ea)
            self.p = (self.p & ~(N | V | Z)) | (m & (N | V)) | (0 if self.a & m else Z)
        elif mn in ("ASL", "LSR", "ROL", "ROR"):
            def shift(v, mn=mn):
                c_in = self.p & C
                if mn == "ASL":
                    c_out, r = v & 0x80, (v << 1) & 0xFF
                elif mn == "LSR":
                    c_out, r = v & 1, v >> 1
                elif mn == "ROL":
                    c_out, r = v & 0x80, ((v << 1) | c_in) & 0xFF
                else:
                    c_out, r = v & 1, (v >> 1) | (0x80 if c_in else 0)
                self.p = (self.p & ~C) | (C if c_out else 0)
                self._nz(r)
                return r
            if mode == ACC:
                self.a = shift(self.a)
            else:
                self._rmw(ea, shift)
        elif mn == "INC":
            def f(v):
                r = (v + 1) & 0xFF; self._nz(r); return r
            self._rmw(ea, f)
        elif mn == "DEC":
            def f(v):
                r = (v - 1) & 0xFF; self._nz(r); return r
            self._rmw(ea, f)
        elif mn == "INX":
            self.x = (self.x + 1) & 0xFF; self._nz(self.x)
        elif mn == "INY":
            self.y = (self.y + 1) & 0xFF; self._nz(self.y)
        elif mn == "DEX":
            self.x = (self.x - 1) & 0xFF; self._nz(self.x)
        elif mn == "DEY":
            self.y = (self.y - 1) & 0xFF; self._nz(self.y)
        elif mn == "TAX":
            self.x = self.a; self._nz(self.x)
        elif mn == "TAY":
            self.y = self.a; self._nz(self.y)
        elif mn == "TXA":
            self.a = self.x; self._nz(self.a)
        elif mn == "TYA":
            self.a = self.y; self._nz(self.a)
        elif mn == "TSX":
            self.x = self.sp; self._nz(self.x)
        elif mn == "TXS":
            self.sp = self.x
        elif mn == "PHA":
            self.push(self.a)
        elif mn == "PHP":
            self.push(self.p | B | U)
        elif mn == "PLA":
            self.a = self.pull(); self._nz(self.a)
        elif mn == "PLP":
            self.p = (self.pull() & ~B) | U
        elif mn == "CLC":
            self.p &= ~C
        elif mn == "SEC":
            self.p |= C
        elif mn == "CLI":
            self.p &= ~I
        elif mn == "SEI":
            self.p |= I
        elif mn == "CLV":
            self.p &= ~V
        elif mn == "CLD":
            self.p &= ~D
        elif mn == "SED":
            self.p |= D
        elif mn == "BRK":
            ret = (self.pc + 1) & 0xFFFF
            self.push(ret >> 8)
            self.push(ret)
            self.push(self.p | B | U)
            self.p |= I
            self.pc = self.read(0xFFFE) | (self.read(0xFFFF) << 8)
        elif mn == "NOP":
            if mode not in (IMP, IMM):
                rd(ea)  # unofficial NOPs do perform the read
        self.cycles += cyc
        if self.hook:
            self.hook(pc, opcode, mn, mode, ea, sp_before)
