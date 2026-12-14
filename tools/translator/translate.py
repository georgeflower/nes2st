"""6502 -> 68000 translation, driven by the analyzer's code map.

Each 6502 instruction becomes a few 68000 instructions under a label named
after its location ("b3_C012"), so branches and jumps map one to one and a
68000 address can be traced back to the 6502 instruction it came from.
Register use is described in runtime.py.

Flags are produced only where the analyzer found them needed. When a flag
is used only by the branch right after the instruction that sets it, the
branch tests the 68000 condition codes directly and the flag is not stored.
"""

import os
from collections import defaultdict

from tools.analyzer.analyze import (DEFS, USES, BRANCHES, FN, FZ, FC, FV, ALL,
                                    fmt_loc, label as loc_label, parse_loc)
from tools.tracer.cpu6502 import (IMP, ACC, IMM, ZP, ZPX, ZPY, ABS, ABSX, ABSY,
                                  IND, INDX, INDY, REL)

from .runtime import runtime_source, HOOKS, VAR_BANK, VAR_IFLAGS, KEY_RAM, KEY_WRAM

NZ = FN | FZ
REG = {"A": "d0", "X": "d1", "Y": "d2"}
# 6502 flag -> (68000 condition true when the flag is set, after a register test)
REG_TEST = {FZ: ("tst.b d4", "eq"), FN: ("tst.w d4", "mi"),
            FC: ("tst.b d5", "ne"), FV: ("tst.b d3", "ne")}
BRANCH = {"BEQ": (FZ, True), "BNE": (FZ, False), "BMI": (FN, True), "BPL": (FN, False),
          "BCS": (FC, True), "BCC": (FC, False), "BVS": (FV, True), "BVC": (FV, False)}
INVERT = {"eq": "ne", "ne": "eq", "mi": "pl", "pl": "mi", "cs": "cc", "cc": "cs",
          "vs": "vc", "vc": "vs"}
CCR_NZ = {FN: "mi", FZ: "eq"}


def io_write_label(addr):
    """The io_write entry for a write to addr: PPU registers have their own."""
    if 0x2000 <= addr < 0x4000:
        return f"io_w{0x2000 + (addr & 7):04X}"
    return "io_write"


def io_read_label(addr):
    if 0x2000 <= addr < 0x4000 and addr & 7 in (2, 7):
        return f"io_r{0x2000 + (addr & 7):04X}"
    if addr == 0x4016:
        return "io_r4016"
    return "io_read"


class TranslateError(Exception):
    pass


def h8(v):
    return f"${v & 0xFF:02X}"


def h16(v):
    return f"${v & 0xFFFF:04X}"


class Translator:
    def __init__(self, an, log=None, omit=()):
        """omit: 6502 locations to leave untranslated (for testing the
        interpreter)."""
        self.an = an
        self.omit = set(omit)
        # code in RAM that the traces saw change (self-modifying, or a jump
        # table the game rewrites): the interpreter runs whatever is there
        self.omit |= {parse_loc(x) for x in an.trace.get("ram_code_changed", [])}
        self.log = log or an.log
        if an.fixed_start is None:
            raise TranslateError("the fixed banks are not one run of PRG; layout not supported yet")
        # (fixed_start $10000: no fixed bank, both windows switched (32 KB
        # switching); the one at $C000 goes through bank2_ptr like MMC3's $A000)
        self.U = an.U
        self.a3_end = 0x8000 + an.U         # the window a3 points at
        self.fixed_start = an.fixed_start   # from here to $FFFF: fixed, at prg + fixed_off
        self.fixed = an.fixed.get(an.fixed_start)
        self.lines = []
        self.stored = 0
        self.warnings = []
        self._entry_warned = set()
        self.stubs = {}      # label -> 6502 address, for targets with no code
        self.a0_lea = None   # the lea a0 holds from the instruction before, if any
        self.n_local = 0
        self.order = sorted((l for l in an.instrs if l not in self.omit), key=self._sort_key)
        self.mem_regions = {parse_loc(k): set(v)
                            for k, v in an.trace.get("mem_regions", {}).items()}
        self._preds()
        # the game switches between stacks (tasks): every JSR and RTS goes
        # through the NES stack, as on the 6502, and nothing is kept on the
        # 68000 stack between them
        self.task = getattr(an, "task_switch", False)
        self._polls()
        self._dispatch_set()
        self.rts_trick = {parse_loc(s) for s in an.trace.get("rts_jumps", {})}
        self.own_switch = set()     # JSRs whose continuation goes through dispatch
        self._same_cache = {}
        # $2000 writes the traces saw the NMI come in at once after
        self.nmi_now = {parse_loc(s) for s in an.trace.get("nmi_now", {})}
        self.rti_trick = {parse_loc(s) for s in an.trace.get("rti_jumps", {})}
        self.ram_changed = {parse_loc(s) for s in an.trace.get("ram_code_changed", [])}
        self._mmc1_runs()
        self._mixed_drops()
        self.idioms = {} if (getattr(an, "no_idioms", False) or os.environ.get("NES2ST_NO_IDIOMS")) \
            else self._find_idioms()

    @staticmethod
    def _sort_key(loc):
        r = loc[0]
        if r.startswith("b"):
            return (0, int(r[1:]), loc[1])
        return (1 if r == "ram" else 2, 0, loc[1])

    # -- setup -----------------------------------------------------------------
    def _preds(self):
        an = self.an
        self.preds = defaultdict(set)
        for l, ins in an.instrs.items():
            for s in an.successors(ins):
                self.preds[s].add(l)

    def _polls(self):
        """Busy-wait loads replaced by hook calls: loc -> hook name."""
        an = self.an
        self.poll_hook = {}
        for l in an.vblank_waits:
            self.poll_hook[l] = "hook_vblank"
        for l in an.sprite0_polls:
            ins = an.instrs[l]
            nxt = an.instrs.get((l[0], l[1] + ins.length))
            if nxt is not None and nxt.mn == "AND":
                nxt = an.instrs.get((l[0], nxt.loc[1] + nxt.length))
            # the loop repeats while the branch is taken
            wait_set = nxt.mn in ("BVC", "BEQ")
            self.poll_hook[l] = "hook_s0_set" if wait_set else "hook_s0_clear"
        self.idle_before = set()   # loads of a RAM flag the NMI changes (loop starts)
        self.idle_branch = set()   # their branches back: yield when the loop goes round
        self.idle_self = set()     # JMP/branch to itself
        for l in an.idle_loops:
            ins = an.instrs[l]
            if ins.mn == "JMP" or ins.mn in BRANCHES:
                self.idle_self.add(l)
                continue
            self.idle_before.add(l)
            nxt = ins
            for _ in range(3):
                nxt = an.instrs.get((l[0], nxt.loc[1] + nxt.length))
                if nxt is None:
                    break
                if nxt.mn in BRANCHES:
                    self.idle_branch.add(nxt.loc)
                    break
        self.wait_branch = self._read_only_loops() | self._pad_loops()
        self.wait_jump = set()
        self._nmi_flag_loops()

    def _pad_loops(self):
        """Backward branches round a loop that reads the controller ($4016,
        $4017) directly: waiting for a button. On the NES frames go by
        while it goes round (often with the NMI off); here the buttons only
        change between frames, so it lets a frame pass each time round."""
        an = self.an
        out = set()
        for l, ins in an.instrs.items():
            if ins.mn not in BRANCHES or l in self.idle_branch:
                continue
            tgt = an.resolve(l, ins.target()) if l[0].startswith("b") else (l[0], ins.target())
            if tgt is None or tgt[0] != l[0] or not (l[1] - 96 <= tgt[1] < l[1]):
                continue
            prev = None
            loc = tgt
            while loc[1] < l[1]:
                i = an.instrs.get(loc)
                if i is None:
                    break
                prev = i
                loc = (loc[0], loc[1] + i.length)
            if prev is None or prev.mn in ("DEX", "DEY", "INX", "INY", "CPX", "CPY", "DEC", "INC"):
                continue        # counting: the loop that shifts the 8 buttons in
            loc = tgt
            while loc[1] < l[1]:
                i = an.instrs.get(loc)
                if i is None:
                    break
                if i.mode in (ABS, ABSX, ABSY) and i.operand in (0x4016, 0x4017) \
                        and not i.mn.startswith("ST"):
                    out.add(l)
                    break
                loc = (loc[0], loc[1] + i.length)
        return out

    READ_ONLY = {"LDA", "LDX", "LDY", "CMP", "CPX", "CPY", "BIT", "AND", "ORA", "EOR",
                 "ADC", "SBC", "TAX", "TAY", "TXA", "TYA", "CLC", "SEC", "NOP"}

    def _pure(self, ins, lo, hi, depth):
        """Could this instruction be part of a loop that only reads memory?"""
        an = self.an
        mn, m = ins.mn, ins.mode
        if mn in ("ASL", "LSR", "ROL", "ROR"):
            return m == ACC
        if mn in self.READ_ONLY:
            if m in (ZP, ABS, ZPX, ABSX, ABSY) and 0x2000 <= ins.operand < 0x6000:
                return False        # I/O: polls are handled elsewhere
            return True
        if mn in BRANCHES:
            return True             # where to: checked by the caller
        if mn == "JMP" and m == ABS and lo is not None and not lo <= ins.operand <= hi:
            return True             # a way out of the loop (a branch goes round it)
        if mn == "JSR" and depth == 0:
            # a small function that only reads, then returns
            l = (ins.loc[0], ins.operand) if not ins.loc[0].startswith("b") else \
                an.resolve(ins.loc, ins.operand)
            for _ in range(24):
                f = an.instrs.get(l)
                if f is None:
                    return False
                if f.mn == "RTS":
                    return True
                if not self._pure(f, None, None, 1):
                    return False
                l = (l[0], l[1] + f.length)
            return False
        return False

    def _nmi_flag_loops(self):
        """Loops (a branch or JMP back) the tracer saw the NMI come in on
        again and again: the main thread going round, doing a little work,
        until the NMI handler changes something. The translation lets the
        NMI in there when a VBL has passed (hook_wait), as the NES would."""
        an = self.an
        seen = an.trace.get("nmi_loops", {})
        if not seen:
            return
        need = max(3, an.trace.get("frames", 0) // 100)
        for s, n in seen.items():
            if n < need:
                continue
            l = parse_loc(s)
            ins = an.instrs.get(l)
            if ins is None or l in self.idle_branch or l in self.wait_branch \
                    or l in self.idle_self:
                continue
            if ins.mn in BRANCHES:
                self.wait_branch.add(l)
            elif ins.mn == "JMP":
                self.wait_jump.add(l)

    def _read_only_loops(self):
        """Backward branches round a short loop that only reads memory (and
        calls only functions that do the same): nothing in it can end the
        loop but an interrupt changing RAM, so it waits for the NMI."""
        an = self.an
        out = set()
        for l, ins in an.instrs.items():
            if ins.mn not in BRANCHES or l in self.idle_branch:
                continue
            tgt = an.resolve(l, ins.target()) if l[0].startswith("b") else (l[0], ins.target())
            if tgt is None or tgt[0] != l[0] or not (l[1] - 40 <= tgt[1] < l[1]):
                continue
            first = an.instrs.get(tgt)
            if first is None or not (
                    (first.mn in self.READ_ONLY and first.mode in (ZP, ABS, ZPX, ABSX, ABSY)
                     and (first.operand < 0x2000 or 0x6000 <= first.operand < 0x8000))
                    or first.mn == "JSR"):
                continue        # each time round must start by reading memory again
            loc, ok, reads, prev = tgt, True, False, None
            while loc != l:
                i = an.instrs.get(loc)
                if i is not None and i.mn in ("STA", "STX", "STY") and prev is not None \
                        and prev.mn == "LD" + i.mn[2] and prev.mode == IMM \
                        and i.mode in (ZP, ABS) and (i.operand < 0x2000
                                                     or 0x6000 <= i.operand < 0x8000):
                    prev = i        # the same constant every time round: harmless
                    loc = (loc[0], loc[1] + i.length)
                    continue
                if i is None or not self._pure(i, tgt[1], l[1], 0):
                    ok = False
                    break
                prev = i
                if i.mn in BRANCHES and i is not ins:
                    t2 = i.target()
                    if not (tgt[1] <= t2 <= l[1] + ins.length):
                        pass        # a way out of the loop: fine
                if i.mode in (ZP, ABS, ZPX, ABSX, ABSY) and i.mn != "JSR":
                    if i.operand < 0x2000 or 0x6000 <= i.operand < 0x8000:
                        reads = True
                if i.mn == "JSR":
                    reads = True
                loc = (loc[0], loc[1] + i.length)
            if ok and reads:
                out.add(l)
        return out

    def _dispatch_set(self):
        an = self.an
        d = {l for l in an.entries if l in an.instrs}
        d |= {l for l in an.functions if l in an.instrs}
        d |= self._own_conts()
        d |= self._trick_returns()
        # ROM code that code in RAM jumps or returns to (the interpreter runs
        # that RAM code, then goes on through this table)
        d |= {parse_loc(x) for x in an.trace.get("ram_exits", [])} & set(an.instrs)
        for ents in an.jump_tables.values():
            d |= {e for e in ents if e in an.instrs}
        for locs in an.site_banks.values():
            d |= {l for l in locs if l in an.instrs}
        # busy-wait loops, so the interpreter can get back to their hooks
        d |= {l for l in self.poll_hook if l in an.instrs}
        d |= {l for l in self.idle_before | self.idle_self if l in an.instrs}
        # where code the interpreter runs (RAM code that changes, say) goes
        # next, and every JMP target: the interpreter can come back to
        # translated code there
        for l, ins in an.instrs.items():
            if ins.mn == "JMP" and ins.mode != IND or l in self.omit:
                for t in self._targets(ins) if ins.mn in ("JMP", "JSR") \
                        and ins.mode != IND else ():
                    if t in an.instrs:
                        d.add(t)
                if l in self.omit:
                    nxt = self.fall_loc(ins)
                    if nxt in an.instrs:
                        d.add(nxt)
        if self.task:   # where an RTS can go: after every JSR, and what RTSs were seen to
            for l, ins in an.instrs.items():
                if ins.mn == "JSR":
                    nxt = self.fall_loc(ins)
                    if nxt in an.instrs:
                        d.add(nxt)
            for ts in an.trace.get("rts_jumps", {}).values():
                d |= {parse_loc(t) for t in ts if parse_loc(t) in an.instrs}
        self.jump_targets = set(d)
        self.dispatch = d - self.omit

    def _mmc1_runs(self):
        """MMC1 register loads: STA $x / LSR A, four times, then STA $x, with
        nothing jumping into the middle. Translated as one call that does
        the five serial writes (io_mmc1_5); the four LSRs stay as they are."""
        self.mmc1_first, self.mmc1_skip = {}, set()
        an = self.an
        if an.cart.mapper != 1:
            return
        for l in self.order:
            ins = an.instrs[l]
            if ins.mn != "STA" or ins.mode != ABS or ins.operand < 0x8000:
                continue
            reg = (ins.operand >> 13) & 3
            seq, cur, ok = [l], ins, True
            for k in range(8):
                nxt = self.fall_loc(cur)
                n = an.instrs.get(nxt)
                if n is None or nxt in self.omit or not self.single_pred(nxt, cur.loc):
                    ok = False
                    break
                if k % 2 == 0:
                    good = n.mn == "LSR" and n.mode == ACC
                else:
                    good = (n.mn == "STA" and n.mode == ABS and n.operand >= 0x8000
                            and (n.operand >> 13) & 3 == reg)
                if not good:
                    ok = False
                    break
                seq.append(nxt)
                cur = n
            if ok:
                self.mmc1_first[l] = ins.operand
                self.mmc1_skip.update(seq[2::2])

    # -- helpers -------------------------------------------------------------
    def o(self, line):
        self.lines.append("    " + line)

    def lbl(self, loc):
        """Label for a code location, making a stub if there is no code."""
        if loc is None:
            raise TranslateError("a jump or fall-through into a switched window whose bank "
                                 "is not known here (code running over a bank's end?)")
        name = loc_label(loc)
        if loc not in self.an.instrs or loc in self.omit:
            self.stubs[name] = loc[1]
        return name

    def warn(self, loc, msg):
        self.warnings.append(f"{fmt_loc(loc)}: {msg}")

    def fall_loc(self, ins):
        l = ins.loc
        nxt = (l[1] + ins.length) & 0xFFFF
        if l[0].startswith("b"):
            return self.an.resolve(l, nxt)
        return (l[0], nxt)

    def single_pred(self, loc, prev):
        return (loc not in self.jump_targets and self.preds.get(loc) == {prev})

    def prg_off(self, addr):
        return self.an.fixed_off + (addr - self.fixed_start)

    # -- operand access ---------------------------------------------------------
    # Every helper keeps d0-d6 and may use d7, a0, a1.

    def _abs_direct(self, addr, write):
        """68000 operand for a fixed 6502 address, or None (I/O, mapper)."""
        if addr < 0x2000:
            return f"{h16(addr & 0x7FF)}(a5)"
        if 0x6000 <= addr < 0x8000:
            return f"{h16(addr - 0x6000)}(a4)"
        if write or addr < 0x8000:
            return None
        if addr < self.a3_end:
            return f"{h16(addr - 0x8000)}(a3)"
        if addr < self.fixed_start:
            return None         # another switched window (MMC3 $A000)
        return f"prg+${self.prg_off(addr):X}"

    def _indexed_base(self, base, write):
        """lea/indexed form for base+X/Y when every possible address is in
        one plain memory region: (setup, operand with '%' for the index)."""
        top = base + 0xFF
        if base < 0x2000 and (base & 0x7FF) + 0xFF < 0x800:
            b = base & 0x7FF
            if b < 0x80:
                return [], f"{h8(b)}(a5,%.w)"
            return [f"lea {h16(b)}(a5),a0"], "0(a0,%.w)"
        if 0x6000 <= base and top < 0x8000:
            return [f"lea {h16(base - 0x6000)}(a4),a0"], "0(a0,%.w)"
        if write:
            return None
        if 0x8000 <= base and top < self.a3_end:
            return [f"lea {h16(base - 0x8000)}(a3),a0"], "0(a0,%.w)"
        if self.fixed_start <= base and top <= 0xFFFF:
            return [f"lea prg+${self.prg_off(base):X},a0"], "0(a0,%.w)"
        if self.a3_end <= base and top < min(self.fixed_start, self.a3_end + self.U):
            off = base - self.a3_end
            return (["movea.l bank2_ptr,a0"] + ([f"lea {h16(off)}(a0),a0"] if off else [])), \
                "0(a0,%.w)"
        return None

    def _setup(self, lines):
        """Emit the lea for an indexed access, unless a0 already holds it
        (the instruction before did the same, and nothing jumps in between)."""
        if len(lines) == 1 and lines[0] == self.a0_lea:
            return
        for s in lines:
            self.o(s)

    def _track_a0(self, lines):
        for line in lines:
            t = line.strip()
            if t.startswith(";"):
                continue
            if t.startswith("lea ") and t.endswith(",a0") and ",d" not in t and "(a0)" not in t:
                self.a0_lea = t
            elif t.endswith(",a0") or "jsr" in t or "jmp" in t or "bsr" in t:
                self.a0_lea = None

    def _ptr_to_d7(self, ins):
        """d7.w = effective address of an (zp),Y or (zp,X) operand."""
        zp = ins.operand
        if ins.mode == INDY:
            self.o(f"move.b {h8(zp + 1)}(a5),d7")
            self.o("lsl.w #8,d7")
            self.o(f"move.b {h8(zp)}(a5),d7")
            self.o("add.w d2,d7")
        else:
            self.o("move.w d1,d7")
            if zp:
                self.o(f"addi.b #{h8(zp)},d7")
            self.o("jsr zp_ptr")

    def _ptr_region(self, ins):
        """Region a pointer access always reached in the traces, if one."""
        regs = self.mem_regions.get(ins.loc)
        if regs and len(regs) == 1:
            return next(iter(regs))
        return None

    def src(self, ins):
        """Emit setup and return the 68000 source operand for the byte the
        instruction reads ('d7' when it had to be fetched)."""
        m, v = ins.mode, ins.operand
        if ins.loc in self.poll_hook:
            self.o(f"jsr {self.poll_hook[ins.loc]}")
            return "d7"
        if m == IMM:
            return f"#{h8(v)}"
        if m == ZP:
            return f"{h8(v)}(a5)"
        if m in (ZPX, ZPY):
            r = "d1" if m == ZPX else "d2"
            if v == 0:
                return f"0(a5,{r}.w)"
            self.o(f"move.w {r},d7")
            self.o(f"addi.b #{h8(v)},d7")
            return "0(a5,d7.w)"
        if m == ABS:
            d = self._abs_direct(v, False)
            if d:
                return d
            if self.a3_end <= v < self.fixed_start:
                # the second switched window ($A000 MMC3, $C000 32 KB): through its pointer
                self.o("movea.l bank2_ptr,a0")
                self.a0_lea = None
                return f"{h16((v - self.a3_end) & (self.U - 1))}(a0)"
            if v >= 0x8000:
                self.o(f"move.w #{h16(v)},d7")
                self.o("jsr mem_read")
                return "d7"
            self.o(f"movea.w #{h16(v)},a0")
            self.o(f"jsr {io_read_label(v)}")
            return "d7"
        if m in (ABSX, ABSY):
            r = "d1" if m == ABSX else "d2"
            ib = self._indexed_base(v, False)
            if ib:
                self._setup(ib[0])
                return ib[1].replace("%", r)
            self.o(f"move.w {r},d7")
            self.o(f"addi.w #{h16(v)},d7")
            self.o("jsr mem_read")
            return "d7"
        if m in (INDX, INDY):
            self._ptr_to_d7(ins)
            reg = self._ptr_region(ins)
            if reg == "ram":
                self.o("andi.w #$07FF,d7")
                return "0(a5,d7.w)"
            if reg == "wram":
                self.o("subi.w #$6000,d7")
                return "0(a4,d7.w)"
            if reg == "rom":           # cartridge ROM: no call for the usual case
                self.n_local += 1
                n = self.n_local
                if ins.mode != INDY:    # (add.w d2,d7 already set N)
                    self.o("tst.w d7")
                self.o(f"bpl.s .p{n}s")
                if self.fixed_start < 0x10000:
                    self.o(f"cmpi.w #{h16(self.fixed_start)},d7")
                    self.o(f"bcc.s .p{n}f")
                if self.a3_end < self.fixed_start:
                    self.o(f"cmpi.w #{h16(self.a3_end)},d7")
                    self.o(f"bcc.s .p{n}w")
                self.o(f"andi.w #{h16(self.U - 1)},d7")
                self.o(f"move.b 0(a3,d7.w),d7")
                self.o(f"bra.s .p{n}d")
                if self.a3_end < self.fixed_start:      # the second switched window
                    self.lines.append(f".p{n}w:")
                    self.o(f"andi.w #{h16(self.U - 1)},d7")
                    self.o("movea.l bank2_ptr,a0")
                    self.o(f"move.b 0(a0,d7.w),d7")
                    self.o(f"bra.s .p{n}d")
                if self.fixed_start < 0x10000:
                    self.lines.append(f".p{n}f:")
                    self.o(f"subi.w #{h16(self.fixed_start)},d7")
                    self.o(f"lea prg+${self.prg_off(self.fixed_start):X},a0")
                    self.o(f"move.b 0(a0,d7.w),d7")
                    self.o(f"bra.s .p{n}d")
                self.lines.append(f".p{n}s:")
                self.o("jsr mem_read")
                self.lines.append(f".p{n}d:")
                return "d7"
            self.o("jsr mem_read")
            return "d7"
        raise TranslateError(f"{fmt_loc(ins.loc)}: no source operand for {ins.text()}")

    def dst(self, ins):
        """Emit setup; return an operand to write the byte to, or None when
        the value must go through a call (address left in a0 or d7)."""
        m, v = ins.mode, ins.operand
        if m == ZP:
            return f"{h8(v)}(a5)"
        if m in (ZPX, ZPY):
            r = "d1" if m == ZPX else "d2"
            if v == 0:
                return f"0(a5,{r}.w)"
            self.o(f"move.w {r},d7")
            self.o(f"addi.b #{h8(v)},d7")
            self.o("lea 0(a5,d7.w),a0")
            return "(a0)"
        if m == ABS:
            d = self._abs_direct(v, True)
            if d:
                return d
            self.o(f"movea.w #{h16(v)},a0")
            return None  # io_write
        if m in (ABSX, ABSY):
            r = "d1" if m == ABSX else "d2"
            ib = self._indexed_base(v, True)
            if ib:
                self._setup(ib[0])
                return ib[1].replace("%", r)
            self.o(f"move.w {r},d7")
            self.o(f"addi.w #{h16(v)},d7")
            self.o("movea.w d7,a0")
            return "mem"
        if m in (INDX, INDY):
            self._ptr_to_d7(ins)
            reg = self._ptr_region(ins)
            if reg == "ram":
                self.o("andi.w #$07FF,d7")
                self.o("lea 0(a5,d7.w),a0")
                return "(a0)"
            if reg == "wram":
                self.o("subi.w #$6000,d7")
                self.o("lea 0(a4,d7.w),a0")
                return "(a0)"
            self.o("movea.w d7,a0")
            return "mem"
        raise TranslateError(f"{fmt_loc(ins.loc)}: no destination for {ins.text()}")

    def store(self, ins, reg):
        if ins.mode == ABS and ins.operand == 0x4011:
            return              # the DMC's DAC: samples are not played on the ST
        d = self.dst(ins)
        if d is None:
            self.o(f"move.b {reg},d7")
            self.o(f"jsr {io_write_label(ins.operand) if ins.mode == ABS else 'io_write'}")
        elif d == "mem":
            self.o(f"move.b {reg},d7")
            self.o("jsr mem_write")
        else:
            self.o(f"move.b {reg},{d}")

    def nz(self, val, F, free, ccr_ok):
        """Store N/Z of the byte in `val` as needed. Returns the CCR state."""
        need = F & NZ
        if ccr_ok:
            need &= ~free
        self.stored |= need
        if need & FN:
            self.o(f"move.b {val},d4")
            self.o("ext.w d4")
        elif need & FZ:
            self.o(f"move.b {val},d4")
        if ccr_ok or need:
            return dict(CCR_NZ)
        return {}

    # -- instructions ------------------------------------------------------------
    def emit(self, ins, F, free):
        """Translate one instruction. Returns the CCR state after it: a dict
        of 6502 flag -> 68000 condition that is true when the flag is set."""
        mn, m = ins.mn, ins.mode
        if mn in ("LDA", "LDX", "LDY"):
            r = REG[mn[2]]
            s = self.src(ins)
            if m == IMM and ins.operand < 0x80:
                self.o(f"moveq #{h8(ins.operand)},{r}")
            else:
                self.o(f"move.b {s},{r}")
            return self.nz(r, F, free, True)
        if mn in ("STA", "STX", "STY"):
            self.store(ins, REG[mn[2]])
            if ins.loc in self.nmi_now:
                self.o("jsr hook_nmi_now")
            return {}
        if mn in ("TAX", "TAY", "TXA", "TYA"):
            s, d = REG[mn[1]], REG[mn[2]]
            self.o(f"move.b {s},{d}")
            return self.nz(d, F, free, True)
        if mn == "TSX":
            self.o("move.b d6,d1")
            return self.nz("d1", F, free, True)
        if mn == "TXS":
            self.o("move.b d1,d6")
            self.o("jsr hook_txs")
            return {}
        if mn in ("INX", "INY", "DEX", "DEY"):
            r = REG[mn[2]]
            self.o(f"{'addq' if mn[0] == 'I' else 'subq'}.b #1,{r}")
            return self.nz(r, F, free, True)
        if mn in ("AND", "ORA", "EOR"):
            s = self.src(ins)
            op = {"AND": "and", "ORA": "or", "EOR": "eor"}[mn]
            if s.startswith("#"):
                self.o(f"{op}i.b {s},d0")
            elif mn == "EOR" and s != "d7":
                self.o(f"move.b {s},d7")
                self.o("eor.b d7,d0")
            else:
                self.o(f"{op}.b {s},d0")
            return self.nz("d0", F, free, True)
        if mn in ("CMP", "CPX", "CPY"):
            r = REG[{"CMP": "A", "CPX": "X", "CPY": "Y"}[mn]]
            s = self.src(ins)
            store = F & ~free
            if (store & FN) and (F & FC):
                store |= FC  # ext.w below loses the carry
            self.stored |= store
            if store & NZ:
                self.o(f"move.b {r},d4")
                self.o(f"sub.b {s},d4")
                if store & FC:
                    self.o("scc d5")
                if store & FN:
                    self.o("ext.w d4")
                    return dict(CCR_NZ)
                return {FN: "mi", FZ: "eq", FC: "cc"}
            if F:
                self.o(f"cmp.b {s},{r}")
                if store & FC:
                    self.o("scc d5")
                return {FN: "mi", FZ: "eq", FC: "cc"}
            return {}
        if mn in ("ADC", "SBC"):
            s = self.src(ins)
            if s.startswith("#"):
                v = ins.operand
                self.o(f"moveq #{h8(v)},d7" if v < 0x80 else f"move.b {s},d7")
            elif s != "d7":
                self.o(f"move.b {s},d7")
            if mn == "ADC":
                self.o("add.b d5,d5")
                self.o("addx.b d7,d0")
                ccr = {FC: "cs", FV: "vs"}
            else:
                self.o("subq.b #1,d5")
                self.o("subx.b d7,d0")
                ccr = {FC: "cc", FV: "vs"}
            if F & NZ:
                self.stored |= F
                if F & FC:
                    self.o("scc d5" if mn == "SBC" else "scs d5")
                if F & FV:
                    self.o("svs d3")
                return self.nz("d0", F, 0, False)
            self.stored |= F & ~free
            if F & FC & ~free:
                self.o("scc d5" if mn == "SBC" else "scs d5")
            if F & FV & ~free:
                self.o("svs d3")
            return ccr
        if mn in ("ASL", "LSR", "ROL", "ROR"):
            op = {"ASL": "lsl", "LSR": "lsr", "ROL": "roxl", "ROR": "roxr"}[mn]
            if m == ACC:
                if mn in ("ROL", "ROR"):
                    self.o("add.b d5,d5")
                self.o(f"{op}.b #1,d0")
                store_nz = F & NZ & ~free
                store_c = F & FC & ~free
                if store_nz and F & FC:
                    store_c = FC
                self.stored |= store_c
                if store_c:
                    self.o("scs d5")
                if store_nz:
                    return self.nz("d0", F, free, True)
                return {FN: "mi", FZ: "eq", FC: "cs"}
            return self._rmw(ins, F, free, op)
        if mn in ("INC", "DEC"):
            return self._rmw(ins, F, free, "addq" if mn == "INC" else "subq")
        if mn == "BIT":
            s = self.src(ins)
            if s != "d7":
                self.o(f"move.b {s},d7")
            self.stored |= F
            if F & FV:
                self.o("btst #6,d7")
                self.o("sne d3")
            if F & NZ:
                self.o("move.b d7,d4")
                if F & FN:
                    self.o("ext.w d4")
                if F & FZ:
                    self.o("and.b d0,d4")
                    return {FZ: "eq"}
                return {FN: "mi"}
            return {}
        if mn == "PHA":
            self.o("move.b d0,0(a2,d6.w)")
            self.o("subq.b #1,d6")
            return {}
        if mn == "PLA":
            self.o("addq.b #1,d6")
            self.o("move.b 0(a2,d6.w),d0")
            return self.nz("d0", F, free, True)
        if mn == "PHP":             # php_get, inline
            self.n_local += 1
            n = self.n_local
            self.o("moveq #$30,d7")
            self.o("tst.b d5")
            self.o(f"beq.s .h{n}c")
            self.o("ori.b #$01,d7")
            self.lines.append(f".h{n}c:")
            self.o("tst.b d4")
            self.o(f"bne.s .h{n}z")
            self.o("ori.b #$02,d7")
            self.lines.append(f".h{n}z:")
            self.o("tst.w d4")
            self.o(f"bpl.s .h{n}n")
            self.o("ori.b #$80,d7")
            self.lines.append(f".h{n}n:")
            self.o("tst.b d3")
            self.o(f"beq.s .h{n}v")
            self.o("ori.b #$40,d7")
            self.lines.append(f".h{n}v:")
            self.o(f"or.b {VAR_IFLAGS}(a6),d7")
            self.o("move.b d7,0(a2,d6.w)")
            self.o("subq.b #1,d6")
            return {}
        if mn == "PLP":             # plp_set, inline, only the flags still needed
            self.n_local += 1
            n = self.n_local
            self.o("addq.b #1,d6")
            self.o("move.b 0(a2,d6.w),d7")
            if F & FC:
                self.o("btst #0,d7")
                self.o("sne d5")
            if F & FV:
                self.o("btst #6,d7")
                self.o("sne d3")
            if F & (FN | FZ):
                self.o("moveq #1,d4")
                self.o("btst #1,d7")
                self.o(f"beq.s .h{n}z")
                self.o("moveq #0,d4")
                self.lines.append(f".h{n}z:")
                self.o("btst #7,d7")
                self.o(f"beq.s .h{n}n")
                self.o("ori.w #$8000,d4")
                self.lines.append(f".h{n}n:")
            self.o("andi.b #$0C,d7")
            self.o(f"move.b d7,{VAR_IFLAGS}(a6)")
            return {}
        if mn in ("CLC", "SEC"):
            if F & FC:
                self.o("sf d5" if mn == "CLC" else "st d5")
            return {}
        if mn == "CLV":
            if F & FV:
                self.o("sf d3")
            return {}
        if mn in ("SEI", "CLI", "SED", "CLD"):
            bit = 2 if mn[2] == "I" else 3
            self.o(f"{'bset' if mn[0] == 'S' else 'bclr'} #{bit},{VAR_IFLAGS}(a6)")
            return {}
        if mn == "NOP":
            return {}
        self.warn(ins.loc, f"{ins.text()} is not translated (unofficial opcode)")
        self.o(f"move.w #{h16(ins.loc[1])},d7")
        self.o("jsr hook_untranslated")
        return {}

    def _rmw(self, ins, F, free, op):
        """INC/DEC/ASL/LSR/ROL/ROR on memory."""
        m, v = ins.mode, ins.operand
        shift = op not in ("addq", "subq")
        rot = op in ("roxl", "roxr")
        self.stored |= F & FC

        def apply(target):
            if rot:
                self.o("add.b d5,d5")
            self.o(f"{op}.b #1,{target}")

        direct = None
        if m == ABS:
            direct = self._abs_direct(v, True)
            if direct is None:
                # I/O or mapper register: read, write back unchanged (the
                # 6502 does), then write the new value
                rd = self._abs_direct(v, False)
                if rd:
                    self.o(f"move.b {rd},d7")
                    self.o(f"movea.w #{h16(v)},a0")
                else:
                    self.o(f"movea.w #{h16(v)},a0")
                    self.o("jsr io_read")
                self.o("jsr io_write")
                apply("d7")
                if shift and F & FC:
                    self.o("scs d5")
                self.nz("d7", F, 0, False)
                self.o("jsr io_write_rmw2")
                return {}
        elif m in (ZP, ZPX):
            direct = self.dst(ins)
        elif m == ABSX:
            ib = self._indexed_base(v, True)
            if ib:
                self._setup(ib[0])
                direct = ib[1].replace("%", "d1")
            else:
                self.o("move.w d1,d7")
                self.o(f"addi.w #{h16(v)},d7")
                self.o("movea.w d7,a1")
                self.o("jsr mem_read")
                apply("d7")
                if shift and F & FC:
                    self.o("scs d5")
                self.nz("d7", F, 0, False)
                self.o("movea.l a1,a0")
                self.o("jsr mem_write")
                return {}
        if direct is None:
            raise TranslateError(f"{fmt_loc(ins.loc)}: no operand for {ins.text()}")
        if not shift:
            apply(direct)
            return self.nz(direct, F, free, True)
        self.o(f"move.b {direct},d7")
        apply("d7")
        if F & FC:
            self.o("scs d5")
        self.nz("d7", F, 0, False)
        self.o(f"move.b d7,{direct}")
        return dict(CCR_NZ)

    # -- control flow --------------------------------------------------------------
    def emit_branch(self, ins, ccr):
        flag, when_set = BRANCH[ins.mn]
        tgt = self.an.resolve(ins.loc, ins.target()) if ins.loc[0].startswith("b") \
            else (ins.loc[0], ins.target())
        if ins.loc in self.idle_self:
            self.o("jsr hook_idle")
            ccr = {}
        if flag in ccr:
            cond = ccr[flag]
        else:
            test, cond = REG_TEST[flag]
            self.o(test)
        if not when_set:
            cond = INVERT[cond]
        if tgt is None:
            # into another switched window (code crossing from $9FFF into
            # $A000, as a rule): the bank there is known at run time only
            self.warn(ins.loc, f"{ins.text()}: target bank unknown; chosen at run time")
            self.o(f"b{INVERT[cond]}.s .nbr")
            self.o(f"move.w #{h16(ins.target())},d7")
            self.o("jmp dispatch")
            self.lines.append(".nbr:")
            return
        label = self.lbl(tgt)
        if ins.loc in self.idle_branch or ins.loc in self.wait_branch:
            # a wait for the NMI: when it goes round, let a frame pass first
            self.o(f"b{INVERT[cond]}.s .nidl")
            self.o("jsr hook_idle" if ins.loc in self.idle_branch else "jsr hook_wait")
            self.o(f"bra.w {label}")
            self.lines.append(".nidl:")
            return
        if label in self.stubs:
            # the stubs sit after all the code, maybe out of branch range
            self.o(f"b{INVERT[cond]}.s .near")
            self.o(f"jmp {label}")
            self.lines.append(".near:")
        else:
            self.o(f"b{cond}.w {label}")

    def _targets(self, ins):
        return sorted(self.an._call_targets(ins))

    def emit_jump(self, ins):
        """JMP. Returns False (no fall-through)."""
        an = self.an
        ret = None if self.task else self.jump_call(ins)
        if ret is not None:
            # a return address was pushed first: a call, then on from there
            self.emit_jump_as(ins, "jsr")
            tgt = self._cont(ins.loc, ret)
            if tgt in an.instrs:
                self.o(f"jmp {self.lbl(tgt)}")
            else:
                self.o(f"move.w #{h16((ret + 1) & 0xFFFF)},d7")
                self.o("jmp dispatch")
            return
        self.emit_jump_as(ins, "jmp")

    def emit_jump_as(self, ins, how):
        if ins.mode == IND:
            p = ins.operand
            p2 = (p & 0xFF00) | ((p + 1) & 0xFF)  # the 6502 page-wrap bug
            hi, lo = self._abs_direct(p2, False), self._abs_direct(p, False)
            if not (hi and lo):
                raise TranslateError(f"{fmt_loc(ins.loc)}: JMP ({h16(p)}) through I/O")
            self.o(f"move.b {hi},d7")
            self.o("lsl.w #8,d7")
            self.o(f"move.b {lo},d7")
            self.o(f"{how} dispatch")
            return
        if ins.loc in self.idle_self:
            self.o("jsr hook_idle")
            self.o(f"bra.w {loc_label(ins.loc)}")
            return
        if ins.loc in self.wait_jump:
            self.o("jsr hook_wait")
        ts = self._targets(ins)
        if len(ts) == 1:
            self.o(f"{how} {self.lbl(ts[0])}")
        else:
            if not ts:
                self.warn(ins.loc, f"{ins.text()}: target bank unknown; chosen at run time")
            self.o(f"move.w #{h16(ins.operand)},d7")
            self.o(f"{how} dispatch")

    def emit_jsr(self, ins):
        ts = self._targets(ins)
        if self.task:
            ret = (ins.loc[1] + 2) & 0xFFFF
            self.o(f"move.b #{h8(ret >> 8)},0(a2,d6.w)")
            self.o("subq.b #1,d6")
            self.o(f"move.b #{h8(ret)},0(a2,d6.w)")
            self.o("subq.b #1,d6")
            if len(ts) == 1:
                self.o(f"jmp {self.lbl(ts[0])}")
            else:
                self.o(f"move.w #{h16(ins.operand)},d7")
                self.o("jmp dispatch")
            return
        dropped = ins.loc in self.an.dropped
        cont = None
        if ins.loc in self.mixed_drop:
            # sometimes dropped, sometimes returned from: a real call, with the
            # return address on the NES stack too (for the PLAs that drop it)
            ret = (ins.loc[1] + 2) & 0xFFFF
            self.o(f"move.b #{h8(ret >> 8)},0(a2,d6.w)")
            self.o("subq.b #1,d6")
            self.o(f"move.b #{h8(ret)},0(a2,d6.w)")
            self.o("subq.b #1,d6")
            how = "jsr"
        elif dropped:
            # the callee reads (and drops) its return address: push it for real
            ret = (ins.loc[1] + 2) & 0xFFFF
            self.o(f"move.b #{h8(ret >> 8)},0(a2,d6.w)")
            self.o("subq.b #1,d6")
            self.o(f"move.b #{h8(ret)},0(a2,d6.w)")
            self.o("subq.b #1,d6")
            how = "jmp"
            cont = self.inline_return(ins)
            if cont is not None:
                # ...and pushes it back past data after the JSR: a call that
                # comes back there
                how = "jsr"
        else:
            self.o("subq.b #2,d6")
            how = "jsr"
        if len(ts) == 1:
            if ts[0][0] == "ram" and any(l[0] == "ram" for l in self.ram_changed):
                self.warn(ins.loc, "calls RAM code that changes while the game runs")
            self.o(f"{how} {self.lbl(ts[0])}")
        else:
            if not ts:
                self.warn(ins.loc, f"{ins.text()}: target bank unknown; chosen at run time")
            self.o(f"move.w #{h16(ins.operand)},d7")
            self.o(f"{how} dispatch")
        if cont is not None:
            self.o(f"jmp {self.lbl(cont)}")
        elif how == "jsr" and self._switches_own_window(ins, ts) and \
                not self._same_in_every_bank((ins.loc[0], (ins.loc[1] + 3) & 0xFFFF)):
            # the call can map another bank where this code is: go on in
            # whatever bank is there now
            self.o(f"move.w #{h16((ins.loc[1] + 3) & 0xFFFF)},d7")
            self.o("jmp dispatch")
            self.own_switch.add(ins.loc)

    # mappers where one register write switches the window the code doing
    # it runs in (UxROM, AxROM, GxROM, Camerica)
    OWN_SWITCH = (2, 7, 66, 71)

    def _switches_own_window(self, ins, ts):
        """A JSR from a switched window to a routine that switches banks."""
        an = self.an
        if an.cart.mapper not in self.OWN_SWITCH:
            return False
        if not (ins.loc[0].startswith("b") and an.is_switched(ins.loc[1])):
            return False
        return any(t in an.switch_routines for t in ts)

    def _own_write(self, ins):
        """A mapper write from a switched window on such a mapper."""
        an = self.an
        return (an.cart.mapper in self.OWN_SWITCH and ins.loc[0].startswith("b")
                and an.is_switched(ins.loc[1]) and ins.mn.startswith("ST")
                and ins.mode in (ABS, ABSX, ABSY) and ins.operand >= 0x8000)

    # -- idioms: loops done by a hand-written routine --------------------------
    def _find_idioms(self):
        """Loops whose whole work one runtime routine does faster. Each is
        matched exactly (instructions, registers, where it goes after);
        loc of the loop's first instruction -> (kind, details)."""
        an = self.an
        out = {}
        for l, ins in an.instrs.items():
            if ins.mn not in ("STA", "STX", "STY") or ins.mode != ABS or ins.operand != 0x2007:
                continue
            # VRAM fill: STA $2007 / DEY (or DEX) / BNE back to the STA
            n1 = an.instrs.get((l[0], l[1] + 3))
            n2 = an.instrs.get((l[0], l[1] + 4))
            if n1 is None or n2 is None or n1.mn not in ("DEX", "DEY") or n2.mn != "BNE":
                continue
            if self._branch_target(n2) != l:
                continue
            src = ins.mn[2]
            cnt = n1.mn[2]
            if src == cnt:
                continue            # (the value changes as it counts)
            if not self.single_pred((l[0], l[1] + 3), l) or not self.single_pred(n2.loc, n1.loc):
                continue
            out[l] = ("fill", REG[src], REG[cnt], n2.loc, (l[0], l[1] + 6))
        if out:
            self.log.info(f"Idioms: {len(out)} VRAM fill loop(s) done by ppu_fill")
        return out

    def _branch_target(self, ins):
        an = self.an
        l = ins.loc
        return an.resolve(l, ins.target()) if l[0].startswith("b") else (l[0], ins.target())

    def emit_idiom(self, l):
        kind = self.idioms[l][0]
        if kind == "fill":
            _, src, cnt, br, exit_ = self.idioms[l]
            self.o(f"; idiom: VRAM fill")
            self.o(f"move.b {src},d7")
            self.o("move.l d5,-(sp)")          # (d5 holds the carry)
            self.o("moveq #0,d5")
            self.o(f"move.b {cnt},d5")
            self.o(f"bne.s .if{l[1]:04X}")
            self.o("move.w #256,d5")
            self.lines.append(f".if{l[1]:04X}:")
            self.o("movea.w #$2007,a0")
            self.o("jsr ppu_fill")
            self.o("move.l (sp)+,d5")
            self.o(f"moveq #0,{cnt}")
            if self.an.live_out.get(br, ALL) & NZ:
                self.o("moveq #0,d4")      # Z set, N clear, as after the last DEY
            self.o(f"jmp {self.lbl(exit_)}")

    def _same_in_every_bank(self, loc):
        """Is the code from loc on to its RTS, RTI or JMP () the same in
        every bank the window can hold? Then going on in the old bank's
        translation does the same as the new bank's."""
        an = self.an
        key = loc[1]
        if key in self._same_cache:
            return self._same_cache[key]
        ok, n, l = False, 0, loc
        for _ in range(16):
            ins = an.decode(l, keep=False)
            if ins is None:
                break
            n += ins.length
            if ins.mn in ("RTS", "RTI") or (ins.mn == "JMP" and ins.mode == IND):
                ok = True
                break
            if ins.mn in BRANCHES or ins.mn in ("JMP", "JSR", "BRK") or \
                    (ins.mn.startswith("ST") and ins.mode in (ABS, ABSX, ABSY)
                     and ins.operand >= 0x8000):
                break
            l = (l[0], l[1] + ins.length)
        if ok:
            here = an._bytes_at(loc, n)
            win = an.win_of(key)
            for b in range(an.banks):
                if b in an.fixed.values():
                    continue
                if an.pair32 and (b & 1) != (1 if win >= 0xC000 else 0):
                    continue
                if an._bytes_at((f"b{b}", key), n) != here:
                    ok = False
                    break
        self._same_cache[key] = ok
        return ok

    def _trick_returns(self):
        """An RTS that is sometimes a jump pops its address from the NES stack
        and goes through the dispatcher, also when it is an ordinary return:
        where the calls to its routine go on must be in the table, or the
        interpreter runs them."""
        an = self.an
        sites = {parse_loc(x) for x in an.trace.get("rts_jumps", {})}
        if not sites:
            return set()
        entries = {e for e, body in an.functions.items() if body & sites}
        out = set()
        for l, ins in an.instrs.items():
            if ins.mn != "JSR" or ins.mode != ABS:
                continue
            t = an.resolve(l, ins.operand) if l[0].startswith("b") else (l[0], ins.operand)
            if t in entries:
                c = (l[0], (l[1] + 3) & 0xFFFF)
                if c in an.instrs:
                    out.add(c)
        return out

    def _own_conts(self):
        """Where code goes on after those: dispatched, so in the table, in
        every bank that has code there."""
        an = self.an
        addrs = set()
        for l, ins in an.instrs.items():
            if self._own_write(ins):
                addrs.add((l[1] + ins.length) & 0xFFFF)
            elif ins.mn == "JSR" and self._switches_own_window(ins, self._targets(ins)):
                addrs.add((l[1] + 3) & 0xFFFF)
        return {l for l in an.instrs if l[0].startswith("b") and l[1] in addrs}

    def returns_to_far_call(self, loc):
        """An RTS the traces saw go only to where far calls (far_call, and
        JSRs with data after them, inline_return) come back: those are
        translated as calls, so it is a plain return."""
        conts = getattr(self, "_far_conts", None)
        if conts is None:
            conts = set()
            for l in self.rts_trick:
                ins = self.an.instrs.get(l)
                ret = self.far_call(ins) if ins is not None else None
                if ret is not None:
                    conts.add(self._cont(l, ret))
            for l, ins in self.an.instrs.items():
                if ins.mn == "JMP":
                    ret = self.jump_call(ins)
                    if ret is not None:
                        conts.add(self._cont(l, ret))
            for l in self.an.dropped:      # JSRs translated as calls to code
                ins = self.an.instrs.get(l)  # that pushes its own return
                c = self.inline_return(ins) if ins is not None else None
                if c is not None:
                    conts.add(c)
            self._far_conts = conts
        ts = {parse_loc(t) for t in self.an.trace.get("rts_jumps", {}).get(fmt_loc(loc), ())}
        return bool(ts) and ts <= conts

    def _mixed_drops(self):
        """JSRs whose return address is sometimes dropped (PLA PLA, then a
        jump elsewhere) and sometimes used (the code after them ran): real
        calls, and the instruction that drops the frame drops the 68000
        return address too."""
        an = self.an
        ex = an.trace.get("executed", {})
        self.mixed_drop = set()
        for j in an.dropped:
            ins = an.instrs.get(j)
            if ins is None or ins.mn != "JSR" or self.inline_return(ins) is not None:
                continue
            if f"{(j[1] + 3) & 0xFFFF:04X}" in ex.get(j[0], {}):
                self.mixed_drop.add(j)
        # a routine that sometimes returns: every call to it is such a call,
        # also the ones no trace ran (so the frame its dropper takes off is
        # always there)
        sometimes = set(getattr(an, "pullers", ()))    # (found from their code)
        for j in self.mixed_drop:
            sometimes |= set(self._targets(an.instrs[j]))
        for j in an.dropped:
            ins = an.instrs.get(j)
            if ins is not None and ins.mn == "JSR" and j not in self.mixed_drop \
                    and self.inline_return(ins) is None \
                    and set(self._targets(ins)) & sometimes:
                self.mixed_drop.add(j)
        self.drop_pop = {}
        if getattr(self, "task", False):
            self.mixed_drop = set()
            return
        for loc_s, events in an.trace.get("drop_sites", {}).items():
            loc = parse_loc(loc_s)
            counts = {sum(1 for x in ev.split(",") if parse_loc(x) in self.mixed_drop)
                      for ev in events}
            n = max(counts)
            if len(counts) > 1:
                self.warn(loc, "drops the return addresses of calls and of jumps; "
                               f"taking {n} 68000 return address(es) off")
            if n:
                self.drop_pop[loc] = n
        for loc, n in getattr(an, "pull_pops", {}).items():
            if loc.__class__ is tuple and loc not in self.drop_pop and loc in an.instrs:
                self.drop_pop[loc] = n

    def inline_return(self, jsr):
        """A JSR whose callee drops its return address but which the traces
        saw come back a few bytes later (after data the callee reads): where."""
        rets = getattr(self, "_rts_targets", None)
        if rets is None:
            rets = self._rts_targets = {parse_loc(t) for ts in self.an.trace.get("rts_jumps", {}).values()
                                        for t in ts}
        for k in range(1, 9):       # (right after the JSR: a task switch, not data)
            c = (jsr.loc[0], (jsr.loc[1] + 3 + k) & 0xFFFF)
            if c in rets and c in self.an.instrs:
                return c
        return None

    def _pushes(self, ins, n):
        """The last n PHAs before `ins` in straight-line code, newest first,
        each with the instruction before it; None if something in between
        could change the stack another way."""
        an = self.an
        ends = getattr(self, "_ends", None)
        if ends is None:
            ends = self._ends = {(i.loc[0], i.loc[1] + i.length): i for i in an.instrs.values()}
        pushes = []
        cur = ins
        for _ in range(32):
            prev = ends.get(cur.loc)
            if prev is None:
                return None
            if prev.mn in BRANCHES or prev.mn in ("JMP", "RTS", "RTI", "PLA", "PLP",
                                                  "TXS", "PHP", "BRK"):
                return None
            if prev.mn == "JSR" and prev.loc in an.dropped:
                return None         # (a JSR that comes back leaves the stack as it was)
            if prev.mn == "PHA":
                pushes.append((prev, ends.get(prev.loc)))
                if len(pushes) == n:
                    return pushes
            cur = prev
        return None

    @staticmethod
    def _const_address(hi_push, lo_push):
        for _, ld in (hi_push, lo_push):
            if ld is None or ld.mn != "LDA" or ld.mode != IMM:
                return None
        return (hi_push[1].operand << 8) | lo_push[1].operand

    def far_call(self, rts):
        """The far-call idiom: push a return address (two constants), push a
        target, RTS. Returns the return address pushed, or None."""
        p = self._pushes(rts, 4)
        return self._const_address(p[3], p[2]) if p else None

    def jump_call(self, jmp):
        """Push a return address (two constants), then JMP: a call whose
        RTS comes back to that address + 1. Returns the address, or None."""
        p = self._pushes(jmp, 2)
        return self._const_address(p[1], p[0]) if p else None

    def _cont(self, at, ret):
        a = (ret + 1) & 0xFFFF
        return self.an.resolve(at, a) if at[0].startswith("b") else (at[0], a)

    def emit_rts(self, ins):
        an = self.an
        if self.task:
            self.emit_pop_jump()
            return
        ret = self.far_call(ins) if ins.loc in self.rts_trick else None
        if ret is not None:
            # call the pushed target; its RTS takes the pushed return address
            self.o("addq.b #2,d6")
            self.o("move.b 0(a2,d6.w),d7")
            self.o("lsl.w #8,d7")
            self.o("subq.b #1,d6")
            self.o("move.b 0(a2,d6.w),d7")
            self.o("addq.b #1,d6")
            self.o("addq.w #1,d7")
            self.o("jsr dispatch")
            tgt = self._cont(ins.loc, ret)
            if tgt in self.an.instrs:
                self.o(f"jmp {self.lbl(tgt)}")
            else:
                self.o(f"move.w #{h16((ret + 1) & 0xFFFF)},d7")
                self.o("jmp dispatch")
            return
        if ins.loc in self.rts_trick and self.returns_to_far_call(ins.loc):
            pass        # the end of a far-called routine: a plain return
        elif ins.loc in self.rts_trick:
            if not self.rts_is_jump(ins.loc) and not self.never_returns(ins.loc):
                self.warn(ins.loc, "RTS is used both as a return and as a jump; "
                                   "translated as a return")
            else:
                self.emit_pop_jump()
                return
        self.o("addq.b #2,d6")
        self.o("rts")

    def pushed_jump(self, pha):
        """PHA, ..., PHA, RTS: falling into the RTS from the second PHA is a
        jump to the pushed address + 1 (whatever else reaches the RTS)."""
        an = self.an
        rts = an.instrs.get((pha.loc[0], pha.loc[1] + 1))
        if rts is None or rts.mn != "RTS":
            return False
        ends = getattr(self, "_ends", None)
        if ends is None:
            ends = self._ends = {(i.loc[0], i.loc[1] + i.length): i for i in an.instrs.values()}
        p2 = ends.get(pha.loc)
        p3 = p2 and ends.get(p2.loc)
        return bool(p3 and p3.mn == "PHA") and self.far_call(rts) is None

    def emit_pop_jump(self):
        self.o("addq.b #2,d6")
        self.o("move.b 0(a2,d6.w),d7")
        self.o("lsl.w #8,d7")
        self.o("subq.b #1,d6")
        self.o("move.b 0(a2,d6.w),d7")
        self.o("addq.b #1,d6")
        self.o("addq.w #1,d7")
        self.o("jmp dispatch")

    def never_returns(self, loc):
        """An RTS the traces saw only take addresses the code pushed itself
        (never coming back from a JSR): a jump, whoever called the code."""
        rr = getattr(self, "_rts_returns", False)
        if rr is False:
            rr = self.an.trace.get("rts_returns")
            rr = self._rts_returns = None if rr is None else set(rr)
        return rr is not None and fmt_loc(loc) not in rr

    def rts_is_jump(self, loc):
        """An RTS the traces saw used as a jump, in code nobody calls with a
        normal JSR (so it is never a plain return)."""
        an = self.an
        owners = an.member_of.get(loc, set())
        return not [c for e in owners for c in an.callers.get(e, ()) if c not in an.dropped]

    def emit_rti(self, ins):
        if ins.loc in self.rti_trick:
            self.warn(ins.loc, "RTI that does not return to the interrupted code: not supported")
            self.o(f"move.w #{h16(ins.loc[1])},d7")
            self.o("jmp hook_untranslated")
            return
        # the interrupt wrapper restores the registers, flags and S
        self.o("rts")

    # -- whole program ------------------------------------------------------------
    def translate(self):
        an = self.an
        out = self.lines
        out.append("; generated by nes2st; do not edit")
        out.append(runtime_source(self.an))
        out.append("; ---------------------------------------------------------------------------")
        out.append("; translated code")
        prev_ccr, prev_loc = {}, None
        order = self.order
        n_ok = 0
        prog = self.log.progress(len(order), "instructions")
        cur_region = None
        for i, l in enumerate(order):
            if i % 2000 == 0:
                prog.update(i)
            ins = an.instrs[l]
            if l[0] != cur_region:
                cur_region = l[0]
                out.append(f"\n; ---- {cur_region} ----")
            nxt = order[i + 1] if i + 1 < len(order) else None
            out.append(f"{loc_label(l)}:{' ' * max(1, 12 - len(loc_label(l)))}; {ins.text()}"
                       f"{'' if ins.traced else '  (never ran)'}")
            mn = ins.mn
            ccr_in = prev_ccr if (prev_loc is not None and self.single_pred(l, prev_loc)) else {}
            if not (prev_loc is not None and self.single_pred(l, prev_loc)):
                self.a0_lea = None
            if l in self.idioms:
                self.emit_idiom(l)
            start = len(out)
            ccr = {}
            falls = True
            if mn in BRANCHES:
                self.emit_branch(ins, ccr_in)
            elif mn == "JMP":
                self.emit_jump(ins)
                falls = False
            elif mn == "JSR":
                self.emit_jsr(ins)
                falls = l not in an.dropped or l in self.mixed_drop
            elif mn == "RTS":
                self.emit_rts(ins)
                falls = False
            elif mn == "RTI":
                self.emit_rti(ins)
                falls = False
            elif mn == "BRK":
                self.o("jsr hook_brk")
                falls = False
            elif l in self.mmc1_first:
                self.o("move.b d0,d7")
                self.o(f"movea.w #{h16(self.mmc1_first[l])},a0")
                self.o("jsr io_mmc1_5")
                ccr = {}
            elif l in self.mmc1_skip:
                ccr = {}     # done by io_mmc1_5 above
            else:
                F = DEFS.get(mn, 0) & an.live_out.get(l, ALL)
                free = 0
                fl = self.fall_loc(ins)
                if fl == nxt and nxt is not None and mn not in ("PLP", "RTI"):
                    nins = an.instrs[nxt]   # (PLP: flags come back in registers)
                    if nins.mn in BRANCHES and self.single_pred(nxt, l) \
                            and nxt not in self.idle_self:
                        f = USES[nins.mn]
                        if F & f and not (an.live_out.get(nxt, ALL) & f):
                            free = f
                self.stored = 0
                ccr = self.emit(ins, F, free)
                if free and free not in ccr and not free & self.stored:
                    raise TranslateError(f"{fmt_loc(l)}: flag for the next branch was lost")
                if mn == "PHA" and self.pushed_jump(ins):
                    self.emit_pop_jump()
                    falls = False
                if l in self.drop_pop:      # a call's return address dropped
                    self.o(f"lea {4 * self.drop_pop[l]}(sp),sp")
                    ccr = {}
            if falls and self._own_write(ins) and \
                    not self._same_in_every_bank((l[0], (l[1] + ins.length) & 0xFFFF)):
                # a mapper write from a switched window: the next instruction
                # comes from whatever bank is mapped there now
                self.o(f"move.w #{h16((l[1] + ins.length) & 0xFFFF)},d7")
                self.o("jmp dispatch")
                ccr = {}
                falls = False
            if falls:
                fl = self.fall_loc(ins)
                if fl is None:      # runs on into another switched window
                    self.warn(l, "code runs on into another switched window; its bank "
                                 "is chosen at run time")
                    self.o(f"move.w #{h16((l[1] + ins.length) & 0xFFFF)},d7")
                    self.o("jmp dispatch")
                    ccr = {}
                elif fl != nxt:
                    self.o(f"jmp {self.lbl(fl)}")
                    ccr = {}
            self._track_a0(out[start:])
            prev_ccr, prev_loc = ccr, l
            n_ok += 1
        prog.done(len(order))
        out.append("\n; ---- code with no translation: the interpreter runs it ----")
        for name, addr in sorted(self.stubs.items()):
            out.append(f"{name}:")
            self.o(f"move.w #{h16(addr)},d7")
            self.o("jmp interp")
        self._emit_dispatch_table()
        return "\n".join(out) + "\n"

    def dispatch_key(self, loc):
        r = loc[0]
        if r == "ram":
            k = KEY_RAM
        elif r == "wram":
            k = KEY_WRAM
        else:
            k = int(r[1:])
        return (k << 16) | loc[1]

    def _table(self, name, locs, what, untranslated=()):
        ents = sorted([(self.dispatch_key(l), loc_label(l)) for l in locs] +
                      [(self.dispatch_key(l), "1") for l in untranslated])
        self.lines.append(f"\n; ---- {what}: (bank << 16 | address, code) ----")
        self.lines.append("    even")
        self.o(f"dc.l {len(ents)}")
        self.lines.append(f"{name}:")
        for k, label in ents:
            self.o(f"dc.l ${k:06X},{label}")
        return len(ents)

    def _emit_dispatch_table(self):
        self.n_dispatch = self._table("disp_table", self.dispatch, "dispatch table")
        # routines that pull their own return address: the interpreter
        # jumps to these instead of calling them
        drop = set()
        for l in self.an.dropped:
            ins = self.an.instrs.get(l)
            if ins is not None and ins.mn == "JSR" and l not in self.mixed_drop \
                    and self.inline_return(ins) is None:
                drop |= set(self._targets(ins))
        # code 1: no translation, the interpreter runs it as a jump
        self._table("drop_table", drop & self.dispatch, "routines that pull their return "
                    "address", untranslated=drop - self.dispatch)
        self._table("rts_jump_table", (), "RTS used as a jump (code 1: a flag)",
                    untranslated={l for l in self.rts_trick if self.rts_is_jump(l)})

    def entry_labels(self):
        """Labels of the reset, NMI and IRQ handlers."""
        an = self.an
        out = {}
        for vec, name in ((0xFFFA, "nmi"), (0xFFFC, "reset"), (0xFFFE, "irq")):
            off = an.nes.mapper.prg_offset(vec)
            addr = an.cart.prg[off] | (an.cart.prg[off + 1] << 8)
            loc = an.resolve((f"b{off // an.U}", vec), addr)
            if loc not in an.instrs:
                # The handler is in a switched window (Tetris: NMI at $8005
                # with $8000 switched): take the bank the traces saw it in.
                seen = sorted({parse_loc(s) for s in
                               an.trace.get("interrupts", {}).get(name, [])
                               if parse_loc(s)[1] == addr})
                seen = [l for l in seen if l in an.instrs]
                if not seen:        # not in the interrupt list: wherever it was decoded
                    seen = sorted(l for l in an.instrs
                                  if l[1] == addr and l[0].startswith("b")
                                  and an.win_of(addr) in an.switched)
                if len(seen) > 1 and name not in self._entry_warned:
                    self._entry_warned.add(name)
                    self.warnings.append(
                        f"the {name} handler at ${addr:04X} ran in more than one bank "
                        f"({', '.join(fmt_loc(l) for l in seen)}); using {fmt_loc(seen[0])}")
                loc = seen[0] if seen else None
            if loc in an.instrs:
                out[name] = loc_label(loc)   # may be left to the interpreter (omit)
        return out
