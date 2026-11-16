"""nes2st tracer.

  python -m tools.tracer run  GAME.nes --frames 3000 [--input play.txt] [--mash SEED]
                              [--region pal|ntsc] [--out trace.json] [--merge-into old.json]
  python -m tools.tracer merge a.json b.json ... --out all.json
  python -m tools.tracer stats trace.json

Input script: one line per change, "<frame> <buttons>", buttons separated by
'+' or spaces, '-' for none. The buttons are held until the next line.

    0    -
    120  START
    126  -
    200  RIGHT+A
"""

import argparse
import json
import random
import sys

from .cpu6502 import IllegalOpcode
from .nes import BUTTONS, NES
from .trace import Tracer, merge


def parse_input(path):
    events = []
    with open(path) as f:
        for n, line in enumerate(f, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.replace("+", " ").split()
            try:
                frame = int(parts[0])
            except ValueError:
                sys.exit(f"{path}:{n}: expected a frame number")
            mask = 0
            for b in parts[1:]:
                if b == "-":
                    continue
                if b.upper() not in BUTTONS:
                    sys.exit(f"{path}:{n}: unknown button {b!r}")
                mask |= BUTTONS[b.upper()]
            events.append((frame, mask))
    events.sort()
    return events


def mash_input(seed):
    """Random button presses held for a few frames each. Crude, but it gets
    past title screens and wanders around, which is often enough for a first
    coverage pass."""
    rng = random.Random(seed)
    frame, held = 0, 0
    while True:
        yield frame, held
        frame += rng.randint(4, 30)
        held = 0
        for name in rng.sample(list(BUTTONS), rng.randint(0, 2)):
            held |= BUTTONS[name]


def cmd_run(args):
    rom = open(args.rom, "rb").read()
    nes = NES(rom, region=args.region)
    tracer = Tracer(nes)
    if args.input:
        events = iter(parse_input(args.input))
    elif args.mash is not None:
        events = mash_input(args.mash)
    else:
        events = iter([])
    nxt = next(events, None)
    held = 0
    for f in range(args.frames):
        while nxt is not None and nxt[0] <= f:
            held = nxt[1]
            nxt = next(events, None)
        try:
            nes.run_frame(held)
        except IllegalOpcode as e:
            tracer.illegal = {"site": tracer.loc(e.pc), "opcode": f"{e.opcode:02X}",
                              "frame": nes.frame}
            print(f"stopped: {e} (frame {nes.frame})", file=sys.stderr)
            break
    data = tracer.to_json()
    if args.merge_into:
        data = merge(json.load(open(args.merge_into)), data)
    out = args.out or args.merge_into or "trace.json"
    with open(out, "w") as f:
        json.dump(data, f, indent=1)
    print_stats(data)
    print(f"wrote {out}")


def cmd_merge(args):
    data = json.load(open(args.traces[0]))
    for p in args.traces[1:]:
        data = merge(data, json.load(open(p)))
    with open(args.out, "w") as f:
        json.dump(data, f, indent=1)
    print_stats(data)


def print_stats(data):
    rom = data["rom"]
    print(f"ROM {rom['sha1'][:12]}  mapper {rom['mapper']} ({rom['mapper_name']})  "
          f"{rom['prg_banks_16k']} x 16 KB PRG  frames {data['frames']}")
    for region, addrs in data["executed"].items():
        n = len(addrs)
        hot = sorted(addrs.items(), key=lambda kv: -kv[1])[:3]
        hot_s = ", ".join(f"{a}x{c}" for a, c in hot)
        print(f"  {region:5s} {n:6d} instruction sites   hottest: {hot_s}")
    for key in ("indirect_jumps", "rts_jumps", "rti_jumps", "dropped_returns",
                "stack_sites", "bank_writes"):
        print(f"  {key:16s} {len(data[key])}")
    print(f"  interrupts       {data['interrupts']}")
    if data.get("illegal"):
        print(f"  ILLEGAL OPCODE   {data['illegal']}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.tracer")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("rom")
    r.add_argument("--frames", type=int, default=600)
    r.add_argument("--region", choices=["pal", "ntsc"], default="pal")
    r.add_argument("--input")
    r.add_argument("--mash", type=int, metavar="SEED")
    r.add_argument("--out")
    r.add_argument("--merge-into")
    m = sub.add_parser("merge")
    m.add_argument("traces", nargs="+")
    m.add_argument("--out", required=True)
    s = sub.add_parser("stats")
    s.add_argument("trace")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        cmd_run(args)
    elif args.cmd == "merge":
        cmd_merge(args)
    else:
        print_stats(json.load(open(args.trace)))


if __name__ == "__main__":
    main()
