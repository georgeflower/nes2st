"""PC test bench: runs the translated 68000 code in Unicorn next to the
tracer's own 6502 NES and reports the first frame where NES RAM differs.

Both sides get the same buttons. The 6502 side runs frame by frame as
usual; the 68000 side runs the main thread until it waits (idle loop,
vblank or sprite 0 wait), then runs the NMI handler. After each NMI both
sides' RAM and cartridge RAM are compared.

Stack-page bytes last written by a JSR or an interrupt on the 6502 side
are left out of the comparison: the translated code keeps return addresses
on the 68000 stack instead.
"""

import bisect
import re

from unicorn import Uc, UcError, UC_ARCH_M68K, UC_MODE_BIG_ENDIAN, UC_HOOK_CODE, \
    UC_HOOK_MEM_WRITE
from unicorn.m68k_const import (UC_CPU_M68K_M68000, UC_M68K_REG_D5, UC_M68K_REG_PC, UC_M68K_REG_A0,
                                UC_M68K_REG_A2, UC_M68K_REG_A3, UC_M68K_REG_A4,
                                UC_M68K_REG_A5, UC_M68K_REG_A6, UC_M68K_REG_A7,
                                UC_M68K_REG_D0, UC_M68K_REG_D6, UC_M68K_REG_D7,
                                UC_M68K_REG_SR)

from tools.analyzer.analyze import Analysis, fmt_loc, parse_loc
from tools.m68k.asm import assemble
from tools.tracer.cpu6502 import TABLE
from tools.tracer.nes import NES
from tools.translator.runtime import HOOKS, VAR_BANK, VAR_ICOUNT, VARS_SIZE
from tools.translator.translate import Translator

VARS = 0x010000
NES_RAM = 0x020000
NES_WRAM = 0x030000
STACK_TOP = 0x00F000
PRG = 0x100000
CODE = 0x200000
HOOK_BASE = 0xF00000
DONE = 0xF00200
MEM_SIZE = 0x1000000
MAX_STEPS = 20_000_000

LABEL_RE = re.compile(r"^(b\d+|ram|wram)_([0-9A-F]{4})$")
YIELDS = {"hook_idle", "hook_vblank", "hook_s0_clear"}


class BenchError(Exception):
    pass


def hook_symbols():
    syms = {"prg": PRG}
    for i, h in enumerate(HOOKS):
        syms[h] = HOOK_BASE + 4 * i
    return syms


def build(rom, trace, log=None, omit_every=0):
    """Analysis + translation + assembly. Returns (analysis, translator,
    code bytes, symbols). omit_every=N leaves every Nth instruction
    untranslated, to test the interpreter."""
    an = Analysis(rom, trace, log=log).run()
    omit = ()
    if omit_every:
        tr0 = Translator(an, log=log)
        keep = set(tr0.poll_hook) | tr0.idle_before | tr0.idle_self
        omit = [l for i, l in enumerate(sorted(an.instrs, key=Translator._sort_key))
                if i % omit_every == 0 and l not in keep]
    tr = Translator(an, log=log, omit=omit)
    src = tr.translate()
    code, syms = assemble(src, base=CODE, symbols=hook_symbols())
    tr.source = src
    return an, tr, code, syms


class Reference:
    """The tracer's 6502 NES, with a snapshot of RAM after each NMI and the
    last instruction to write each RAM byte."""

    def __init__(self, rom, region):
        self.nes = NES(rom, region=region)
        n = self.nes
        self.snaps = []          # (frame, ram, wram, writers)
        self.recording = None    # list: main-thread instruction locations
        self.pad_log = []        # pad state at each $4016 write
        self.writer = {}         # address -> (pc, bank at $8000, kind)
        self._int = []
        self._in_int = False
        cpu, bus = n.cpu, n.bus
        cpu.hook = self._on_instr
        cpu.hook_int = self._on_int
        orig_int = cpu._interrupt

        def interrupt(vector, kind):
            self._in_int = True
            try:
                orig_int(vector, kind)
            finally:
                self._in_int = False
        cpu._interrupt = interrupt
        orig_write = bus.write

        def write(addr, value):
            if addr == 0x4016:
                # the buttons the controller latches; replayed on the 68000
                # side in the same order, so it reads the same buttons even
                # when the 6502 read them in a later frame than expected
                self.pad_log.append(bus.pad_state)
            if addr < 0x2000 or 0x6000 <= addr < 0x8000:
                key = addr & 0x7FF if addr < 0x2000 else addr
                kind = "int" if self._in_int else None
                self.writer[key] = (cpu.op_pc, n.mapper.prg_offset(0x8000) // 0x4000, kind)
            orig_write(addr, value)
        bus.write = write
        cpu.write = write

    def _on_int(self, kind, from_pc, target):
        # the frame the interrupt started in: a long NMI can end a frame or
        # two later, but it read the controller near its start
        self._int.append((kind, self.nes.frame, self.nes.cpu.sp))

    def _on_instr(self, pc, opcode, mn, mode, ea, sp_before):
        if self.recording is not None:
            n = self.nes
            bank = n.mapper.prg_offset(0x8000) // 0x4000
            self.recording.append((self.where((pc, bank, None)), mn, bool(self._int)))
        if mn == "TXS" and self._int and self.nes.cpu.sp >= self._int[-1][2] + 3:
            mn = "RTI"      # the handler threw the interrupted code away: it is over
        if mn == "RTI" and self._int:
            kind, start, _ = self._int.pop()
            if kind == "nmi":
                b = self.nes.bus
                self.snaps.append((start, bytes(b.ram), bytes(b.wram),
                                   dict(self.writer)))

    def run_frame(self, buttons):
        self.nes.run_frame(buttons)

    def where(self, w):
        pc, bank, kind = w
        if pc >= 0xC000 or pc < 0x8000:
            loc = self.nes.mapper.prg_offset(pc) // 0x4000 if pc >= 0x8000 else None
            r = f"b{loc}" if loc is not None else ("ram" if pc < 0x2000 else "wram")
        else:
            r = f"b{bank}"
        return f"{r}:{pc:04X}"

    def is_stack_push(self, w):
        pc, bank, kind = w
        if kind == "int":
            return True
        n = self.nes
        if pc < 0x2000:
            op = n.bus.ram[pc & 0x7FF]
        elif pc >= 0x8000:
            off = n.mapper.prg_offset(pc) if pc >= 0xC000 else bank * 0x4000 + (pc & 0x3FFF)
            op = n.cart.prg[off]
        else:
            op = n.bus.wram[pc - 0x6000]
        ent = TABLE[op]
        # (PHA/PHP too: what A and the flags are when an NMI comes in depends
        # on where it comes in, which the ST does not copy; the handler puts
        # them back)
        return ent is not None and ent[0] in ("JSR", "BRK", "PHA", "PHP")


class Translated:
    """Translated code running in Unicorn, with the tracer's NES used for
    the PPU, controllers and mapper."""

    def __init__(self, rom, an, tr, code, syms, region):
        self.an, self.tr, self.syms = an, tr, syms
        self.io = NES(rom, region=region)
        self.fixed = tr.fixed
        self.nmi_count = 0
        self.buttons = 0
        self.error = None
        self.stop = None
        self.in_nmi = False
        self.recording = None
        self.pad_log, self.pad_i = [], 0
        self.interp_entries = {}
        self.phase = "render"   # "render" until the NMI, then "vblank"
        self.writer = {}
        uc = Uc(UC_ARCH_M68K, UC_MODE_BIG_ENDIAN)
        uc.ctl_set_cpu_model(UC_CPU_M68K_M68000)
        uc.mem_map(0, MEM_SIZE)
        uc.mem_write(PRG, bytes(an.cart.prg))
        uc.mem_write(CODE, code)
        for i, h in enumerate(HOOKS):
            uc.mem_write(HOOK_BASE + 4 * i, b"\x4e\x75")
        uc.mem_write(DONE, b"\x4e\x71")
        self.uc = uc
        self.hook_by_addr = {HOOK_BASE + 4 * i: h for i, h in enumerate(HOOKS)}
        uc.hook_add(UC_HOOK_CODE, self._on_hook, begin=HOOK_BASE, end=HOOK_BASE + 4 * len(HOOKS))
        uc.hook_add(UC_HOOK_MEM_WRITE, self._on_write, begin=NES_RAM, end=NES_RAM + 0x7FF)
        uc.hook_add(UC_HOOK_MEM_WRITE, self._on_write, begin=NES_WRAM, end=NES_WRAM + 0x1FFF)
        # address -> 6502 location, for reports
        labels = sorted((a, n) for n, a in syms.items() if LABEL_RE.match(n))
        self._lab_addr = [a for a, _ in labels]
        self._lab_name = [n for _, n in labels]
        self.rt_start = syms["dispatch"]
        self.rt_end = labels[0][0] if labels else CODE
        self.code_end = CODE + len(code)
        self.entries = tr.entry_labels()
        if "reset" not in self.entries:
            raise BenchError("reset code was not translated")
        # registers
        reg = uc.reg_write
        for r in range(8):
            reg(UC_M68K_REG_D0 + r, 0)
        reg(UC_M68K_REG_D6, self.io.cpu.sp)
        reg(UC_M68K_REG_A2, NES_RAM + 0x100)
        reg(UC_M68K_REG_A4, NES_WRAM)
        reg(UC_M68K_REG_A5, NES_RAM)
        reg(UC_M68K_REG_A6, VARS)
        # a fresh Unicorn 68000 aborts on the first instruction that needs
        # the old flags (addx, btst...) until SR has been written once.
        # Supervisor mode, so A7 must be set after this.
        reg(UC_M68K_REG_SR, 0x2700)
        reg(UC_M68K_REG_A7, STACK_TOP)
        self._set_bank()
        self.pc = self._entry("reset")

    # -- helpers -------------------------------------------------------------
    def _entry(self, name):
        """68000 address to start a handler at: its translation, or the
        interpreter with the 6502 address in d7."""
        label = self.entries[name]
        if label in self.syms:
            return self.syms[label]
        self.uc.reg_write(UC_M68K_REG_D7, int(label.split("_")[1], 16))
        return self.syms["interp"]

    def loc_of(self, addr):
        """6502 location of the translated code at a 68000 address."""
        i = bisect.bisect_right(self._lab_addr, addr) - 1
        if i < 0 or addr < self._lab_addr[0]:
            return "runtime"
        r, a = self._lab_name[i].split("_")
        return f"{r}:{a}"

    def caller_loc(self, pc):
        """6502 instruction for a 68000 address; for runtime routines the
        instruction that called it, if known."""
        if pc < CODE:
            return "?"
        return self.loc_of(pc)

    def start_recording(self):
        """Record every translated 6502 instruction the main thread runs
        (and each one the fallback interpreter runs), for finding where it
        parts from the 6502."""
        self.recording = []
        if getattr(self, "_rec_hooks", None):
            return
        by_addr = {}
        for n, a in self.syms.items():
            m = LABEL_RE.match(n)
            if m:
                by_addr.setdefault(a, []).append(f"{m.group(1)}:{m.group(2)}")
        il = self.syms["interp_loop"]

        def on_code(uc, addr, size, user):
            if self.recording is None:
                return
            if addr == il:
                pc = int.from_bytes(uc.mem_read(VARS + 2, 2), "big")
                bank = uc.mem_read(VARS + VAR_BANK, 1)[0]
                if pc >= 0xC000:
                    loc = f"b{self.fixed}:{pc:04X}"
                elif pc >= 0x8000:
                    loc = f"b{bank}:{pc:04X}"
                else:
                    loc = f"{'ram' if pc < 0x2000 else 'wram'}:{pc:04X}"
                self.recording.append((loc, "interpreted", self.in_nmi))
                return
            for loc in by_addr.get(addr, ()):
                self.recording.append((loc, None, self.in_nmi))
        self._rec_hooks = [
            self.uc.hook_add(UC_HOOK_CODE, on_code, begin=self.rt_end, end=self.code_end),
            self.uc.hook_add(UC_HOOK_CODE, on_code, begin=il, end=il)]

    def _set_bank(self):
        m = self.io.mapper
        bank = m.prg_offset(0x8000) // 0x4000
        if m.prg_offset(0xC000) // 0x4000 != self.fixed:
            raise BenchError(f"the game mapped bank {m.prg_offset(0xC000) // 0x4000} at $C000; "
                             f"only bank {self.fixed} there is supported")
        self.uc.reg_write(UC_M68K_REG_A3, PRG + bank * 0x4000)
        self.uc.mem_write(VARS + VAR_BANK, bytes([bank]))

    def _d7(self, v):
        self.uc.reg_write(UC_M68K_REG_D7, v)

    # -- hooks -----------------------------------------------------------------
    def _on_write(self, uc, access, addr, size, value, user):
        pc = uc.reg_read(UC_M68K_REG_PC)
        if self.rt_start <= pc < self.rt_end:
            # inside mem_write and friends: remember who called it
            sp = uc.reg_read(UC_M68K_REG_A7)
            for off in (0, 4, 8):
                ret = int.from_bytes(uc.mem_read(sp + off, 4), "big")
                if self.rt_end <= ret < self.code_end:
                    pc = ret - 2
                    break
        base = NES_RAM if addr < NES_WRAM else NES_WRAM
        for i in range(size):
            a = addr + i - base
            key = a if base == NES_RAM else 0x6000 + a
            self.writer[key] = pc

    def _on_hook(self, uc, address, size, user):
        name = self.hook_by_addr.get(address)
        if name is None:
            return
        try:
            self._hook(name)
        except Exception as e:  # report after Unicorn returns
            self.error = e
            uc.emu_stop()

    def _hook(self, name):
        uc, io = self.uc, self.io
        a0 = uc.reg_read(UC_M68K_REG_A0) & 0xFFFF
        d7 = uc.reg_read(UC_M68K_REG_D7)
        if name.startswith("io_r") and name != "io_read":
            name = "io_read"            # (one register's entry: a0 holds the address)
        elif name.startswith("io_w2"):
            name = "io_write"
        if name == "io_read":
            v = io.bus.read(a0)
            self._d7((d7 & ~0xFF) | v)
        elif name in ("io_write", "io_write_rmw2"):
            v = d7 & 0xFF
            if a0 == 0x4014:
                ppu = io.ppu
                src = (v << 8)
                for i in range(256):
                    ppu.oam[(ppu.oam_addr + i) & 0xFF] = self.read6502(src + i)
            else:
                if a0 == 0x4016 and self.pad_i < len(self.pad_log):
                    io.bus.pad_state = self.pad_log[self.pad_i]
                    self.pad_i += 1
                io.bus.rmw_second_write = name == "io_write_rmw2"
                io.bus.write(a0, v)
                io.bus.rmw_second_write = False
                if a0 >= 0x8000:
                    self._set_bank()
        elif name == "io_mmc1_5":
            v = d7 & 0xFF
            for i in range(5):
                io.bus.write(a0, (v >> i) & 0xFF)
            self._set_bank()
        elif name == "hook_s0_set":
            # sprite 0 is hit while the screen is drawn
            self.phase = "render"
            self._d7((d7 & ~0xFF) | 0x40)
        elif name == "hook_s0_clear" and (self.phase == "vblank" or self.in_nmi):
            # the flag clears at the end of vblank, before the next NMI
            self.phase = "render"
            self._d7(d7 & ~0xFF)
        elif name == "hook_wait" and self.in_nmi:
            pass
        elif name == "ppu_fill":
            n = uc.reg_read(UC_M68K_REG_D5) & 0xFFFF
            for _ in range(n):
                io.bus.write(0x2007, d7 & 0xFF)
        elif name in ("hook_txs", "hook_nmi_now"):
            pass                # (an NMI that never returns is only handled on the ST)
        elif name in YIELDS or name == "hook_wait":
            if name == "hook_wait":
                name = "hook_idle"
            if self.in_nmi:
                raise BenchError(f"the NMI handler waits ({name}); not supported")
            self.stop = name
            uc.emu_stop()
        elif name == "hook_interp":
            bank = uc.mem_read(VARS + VAR_BANK, 1)[0]
            a = d7 & 0xFFFF
            if a >= 0xC000:
                loc = f"b{self.fixed}:{a:04X}"
            elif a >= 0x8000:
                loc = f"b{bank}:{a:04X}"
            else:
                loc = f"{'ram' if a < 0x2000 else 'wram'}:{a:04X}"
            self.interp_entries[loc] = self.interp_entries.get(loc, 0) + 1
        elif name == "hook_untranslated":
            raise BenchError(f"the interpreter met an opcode it cannot run at ${d7 & 0xFFFF:04X}")
        elif name == "hook_brk":
            raise BenchError("BRK")

    def read6502(self, addr):
        if addr < 0x2000:
            return self.uc.mem_read(NES_RAM + (addr & 0x7FF), 1)[0]
        if 0x6000 <= addr < 0x8000:
            return self.uc.mem_read(NES_WRAM + addr - 0x6000, 1)[0]
        if addr >= 0x8000:
            return self.an.cart.prg[self.io.mapper.prg_offset(addr)]
        return 0

    # -- running -----------------------------------------------------------------
    def _emu(self, begin, until):
        self.stop = None
        try:
            self.uc.emu_start(begin, until, count=MAX_STEPS)
        except UcError as e:
            pc = self.uc.reg_read(UC_M68K_REG_PC)
            raise BenchError(f"68000 error {e} at ${pc:06X} ({self.loc_of(pc)})") from None
        if self.error:
            e, self.error = self.error, None
            raise e

    def _finish_hook(self):
        """After stopping at a waiting hook: return from it (it is an rts)."""
        uc = self.uc
        pc = uc.reg_read(UC_M68K_REG_PC)
        if HOOK_BASE <= pc < HOOK_BASE + 4 * len(HOOKS):
            sp = uc.reg_read(UC_M68K_REG_A7)
            ret = int.from_bytes(uc.mem_read(sp, 4), "big")
            uc.reg_write(UC_M68K_REG_A7, sp + 4)
            pc = ret
        return pc

    def run_main(self):
        """Run the main thread until it waits. Returns the hook it waited in."""
        self._emu(self.pc, DONE)
        if self.stop is None:
            pc = self.uc.reg_read(UC_M68K_REG_PC)
            raise BenchError(f"main code ran {MAX_STEPS} 68000 instructions without "
                             f"waiting; now at {self.loc_of(pc)}")
        self.pc = self._finish_hook()
        return self.stop

    def resume(self, why):
        """After the frame passed (and the NMI ran if enabled): the value the
        waiting hook returns."""
        self.phase = "vblank"
        d7 = self.uc.reg_read(UC_M68K_REG_D7) & ~0xFF
        if why == "hook_vblank":
            self.uc.reg_write(UC_M68K_REG_D7, d7 | 0x80)
        elif why == "hook_s0_clear":
            self.phase = "render"
            self.uc.reg_write(UC_M68K_REG_D7, d7)

    def nmi_enabled(self):
        return bool(self.io.ppu.ctrl & 0x80)

    def run_nmi(self):
        uc = self.uc
        if "nmi" not in self.entries:
            raise BenchError("NMI handler was not translated")
        ctx = uc.context_save()
        sp = uc.reg_read(UC_M68K_REG_A7) - 4
        uc.mem_write(sp, DONE.to_bytes(4, "big"))
        uc.reg_write(UC_M68K_REG_A7, sp)
        uc.reg_write(UC_M68K_REG_D6, (uc.reg_read(UC_M68K_REG_D6) - 3) & 0xFF)
        self.io.ppu.status |= 0x80
        self.io.bus.pad_state = self.buttons
        self.phase = "vblank"
        self.in_nmi = True
        try:
            self._emu(self._entry("nmi"), DONE)
        finally:
            self.in_nmi = False
        if uc.reg_read(UC_M68K_REG_PC) != DONE:
            raise BenchError("NMI handler did not return")
        uc.context_restore(ctx)
        self.io.ppu.status &= 0x3F
        self.nmi_count += 1

    def interp_count(self):
        return int.from_bytes(self.uc.mem_read(VARS + VAR_ICOUNT, 4), "big")

    def ram(self):
        return bytes(self.uc.mem_read(NES_RAM, 0x800)), bytes(self.uc.mem_read(NES_WRAM, 0x2000))


def compare(ref, tr, snap, ram, wram, limit=12):
    """Differences between a reference snapshot and translated memory."""
    frame, rram, rwram, writers = snap
    diffs = []
    for a in range(0x800):
        if rram[a] != ram[a]:
            w = writers.get(a)
            if 0x100 <= a < 0x200 and w and ref.is_stack_push(w):
                continue
            diffs.append((a, rram[a], ram[a], w))
    for a in range(0x2000):
        if rwram[a] != wram[a]:
            diffs.append((0x6000 + a, rwram[a], wram[a], writers.get(0x6000 + a)))
    return diffs


def describe(ref, tr, an, d):
    a, rv, tv, w = d
    rw = ref.where(w) if w else "never written"
    ins = an.instrs.get(parse_loc(rw)) if w else None
    rw_s = f"{rw} {ins.text()}" if ins else rw
    tpc = tr.writer.get(a)
    tw = tr.caller_loc(tpc) if tpc is not None else "never written"
    return (f"${a:04X}: 6502 ${rv:02X} (last written by {rw_s}), "
            f"68000 ${tv:02X} (last written by {tw})")


class Result:
    def __init__(self):
        self.ok = False
        self.nmis = 0
        self.frame = None
        self.diffs = []
        self.error = None
        self.lines = []
        self.fail_index = None


def run(rom, trace, nmis, buttons, region="pal", log=None, built=None):
    """Compare `nmis` NMIs. buttons(frame) -> button mask held that frame."""
    from tools.progress import Log
    log = log or Log(quiet=True)
    an, tr, code, syms = built or build(rom, trace, log=log)
    res = Result()
    res.warnings = tr.warnings
    log.info(f"Translated {len(an.instrs)} instructions into {len(code) // 1024} KB of "
             f"68000 code ({tr.n_dispatch} dispatch entries, {len(tr.stubs)} untranslated "
             f"targets)")
    ref = Reference(rom, region)
    log.info(f"Running the 6502 reference for {nmis} NMIs")
    prog = log.progress(nmis, "NMI")
    f = 0
    while len(ref.snaps) < nmis and f < nmis + 120:
        ref.run_frame(buttons(f))
        f += 1
        prog.update(len(ref.snaps))
    prog.done(len(ref.snaps))
    if len(ref.snaps) < nmis:
        log.info(f"The 6502 side only ran {len(ref.snaps)} NMIs in {f} frames")
    t = Translated(rom, an, tr, code, syms, region)
    t.pad_log = ref.pad_log
    log.info("Running the translated code")
    prog = log.progress(len(ref.snaps), "NMI")
    try:
        for k, snap in enumerate(ref.snaps):
            t.buttons = buttons(snap[0])
            t.io.bus.pad_state = t.buttons
            for _ in range(1000):
                why = t.run_main()
                ran = t.nmi_enabled()
                if ran:
                    t.run_nmi()
                t.resume(why)
                if ran:
                    break
            else:
                raise BenchError("main code waited 1000 times with the NMI off")
            ram, wram = t.ram()
            diffs = compare(ref, t, snap, ram, wram)
            res.nmis = k + 1
            prog.update(k + 1)
            if diffs:
                res.fail_index = k
                res.frame = snap[0]
                res.diffs = diffs
                res.lines = [describe(ref, t, an, d) for d in diffs[:16]]
                break
        else:
            res.ok = True
    except BenchError as e:
        res.fail_index = res.nmis
        res.error = str(e)
        res.frame = ref.snaps[res.nmis][0] if res.nmis < len(ref.snaps) else None
    prog.done(res.nmis)
    res.translated = t
    res.interp_entries = t.interp_entries
    res.interp_count = t.interp_count()
    return res


def diverge(rom, trace, k, buttons, region="pal", log=None, built=None, context=12):
    """Runs both sides again up to NMI k (0-based index of the one that
    failed), then records the main thread's 6502 instructions on both sides
    until that NMI, and returns lines showing where the translated code
    first does something else than the 6502."""
    import difflib
    from tools.progress import Log
    log = log or Log(quiet=True)
    an, tr, code, syms = built or build(rom, trace, log=log)
    ref = Reference(rom, region)
    log.info(f"Running the 6502 again up to NMI {k}, recording its last frame")
    f = 0
    while len(ref.snaps) < k + 1 and f < k + 200:
        if len(ref.snaps) == k and ref.recording is None:
            ref.recording = []
        ref.run_frame(buttons(f))
        if len(ref.snaps) == k and ref.recording is None:
            ref.recording = []      # starts after NMI k-1 ended
        f += 1
    rseq = ref.recording or []
    # the 6502 got to NMI k, and may have run past it in the same frame
    t = Translated(rom, an, tr, code, syms, region)
    t.pad_log = ref.pad_log
    log.info("Running the translated code again, recording the same frame")
    stopped = None
    try:
        for i in range(k + 1):
            t.buttons = buttons(ref.snaps[i][0]) if i < len(ref.snaps) else 0
            t.io.bus.pad_state = t.buttons
            if i == k:
                t.start_recording()
            for _ in range(1000):
                why = t.run_main()
                ran = t.nmi_enabled()
                if ran:
                    t.run_nmi()
                t.resume(why)
                if ran:
                    break
    except BenchError as e:
        stopped = str(e)
    tseq = t.recording or []
    # leave out the wait loops: the 6502 goes round them many times, the
    # translated code calls a hook instead
    waits = set()
    for start in list(tr.poll_hook) + list(tr.idle_before) + list(tr.idle_self):
        loc = start
        for _ in range(6):
            ins = an.instrs.get(loc)
            if ins is None:
                break
            waits.add(fmt_loc(loc))
            if ins.mn in ("BNE", "BEQ", "BPL", "BMI", "BVC", "BVS", "BCC", "BCS", "JMP"):
                break
            loc = (loc[0], loc[1] + ins.length)
    out = []
    for part, nmi in (("Main thread", False), ("NMI handler", True)):
        r = [x for x in rseq if x[2] == nmi and x[0] not in waits]
        t_ = [x for x in tseq if x[2] == nmi and x[0] not in waits]
        out += _parting(an, part, k, r, t_, stopped, context)
    return out


def _parting(an, part, k, rseq, tseq, stopped, context):
    import difflib
    a = [x[0] for x in rseq]
    b = [x[0] for x in tseq]
    out = [f"{part}, frame of NMI {k}: the 6502 ran {len(a)} instructions, the translated "
           f"code {len(b)}" + (f" (then stopped: {stopped})" if stopped else "")]

    def show(seq):
        lines = []
        for x in seq:
            loc, how = x[0], x[1]
            ins = an.instrs.get(parse_loc(loc)) if ":" in loc else None
            lines.append(f"    {loc}  {ins.text() if ins else ''}"
                         f"{'  (interpreted)' if how == 'interpreted' else ''}")
        return lines or ["    (nothing more)"]
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        out.append(f"  They part after {i1} matching instructions. Last ones both ran:")
        out += show(rseq[max(0, i1 - context):i1])
        out.append("  then the 6502 ran:")
        out += show(rseq[i1:min(i2, i1 + context)])
        out.append("  and the translated code ran:")
        out += show(tseq[j1:min(j2, j1 + context)])
        break
    else:
        out.append("  Both ran the same instructions.")
    return out
