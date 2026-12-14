"""Collects what the analyzer needs while the game runs.

Locations are written as "<region>:<addr>":
  b<N>:<cpu addr>   PRG ROM, N = 16 KB bank number (PRG offset // $4000)
  ram:<addr>        internal RAM ($0000-$07FF)
  wram:<addr>       cartridge RAM ($6000-$7FFF)
"""

from collections import defaultdict

from .cpu6502 import ABS, ABSX, ABSY, INDX, INDY, IND, MODE_LEN

FORMAT = "nes2st-trace"
FORMAT_VERSION = 1

INDEXED = (ABSX, ABSY, INDX, INDY)
BRANCHES = ("BPL", "BMI", "BVC", "BVS", "BCC", "BCS", "BNE", "BEQ")
MAX_VALUES = 64  # cap on remembered values per site


def region_of(addr):
    if addr < 0x2000:
        return "ram"
    if addr < 0x4000:
        return "ppu"
    if addr < 0x4020:
        return "apu"
    if addr < 0x6000:
        return "exp"
    if addr < 0x8000:
        return "wram"
    return "rom"


class Tracer:
    def __init__(self, nes):
        self.nes = nes
        self.executed = defaultdict(lambda: defaultdict(int))  # region -> addr -> count
        self.indirect_jumps = defaultdict(set)    # site -> targets
        self.rts_jumps = defaultdict(set)         # RTS site -> targets (not a matching JSR return)
        self.rts_returns = set()                  # RTS sites seen making a matching JSR return
        self.dropped_returns = defaultdict(int)   # JSR site whose return address was discarded
        self.txs_dropped = defaultdict(int)       # JSR site whose frame a TXS left behind
        self.int_dropped = defaultdict(int)       # TXS site that threw an interrupt's frame away
        self.nmi_now = defaultdict(int)           # $2000 write site that let the NMI in at once
        self.ram_exits = set()                    # ROM code reached straight from RAM code
        self._prev_r = None
        self.drop_sites = defaultdict(set)        # instruction -> JSR sites whose frames it dropped (together)
        self.rti_jumps = defaultdict(set)         # RTI that does not return to the interrupted code
        self.interrupts = defaultdict(set)        # "nmi"/"irq" -> handler locations
        self.stack_sites = defaultdict(set)       # site -> {"tsx","txs"}
        self.bank_writes = defaultdict(set)       # site -> values written to $8000+
        self.io = defaultdict(lambda: defaultdict(int))  # site -> "r2002"/"w2007" -> count
        self.mem_regions = defaultdict(set)       # site -> regions touched by indexed/indirect access
        self.calls = defaultdict(set)             # JSR site -> target
        self.ram_code = {}                        # RAM/WRAM site -> instruction bytes (hex), first seen
        self.ram_code_changed = set()             # RAM/WRAM sites whose bytes changed between runs
        self.mapped = defaultdict(set)            # JSR/JMP site outside $8000-$BFFF -> banks at $8000
        self.bank_frames = defaultdict(int)       # bank at $8000 -> frames it was run or read in
        self.chr_frames = defaultdict(int)        # 1 KB CHR ROM page -> frames it could be on show
        self.bank_seq = []                        # [frames, "b,b,.."]: the banks each frame mapped, in order
        self._seq_frame = -1
        self._seq_cur = []
        self._mapped_now = {}
        self._chr_frame = -1
        self._bank_frame = {}
        self.nmi_loops = defaultdict(int)         # back branch/JMP -> NMIs that came in while it went round
        self._last_back = None
        self._int_depth = 0
        self._pending = None
        self._loops = {}
        self.illegal = None
        # shadow call stack: entries (sp_after_push, return_pc, site, kind)
        self._shadow = []

        cpu = nes.cpu
        cpu.hook = self._on_instr
        cpu.hook_int = self._on_interrupt
        nes.bus.on_bank_write = self._on_bank_write
        nes.bus.on_io = self._on_io

    # -- location naming ---------------------------------------------------
    def loc(self, addr):
        if addr >= 0x8000:
            m = self.nes.mapper
            return f"b{m.prg_offset(addr) // m.bank_size}:{addr:04X}"
        if addr < 0x2000:
            return f"ram:{addr & 0x7FF:04X}"
        if 0x6000 <= addr < 0x8000:
            return f"wram:{addr:04X}"
        return f"io:{addr:04X}"

    def _split(self, loc):
        r, a = loc.split(":")
        return r, a

    # -- hooks ---------------------------------------------------------------
    def _on_instr(self, pc, opcode, mn, mode, ea, sp_before):
        site = self.loc(pc)
        r, a = self._split(site)
        self.executed[r][a] += 1
        cpu = self.nes.cpu
        sh = self._shadow
        if r == "ram" or r == "wram":
            self._note_ram_code(site, pc, opcode, mode)
        elif self._prev_r in ("ram", "wram"):
            self.ram_exits.add(site)        # ROM code that code in RAM went to
        self._prev_r = r

        m = self.nes.mapper
        if self._chr_frame != self.nes.frame:
            self._chr_frame = self.nes.frame
            for pg in m.chr_pages():
                self.chr_frames[pg] += 1
        b = m.switched_bank(pc)
        if b is None and ea is not None and mn not in ("JMP", "JSR"):
            b = m.switched_bank(ea)
        if b is not None:
            fr = self.nes.frame
            if self._bank_frame.get(b) != fr:
                self._bank_frame[b] = fr
                self.bank_frames[b] += 1

        if (mn == "JSR" or mn == "JMP") and m.switched_bank(pc) is None:
            banks = self.mapped[site]
            if len(banks) < 16:
                banks.add(m.prg_offset(0x8000) // m.bank_size)

        if self._int_depth == 0:
            # Was the last loop to go round in the main thread before an
            # interrupt the one it was in? It is if the main thread gets back
            # to that branch before any other loop goes round.
            if self._pending is not None and self._pending == site:
                self.nmi_loops[site] += 1
                self._pending = None
            if (mn in BRANCHES or (mn == "JMP" and mode != IND)) \
                    and pc - 256 <= cpu.pc < pc and self._is_loop(site, cpu.pc, pc):
                self._pending = None
                self._last_back = site

        if mn == "JSR":
            self.calls[site].add(self.loc(ea))
            ret = (pc + 3) & 0xFFFF
            sh.append((cpu.sp, ret, site, "jsr"))
        elif mn == "RTS":
            if sh and sh[-1][0] == sp_before and sh[-1][3] == "jsr" and sh[-1][1] == cpu.pc:
                sh.pop()
                self.rts_returns.add(site)
            else:
                self.rts_jumps[site].add(self.loc(cpu.pc))
        elif mn == "RTI":
            self._int_depth = max(0, self._int_depth - 1)
            if sh and sh[-1][0] == sp_before and sh[-1][3] in ("nmi", "irq") and sh[-1][1] == cpu.pc:
                sh.pop()
            else:
                self.rti_jumps[site].add(self.loc(cpu.pc))
        elif mn == "JMP" and mode == IND:
            self.indirect_jumps[site].add(self.loc(ea))
        elif mn == "TSX" or mn == "TXS":
            self.stack_sites[site].add(mn.lower())

        # Anything below the current stack pointer has been popped without a
        # matching RTS/RTI (PLA PLA, TXS, RTS trick...).
        # (TXS starting the stack again, as at a game's restart, is not a
        # JSR dropping its return address.)
        sp = cpu.sp
        gone = []
        while sh and sh[-1][0] < sp:
            ent = sh.pop()
            if ent[3] == "jsr" and mn != "TXS":
                self.dropped_returns[ent[2]] += 1
                gone.append(ent[2])
            elif ent[3] == "jsr":
                self.txs_dropped[ent[2]] += 1
            else:       # an interrupt that will never return (RTI)
                self.int_dropped[site] += 1
        if gone:
            ds = self.drop_sites[site]
            if len(ds) < 8:
                ds.add(",".join(gone))

        if mode in INDEXED and ea is not None and mn not in ("JMP",):
            regs = self.mem_regions[site]
            if len(regs) < 8:
                regs.add(region_of(ea))

    def _is_loop(self, site, target, pc):
        """Does the code from target run on (without jumping away) to pc?
        Then pc going back to target is a loop, not a branch to some RTS."""
        ok = self._loops.get(site)
        if ok is None:
            from .cpu6502 import TABLE
            bus = self.nes.bus
            a, ok = target, False
            while a <= pc:
                if 0x2000 <= a < 0x6000:
                    break
                if a == pc:
                    ok = True
                    break
                ent = TABLE[bus.read(a)]
                if not ent or ent[0] in ("RTS", "RTI", "BRK"):
                    break
                if ent[0] == "JMP":
                    # a way out that a branch goes round is fine; any other
                    # JMP leaves the code
                    t = bus.read(a + 1) | bus.read(a + 2) << 8
                    if MODE_LEN[ent[1]] != 3 or ent[1] != ABS or target <= t <= pc:
                        break
                a += MODE_LEN[ent[1]]
            self._loops[site] = ok
        return ok

    def _seq_end(self):
        key = ",".join(map(str, self._seq_cur))
        self._seq_cur = []
        if self.bank_seq and self.bank_seq[-1][1] == key:
            self.bank_seq[-1][0] += 1
        else:
            self.bank_seq.append([1, key])

    def _note_ram_code(self, site, pc, opcode, mode):
        bus = self.nes.bus
        mem, base = (bus.ram, 0) if pc < 0x2000 else (bus.wram, 0x6000)
        mask = 0x7FF if pc < 0x2000 else 0x1FFF
        raw = bytes(mem[(pc - base + i) & mask] for i in range(MODE_LEN[mode]))
        h = raw.hex().upper()
        old = self.ram_code.get(site)
        if old is None:
            self.ram_code[site] = h
        elif old != h:
            self.ram_code_changed.add(site)

    def _on_interrupt(self, kind, from_pc, target):
        if self._int_depth == 0:
            self._pending = self._last_back
        self._int_depth += 1
        self.interrupts[kind].add(self.loc(target))
        self._shadow.append((self.nes.cpu.sp, from_pc, self.loc(from_pc), kind))

    def _on_bank_write(self, addr, value, changed):
        if changed:     # the banks mapped, frame by frame (packed banks unpack then)
            m = self.nes.mapper
            fr = self.nes.frame
            if fr != self._seq_frame:
                self._seq_end()
                self._seq_frame = fr
            for w in (0x8000, 0xA000) if m.bank_size == 0x2000 else (0x8000,):
                b = m.switched_bank(w)
                if b is not None and b != self._mapped_now.get(w):
                    self._mapped_now[w] = b
                    self._seq_cur.append(b)
        vals = self.bank_writes[self._current_site()]
        if len(vals) < MAX_VALUES:
            vals.add(f"{addr:04X}={value:02X}")

    def _on_io(self, addr, is_write, value):
        key = ("w" if is_write else "r") + f"{addr:04X}"
        self.io[self._current_site()][key] += 1
        if is_write and addr == 0x2000 and value & 0x80:
            ppu = self.nes.ppu
            if not ppu.ctrl & 0x80 and ppu.status & 0x80:
                # NMI turned on during vblank, the flag not read yet: it comes in now
                self.nmi_now[self._current_site()] += 1

    def _current_site(self):
        # Bus hooks fire mid-instruction, so use the opcode's address.
        return self.loc(self.nes.cpu.op_pc)

    # -- output --------------------------------------------------------------
    def to_json(self):
        cart = self.nes.cart

        def sets(d):
            return {k: sorted(v) for k, v in sorted(d.items())}

        return {
            "format": FORMAT,
            "version": FORMAT_VERSION,
            "rom": {"sha1": cart.sha1, "mapper": cart.mapper,
                    "mapper_name": self.nes.mapper.name,
                    "prg_banks_16k": cart.prg_banks,
                    "chr_ram": cart.chr_ram},
            "region": self.nes.region,
            "frames": self.nes.frame,
            "executed": {r: dict(sorted(d.items())) for r, d in sorted(self.executed.items())},
            "calls": sets(self.calls),
            "indirect_jumps": sets(self.indirect_jumps),
            "rts_jumps": sets(self.rts_jumps),
            "rts_returns": sorted(self.rts_returns),
            "rti_jumps": sets(self.rti_jumps),
            "dropped_returns": dict(sorted(self.dropped_returns.items())),
            "txs_dropped": dict(sorted(self.txs_dropped.items())),
            "int_dropped": dict(sorted(self.int_dropped.items())),
            "nmi_now": dict(sorted(self.nmi_now.items())),
            "ram_exits": sorted(self.ram_exits),
            "drop_sites": sets(self.drop_sites),
            "interrupts": sets(self.interrupts),
            "stack_sites": sets(self.stack_sites),
            "bank_writes": sets(self.bank_writes),
            "io": {k: dict(sorted(v.items())) for k, v in sorted(self.io.items())},
            "mem_regions": sets(self.mem_regions),
            "ram_code": dict(sorted(self.ram_code.items())),
            "ram_code_changed": sorted(self.ram_code_changed),
            "mapped": {k: [f"b{b}" for b in sorted(v)] for k, v in sorted(self.mapped.items())},
            "bank_frames": {f"b{b}": n for b, n in sorted(self.bank_frames.items())},
            "chr_frames": {str(b): n for b, n in sorted(self.chr_frames.items())},
            "bank_seq": self.bank_seq + ([[1, ",".join(map(str, self._seq_cur))]]
                                         if self._seq_cur else []),
            "nmi_loops": dict(sorted(self.nmi_loops.items())),
            "illegal": self.illegal,
        }


def merge(a, b):
    """Merge two trace dicts from the same ROM."""
    if a["rom"]["sha1"] != b["rom"]["sha1"]:
        raise ValueError("traces are from different ROMs")
    out = dict(a)
    out["frames"] = a["frames"] + b["frames"]
    ex = {r: dict(d) for r, d in a["executed"].items()}
    for r, d in b["executed"].items():
        tgt = ex.setdefault(r, {})
        for addr, n in d.items():
            tgt[addr] = tgt.get(addr, 0) + n
    out["executed"] = {r: dict(sorted(d.items())) for r, d in sorted(ex.items())}
    for key in ("calls", "indirect_jumps", "rts_jumps", "rti_jumps", "interrupts", "mapped",
                "stack_sites", "bank_writes", "mem_regions", "drop_sites"):
        m = {k: set(v) for k, v in a.get(key, {}).items()}
        for k, v in b.get(key, {}).items():
            m.setdefault(k, set()).update(v)
        out[key] = {k: sorted(v) for k, v in sorted(m.items())}
    out["bank_seq"] = a.get("bank_seq", []) + b.get("bank_seq", [])
    for key in ("dropped_returns", "bank_frames", "nmi_loops", "chr_frames", "txs_dropped",
                "int_dropped", "nmi_now"):
        m = dict(a.get(key, {}))
        for k, v in b.get(key, {}).items():
            m[k] = m.get(k, 0) + v
        out[key] = dict(sorted(m.items()))
    io = {k: dict(v) for k, v in a["io"].items()}
    for k, v in b["io"].items():
        t = io.setdefault(k, {})
        for r, n in v.items():
            t[r] = t.get(r, 0) + n
    out["io"] = {k: dict(sorted(v.items())) for k, v in sorted(io.items())}
    rc = dict(a.get("ram_code", {}))
    changed = set(a.get("ram_code_changed", [])) | set(b.get("ram_code_changed", []))
    for k, v in b.get("ram_code", {}).items():
        if k in rc and rc[k] != v:
            changed.add(k)
        rc.setdefault(k, v)
    out["ram_exits"] = sorted(set(a.get("ram_exits", [])) | set(b.get("ram_exits", [])))
    if "rts_returns" in a and "rts_returns" in b:
        out["rts_returns"] = sorted(set(a["rts_returns"]) | set(b["rts_returns"]))
    else:
        out.pop("rts_returns", None)    # (an older trace did not record them)
    out["ram_code"] = dict(sorted(rc.items()))
    out["ram_code_changed"] = sorted(changed)
    out["illegal"] = a["illegal"] or b["illegal"]
    return out


def instruction_length(opcode):
    from .cpu6502 import TABLE
    ent = TABLE[opcode]
    return MODE_LEN[ent[1]] if ent else 1
