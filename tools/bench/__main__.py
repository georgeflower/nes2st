"""nes2st test bench.

  python -m tools.bench GAME.nes trace.json [more.json ...] --nmis 600
                        [--input play.txt|run.fm2 | --mash SEED] [--asm out/game.s]

Translates the game, runs the 68000 code in Unicorn and the 6502 code in
the tracer's NES with the same buttons, and compares NES RAM and cartridge
RAM after every NMI. Stops at the first difference and shows which 6502
instruction last wrote each differing byte on both sides.
Exit code 0 when everything matched, 1 otherwise.
"""

import argparse
import os
import sys

from tools.progress import Log
from tools.tracer.__main__ import load_input, mash_input
from tools.translator.__main__ import load_traces

from .bench import build, run, BenchError


def button_fn(args, log):
    if args.input:
        events, _ = load_input(args.input, args.input_offset, args.region, log)
    elif args.mash is not None:
        events, gen = [], mash_input(args.mash)
        for _ in range(100000):
            f, held = next(gen)
            events.append((f, held))
            if f > args.nmis + 200:
                break
    else:
        events = []
    cache = {}

    def buttons(frame):
        if frame not in cache:
            held = 0
            for f, mask in events:
                if f > frame:
                    break
                held = mask
            cache[frame] = held
        return cache[frame]
    return buttons


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.bench")
    ap.add_argument("rom")
    ap.add_argument("traces", nargs="+")
    ap.add_argument("--nmis", type=int, default=300, help="how many NMIs (frames) to compare")
    ap.add_argument("--input", help="input script or .fm2 movie")
    ap.add_argument("--input-offset", type=int, default=0, metavar="N",
                    help="move the input N frames later (negative: earlier)")
    ap.add_argument("--mash", type=int, metavar="SEED")
    ap.add_argument("--region", choices=["pal", "ntsc"], default="pal")
    ap.add_argument("--asm", help="also write the translated source here")
    ap.add_argument("--omit-every", type=int, default=0, metavar="N",
                    help="leave every Nth instruction untranslated, to test the "
                         "fallback interpreter")
    ap.add_argument("--no-diverge", action="store_true",
                    help="on a failure, do not run again to show where the code parts")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)
    log = Log(quiet=args.quiet, verbose=args.verbose)
    # check the files first: building the translation takes a while
    for p in [args.rom] + args.traces + ([args.input] if args.input else []):
        if not os.path.exists(p):
            ap.exit(2, f"File not found: {p}\n")
    with open(args.rom, "rb") as f:
        rom = f.read()
    trace = load_traces(args.traces, log)
    built = build(rom, trace, log=log, omit_every=args.omit_every)
    if args.asm:
        d = os.path.dirname(args.asm)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(args.asm, "w", encoding="utf-8") as f:
            f.write(built[1].source)
        log.info(f"Wrote {args.asm}")
    res = run(rom, trace, args.nmis, button_fn(args, log), region=args.region, log=log, built=built)
    for w in res.warnings[:20]:
        print(f"translator: {w}")
    if res.interp_entries:
        ents = sorted(res.interp_entries.items(), key=lambda kv: -kv[1])
        print(f"The fallback interpreter ran {res.interp_count} 6502 instructions, "
              f"entered at {len(ents)} place(s) with no translation:")
        for loc, n in ents[:12]:
            print(f"  {loc}  ({n}x)")
        if len(ents) > 12:
            print(f"  ... and {len(ents) - 12} more")
        print("Trace play that reaches these places so the next build translates them.")
    if res.ok:
        print(f"All {res.nmis} NMIs match.")
        return 0
    if res.error:
        print(f"Stopped after {res.nmis} matching NMIs: {res.error}")
    else:
        print(f"NES RAM differs after NMI {res.nmis} (6502 frame {res.frame}); "
              f"{len(res.diffs)} byte(s):")
        for line in res.lines:
            print(f"  {line}")
        if len(res.diffs) > len(res.lines):
            print(f"  ... and {len(res.diffs) - len(res.lines)} more")
    if res.fail_index is not None and not args.no_diverge:
        from .bench import diverge
        try:
            for line in diverge(rom, trace, res.fail_index, button_fn(args, log),
                                region=args.region, log=log, built=built):
                print(line)
        except Exception as e:      # the report is a help, not the result
            print(f"(could not compare the instructions: {e})")
    print(f"took {log.elapsed():.1f} s")
    return 1


if __name__ == "__main__":
    sys.exit(main())
