# Plan

## Why not an emulator

A 6502 interpreter on an 8 MHz 68000 costs roughly 60 to 100 cycles per NES
instruction once fetching, dispatch and flags are counted. A PAL NES runs
about 450,000 instructions a second; an interpreter manages about 100,000.
That is 4 to 5 times too slow before a single pixel is drawn.

Translating the code ahead of time brings each 6502 instruction down to about
2 to 5 68000 instructions (15 to 25 cycles). The CPU side then gets close to
real time, and the graphics and sound get replaced with ST routines.

## Pipeline

```
 .nes ──► [1 Tracer] ──► trace.json ─┐
                                     ├─► [2 Analyzer] ──► code map + report
 game.toml (per-game config) ────────┘          │
                                                ▼
                                    [3 Translator] ──► bankN.s (68000)
                                                │
 runtime/ (dispatch, mapper, PPU/APU/input hooks, fallback interpreter)
                                                ▼
                                    vasm/vlink ──► GAME.PRG / .st image
```

## 1. Tracer (done)

Runs the ROM headless and records:

- every instruction address that runs, per bank, with a count (the counts
  show the hot loops worth replacing by hand)
- JSR targets
- targets of `JMP ($xxxx)`
- RTS and RTI that do not go back to their caller (the push-address-then-RTS
  trick)
- JSRs whose return address is thrown away (`PLA PLA`), which marks inline
  jump tables after the JSR
- TSX/TXS sites, bank-switch writes, every PPU/APU/controller access by site
- which memory regions each indexed or indirect access touches (so the
  translator knows when a pointer always points at RAM, or always at ROM)
- the NMI and IRQ handlers
- illegal opcodes (the run stops there)

Traces from several runs merge. Coverage comes from playing: button scripts,
random input, and later the play-through bot.

## 2. Analyzer (done)

- Starts from the reset, NMI and IRQ vectors plus everything in the traces,
  and follows branches, jumps and calls to find code that did not run.
- Works out which 16 KB windows hold a fixed bank, from the mapper and from
  the traces (an MMC1 game running several banks at $C000 is in 32 KB mode).
- JSRs whose return address is thrown away: reads the words after the JSR as
  a jump table, stopping at known code, at the first entry's own address, or
  at a word that is not a ROM address. No valid words means inline data
  (text, parameters) instead.
- Functions: every call, interrupt, jump-table and indirect-jump target, with
  callers and run counts. The hottest ones are where hand-written ST
  versions pay off.
- Flag liveness across calls: carry passed into a routine and flags passed
  back out of one both count. On blargg's test ROM only 14 % of the flag
  results the code produces are ever read.
- Reports what cannot be translated safely: RTS/RTI used as jumps, code in RAM
  (with where it was copied from, and whether it changes), sprite 0 and
  vblank busy-waits, overlapping instructions, pointers that reach more than
  one kind of memory, jumps into a switched bank with no known target.
- Finds the bank-switch routine (the routine that writes the bank register
  in the traces) and works out the bank for calls into a switched bank from
  the `LDA #n / JSR <switch>` before them. The rule is first checked against
  every such call in the traces and only used if none disagree. On Zelda this
  should settle the 33 calls the first report could not.
- Jump tables keep going past entries that point into a switched bank. The
  bank comes from the traces when they jumped there; otherwise the entry is
  marked bank-unknown and listed in the report.
- Bank in effect: fixed-bank code runs with whatever bank its caller
  mapped. The tracer records the bank mapped at every fixed-bank JSR/JMP;
  the analyzer carries the bank from callers into the routines they call
  (code in bank n calling the fixed bank passes n; `LDA #n / JSR <switch>`
  maps n; routines that switch banks pass on what was mapped at their RTS;
  NMI/IRQ start with any bank; a jump from fixed-bank code into banked code
  counts as the routine's exit, since that code's RTS returns to the
  routine's caller with its own bank still mapped; a handler reached
  through a jump table exits on behalf of the routine that owns the table).
- A call reached under several banks keeps only the banks where the target
  is code (it ran, or every path from it decodes cleanly for 64
  instructions). Banks where it is data are left out and listed; the
  fallback interpreter covers them if they ever turn up.
- The `LDA #n / JSR <switch>` rule reads back only past calls into banked
  code; a call to another fixed-bank routine stops it, since that routine
  may switch banks itself. Idle loops are left out
  of the check, as they see whatever bank the NMI left. It is first worked out without the trace
  data and checked against it, and only trusted if nothing disagrees. Calls
  and table entries that always run under one bank get that bank; ones that
  run under several are marked for a run-time choice in the translated code.
- Busy-wait loops (sprite 0, vblank, a RAM flag the NMI sets, a JMP to
  itself) are listed and left out of the hottest-function counts.
- Writes a draft hints file for the game config.

Still to add: importing Mesen/FCEUX code-data logger (CDL) files as coverage.

## 3. Translator: 6502 to 68000

Register layout:

```
d0 = A    d1 = X    d2 = Y        (bytes, upper bits kept clear so they
                                   work as word indexes)
a5 = NES RAM ($0000-$07FF)
a4 = cartridge RAM ($6000-$7FFF)
a6 = PPU/APU shadow state
68000 X flag = 6502 carry (move/and/or/eor leave it alone; ADC becomes addx)
```

Examples:

```
LDA $10        →  move.b  $10(a5),d0          ; N and Z come free
LDA $0300,X    →  lea     $300(a5),a0
                  move.b  (a0,d1.w),d0        ; d8(An,Dn) only reaches ±127
INX            →  addq.b  #1,d1
STA $2007      →  bsr     ppu_data_w          ; I/O addresses become hook calls
JSR sub        →  bsr     b7_E5A2             ; when the call is clean
JMP ($0000)    →  bsr     jmp_indirect        ; through the dispatch table
```

- CMP and SBC carry means "no borrow" on the 6502, the opposite of the 68000.
  A fix-up goes in only where the flag is read.
- V is computed only where BVS/BVC follows.
- No decimal mode on the NES CPU, nothing to do.
- `(zp),Y` builds a little-endian pointer from two byte reads. If the trace
  shows it always lands in RAM (or always ROM), it reads directly; otherwise
  it goes through `mem_read`.
- Each bank is translated separately, labels named `b3_8A40`.

## 4. Runtime

- Dispatch table from (bank, 6502 address) to translated code, for indirect
  jumps. A miss falls back to a small 6502 interpreter that logs the address
  so the next build translates it.
- Mapper registers (MMC1's serial writes) update the current bank.
- NMI runs from the ST VBL. PAL NES is 50 Hz like a PAL ST, so the pace
  matches.
- $4016 reads return joystick/keyboard state through a fake shift register.

## 5. Hooks: where the ST-native work lives

```
ppu_ctrl_w  ppu_mask_w  ppu_status_r  ppu_scroll_w
ppu_addr_w  ppu_data_w  ppu_data_r    oam_dma
apu_w(reg)  frame_end
```

Two back ends:

- **Generic**: shadow nametables and OAM, redraw only changed tiles, software
  sprites with masks, Timer B for split screens. Slow, but works for any game.
  Used to bring a new game up.
- **Replace**: the game config swaps whole NES routines for native ones (room
  drawing, sprite routines, a .ym music player). This is where the speed
  comes from.

## 6. Per-game config

```toml
[game]
rom = "zelda_pal_rev1.nes"   # never committed
mapper = "mmc1"
target = "stfm"              # or "ste"

[replace]                    # NES routine → native ST routine
"b6_8A00" = "st_draw_room"
"b7_E625" = "st_music_tick"
"b7_FF6A" = "st_oam_upload"

[hints]
jump_tables = ["b5_9C38:12"] # address:entries
sprite0_poll = "b7_E4D0"     # skip the busy-wait, split by timer instead
stack_tricks = ["b1_A112"]   # keep the real 6502 stack for this routine

[display]
mode = "overscan"            # or "crop:8,232"
palette = "zelda.pal.map"
```

(Addresses above are made up to show the format.)

## Budgets

- CPU: a PAL NES frame is about 33,000 CPU cycles, an ST frame about 160,000:
  about 14 ST cycles per average 6502 instruction. Translated code costs 15 to
  25. A game that keeps the NES CPU busy all frame will not keep up, but most
  sit idle for 30 to 50 % of each frame, and hot loops can be replaced.
- Memory: translated code is 3 to 4 times larger than the 6502 code. A plain
  520 ST leaves about 406 KB for a program started from the desktop. Rarely
  used banks can be loaded per level.

## Milestones

Test game: Zelda 1 (MMC1, fixed last bank). The finished hand port gives
something to compare against, and its native drawing and music code can plug
straight into the "replace" back end.

1. ~~Tracer~~ done.
2. ~~Analyzer~~ done.
3. Translate the fixed bank, run it on the PC under a 68000 emulator
   (Musashi) and compare RAM after every frame with the tracer's own 6502.
4. All banks, interpreter fallback, MMC1. Game logic matches frame for frame.
5. Generic PPU back end on Hatari: title screen and overworld, slowly.
6. Replace back end with the native Zelda routines: full speed on a real
   520 STFM.
7. Second game to prove the framework: Faxanadu (also MMC1, and it scrolls,
   so it tests the hard path).

Step 3 matters most: comparing RAM every frame finds translation bugs long
before any graphics work.
