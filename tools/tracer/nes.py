"""Just enough NES for tracing: cartridge + mappers, a register-level PPU
(no pixels), controller, OAM DMA and frame timing. Graphics and sound are not
rendered; the point is to make the game's code run as it would on hardware so
we can see which code executes.
"""

import hashlib

from .cpu6502 import CPU

# Region timing: (CPU cycles per frame, scanlines per frame)
REGIONS = {
    "pal": (33247.5, 312),
    "ntsc": (29780.5, 262),
}

BUTTONS = {"A": 0x01, "B": 0x02, "SELECT": 0x04, "START": 0x08,
           "UP": 0x10, "DOWN": 0x20, "LEFT": 0x40, "RIGHT": 0x80}


class RomError(Exception):
    pass


class Cartridge:
    def __init__(self, data: bytes):
        if data[:4] != b"NES\x1a":
            raise RomError("not an iNES file")
        h = data[:16]
        self.sha1 = hashlib.sha1(data[16:]).hexdigest()
        prg_units, chr_units = h[4], h[5]
        self.mapper = (h[6] >> 4) | (h[7] & 0xF0)
        if (h[7] & 0x0C) == 0x08:  # NES 2.0: ignore extended fields for now
            pass
        self.vertical_mirroring = bool(h[6] & 1)
        self.four_screen = bool(h[6] & 8)
        off = 16 + (512 if h[6] & 4 else 0)
        self.prg = data[off:off + prg_units * 0x4000]
        off += prg_units * 0x4000
        self.chr_ram = chr_units == 0
        self.chr = bytearray(data[off:off + chr_units * 0x2000]) if chr_units else bytearray(0x2000)
        if len(self.prg) != prg_units * 0x4000:
            raise RomError("truncated PRG")
        self.prg_banks = prg_units  # 16 KB units


# ---------------------------------------------------------------------------
# Mappers. Each maps CPU $8000-$FFFF to a PRG offset, PPU $0000-$1FFF to a
# CHR offset, and may change mirroring.  mirroring: "v", "h", "a" (single
# screen low) or "b" (single screen high).

class Mapper:
    name = "?"

    def __init__(self, cart):
        self.cart = cart
        self.prg_len = len(cart.prg)
        self.mirroring = "v" if cart.vertical_mirroring else "h"

    def prg_offset(self, addr):
        raise NotImplementedError

    def chr_offset(self, addr):
        return addr % len(self.cart.chr)

    def write(self, addr, value, rmw_second):
        """Returns True if the write changed banking."""
        return False


class NROM(Mapper):
    name = "NROM"

    def prg_offset(self, addr):
        return (addr - 0x8000) % self.prg_len


class MMC1(Mapper):
    name = "MMC1"

    def __init__(self, cart):
        super().__init__(cart)
        self.shift = 0x10
        self.control = 0x0C
        self.chr0 = self.chr1 = self.prg_reg = 0
        self._apply_mirroring()

    def _apply_mirroring(self):
        self.mirroring = "abvh"[self.control & 3]

    def write(self, addr, value, rmw_second):
        if rmw_second:
            return False  # MMC1 ignores the second write of an RMW instruction
        if value & 0x80:
            self.shift = 0x10
            self.control |= 0x0C
            return True
        done = self.shift & 1
        self.shift = (self.shift >> 1) | ((value & 1) << 4)
        if not done:
            return False
        v = self.shift
        self.shift = 0x10
        reg = (addr >> 13) & 3
        if reg == 0:
            self.control = v
            self._apply_mirroring()
        elif reg == 1:
            self.chr0 = v
        elif reg == 2:
            self.chr1 = v
        else:
            self.prg_reg = v
        return True

    def prg_offset(self, addr):
        banks = self.prg_len // 0x4000
        outer = (self.chr0 & 0x10) if banks > 16 else 0  # SUROM 512 KB
        mode = (self.control >> 2) & 3
        bank = (self.prg_reg & 0x0F) | outer
        if mode <= 1:
            b = ((bank & ~1) | (1 if addr >= 0xC000 else 0))
        elif mode == 2:
            b = (outer if addr < 0xC000 else bank)
        else:
            b = (bank if addr < 0xC000 else (banks - 1) & 0x0F | outer)
        return ((b % banks) * 0x4000) + (addr & 0x3FFF)

    def chr_offset(self, addr):
        size = len(self.cart.chr)
        if self.control & 0x10:  # 4 KB mode
            bank = self.chr0 if addr < 0x1000 else self.chr1
            return (bank * 0x1000 + (addr & 0x0FFF)) % size
        return ((self.chr0 & ~1) * 0x1000 + addr) % size


class UxROM(Mapper):
    name = "UxROM"

    def __init__(self, cart):
        super().__init__(cart)
        self.bank = 0

    def write(self, addr, value, rmw_second):
        self.bank = value & 0x0F
        return True

    def prg_offset(self, addr):
        banks = self.prg_len // 0x4000
        b = self.bank % banks if addr < 0xC000 else banks - 1
        return b * 0x4000 + (addr & 0x3FFF)


class CNROM(NROM):
    name = "CNROM"

    def __init__(self, cart):
        super().__init__(cart)
        self.bank = 0

    def write(self, addr, value, rmw_second):
        self.bank = value & 3
        return False  # CHR only; PRG layout does not change

    def chr_offset(self, addr):
        return (self.bank * 0x2000 + addr) % len(self.cart.chr)


class AxROM(Mapper):
    name = "AxROM"

    def __init__(self, cart):
        super().__init__(cart)
        self.bank = 0
        self.mirroring = "a"

    def write(self, addr, value, rmw_second):
        self.bank = value & 7
        self.mirroring = "b" if value & 0x10 else "a"
        return True

    def prg_offset(self, addr):
        banks = self.prg_len // 0x8000
        return (self.bank % banks) * 0x8000 + (addr - 0x8000)


MAPPERS = {0: NROM, 1: MMC1, 2: UxROM, 3: CNROM, 7: AxROM}


# ---------------------------------------------------------------------------

class PPU:
    """Register behaviour only: VRAM, OAM, status flags, address latch."""

    def __init__(self, nes):
        self.nes = nes
        self.ctrl = self.mask = 0
        self.status = 0xA0  # vblank often set at power-on
        self.oam_addr = 0
        self.oam = bytearray(256)
        self.vram = bytearray(0x1000)  # 4 KB covers four-screen too
        self.palette = bytearray(32)
        self.v = self.t = 0
        self.w = False
        self.buffer = 0
        self.open_bus = 0
        self.fine_x = 0
        self.log = None   # list of (cycle, reg, value) while a screenshot is taken

    def _nt_index(self, addr):
        addr &= 0x0FFF
        table, off = addr >> 10, addr & 0x3FF
        m = self.nes.mapper.mirroring
        if self.nes.cart.four_screen:
            return addr
        if m == "v":
            return ((table & 1) << 10) | off
        if m == "h":
            return ((table >> 1) << 10) | off
        if m == "a":
            return off
        return 0x400 | off

    def _pal_index(self, addr):
        i = addr & 0x1F
        if i in (0x10, 0x14, 0x18, 0x1C):
            i -= 0x10
        return i

    def vram_read(self, addr):
        addr &= 0x3FFF
        if addr < 0x2000:
            return self.nes.cart.chr[self.nes.mapper.chr_offset(addr)]
        if addr < 0x3F00:
            return self.vram[self._nt_index(addr)]
        return self.palette[self._pal_index(addr)]

    def vram_write(self, addr, value):
        addr &= 0x3FFF
        if addr < 0x2000:
            if self.nes.cart.chr_ram:
                self.nes.cart.chr[self.nes.mapper.chr_offset(addr)] = value
        elif addr < 0x3F00:
            self.vram[self._nt_index(addr)] = value
        else:
            self.palette[self._pal_index(addr)] = value & 0x3F

    def read(self, reg):
        if reg == 2:
            if self.log is not None:
                self.log.append((self.nes.cpu.cycles, 2, None))
            v = (self.status & 0xE0) | (self.open_bus & 0x1F)
            self.status &= 0x7F
            self.w = False
            self.open_bus = v
            return v
        if reg == 4:
            return self.oam[self.oam_addr]
        if reg == 7:
            addr = self.v & 0x3FFF
            if addr >= 0x3F00:
                v = self.vram_read(addr)
                self.buffer = self.vram_read(addr - 0x1000)
            else:
                v = self.buffer
                self.buffer = self.vram_read(addr)
            self.v = (self.v + (32 if self.ctrl & 4 else 1)) & 0x7FFF
            return v
        return self.open_bus

    def write(self, reg, value):
        self.open_bus = value
        if self.log is not None and reg in (0, 5, 6):
            self.log.append((self.nes.cpu.cycles, reg, value))
        if reg == 0:
            was = self.ctrl & 0x80
            self.ctrl = value
            self.t = (self.t & 0x73FF) | ((value & 3) << 10)
            if not was and value & 0x80 and self.status & 0x80:
                self.nes.cpu.nmi_pending = True
        elif reg == 1:
            self.mask = value
        elif reg == 3:
            self.oam_addr = value
        elif reg == 4:
            self.oam[self.oam_addr] = value
            self.oam_addr = (self.oam_addr + 1) & 0xFF
        elif reg == 5:
            if not self.w:
                self.t = (self.t & 0x7FE0) | (value >> 3)
                self.fine_x = value & 7
            else:
                self.t = (self.t & 0x0C1F) | ((value & 7) << 12) | ((value & 0xF8) << 2)
            self.w = not self.w
        elif reg == 6:
            if not self.w:
                self.t = (self.t & 0x00FF) | ((value & 0x3F) << 8)
            else:
                self.t = (self.t & 0x7F00) | value
                self.v = self.t
            self.w = not self.w
        elif reg == 7:
            self.vram_write(self.v, value)
            self.v = (self.v + (32 if self.ctrl & 4 else 1)) & 0x7FFF


class Bus:
    """CPU address space. Listeners get every access for tracing."""

    def __init__(self, nes):
        self.nes = nes
        self.ram = bytearray(0x800)
        self.wram = bytearray(0x2000)
        self.rmw_second_write = False
        self.on_bank_write = None   # (addr, value)
        self.on_io = None           # (addr, is_write, value)
        self.pad_state = 0
        self.pad_shift = 0
        self.pad_strobe = 0

    def read(self, addr):
        if addr < 0x2000:
            return self.ram[addr & 0x7FF]
        if addr >= 0x8000:
            n = self.nes
            return n.cart.prg[n.mapper.prg_offset(addr)]
        if addr >= 0x6000:
            return self.wram[addr - 0x6000]
        if addr < 0x4000:
            v = self.nes.ppu.read(addr & 7)
        elif addr == 0x4016:
            if self.pad_strobe:
                self.pad_shift = self.pad_state
            v = (self.pad_shift & 1) | 0x40
            self.pad_shift = (self.pad_shift >> 1) | 0x80
        elif addr == 0x4017:
            v = 0x40
        else:
            v = 0  # APU status etc.
        if self.on_io:
            self.on_io(addr, False, v)
        return v

    def write(self, addr, value):
        if addr < 0x2000:
            self.ram[addr & 0x7FF] = value
            return
        if addr >= 0x8000:
            changed = self.nes.mapper.write(addr, value, self.rmw_second_write)
            if self.on_bank_write:
                self.on_bank_write(addr, value, changed)
            return
        if addr >= 0x6000:
            self.wram[addr - 0x6000] = value
            return
        if self.on_io:
            self.on_io(addr, True, value)
        if addr < 0x4000:
            self.nes.ppu.write(addr & 7, value)
        elif addr == 0x4014:
            base = value << 8
            ppu = self.nes.ppu
            for i in range(256):
                ppu.oam[(ppu.oam_addr + i) & 0xFF] = self.read(base + i)
            self.nes.cpu.cycles += 513 + (self.nes.cpu.cycles & 1)
        elif addr == 0x4016:
            self.pad_strobe = value & 1
            if self.pad_strobe:
                self.pad_shift = self.pad_state


class NES:
    def __init__(self, rom: bytes, region="pal"):
        self.cart = Cartridge(rom)
        if self.cart.mapper not in MAPPERS:
            raise RomError(f"mapper {self.cart.mapper} not supported yet "
                           f"(supported: {sorted(MAPPERS)})")
        self.mapper = MAPPERS[self.cart.mapper](self.cart)
        self.region = region
        self.frame_cycles, self.lines = REGIONS[region]
        self.cycles_per_line = self.frame_cycles / self.lines
        self.bus = Bus(self)
        self.ppu = PPU(self)
        self.cpu = CPU(self.bus)
        self.frame = 0
        self._frame_start = 0.0
        self.cpu.reset()

    def run_frame(self, buttons=0):
        """Run one frame, starting at scanline 0 (first visible line)."""
        cpu, ppu = self.cpu, self.ppu
        self.bus.pad_state = buttons
        start = self._frame_start
        vbl_at = start + 241 * self.cycles_per_line
        pre_at = start + (self.lines - 1) * self.cycles_per_line
        end = start + self.frame_cycles
        s0_done = False
        vbl_done = pre_done = False
        while cpu.cycles < end:
            cpu.step()
            c = cpu.cycles
            if not s0_done and ppu.mask & 0x18:
                y = ppu.oam[0]
                if y < 239 and c >= start + (y + 1) * self.cycles_per_line:
                    ppu.status |= 0x40
                    s0_done = True
            if not vbl_done and c >= vbl_at:
                vbl_done = True
                ppu.status |= 0x80
                if ppu.ctrl & 0x80:
                    cpu.nmi_pending = True
            if not pre_done and c >= pre_at:
                pre_done = True
                ppu.status &= 0x1F
        self._frame_start = end
        self.frame += 1
