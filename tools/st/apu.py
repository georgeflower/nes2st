"""NES sound (APU) on the ST's YM2149: the model the 68000 code follows,
used by the tests to check it.

The APU registers are kept as written; once a NES frame its frame counter
is run as 4 quarter-frame steps (envelopes, the triangle's linear counter)
and 2 half-frame steps (length counters, sweeps), and the result becomes
YM registers:

  pulse 1  -> YM channel A      pulse 2 -> YM channel B
  triangle -> YM channel C      noise   -> YM noise, on channel C

Pitches are converted for a PAL NES (1662607 Hz) and the ST's 2 MHz YM
(consts("ntsc"): an NTSC NES, 1789773 Hz, for the runtime).
Pulse duty cycles and the DMC are not played. NES volumes (linear) go to
YM levels (about 3 dB a step) through VOL; the triangle, which has no
volume, plays at TRI_VOL.
"""

import math

CPU = 1662607
PULSE_K = round(2_000_000 * 16 / (16 * CPU) * 4096)      # YM period = (t+1)*K >> 12
TRI_K = round(2_000_000 * 32 / (16 * CPU) * 4096)
LENGTHS = [10, 254, 20, 2, 40, 4, 80, 6, 160, 8, 60, 10, 14, 12, 26, 14,
           12, 16, 24, 18, 48, 20, 96, 22, 192, 24, 72, 26, 16, 28, 32, 30]
NOISE_PAL = [4, 8, 14, 30, 60, 88, 118, 148, 188, 236, 354, 472, 708, 944, 1890, 3778]
NOISE_YM = [max(1, min(31, round(p * 2_000_000 / (16 * CPU)))) for p in NOISE_PAL]
NOISE_NTSC = [4, 8, 16, 32, 64, 96, 128, 160, 202, 254, 380, 508, 762, 1016, 2034, 4068]


def consts(region="pal"):
    """(PULSE_K, TRI_K, NOISE_YM) for a PAL or an NTSC NES."""
    if region == "pal":
        return PULSE_K, TRI_K, NOISE_YM
    cpu = 1789773
    return (round(2_000_000 * 16 / (16 * cpu) * 4096), round(2_000_000 * 32 / (16 * cpu) * 4096),
            [max(1, min(31, round(p * 2_000_000 / (16 * cpu)))) for p in NOISE_NTSC])
VOL = [0] + [max(1, min(15, round(15 + 2 * math.log2(v / 15)))) for v in range(1, 16)]
TRI_VOL = 13


class Env:
    def __init__(self):
        self.start = False
        self.div = 0
        self.decay = 0

    def quarter(self, reg):
        if self.start:
            self.start = False
            self.decay = 15
            self.div = reg & 15
        elif self.div == 0:
            self.div = reg & 15
            if self.decay:
                self.decay -= 1
            elif reg & 0x20:
                self.decay = 15
        else:
            self.div -= 1

    def volume(self, reg):
        return reg & 15 if reg & 0x10 else self.decay


class Apu:
    def __init__(self):
        self.reg = [0] * 0x18
        self.en = 0
        self.len = [0, 0, 0, 0]           # pulse 1, pulse 2, triangle, noise
        self.env = [Env(), Env(), None, Env()]
        self.period = [0, 0]
        self.sw_div = [0, 0]
        self.sw_reload = [False, False]
        self.lin = 0
        self.lin_reload = False

    def write(self, addr, v):
        r = addr - 0x4000
        if not 0 <= r < 0x18:
            return
        self.reg[r] = v
        if r in (1, 5):
            self.sw_reload[r >> 2] = True
        elif r in (2, 6):
            p = r >> 2
            self.period[p] = (self.period[p] & 0x700) | v
        elif r in (3, 7):
            p = r >> 2
            self.period[p] = ((v & 7) << 8) | (self.period[p] & 0xFF)   # a sweep changes the low byte too
            if self.en & (1 << p):
                self.len[p] = LENGTHS[v >> 3]
            self.env[p].start = True
        elif r == 0x0B:
            if self.en & 4:
                self.len[2] = LENGTHS[v >> 3]
            self.lin_reload = True
        elif r == 0x0F:
            if self.en & 8:
                self.len[3] = LENGTHS[v >> 3]
            self.env[3].start = True
        elif r == 0x15:
            self.en = v & 0x0F
            for c in range(4):
                if not v & (1 << c):
                    self.len[c] = 0

    def _sweep_target(self, p):
        sh = self.reg[1 + 4 * p] & 7
        ch = self.period[p] >> sh
        if self.reg[1 + 4 * p] & 8:
            return self.period[p] - ch - (1 if p == 0 else 0)
        return self.period[p] + ch

    def _muted(self, p):
        return self.period[p] < 8 or self._sweep_target(p) > 0x7FF

    def frame(self):
        for _ in range(2):
            for _ in range(2):
                self._quarter()
            self._half()

    def _quarter(self):
        for c in (0, 1, 3):
            self.env[c].quarter(self.reg[4 * c])
        if self.lin_reload:
            self.lin = self.reg[8] & 0x7F
        elif self.lin:
            self.lin -= 1
        if not self.reg[8] & 0x80:
            self.lin_reload = False

    def _half(self):
        halt = [self.reg[0] & 0x20, self.reg[4] & 0x20, self.reg[8] & 0x80, self.reg[0x0C] & 0x20]
        for c in range(4):
            if self.len[c] and not halt[c]:
                self.len[c] -= 1
        for p in range(2):
            sw = self.reg[1 + 4 * p]
            if self.sw_div[p] == 0 and sw & 0x80 and sw & 7 and not self._muted(p):
                t = self._sweep_target(p)
                self.period[p] = max(0, t)
            if self.sw_div[p] == 0 or self.sw_reload[p]:
                self.sw_div[p] = (sw >> 4) & 7
                self.sw_reload[p] = False
            else:
                self.sw_div[p] -= 1

    def ym(self):
        """YM registers 0-10 for the present state."""
        r = [0] * 11
        mixer = 0x3F
        for p in range(2):
            if self.len[p] and not self._muted(p):
                tp = ((self.period[p] + 1) * PULSE_K) >> 12
                r[2 * p], r[2 * p + 1] = tp & 0xFF, (tp >> 8) & 0x0F
                r[8 + p] = VOL[self.env[p].volume(self.reg[4 * p])]
                mixer &= ~(1 << p)
        tri_p = self.reg[0x0A] | ((self.reg[0x0B] & 7) << 8)
        vol_c = 0
        if self.len[2] and self.lin and tri_p >= 2:
            tp = ((tri_p + 1) * TRI_K) >> 12
            r[4], r[5] = tp & 0xFF, (tp >> 8) & 0x0F
            vol_c = TRI_VOL
            mixer &= ~4
        if self.len[3]:
            nv = VOL[self.env[3].volume(self.reg[0x0C])]
            if nv:
                r[6] = NOISE_YM[self.reg[0x0E] & 15]
                mixer &= ~0x20
                vol_c = max(vol_c, nv)
        r[7] = mixer | 0xC0
        r[10] = vol_c
        return r
