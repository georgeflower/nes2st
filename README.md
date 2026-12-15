# nes2st

Turns NES games into native Atari ST programs.

This is not an emulator. The game's 6502 code is translated ahead of time
into 68000 code, one game at a time, and the NES graphics and sound chips are
replaced with routines written for the ST. A small config file per game says
which NES routines get swapped for hand-written ST ones; that is where most of
the speed comes from.

The author's hand ports (Zelda 1, Faxanadu, Willow) are the model: this tool
is meant to do the slow, mechanical part of that work (the game logic) and
leave the drawing and music to be done by hand.

See [PLAN.md](PLAN.md) for the full design and what is left.

## Quick start: the menus

From the nes2st folder, in a terminal (Linux, WSL, macOS):

    python3 -m tools.ui                 # or: python3 -m tools.ui path/to/game.nes

It asks, one screen at a time, with the current value in [brackets] (Enter
keeps it, q quits, Tab completes file names):

1. **The ROM**: the .nes files in the folder and in `roms/`, or a path.
   It shows the mapper and sizes and says whether the ST translation does
   that mapper.
2. **The region**: guessed from the file name ((E), (Europe): pal; else
   ntsc).
3. **Recordings (traces)**: the ones already made for this ROM (found by
   the ROM's checksum in `traces/`, the folder and the ROM's folder) to use or leave out, and new ones to make: random
   buttons (a seed) or an input script from `inputs/`, how many frames,
   pictures every N frames.
4. **Build settings**: the game's folder (`builds/NAME`, with `disk/`
   and `src/` in it), disk image name (the next free
   `GAME###.ST` from the program's name, starting at `GAME000.ST`, or
   one given), program name, first NES line shown,
   frame skipping, sideways scroll step, split delay, the 512 KB and 1 MB
   memory limits, a test run first, playing an input script by itself,
   68000 source too.
5. **The commands**: shown in full, then run them, or save them as a shell
   script (`sh build_game.sh` does the same again later).

The commands are the plain `tools.tracer` and `tools.st` ones described
below; the menus only fill them in. Choices are kept per ROM in
`.nes2st-ui.json` in the folder it runs in, so the next time Enter goes
straight through.

## Status

Steps 1 and 2 are done, step 3 is working on test programs:

- the **tracer** runs a NES ROM headless and records which code really runs,
  where indirect jumps and jump tables go, bank switches, stack tricks, I/O
  accesses and more;
- the **analyzer** turns the ROM plus traces into a code map and a report of
  everything the translator will need help with;
- the **translator** turns the code map into 68000 assembly (vasm syntax),
  with a small runtime: dispatch table, general memory access, PHP/PLP;
- the **test bench** runs that 68000 code on the PC (Unicorn) next to the
  tracer's own 6502 and compares NES RAM after every NMI.

The test ROM and random instruction sequences match byte for byte, and so
does Zelda: 3000 frames each with three different random-button runs, from
the title screen into play.

Step 5 has started: the **ST builder** puts the translated game, a 68000
PPU and a renderer into a real ST program on a floppy image. It draws the
picture in software. Zelda plays at about 30-36 frames a second.

Step 7, a second game, has started: Faxanadu (US, NTSC) builds and runs in
Hatari at 60 Hz with no changes made for it, at 40-60 frames a second in the
first town, on a 512 KB ST: ROM banks the traces saw least are kept packed
(398 KB once loaded).

A third game, Kid Icarus (USA/Europe Rev 1, NTSC, MMC1), builds with nothing
written for it and plays stage 1-1 like the NES (picture checks against the
tracer's NES), 306 KB once loaded; about 27-29 frames a second in Hatari.

A fourth, Punch-Out!! (USA, NTSC, MMC2: 8 KB PRG banks, 4 KB CHR ROM banks
picked by latches that the PPU flips when it fetches tile $FD or $FE),
builds with nothing written for it: title, the opponent screens and the
first fight match the tracer's pictures; 399 KB once loaded (rarely used
PRG and CHR banks packed); 22-30 frames a second in a fight in Hatari
(512 KB).

A fifth, Little Nemo: The Dream Master (Europe, PAL, MMC3: two switched
8 KB PRG windows, 1 and 2 KB CHR ROM banks, a scanline IRQ for the status
bar, and a task scheduler that keeps a stack per task), builds with nothing
written for it: title, the dream intro and the first level with its status
bar and dialogue match the tracer's pictures; 399 KB once loaded; 37-45
frames a second in Hatari (512 KB). Use `--top 32` to see all of its
status bar.

## Tracer

Needs Python 3.10 or newer, no other packages.

```
python -m tools.tracer run GAME.nes --frames 3000 --input inputs/punchout.txt --out trace.json
python -m tools.tracer run GAME.nes --frames 3000 --mash 7 --merge-into trace.json
python -m tools.tracer merge a.json b.json --out all.json
python -m tools.tracer stats trace.json
```

- The `inputs` folder has the button scripts used for the games so far
  (punchout.txt, littlenemo.txt, kidicarus.txt, faxanadu.txt, zelda.txt):
  through the menus and into the first fight or level.
- `--input` takes a button script: one line per change, `<frame> <buttons>`,
  buttons joined with `+`, `-` for none. Buttons are held until the next line.
  It also takes an FCEUX movie (`.fm2`): see "Recording play" below.
- `--mash SEED` presses random buttons instead. Crude, but it gets through
  title screens.
- `--region` is `pal` (default) or `ntsc`.
- `--shots N` saves a picture of the screen every N frames, as PNG files in
  `shots/` (or `--shots-dir`), named by frame number. Use it to see where
  the game is, e.g. whether a movie stays in step. Scroll splits like Zelda's
  status bar come out right; changes to graphics in the middle of a frame do
  not. `--shot-scale` sets the pixel size (default 2).
- While it runs it shows frames done, speed, time left and how many
  instructions have run so far. `-v` also logs button changes and the first
  time code runs in each bank or in RAM; `-q` turns all of it off.
- Ctrl+C stops a run early and still saves the trace.
- Traces from several runs can be merged; the more of the game is played, the
  more of the code is known.
- It also records which bank is mapped at $8000 each time fixed-bank code
  makes a JSR or JMP. Traces made before this still work, but re-tracing gives
  the analyzer more to check against.

### Recording play

Random buttons only reach the first few screens. To cover the whole game,
record yourself playing it in FCEUX and use the movie as input:

1. In FCEUX, load the same ROM file and set the region to match it
   (FCEUX's Region setting: PAL for a PAL ROM).
2. File > Movie > Record Movie, "Record from: Power-On", save as e.g.
   `play1.fm2`. Play, then File > Movie > Stop Movie.
3. Trace with it, and use the same movie on the bench:

```
python -m tools.tracer run GAME.nes --input play1.fm2 --out p1.json --shots 250
python -m tools.bench GAME.nes p1.json --input play1.fm2 --nmis 20000
```

Without `--frames`, the tracer runs to the end of the movie. Only player 1 is
used; movies that start from a savestate, binary movies and resets inside the
movie are not supported (the tool says so). The tracer and FCEUX may not count
frames from the same point, so a movie can drift out of step with the game;
`--input-offset 1` (or `-1`) moves the input a frame later (or earlier).

Supported mappers so far: NROM (0), MMC1 (1), UxROM (2), CNROM (3), MMC3 (4),
AxROM (7), MMC2 (9), GxROM (66), Camerica/Codemasters (71), and 165 (an
unlicensed MMC3 with an MMC2-style CHR latch and 4 KB of CHR RAM: Fire
Emblem's Chinese version). A CPU access through $2007 to $0FD8, $1FD8 (MMC2)
or $1FD0/$1FE0 (165) flips the latch, as the PPU's own fetches do. MMC3's scanline IRQ is counted once a rendered line.
The pictures (`--shots`) fetch CHR through a copy of the mapper fed the
mapper writes of the frame, so CHR bank switches (and MMC2's latches) show.

It runs at roughly 30 frames per second, so a minute of play takes about two
minutes to trace.

Locations in the trace are written `b<bank>:<address>` for PRG ROM (the bank
number in the mapper's switching unit: 16 KB, or 8 KB for MMC2 and MMC3),
`ram:<address>` and `wram:<address>`.

## Analyzer

```
python -m tools.analyzer GAME.nes trace.json [more traces...] --out-dir out
```

It logs each step as it goes (finding code, jump tables, functions, the flag
passes) with timings; `-q` turns that off.

Writes three files to `out/`:

- `codemap.json`: every known instruction (ran or found by following
  branches), which flags each one must keep for later code, functions with
  callers and run counts, jump tables, bank layout;
- `report.md`: the readable summary. Bank coverage, how many flag results
  are ever read, the hottest functions (where to hand-write ST versions; busy
  wait loops left out), the bank-switch routine, and a list of everything the
  translator needs help with: RTS/RTI used as jumps,
  JSRs followed by inline tables or text, indirect jumps, code in RAM (and
  where in ROM it was copied from), sprite 0 and vblank busy-waits,
  overlapping instructions, jumps into a switched bank with no known target;
- `hints.toml`: a draft of the hints section of the game config, to check and
  copy over.

## Translator

```
python -m tools.translator GAME.nes trace.json [more.json ...] --out out/game.s
```

Every 6502 instruction becomes a few 68000 instructions under a label named
after it (`b3_C012`), so a 68000 address always leads back to the 6502 code.
Flags are only worked out where the analyzer says they are read; when only
the next branch reads one, the branch uses the 68000 flags directly.
Reads and writes of the PPU, APU, controllers and mapper become calls to hook
routines (`io_read`, `io_write`), which the program that includes the file
supplies: the bench for now, the ST runtime later. Busy-waits on vblank and
sprite 0, and idle loops, become calls to wait hooks.

Calls and jumps whose target depends on the bank mapped at run time, `JMP ()`
and RTS used as a jump go through a dispatch table. Return addresses live on
the 68000 stack, except for JSRs whose return address the callee reads (jump
tables after a JSR); those push it on the NES stack as the 6502 does.

Interrupt handlers come from the vectors at $FFFA-$FFFF. When a vector
points into a switched bank window (Tetris: the NMI at $8005, with
$8000-$BFFF switched), the bank is taken from where the traces saw the
handler run; if it ran in more than one bank, the first is used and the
report says so.

Stack tricks it knows (all found in Faxanadu, all worked out from the code
and the traces, nothing per game):

- `PHA`, `PHA`, `RTS` with the addresses from a table: a jump.
- A far call: push a return address (two constants), push a target, `RTS`.
  It becomes a call to the target followed by a jump to the return address;
  the RTS that ends the target is then a plain return.
- A JSR followed by data that the callee reads and skips (it pops the return
  address and pushes one past the data): a call, then a jump to the code
  after the data, where the traces saw it come back.
- Waits for the NMI that compare RAM with RAM or a constant (`LDA $14`,
  `CMP #2`, `BCC` back), or that go through a small function which only
  reads: when the loop goes round, a frame passes (`hook_wait`; nothing in
  the NMI handler itself).
- Main loops that keep working while they wait for the NMI (Kid Icarus
  updates its random numbers until the NMI sets a flag): the tracer notes
  the loops the main thread was going round when an NMI came in
  (`nmi_loops`), and there `hook_wait` lets the NMI in once a VBL has
  passed, as the NES would. (In the test build, which has no clock, every
  256th time round.)
- Push a return address, then branch to code that ends in RTS (a loop
  using RTS as "go back"): an RTS the traces saw only jump, never come back
  from a JSR (`rts_returns`), is a jump even when the code around it is
  called with JSR.

Common patterns done by hand-written routines instead (generic, found in
any game by their shape; `--no-idioms` turns them off to compare):

- VRAM fill loops: `STA`/`STX`/`STY $2007`, `DEX`/`DEY`, `BNE` back. The
  whole loop is one call to `ppu_fill`, which writes a run inside one
  nametable straight into the ST's copy and marks only the bytes that
  changed. Registers and flags come out as after the loop.
- Fixed PPU, APU and controller addresses (`STA $2007`, `LDA $2002`,
  `LDA $4016`) call their own entry (`io_w2007`, `io_r2002`, ...) instead
  of the general `io_read`/`io_write`, which first has to find out which
  register it is.
- ROM code reached straight from code the game copied into RAM (Kid
  Icarus runs routines from WRAM): the tracer notes these (`ram_exits`)
  and they go into the dispatch table, so they run as translated code
  instead of in the interpreter.

The output is also assembled once with a small built-in 68000 assembler
(`tools/m68k/asm.py`) as a check; it covers the subset the translator writes.

## Test bench

```
python -m tools.bench GAME.nes trace.json --nmis 600 --input play.txt
```

Translates the game, then runs the 68000 code in Unicorn (a 68000 emulator)
and the 6502 code in the tracer's NES with the same buttons. The main code
runs until it waits (idle loop, vblank or sprite 0 wait), then the NMI
handler runs. After each NMI, NES RAM and cartridge RAM are compared. At the
first difference it prints each differing byte with the 6502 instruction that
last wrote it on both sides:

```
NES RAM differs after NMI 212 (6502 frame 214); 2 byte(s):
  $0412: 6502 $05 (last written by b5:9A10 ADC $0F), 68000 $06 (last written by b5:9A10)
```

Code that has no translation (the traces never found it) is run by a
fallback 6502 interpreter written in 68000, so the game carries on. The
bench lists where that happened, so you know what to trace next:

```
The fallback interpreter ran 1834 6502 instructions, entered at 2 place(s) with no translation:
  b4:9A20  (3x)
  b7:F310  (1x)
```

When it fails, the bench runs both sides again up to the failing frame and
records every 6502 instruction the main thread runs in that frame, on both
sides (wait loops left out). It prints the last instructions both ran and
where they part: what the 6502 did next and what the translated code did.
`--no-diverge` skips that.

`--omit-every N` leaves every Nth instruction untranslated on purpose, to
test the interpreter. The bench needs `pip install unicorn`.

## ST program

```
python -m tools.st zelda.nes z1.json --check 150
python -m tools.st zelda.nes z1.json --no-source  # without NAME.S + NAME.ROM
```

Everything goes in the game's folder, `builds/NAME` (NAME: the program's
name in lower case, e.g. `builds/zelda`; `--out-dir` gives another):

    builds/zelda/disk/ZELDA000.ST   the floppy image
    builds/zelda/disk/ZELDA.PRG     the same program (and ZELDA.sym, ZELDA.DAT if any)
    builds/zelda/src/ZELDA.S        the whole program as 68000 source
    builds/zelda/src/ZELDA.ROM      the ROM data the source includes

Every build writes the source (`--no-source` leaves it out): one file in
vasm's Motorola syntax with the translated game, the ST runtime and the
work memory as a bss section, and the ROM banks it includes with `incbin`
(`NAME.ROM`, as the program keeps them, packed banks packed).
The tool checks that the file assembles to the same program with its own
assembler; to build it with vasm: `vasmm68k_mot -Ftos -nosym -o NAME.PRG
NAME.S`. NAME.ROM is made from the game's ROM: keep it out of git.

The disk image `ZELDA000.ST` (the program's name and a number) is a 720 KB
floppy with the game in its `AUTO` folder (it starts when the ST boots
from the disk). Each build takes the next number:
ZELDA001.ST, ZELDA002.ST and so on (`--disk NAME.ST` to choose one,
`--prefix` to put other letters before the number).

`--check N` first runs a test build of the program on the PC for N frames
(Unicorn, no TOS) and saves a picture of the ST screen in `shots/`, so you
can see the title screen before trying the disk. `--check-every 50` saves
one every 50 frames; `--check-input play.txt` (or an .fm2) presses buttons.

What the program does on the ST:

- The translated game runs in supervisor mode; the NES PPU registers,
  OAM DMA, the controller and the mapper are 68000 routines behind the
  translator's hooks.
- Once a frame (when the game waits for the NMI) the frame that ended is
  drawn into the hidden one of two screens, which the shifter shows from
  the next VBL (the VBL interrupt sets its colours). Then the NMI handler
  runs. 50 frames a second at most, like a PAL NES; an NTSC game (the
  trace's region, or `--region ntsc`) gets a 60 Hz screen and NTSC sound
  pitches.
- Memory: one of the two screens is the one TOS already has. If the program
  would still need more than `--mem-limit` KB once loaded (default 400, a
  520 ST), the ROM banks the traces saw mapped in the fewest frames are kept
  packed (`tools/st/lz.py`, a small LZ77) and unpacked into a 16 KB slot
  when the game maps them (`--bank-slots`, 1-4; by default the choice that
  keeps the most-used banks as they are). Unpacking a bank takes about 2.5
  VBLs, so it is for the banks a game reads now and then (graphics for a new
  area, say). The tracer counts the frames each bank is used in
  (`bank_frames`); trace again with this version for that.
  If the program still does not fit (the ROM is too big, or the mapper's
  banks cannot be packed), it is built for a 1 MB ST instead
  (`--big-limit`, default 900 KB; 0 = keep the 512 KB limit), without
  packing if it fits that way, and the build says so: "Note: the game does
  not fit a 512 KB ST ... Building it for a 1 MB ST instead", and again at
  the end next to the memory total. If it does not fit 1 MB either, the
  build warns that it will not load.
  A program too big for a 720 KB disk as one file keeps its ROM data in a
  file of its own (NAME.DAT, packed in 16 KB blocks, next to NAME.PRG in
  AUTO): its place is part of the BSS (the same addresses), and the program
  reads it in when it starts (from its own folder, else \AUTO). Without the
  file it says so and waits for a key.
  (Traces made before `nmi_loops` and `rts_returns` were added still
  work, but games like Kid Icarus need new ones.) A bank the game maps in
  more than a quarter of the traced frames is never packed. With the
  tracer's `bank_seq` (the banks every frame maps, in order) the banks are
  picked one at a time, each time the one that adds the fewest unpacks
  over the traced frames, and the number of slots likewise. CHR ROM that
  MMC2 (4 KB banks, 4 slots) or MMC3 (1 KB, 16 slots) switches is packed
  the same way when the program is still too big (the tracer's
  `chr_frames`). A cartridge with no battery and no code touching
  $6000-$7FFF gets no RAM there.
- Low resolution, the 256 NES pixels in the middle, NES lines 24 to 223
  (`--top` moves that window; the ST shows 200 of the 240 lines).
- Colours: background palette p, colour c is ST colour p*4+c, so the bit
  planes come straight from the tile bytes. ST colours 4, 8 and 12 hold the
  first sprite palette (Link); the other sprite palettes use the nearest of
  the 16 colours.
- Scroll splits: the scroll at the start of the frame down to the sprite 0
  split, the scroll written after the split below it (Zelda's status bar).
- Sound: the NES APU on the YM2149. Pulse 1, pulse 2 and the triangle play
  on YM channels A, B and C, the noise on the YM's noise generator (mixed
  into C). Envelopes, length counters, sweeps and the triangle's linear
  counter run once a NES frame; pitches are converted for the 2 MHz YM.
  Pulse duty cycles and the DMC (samples) are not played (writes to $4011
  are left out of the translation altogether). When the game
  runs slower than 50 frames a second, so does its music.
  `tools/st/apu.py` is the same thing in Python; the tests check the
  68000 code against it, YM register by register, every frame.
- Sprites behind the background (attribute bit 5) show only where the
  background is colour 0, like the tracer's pictures.
- MMC3: the second switched window ($A000) is read through a pointer, the
  scanline IRQ runs right after the NMI (the split is at the line the latch
  says, counted from the pre-render line; its scroll writes go below the
  split, and the CHR banks the IRQ handlers leave are used there).
- Games that switch between stacks (a task scheduler: TXS to another
  task's stack, then RTS): when the traces show it, every JSR and RTS goes
  through the NES stack as on the 6502, and nothing is kept on the 68000
  stack (the interpreter does the same).
- CHR ROM banks (MMC2, MMC3): the background and sprites are drawn straight
  from the CHR ROM through the banks in effect. The latches are worked out once a
  frame for every line (`lat_pass`: tiles $FD/$FE in the nametable rows on
  show, and sprites with those tiles); a tile row uses the latch it starts
  with, and a $FD/$FE tile switches the tiles after it.
- MMC1 with CHR ROM (Tetris): the two 4 KB banks in effect (in 8 KB mode
  an even/odd pair) are copied into the CHR buffer when the game switches
  them; the background and the sprite cache start again then. Switches in
  the middle of a frame show from the next frame.
- Not done yet: the 8-sprites-a-line limit (all 64 are drawn), the
  left-column mask, MMC3's PRG mode with $C000 switched, 32 KB PRG
  splits timed by counting cycles (no sprite 0 or IRQ; Micro
  Machines' title). Mappers 0, 1 (MMC1), 2, 4 (MMC3), 9 (MMC2) and 71
  (Camerica: like UxROM, bank register at $C000-$FFFF; $9000-$9FFF picks a
  one-screen nametable, as Fire Hawk does).
- 32 KB PRG switching (AxROM 7, GxROM 66): both 16 KB windows switched,
  $C000 through a second bank pointer as MMC3's $A000; the NMI vector is
  read from whichever bank is mapped. On these mappers (and UxROM,
  Camerica) a mapper write from a switched window goes on through the
  dispatcher in the bank now mapped, and so does the code after a JSR to a
  bank-switch routine. A far-call helper that drops its return address
  counts as one in every bank that has the same bytes at that address.
  CNROM and GxROM CHR banks: the 8 KB bank is copied into the CHR buffer
  when the game picks another.
- A routine that sometimes drops its caller's return address and sometimes
  returns: every call to it, also from code no trace ran, keeps the
  return address on both stacks. Routines whose own code pulls their
  caller's return address (PLA with nothing pushed, then RTS to the
  caller's caller) are found without a trace too, and handled the same way.
- Reads from the second switched window ($A000 MMC3, $C000 32 KB) go
  straight through its bank pointer, not through mem_read. Code after a
  bank switch that is the same in every bank (the switch routine's own RTS)
  goes on without the dispatcher.
- Sprite cache: 128 entries (16 KB); 32 when memory is short, before any
  ROM banks are packed.
- Mapper 165: MMC3 PRG banks with the MMC2 CHR code, one latch for both
  halves (tiles $FD/$FE of the $1000 table only, the tile itself already
  from the new bank); 4 KB CHR registers made from the 1 KB values, 0 =
  the CHR RAM (kept after the ROM banks, the only bank $2007 writes go to).
  Its scanline IRQ is not done (Fire Emblem turns it off).
- A $2000 write the traces saw let the NMI in at once (turned on during
  vblank before $2002 was read; `nmi_now`) runs the NMI handler right
  after it (`hook_nmi_now`).
- A loop that reads the controller directly and goes round (waiting for a
  button, often with the NMI off) lets a frame pass each time round; the
  8-times loop that shifts the buttons in is left alone.
- Code that branches or runs on into another switched window (from $9FFF
  into $A000) goes through the dispatcher, which picks the bank mapped there.
- An NMI handler that never returns (Codemasters games: it sets S back to
  a value the main loop saved, then jumps into the main loop): the traces
  show the TXS throwing the interrupt's frame away (`int_dropped`), calls
  and returns then go through the NES stack, and on the ST a TXS in the
  NMI handler that leaves S at or above where the NMI came in ends the NMI
  there: the 68000 stack goes back to the main thread's and the code goes
  on as the main thread (`hook_txs`). The test bench and `--compare` count
  such an NMI as finished at that TXS.

Keys: arrows, X or Control = A, Z, Space or Alternate = B, Tab = Select,
Return = Start, Esc = quit. A joystick in port 1 works too (fire = A).

If the game reaches something it cannot do, the screen turns a colour and
stays (Esc still quits): red = an opcode the fallback interpreter cannot
run (usually data run as code), magenta = BRK, yellow = the NMI handler
waits for a frame. The top line then shows three numbers: the 6502 address,
where the fallback interpreter was last entered, and the bank at $8000.

To find out why, run the same buttons through `--compare`:

```
python -m tools.st zelda.nes z1.json --compare 3000 --check-input play.fm2
```

That runs a test build of the ST program next to the tracer's 6502 and
compares NES RAM after every NMI, like the test bench but with the ST's own
PPU, mapper and controller code. It prints the first difference (with the
6502 instruction that wrote the byte), or where the program stopped, and how
deep the 68000 stack is (it must not keep growing).

Drawing only does what changed since the last frame: a background copy of
the picture is kept, nametable and attribute writes mark the tiles they
touch (a bit per column in each row), and only those of them that are on
show are drawn again; a write off the screen costs nothing until it
scrolls into view. When the part above or below the scroll split moves
only up or down, its lines are moved in the copy and only the lines that
come into view are drawn. When it moves sideways by whole 16-pixel steps
(one bit-plane word), its lines are moved by whole words and only the new
tile columns are drawn. Any other change of scroll, pattern table or
mirroring draws that part again, except for the lines that already show
the same nametable place (every line keeps a key of what it shows). A sprite whose four OAM bytes
were also drawn on the same screen two frames ago stays as it is, unless
something changes in the same 8-line band (another sprite going or
coming, the background); the others are taken off by copying the
background back where they were, and drawn again. A sprite's lines,
flipped and in its colours with a mask, are kept in a small cache (32
sprites, 4 KB), so drawing one mostly just shifts and writes them; the
cache is emptied when the colours or the pattern tables change.

Options worth knowing:

- `--split-delay LINES`: how many lines below sprite 0's top the scroll
  split shows. The runtime cannot time the game's code after the sprite 0
  hit, so this is set per game. Zelda: 18 (its status bar during vertical
  scrolling); the default is 2.
- `--max-skip N`: when the ST falls behind (a frame took more than its
  VBL), the next frame runs without being drawn, up to N in a row (default
  1, 0 turns it off). The game keeps closer to its real speed; the picture
  changes less often. A late frame does not wait for the next VBL: the
  frames after it run at once until the game is on time again (up to 3
  VBLs behind; further than that is let go).
- `--hscroll-step PIXELS`: while a part of the picture moves sideways, its
  scroll is rounded down to this many pixels; the exact scroll comes back
  once it has stood still for 6 frames (a game that scrolls a pixel or two
  a frame stops for a frame now and then; that must not redraw the picture).
  The background is kept in 16 / PIXELS copies ("images"), one for each way
  the scroll sits inside a 16-pixel word, and every copy is moved by whole
  bit-plane words only (a word is 16 pixels) and gets only its new columns
  drawn. 8 (the default): 2 copies, 64 KB. 4: 4 copies, 128 KB, smoother.
  2: 8 copies, 256 KB (a 1 MB ST). If the copies do not fit `--mem-limit`
  the step goes up (2 -> 4 -> 8) and then to one copy, and the log says so.
  16: one copy, moved by words, fastest, big steps (Zelda: its screen
  scroll went from 6-7 to about 30 frames a second). 1: exact. When the
  fine scroll changes (every frame at 1, and when a rounded scroll stops
  and becomes exact) the lines already drawn are shifted by pixels and only
  the edge words are drawn from tiles. Lines that are all colour 0 (a sky)
  are not moved and not copied to the screen again. Super Mario Bros. 1-1
  while it scrolls, in Hatari: 47 frames a second at 8 (35 on a picture
  with no empty lines), about 19 at 4 (every 4-pixel step moves every
  line by a word: smoothness costs speed), 25 at 1 (exact; 7 before the
  pixel shifts).
- `--no-idioms`: translate the common patterns (VRAM fill loops, see
  Translator) instruction by instruction, as before. For comparing speed
  or looking for a bug.
- `--autoplay play.txt` (or an .fm2): the program plays those buttons by
  itself, frame by frame, then the keys take over. Good for profiling in
  Hatari and for showing a bug on a real ST.

### Speed in Hatari

```
python -m tools.st.hatari builds/zelda/disk/ZELDA.PRG --tos emutos-512k-0.9.12/etos512k.img --start 600 --end 900
```

Starts the program in Hatari (no window, as fast as it goes) from a GEMDOS
hard disk folder, and between VBL 600 and 900 uses Hatari's profiler: how
many NES frames ran, and the cycles per routine (the builder writes a .sym
file next to the program for this; translated 6502 code is added up per
bank). `--shot pic.png` saves the screen at the end. The same .sym file
loads in Hatari's debugger with `symbols ZELDA.sym TEXT`. `--memsize 1`
gives the machine 1 MB (default 512 KB); `--hz 60` counts frames a second
for a 60 Hz (NTSC) program.

The pictures are checked in `tests/test_st.py`: a test ROM with fine and
coarse scroll, a sprite 0 split and flipped sprites is drawn by the 68000
code and must match the tracer's picture of the same frame pixel for pixel.

## On Windows (PowerShell)

Run from the repo folder, with paths as usual:

```
python -m tools.tracer run .\zelda.nes --frames 3000 --input .\play.txt --out z1.json
python -m tools.analyzer .\zelda.nes z1.json --out-dir out
python -m tools.bench .\zelda.nes z1.json --nmis 600 --input .\play.txt
python -m tools.st .\zelda.nes all.json --split-delay 18 --hscroll-step 16
python -m tools.st .\faxanadu.nes fax.json --split-delay 8 --top 16
```

Button scripts made with `echo ... > play.txt` in Windows PowerShell are
UTF-16; the tracer reads those as well as UTF-8. If the progress line does
not redraw in place (some editors' built-in terminals), it prints a new line
every few seconds instead.

## Tests

```
python -m unittest discover -s tests -t .
```

`test_tracer` and `test_analyzer` build a small MMC1 test ROM in Python and
check that every pattern is picked up. `test_translator` runs that ROM, and
programs of random instructions with branches on every flag, through the
bench. `test_st` draws test pictures with the ST program and checks the
PRG and disk image files. `test_m68k_asm` checks the built-in assembler against Capstone. Two more tests run freely available
test programs if they have been downloaded (commands at the top of each file):
`test_cpu_dormann` (Klaus Dormann's 6502 functional test) and `test_blargg`
(blargg's `official_only.nes`, a real 256 KB MMC1 program that the tracer
runs to "All 16 tests passed", then analyzes).

## ROMs

No ROM, and nothing generated from one, goes in this repo. Bring your own.
