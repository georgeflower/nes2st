"""Builds a code map from a ROM plus one or more traces.

Locations are (region, addr) tuples internally, written "b3:C000" in JSON
and "b3_C000" as labels. region is "b<N>" (PRG bank N in the mapper's switching unit: 16 KB, or 8 KB
for MMC2/MMC3), "ram" or "wram".
"""

from collections import defaultdict

from tools.tracer.cpu6502 import (TABLE, MODE_LEN, MODE_NAME, IMP, ACC, IMM,
                                  ZP, ZPX, ZPY, ABS, ABSX, ABSY, IND, INDX,
                                  INDY, REL)
from tools.tracer.nes import NES
from tools.progress import Log

from .banks import ANY, BankFlow, fmt_banks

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
    def __init__(self, rom_bytes, trace, region="pal", log=None):
        self.log = log or Log(quiet=True)
        self.nes = NES(rom_bytes, region=region)
        self.cart = self.nes.cart
        if trace and trace["rom"]["sha1"] != self.cart.sha1:
            raise ValueError("trace is from a different ROM")
        self.trace = trace or {}
        self.U = self.nes.mapper.bank_size          # bank unit, 16 or 8 KB
        self.banks = len(self.cart.prg) // self.U
        self.instrs = {}           # loc -> Instr
        self.problems = defaultdict(list)
        self.unresolved = []       # (site, target addr, why)
        self.jump_tables = {}      # JSR site loc -> list of entry locs
        self.functions = {}        # entry loc -> set of instr locs
        self.func_kind = {}        # entry loc -> set of reasons
        self.live_out = {}
        self.switch_routines = set()
        self.bank_inference_ok = False
        self.inferred = []         # (site, target loc) resolved from LDA #n / JSR switch
        self.bank_check = (0, 0, [])  # agree, disagree, examples
        self.idle_loops = []
        self.power_on_bank = self.nes.mapper.prg_offset(0x8000) // self.U
        self.site_banks = {}       # site -> target locs worked out from the bank in effect
        self.bank_choice = {}      # site -> banks it can be called under (runtime choice)
        self.bank_states = {}      # fixed-bank/RAM loc -> set of banks mapped at $8000
        self.flow_check = (0, 0, [])
        self.effect_resolved = []  # (site, target loc)
        self.dropped_banks = {}    # site -> banks left out because the target is not code there
        self.dropped = set()
        self.droppers = set()
        self.dropped_static = []
        self._no_table = set()
        self._window_banks()
        fw = ", ".join(f"${k:04X} = {('b%d' % v) if v is not None else 'switched'}"
                       for k, v in self.fixed.items())
        self.log.info(f"Bank windows: {fw}")

    # -- banking -----------------------------------------------------------
    def _window_banks(self):
        """Which bank sits in each window (16 or 8 KB) for good (None =
        switched)."""
        m = self.cart.mapper
        last = self.banks - 1
        self.pair32 = m in (7, 66)  # 32 KB switching: both 16 KB windows switched
        fixed = {0x8000: None, 0xC000: None}
        if m in (0, 3):
            fixed = {0x8000: 0, 0xC000: min(1, last)}
        elif m in (2, 71):
            fixed[0xC000] = last
        elif m == 1:
            fixed[0xC000] = last  # MMC1 mode 3, the usual power-on setup
        elif m == 9:              # MMC2: $8000 switched, the last three at $A000
            fixed = {0x8000: None, 0xA000: last - 2, 0xC000: last - 1, 0xE000: last}
        elif m in (4, 165):       # MMC3, mode 0: $8000 and $A000 switched
            fixed = {0x8000: None, 0xA000: None, 0xC000: last - 1, 0xE000: last}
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
        self.switched = [w for w, b in sorted(fixed.items()) if b is None]
        # the fixed windows from the last switched one up: one run of PRG
        # (fixed_start = its CPU address, fixed_off = its PRG offset)
        # ($8000 itself always goes through the bank pointer, fixed or not)
        top = max(self.switched + [0x8000]) + self.U
        self.fixed_start = top
        self.fixed_off = (fixed[top] * self.U) if top < 0x10000 and fixed[top] is not None else 0
        for w in range(top, 0x10000, self.U):
            if fixed.get(w) is None or fixed[w] * self.U != self.fixed_off + (w - top):
                self.fixed_start = None     # (not one run of PRG: not supported)

    def win_of(self, addr):
        """The window (its CPU address) addr is in."""
        return 0x8000 + ((addr - 0x8000) // self.U) * self.U

    def is_switched(self, addr):
        return addr >= 0x8000 and self.fixed[self.win_of(addr)] is None

    def resolve(self, src, addr):
        """Location for a CPU address seen from code at src, or None."""
        if addr < 0x2000:
            return ("ram", addr & 0x7FF)
        if 0x6000 <= addr < 0x8000:
            return ("wram", addr)
        if addr < 0x8000:
            return None
        win = self.win_of(addr)
        if src[0].startswith("b"):
            sb = int(src[0][1:])
            if self.win_of(src[1]) == win:
                return (src[0], addr)
            if self.fixed[win] is not None:
                return (f"b{self.fixed[win]}", addr)
            if self.pair32:
                return (f"b{sb ^ 1}", addr)
            return None
        if self.fixed[win] is not None:
            return (f"b{self.fixed[win]}", addr)
        return None

    def _pulls_return(self, entry):
        """Does the routine at entry (from what its code says, no trace
        needed) pull its caller's return address off the stack: PLAs with
        nothing of its own pushed? Then its callers keep the return address
        on both stacks, and the PLA that takes the whole address off takes
        the 68000 one off too (self.pull_pops: PLA location -> frames)."""
        if entry in self.droppers:
            return False            # (the traces say how: that wins)
        e = self.instrs.get(entry)
        if e is not None and e.traced:
            return False            # (it ran, and never took a caller's address: trust that)
        cache = self.__dict__.setdefault("_pull_cache", {})
        if entry in cache:
            return cache[entry]
        pops = {}
        work, seen = [(entry, 0)], set()
        while work and len(seen) < 300:
            loc, depth = work.pop()
            if loc is None or (loc, depth) in seen:
                continue
            seen.add((loc, depth))
            ins = self.decode(loc, keep=False)
            if ins is None:
                continue
            mn = ins.mn
            if mn in ("PLA", "PLP"):
                depth -= 1
                if depth < 0 and depth % 2 == 0:
                    pops[loc] = -depth // 2     # a whole return address gone
            elif mn in ("PHA", "PHP"):
                if depth < 0:
                    pops = {}           # puts something back: passing arguments, not this
                    break
                depth += 1
            elif mn in ("RTS", "RTI", "BRK", "TXS", "TSX") or (mn == "JMP" and ins.mode != ABS):
                continue
            if depth > 8 or depth < -4:
                continue
            nxt = self.resolve(loc, (loc[1] + ins.length) & 0xFFFF) if loc[0].startswith("b") \
                else (loc[0], (loc[1] + ins.length) & 0xFFFF)
            if mn == "JMP":
                continue            # (not into other routines: shared helpers stay as traced)
            if mn in BRANCHES:
                work.append((self.resolve(loc, ins.target()) if loc[0].startswith("b")
                             else (loc[0], ins.target()), depth))
            work.append((nxt, depth))
        found = bool(pops)
        cache[entry] = found
        if found:
            pp = self.__dict__.setdefault("pull_pops", {})
            for l, n in pops.items():
                pp[l] = max(pp.get(l, 0), n)
            self.__dict__.setdefault("pullers", set()).add(entry)
        return found

    def _bytes_at(self, loc, n):
        return bytes(self.rom_byte(loc, i) for i in range(n))

    def rom_byte(self, loc, i=0):
        bank = int(loc[0][1:])
        off = bank * self.U + ((loc[1] + i) & (self.U - 1))
        return self.cart.prg[off]

    # -- decoding ----------------------------------------------------------
    def decode(self, loc, keep=True):
        """The instruction at loc (keep: and count it as code from now on)."""
        if loc in self.instrs:
            return self.instrs[loc]
        if loc[0].startswith("b"):
            op = self.rom_byte(loc)
            if TABLE[op] is None:
                return None
            n = MODE_LEN[TABLE[op][1]]
            if (loc[1] & (self.U - 1)) + n > self.U:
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
        if keep:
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
            loc = self.resolve((f"b{off // self.U}", vec), addr)
            if loc:
                seeds.append((loc, name))
        for kind, locs in tr.get("interrupts", {}).items():
            for s in locs:
                seeds.append((parse_loc(s), kind))
        n_sites = sum(len(a) for a in tr.get("executed", {}).values())
        self.log.info(f"Decoding {n_sites} instructions that ran in the traces")
        for region, addrs in tr.get("executed", {}).items():
            for a, n in addrs.items():
                loc = (region, int(a, 16))
                ins = self.decode(loc)
                if ins:
                    ins.traced += n
        self._find_switch_routines()
        for key, why in (("calls", "jsr"), ("indirect_jumps", "jmp_ind"),
                         ("rts_jumps", "rts_trick"), ("rti_jumps", "rti_trick")):
            for site, targets in tr.get(key, {}).items():
                for t in targets:
                    seeds.append((parse_loc(t), why))

        self.entries = defaultdict(set)
        for loc, why in seeds:
            self.entries[loc].add(why)

        dropped = {parse_loc(s) for s in tr.get("dropped_returns", {})}
        # a task switch: the JSR's frame is left on a stack the game leaves
        # (TXS), and an RTS on that stack later goes back after the JSR
        resumed = {t for ts in tr.get("rts_jumps", {}).values() for t in ts}
        self.task_switch = False
        for s, n in tr.get("txs_dropped", {}).items():
            site = parse_loc(s)
            if f"{site[0]}:{(site[1] + 3) & 0xFFFF:04X}" in resumed:
                dropped.add(site)
                self.task_switch = True
        if tr.get("int_dropped"):
            # the interrupt handler throws the interrupted code's stack away
            # (TXS) and never returns: it restarts the main loop
            self.task_switch = True
            self.log.info("The NMI handler restarts the main loop (TXS, no RTI): "
                          "calls and returns go through the NES stack")
        self.dropped = dropped
        # routines that throw their caller's return address away (jump-table
        # helpers): every call to them does, also the calls no trace ran
        self.droppers = set()
        for site in dropped:
            ins = self.decode(site)
            if ins is not None and ins.mn == "JSR":
                self.droppers |= set(self._site_targets("calls", site))
                t = self.resolve(site, ins.target())
                if t is not None:
                    self.droppers.add(t)
        # the same routine at the same address in the other banks (games that
        # switch 32 KB keep a copy of their far-call helpers in every bank)
        for d in list(self.droppers):
            if d[0].startswith("b") and self.is_switched(d[1]):
                n = max(1, min(24, 0xFFFA - d[1])) if d[1] < 0xFFFA else 1   # (not the vectors)
                here = self._bytes_at(d, n)
                for b in range(self.banks):
                    if b != int(d[0][1:]) and self.win_of(d[1]) == self.win_of(d[1]) \
                            and self._bytes_at((f"b{b}", d[1]), n) == here:
                        self.droppers.add((f"b{b}", d[1]))
        self.dropped_static = []
        self._no_table = set()
        work = [loc for loc, _ in seeds] + [l for l in self.instrs]
        seen = set()
        self.log.info("Following branches, jumps and calls to find code that did not run")
        steps = 0
        while work:
            loc = work.pop()
            if loc in seen:
                continue
            seen.add(loc)
            steps += 1
            if steps % 500 == 0:
                self.log.status(f"exploring: {len(self.instrs)} instructions found, "
                                f"{len(work)} paths queued")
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

        self.log.end_status()
        n_static = sum(1 for i in self.instrs.values() if not i.traced)
        self.log.info(f"Found {len(self.instrs)} instructions ({n_static} never ran)")

        # jump tables placed after JSRs whose return address is dropped
        self.log.info(f"Reading inline data after {len(dropped)} JSRs that never return"
                      + (f" ({len(self.dropped_static)} found by their target, not traced)"
                         if self.dropped_static else ""))
        for site in sorted(dropped):
            ins = self.instrs.get(site)
            if not ins or ins.mn != "JSR":
                continue
            entries = self._scan_table(site, ins)
            if not entries:
                continue  # inline data (text, parameters), not a jump table
            self.jump_tables[site] = entries
            for e in entries:
                if e[0] == "?":
                    continue  # bank unknown: nothing to explore
                self.entries[e].add("jump_table")
                if e not in seen:
                    work.append(e)
        while work or (work := self._new_tables(seen)):  # explore what the tables added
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
        self._seen = seen
        n_entries = sum(len(e) for e in self.jump_tables.values())
        self.log.info(f"{len(self.jump_tables)} jump tables with {n_entries} entries; "
                      f"{len(self.instrs)} instructions in total")
        if self.inferred:
            self.log.info(f"Worked out the bank for {len(self.inferred)} calls/jumps "
                          f"from the bank-switch call before them")
        if self.unresolved:
            self.log.info(f"{len(self.unresolved)} calls/jumps into a switched bank "
                          f"not known yet")

    def _walk(self, work):
        """Explore from more starting points (after the bank flow found some)."""
        seen = self._seen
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
            if not work:
                work += self._new_tables(seen)

    def _new_tables(self, seen):
        """Jump tables after calls found to drop their return address while
        exploring (calls to a known jump-table helper that no trace ran)."""
        out = []
        for site in self.dropped_static:
            if site in self.jump_tables or site in self._no_table:
                continue
            ins = self.instrs.get(site)
            entries = self._scan_table(site, ins) if ins else None
            if not entries:
                self._no_table.add(site)
                continue
            self.jump_tables[site] = entries
            for e in entries:
                if e[0] != "?":
                    self.entries[e].add("jump_table")
                    if e not in seen:
                        out.append(e)
        return out

    # -- bank in effect ------------------------------------------------------
    def bank_flow(self):
        """Work out the bank mapped at $8000 in fixed-bank code and use it
        for calls, jumps and table entries into $8000-$BFFF. Returns new
        code locations to explore."""
        flow = BankFlow(self)
        if not flow.applicable():
            return []
        if self.trace.get("mapped"):
            plain = flow.run(use_trace=False)
            self.flow_check = flow.check(plain)
            agree, disagree, bad = self.flow_check
            if getattr(self, "_flow_logged", False):
                pass
            elif disagree:
                self.log.info(f"Bank in effect: disagrees with the traces at {disagree} "
                              f"place(s), e.g. {bad[0]}; only trace-backed results used")
            else:
                self.log.info(f"Bank in effect: checked against {agree} traced calls/jumps, "
                              f"all agree")
            self._flow_logged = True
        st = flow.run(use_trace=True)
        self.bank_states = st
        trust_flow = self.flow_check[1] == 0
        new = []

        def usable(loc):
            banks = st.get(loc, set())
            if not banks or ANY in banks:
                return None
            if not trust_flow:
                seen = {int(b[1:]) for b in self.trace.get("mapped", {}).get(fmt_loc(loc), [])}
                if not seen or seen != banks:
                    return None
            return banks

        # calls and jumps with no known bank
        still = []
        for site, addr, why in self.unresolved:
            banks = usable(site) if flow.free(site) else None
            if banks is not None and len(banks) > 1:
                # several banks reach here; keep those where the target is code
                keep = {b for b in banks if self._plausible_code((f"b{b}", addr))}
                dropped = banks - keep
                if dropped:
                    self.dropped_banks[site] = sorted(dropped)
                banks = keep or None
            if banks is None:
                still.append((site, addr, why))
                continue
            locs = [(f"b{b}", addr) for b in sorted(banks)]
            self.site_banks[site] = locs
            if len(banks) > 1:
                self.bank_choice[site] = sorted(banks)
            else:
                self.effect_resolved.append((site, locs[0]))
            new += locs
        self.unresolved = still
        # table entries with no known bank
        for site, ents in self.jump_tables.items():
            if not any(e[0] == "?" for e in ents):
                continue
            banks = usable(site) if flow.free(site) else None
            if banks is None or len(banks) != 1:
                if banks:
                    self.bank_choice[site] = sorted(banks)
                continue
            b = next(iter(banks))
            for i, e in enumerate(ents):
                if e[0] == "?":
                    ents[i] = (f"b{b}", e[1])
                    self.entries[ents[i]].add("jump_table")
                    new.append(ents[i])
        return [l for l in new if l not in self._seen]

    def _plausible_code(self, loc, limit=64):
        """True if loc ran in the traces, or every path from it decodes
        cleanly for `limit` instructions: no invalid byte, no BRK, no
        unofficial opcode. Used to drop banks where the target is data."""
        ins = self.instrs.get(loc)
        if ins is not None and ins.traced:
            return True
        work, seen = [loc], set()
        while work and len(seen) < limit:
            l = work.pop()
            if l in seen or not l[0].startswith("b"):
                continue
            seen.add(l)
            i = self._peek(l)
            if i is None or i.mn == "BRK" or (i.mn == "NOP" and i.opcode != 0xEA):
                return False
            if i.traced:
                continue  # joins code that is known to run
            nxt = (l[0], l[1] + i.length)
            if i.mn in BRANCHES:
                t = self.resolve(l, i.target())
                work += [nxt] + ([t] if t and t[0] == l[0] else [])
            elif i.mn in ("RTS", "RTI"):
                continue
            elif i.mn == "JMP":
                t = self.resolve(l, i.target()) if i.mode == ABS else None
                if t and t[0] == l[0]:
                    work.append(t)
            else:
                work.append(nxt)
        return True

    def _scan_table(self, site, jsr):
        """Words after a table-dispatch JSR. Stops at known code, at the
        first entry target, at an address outside ROM, or after 256.
        An entry into a switched bank takes its bank from the traces when
        the traces jumped to that address; otherwise it is kept as
        ("?", addr): bank unknown."""
        if not site[0].startswith("b"):
            return []  # table in RAM: contents unknown statically
        if not hasattr(self, "_ind_by_addr"):
            self._ind_by_addr = defaultdict(set)
            for tg in self.trace.get("indirect_jumps", {}).values():
                for t in tg:
                    t = parse_loc(t)
                    self._ind_by_addr[t[1]].add(t)
        start = (site[0], (site[1] + 3) & 0xFFFF)
        entries, pos = [], start
        targets = set()
        for _ in range(256):
            if pos[1] & (self.U - 1) > self.U - 2:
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
                seen_there = self._ind_by_addr.get(word, set())
                tgt = next(iter(seen_there)) if len(seen_there) == 1 else ("?", word)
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
            ts = self._targets(ins, record)
            out += ts
            if loc not in self.dropped and any(t in self.droppers or self._pulls_return(t)
                                               for t in ts):
                self.dropped.add(loc)
                self.dropped_static.append(loc)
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
        if ins.loc in self.site_banks:
            return sorted(set(self.site_banks[ins.loc])
                          | set(self._site_targets("calls", ins.loc) if ins.mn == "JSR" else ()))
        t = self.resolve(ins.loc, ins.target())
        traced = []
        if ins.mn == "JSR":
            traced = self._site_targets("calls", ins.loc)
        elif ins.mn == "JMP":
            traced = []
        out = set(traced)
        if t is None and not traced and self.bank_inference_ok:
            bank = self._infer_bank(ins)
            if bank is not None:
                t = (f"b{bank}", ins.target())
                if record:
                    self.inferred.append((ins.loc, t))
        if t is not None:
            out.add(t)
        elif not traced and record:
            self.unresolved.append((ins.loc, ins.target(), f"{ins.mn} into a switched bank"))
        return sorted(out)

    # -- bank-switch inference ---------------------------------------------
    def _peek(self, loc):
        """Decode without adding to the code map."""
        if loc in self.instrs:
            return self.instrs[loc]
        if not loc[0].startswith("b") or loc[1] < 0x8000:
            return None
        op = self.rom_byte(loc)
        if TABLE[op] is None:
            return None
        n = MODE_LEN[TABLE[op][1]]
        if (loc[1] & (self.U - 1)) + n > self.U:
            return None
        return Instr(loc, bytes(self.rom_byte(loc, i) for i in range(n)))

    def _prev_instr(self, loc):
        """The instruction just before loc, if one ends exactly there."""
        for k in (3, 2, 1):
            cand = (loc[0], loc[1] - k)
            if cand in self.instrs and self.instrs[cand].length == k:
                return self.instrs[cand]
        for k in (3, 2, 1):
            cand = (loc[0], loc[1] - k)
            if (cand[1] & (self.U - 1)) > (loc[1] & (self.U - 1)):
                continue  # crossed the start of the bank
            i = self._peek(cand)
            if i is not None and i.length == k:
                return i
        return None

    def _find_switch_routines(self):
        """Routines that write the PRG bank register (from the traces)."""
        m = self.cart.mapper
        writers = set()
        for s, vals in self.trace.get("bank_writes", {}).items():
            regs = {v.split("=")[0] for v in vals}
            if m == 1 and not any(int(r, 16) >= 0xE000 for r in regs):
                continue  # MMC1: only $E000-$FFFF selects PRG banks
            if m in (0, 3):
                continue  # no PRG switching
            writers.add(parse_loc(s))
        if not writers:
            self.bank_inference_ok = False
            return
        for site, targets in self.trace.get("calls", {}).items():
            for t in targets:
                t = parse_loc(t)
                if t in self.switch_routines:
                    continue
                # walk the routine's straight-line code up to its RTS
                loc = t
                for _ in range(64):
                    ins = self.instrs.get(loc) or self._peek(loc)
                    if ins is None:
                        break
                    if loc in writers:
                        self.switch_routines.add(t)
                        break
                    if ins.mn in ("RTS", "RTI", "JMP", "BRK"):
                        break
                    loc = (loc[0], loc[1] + ins.length)
        if self.switch_routines:
            names = ", ".join(fmt_loc(r) for r in sorted(self.switch_routines))
            self.log.info(f"Bank-switch routine(s): {names}")
        self.bank_inference_ok = bool(self.switch_routines)
        self._check_bank_inference()

    def _infer_bank(self, ins):
        """Bank number from 'LDA #n / JSR switch' before this instruction,
        looking back over straight-line code. Calls into banked code are
        assumed to leave the bank alone (the traces check that); a call to
        another fixed-bank routine stops the search."""
        loc = ins.loc
        for _ in range(16):
            prev = self._prev_instr(loc)
            if prev is None:
                return None
            if prev.mn == "JSR":
                t = self.resolve(prev.loc, prev.operand)
                if t in self.switch_routines:
                    lda = self._prev_instr(prev.loc)
                    if lda is not None and lda.mn == "LDA" and lda.mode == IMM:
                        return lda.operand % self.banks
                    return None
                if not self.is_switched(prev.operand):
                    # a fixed-bank routine may switch banks itself; the
                    # bank-in-effect pass handles what comes after it
                    return None
            elif prev.mn in ("JMP", "RTS", "RTI", "BRK"):
                return None
            elif prev.mn.startswith("ST") and prev.mode == ABS and prev.operand >= 0x8000:
                return None  # writes the mapper directly
            loc = prev.loc
        return None

    def _check_bank_inference(self):
        """Try the inference on calls the traces saw and compare."""
        agree = disagree = 0
        bad = []
        for site, targets in self.trace.get("calls", {}).items():
            site = parse_loc(site)
            ins = self.instrs.get(site)
            if ins is None or len(targets) != 1 or not site[0].startswith("b"):
                continue
            if not self.is_switched(ins.operand):
                continue
            if self.win_of(site[1]) == self.win_of(ins.operand):
                continue  # same window as the caller
            bank = self._infer_bank(ins)
            if bank is None:
                continue
            if f"b{bank}" == targets[0].split(":")[0]:
                agree += 1
            else:
                disagree += 1
                bad.append(f"{fmt_loc(site)}: worked out b{bank}, trace says {targets[0]}")
        self.bank_check = (agree, disagree, bad)
        if disagree:
            self.bank_inference_ok = False
            self.problems["banking"].append(
                f"Bank inference turned off: it disagreed with the traces {disagree} time(s), "
                f"e.g. {bad[0]}")
            self.log.info(f"Bank inference disagrees with the traces ({disagree}x); not used")
        else:
            self.log.info(f"Bank inference checked against {agree} traced calls: all agree")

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
        self.log.info(f"Building {len(entries)} functions")
        prog = self.log.progress(len(entries), "functions")
        for n, e in enumerate(entries):
            prog.update(n)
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
        prog.done()
        self.member_of = defaultdict(set)
        for e, body in self.functions.items():
            for l in body:
                self.member_of[l].add(e)

    def _call_targets(self, ins):
        return set(self._targets(ins, record=False))

    # -- flag liveness -----------------------------------------------------
    def liveness(self):
        live_in = {l: 0 for l in self.instrs}
        live_out = {l: 0 for l in self.instrs}
        ret_live = {e: 0 for e in self.functions}
        changed = True
        rounds = 0
        self.log.info(f"Working out which flags are needed ({len(self.instrs)} instructions)")
        order = sorted(self.instrs, reverse=True)
        while changed:
            changed = False
            rounds += 1
            n_changed = 0
            # what each function's RTS must preserve: what is live after each call
            for e in self.functions:
                callers = self.callers.get(e, ())
                if not callers:
                    # reset never returns and interrupts end with RTI, which
                    # restores the flags; anything else entered by unknown
                    # means could return anywhere
                    kinds = self.func_kind.get(e, set())
                    ret_live[e] = 0 if kinds & {"reset", "nmi", "irq"} else ALL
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
            for l in order:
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
                    n_changed += 1
            self.log.status(f"flags: pass {rounds}, {n_changed} instructions changed")
            if rounds > 200:
                self.log.info("Flag analysis did not settle after 200 passes; stopping")
                break
        self.log.end_status()
        self.log.info(f"Flag analysis settled after {rounds} passes")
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
            unknown = [e for e in ent or () if e[0] == "?"]
            if unknown:
                addrs = sorted({e[1] for e in unknown})
                what += (f"; {len(unknown)} of them point into a switched bank and the bank "
                         f"is not known ({', '.join(f'${a:04X}' for a in addrs[:6])}"
                         f"{', ...' if len(addrs) > 6 else ''})")
                if parse_loc(s) in self.bank_choice:
                    what += (f"; this table is reached with "
                             f"{fmt_banks(set(self.bank_choice[parse_loc(s)]))} mapped")
            P["dropped_return"].append(
                f"{s}: JSR {fmt_loc(tgt) if tgt else '?'} never returns here; {what}")
        for s, kinds in tr.get("stack_sites", {}).items():
            P["stack_pointer"].append(f"{s}: {'/'.join(k.upper() for k in kinds)}")
        for s, t in tr.get("indirect_jumps", {}).items():
            P["indirect_jump"].append(f"{s}: JMP () to {len(t)} known target(s)")
        for loc, addr, why in self.unresolved:
            P["unresolved"].append(f"{fmt_loc(loc)}: {why} (${addr:04X}); needs trace coverage or a hint")
        for loc, t in self.inferred:
            ins = self.instrs[loc]
            P["inferred_bank"].append(f"{fmt_loc(loc)}: {ins.text()} goes to {fmt_loc(t)}")
        for loc, t in self.effect_resolved:
            ins = self.instrs[loc]
            P["effect_bank"].append(f"{fmt_loc(loc)}: {ins.text()} goes to {fmt_loc(t)}")
        for loc, banks in sorted(self.bank_choice.items()):
            ins = self.instrs[loc]
            what = ins.text() if ins.mn != "JSR" or loc not in self.jump_tables else \
                f"jump table after {ins.text()}"
            msg = (f"{fmt_loc(loc)}: {what} runs with {fmt_banks(set(banks))} mapped, "
                   f"depending on the caller; the translator picks at run time")
            if loc in self.dropped_banks:
                msg += (f" ({fmt_banks(set(self.dropped_banks[loc]))} left out: the target "
                        f"there is data, not code)")
            P["bank_choice"].append(msg)
        for loc, t in self.effect_resolved:
            if loc in self.dropped_banks:
                P["effect_bank"].append(
                    f"{fmt_loc(loc)}: also reached with {fmt_banks(set(self.dropped_banks[loc]))} "
                    f"mapped, where the target is data, not code; left out")
        for s, regs in tr.get("mem_regions", {}).items():
            regs = set(regs)
            if len(regs) > 1 or regs & {"ppu", "apu", "exp"}:
                P["pointer_regions"].append(f"{s}: indexed/indirect access reaches {', '.join(sorted(regs))}")
        changed = set(tr.get("ram_code_changed", []))
        for run in self._ram_runs():
            first, raw = run
            src = self._find_in_rom(raw)
            msg = f"{fmt_loc(first)}: {len(raw)} bytes of code run from RAM"
            if src:
                msg += f", copied from {src}"
            elif len(raw) < 4:
                msg += " (too short to find where it came from)"
            else:
                msg += ", source not found in ROM"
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
        bank = i // self.U
        wins = [w for w, b in self.fixed.items() if b == bank] or self.switched or [0x8000]
        return f"b{bank}:{wins[0] + (i & (self.U - 1)):04X}"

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

    def self_loops(self):
        """JMPs and branches that jump to themselves (traced): idle loops."""
        out = set()
        for l, ins in self.instrs.items():
            if not ins.traced:
                continue
            if ins.mn in BRANCHES or (ins.mn == "JMP" and ins.mode == ABS):
                tgt = self.resolve(l, ins.target()) if l[0].startswith("b") else (l[0], ins.target())
                if tgt == l:
                    out.add(l)
        return out

    def _polls(self):
        """Busy-wait loops: on sprite 0 hit, on vblank, or on a RAM flag
        that the NMI sets (or a JMP to itself). The instructions in them are
        kept in self.wait_locs so run counts can leave waiting out."""
        self.sprite0_polls, self.vblank_waits, self.idle_loops = [], [], []
        self.wait_locs = set()
        P = self.problems
        for l, ins in sorted(self.instrs.items()):
            # JMP to itself / branch to itself
            if ins.mn in BRANCHES or (ins.mn == "JMP" and ins.mode == ABS):
                tgt = self.resolve(l, ins.target()) if l[0].startswith("b") else (l[0], ins.target())
                if tgt == l and ins.traced:
                    self.idle_loops.append(l)
                    self.wait_locs.add(l)
                    P["idle_loop"].append(
                        f"{fmt_loc(l)}: {ins.text()} jumps to itself; the game idles here "
                        f"and does its work in the NMI. On the ST: wait for the VBL.")
                    continue
            if ins.mn not in ("BIT", "LDA") or ins.mode not in (ABS, ZP):
                continue
            # look for a short loop: load, [AND #mask], branch back to the load
            chain = [ins]
            nxt = self.instrs.get((l[0], l[1] + ins.length))
            mask = None
            if nxt is not None and nxt.mn == "AND" and nxt.mode == IMM:
                mask = nxt.operand
                chain.append(nxt)
                nxt = self.instrs.get((l[0], nxt.loc[1] + nxt.length))
            elif (nxt is not None and nxt.mn == "CMP" and ins.mn == "LDA"
                  and (nxt.mode == IMM or (nxt.mode in (ZP, ABS) and (
                      nxt.operand < 0x2000 or 0x6000 <= nxt.operand < 0x8000)))):
                mask = -1       # compared with a constant or another RAM byte
                chain.append(nxt)
                nxt = self.instrs.get((l[0], nxt.loc[1] + nxt.length))
            if nxt is None or nxt.mn not in BRANCHES:
                continue
            chain.append(nxt)
            tgt = self.resolve(nxt.loc, nxt.target()) if l[0].startswith("b") else (l[0], nxt.target())
            if tgt != l and not (ins.operand == 0x2002 and self._ppu_setup_before(tgt, l)):
                continue
            m = nxt.mn
            if ins.operand == 0x2002 and ins.mode == ABS:
                if mask == -1:
                    continue
                if ins.mn == "BIT" and m in ("BVC", "BVS"):
                    kind = "sprite0"
                elif m == "BMI" or (m == "BNE" and mask == 0x80):
                    continue    # waits for the flag to go: reading it clears it
                elif m == "BPL" and mask in (None, 0x80):
                    kind = "vblank"
                elif m in ("BEQ", "BNE") and mask == 0x40:
                    kind = "sprite0"
                elif m in ("BEQ", "BNE") and mask == 0x80:
                    kind = "vblank"
                else:
                    continue
                if kind == "sprite0":
                    self.sprite0_polls.append(l)
                    P["sprite0_poll"].append(
                        f"{fmt_loc(l)}: busy-waits on sprite 0 hit (split screen); "
                        f"needs a timer split on the ST")
                else:
                    self.vblank_waits.append(l)
                    P["vblank_wait"].append(
                        f"{fmt_loc(l)}: busy-waits on the vblank flag; hook to the ST VBL")
            elif ins.operand < 0x2000 or 0x6000 <= ins.operand < 0x8000:
                self.idle_loops.append(l)
                P["idle_loop"].append(
                    f"{fmt_loc(l)}: waits for ${ins.operand:04X} to change "
                    f"(usually a flag the NMI sets)")
            else:
                continue
            self.wait_locs.update(c.loc for c in chain)

    def _ppu_setup_before(self, start, load):
        """Code from start up to the $2002 load only loads constants and
        writes them to $2000/$2001 (Punch-Out!! does that in its vblank
        wait): going round again changes nothing, so it is a plain wait."""
        if start is None or start[0] != load[0] or not 0 < load[1] - start[1] <= 16:
            return False
        loc = start
        while loc != load:
            i = self.instrs.get(loc)
            if i is None:
                return False
            if i.mn in ("LDA", "LDX", "LDY") and i.mode == IMM:
                pass
            elif i.mn in ("STA", "STX", "STY") and i.mode == ABS and i.operand in (0x2000, 0x2001):
                pass
            else:
                return False
            loc = (loc[0], loc[1] + i.length)
        return True

    # -- summary -----------------------------------------------------------
    def run(self):
        self.explore()
        self.build_functions()
        for rnd in range(6):
            new = self.bank_flow()
            if not new:
                break
            self.log.info(f"Bank in effect gave {len(new)} new places to look for code")
            self._walk(list(new))
            self.build_functions()
        if self.effect_resolved or self.bank_choice:
            self.log.info(f"Bank in effect: {len(self.effect_resolved)} calls/jumps settled, "
                          f"{len(self.bank_choice)} depend on the caller (chosen at run time)")
        self.liveness()
        self.log.info("Checking for things the translator needs help with")
        self.detect()
        n = sum(len(v) for k, v in self.problems.items() if k not in ("static_only", "inferred_bank"))
        self.log.info(f"Done: {n} items to look at in the report")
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
                    covered.add((l[1] + i) & (self.U - 1))
                code_bytes += ins.length
                if ins.traced:
                    traced_bytes += ins.length
            table_bytes = sum(2 * len(e) for s, e in self.jump_tables.items() if s[0] == region)
            out[region] = {"code_bytes": len(covered), "traced_bytes": traced_bytes,
                           "table_bytes": table_bytes,
                           "other_bytes": self.U - len(covered) - table_bytes}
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
            if l in self.bank_states:
                instrs[fmt_loc(l)]["banks"] = fmt_banks(self.bank_states[l])
        funcs = {}
        for e in sorted(self.functions):
            body = self.functions[e]
            # code that belongs to other functions this one jumps into
            # (tail calls, shared tails) is not counted as its own work
            others = set()
            for o in body:
                if o != e and o in self.functions:
                    others |= self.functions[o]
            own = body - others
            funcs[fmt_loc(e)] = {
                "entered_by": sorted(self.func_kind[e]),
                "instructions": len(body),
                "bytes": sum(self.instrs[l].length for l in body),
                "count": sum(self.instrs[l].traced for l in body),
                "busy_count": sum(self.instrs[l].traced for l in own if l not in self.wait_locs),
                "callers": sorted(fmt_loc(c) for c in self.callers.get(e, ())),
            }
        needed, total = self.flag_stats()
        return {
            "format": "nes2st-codemap",
            "version": 1,
            "rom": {"sha1": self.cart.sha1, "mapper": self.cart.mapper,
                    "prg_banks_16k": len(self.cart.prg) // 0x4000,
                    "bank_kb": self.U // 1024, "banks": self.banks},
            "fixed_windows": {f"{k:04X}": (f"b{v}" if v is not None else None)
                              for k, v in self.fixed.items()},
            "banks": self.bank_stats(),
            "flags": {"needed": needed, "total": total},
            "functions": funcs,
            "jump_tables": {fmt_loc(s): [fmt_loc(e) for e in v]
                            for s, v in sorted(self.jump_tables.items())},
            "sprite0_polls": [fmt_loc(l) for l in sorted(self.sprite0_polls)],
            "idle_loops": [fmt_loc(l) for l in sorted(self.idle_loops)],
            "bank_inference": {"routines": [fmt_loc(r) for r in sorted(self.switch_routines)],
                               "checked_ok": self.bank_check[0],
                               "disagreed": self.bank_check[1],
                               "used": len(self.inferred)},
            "bank_flow": {"checked_ok": self.flow_check[0], "disagreed": self.flow_check[1],
                          "examples": self.flow_check[2][:10],
                          "settled": len(self.effect_resolved),
                          "runtime_choice": {fmt_loc(k): [f"b{b}" for b in v]
                                             for k, v in sorted(self.bank_choice.items())}},
            "vblank_waits": [fmt_loc(l) for l in sorted(self.vblank_waits)],
            "problems": {k: v for k, v in sorted(self.problems.items())},
            "instructions": instrs,
        }
