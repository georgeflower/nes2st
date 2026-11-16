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

Step 1 of 6 is done: the **tracer**. It runs a NES ROM headless and records
which code really runs, where indirect jumps and jump tables go, bank
switches, stack tricks, I/O accesses and more. Nothing is translated yet.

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
- Traces from several runs can be merged; the more of the game is played, the
  more of the code is known.

Supported mappers so far: NROM (0), MMC1 (1), UxROM (2), CNROM (3), AxROM (7).

It runs at roughly 30 frames per second, so a minute of play takes about two
minutes to trace.

Locations in the trace are written `b<bank>:<address>` for PRG ROM (16 KB bank
number), `ram:<address>` and `wram:<address>`.

## Tests

```
python -m unittest discover -s tests -t .
```

`test_tracer` builds a small MMC1 test ROM in Python and checks that every
pattern is picked up. `test_cpu_dormann` runs Klaus Dormann's 6502 functional
test; download the binary first (the command is at the top of the test file).

## ROMs

No ROM, and nothing generated from one, goes in this repo. Bring your own.
