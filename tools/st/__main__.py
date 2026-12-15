"""nes2st ST builder: a NES game as an Atari ST program on a floppy image.

  python -m tools.st GAME.nes trace.json [more.json ...]
                     [--out-dir builds] [--check 150]

Translates the game, adds the ST runtime (PPU, mapper, controls, drawing),
and writes:

  builds/ZN2A001.ST    a 720 KB floppy image with the program in AUTO, so it
                       starts when the ST boots from it. Each build takes
                       the next number (ZN2A002.ST, ...), or give --disk.
  builds/ZELDA.PRG     the same program on its own (for Hatari's GEMDOS
                       drive, or copying to a real disk)

--compare N runs a test build next to the tracer's 6502 for N NMIs (with
--check-input buttons) and compares NES RAM after each, like the test bench
but with the ST's own PPU, mapper and controller code. The first difference
is printed with the 6502 instruction that wrote the byte.

--check N first runs a test build of the program in Unicorn (no TOS) for N
frames and saves pictures of the ST screen, to see that the game gets as
far as its title screen before trying it in Hatari.

Keys on the ST: arrows = d-pad, X or Control = A, Z, Space or Alternate
= B, Tab = Select, Return = Start, Esc = quit. A joystick in port 1 works
too (fire = A).
"""

import argparse
import os
import re
import sys

from tools.progress import Log
from tools.translator.__main__ import load_traces

from .build import build_program, translate, BuildError
from .disk import make_disk, DiskError
from .runtime_st import KEYS


def next_disk_name(out_dir, prefix):
    """PREFIX000.ST, then PREFIX001.ST and on: one more than the highest
    already in out_dir."""
    pat = re.compile(re.escape(prefix) + r"(\d{3})\.ST$", re.I)
    n = -1
    if os.path.isdir(out_dir):
        for f in os.listdir(out_dir):
            m = pat.match(f)
            if m:
                n = max(n, int(m.group(1)))
    return f"{prefix}{n + 1:03d}.ST"


def prg_name(rom_path, given):
    if given:
        name = given
    else:
        base = os.path.splitext(os.path.basename(rom_path))[0]
        name = re.sub(r"[^A-Za-z0-9]", "", base)[:8] or "GAME"
    name = name.upper()
    if not name.endswith(".PRG"):
        name = name[:8] + ".PRG"
    return name


def check_run(rom, translated, args, log):
    from .harness import StHarness, HarnessError
    from tools.tracer.__main__ import load_input
    log.info(f"Check: running a test build for {args.check} frames in Unicorn")
    prog = build_program(rom, log=log, top=args.top, test=True, translated=translated,
                         split_delay=args.split_delay, hstep=args.hscroll_step,
                         region=args.region)
    h = StHarness(prog)
    events = []
    if args.check_input:
        events, _ = load_input(args.check_input, args.check_input_offset, args.region, log)
    os.makedirs(args.shots_dir, exist_ok=True)
    every = args.check_every or args.check
    prog_ = log.progress(args.check, "frames")
    held = 0
    ei = 0
    try:
        for f in range(args.check):
            while ei < len(events) and events[ei][0] <= f:
                held = events[ei][1]
                ei += 1
            for bit, codes in KEYS.items():
                h.press(codes[0], down=bool(held & bit))
            h.run_frames(1)
            prog_.update(f + 1)
            if (f + 1) % every == 0 or f + 1 == args.check:
                path = os.path.join(args.shots_dir, f"st_{f + 1:05d}.png")
                h.save_png(path)
                log.detail(f"Picture: {path}")
    except HarnessError as e:
        prog_.done(f)
        h.save_png(os.path.join(args.shots_dir, "st_stopped.png"))
        log.info(f"Check stopped at frame {f + 1}: {e}")
        log.info(h.stack_report())
        return False
    prog_.done(args.check)
    log.info(f"Check: {args.check} frames ran; pictures in {args.shots_dir}")
    log.info(h.stack_report())
    return True


def buttons_from(args, log):
    from tools.tracer.__main__ import load_input
    events = []
    if args.check_input:
        events, _ = load_input(args.check_input, args.check_input_offset, args.region, log)

    def buttons(frame):
        held = 0
        for f, mask in events:
            if f > frame:
                break
            held = mask
        return held
    return buttons


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.st")
    ap.add_argument("rom")
    ap.add_argument("traces", nargs="+")
    ap.add_argument("--out-dir", help="the game's folder: the disk image and program go in its "
                    "disk/ folder, the 68000 source in src/ (default: builds/NAME, NAME the "
                    "program's name in lower case, e.g. builds/smb)")
    ap.add_argument("--disk", help="disk image name (default: next free PREFIX###.ST)")
    ap.add_argument("--prefix", help="disk image name before the number (default: the "
                    "program's name, so SUPERMAR000.ST, SUPERMAR001.ST, ...)")
    ap.add_argument("--prg-name", help="program name on the disk (default: from the ROM name)")
    ap.add_argument("--top", type=int, default=24,
                    help="first NES line shown; the ST shows 200 of the 240 (default 24)")
    ap.add_argument("--check", type=int, default=0, metavar="N",
                    help="run a test build for N frames in Unicorn first, with pictures")
    ap.add_argument("--check-every", type=int, default=0, metavar="N",
                    help="a picture every N frames during --check (default: only the last)")
    ap.add_argument("--compare", type=int, default=0, metavar="N",
                    help="run a test build next to the 6502 for N NMIs and compare RAM "
                         "after each (finds mistakes in the ST's PPU, mapper and controller code)")
    ap.add_argument("--check-input", help="buttons for --check and --compare: input script "
                                          "or .fm2 movie")
    ap.add_argument("--check-input-offset", type=int, default=0, metavar="N")
    ap.add_argument("--split-delay", type=int, default=2, metavar="LINES",
                    help="lines from sprite 0's top line to where the scroll split shows "
                         "(the game's delay after the hit; Zelda: 18)")
    ap.add_argument("--max-skip", type=int, default=1, metavar="N",
                    help="when the ST falls behind, skip drawing up to N frames in a row so "
                         "the game keeps its speed (0: never skip; default 1)")
    ap.add_argument("--hscroll-step", type=int, default=8, choices=(1, 2, 4, 8, 16), metavar="PIXELS",
                    help="while the picture moves sideways, round its scroll to this many "
                         "pixels; the exact scroll comes back when it stops. 8 (default): the "
                         "background is kept twice (64 KB), lines are moved by words and only "
                         "the new column drawn; 4 and 2: smoother, 4 and 8 copies of the "
                         "background (128 and 256 KB; if they do not fit, the step goes up and "
                         "the log says so); 16: one copy, fastest, big steps (Zelda); 1: exact, "
                         "but every line is drawn again each frame (slow)")
    ap.add_argument("--mem-limit", type=int, default=400, metavar="KB",
                    help="if the program needs more than this once loaded, ROM banks the traces "
                         "saw least are kept packed and unpacked when the game maps them "
                         "(default 400: a 512 KB ST; 0: never)")
    ap.add_argument("--big-limit", type=int, default=900, metavar="KB",
                    help="if the program cannot fit --mem-limit even with banks packed, build "
                         "it for a 1 MB ST with this limit instead, and say so (default 900; "
                         "0: never, keep trying the 512 KB limit)")
    ap.add_argument("--bank-slots", type=int, choices=(1, 2, 3, 4), metavar="N",
                    help="how many packed banks can be unpacked at once (16 KB each; "
                         "default: 2 if that fits, else 1)")
    ap.add_argument("--region", choices=("pal", "ntsc"),
                    help="the NES the game is for: pal runs the ST screen at 50 Hz, ntsc at "
                         "60 Hz with NTSC sound pitches (default: the trace's region)")
    ap.add_argument("--shots-dir", default="shots")
    ap.add_argument("--autoplay", help="build the program to play this input script or .fm2 by "
                                       "itself (for profiling and showing bugs); the keys "
                                       "work again when it ends")
    ap.add_argument("--source", action=argparse.BooleanOptionalAction, default=True,
                    help="also write the whole program as 68000 source (NAME.S, vasm's Motorola "
                         "syntax) and the ROM data it includes (NAME.ROM); on unless --no-source")
    ap.add_argument("--no-idioms", action="store_true",
                    help="translate every loop instruction by instruction, without the "
                         "hand-written routines for common loops (to compare)")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)
    if args.no_idioms:
        os.environ["NES2ST_NO_IDIOMS"] = "1"
    log = Log(quiet=args.quiet, verbose=args.verbose)
    for p in [args.rom] + args.traces + [x for x in (args.check_input, args.autoplay) if x]:
        if not os.path.exists(p):
            ap.exit(2, f"File not found: {p}\n")
    with open(args.rom, "rb") as f:
        rom = f.read()
    trace = load_traces(args.traces, log)
    args.region = args.region or trace.get("region") or "pal"
    log.info(f"Region: {args.region} ({'60' if args.region == 'ntsc' else '50'} Hz)")
    try:
        translated = translate(rom, trace, log)
        if args.compare:
            from .compare import compare_run
            ok, n, lines, h = compare_run(rom, translated, args.compare,
                                          buttons_from(args, log), log, top=args.top,
                                          region=args.region)
            for line in lines:
                print(line)
            os.makedirs(args.shots_dir, exist_ok=True)
            path = os.path.join(args.shots_dir, "compare_last.png")
            h.save_png(path)
            log.info(f"The ST screen at that point: {path}")
        if args.check and not check_run(rom, translated, args, log):
            log.info("Building the disk anyway")
        autoplay = None
        if args.autoplay:
            from tools.tracer.__main__ import load_input
            autoplay, _ = load_input(args.autoplay, 0, args.region, log)
        prog = build_program(rom, log=log, top=args.top, translated=translated, autoplay=autoplay,
                             split_delay=args.split_delay, max_skip=args.max_skip,
                             hstep=args.hscroll_step, region=args.region,
                             mem_limit=args.mem_limit, bank_slots=args.bank_slots,
                             big_limit=args.big_limit)
    except BuildError as e:
        sys.exit(f"build failed: {e}")
    i = prog.info
    total = i["memory"]
    packed = f" ({len(i['packed'])} banks packed)" if i["packed"] else ""
    log.info(f"Program: {i['code'] // 1024} KB of 68000 code, {i['rom'] // 1024} KB of ROM{packed}, "
             f"{i['bss'] // 1024} KB of work memory; {total // 1024} KB in all once loaded "
             f"(the second screen is TOS's own)")
    machine = i.get("machine", "512 KB")
    if machine != "512 KB":
        log.info(f"Note: this program needs a {machine} ST, not a 512 KB one "
                 f"({total // 1024} KB once loaded; a 512 KB ST has about {args.mem_limit} KB free)")
    elif total > 400 * 1024:
        log.info("Note: that is more than the ~400 KB a 512 KB ST has free")
    if i["untranslated_entries"]:
        log.info(f"Note: {', '.join(i['untranslated_entries'])} handler starts in the interpreter")
    name = prg_name(args.rom, args.prg_name)
    data = prog.prg_bytes()
    game_dir = args.out_dir or os.path.join("builds", name[:-4].lower())
    disk_dir = os.path.join(game_dir, "disk")
    src_dir = os.path.join(game_dir, "src")
    os.makedirs(disk_dir, exist_ok=True)
    disk = args.disk or next_disk_name(disk_dir, args.prefix or name[:-4])
    dat_name, dat = None, None
    try:
        img = make_disk({f"AUTO/{name}": data})
    except DiskError:
        # too big for the floppy as one file: the ROM data goes in a packed
        # file of its own, read in when the program starts
        dat_name = name[:-4] + ".DAT"
        data, dat = prog.rom_outside(dat_name)
        log.info(f"Note: the program is too big for a 720 KB disk as one file; its ROM "
                 f"data goes in {dat_name} ({len(dat) // 1024} KB packed), which the program "
                 f"reads in when it starts (keep it next to {name})")
        try:
            img = make_disk({f"AUTO/{name}": data, f"AUTO/{dat_name}": dat})
        except DiskError as e:
            sys.exit(f"disk image failed: {e}")
    dpath = os.path.join(disk_dir, disk)
    with open(dpath, "wb") as f:
        f.write(img)
    ppath = os.path.join(disk_dir, name)
    with open(ppath, "wb") as f:
        f.write(data)
    if dat is not None:
        with open(os.path.join(disk_dir, dat_name), "wb") as f:
            f.write(dat)
    spath = os.path.splitext(ppath)[0] + ".sym"
    with open(spath, "w") as f:
        for k, v in sorted(prog.syms.items(), key=lambda kv: kv[1]):
            if "." in k or k in ("bss_len", "bss_longs", "prg") or k == k.upper():
                continue        # (upper case: equ constants, not addresses)
            f.write(f"{v:08x} T {k}\n")
    log.info(f"Wrote {dpath} (AUTO\\{name}, {len(data) // 1024} KB), {ppath} and "
             f"{spath} (symbols for Hatari's debugger: symbols {os.path.basename(spath)} TEXT)")
    if args.source:
        os.makedirs(src_dir, exist_ok=True)
        base = os.path.join(src_dir, name[:-4])
        rpath, apath = base + ".ROM", base + ".S"
        with open(rpath, "wb") as f:
            f.write(prog.parts[1])
        src = prog.source(rpath, name)
        with open(apath, "w", encoding="utf-8", newline="\n") as f:
            f.write(src)
        log.info(f"Wrote {apath} ({len(src) // 1024} KB of 68000 source, vasm's Motorola syntax) "
                 f"and {rpath} (the ROM banks it includes); checking it assembles to the same program")
        from tools.m68k.asm import assemble, AsmError
        try:
            code, _ = assemble(src, base=0, incdir=os.path.dirname(apath) or ".")
        except AsmError as e:
            sys.exit(f"the written source does not assemble: {e}")
        if code != prog.text:
            sys.exit("the written source assembles to a different program")
        log.info(f"Same program. To build it yourself: vasmm68k_mot -Ftos -nosym -o {name} "
                 f"{os.path.basename(apath)}")
    if not args.quiet:
        print(f"took {log.elapsed():.1f} s")


if __name__ == "__main__":
    main()
