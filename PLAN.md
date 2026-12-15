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

## 3. Translator: 6502 to 68000 (working on test programs)

`tools/translator`, with the runtime in `runtime.py`. Register layout:

```
d0 = A    d1 = X    d2 = Y   bytes, upper 24 bits always clear so they work
                             as word indexes (no moveq with values >= $80)
d3 = V    nonzero = set
d4 = N/Z  low byte zero <=> Z; N in bit 15 (ext.w), so BIT can set N and Z
          from different values
d5 = C    $00 or a value with bit 7 set (add.b d5,d5 copies it to X)
d6 = S    6502 stack pointer (byte)
d7, a0, a1 = scratch
a2 = NES stack page   a3 = PRG bank at $8000   a4 = cartridge RAM
a5 = NES RAM          a6 = runtime variables (bank number, I/D flags)
```

Examples of the output:

```
LDA $10        →  move.b  $10(a5),d0          ; N and Z come free
LDA $0300,X    →  lea     $0300(a5),a0
                  move.b  0(a0,d1.w),d0       ; d8(An,Dn) only reaches ±127
ADC #$01       →  moveq   #$01,d7
                  add.b   d5,d5               ; carry into X
                  addx.b  d7,d0
                  scs     d5                  ; only if C is read later
CMP #$03       →  cmp.b   #$03,d0             ; when only the next branch
BNE $C052      →  bne.w   b3_C052             ; reads the flags
STA $2007      →  movea.w #$2007,a0
                  move.b  d0,d7
                  jsr     io_write
JSR sub        →  subq.b  #2,d6               ; S moves as on the 6502
                  jsr     b7_E5A2
JMP ($0002)    →  word at $0002 into d7, jmp dispatch
```

- Flags are produced only where the analyzer's liveness says they are read.
  When only the branch right after reads a flag (and nothing jumps to the
  branch), the branch tests the 68000 condition codes and the flag is not
  stored. CMP/SBC carry is "no borrow" on the 6502: scc instead of scs.
- Memory: RAM, cartridge RAM and ROM are read directly when the address is
  fixed or the indexed range stays in one region. `(zp),Y` and `(zp,X)` read
  directly when the traces show the instruction only ever touched RAM (or
  cartridge RAM); otherwise `mem_read`/`mem_write` sort it out at run time.
  I/O and mapper addresses go to `io_read`/`io_write`. Read-modify-write on
  a mapper register writes the old value first, as the 6502 does (MMC1
  reset tricks rely on it).
- Calls: JSR keeps S in step (`subq.b #2,d6`, RTS adds it back) but the
  return address lives on the 68000 stack. JSRs whose return address the
  callee pulls (jump tables after the JSR, inline data) push it on the NES
  stack for real and jump. RTS used as a jump pulls the address and goes
  through the dispatch table.
- Calls and jumps into $8000-$BFFF whose bank depends on the caller go
  through the dispatch table, keyed by (bank mapped now, address).
- Busy-waits become hook calls: vblank wait, sprite 0 wait (set or clear),
  idle loops (JMP to itself, or waiting for a RAM flag the NMI changes).
- Code with no translation (a dispatch miss, or a jump into code the traces
  never found) goes to the fallback interpreter (`interp.py`): a 6502
  interpreter in 68000 with the same register layout. It goes back to
  translated code at the first JMP, JSR or branch whose target has a
  dispatch entry (busy-wait loops get one, so their hooks still run). JSR
  works as in translated code; a JSR to a routine that pulls its return
  address (from the traces) becomes a jump, and an RTS the traces saw used
  as a jump pulls the address. Each entry calls `hook_interp` with the
  address, so the host can log what to trace next; VAR_ICOUNT counts the
  instructions.
- Not supported yet: 32 KB PRG switching (so not blargg's ROM), RTI used as
  a jump, RTS used both as a return and a jump (both are reported).

Tracer pictures (`--shots N`): the PPU state is copied at the start of a
frame, scroll writes during the frame are logged by CPU cycle, and the frame
is drawn line by line afterwards. Good enough to check where a trace is in
the game; a first piece of the PPU work in step 5.

## 3b. Test bench (working on test programs)

`tools/bench`: Unicorn runs the 68000 code, the tracer's NES runs the 6502
code with the same buttons, and RAM is compared after every NMI.

- The 68000 main code runs until a wait hook; then a frame passes and the NMI
  handler runs (if enabled). Sprite 0 waits follow where the frame is
  (before or after the NMI), so they only cost an NMI when the 6502 would
  also have passed one.
- Hooks are `rts` stubs in high memory caught by a Unicorn code hook and
  handled in Python: the PPU, controllers and mapper of a second tracer NES
  stand in for the hardware. Mapper writes move a3.
- Buttons: the 6502 side logs what the controller latches at each $4016
  write, and the 68000 side latches the same values in the same order. A
  long NMI (Zelda while loading) can read the controller in a later frame
  than it started in, so going by frame numbers was not enough.
- Stack-page bytes last written by a JSR or an interrupt on the 6502 are not
  compared (the 68000 keeps return addresses on its own stack).
- Both sides log the last writer of every RAM byte, so a difference names
  the 6502 instruction on each side.
- `--omit-every N` leaves every Nth instruction untranslated, so the
  interpreter runs it: a test of the interpreter on a real game (Zelda with
  every third instruction left out: 9000 frames match, 22 million 6502
  instructions interpreted, entered from 256 places). The tests
  run the random instruction programs entirely through the interpreter.
- Unicorn 2 aborts on the first instruction that reads the old flags (addx,
  btst) until SR has been written once; the bench writes SR at start.

The built-in assembler (`tools/m68k/asm.py`) is used because building vasm
was not possible in the build environment; the output is vasm-compatible.

## 4. Runtime

- Done: dispatch (binary search over a sorted table), `mem_read`,
  `mem_write`, `zp_ptr`, `php_get`, `plp_set`, the fallback interpreter.
- Done (`tools/st`): mapper registers (MMC1's serial writes, UxROM, AxROM)
  update the current bank and the mirroring; $4016 reads return the
  keyboard/joystick state through the NES shift register; the PPU
  registers, VRAM, palette and OAM DMA are emulated at register level.
- The NMI runs on the main thread when the game waits for it (idle loop,
  vblank or sprite 0 wait), after the next ST VBL. PAL NES is 50 Hz like a
  PAL ST, so the pace matches when the drawing keeps up. The same order as
  the test bench, so what the bench checks is what runs on the ST.

### The ST program (step 5, started)

`python -m tools.st` builds `ZN2A###.ST` floppy images with the program in
AUTO. Layout: 68000 code, then the PRG (and CHR) ROM as data, everything
else in the BSS (NES RAM, cartridge RAM, CHR RAM, nametables, two screens,
stack). The source is assembled at two addresses and the longs that differ
make the GEMDOS relocation table.

Generic drawing, per frame, in software:

- Background line by line from the nametables, 33 tiles a line (fetched
  once per tile row), planes written as bytes; fine X scroll shifts four
  planes at once in a long and writes them with `movep.l`.
- Colours chosen so that planes 0/1 are the tile bytes and planes 2/3 the
  palette bits masked by the pixel, so no lookup per pixel.
- Sprites masked into the screen with `movep.l`, 4 planes at a time.
- Double-buffered screens, swapped (with the palette) in the VBL.

First build (ZN2A001): Zelda's title screen and the overworld drew right on
the author's Hatari, but very slowly, and walking into the first cave
stopped with the red screen. Profiled in Hatari (`tools/st/hatari.py`):
drawing every line again cost about 2 M cycles a frame (12 VBLs).

Second build: only what changed is drawn.

- A background copy of the picture (`bgbuf`). Nametable and attribute writes
  mark the nametable rows they change (a write of the same value marks
  nothing); a pattern table write, or a change of scroll, split, pattern
  table base or mirroring, redraws everything.
- Each frame the lines that changed are copied to the hidden screen, the
  sprites of two frames ago are taken off by copying the background back
  over them, and the sprites are drawn again (planes from the tile bytes
  for sprite palette 0, table look-ups for the others).
- The new screen address is written as soon as the picture is done; the
  shifter takes it at the next VBL, and the VBL handler sets the colours.
  That allows 50 frames a second instead of 25.
- On the moving test ROM (tiles, attributes, two sprites and the scroll
  change every few frames) this runs at 35 frames a second in Hatari.

Still slow: a scroll (Zelda's screen-to-screen scrolling) draws everything
every frame. Next:

1. Done: the cave. `--compare` with the author's recording that walks in found
   the ST code innocent. Built from `all.json` (which has been in the
   cave) the ST program matches the 6502 for 3000 frames, through the
   cave. Built from `z1.json` alone (never in a cave) the bench fails the
   same way as the ST: in frame 1560 the translated code jumps to b1:9085,
   which is not code. The bench's new parting report showed why: a call
   to Zelda's jump-table helper (b5:9082) that no trace ran was translated
   as a normal call, so the helper read its table address from an empty
   NES stack. Fixed in the analyzer: every call to a routine that a trace
   saw throwing its return address away is treated the same, and the
   words after it are read as a jump table. On Zelda with `z1.json` that
   finds 7 more such calls and 15 more tables.

Zelda in Hatari (EmuTOS, the program playing a recording by itself):

- Title screen: 16.7 frames a second. 44 sprites (the waterfall and the
  leaves) take most of the time.
- Walking on the overworld: about 45 frames a second; with four octoroks
  and Link: 23. Per frame: sprites about 100,000 cycles, the game's own
  code about 80,000, putting the background back under sprites 20,000.
- Vertical scrolling: 26 frames a second (every line drawn again).
- Found and fixed while doing this: during vertical scrolling Zelda waits
  for sprite 0 inside its NMI handler, and the frame's scroll was taken
  after the handler, so the status bar vanished. The frame now starts at
  the first sprite 0 wait in the handler. The split line needs the game's
  delay after the hit (`--split-delay`, 18 for Zelda).
- Bank switching was 8 % of the time: five MMC1 writes through the general
  I/O routine for every switch. The translator now turns the
  `STA / LSR A` x4 / `STA` sequence into one call (io_mmc1_5).
- Sprites: 12 generated inner loops (on a byte / shifted / across two
  bytes, palette 0 or not, flipped or not), one rectangle per sprite to
  put the background back. Zelda moves its sprites between OAM slots every
  frame, so skipping unchanged sprites by slot does not work. By content
  it does: each screen keeps a list of the sprites drawn on it (OAM bytes,
  lines, rectangle); this frame's sprites are matched to it through a
  64-way hash, and a matched sprite stays unless its 8-line bands are
  marked (sprites going or coming there, background lines copied). The
  title screen went from 16.7 to 24 frames a second; in play, with
  octoroks and a flashing Link, it saves little.
- Frame skipping (`--max-skip`, default 1): when a frame took two VBLs or
  more, the next one runs without a picture. The game's own code and I/O
  take about half a frame, the picture more than the other half, so this
  is what brings the game nearer its speed: title 33, play 31, vertical
  scrolling 29 NES frames a second (it was 24, 22 and 26).

Translator tuning (general, for all games):

- Profiled by 6502 instruction kind: calls and returns 15 %, branches
  15 %, indexed loads/stores about 20 %, PHP/PLP 4 %. The code for each
  instruction is already short (a call is four 68000 instructions), so
  there is no single big win: straight translation of a 6502 working a
  full frame costs about 5 to 6 ST cycles per 6502 cycle.
- Done: a 256-entry cache in front of the dispatch table search (it was
  3 % of the time and is gone from the profile); `(zp),Y` reads from ROM
  without a call; a `lea` for an indexed access is not repeated when the
  instruction before used the same table; PPU register writes through a
  jump table instead of a chain of compares.
- Zelda in play: 30.9 -> 32.7 NES frames a second. The game's code is now
  about 95,000 cycles a frame, I/O about 25,000, drawing the rest.

Next:

Sound (done): the APU's registers are kept as written; once a NES frame
the frame counter runs (4 quarter-frame steps: envelopes and the
triangle's linear counter; 2 half-frame steps: length counters and
sweeps) and the result is written to the YM (pulse 1 -> A, pulse 2 -> B,
triangle -> C, noise -> the noise generator on C). The model in
`tools/st/apu.py` and the 68000 code are checked against each other on
random register writes, every frame. Not yet: duty cycles (the YM only
has square waves), the DMC, music at its own pace when the game is slow.

Drawing, round three:

- Sprites behind the background: 12 more generated loops; the sprite's
  mask is cut by the background's opaque pixels, read from bgbuf.
- The parts above and below the split are judged separately: Zelda's
  status bar is no longer drawn again while the play area scrolls.
- Vertical scrolling: when a part only moved up or down, its lines are
  moved in bgbuf (about 600 cycles a line against about 2,000 to draw
  one) and only the new lines are drawn. Zelda's vertical screen scroll
  went from 10-18 to 26-33 frames a second, matching the tracer's
  pictures pixel for pixel all the way.
- Not done: the 8-sprites-a-line limit. Showing all 64 looks better than
  the NES's flicker, and the tracer's pictures do the same.

Drawing, round four (horizontal scrolling, the way the hand-written
Zelda port does it: in 16-pixel steps):

- `--hscroll-step 16`: while a part's sideways scroll changes from one
  frame to the next, it is rounded down to 16 pixels (fine x 0, coarse x
  even). A move is then a whole number of bit-plane words: each line of
  the part is moved in bgbuf with movem (one word, the usual step: 3 x 40
  bytes) and only the 2 new tile columns are drawn (`line_cols`, with
  `build_some` building only those tiles). When the scroll stops the exact
  value is used again. Sprites keep their exact place.
- Dirty rows became dirty tiles: a long per nametable row, a bit per
  column (attributes: 4 columns of 4 rows). A row is drawn again only if
  a dirty tile is on show, and with no fine x only those tiles. Zelda
  writes the next room's columns just off the screen every frame, which
  used to redraw the whole play area each frame.
- Two old bugs found by new tests: `par_both` was only cleared when the
  part below the split moved, so without a split the vertical line moving
  never ran; and the vertical path lost rg_y across bg_region (it read d5
  after the call). The moving split test never moved (its main loop
  cleared the frame counter); fixed, and three sideways tests added.
- Zelda in Hatari, walking left into the next screen: 6-7 frames a second
  before, 22-34 now (the slow windows are the frames where the split goes
  off and on at the start and end, each drawing all 200 lines). Exact
  (step 1) still matches the tracer pixel for pixel through the scroll.

Line keys (round four, part two): every line of bgbuf has a key saying
what it shows: v & $73FF in the low word, and in the high word the pages
of its nametable and of the next one (only when some of that one is on
show), fine x and the pattern table (-1: unknown; after a pattern table
write or a blank background all are -1). When a part has to be drawn
again, a line whose key is unchanged is left alone (only tiles written
this frame are drawn). The vertical move carries the keys along with the
lines; the sideways move sets them. Zelda switches the split off for a
few frames at the start of a screen scroll and changes the mirroring:
those frames used to draw all 200 lines twice, now nothing. One full
redraw is left at the end (the room changes nametable page). Walking
left into the next screen: 29.5-32.5 frames a second in Hatari.

Sprites, round two: a sprite cache (SC_N = 32 entries of 16 lines x 8
bytes: colour planes and mask, flipped as needed, 4 KB). The key is the
pattern offset, palette, horizontal flip and height; the entry is a hash
of those. Vertical flip and clipping read the lines in another order
(rowtab now holds cache offsets). The cache is emptied when sprite_plan's
signature (sprite colours, pattern table and size bits, chr_gen)
changes. The 24 drawing loops became 6 (on a byte / shifted / across two
bytes, in front / behind): flip and palette are done once, when an entry
is made. Code is 3 KB smaller, so memory use is up only about 1 KB.
Zelda walking: 91 % of sprites come from the cache, about 400 cycles a
sprite line instead of 620 (setup included); 34 -> 36 frames a second.
The pictures are the same as before, pixel for pixel, against the
tracer. Everything is generated by the tool: nothing per game.

Next, drawing: copy_lines is now the biggest single cost while scrolling
(every line of the play area changes, about 650 cycles a line). Moving
the lines on the screen itself would save it, but the back screen is two
frames old and has sprites on it.

Second game: Faxanadu (US PRG1, NTSC, MMC1, CHR RAM, 256 KB). Traced with
a button script (`play.txt` style: title, intro, the gate, the first
town) and built with nothing written for it. What it needed, all generic:

- Region: the builder takes the trace's region; NTSC gets a 60 Hz screen
  ($FF820A bit 1, put back on exit) and NTSC sound pitches
  (`apu.consts("ntsc")`). `tools.st.hatari --hz 60 --memsize 1`.
- Waits on RAM compared with a constant or another RAM byte (LDA/CMP/Bcc
  back) are idle loops in the analyzer. Idle loops now yield when the
  branch goes back (before: before the load, which ran the NMI too early
  when the loop would not have waited at all).
- Loops that only read RAM and call only functions that only read, each
  time round starting with a read: `hook_wait` (yields on the main thread,
  does nothing in the NMI handler).
- PLP followed by a branch: the "free flag" short cut does not apply.
- PHA, x, PHA, RTS falling through: a jump (`pushed_jump`).
- Far call (push return constants, push target, RTS): `far_call` turns it
  into `jsr dispatch` + `jmp` to the return address + 1; RTSs the traces saw
  go only there are plain returns (`returns_to_far_call`).
- JSR with data after it, whose callee pops the return address and pushes
  one past the data: `inline_return` finds where the traces saw it come back
  and makes the JSR a real call followed by a jump there.
- Test: `test_stack_tricks` (a ROM with all of these, RAM checked against
  the 6502 every NMI). Zelda still matches for 3000 NMIs.

Per-NMI RAM compare does not work for Faxanadu: its main thread does the
game work and the NES interrupts it anywhere, while the ST only runs the
NMI where the game waits; frame counters and the like drift. The picture
check (`--check` with the button script) and Hatari are the tests for it.

Faxanadu options: `--split-delay 8 --top 16` (status bar fully on screen).
Hatari, 1 MB: intro 51.6, the first town 53-60 frames a second (60 Hz).

Memory (done): Faxanadu needed 464 KB, a 520 ST has ~406 KB free.
- The second screen is TOS's own (Physbase at start; the test build still
  has two): 32 KB less for every game. Zelda: 354 KB.
- Packed banks: `--mem-limit` (default 400 KB). Over it, the builder
  packs ROM banks (tools/st/lz.py: literal runs, near and far copies,
  parsed optimally; Faxanadu's banks pack to 3-90 %) in the order of the
  traces' `bank_frames` (frames each bank was run or read in, new in the
  tracer), and set_bank unpacks a packed bank into one of N 16 KB slots
  (the oldest one goes). N = 1, 2 or 3, whichever leaves the fewest
  traced frames in packed banks. bank_tab/bank_cold tables; `prg` is
  worked out so prg + fixed * $4000 is the fixed bank's data.
- Faxanadu: 398 KB, banks 0, 1, 2, 4, 6, 8, 9, 10, 11 packed, 1 slot; in
  Hatari with 512 KB: title, the town, 40-60 frames a second; lz_unpack
  about 400,000 cycles a bank (2.5 VBLs).
- Tests: LZ round trip; a UxROM ROM reading all its banks each NMI with
  every bank packed (1 slot) and two packed (2 slots), RAM against the
  6502.
- Code bytes never read as data could also go (~20 KB in Faxanadu), but
  they sit between data; not needed yet.

Next for Faxanadu: more traces (the rest of the game); code no trace ran
is translated where the analyzer finds it, else interpreted.

Third game: Kid Icarus (USA/Europe Rev 1, NTSC, MMC1, 128 KB, CHR RAM).
Traced with a button script (title, menu, start, stage 1-1) and 3000
frames of random buttons. What it needed, all generic:

- Code in cartridge RAM that changes (a jump table the game rewrites):
  left to the interpreter (`ram_code_changed`).
- The NMI handler far-calls through `JMP ($6FFA)` after pushing a return
  address: `jump_call` (with JSRs allowed between the pushes and the JMP).
- Busy loops that store constants: still read-only waits.
- JSRs whose return address is sometimes dropped (PLA PLA, JMP away) and
  sometimes used: real calls; the instruction that drops the frame drops
  the 68000 return address too (`mixed_drop`, the tracer's `drop_sites`).
- The main loop works until the NMI sets a flag (`80A7: JMP 8095`, the
  flag read in a function it calls). The tracer now records, for every
  NMI, the last loop (a branch or JMP back whose target runs straight on to
  it) the main thread went round before the NMI, counted when the main
  thread gets back to that branch before any other loop goes round
  (`nmi_loops`). Loops with at least max(3, frames/100) such NMIs get
  `hook_wait` on the way back. hook_wait now waits for a VBL on the ST
  (tick != last_tick) and in the test build lets a frame pass every 256th
  time.
- `PHA PHA` of a return address, then a branch to code ending in RTS
  (a loop that uses RTS to go back): the tracer records the RTSs that make
  matching JSR returns (`rts_returns`); an RTS that only ever jumped is a
  pop-jump even if its function is called with JSR.
- Test: `test_nmi_comes_in_on_a_busy_loop` (both, RAM against the 6502 for
  30 NMIs). Zelda still matches for 3000 NMIs; Faxanadu's picture checks
  at 600/1500/3000 frames still match.

Kid Icarus results: the picture matches the NES at 600, 1500 and 3000
frames apart from enemies a frame or two out and the top lines; 306 KB
loaded (no packed banks); Hatari, 512 KB: title 28.7, stage 1-1 27.2
frames a second (of 60). Game code (b7, b2, b4) is about 40 % of the time
in play, sprites about 25 %.

Fourth game: Punch-Out!! (USA, NTSC, MMC2, 128 KB PRG + 128 KB CHR ROM).

- Tracer: MMC2 and MMC3 mappers (MMC3's IRQ counter clocked once a
  rendered line at cycle 260, and on the pre-render line). Mappers have
  `bank_size` (8 KB for these two): locations are b<8 KB bank>.
  `switched_bank()` for bank_frames, `chr_pages()` for the new
  `chr_frames` (1 KB CHR pages a frame could show).
- Pictures: FrameState keeps a copy of the mapper; mapper writes go into the
  frame's log and are applied line by line; CHR is fetched through the copy
  (MMC2's latches flip on $xFD8/$xFE8 fetches; the frame is drawn once first
  so the latches start where the last frame left them). Background fetched
  a tile at a time, sprites line by line.
- Analyzer: windows of the bank unit (`U`), `fixed`, `switched`,
  `fixed_start`/`fixed_off` (the fixed banks from the last switched window
  up are one run of PRG), `win_of`, `is_switched`. BankFlow only with one
  switched window. A vblank wait may rewrite constants to $2000/$2001 each
  time round (Punch-Out!!).
- Translator/runtime: a3 points at the window at $8000 (16 or 8 KB); a
  second switched window (MMC3 $A000) is read through mem_read
  (`bank2_ptr`, VAR_BANK2 in the dispatch key); fixed area at
  prg + fixed_off. `find` works out the key of an address in the fixed
  banks from the address.
- ST: MMC2 mapper writes (PRG, 4 CHR registers, mirroring). The whole CHR
  ROM is in the program; `half_base` gives a half's 4 KB bank from the
  registers and the latch bits; build_some takes pattern pointers from four
  1 KB pages (`bg_pg`), flipping them at a $FD/$FE tile; `lat_pass` works
  out the latches at every line (rows' last $FD/$FE tile, cached per
  nametable row until written; sprite events sorted by line); line keys
  carry the row's latches; sprites take their bank from the latch at their
  top line (the sprite cache key has the bank). CHR register changes redraw
  everything.
- Memory: 428 KB as it is. No RAM at $6000 on MMC2 boards (and no code
  touching it): no wram; no 8 KB CHR copy when the CHR is banked; stack
  4 KB. Banks used in more than a quarter of the frames are never packed;
  PRG banks 1-6, 9, 10, 12 packed (1 slot): 405 KB; then 17 of the 32 CHR
  banks packed with 4 slots (`choose_chr_plan`, `chr_fix` unpacks the
  banks the registers pick, at the start of a picture): 399 KB, which runs
  in Hatari with 512 KB (EmuTOS). 404 KB did not.
- Tests: Mmc2Test (picture with latch tiles in the nametable and a $FD
  sprite, plain and with every CHR and PRG bank packed; RAM against the
  6502 with 8 KB banks switched every NMI).
- Results: title, opponent screens, the Glass Joe fight match the tracer's
  pictures (an animation frame or two out); Hatari 512 KB: 55 frames a
  second on the menus, 22-30 in the fight (sprites are most of the time).

- Writes to $4011 (the DMC's DAC) are left out of the translation: samples
  are not played, and Punch-Out!!'s speech loop at the start took four
  times as long as on the NES with them going through io_write.

Fifth game: Little Nemo: The Dream Master (Europe, PAL, MMC3, 128 KB PRG +
128 KB CHR ROM).

- Analyzer: MMC3 windows $8000 and $A000 switched (BankFlow off with two
  switched windows; the traces and run-time dispatch do it). A $2002 loop
  that waits for the vblank flag to go (BMI back) is not a vblank wait:
  reading the flag clears it.
- Runtime: MMC3 mapper writes (bank select, R0-R7, mirroring, IRQ latch,
  reload, on/off). set_bank2 for $A000 (bank2_ptr, VAR_BANK2 in VARS+16,
  also in the dispatch cache key). With packed banks both windows share
  the slots (`bank_get`; a slot a window shows is never taken; two slots
  at least). The start-up code set a6 only after the banks and left d6
  with high bits set (S in d6.w as an index went 8 KB off): fixed.
- CHR (MMC3): chr_pages3 makes the eight 1 KB page pointers from R0-R5 and
  bit 7 of the bank select; chr_top after the NMI, chr_bot after the
  IRQs; cur_pg for the part being drawn; line keys say which; sprites
  whose top line is below the split take chr_bot. Any change to either
  set draws everything again. 1 KB pages packed with 16 slots
  (`chr_get3`, LRU by frame, chr_sl for the slot of a page).
- IRQ: after the NMI, while the IRQ is on with a latch, up to three IRQs
  run (first at the latch's line, then +latch+1); the first makes the
  split. Little Nemo: IRQ at 190 (status bar scroll and CHR), 198 (more
  CHR).
- Tasks: Little Nemo runs its game as tasks with their own stacks in page
  1: JSR yield keeps S (TSX) and jumps to the scheduler, which resumes a
  task with TXS + RTS. The tracer now keeps the JSR frames a TXS leaves
  (`txs_dropped`); a JSR whose frame a TXS left and whose return address
  an RTS later jumps to is a task switch. Then every JSR/RTS goes through
  the NES stack (translator `task` mode, the interpreter too), all JSR
  continuations are dispatch targets, and the stack tricks are not
  needed. inline_return no longer takes the address right after the JSR.
  Test: `test_tasks_with_their_own_stacks`.
- Tracer: `bank_seq`, the banks every frame maps (mapper writes that
  change a switched window), for `unpacks()`, which the bank plan uses to
  pick banks and slots (packing both of the banks Little Nemo maps every
  frame at $A000 with two slots would have unpacked 1700 times).
- Memory: 415 KB as it is; PRG banks 1-6, 8, 9, 11 packed with 2 slots
  (5 unpacks over the trace), 96 CHR pages packed: 399 KB.
- Tests: Mmc3Test (picture with the IRQ split changing CHR banks, plain
  and everything packed; RAM with both windows switched every NMI).
- Results: title, intro, the first level and its dialogue match the
  tracer's pictures apart from sprite colours (the nearest of the ST's 16)
  and sprites at the split line; Hatari 512 KB: 46 frames a second on the
  title, 37 in the level (PAL, 50).

Next: speed (sprites are a third of the time in Punch-Out!!'s fights: a
bigger sprite cache), more traces of all five games (other levels and
opponents), MMC3's other PRG mode.

1. Done, small left-overs: io_read/io_write save only the registers each
   path uses (PPU writes: two instead of four; $2007 first in the
   compare chain), PHP and PLP inline (PLP sets only the flags still
   needed). Measured: title 34.3 -> 34.7 frames a second, play unchanged
   at 31.4 (the frames still fall on the same VBLs).
2. Horizontal screen scrolling: done (round four above).
2. Vertical scrolling draws every line each frame: move the lines that
   are still on screen instead.
3. Sprites behind the background, the 8-sprites-a-line limit, sound.
2. Zelda in Hatari: where the time goes now (game code against drawing).
3. Scrolling: move what is on the screen and draw only the new column/row.
4. Sprites behind the background, the 8-sprites-a-line limit, sound.

### Hand-written routines for common patterns (Dec 2026)

Goal: generic speed-ups that help every game, no per-game work. Measured in
Hatari with autoplay scripts: NES frames reached between two VBLs (fair,
since a faster build gets further into the game in the same time).

Done:
- `ram_exits`: ROM code entered from RAM/WRAM code goes into the dispatch
  table. Kid Icarus called the interpreter's `find` about 3200 times per
  100 frames (11% of the time); now about 230. Kid Icarus in play: 34.2 ->
  43.0 and 27.8 -> 37.0 frames a second (two windows).
- Direct entries for fixed I/O addresses (`io_w2000`..`io_w2007`,
  `io_r2002`, `io_r2007`, `io_r4016`).
- VRAM fill loops -> `ppu_fill` (writes nametable runs straight into
  ntram, marks only changed bytes via `nt_mark`). Checked against the
  plain translation: NES RAM and ntram the same for 800-1500 NMIs in
  Super Mario Bros., Kid Icarus, Dragon Power and Faxanadu.
- `LDA (zp),Y` from ROM: no `tst.w` (the `add.w` already set N).
- Pullers fix: routines the traces saw being called are not taken for
  "pulls its return address" routines (Kid Icarus crashed at $8092).

Frames reached, VBL 300 to the end of the window (before -> after):
Super Mario Bros. 385 -> 387, Faxanadu 1834 -> 1861, Little Nemo 2985 ->
3002, Dragon Power 2116 -> 2128, Fire Emblem 650 -> 657.

Looked at and left: sprite drawing. The inner loop is bound by the
`movep` read-modify-write of the screen (about half its time); the shifts
and masks could lose about 5% of it with a rotate trick, 1-2% of a frame.
Pre-shifted sprites would need 8 times the cache. Not worth it now.

What still costs the most is drawing the background while it scrolls
sideways (`line_fx`, 55-64% in Super Mario Bros.): each new fine-scroll
position redraws every line. `--hscroll-step 8` or `16` is the way out
for now (Super Mario Bros. 9 -> 22 frames a second at 8); reusing the
lines shifted by whole bytes is the next step.

Fixed (Dec 2026): Tetris stopped with "the nmi handler was not found":
its NMI vector points into the switched window ($8005). The handler's
bank now comes from the traces' interrupt list.

MMC1 CHR ROM banks (Dec 2026): Tetris showed the wrong tiles. MMC1 boards
with CHR ROM (not CHR RAM, as Zelda) had only the first 8 KB, never
switched. Now `mmc1_apply` copies the 4 KB banks in effect into `chr` when
they change (`chr4_lo`, `chr4_hi`). Tetris runs at 60 frames a second in
play. Test: `Mmc1ChrTest` (4 KB mode, a switch, then 8 KB mode).
`inputs/tetris.txt` gets it from the title into a game.

Scrolling sideways, lessons from a Super Mario Bros. session (Dec 2026).
All generic:
- region_h moves lines by whole tiles: words for even tiles, bytes with
  movep for odd ones (rg_bym), so 8-pixel steps no longer redraw every
  line. `--hscroll-step` now defaults to 8 (CLI and menus; saved menu
  settings of 1 become 8).
- lblank: per line, 0 not known, 1 all colour 0, 2-32 not empty (looked
  at again after that many moves). Empty lines are not moved, and not
  marked for copying to the screens unless a new column puts something on
  them. A line drawn by bg_region, a vertical move, or forget_keys makes
  it not known again. (movep sets no flags: a tst.l after it.)
- Pacing: a late frame no longer waits for the next VBL; the frames after
  it catch up (MAX_LAG 3 VBLs). Skipping: a frame is late when it is
  over its own due time, not only when it took 2 VBLs.
- Tests: 8-pixel steps both ways and 24-pixel steps, with and without a
  "sky" (empty rows, rows with a tile every 8 columns); words over a sky.
Super Mario Bros. 1-1 while scrolling (Hatari): 22.4 -> 41.2 frames a
second at step 8 (9 exact before).
Images of the background (Dec 2026). `--hscroll-step 8/4/2` keep 2/4/8
copies of the background (`bgbuf`, `lkey`, `lblank`, `last_par` and the
rows changed meanwhile each exist once per copy). The copy for a frame is
`(x & 15) >> log2(step)`, x of the part that scrolls (below the split, if
any); `select_image` (after frame_params, only built when there are 2 or
more copies) swaps `last_par` and `lblank`, points `bg_cur` and `lkey_cur`
at the copy, merges `pend_dirty` (the nametable rows written while it was
away; rowdirty of this frame goes to the others first, so no row bounces
between copies) and marks the lines to copy again: the lines of a part
that moved in the last 3 frames (`prev_par`), except lines that are empty in
every copy. Each copy only ever moves by a multiple of 16 pixels, so
region_h moves words (fine x is the same in both); with fine x the new
columns come from `line_fxr` (tiles col0..col0+ncol, one more tile than
columns). forget_keys forgets every copy. The build keeps the copies
within `--mem-limit` (step up, then one copy). hquant keeps the rounded
scroll until the part has stood still for HQ_HOLD (6) frames.
Super Mario Bros. 1-1 scrolling (Hatari): step 8 41.2 -> 40.2 fps (the
sky was already free), 28.4 -> 35.0 with no empty lines; step 4 about 20.
A real ring buffer (no moves at all) is NOT done: the sprite restore and
bgcut would have to read through a per-line offset, and an even/odd ring
needs about 100 KB; the copies get the moves down to one word a line.
Tests: test_moving_sideways_images (8 steps, split, sky),
test_moving_sideways_smooth (steps 4 and 2), test_images_give_way_to_memory.
Pixel shifts (Dec 2026): a change of fine x no longer redraws the part.
region now sends it to region_h (old fine x in rg_ofx), which works out the
move in pixels with fine x, moves whole words first (as before) and then
shifts each line by the pixels left over (`line_shift`, rg_pdel): 1-3
pixels by chains of 1-bit memory shifts (lsl/roxl.w, about 1K cycles a
pixel a line), more with masked long shifts of two bit planes at once
(about 3.4K a line; line_fx was 5-6K plus the tiles). The edge words the
picture moved away from come from line_fxr. This covers the exact picture
when a rounded scroll stops, the move on from it, and every frame of
`--hscroll-step 1`. bg_region with fine x used to draw whole lines for any
changed tile (and the 33rd tile, the column games write just off the right
edge, is on show then); it now draws only the words that show a changed
tile (screen column n shows tiles n and n + 1). The assembler has memory
shifts now (word, one bit). Super Mario Bros. 1-1 scrolling (Hatari):
step 8 40.2 -> 47.2 fps, step 1 6.8 -> 24.8, step 4 18.0 -> 18.8 (its
cost is the word move of every line every frame). Tests:
test_moving_sideways_pixels (1, 2 and 4 pixels a frame at step 1;
stop-and-go both ways at steps 8, 4 and 1).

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
3. Translate, run it on the PC under a 68000 emulator (Unicorn) and compare
   RAM after every frame with the tracer's own 6502. Zelda matches for 3000
   frames with three random-button runs. Still to do: longer runs with real
   play (dungeons, deaths, saving), which reach the code no trace ran yet.
4. All banks, interpreter fallback, MMC1. Game logic matches frame for frame.
5. Generic PPU back end on Hatari: title screen and overworld, slowly.
   Started: `tools/st` builds the disk image; the drawing matches the
   tracer's pictures on test ROMs.
6. Replace back end with the native Zelda routines: full speed on a real
   520 STFM.
7. Second game to prove the framework: Faxanadu (also MMC1, and it scrolls,
   so it tests the hard path).

Step 3 matters most: comparing RAM every frame finds translation bugs long
before any graphics work.

Button scripts: the ones used for the five games are in `inputs/`
(through the menus into the first fight or level). A missing input script
now gives a plain message naming them, not a Python traceback.

`--source` (tools.st): the whole program as one source file (NAME.S) plus
the ROM data it includes (NAME.ROM). The built-in assembler gained
`section` (bss: labels and ds only), `cnop` and `incbin` so the written
file is checked: it assembles to the same bytes as the program
(SourceTest; Punch-Out!!, Little Nemo and Zelda checked by hand). Not
checked with vasm itself here.

New games (Dec 2026):

- Super Mario Bros. (NROM): RAM matches the 6502 for 3000 NMIs with
  inputs/smb.txt; full speed (60 frames a second) in Hatari, 512 KB.
  `--top 16` shows the status bar's labels.
- Micro Machines (mapper 71, added): the NMI handler restarts the main loop
  (TXS + JMP, no RTI), now handled (hook_txs, `int_dropped` in the traces).
  RAM matches for 364 NMIs, then the music differs by a frame (the main
  loop on the 6502 is cut off by the NMI in the middle of its work; on
  the ST it finishes first). Still to do: the title's split is timed by
  counting cycles, with no sprite 0 hit, so the ST draws the whole screen
  with the scroll of the lower part. Next step: the tracer records the
  scanline of mid-frame $2005/$2006 writes per site, and the ST takes the
  split line from that. Getting past the title by script is also still
  open (inputs/micromachines.txt does not reach the menu yet).
- Dragon Power (GxROM, mapper 66): runs. 32 KB switching done (see the
  README); RAM matches the 6502 for 1026 NMIs (then the main loop runs a
  frame later than on the NES), the pictures match through the title and
  into the first level (inputs/dragonpower.txt). Hatari 512 KB: 60 frames
  a second on the title, 26 in the level (was 22: second-window reads
  direct, fewer dispatches, a bigger sprite cache: misses went from 18 to
  3 a frame). What is left: drawing the sprites (draw_sprites,
  sprite_plan, restore_spots: about a third) and the game's own code.
  A crash 2500 frames in with other buttons came from a routine that
  pulls its caller's return address in code no trace ran; such routines
  are now found from their code. Also found:
  the tracer did not count loops with a JMP out of them (that a branch
  goes round) as loops the NMI comes in on; the translator's read-only
  loop check now allows such a JMP too.
- Fire Emblem (Unl, mapper 165, 640 KB, the Chinese version): runs, on a
  1 MB ST (832 KB once loaded; the ROM data in FIREEMBL.DAT, 306 KB
  packed). The menus match the tracer's pictures exactly; the first map
  and the dialogue with its Chinese text (drawn into CHR RAM) show right,
  60 frames a second in Hatari at the title. Found on the way, all
  generic: $2007 accesses flip the latches; loops waiting for a button
  let frames pass; "NMI on in vblank" comes in at once where the traces
  saw it; branches into another switched window go through the
  dispatcher; a partial row rebuild starts from the row's first tile when
  latches can switch banks mid-row. Still differing: the portrait's skin
  colour and one column beside it (timing or sprites, not looked at yet);
  --compare stops at the first NMI on a stack byte the 6502 pushed with
  flags the translation does not keep (harmless).

Too big for 512 KB: the build goes on for a 1 MB ST by itself (900 KB
free, `--big-limit`), unpacked if that fits, and tells the user during the
port and again with the memory total; prog.info["machine"] records which
ST the program needs. Checked: SMB built that way runs at 60 frames a
second in Hatari with 1 MB.

Terminal menus (tools/ui.py, Dec 2026): `python3 -m tools.ui` picks the
ROM, region, recordings and build settings by numbered menus, shows the
commands and runs them or saves them as a shell script. Plain stdin/stdout
(no curses), Tab completion where readline exists, settings per ROM in
.nes2st-ui.json. Old traces are matched to the ROM by the checksum at the
top of the file, without reading the rest. tools.st.build.SUPPORTED_MAPPERS
is the one list of mappers the ST runtime does.
