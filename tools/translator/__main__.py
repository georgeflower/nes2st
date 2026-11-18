"""nes2st translator.

  python -m tools.translator GAME.nes trace.json [more.json ...] [--out game.s]

Writes 68000 assembly (vasm Motorola syntax) for every 6502 instruction the
analyzer found, plus the runtime routines and the dispatch table. The hook
routines (io_read, io_write, hook_*) and `prg` (the PRG ROM) are left for
the program that includes it to define. The file is also assembled once
with the built-in assembler as a check.
"""

import argparse
import json
import os

from tools.analyzer.analyze import Analysis
from tools.m68k.asm import assemble, AsmError
from tools.progress import Log
from tools.tracer.trace import merge

from .runtime import HOOKS
from .translate import Translator, TranslateError


def load_traces(paths, log):
    trace = None
    for p in paths:
        with open(p, encoding="utf-8") as f:
            t = json.load(f)
        sites = sum(len(a) for a in t.get("executed", {}).values())
        log.info(f"Trace {p}: {t['frames']} frames, {sites} instruction sites")
        trace = t if trace is None else merge(trace, t)
    return trace


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.translator")
    ap.add_argument("rom")
    ap.add_argument("traces", nargs="+")
    ap.add_argument("--out", default="out/game.s")
    ap.add_argument("--region", choices=["pal", "ntsc"], default="pal")
    ap.add_argument("-v", "--verbose", action="store_true", help="more detail while running")
    ap.add_argument("-q", "--quiet", action="store_true", help="no progress output")
    args = ap.parse_args(argv)
    log = Log(quiet=args.quiet, verbose=args.verbose)
    with open(args.rom, "rb") as f:
        rom = f.read()
    trace = load_traces(args.traces, log)
    an = Analysis(rom, trace, region=args.region, log=log).run()
    try:
        tr = Translator(an, log=log)
        log.info(f"Translating {len(an.instrs)} instructions")
        src = tr.translate()
    except TranslateError as e:
        raise SystemExit(f"translation failed: {e}")
    d = os.path.dirname(args.out)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(src)
    log.info(f"Wrote {args.out} ({os.path.getsize(args.out) // 1024} KB, "
             f"{src.count(chr(10))} lines)")
    log.info("Assembling it as a check")
    syms = {"prg": 0x100000}
    syms.update({h: 0xF00000 + 4 * i for i, h in enumerate(HOOKS)})
    try:
        code, _ = assemble(src, base=0x200000, symbols=syms)
    except AsmError as e:
        raise SystemExit(f"the output does not assemble: {e}")
    log.info(f"68000 code: {len(code) // 1024} KB, {tr.n_dispatch} dispatch entries, "
             f"{len(tr.stubs)} jump targets with no code")
    if not args.quiet:
        if tr.warnings:
            print(f"{len(tr.warnings)} warnings:")
            for w in tr.warnings[:40]:
                print(f"  {w}")
            if len(tr.warnings) > 40:
                print(f"  ... and {len(tr.warnings) - 40} more")
        print(f"took {log.elapsed():.1f} s")


if __name__ == "__main__":
    main()
