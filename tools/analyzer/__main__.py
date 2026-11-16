"""nes2st analyzer.

  python -m tools.analyzer GAME.nes trace.json [more.json ...] [--out-dir out]

Writes out/codemap.json, out/report.md and out/hints.toml.
"""

import argparse
import json
import os

from tools.tracer.trace import merge

from .analyze import Analysis
from .report import hints_toml, report_md


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.analyzer")
    ap.add_argument("rom")
    ap.add_argument("traces", nargs="*")
    ap.add_argument("--out-dir", default="out")
    ap.add_argument("--region", choices=["pal", "ntsc"], default="pal")
    args = ap.parse_args(argv)

    with open(args.rom, "rb") as f:
        rom = f.read()
    trace = None
    for p in args.traces:
        with open(p) as f:
            t = json.load(f)
        trace = t if trace is None else merge(trace, t)

    an = Analysis(rom, trace, region=args.region).run()
    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "codemap.json"), "w") as f:
        json.dump(an.to_json(), f, indent=1)
    with open(os.path.join(args.out_dir, "report.md"), "w") as f:
        f.write(report_md(an, os.path.basename(args.rom), trace["frames"] if trace else 0))
    with open(os.path.join(args.out_dir, "hints.toml"), "w") as f:
        f.write(hints_toml(an))

    needed, total = an.flag_stats()
    n_tr = sum(1 for i in an.instrs.values() if i.traced)
    print(f"{len(an.instrs)} instructions ({n_tr} traced), {len(an.functions)} functions, "
          f"{len(an.jump_tables)} inline jump tables")
    print(f"flags: {needed} of {total} results are read")
    for k, v in sorted(an.problems.items()):
        print(f"  {k:16s} {len(v)}")
    print(f"wrote {args.out_dir}/codemap.json, report.md, hints.toml")


if __name__ == "__main__":
    main()
