"""Runs a test build of the ST program (build_program(..., test=True)) in
Unicorn, frame by frame, and takes pictures of the ST screen. The test
build makes no TOS calls and does its VBL work in the frame wait, so no
operating system or interrupts are needed.
"""

import struct
import zlib

from unicorn import Uc, UcError, UC_ARCH_M68K, UC_MODE_BIG_ENDIAN, UC_HOOK_CODE
from unicorn.m68k_const import UC_M68K_REG_PC, UC_M68K_REG_SR, UC_M68K_REG_A7, \
    UC_M68K_REG_D7, UC_M68K_REG_D0, UC_CPU_M68K_M68000

BASE = 0x10000
MEM = 0x400000           # 4 MB is plenty
IO = 0xFFFF0000          # hardware registers ($FFFF8240 palette, $FFFF8201 screen)
MAX_STEPS = 400_000_000


class HarnessError(Exception):
    pass


class StHarness:
    def __init__(self, program):
        p = program
        self.p = p
        self.syms = {k: v + BASE for k, v in p.syms.items()
                     if isinstance(v, int) and k not in ("bss_len", "bss_longs")}
        text = bytearray(p.text)
        for o in p.relocs:
            v = int.from_bytes(text[o:o + 4], "big") + BASE
            text[o:o + 4] = v.to_bytes(4, "big")
        uc = Uc(UC_ARCH_M68K, UC_MODE_BIG_ENDIAN)
        uc.ctl_set_cpu_model(UC_CPU_M68K_M68000)
        uc.mem_map(0, MEM)
        uc.mem_map(IO, 0x10000)
        uc.mem_write(BASE, bytes(text))
        self.uc = uc
        self.frames = 0
        self.stop_at = 0
        self.fatal = None
        self.exited = False
        self.frame_addr = self.syms["test_frame"]
        self.exit_addr = self.syms["test_exit"]
        self.fatal_addr = self.syms["fatal"]
        uc.hook_add(UC_HOOK_CODE, self._on_frame, begin=self.frame_addr, end=self.frame_addr)
        uc.hook_add(UC_HOOK_CODE, self._on_exit, begin=self.exit_addr, end=self.exit_addr)
        uc.hook_add(UC_HOOK_CODE, self._on_fatal, begin=self.fatal_addr, end=self.fatal_addr)
        self.nmis = 0
        self.sp_at_nmi = []
        self.stop_at_nmi = None
        self.pad_log = None
        self.pad_i = 0
        a = self.syms["test_nmi_done"]
        uc.hook_add(UC_HOOK_CODE, self._on_nmi, begin=a, end=a)
        a = self.syms["test_pad"]
        uc.hook_add(UC_HOOK_CODE, self._on_pad, begin=a, end=a)
        uc.reg_write(UC_M68K_REG_SR, 0x2700)
        uc.reg_write(UC_M68K_REG_A7, 0x8000)
        self.pc = BASE
        self._skip = None

    def _on_frame(self, uc, addr, size, user):
        if addr == self._skip:      # resuming where the last run stopped
            self._skip = None
            return
        self.frames += 1
        if self.frames >= self.stop_at:
            uc.emu_stop()

    def _on_nmi(self, uc, addr, size, user):
        if addr == self._skip:      # resuming where the last run stopped
            self._skip = None
            return
        self.nmis += 1
        sp = uc.reg_read(UC_M68K_REG_A7)
        self.sp_at_nmi.append(sp)
        if self.stop_at_nmi is not None and self.nmis >= self.stop_at_nmi:
            uc.emu_stop()

    def _on_pad(self, uc, addr, size, user):
        # replay the buttons the 6502 reference latched, in the same order
        if self.pad_log is not None and self.pad_i < len(self.pad_log):
            uc.mem_write(self.syms["pad_state"], bytes([self.pad_log[self.pad_i]]))
            self.pad_i += 1

    def _on_exit(self, uc, addr, size, user):
        if addr == self._skip:      # resuming where the last run stopped
            self._skip = None
            return
        self.exited = True
        uc.emu_stop()

    def _on_fatal(self, uc, addr, size, user):
        self.fatal = uc.reg_read(UC_M68K_REG_D7) & 0xFFFF
        self.fatal_why = {0x700: "an opcode the interpreter cannot run (or data run as code)",
                          0x707: "BRK", 0x770: "the NMI handler waited for a frame"}.get(
            uc.reg_read(UC_M68K_REG_D0) & 0xFFFF, "?")
        self.fatal_bank = self.peek("cur_bank", 1)[0]
        uc.emu_stop()

    def sym(self, name):
        return self.syms[name]

    def poke(self, name, data, off=0):
        self.uc.mem_write(self.sym(name) + off, bytes(data))

    def peek(self, name, n, off=0):
        return bytes(self.uc.mem_read(self.sym(name) + off, n))

    def run_nmis(self, n):
        """Run until n more NMI handlers have finished."""
        target = self.stop_at_nmi = self.nmis + n
        self.stop_at = 1 << 60
        try:
            self._run()
        finally:
            self.stop_at_nmi = None
        if self.nmis < target:
            raise HarnessError(f"no NMI after {MAX_STEPS} instructions")

    def stack_report(self):
        """How deep the 68000 stack is at the end of each NMI handler. It
        should be the same every frame; if it keeps going down, something
        leaves return addresses behind and the stack will run out."""
        if not self.sp_at_nmi:
            return "no NMI ran"
        top = self.syms["stack_top"]
        used = [top - sp for sp in self.sp_at_nmi]
        msg = (f"68000 stack in use at the NMI: {min(used)} to {max(used)} bytes "
               f"(of {top - self.syms['stack']})")
        if used[-1] > used[0] + 64:
            msg += f"; it grew by {used[-1] - used[0]} bytes over {len(used)} NMIs"
        return msg

    def ram(self):
        return self.peek("nes_ram", 0x800), self.peek("wram", 0x2000)

    def run_frames(self, n):
        """Run until n more frames have been drawn and shown."""
        self.stop_at = self.frames + n
        self._run()
        if self.frames < self.stop_at:
            raise HarnessError(f"no frame after {MAX_STEPS} instructions")

    def _run(self):
        self._skip = self.pc
        try:
            self.uc.emu_start(self.pc, 0xFFFFFFFF, count=MAX_STEPS)
        except UcError as e:
            pc = self.uc.reg_read(UC_M68K_REG_PC)
            raise HarnessError(f"68000 error {e} at ${pc - BASE:06X} (offset in the program)")
        self.pc = self.uc.reg_read(UC_M68K_REG_PC)
        if self.fatal is not None:
            raise HarnessError(f"the program stopped at 6502 ${self.fatal:04X} (bank "
                               f"{self.fatal_bank} at $8000): {self.fatal_why}")
        if self.exited:
            raise HarnessError("the program quit")

    def press(self, *scancodes, down=True):
        for c in scancodes:
            self.poke("keys", [0xFF if down else 0], c)

    # -- the picture -------------------------------------------------------
    def palette(self):
        raw = self.uc.mem_read(0xFFFF8240, 32)
        return [int.from_bytes(raw[i:i + 2], "big") & 0x777 for i in range(0, 32, 2)]

    def screen_base(self):
        hi = self.uc.mem_read(0xFFFF8201, 1)[0]
        mid = self.uc.mem_read(0xFFFF8203, 1)[0]
        return (hi << 16) | (mid << 8)

    def indices(self):
        """The shown screen as 320x200 colour numbers."""
        data = self.uc.mem_read(self.screen_base(), 32000)
        out = bytearray(320 * 200)
        for y in range(200):
            for g in range(20):
                o = y * 160 + g * 8
                p = [int.from_bytes(data[o + 2 * k:o + 2 * k + 2], "big") for k in range(4)]
                for b in range(16):
                    bit = 15 - b
                    out[y * 320 + g * 16 + b] = (((p[0] >> bit) & 1) | (((p[1] >> bit) & 1) << 1) |
                                                 (((p[2] >> bit) & 1) << 2) | (((p[3] >> bit) & 1) << 3))
        return out

    def rgb(self):
        """The shown screen as ST colours ($0RGB), 320x200."""
        pal = self.palette()
        return [pal[i] for i in self.indices()]

    def save_png(self, path, scale=2):
        cols = self.rgb()
        rows = []
        for y in range(200):
            line = bytearray()
            for x in range(320):
                c = cols[y * 320 + x]
                r, g, b = (c >> 8) & 7, (c >> 4) & 7, c & 7
                line += bytes((r * 255 // 7, g * 255 // 7, b * 255 // 7)) * scale
            rows.extend([b"\x00" + bytes(line)] * scale)

        def chunk(kind, d):
            c = kind + d
            return struct.pack(">I", len(d)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 320 * scale, 200 * scale,
                                                                 8, 2, 0, 0, 0))
        png += chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b"")
        with open(path, "wb") as f:
            f.write(png)
