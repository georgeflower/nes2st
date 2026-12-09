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
        self.battery = bool(h[6] & 2)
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
    bank_size = 0x4000      # PRG switching unit; locations are named b<offset // bank_size>
    irq = False             # the mapper's IRQ line

    def __init__(self, cart):
        self.cart = cart
        self.prg_len = len(cart.prg)
        self.mirroring = "v" if cart.vertical_mirroring else "h"

    def prg_offset(self, addr):
        raise NotImplementedError

    def chr_offset(self, addr):
        return addr % len(self.cart.chr)

    def chr_writable(self, addr):
        return self.cart.chr_ram

    def chr_pages(self):
        """The 1 KB pages of CHR ROM the PPU can show now (for CHR ROM that
        the mapper switches; empty otherwise)."""
        return ()

    def switched_bank(self, addr):
        """The bank mapped at addr if addr is in a switched window, else None."""
        if 0x8000 <= addr < 0xC000:
            return self.prg_offset(addr) // self.bank_size
        return None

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


class Camerica(UxROM):
    """Mapper 71 (Codemasters / Camerica, BF909x): like UxROM, but the bank
    register is at $C000-$FFFF. Writes to $9000-$9FFF pick a single-screen
    nametable (only Fire Hawk does that); $8000-$BFFF otherwise does
    nothing."""
    name = "Camerica"

    def write(self, addr, value, rmw_second):
        if addr >= 0xC000:
            self.bank = value & 0x0F
            return True
        if 0x9000 <= addr < 0xA000:
            self.mirroring = "b" if value & 0x10 else "a"
        return False


class GxROM(Mapper):
    """Mapper 66 (GxROM, MHROM): a 32 KB PRG bank (bits 4-5) and an 8 KB
    CHR bank (bits 0-1), both in one register at $8000-$FFFF."""
    name = "GxROM"

    def __init__(self, cart):
        super().__init__(cart)
        self.bank = 0
        self.chr_bank = 0

    def write(self, addr, value, rmw_second):
        old = self.bank
        self.bank = (value >> 4) & 3
        self.chr_bank = value & 3
        return self.bank != old

    def prg_offset(self, addr):
        banks = max(1, self.prg_len // 0x8000)
        return (self.bank % banks) * 0x8000 + (addr - 0x8000) % min(self.prg_len, 0x8000)

    def chr_offset(self, addr):
        return (self.chr_bank * 0x2000 + addr) % len(self.cart.chr)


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


class MMC2(Mapper):
    """Mapper 9 (Punch-Out!!): one switched 8 KB bank at $8000, the last
    three fixed at $A000-$FFFF; two 4 KB CHR banks, each picked from two
    registers by a latch that flips when the PPU fetches tile $FD or $FE."""
    name = "MMC2"
    bank_size = 0x2000

    def __init__(self, cart):
        super().__init__(cart)
        self.prg = 0
        self.chr_regs = [0, 0, 0, 0]    # $0000 FD, $0000 FE, $1000 FD, $1000 FE
        self.latch = [1, 1]             # 0 = FD, 1 = FE

    def write(self, addr, value, rmw_second):
        r = addr >> 12
        if r == 0xA:
            self.prg = value & 0x0F
            return True
        if 0xB <= r <= 0xE:
            self.chr_regs[r - 0xB] = value & 0x1F
        elif r == 0xF:
            self.mirroring = "h" if value & 1 else "v"
        return False

    def prg_offset(self, addr):
        n = self.prg_len // 0x2000
        if addr < 0xA000:
            b = self.prg % n
        else:
            b = n - 3 + ((addr - 0xA000) >> 13)
        return b * 0x2000 + (addr & 0x1FFF)

    def chr_offset(self, addr):
        half = (addr >> 12) & 1
        bank = self.chr_regs[half * 2 + self.latch[half]]
        return (bank * 0x1000 + (addr & 0x0FFF)) % len(self.cart.chr)

    def switched_bank(self, addr):
        if 0x8000 <= addr < 0xA000:
            return self.prg % (self.prg_len // 0x2000)
        return None

    def chr_pages(self):
        n = len(self.cart.chr) // 0x1000
        return {(r % n) * 4 + k for r in self.chr_regs for k in range(4)}

    def ppu_fetch(self, addr):
        """The PPU fetched a pattern byte at addr (after using it)."""
        a = addr & 0x1FF8
        if addr & 0x1000:
            if a == 0x1FD8:
                self.latch[1] = 0
            elif a == 0x1FE8:
                self.latch[1] = 1
        elif addr == 0x0FD8:
            self.latch[0] = 0
        elif addr == 0x0FE8:
            self.latch[0] = 1


class MMC3(Mapper):
    """Mapper 4: two switched 8 KB banks and two fixed ones (which pair
    swaps with $C000 depends on a mode bit), 2 KB and 1 KB CHR banks, and an
    IRQ counted down once a scanline."""
    name = "MMC3"
    bank_size = 0x2000

    def __init__(self, cart):
        super().__init__(cart)
        self.select = 0
        self.regs = [0, 2, 4, 5, 6, 7, 0, 1]
        self.irq_latch = 0
        self.counter = 0
        self.reload = False
        self.irq_on = False
        self.irq = False

    def write(self, addr, value, rmw_second):
        even = not addr & 1
        if addr < 0xA000:
            if even:
                changed = (self.select ^ value) & 0x40
                self.select = value
                return bool(changed)
            r = self.select & 7
            self.regs[r] = value
            return r >= 6
        if addr < 0xC000:
            if even and not self.cart.four_screen:
                self.mirroring = "h" if value & 1 else "v"
            return False
        if addr < 0xE000:
            if even:
                self.irq_latch = value
            else:
                self.counter = 0
                self.reload = True
            return False
        if even:
            self.irq_on = False
            self.irq = False
        else:
            self.irq_on = True
        return False

    def prg_offset(self, addr):
        n = self.prg_len // 0x2000
        w = (addr - 0x8000) >> 13
        swap = self.select & 0x40
        if w == 0:
            b = n - 2 if swap else self.regs[6]
        elif w == 1:
            b = self.regs[7]
        elif w == 2:
            b = self.regs[6] if swap else n - 2
        else:
            b = n - 1
        return (b % n) * 0x2000 + (addr & 0x1FFF)

    def chr_offset(self, addr):
        a = addr ^ (0x1000 if self.select & 0x80 else 0)
        if a < 0x1000:
            bank = (self.regs[a >> 11] & 0xFE) * 0x400 + (a & 0x7FF)
        else:
            bank = self.regs[2 + ((a - 0x1000) >> 10)] * 0x400 + (a & 0x3FF)
        return bank % len(self.cart.chr)

    def switched_bank(self, addr):
        if 0x8000 <= addr < 0xE000:
            w = (addr - 0x8000) >> 13
            if w == 1 or w == (2 if self.select & 0x40 else 0):
                return self.prg_offset(addr) // 0x2000
        return None

    def chr_pages(self):
        n = len(self.cart.chr) // 0x400
        return {self.chr_offset(a) // 0x400 for a in range(0, 0x2000, 0x400)} if n else ()

    def scanline(self):
        """The PPU's A12 rose (once a rendered line, sprites at $1000)."""
        if self.counter == 0 or self.reload:
            self.counter = self.irq_latch
            self.reload = False
        else:
            self.counter -= 1
        if self.counter == 0 and self.irq_on:
            self.irq = True


class MMC3Latch(MMC3):
    """Mapper 165 (Fire Emblem, unlicensed): an MMC3 whose CHR is two 4 KB
    banks picked by an MMC2-style latch. One latch for both halves: the PPU
    fetching tile $FD or $FE of the $1000 pattern table sets it. Latch $FD:
    R0 at $0000, R2 at $1000; $FE: R1 and R4. A register holds a 1 KB bank
    number (4 KB bank = value / 4); 0 means the 4 KB of CHR RAM, which this
    class keeps after the CHR ROM in cart.chr."""
    name = "MMC3 + latch"

    def __init__(self, cart):
        super().__init__(cart)
        self.rom_len = len(cart.chr)
        if not cart.chr_ram:
            cart.chr = bytearray(cart.chr) + bytearray(0x1000)
        self.latch = 0          # 0 = $FD, 1 = $FE (power on: $FD)

    def _bank(self, half):
        r = (0, 2)[half] if self.latch == 0 else (1, 4)[half]
        return self.regs[r]

    def chr_offset(self, addr):
        v = self._bank((addr >> 12) & 1)
        if v == 0:
            return self.rom_len + (addr & 0x0FFF)
        return ((v >> 2) * 0x1000) % self.rom_len + (addr & 0x0FFF)

    def chr_writable(self, addr):
        return self._bank((addr >> 12) & 1) == 0

    def chr_pages(self):
        n = self.rom_len // 0x400
        out = set()
        for r in (0, 1, 2, 4):
            v = self.regs[r]
            if v:
                b = ((v >> 2) * 4) % n
                out |= {b, b + 1, b + 2, b + 3}
        return out

    def ppu_fetch(self, addr):
        a = addr & 0x1FF0
        if a == 0x1FD0:
            self.latch = 0
        elif a == 0x1FE0:
            self.latch = 1


MAPPERS = {0: NROM, 1: MMC1, 2: UxROM, 3: CNROM, 4: MMC3, 7: AxROM, 9: MMC2, 66: GxROM, 71: Camerica, 165: MMC3Latch}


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
            if self.nes.mapper.chr_writable(addr):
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
                self._touch(addr)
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
            self._touch(self.v & 0x3FFF)
            self.v = (self.v + (32 if self.ctrl & 4 else 1)) & 0x7FFF

    def _touch(self, addr):
        """A $2007 access puts addr on the PPU bus: latch mappers (MMC2,
        165) see it as they see the PPU's own pattern fetches."""
        if addr < 0x2000:
            f = getattr(self.nes.mapper, "ppu_fetch", None)
            if f is not None:
                f(addr)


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
            log = self.nes.ppu.log
            if log is not None:
                log.append((self.nes.cpu.cycles, "map", (addr, value, self.rmw_second_write)))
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
        mapper = self.mapper
        counts_lines = hasattr(mapper, "scanline")
        cpl = self.cycles_per_line
        line_clock = 0          # the next line whose A12 rise is due (0-239, then the pre-render line)
        clock_at = start + 260 / 3
        while cpu.cycles < end:
            cpu.step()
            c = cpu.cycles
            if counts_lines:
                while c >= clock_at and line_clock is not None:
                    if ppu.mask & 0x18:
                        mapper.scanline()
                    if line_clock < 239:
                        line_clock += 1
                        clock_at = start + line_clock * cpl + 260 / 3
                    elif line_clock == 239:
                        line_clock = self.lines - 1
                        clock_at = start + line_clock * cpl + 260 / 3
                    else:
                        line_clock = None
                cpu.irq_line = mapper.irq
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
