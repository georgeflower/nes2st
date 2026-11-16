"""Builds a code map from a ROM plus one or more traces.

Locations are (region, addr) tuples internally, written "b3:C000" in JSON
and "b3_C000" as labels. region is "b<N>" (16 KB PRG bank), "ram" or "wram".
"""

from collections import defaultdict

from tools.tracer.cpu6502 import (TABLE, MODE_LEN, MODE_NAME, IMP, ACC, IMM,
                                  ZP, ZPX, ZPY, ABS, ABSX, ABSY, IND, INDX,
                                  INDY, REL)
from tools.tracer.nes import NES

# flag bits for liveness
FN, FZ, FC, FV = 1, 2, 4, 8
ALL = FN | FZ | FC | FV
FLAG_STR = ((FN, "N"), (FZ, "Z"), (FC, "C"), (FV, "V"))

NZ = FN | FZ
DEFS = {}
for m in ("LDA", "LDX", "LDY", "TAX", "TAY", "TXA", "TYA", "TSX", "PLA", "AND",
          "ORA", "EOR", "INC", "DEC", "INX", "INY", "DEX", "DEY"):
    DEFS[m] = NZ
DEFS.update({"ADC": ALL, "SBC": ALL, "CMP": NZ | FC, "CPX": NZ | FC, "CPY": NZ | FC,
             "BIT": NZ | FV, "ASL": NZ | FC, "LSR": NZ | FC, "ROL": NZ | FC,
             "ROR": NZ | FC, "CLC": FC, "SEC": FC, "CLV": FV, "PLP": ALL, "RTI": ALL})
USES = {"ADC": FC, "SBC": FC, "ROL": FC, "ROR": FC, "BPL": FN, "BMI": FN,
        "BVC": FV, "BVS": FV, "BCC": FC, "BCS": FC, "BNE": FZ, "BEQ": FZ,
        "PHP": ALL, "BRK": ALL}
BRANCHES = {"BPL", "BMI", "BVC", "BVS", "BCC", "BCS", "BNE", "BEQ"}
STOPS = {"JMP", "RTS", "RTI", "BRK"}


def flags_str(mask):
    return "".join(c for b, c in FLAG_STR if mask & b) or "-"


def parse_loc(s):
    r, a = s.split(":")
    return r, int(a, 16)


def fmt_loc(loc):
    return f"{loc[0]}:{loc[1]:04X}"


def label(loc):
    return f"{loc[0]}_{loc[1]:04X}"


class Instr:
    __slots__ = ("loc", "opcode", "mn", "mode", "length", "operand", "raw",
                 "traced", "static")

    def __init__(self, loc, raw):
        self.loc = loc
        self.raw = raw
        self.opcode = raw[0]
        mn, mode, _ = TABLE[self.opcode]
        self.mn, self.mode = mn, mode
        self.length = MODE_LEN[mode]
        if self.length == 2:
            self.operand = raw[1]
        elif self.length == 3:
            self.operand = raw[1] | (raw[2] << 8)
        else:
            self.operand = None
        self.traced = 0
        self.static = False

    def target(self):
        """Branch/jump/call target address (CPU space), if any."""
        if self.mode == REL:
            off = self.operand - 256 if self.operand & 0x80 else self.operand
            return (self.loc[1] + 2 + off) & 0xFFFF
        if self.mn in ("JMP", "JSR") and self.mode == ABS:
            return self.operand
        return None

    def text(self):
        m, o = self.mode, self.operand
        if m in (IMP,):
            return self.mn
        if m == ACC:
            return f"{self.mn} A"
        if m == IMM:
            return f"{self.mn} #${o:02X}"
        if m == REL:
            return f"{self.mn} ${self.target():04X}"
        fmt = {ZP: "${:02X}", ZPX: "${:02X},X", ZPY: "${:02X},Y", ABS: "${:04X}",
               ABSX: "${:04X},X", ABSY: "${:04X},Y", IND: "(${:04X})",
               INDX: "(${:02X},X)", INDY: "(${:02X}),Y"}[m]
        return f"{self.mn} " + fmt.format(o)


class Analysis:
    def __init__(self, rom_bytes, trace, region="pal"):
        self.nes = NES(rom_bytes, region=region)
        self.cart = self.nes.cart
        if trace and trace["rom"]["sha1"] != self.cart.sha1:
            raise ValueError("trace is from a different ROM")
        self.trace = trace or {}
        self.banks = self.cart.prg_banks
        self.instrs = {}           # loc -> Instr
        self.problems = defaultdict(list)
        self.unresolved = []       # (site, target addr, why)
        self.jump_tables = {}      # JSR site loc -> list of entry locs
        self.functions = {}        # entry loc -> set of instr locs
        self.func_kind = {}        # entry loc -> set of reasons
        self.live_out = {}
        self._window_banks()

    # -- banking -----------------------------------------------------------
    def _window_banks(self):
        """Which bank sits in each 16 KB window for good (None = switched)."""
        m = self.cart.mapper
        last = self.banks - 1
        self.pair32 = m == 7  # 32 KB switching
        fixed = {0x8000: None, 0xC000: None}
        if m in (0, 3):
            fixed = {0x8000: 0, 0xC000: min(1, last)}
        elif m == 2:
            fixed[0xC000] = last
        elif m == 1:
            fixed[0xC000] = last  # MMC1 mode 3, the usual power-on setup
        ex = self.trace.get("executed", {})
        seen = defaultdict(set)
        for region, addrs in ex.items():
            if region.startswith("b"):
                for a in addrs:
                    seen[0xC000 if int(a, 16) >= 0xC000 else 0x8000].add(int(region[1:]))
        if m == 1 and len(seen[0xC000]) > 1:
            # the game switches MMC1 into 32 KB mode
            fixed[0xC000] = None
            self.pair32 = True
            self.problems["banking"].append(
                f"MMC1 runs code from several banks at $C000 "
                f"({sorted(seen[0xC000])}); treating it as 32 KB switching")
        self.fixed = fixed

    def resolve(self, src, addr):
        """Location for a CPU address seen from code at src, or None."""
        if addr < 0x2000:
            return ("ram", addr & 0x7FF)
        if 0x6000 <= addr < 0x8000:
            return ("wram", addr)
        if addr < 0x8000:
            return None
        win = 0xC000 if addr >= 0xC000 else 0x8000
        if src[0].startswith("b"):
            sb = int(src[0][1:])
            if (src[1] >= 0xC000) == (win == 0xC000):
                return (src[0], addr)
            if self.fixed[win] is not None:
                return (f"b{self.fixed[win]}", addr)
            if self.pair32:
                return (f"b{sb ^ 1}", addr)
            return None
        if self.fixed[win] is not None:
            return (f"b{self.fixed[win]}", addr)
        return None

    def rom_byte(self, loc, i=0):
        bank = int(loc[0][1:])
        off = bank * 0x4000 + ((loc[1] + i) & 0x3FFF)
        return self.cart.prg[off]

    # -- decoding ----------------------------------------------------------
    def decode(self, loc):
        if loc in self.instrs:
            return self.instrs[loc]
        if loc[0].startswith("b"):
            op = self.rom_byte(loc)
            if TABLE[op] is None:
                return None
            n = MODE_LEN[TABLE[op][1]]
            if (loc[1] & 0x3FFF) + n > 0x4000:
                return None  # runs off the end of the bank
            raw = bytes(self.rom_byte(loc, i) for i in range(n))
        else:
            h = self.trace.get("ram_code", {}).get(fmt_loc(loc))
            if not h:
                return None
            raw = bytes.fromhex(h)
            if TABLE[raw[0]] is None:
                return None
        ins = Instr(loc, raw)
        self.instrs[loc] = ins
        return ins

    def _site_targets(self, key, site):
        return [parse_loc(t) for t in self.trace.get(key, {}).get(fmt_loc(site), [])]

    def explore(self):
        tr = self.trace
        seeds = []  # (loc, reason)
        for vec, name in ((0xFFFA, "nmi"), (0xFFFC, "reset"), (0xFFFE, "irq")):
            off = self.nes.mapper.prg_offset(vec)
            addr = self.cart.prg[off] | (self.cart.prg[off + 1] << 8)
            loc = self.resolve((f"b{off // 0x4000}", vec), addr)
            if loc:
                seeds.append((loc, name))
        for kind, locs in tr.get("interrupts", {}).items():
            for s in locs:
                seeds.append((parse_loc(s), kind))
        for region, addrs in tr.get("executed", {}).items():
            for a, n in addrs.items():
                loc = (region, int(a, 16))
                ins = self.decode(loc)
                if ins:
                    ins.traced += n
        for key, why in (("calls", "jsr"), ("indirect_jumps", "jmp_ind"),
                         ("rts_jumps", "rts_trick"), ("rti_jumps", "rti_trick")):
            for site, targets in tr.get(key, {}).items():
                for t in targets:
                    seeds.append((parse_loc(t), why))

        self.entries = defaultdict(set)
        for loc, why in seeds:
            self.entries[loc].add(why)

        dropped = {parse_loc(s) for s in tr.get("dropped_returns", {})}
        self.dropped = dropped
        work = [loc for loc, _ in seeds] + [l for l in self.instrs]
        seen = set()
        while work:
            loc = work.pop()
            if loc in seen:
                continue
            seen.add(loc)
            ins = self.decode(loc)
            if ins is None:
                if loc[0].startswith("b"):
                    self.problems["data_reached"].append(
                        f"{fmt_loc(loc)}: code path runs into a byte that is not a valid instruction")
                continue
            if not ins.traced:
                ins.static = True
            for nxt in self.successors(ins, record=True):
                if nxt not in seen:
                    work.append(nxt)

        # jump tables placed after JSRs whose return address is dropped
        for site in sorted(dropped):
            ins = self.instrs.get(site)
            if not ins or ins.mn != "JSR":
                continue
            entries = self._scan_table(site, ins)
            if not entries:
                continue  # inline data (text, parameters), not a jump table
            self.jump_tables[site] = entries
            for e in entries:
                self.entries[e].add("jump_table")
                if e not in seen:
                    work.append(e)
        while work:  # explore what the tables added
            loc = work.pop()
            if loc in seen:
                continue
            seen.add(loc)
            ins = self.decode(loc)
            if ins is None:
                continue
            if not ins.traced:
                ins.static = True
            for nxt in self.successors(ins, record=True):
                if nxt not in seen:
                    work.append(nxt)

    def _scan_table(self, site, jsr):
        """Words after a table-dispatch JSR. Stops at known code, at the
        first entry target, at an address outside ROM, or after 128."""
        if not site[0].startswith("b"):
            return []  # table in RAM: contents unknown statically
        start = (site[0], (site[1] + 3) & 0xFFFF)
        entries, pos = [], start
        targets = set()
        for _ in range(128):
            if pos[1] & 0x3FFF > 0x3FFE:
                break
            if pos in targets:
                break
            known = self.instrs.get(pos)
            if known is not None and known.traced:
                break
            word = self.rom_byte(pos) | (self.rom_byte(pos, 1) << 8)
            if word < 0x8000:
                break
            tgt = self.resolve(pos, word)
            if tgt is None:
                break
            entries.append(tgt)
            targets.add(tgt)
            pos = (pos[0], pos[1] + 2)
        return entries

    def successors(self, ins, record=False):
        loc, mn = ins.loc, ins.mn
        nxt_addr = (loc[1] + ins.length) & 0xFFFF
        fall = self.resolve(loc, nxt_addr) if loc[0].startswith("b") else (loc[0], nxt_addr)
        out = []
        if mn in BRANCHES:
            out.append(fall)
            out += self._targets(ins, record)
        elif mn == "JMP":
            if ins.mode == ABS:
                out += self._targets(ins, record)
            else:
                out += self._site_targets("indirect_jumps", loc)
        elif mn == "JSR":
            out += self._targets(ins, record)
            if loc not in self.dropped:
                out.append(fall)
        elif mn == "RTS":
            out += self._site_targets("rts_jumps", loc)
        elif mn == "RTI":
            out += self._site_targets("rti_jumps", loc)
        elif mn == "BRK":
            pass
        else:
            out.append(fall)
        return [o for o in out if o is not None]

    def _targets(self, ins, record):
        t = self.resolve(ins.loc, ins.target())
        traced = []
        if ins.mn == "JSR":
            traced = self._site_targets("calls", ins.loc)
        elif ins.mn == "JMP":
            traced = []
        out = set(traced)
        if t is not None:
            out.add(t)
        elif not traced and record:
            self.unresolved.append((ins.loc, ins.target(), f"{ins.mn} into a switched bank"))
        return sorted(out)

    # -- functions ----------------------------------------------------------
    def build_functions(self):
        entries = {l for l, why in self.entries.items() if l in self.instrs}
        for site, ins in self.instrs.items():
            if ins.mn == "JSR":
                for t in self._call_targets(ins):
                    if t in self.instrs:
                        entries.add(t)
                        self.entries[t].add("jsr")
        self.callers = defaultdict(set)
        for site, ins in self.instrs.items():
            if ins.mn == "JSR":
                for t in self._call_targets(ins):
                    self.callers[t].add(site)
        for e in entries:
            body, work = set(), [e]
            while work:
                l = work.pop()
                if l in body or l not in self.instrs:
                    continue
                body.add(l)
                ins = self.instrs[l]
                for s in self.successors(ins):
                    if ins.mn == "JSR" and s in self._call_targets(ins):
                        continue  # do not follow into the callee
                    work.append(s)
            self.functions[e] = body
            self.func_kind[e] = self.entries[e]
        self.member_of = defaultdict(set)
        for e, body in self.functions.items():
            for l in body:
                self.member_of[l].add(e)

    def _call_targets(self, ins):
        traced = self._site_targets("calls", ins.loc)
        t = self.resolve(ins.loc, ins.operand)
        out = set(traced)
        if t is not None:
            out.add(t)
        return out

    # -- flag liveness -----------------------------------------------------
    def liveness(self):
        live_in = {l: 0 for l in self.instrs}
        live_out = {l: 0 for l in self.instrs}
        ret_live = {e: 0 for e in self.functions}
        changed = True
        rounds = 0
        while changed:
            changed = False
            rounds += 1
            # what each function's RTS must preserve: what is live after each call
            for e in self.functions:
                callers = self.callers.get(e, ())
                if not callers:
                    ret_live[e] = ALL
                    continue
                m = 0
                for c in callers:
                    ins = self.instrs[c]
                    fall = self.resolve(c, (c[1] + 3) & 0xFFFF)
                    if c in self.dropped:
                        # returns to whoever called the function holding the table
                        owners = self.member_of.get(c)
                        if not owners:
                            m |= ALL
                        for f in owners or ():
                            m |= ret_live.get(f, ALL)
                    elif fall in live_in:
                        m |= live_in[fall]
                    else:
                        m |= ALL
                ret_live[e] = m
            for l in sorted(self.instrs, reverse=True):
                ins = self.instrs[l]
                mn = ins.mn
                if mn == "RTS":
                    if self._site_targets("rts_jumps", l):
                        out = 0
                        for t in self._site_targets("rts_jumps", l):
                            out |= live_in.get(t, ALL)
                    else:
                        out = 0
                        owners = self.member_of.get(l, set())
                        # functions only reached by jumps return through the
                        # function that jumped to them, which is also an owner
                        called = [e for e in owners if self.callers.get(e)]
                        if not called:
                            out = ALL
                        for e in called:
                            out |= ret_live.get(e, ALL)
                elif mn == "RTI" or mn == "BRK":
                    out = 0
                elif mn == "JMP" and ins.mode == IND:
                    ts = self._site_targets("indirect_jumps", l)
                    out = ALL if not ts else 0
                    for t in ts:
                        out |= live_in.get(t, ALL)
                elif mn == "JSR":
                    out = 0
                    for t in self._call_targets(ins):
                        out |= live_in.get(t, ALL)
                    if l not in self.dropped:
                        fall = self.resolve(l, (l[1] + 3) & 0xFFFF) if l[0].startswith("b") else None
                        out |= live_in.get(fall, ALL)
                else:
                    out = 0
                    succ = self.successors(ins)
                    if not succ:
                        out = ALL
                    for s in succ:
                        out |= live_in.get(s, ALL)
                new_in = USES.get(mn, 0) | (out & ~DEFS.get(mn, 0))
                if out != live_out[l] or new_in != live_in[l]:
                    live_out[l] = out
                    live_in[l] = new_in
                    changed = True
            if rounds > 200:
                break
        self.live_out = live_out
        self.live_in = live_in
        self.liveness_rounds = rounds

    # -- problem detectors -------------------------------------------------
    def detect(self):
        tr = self.trace
        P = self.problems
        for s, t in tr.get("rts_jumps", {}).items():
            P["rts_trick"].append(f"{s}: RTS used as a jump, to {', '.join(t)}")
        for s, t in tr.get("rti_jumps", {}).items():
            P["rti_trick"].append(f"{s}: RTI does not return to the interrupted code ({', '.join(t)})")
        for s, n in tr.get("dropped_returns", {}).items():
            ins = self.instrs.get(parse_loc(s))
            tgt = self.resolve(ins.loc, ins.operand) if ins and ins.mn == "JSR" else None
            ent = self.jump_tables.get(parse_loc(s))
            what = (f"jump table of {len(ent)} entries follows (estimated)" if ent
                    else "inline data follows (text or parameters), not addresses")
            P["dropped_return"].append(
                f"{s}: JSR {fmt_loc(tgt) if tgt else '?'} never returns here; {what}")
        for s, kinds in tr.get("stack_sites", {}).items():
            P["stack_pointer"].append(f"{s}: {'/'.join(k.upper() for k in kinds)}")
        for s, t in tr.get("indirect_jumps", {}).items():
            P["indirect_jump"].append(f"{s}: JMP () to {len(t)} known target(s)")
        for loc, addr, why in self.unresolved:
            P["unresolved"].append(f"{fmt_loc(loc)}: {why} (${addr:04X}); needs trace coverage or a hint")
        for s, regs in tr.get("mem_regions", {}).items():
            regs = set(regs)
            if len(regs) > 1 or regs & {"ppu", "apu", "exp"}:
                P["pointer_regions"].append(f"{s}: indexed/indirect access reaches {', '.join(sorted(regs))}")
        changed = set(tr.get("ram_code_changed", []))
        for run in self._ram_runs():
            first, raw = run
            src = self._find_in_rom(raw)
            msg = f"{fmt_loc(first)}: {len(raw)} bytes of code run from RAM"
            msg += f", copied from {src}" if src else ", source not found in ROM"
            if any(fmt_loc((first[0], first[1] + i)) in changed for i in range(len(raw))):
                msg += "; CHANGES while the game runs (self-modifying)"
            P["ram_code"].append(msg)
        self._overlaps()
        self._polls()
        static = sum(1 for i in self.instrs.values() if i.static and i.loc[0].startswith("b"))
        if static:
            P["static_only"].append(
                f"{static} instructions were found by following branches but never ran "
                f"in the traces; they get translated, but more play would confirm them")

    def _ram_runs(self):
        locs = sorted(l for l in self.instrs if not l[0].startswith("b"))
        runs, cur, raw = [], None, b""
        for l in locs:
            ins = self.instrs[l]
            if cur and cur[0] == l[0] and cur[1] + len(raw) == l[1]:
                raw += ins.raw
            else:
                if cur:
                    runs.append((cur, raw))
                cur, raw = l, ins.raw
        if cur:
            runs.append((cur, raw))
        return runs

    def _find_in_rom(self, raw):
        if len(raw) < 4:
            return None
        i = self.cart.prg.find(raw)
        if i < 0:
            return None
        bank = i // 0x4000
        win = 0xC000 if self.fixed[0xC000] == bank else 0x8000
        return f"b{bank}:{win + (i & 0x3FFF):04X}"

    def _overlaps(self):
        # RAM code is left out: the same RAM addresses hold different code at
        # different times, so overlaps there say nothing.
        owner = {}
        for l, ins in self.instrs.items():
            if not l[0].startswith("b"):
                continue
            for i in range(1, ins.length):
                owner[(l[0], l[1] + i)] = l
        for l in sorted(self.instrs):
            if l in owner and l[0].startswith("b"):
                o = self.instrs[owner[l]]
                self.problems["overlap"].append(
                    f"{fmt_loc(l)} starts inside {fmt_loc(o.loc)} ({o.text()}): "
                    f"overlapping instructions, often a BIT used to skip bytes")

    def _polls(self):
        self.sprite0_polls, self.vblank_waits = [], []
        for l, ins in self.instrs.items():
            if ins.mn not in ("BIT", "LDA") or ins.mode != ABS or ins.operand != 0x2002:
                continue
            nxt = self.instrs.get((l[0], l[1] + 3))
            if nxt and nxt.mn in BRANCHES:
                tgt = self.resolve(nxt.loc, nxt.target())
                if tgt and tgt[0] == l[0] and l[1] - 8 <= tgt[1] <= l[1]:
                    if nxt.mn in ("BVC", "BVS"):
                        self.sprite0_polls.append(l)
                        self.problems["sprite0_poll"].append(
                            f"{fmt_loc(l)}: busy-waits on sprite 0 hit; needs a timer split on the ST")
                    elif nxt.mn in ("BPL", "BMI"):
                        self.vblank_waits.append(l)
                        self.problems["vblank_wait"].append(
                            f"{fmt_loc(l)}: busy-waits on the vblank flag; hook to the ST VBL")

    # -- summary -----------------------------------------------------------
    def run(self):
        self.explore()
        self.build_functions()
        self.liveness()
        self.detect()
        return self

    def flag_stats(self):
        total = needed = 0
        for l, ins in self.instrs.items():
            d = DEFS.get(ins.mn, 0)
            if ins.mn in ("PLP", "RTI"):
                continue
            total += bin(d).count("1")
            needed += bin(d & self.live_out.get(l, ALL)).count("1")
        return needed, total

    def bank_stats(self):
        out = {}
        for b in range(self.banks):
            region = f"b{b}"
            code_bytes = traced_bytes = 0
            covered = set()
            for l, ins in self.instrs.items():
                if l[0] != region:
                    continue
                for i in range(ins.length):
                    covered.add((l[1] + i) & 0x3FFF)
                code_bytes += ins.length
                if ins.traced:
                    traced_bytes += ins.length
            table_bytes = sum(2 * len(e) for s, e in self.jump_tables.items() if s[0] == region)
            out[region] = {"code_bytes": len(covered), "traced_bytes": traced_bytes,
                           "table_bytes": table_bytes,
                           "other_bytes": 0x4000 - len(covered) - table_bytes}
        return out

    def to_json(self):
        instrs = {}
        for l in sorted(self.instrs):
            ins = self.instrs[l]
            instrs[fmt_loc(l)] = {
                "op": ins.raw.hex().upper(),
                "asm": ins.text(),
                "src": "traced" if ins.traced else "static",
                "count": ins.traced,
                "live_out": flags_str(self.live_out.get(l, ALL)),
                "func": sorted(fmt_loc(e) for e in self.member_of.get(l, ())),
            }
        funcs = {}
        for e in sorted(self.functions):
            body = self.functions[e]
            funcs[fmt_loc(e)] = {
                "entered_by": sorted(self.func_kind[e]),
                "instructions": len(body),
                "bytes": sum(self.instrs[l].length for l in body),
                "count": sum(self.instrs[l].traced for l in body),
                "callers": sorted(fmt_loc(c) for c in self.callers.get(e, ())),
            }
        needed, total = self.flag_stats()
        return {
            "format": "nes2st-codemap",
            "version": 1,
            "rom": {"sha1": self.cart.sha1, "mapper": self.cart.mapper,
                    "prg_banks_16k": self.banks},
            "fixed_windows": {f"{k:04X}": (f"b{v}" if v is not None else None)
                              for k, v in self.fixed.items()},
            "banks": self.bank_stats(),
            "flags": {"needed": needed, "total": total},
            "functions": funcs,
            "jump_tables": {fmt_loc(s): [fmt_loc(e) for e in v]
                            for s, v in sorted(self.jump_tables.items())},
            "sprite0_polls": [fmt_loc(l) for l in sorted(self.sprite0_polls)],
            "vblank_waits": [fmt_loc(l) for l in sorted(self.vblank_waits)],
            "problems": {k: v for k, v in sorted(self.problems.items())},
            "instructions": instrs,
        }
