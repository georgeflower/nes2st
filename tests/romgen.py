"""Tiny two-pass 6502 assembler for building test ROMs in Python.

    a = Asm(0xC000)
    a.label("reset"); a.op("LDA", "imm", 1); a.op("JSR", "abs", "sub")
    a.word("sub")            # inline data
    code = a.assemble()      # bytes
"""

from tools.tracer.cpu6502 import TABLE, MODE_LEN, MODE_NAME

_BY_NAME = {}
for code, ent in enumerate(TABLE):
    if ent is None:
        continue
    mn, mode, _ = ent
    _BY_NAME.setdefault((mn, MODE_NAME[mode]), code)  # official opcode first


class Asm:
    def __init__(self, org):
        self.org = org
        self.items = []  # (kind, ...)
        self.labels = {}
        self.extern = {}

    def label(self, name):
        self.items.append(("label", name))

    def op(self, mn, mode="imp", operand=None):
        self.items.append(("op", mn, mode, operand))

    def byte(self, *vals):
        self.items.append(("bytes", vals))

    def word(self, *vals):
        self.items.append(("words", vals))

    def _size(self, it):
        if it[0] == "op":
            return MODE_LEN[{v: k for k, v in MODE_NAME.items()}[it[2]]]
        if it[0] == "bytes":
            return len(it[1])
        if it[0] == "words":
            return 2 * len(it[1])
        return 0

    def _val(self, v):
        if isinstance(v, str):
            expr = v
            off = 0
            for sign in ("+", "-"):
                if sign in v[1:]:
                    name, n = v.rsplit(sign, 1)
                    expr, off = name, int(n, 0) * (1 if sign == "+" else -1)
                    break
            if expr.startswith("<"):
                return (self._val(expr[1:]) + off) & 0xFF
            if expr.startswith(">"):
                return ((self._val(expr[1:]) + off) >> 8) & 0xFF
            if expr in self.labels:
                return self.labels[expr] + off
            if expr in self.extern:
                return self.extern[expr] + off
            raise KeyError(expr)
        return v

    def assemble(self):
        pc = self.org
        for it in self.items:
            if it[0] == "label":
                self.labels[it[1]] = pc
            pc += self._size(it)
        out = bytearray()
        pc = self.org
        for it in self.items:
            if it[0] == "op":
                _, mn, mode, operand = it
                code = _BY_NAME[(mn, mode)]
                out.append(code)
                size = self._size(it)
                if mode == "rel":
                    target = self._val(operand)
                    off = target - (pc + 2)
                    assert -128 <= off <= 127, (mn, operand)
                    out.append(off & 0xFF)
                elif size == 2:
                    out.append(self._val(operand) & 0xFF)
                elif size == 3:
                    v = self._val(operand)
                    out += bytes((v & 0xFF, (v >> 8) & 0xFF))
                pc += size
            elif it[0] == "bytes":
                out += bytes(self._val(v) & 0xFF for v in it[1])
                pc += len(it[1])
            elif it[0] == "words":
                for v in it[1]:
                    v = self._val(v)
                    out += bytes((v & 0xFF, v >> 8))
                pc += 2 * len(it[1])
        return bytes(out)


def ines(prg_banks, mapper, chr_banks=0, vertical=True):
    h = bytearray(16)
    h[0:4] = b"NES\x1a"
    h[4] = len(prg_banks)
    h[5] = chr_banks
    h[6] = ((mapper & 0x0F) << 4) | (1 if vertical else 0)
    h[7] = mapper & 0xF0
    data = bytes(h)
    for b in prg_banks:
        assert len(b) <= 0x4000
        data += b + bytes(0x4000 - len(b))
    return data + bytes(0x2000 * chr_banks)
