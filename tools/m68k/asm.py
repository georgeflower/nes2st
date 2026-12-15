"""A small two-pass 68000 assembler for the code nes2st generates.

It reads a subset of vasm's Motorola syntax, so the same source assembles
with vasm for the real machine:

    label:              ; labels end with ':'; '.name' is local to the last label
        move.b  $10(a5),d0
        lea     prg+$1C000,a1
        bne.w   b7_E4D4
    name    equ $F00000
            dc.b / dc.w / dc.l, ds, even, cnop 0,n, incbin "file",
            section text / data / bss (in bss only labels and ds, no bytes out)

Supported: move movea moveq movep lea clr neg not tst ext swap jmp jsr rts movem
scc addq subq bcc/bra/bsr or and sub add cmp eor (incl. the i/a forms)
addx subx asl asr lsl lsr roxl roxr rol ror btst bset bclr bchg
mulu muls divu divs dbcc trap rte, move to/from sr.
Addressing: Dn An (An) (An)+ -(An) d16(An) d8(An,Xn.w|l) abs.w abs.l #imm.
Branches are always .w unless .s is given. A bare label as an operand is
absolute long.
"""

import os
import re


class AsmError(Exception):
    pass


SIZES = {"b": 1, "w": 2, "l": 4}
COND = {"t": 0, "f": 1, "hi": 2, "ls": 3, "cc": 4, "hs": 4, "cs": 5, "lo": 5,
        "ne": 6, "eq": 7, "vc": 8, "vs": 9, "pl": 10, "mi": 11, "ge": 12,
        "lt": 13, "gt": 14, "le": 15}


def _num(s):
    s = s.strip()
    if s.startswith("$"):
        return int(s[1:], 16)
    if s.startswith("%"):
        return int(s[1:], 2)
    if s.lower().startswith("0x"):
        return int(s, 16)
    return int(s, 10)


class Operand:
    """mode: dn an ind postinc predec disp index absw absl imm"""

    def __init__(self, mode, reg=0, expr=None, xreg=None, xsize="w"):
        self.mode, self.reg, self.expr, self.xreg, self.xsize = mode, reg, expr, xreg, xsize


REG = re.compile(r"^(d|a)([0-7])$|^(sp)$", re.I)


def _reg(s):
    s = s.strip().lower()
    if s == "sp":
        return ("a", 7)
    m = REG.match(s)
    if not m:
        return None
    return (m.group(1), int(m.group(2)))


def split_operands(s):
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def parse_operand(s):
    s = s.strip()
    r = _reg(s)
    if r:
        return Operand("dn" if r[0] == "d" else "an", r[1])
    if s.startswith("#"):
        return Operand("imm", expr=s[1:])
    m = re.match(r"^-\((a[0-7]|sp)\)$", s, re.I)
    if m:
        return Operand("predec", _reg(m.group(1))[1])
    m = re.match(r"^\((a[0-7]|sp)\)\+$", s, re.I)
    if m:
        return Operand("postinc", _reg(m.group(1))[1])
    m = re.match(r"^(.*)\((a[0-7]|sp)\s*,\s*([da][0-7])(\.[wl])?\)$", s, re.I)
    if m:
        x = _reg(m.group(3))
        return Operand("index", _reg(m.group(2))[1], m.group(1).strip() or "0",
                       xreg=x, xsize=(m.group(4) or ".w")[1].lower())
    m = re.match(r"^(.*)\((a[0-7]|sp)\)$", s, re.I)
    if m:
        if m.group(1).strip() == "":
            return Operand("ind", _reg(m.group(2))[1])
        return Operand("disp", _reg(m.group(2))[1], m.group(1).strip())
    m = re.match(r"^(.*)\.w$", s, re.I)
    if m:
        return Operand("absw", expr=m.group(1))
    m = re.match(r"^(.*)\.l$", s, re.I)
    if m:
        return Operand("absl", expr=m.group(1))
    return Operand("absl", expr=s)


class Assembler:
    def __init__(self, base=0):
        self.base = base
        self.incdir = None
        self.symbols = {}

    # -- expressions ---------------------------------------------------------
    def value(self, expr, pass_no):
        expr = expr.strip()
        toks = re.findall(r"[+-]|[^+-]+", expr.replace(" ", ""))
        total, sign = 0, 1
        for t in toks:
            if t == "+":
                sign = 1
                continue
            if t == "-":
                sign = -1
                continue
            if t[0] in "$%0123456789":
                v = _num(t)
            else:
                name = self._local(t)
                if name not in self.symbols:
                    if pass_no == 1:
                        v = 0
                    else:
                        raise AsmError(f"undefined symbol {t}")
                else:
                    v = self.symbols[name]
            total += sign * v
            sign = 1
        return total

    def _local(self, name):
        return self.scope + name if name.startswith(".") else name

    # -- effective addresses ---------------------------------------------------
    def ea(self, op, size, pass_no):
        """Returns (mode, reg, extension words as bytes)."""
        m = op.mode
        if m == "dn":
            return 0, op.reg, b""
        if m == "an":
            return 1, op.reg, b""
        if m == "ind":
            return 2, op.reg, b""
        if m == "postinc":
            return 3, op.reg, b""
        if m == "predec":
            return 4, op.reg, b""
        if m == "disp":
            d = self.value(op.expr, pass_no)
            if pass_no == 2 and not -32768 <= d <= 32767:
                raise AsmError(f"displacement out of range: {d}")
            return 5, op.reg, (d & 0xFFFF).to_bytes(2, "big")
        if m == "index":
            d = self.value(op.expr, pass_no)
            if pass_no == 2 and not -128 <= d <= 127:
                raise AsmError(f"index displacement out of range: {d}")
            ext = ((1 if op.xreg[0] == "a" else 0) << 15) | (op.xreg[1] << 12) | \
                  ((1 if op.xsize == "l" else 0) << 11) | (d & 0xFF)
            return 6, op.reg, ext.to_bytes(2, "big")
        if m == "absw":
            v = self.value(op.expr, pass_no)
            return 7, 0, (v & 0xFFFF).to_bytes(2, "big")
        if m == "absl":
            v = self.value(op.expr, pass_no)
            return 7, 1, (v & 0xFFFFFFFF).to_bytes(4, "big")
        if m == "imm":
            v = self.value(op.expr, pass_no)
            if size == 4:
                return 7, 4, (v & 0xFFFFFFFF).to_bytes(4, "big")
            if size == 1:
                return 7, 4, (v & 0xFF).to_bytes(2, "big")
            return 7, 4, (v & 0xFFFF).to_bytes(2, "big")
        raise AsmError(f"bad operand mode {m}")

    @staticmethod
    def w(v):
        return (v & 0xFFFF).to_bytes(2, "big")

    # -- instructions ------------------------------------------------------------
    def encode(self, mn, size_s, ops, pc, pass_no):
        size = SIZES.get(size_s, None)
        ss = {1: 0, 2: 1, 4: 2}  # standard size field
        o = ops

        def need(n):
            if len(o) != n:
                raise AsmError(f"{mn}: expected {n} operands")

        if mn == "rts":
            return self.w(0x4E75)
        if mn == "nop":
            return self.w(0x4E71)
        if mn == "illegal":
            return self.w(0x4AFC)
        if mn == "rte":
            return self.w(0x4E73)
        if mn == "trap":
            need(1)
            return self.w(0x4E40 | (self.value(o[0].expr, pass_no) & 15))
        if mn.startswith("db") and (mn[2:] in COND or mn == "dbra"):
            need(2)
            cond = 1 if mn == "dbra" else COND[mn[2:]]
            disp = self.value(o[1].expr, pass_no) - (pc + 2)
            if pass_no == 2 and not -32768 <= disp <= 32767:
                raise AsmError(f"branch out of range to {o[1].expr}")
            return self.w(0x50C8 | (cond << 8) | o[0].reg) + self.w(disp)
        if mn in ("mulu", "muls", "divu", "divs"):
            need(2)
            base = {"mulu": 0xC0C0, "muls": 0xC1C0, "divu": 0x80C0, "divs": 0x81C0}[mn]
            m, r, x = self.ea(o[0], 2, pass_no)
            return self.w(base | (o[1].reg << 9) | (m << 3) | r) + x
        if mn == "move" and len(o) == 2 and any(
                op.mode == "absl" and op.expr.strip().lower() == "sr" for op in o):
            if o[1].mode == "absl" and o[1].expr.strip().lower() == "sr":
                m, r, x = self.ea(o[0], 2, pass_no)
                return self.w(0x46C0 | (m << 3) | r) + x
            m, r, x = self.ea(o[1], 2, pass_no)
            return self.w(0x40C0 | (m << 3) | r) + x
        if mn == "movep":
            need(2)
            size = size or 2
            if o[0].mode == "dn":       # register to memory
                opm, dn, mem = (7 if size == 4 else 6), o[0].reg, o[1]
            else:
                opm, dn, mem = (5 if size == 4 else 4), o[1].reg, o[0]
            if mem.mode == "ind":
                d, ar = 0, mem.reg
            elif mem.mode == "disp":
                d, ar = self.value(mem.expr, pass_no), mem.reg
            else:
                raise AsmError("movep needs d16(An)")
            return self.w((dn << 9) | (opm << 6) | 0x08 | ar) + self.w(d)
        if mn == "moveq":
            need(2)
            v = self.value(o[0].expr, pass_no)
            if pass_no == 2 and not -128 <= v <= 255:
                raise AsmError("moveq out of range")
            return self.w(0x7000 | (o[1].reg << 9) | (v & 0xFF))
        if mn in ("move", "movea"):
            need(2)
            size = size or 2
            if o[1].mode == "an":
                if size == 1:
                    raise AsmError("movea.b not allowed")
                mn = "movea"
            sz = {1: 1, 2: 3, 4: 2}[size]
            sm, sr, sx = self.ea(o[0], size, pass_no)
            dm, dr, dx = self.ea(o[1], size, pass_no)
            return self.w((sz << 12) | (dr << 9) | (dm << 6) | (sm << 3) | sr) + sx + dx
        if mn == "lea":
            need(2)
            m, r, x = self.ea(o[0], 4, pass_no)
            return self.w(0x41C0 | (o[1].reg << 9) | (m << 3) | r) + x
        if mn in ("clr", "neg", "not", "tst"):
            need(1)
            size = size or 2
            base = {"clr": 0x4200, "neg": 0x4400, "not": 0x4600, "tst": 0x4A00}[mn]
            m, r, x = self.ea(o[0], size, pass_no)
            return self.w(base | (ss[size] << 6) | (m << 3) | r) + x
        if mn == "ext":
            need(1)
            return self.w((0x4880 if (size or 2) == 2 else 0x48C0) | o[0].reg)
        if mn == "swap":
            return self.w(0x4840 | o[0].reg)
        if mn in ("jmp", "jsr"):
            need(1)
            m, r, x = self.ea(o[0], 4, pass_no)
            return self.w((0x4EC0 if mn == "jmp" else 0x4E80) | (m << 3) | r) + x
        if mn == "movem":
            need(2)
            size = size or 2
            if isinstance(o[0], str) or o[0].mode == "reglist":
                pass
            if o[0].mode == "reglist":
                mask, ea_op, dr = o[0].expr, o[1], 0
            else:
                mask, ea_op, dr = o[1].expr, o[0], 1
            m, r, x = self.ea(ea_op, size, pass_no)
            if m == 4:  # predecrement: reversed mask
                mask = int(f"{mask:016b}"[::-1], 2)
            return self.w(0x4880 | (dr << 10) | ((1 if size == 4 else 0) << 6) | (m << 3) | r) + \
                self.w(mask) + x
        if mn.startswith("s") and mn[1:] in COND and mn not in ("sub", "subq", "subx", "suba", "subi", "swap"):
            need(1)
            m, r, x = self.ea(o[0], 1, pass_no)
            return self.w(0x50C0 | (COND[mn[1:]] << 8) | (m << 3) | r) + x
        if mn in ("addq", "subq"):
            need(2)
            size = size or 2
            v = self.value(o[0].expr, pass_no)
            if pass_no == 2 and not 1 <= v <= 8:
                raise AsmError(f"{mn} data out of range")
            m, r, x = self.ea(o[1], size, pass_no)
            return self.w(0x5000 | ((v & 7) << 9) | ((1 if mn == "subq" else 0) << 8) |
                          (ss[size] << 6) | (m << 3) | r) + x
        if mn in ("bra", "bsr") or (mn.startswith("b") and mn[1:] in COND and mn not in ("bset", "bclr", "btst", "bchg")):
            need(1)
            cond = {"bra": 0, "bsr": 1}.get(mn)
            if cond is None:
                cond = COND[mn[1:]]
            target = self.value(o[0].expr, pass_no)
            disp = target - (pc + 2)
            if size_s == "s":
                if pass_no == 2 and not (-128 <= disp <= 127 and disp != 0):
                    raise AsmError(f"short branch out of range to {o[0].expr}")
                return self.w(0x6000 | (cond << 8) | (disp & 0xFF))
            if pass_no == 2 and not -32768 <= disp <= 32767:
                raise AsmError(f"branch out of range to {o[0].expr}")
            return self.w(0x6000 | (cond << 8)) + self.w(disp)
        if mn in ("btst", "bset", "bclr", "bchg"):
            need(2)
            t = {"btst": 0, "bchg": 1, "bclr": 2, "bset": 3}[mn]
            m, r, x = self.ea(o[1], 1, pass_no)
            if o[0].mode == "imm":
                n = self.value(o[0].expr, pass_no)
                return self.w(0x0800 | (t << 6) | (m << 3) | r) + self.w(n & 0xFF) + x
            return self.w(0x0100 | (o[0].reg << 9) | (t << 6) | (m << 3) | r) + x
        if mn in ("addx", "subx"):
            need(2)
            size = size or 2
            base = 0xD100 if mn == "addx" else 0x9100
            if o[0].mode != "dn" or o[1].mode != "dn":
                raise AsmError(f"{mn}: only Dy,Dx")
            return self.w(base | (o[1].reg << 9) | (ss[size] << 6) | o[0].reg)
        if mn in ("asl", "asr", "lsl", "lsr", "roxl", "roxr", "rol", "ror"):
            size = size or 2
            typ = {"as": 0, "ls": 1, "rox": 2, "ro": 3}[mn[:-1]]
            left = 1 if mn.endswith("l") else 0
            if len(o) == 1:     # memory: one bit, words only
                if size != 2:
                    raise AsmError(f"{mn}: memory shifts are word size only")
                m, r, x = self.ea(o[0], 2, pass_no)
                if m in (0, 1) or (m == 7 and r == 4):
                    raise AsmError(f"{mn}: a memory shift needs a memory address")
                return self.w(0xE0C0 | (typ << 9) | (left << 8) | (m << 3) | r) + x
            if o[0].mode == "imm":
                n = self.value(o[0].expr, pass_no)
                if pass_no == 2 and not 1 <= n <= 8:
                    raise AsmError("shift count out of range")
                return self.w(0xE000 | ((n & 7) << 9) | (left << 8) | (ss[size] << 6) |
                              (typ << 3) | o[1].reg)
            return self.w(0xE020 | (o[0].reg << 9) | (left << 8) | (ss[size] << 6) |
                          (typ << 3) | o[1].reg)
        # immediate forms
        imm_ops = {"ori": 0x0000, "andi": 0x0200, "subi": 0x0400, "addi": 0x0600,
                   "eori": 0x0A00, "cmpi": 0x0C00}
        if mn in ("or", "and", "sub", "add", "eor", "cmp") and o[0].mode == "imm" and o[1].mode != "an":
            mn = mn + "i"
        if mn in ("sub", "add", "cmp") and o[1].mode == "an":
            mn = mn + "a"
        if mn in ("ori", "andi", "eori") and len(o) == 2 and o[1].mode == "absl" \
                and o[1].expr.strip().lower() == "sr":
            v = self.value(o[0].expr, pass_no)
            return self.w(imm_ops[mn] | 0x7C) + self.w(v & 0xFFFF)
        if mn in imm_ops:
            need(2)
            size = size or 2
            v = self.value(o[0].expr, pass_no)
            imm = (v & 0xFFFFFFFF).to_bytes(4, "big") if size == 4 else \
                self.w(v & (0xFF if size == 1 else 0xFFFF))
            m, r, x = self.ea(o[1], size, pass_no)
            return self.w(imm_ops[mn] | (ss[size] << 6) | (m << 3) | r) + imm + x
        if mn in ("adda", "suba", "cmpa"):
            need(2)
            size = size or 2
            base = {"adda": 0xD000, "suba": 0x9000, "cmpa": 0xB000}[mn]
            m, r, x = self.ea(o[0], size, pass_no)
            return self.w(base | (o[1].reg << 9) | ((3 if size == 2 else 7) << 6) | (m << 3) | r) + x
        if mn in ("or", "and", "sub", "add", "cmp", "eor"):
            need(2)
            size = size or 2
            base = {"or": 0x8000, "sub": 0x9000, "cmp": 0xB000, "eor": 0xB000,
                    "and": 0xC000, "add": 0xD000}[mn]
            if mn == "eor":
                if o[0].mode != "dn":
                    raise AsmError("eor source must be Dn")
                m, r, x = self.ea(o[1], size, pass_no)
                return self.w(base | (o[0].reg << 9) | ((4 + ss[size]) << 6) | (m << 3) | r) + x
            if o[1].mode == "dn":  # <ea>,Dn
                m, r, x = self.ea(o[0], size, pass_no)
                return self.w(base | (o[1].reg << 9) | (ss[size] << 6) | (m << 3) | r) + x
            if mn == "cmp" or o[0].mode != "dn":
                raise AsmError(f"{mn}: bad operands")
            m, r, x = self.ea(o[1], size, pass_no)  # Dn,<ea>
            return self.w(base | (o[0].reg << 9) | ((4 + ss[size]) << 6) | (m << 3) | r) + x
        raise AsmError(f"unknown instruction {mn}")

    # -- driver ----------------------------------------------------------------
    def _parse_line(self, line):
        line = line.split(";", 1)[0].rstrip()
        if not line.strip():
            return None, None, None, None
        label = None
        if not line[0].isspace():
            m = re.match(r"^([.\w]+):?\s*(.*)$", line)
            label, line = m.group(1), m.group(2)
            if line.split()[:1] and line.split()[0].lower() == "equ":
                return label, "equ", None, line.split(None, 1)[1]
        line = line.strip()
        if not line:
            return label, None, None, None
        parts = line.split(None, 1)
        op = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""
        size = None
        if "." in op:
            op, size = op.split(".", 1)
        return label, op, size, rest

    def _operands(self, mn, rest):
        if mn == "movem":
            parts = split_operands(rest)
            out = []
            for p in parts:
                if re.match(r"^[da][0-7]([-/][da][0-7])*$", p.replace(" ", ""), re.I):
                    out.append(Operand("reglist", expr=self._reglist(p)))
                else:
                    out.append(parse_operand(p))
            return out
        return [parse_operand(p) for p in split_operands(rest)] if rest else []

    @staticmethod
    def _reglist(s):
        mask = 0
        for part in s.replace(" ", "").split("/"):
            rng = part.split("-")
            a, b = _reg(rng[0]), _reg(rng[-1])
            ia = (0 if a[0] == "d" else 8) + a[1]
            ib = (0 if b[0] == "d" else 8) + b[1]
            for i in range(ia, ib + 1):
                mask |= 1 << i
        return mask

    def assemble(self, text):
        lines = text.splitlines()
        out = b""
        for pass_no in (1, 2):
            pc = self.base
            out = bytearray()
            self.scope = ""
            bss = False
            for n, raw in enumerate(lines, 1):
                try:
                    label, mn, size, rest = self._parse_line(raw)
                    if label and mn == "equ":
                        self.symbols[label] = self.value(rest, pass_no)
                        continue
                    if label:
                        if not label.startswith("."):
                            self.scope = label
                        name = self._local(label)
                        if pass_no == 1 and name in self.symbols:
                            raise AsmError(f"duplicate label {label}")
                        self.symbols[name] = pc
                    if not mn:
                        continue
                    if mn == "section":
                        bss = rest.strip().lower().startswith("bss")
                        continue
                    if mn == "cnop":
                        off, al = (self.value(v, pass_no) for v in split_operands(rest))
                        pad = (off - pc) % al
                        if not bss:
                            out += bytes(pad)
                        pc += pad
                        continue
                    if mn == "incbin":
                        path = rest.strip().strip('"')
                        if self.incdir and not os.path.isabs(path):
                            path = os.path.join(self.incdir, path)
                        with open(path, "rb") as f:
                            data = f.read()
                        out += data
                        pc += len(data)
                        continue
                    if bss and mn != "ds":
                        raise AsmError("only labels and ds in the bss section")
                    if mn == "even":
                        if pc & 1:
                            out.append(0)
                            pc += 1
                        continue
                    if mn == "dc":
                        sz = SIZES[size or "w"]
                        for v in split_operands(rest):
                            out += (self.value(v, pass_no) & ((1 << (8 * sz)) - 1)).to_bytes(sz, "big")
                            pc += sz
                        continue
                    if mn == "ds":
                        sz = SIZES[size or "w"]
                        n_ = self.value(rest, pass_no) * sz
                        if not bss:
                            out += bytes(n_)
                        pc += n_
                        continue
                    if pc & 1:
                        raise AsmError("instruction at odd address")
                    code = self.encode(mn, size, self._operands(mn, rest), pc, pass_no)
                    out += code
                    pc += len(code)
                except AsmError as e:
                    raise AsmError(f"line {n}: {raw.strip()}: {e}") from None
                except (KeyError, ValueError, AttributeError, TypeError) as e:
                    raise AsmError(f"line {n}: {raw.strip()}: {e}") from None
        return bytes(out)


def assemble(text, base=0, symbols=None, incdir=None):
    a = Assembler(base)
    a.incdir = incdir
    if symbols:
        a.symbols.update(symbols)
    code = a.assemble(text)
    return code, a.symbols
