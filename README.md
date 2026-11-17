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

## Status

Steps 1 and 2 are done:

- the **tracer** runs a NES ROM headless and records which code really runs,
  where indirect jumps and jump tables go, bank switches, stack tricks, I/O
  accesses and more;
- the **analyzer** turns the ROM plus traces into a code map and a report of
  everything the translator will need help with.

Nothing is translated yet.

## Tracer

Needs Python 3.10 or newer, no other packages.

```
python -m tools.tracer run GAME.nes --frames 3000 --input play.txt --out trace.json
python -m tools.tracer run GAME.nes --frames 3000 --mash 7 --merge-into trace.json
python -m tools.tracer merge a.json b.json --out all.json
python -m tools.tracer stats trace.json
```

- `--input` takes a button script: one line per change, `<frame> <buttons>`,
  buttons joined with `+`, `-` for none. Buttons are held until the next line.
- `--mash SEED` presses random buttons instead. Crude, but it gets through
  title screens.
- `--region` is `pal` (default) or `ntsc`.
- While it runs it shows frames done, speed, time left and how many
  instructions have run so far. `-v` also logs button changes and the first
  time code runs in each bank or in RAM; `-q` turns all of it off.
- Ctrl+C stops a run early and still saves the trace.
- Traces from several runs can be merged; the more of the game is played, the
  more of the code is known.
- It also records which bank is mapped at $8000 each time fixed-bank code
  makes a JSR or JMP. Traces made before this still work, but re-tracing gives
  the analyzer more to check against.

Supported mappers so far: NROM (0), MMC1 (1), UxROM (2), CNROM (3), AxROM (7).

It runs at roughly 30 frames per second, so a minute of play takes about two
minutes to trace.

Locations in the trace are written `b<bank>:<address>` for PRG ROM (16 KB bank
number), `ram:<address>` and `wram:<address>`.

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

## On Windows (PowerShell)

Run from the repo folder, with paths as usual:

```
python -m tools.tracer run .\zelda.nes --frames 3000 --input .\play.txt --out z1.json
python -m tools.analyzer .\zelda.nes z1.json --out-dir out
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
check that every pattern is picked up. Two more tests run freely available
test programs if they have been downloaded (commands at the top of each file):
`test_cpu_dormann` (Klaus Dormann's 6502 functional test) and `test_blargg`
(blargg's `official_only.nes`, a real 256 KB MMC1 program that the tracer
runs to "All 16 tests passed", then analyzes).

## ROMs

No ROM, and nothing generated from one, goes in this repo. Bring your own.
