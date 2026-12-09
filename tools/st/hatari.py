"""Runs a built ST program in Hatari (headless) and profiles it.

  python -m tools.st.hatari builds/ZELDA.PRG --tos etos512k.img
                            [--start 600] [--end 900] [--shot out.png] [--keys keys.txt]

The program is started from \\AUTO on Hatari's GEMDOS hard disk emulation.
Between VBL --start and --end Hatari's profiler counts the cycles of every
instruction; they are added up per routine using the .sym file the builder
wrote next to the program. Also shows how many NES frames ran in that time.

Needs hatari on the PATH and a TOS image (EmuTOS works:
emutos-512k-*/etos512k.img in this repo).
"""

import argparse
import collections
import os
import re
import shutil
import subprocess
import sys
import tempfile


def load_syms(path):
    syms = {}
    with open(path) as f:
        for line in f:
            p = line.split()
            if len(p) == 3:
                syms[p[2]] = int(p[0], 16)
    return syms


def aggregate(dat):
    """Cycles per routine from Hatari's 'profile save' file."""
    tot = collections.Counter()
    cur = "?"
    for line in dat.splitlines():
        m = re.match(r"^([A-Za-z_][\w.]*):$", line.strip())
        if m and not re.match(r"^[0-9a-f]{8} ", line):
            cur = m.group(1)
            continue
        m = re.match(r"^([0-9a-f]{8}) .*% \((\d+), (\d+)", line)
        if m:
            tot[cur] += int(m.group(3))
    return tot


def group(name):
    """Translated 6502 code (b5_8521 ...) counts as one item per bank."""
    m = re.match(r"^(b\d+|ram|wram)_[0-9A-F]{4}$", name)
    return f"6502 code {m.group(1)}" if m else name


def run(prg, sym, tos, start, end, shot=None, timeout=1200, extra=(), keep_dat=None, memsize=0):
    syms = load_syms(sym)
    work = tempfile.mkdtemp(prefix="nes2st_hatari_")
    try:
        os.makedirs(os.path.join(work, "hd", "AUTO"))
        shutil.copy(prg, os.path.join(work, "hd", "AUTO", os.path.basename(prg).upper()))
        dat = os.path.splitext(prg)[0] + ".DAT"     # ROM data kept in a file of its own
        if os.path.exists(dat):
            shutil.copy(dat, os.path.join(work, "hd", "AUTO", os.path.basename(dat).upper()))
        frames_off = syms["frames"]
        cmds = os.path.join(work, "cmds.txt")
        with open(cmds, "w") as f:
            f.write(f"b VBL = {start} :once\n")
        dat = os.path.join(work, "prof.dat")
        stdin = (f"m \"TEXT+${frames_off:x}\" 4\nprofile on\nb VBL = {end} :once\nc\n"
                 f"symbols {sym} TEXT\nprofile save {dat}\nm \"TEXT+${frames_off:x}\" 4\n" +
                 (f"screenshot {shot}\n" if shot else "") + "quit\n")
        env = dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy")
        args = ["hatari", "--tos", tos, "--machine", "st", "--memsize", str(memsize), "--sound", "off",
                "--fast-forward", "on", "--statusbar", "off", "--confirm-quit", "off",
                "--harddrive", os.path.join(work, "hd"), "--parse", cmds] + list(extra)
        out = subprocess.run(args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, env=env,
                             timeout=timeout).stdout
        counts = [int("".join(m), 16) for m in
                  re.findall(r"^[0-9A-F]{8}: ([0-9A-F]{2}) ([0-9A-F]{2}) ([0-9A-F]{2}) "
                             r"([0-9A-F]{2})", out, re.M | re.I)]
        with open(dat) as f:
            raw = f.read()
        prof = aggregate(raw)
        if keep_dat:
            with open(keep_dat, "w") as f:
                f.write(raw)
        return counts, prof, out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.st.hatari")
    ap.add_argument("prg")
    ap.add_argument("--sym", help="symbol file (default: next to the program)")
    ap.add_argument("--tos", required=True)
    ap.add_argument("--start", type=int, default=600, help="VBL to start profiling")
    ap.add_argument("--end", type=int, default=900, help="VBL to stop")
    ap.add_argument("--shot", help="save a screenshot at the end")
    ap.add_argument("--top", type=int, default=30, help="routines to list")
    ap.add_argument("--save", help="keep Hatari's per-instruction profile in this file")
    ap.add_argument("--hz", type=int, default=50, choices=(50, 60),
                    help="the program's screen rate (60 for an NTSC game), for frames a second")
    ap.add_argument("--memsize", type=int, default=0,
                    help="Hatari's --memsize: 0 = 512 KB (default, like the author's ST), "
                         "1 = 1 MB, 2 = 2 MB, 4 = 4 MB")
    args = ap.parse_args(argv)
    sym = args.sym or os.path.splitext(args.prg)[0] + ".sym"
    if not shutil.which("hatari"):
        sys.exit("hatari not found")
    counts, prof, out = run(args.prg, sym, args.tos, args.start, args.end, args.shot,
                            keep_dat=args.save, memsize=args.memsize)
    vbls = args.end - args.start
    if len(counts) == 2:
        n = counts[1] - counts[0]
        print(f"{n} NES frames in {vbls} VBLs: {args.hz * n / vbls:.1f} frames a second "
              f"({vbls / max(n, 1):.1f} VBLs a frame)")
    else:
        print("could not read the frame counter; Hatari said:")
        print(out[-2000:])
    total = sum(prof.values())
    grouped = collections.Counter()
    for k, v in prof.items():
        grouped[group(k)] += v
    print(f"{total} cycles profiled ({total / vbls:.0f} a VBL); by routine:")
    for k, v in grouped.most_common(args.top):
        print(f"  {k:28s} {v:11d} {100 * v / total:5.1f}%")


if __name__ == "__main__":
    main()
