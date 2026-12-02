"""nes2st tracer.

  python -m tools.tracer run  GAME.nes --frames 3000 [--input play.txt|run.fm2] [--mash SEED]
                              [--region pal|ntsc] [--out trace.json] [--merge-into old.json]
  python -m tools.tracer merge a.json b.json ... --out all.json
  python -m tools.tracer stats trace.json

Progress is shown while it runs; -v adds more detail, -q turns it off.
Ctrl+C stops a run early and still saves what was traced.

--input also takes an FCEUX movie (.fm2, text form, recorded from power-on).
--input-offset N moves the input N frames later (negative: earlier), for
when a movie's frames do not line up with the tracer's.

--shots N saves a picture of the screen every N frames (PNG, in shots/ or
--shots-dir), to see where the game is.

Input script: one line per change, "<frame> <buttons>", buttons separated by
'+' or spaces, '-' for none. The buttons are held until the next line.

    0    -
    120  START
    126  -
    200  RIGHT+A
"""

import argparse
import json
import os
import random
import sys

from .cpu6502 import IllegalOpcode
from .movie import load_movie, MovieError
from .screen import FrameState, render, write_png
from .nes import BUTTONS, NES
from .trace import Tracer, merge
from ..progress import Log


def parse_input(path):
    events = []
    with open(path, "rb") as f:
        raw = f.read()
    # PowerShell 5 writes UTF-16 with "echo ... > file"; newer versions UTF-8
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig")
    for n, line in enumerate(text.splitlines(), 1):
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


def load_input(path, offset=0, region="pal", log=None):
    """Button changes from an input script or an .fm2 movie, as a sorted
    list of (frame, buttons)."""
    import os
    if not os.path.isfile(path):
        here = os.path.join(os.path.dirname(__file__), "..", "..", "inputs")
        known = sorted(os.listdir(here)) if os.path.isdir(here) else []
        raise SystemExit(f"Error: input script {path} not found. Give the path to one "
                         f"(the inputs folder has: {', '.join('inputs/' + k for k in known)}), "
                         f"or use --mash N for random buttons instead.")
    if path.lower().endswith(".fm2"):
        try:
            movie = load_movie(path)
        except MovieError as e:
            sys.exit(str(e))
        if log:
            rom = movie.header.get("romFilename", "?")
            log.info(f"Movie {os.path.basename(path)}: {len(movie.frames)} frames, "
                     f"recorded on {'PAL' if movie.pal else 'NTSC'} with ROM '{rom}'")
            if movie.pal != (region == "pal"):
                log.info(f"Note: the movie was recorded on "
                         f"{'PAL' if movie.pal else 'NTSC'} but this runs "
                         f"{region.upper()}; it will probably go out of step")
            for note in movie.notes:
                log.info(f"Note: {note}")
        return movie.events(offset), len(movie.frames)
    events = parse_input(path)
    if offset:
        events = sorted((max(0, f + offset), m) for f, m in events)
    return events, None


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
    log = Log(quiet=args.quiet, verbose=args.verbose)
    with open(args.rom, "rb") as f:
        rom = f.read()
    nes = NES(rom, region=args.region)
    cart = nes.cart
    log.info(f"ROM {os.path.basename(args.rom)}: mapper {cart.mapper} ({nes.mapper.name}), "
             f"{cart.prg_banks} x 16 KB PRG, {'CHR RAM' if cart.chr_ram else 'CHR ROM'}, "
             f"SHA-1 {cart.sha1[:12]}")
    tracer = Tracer(nes)
    if args.input:
        script, length = load_input(args.input, args.input_offset, args.region, log)
        events = iter(script)
        log.info(f"Input: {len(script)} changes from {args.input}")
        if args.frames is None and length:
            args.frames = length + 60
            log.info(f"Running to the end of the movie: {args.frames} frames")
    elif args.mash is not None:
        events = mash_input(args.mash)
        log.info(f"Input: random buttons (seed {args.mash})")
    else:
        events = iter([])
        log.info("Input: none (no buttons pressed)")
    if args.frames is None:
        args.frames = 600
    log.info(f"Running {args.frames} frames ({args.region.upper()}, "
             f"{args.frames / (50 if args.region == 'pal' else 60):.0f} s of game time). "
             f"Ctrl+C stops early and still saves the trace.")

    if args.shots:
        os.makedirs(args.shots_dir, exist_ok=True)
        log.info(f"Saving a picture of the screen every {args.shots} frames in "
                 f"{args.shots_dir}{os.sep}")
    nxt = next(events, None)
    held = 0
    prog = log.progress(args.frames, "frame")
    seen_regions = set()
    ram_sites = 0
    stopped = None
    try:
        for f in range(args.frames):
            while nxt is not None and nxt[0] <= f:
                held = nxt[1]
                nxt = next(events, None)
                log.detail(f"frame {f}: buttons {buttons_str(held)}")
            shot = args.shots and f % args.shots == 0
            if shot:
                state = FrameState(nes)
                nes.ppu.log = []
            nes.run_frame(held)
            if shot:
                path = os.path.join(args.shots_dir, f"frame{f:06d}.png")
                write_png(path, render(state, nes.ppu.log), args.shot_scale)
                nes.ppu.log = None
                log.detail(f"frame {f}: picture saved to {path}")
            if log.verbose:
                for region in tracer.executed.keys() - seen_regions:
                    seen_regions.add(region)
                    log.detail(f"frame {f}: first code run in {region}")
                if len(tracer.ram_code) > ram_sites:
                    if ram_sites == 0:
                        log.detail(f"frame {f}: code is running from RAM")
                    ram_sites = len(tracer.ram_code)
            if f % 10 == 0:
                sites = sum(len(d) for d in tracer.executed.values())
                prog.update(f + 1, f"code sites {sites}")
    except IllegalOpcode as e:
        tracer.illegal = {"site": tracer.loc(e.pc), "opcode": f"{e.opcode:02X}",
                          "frame": nes.frame}
        stopped = f"illegal opcode ${e.opcode:02X} at {tracer.loc(e.pc)} (frame {nes.frame})"
    except KeyboardInterrupt:
        stopped = f"stopped by Ctrl+C at frame {nes.frame}"
    sites = sum(len(d) for d in tracer.executed.values())
    prog.done(nes.frame, f"code sites {sites}")
    if stopped:
        log.info(f"Stopped: {stopped}")

    data = tracer.to_json()
    if args.merge_into:
        log.info(f"Merging with {args.merge_into}")
        with open(args.merge_into, encoding="utf-8") as f:
            data = merge(json.load(f), data)
    out = args.out or args.merge_into or "trace.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    log.info(f"Wrote {out} ({os.path.getsize(out) // 1024} KB)")
    if not args.quiet:
        print_stats(data)


def buttons_str(mask):
    names = [n for n, b in BUTTONS.items() if mask & b]
    return "+".join(names) if names else "-"


def cmd_merge(args):
    log = Log(quiet=args.quiet)
    data = None
    for p in args.traces:
        log.info(f"Reading {p}")
        with open(p, encoding="utf-8") as f:
            t = json.load(f)
        data = t if data is None else merge(data, t)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    log.info(f"Wrote {args.out} ({data['frames']} frames in total)")
    if not args.quiet:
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
    r.add_argument("--frames", type=int, default=None,
                   help="frames to run (default 600, or the movie's length)")
    r.add_argument("--region", choices=["pal", "ntsc"], default="pal")
    r.add_argument("--input", help="input script or .fm2 movie")
    r.add_argument("--input-offset", type=int, default=0, metavar="N",
                   help="move the input N frames later (negative: earlier)")
    r.add_argument("--mash", type=int, metavar="SEED")
    r.add_argument("--out")
    r.add_argument("--merge-into")
    r.add_argument("--shots", type=int, default=0, metavar="N",
                   help="save a PNG of the screen every N frames")
    r.add_argument("--shots-dir", default="shots", help="folder for the pictures")
    r.add_argument("--shot-scale", type=int, default=2, help="pixel size (default 2)")
    r.add_argument("-v", "--verbose", action="store_true",
                   help="also log button changes and first code run in each bank")
    r.add_argument("-q", "--quiet", action="store_true", help="no progress output")
    m = sub.add_parser("merge")
    m.add_argument("traces", nargs="+")
    m.add_argument("--out", required=True)
    m.add_argument("-q", "--quiet", action="store_true")
    s = sub.add_parser("stats")
    s.add_argument("trace")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        cmd_run(args)
    elif args.cmd == "merge":
        cmd_merge(args)
    else:
        with open(args.trace, encoding="utf-8") as f:
            print_stats(json.load(f))


if __name__ == "__main__":
    main()
