"""nes2st analyzer.

  python -m tools.analyzer GAME.nes trace.json [more.json ...] [--out-dir out]

Writes out/codemap.json, out/report.md and out/hints.toml.
Progress is shown while it runs; -q turns it off.
"""

import argparse
import json
import os

from tools.progress import Log
from tools.tracer.trace import merge

from .analyze import Analysis
from .report import hints_toml, report_md


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.analyzer")
    ap.add_argument("rom")
    ap.add_argument("traces", nargs="*")
    ap.add_argument("--out-dir", default="out")
    ap.add_argument("--region", choices=["pal", "ntsc"], default="pal")
    ap.add_argument("-v", "--verbose", action="store_true", help="more detail while running")
    ap.add_argument("-q", "--quiet", action="store_true", help="no progress output")
    args = ap.parse_args(argv)
    log = Log(quiet=args.quiet, verbose=args.verbose)

    with open(args.rom, "rb") as f:
        rom = f.read()
    log.info(f"ROM {os.path.basename(args.rom)} ({len(rom) // 1024} KB)")
    trace = None
    for p in args.traces:
        with open(p, encoding="utf-8") as f:
            t = json.load(f)
        sites = sum(len(a) for a in t.get("executed", {}).values())
        log.info(f"Trace {p}: {t['frames']} frames, {sites} instruction sites")
        trace = t if trace is None else merge(trace, t)
    if not args.traces:
        log.info("No traces given: only the code reachable from the vectors will be found")

    an = Analysis(rom, trace, region=args.region, log=log).run()

    os.makedirs(args.out_dir, exist_ok=True)
    paths = {name: os.path.join(args.out_dir, name)
             for name in ("codemap.json", "report.md", "hints.toml")}
    with open(paths["codemap.json"], "w", encoding="utf-8") as f:
        json.dump(an.to_json(), f, indent=1)
    with open(paths["report.md"], "w", encoding="utf-8") as f:
        f.write(report_md(an, os.path.basename(args.rom), trace["frames"] if trace else 0))
    with open(paths["hints.toml"], "w", encoding="utf-8") as f:
        f.write(hints_toml(an))
    for name, p in paths.items():
        log.info(f"Wrote {p} ({max(1, os.path.getsize(p) // 1024)} KB)")

    if not args.quiet:
        needed, total = an.flag_stats()
        n_tr = sum(1 for i in an.instrs.values() if i.traced)
        print(f"{len(an.instrs)} instructions ({n_tr} traced), {len(an.functions)} functions, "
              f"{len(an.jump_tables)} jump tables")
        print(f"flags: {needed} of {total} results are read")
        for k, v in sorted(an.problems.items()):
            print(f"  {k:16s} {len(v)}")
        print(f"took {an.log.elapsed():.1f} s")


if __name__ == "__main__":
    main()
