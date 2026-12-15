"""nes2st in the terminal, by menus: pick the ROM, the recordings (traces)
and the build settings, see the commands, run them.

    python3 -m tools.ui [rom.nes]

Everything it does is the same tools.tracer and tools.st commands shown
before they run (they can be saved as a shell script). The choices are
remembered in .nes2st-ui.json in the folder it runs in.
"""

import glob
import json
import os
import re
import shlex
import subprocess
import sys

SETTINGS = ".nes2st-ui.json"
TRACE_DIR = "traces"
INPUT_DIR = "inputs"

BOLD = "\033[1m" if sys.stdout.isatty() else ""
DIM = "\033[2m" if sys.stdout.isatty() else ""
RED = "\033[31m" if sys.stdout.isatty() else ""
GREEN = "\033[32m" if sys.stdout.isatty() else ""
OFF = "\033[0m" if sys.stdout.isatty() else ""


class Quit(Exception):
    pass


# ---------------------------------------------------------------------------
# small helpers

def setup_completion():
    """Tab completes file names where a path is asked for."""
    try:
        import readline
    except ImportError:
        return

    def complete(text, state):
        t = os.path.expanduser(text)
        hits = glob.glob(t + "*")
        hits = [h + ("/" if os.path.isdir(h) else "") for h in sorted(hits)]
        return hits[state] if state < len(hits) else None

    readline.set_completer_delims(" \t\n;")
    readline.set_completer(complete)
    readline.parse_and_bind("tab: complete")


def ask(prompt, default=None):
    """A line of input; Enter gives the default. q quits."""
    d = f" [{default}]" if default not in (None, "") else ""
    try:
        s = input(f"{prompt}{d}: ").strip()
    except EOFError:
        raise Quit()
    if s.lower() in ("q", "quit", "exit"):
        raise Quit()
    return s if s else ("" if default is None else str(default))


def ask_int(prompt, default, lo=None, hi=None):
    while True:
        s = ask(prompt, default)
        try:
            v = int(s)
        except ValueError:
            print(f"{RED}  A whole number, please.{OFF}")
            continue
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            print(f"{RED}  Between {lo} and {hi}, please.{OFF}")
            continue
        return v


def ask_yes(prompt, default=True):
    while True:
        s = ask(prompt + " (y/n)", "y" if default else "n").lower()
        if s in ("y", "yes"):
            return True
        if s in ("n", "no"):
            return False
        print(f"{RED}  y or n, please.{OFF}")


def choose(title, items, default=None, extra=()):
    """items: [(key, label)]; extra: more [(key, label)] (letters). Returns a key."""
    print(f"\n{BOLD}{title}{OFF}")
    for i, (_, label) in enumerate(items, 1):
        print(f"  {i:2}) {label}")
    for k, label in extra:
        print(f"   {k or 'Enter'}) {label}" if k else f"  Enter) {label}")
    keys = {str(i): k for i, (k, _) in enumerate(items, 1)}
    keys.update({k: k for k, _ in extra})
    dflt = None
    if default is not None:
        for i, (k, _) in enumerate(items, 1):
            if k == default:
                dflt = str(i)
        if dflt is None and default in keys:
            dflt = default
    while True:
        s = ask("Choose", dflt)
        if s in keys:
            return keys[s]
        print(f"{RED}  Pick one of the numbers or letters above.{OFF}")


def shell_line(argv):
    """As typed in a terminal (python3 for this Python)."""
    argv = ["python3" if a == sys.executable else a for a in argv]
    return " ".join(shlex.quote(a) for a in argv)


def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(s):
    try:
        with open(SETTINGS, "w", encoding="utf-8") as f:
            json.dump(s, f, indent=1)
    except OSError as e:
        print(f"{DIM}(could not save the settings to {SETTINGS}: {e}){OFF}")


# ---------------------------------------------------------------------------
# the ROM

def rom_info(path):
    """What the iNES header says, or an error message."""
    from tools.tracer.nes import Cartridge, MAPPERS, RomError
    from tools.st.build import SUPPORTED_MAPPERS
    try:
        with open(path, "rb") as f:
            data = f.read()
        cart = Cartridge(data)
    except OSError as e:
        return None, f"cannot read {path}: {e.strerror}"
    except RomError as e:
        return None, f"{path}: {e}"
    name = MAPPERS[cart.mapper].name if cart.mapper in MAPPERS else "unknown"
    return {
        "sha1": cart.sha1,
        "mapper": cart.mapper,
        "mapper_name": name,
        "prg_kb": len(cart.prg) // 1024,
        "chr_kb": 0 if cart.chr_ram else len(cart.chr) // 1024,
        "battery": cart.battery,
        "four_screen": cart.four_screen,
        "traced": cart.mapper in MAPPERS,
        "supported": cart.mapper in SUPPORTED_MAPPERS and not cart.four_screen,
    }, None


def guess_region(path):
    n = os.path.basename(path).lower()
    if re.search(r"\((e|europe|eur|pal|g|f|s|i|sw|uk|a)\b|\bpal\b|\(europe\)", n):
        return "pal"
    return "ntsc"


def find_roms(extra_dirs):
    seen, out = set(), []
    for d in [".", "roms"] + list(extra_dirs):
        for p in sorted(glob.glob(os.path.join(d, "*.nes")) + glob.glob(os.path.join(d, "*.NES"))):
            a = os.path.abspath(p)
            if a not in seen:
                seen.add(a)
                out.append(p)
    return out


def pick_rom(st, given):
    if given:
        info, err = rom_info(given)
        if err:
            sys.exit(err)
        return given, info
    while True:
        roms = find_roms([st.get("rom_dir", "")] if st.get("rom_dir") else [])
        items = [(r, os.path.relpath(r)) for r in roms]
        key = choose("Which ROM?", items, default=st.get("rom"),
                     extra=[("t", "type a path (Tab completes)"), ("q", "quit")])
        if key == "q":
            raise Quit()
        path = ask("ROM file") if key == "t" else key
        path = os.path.expanduser(path)
        info, err = rom_info(path)
        if err:
            print(f"{RED}  {err}{OFF}")
            continue
        return path, info


def show_rom(path, info):
    print(f"\n{BOLD}{os.path.basename(path)}{OFF}")
    chr_ = f"{info['chr_kb']} KB CHR ROM" if info["chr_kb"] else "CHR RAM"
    print(f"  mapper {info['mapper']} ({info['mapper_name']}), {info['prg_kb']} KB PRG, {chr_}"
          + (", battery" if info["battery"] else ""))
    total = info["prg_kb"] + info["chr_kb"]
    if info["supported"]:
        note = "" if total <= 300 else " (big: banks may be packed, or it may need a 1 MB ST)"
        print(f"  {GREEN}The ST translation supports this game's hardware.{OFF}{note}")
    elif info["traced"]:
        print(f"  {RED}The recorder runs it, but the ST translation does not do this mapper "
              f"yet: recordings can be made, the build will stop.{OFF}")
    else:
        print(f"  {RED}Mapper {info['mapper']} is not supported, not even by the recorder.{OFF}")


# ---------------------------------------------------------------------------
# recordings

def trace_header(path):
    """sha1, region and frames from the start of a trace file (no full read)."""
    try:
        with open(path, encoding="utf-8") as f:
            head = f.read(800)
    except OSError:
        return None
    if '"nes2st-trace"' not in head:
        return None
    m = re.search(r'"sha1":\s*"([0-9a-f]+)"', head)
    r = re.search(r'"region":\s*"(\w+)"', head)
    n = re.search(r'"frames":\s*(\d+)', head)
    return {"sha1": m.group(1) if m else None, "region": r.group(1) if r else "?",
            "frames": int(n.group(1)) if n else 0}


def find_traces(sha1, dirs):
    seen, out = set(), []
    for d in dirs:
        for p in sorted(glob.glob(os.path.join(d, "*.json"))):
            a = os.path.abspath(p)
            if a in seen:
                continue
            seen.add(a)
            h = trace_header(p)
            if h and h["sha1"] == sha1:
                out.append((p, h))
    return out


def input_files():
    return sorted(glob.glob(os.path.join(INPUT_DIR, "*.txt")) +
                  glob.glob(os.path.join(INPUT_DIR, "*.fm2")))


def new_recording(rom, region, stem, n, last):
    """Settings for one recording; returns (argv, trace path)."""
    rec = dict(last)
    rec.setdefault("buttons", "random")
    rec.setdefault("seed", 1)
    rec.setdefault("frames", 3000)
    rec.setdefault("shots", 0)
    rec["region"] = region
    rec["out"] = os.path.join(TRACE_DIR, f"{stem}_{n}.json")
    while True:
        src = (f"random buttons, seed {rec['seed']}" if rec["buttons"] == "random"
               else f"script {rec['buttons']}")
        rows = [("buttons", f"Buttons:           {src}"),
                ("frames", f"Frames:            {rec['frames']}  "
                           f"({rec['frames'] / (50 if rec['region'] == 'pal' else 60):.0f} s)"),
                ("region", f"Region:            {rec['region']}  (pal 50 Hz, ntsc 60 Hz)"),
                ("shots", f"Pictures:          "
                          + (f"every {rec['shots']} frames, in shots/" if rec["shots"] else "none")),
                ("out", f"Save as:           {rec['out']}")]
        k = choose(f"Recording {n}: change a setting, or Enter to go on", rows,
                   extra=[("", "go on"), ("b", "back (no new recording)")])
        if k == "":
            break
        if k == "b":
            return None, None, rec
        if k == "buttons":
            files = input_files()
            items = [("random", "random buttons (mash)")] + [(f, f) for f in files]
            b = choose("Buttons", items, default=rec["buttons"],
                       extra=[("t", "type the path of a script or .fm2 movie")])
            if b == "t":
                b = os.path.expanduser(ask("Input file"))
                if not os.path.isfile(b):
                    print(f"{RED}  No such file: {b}{OFF}")
                    continue
            rec["buttons"] = b
            if b == "random":
                rec["seed"] = ask_int("Seed (another number gives other buttons)", rec["seed"], 0)
        elif k == "frames":
            rec["frames"] = ask_int("Frames to run", rec["frames"], 1, 1000000)
        elif k == "region":
            rec["region"] = choose("Region", [("ntsc", "ntsc (USA, Japan: 60 Hz)"),
                                               ("pal", "pal (Europe: 50 Hz)")], rec["region"])
        elif k == "shots":
            rec["shots"] = ask_int("A picture every N frames (0: none)", rec["shots"], 0)
        elif k == "out":
            rec["out"] = ask("Trace file", rec["out"])
    argv = [sys.executable, "-m", "tools.tracer", "run", rom, "--region", rec["region"],
            "--frames", str(rec["frames"]), "--out", rec["out"]]
    if rec["buttons"] == "random":
        argv += ["--mash", str(rec["seed"])]
    else:
        argv += ["--input", rec["buttons"]]
    if rec["shots"]:
        argv += ["--shots", str(rec["shots"]), "--shots-dir", "shots"]
    return argv, rec["out"], rec


def pick_traces(rom, info, region, st_rom):
    """Old traces to use and new recordings to make: (paths, [argv])."""
    stem = re.sub(r"[^A-Za-z0-9]+", "_", os.path.splitext(os.path.basename(rom))[0]).strip("_")
    dirs = [TRACE_DIR, ".", os.path.dirname(rom) or "."]
    found = find_traces(info["sha1"], dirs)
    chosen = [p for p, _ in found if p in st_rom.get("traces", [p for p, _ in found])]
    runs, new_paths = [], []
    last = st_rom.get("recording", {})
    while True:
        print(f"\n{BOLD}Recordings (traces) of this ROM{OFF}  "
              f"{DIM}what the game ran is what gets translated ahead of time{OFF}")
        for i, (p, h) in enumerate(found, 1):
            mark = "x" if p in chosen else " "
            print(f"  {i:2}) [{mark}] {p}  ({h['frames']} frames, {h['region']})")
        for p in new_paths:
            print(f"      [+] {p}  (new, recorded when you run)")
        if not found and not new_paths:
            print("      none yet")
        print("   n) make a new recording")
        if found:
            print("   a) use all   o) use none   numbers: switch those on or off (e.g. 1,3)")
        print("   Enter) go on")
        s = ask("Choose", "")
        if s == "":
            if not chosen and not new_paths:
                print(f"{RED}  The build needs at least one recording.{OFF}")
                continue
            break
        if s == "n":
            n = len(found) + len(new_paths) + 1
            while os.path.exists(os.path.join(TRACE_DIR, f"{stem}_{n}.json")):
                n += 1
            argv, path, last = new_recording(rom, region, stem, n, last)
            if argv:
                runs.append(argv)
                new_paths.append(path)
            continue
        if s == "a":
            chosen = [p for p, _ in found]
            continue
        if s == "o":
            chosen = []
            continue
        try:
            nums = [int(x) for x in re.split(r"[,\s]+", s) if x]
        except ValueError:
            print(f"{RED}  Numbers, n, a, o or Enter.{OFF}")
            continue
        for x in nums:
            if 1 <= x <= len(found):
                p = found[x - 1][0]
                if p in chosen:
                    chosen.remove(p)
                else:
                    chosen.append(p)
            else:
                print(f"{RED}  There is no {x}.{OFF}")
    st_rom["recording"] = last
    st_rom["traces"] = chosen + new_paths
    return chosen + new_paths, runs


# ---------------------------------------------------------------------------
# the build

BUILD_DEFAULTS = {
    "out_dir": "", "prefix": "", "disk": "", "prg_name": "", "top": 24,
    "max_skip": 1, "hscroll_step": 8, "split_delay": 2, "mem_limit": 400, "big_limit": 900,
    "check": 0, "check_input": "", "source": True, "autoplay": "",
}


def build_settings(rom, region, b):
    from tools.st.__main__ import next_disk_name, prg_name
    for k, v in BUILD_DEFAULTS.items():
        b.setdefault(k, v)
    if b["prefix"] == "ZN2A":
        b["prefix"] = ""            # (the old default: now the game's name)
    if b.get("ver", 1) < 2:
        b["source"] = True          # (source was off by default before)
        b["ver"] = 2
    if b.get("ver", 1) < 3:
        if b["out_dir"] == "builds":
            b["out_dir"] = ""       # (the old default: now builds/GAME)
        b["ver"] = 3
    if b.get("ver", 1) < 4:
        if b["hscroll_step"] == 1:
            b["hscroll_step"] = 8   # (the old default: now 8)
        b["ver"] = 4
    b["region"] = region
    while True:
        prg = prg_name(rom, b["prg_name"] or None)
        prefix = b["prefix"] or prg[:-4]
        game_dir = game_folder(rom, b)
        disk = b["disk"] or next_disk_name(os.path.join(game_dir, "disk"), prefix)
        check = "no"
        if b["check"]:
            check = f"{b['check']} frames" + (f" with {b['check_input']}" if b["check_input"] else "")
        rows = [
            ("out_dir", f"Output folder:     {game_dir}/disk and {game_dir}/src"
                        + ("" if b["out_dir"] else "  (builds/ + the program's name)")),
            ("disk", f"Disk image:        {disk}"
                     + ("" if b["disk"] else f"  (next free {prefix}###.ST)")),
            ("prefix", f"Disk name before the number: {prefix}"
                       + ("" if b["prefix"] else "  (the program's name)")),
            ("prg_name", f"Program name:      {prg}"),
            ("region", f"Region:            {b['region']}  (pal: 50 Hz screen, ntsc: 60 Hz)"),
            ("top", f"First NES line:    {b['top']}  (the ST shows 200 of the 240)"),
            ("max_skip", f"Skip drawing:      up to {b['max_skip']} frame(s) in a row when behind"),
            ("hscroll_step", f"Sideways scroll:   {b['hscroll_step']} px steps (8 default, 4 and 2 smoother, 16 fastest, 1 exact and slow)"),
            ("split_delay", f"Split delay:       {b['split_delay']} lines after sprite 0"),
            ("mem_limit", f"512 KB ST limit:   {b['mem_limit']} KB  (above it, banks are packed)"),
            ("big_limit", f"1 MB ST limit:     {b['big_limit']} KB  (0: never go to 1 MB)"),
            ("check", f"Test run first:    {check}"),
            ("autoplay", "Plays by itself:   " + (b["autoplay"] or "no")),
            ("source", "68000 source too:  " + ("yes (NAME.S, NAME.ROM)" if b["source"] else "no")),
        ]
        k = choose("Build settings: change one, or Enter to go on", rows,
                   extra=[("", "go on"), ("r", "reset these to the defaults")])
        if k == "":
            return b
        if k == "r":
            for kk, v in BUILD_DEFAULTS.items():
                b[kk] = v
            b["region"] = region
            continue
        if k == "out_dir":
            b["out_dir"] = ask("The game's folder; disk/ and src/ go in it "
                               "(Enter: builds/ + the program's name)", "")
        elif k == "disk":
            s = ask("Disk image name (Enter: the next free number)", "")
            if s and not s.upper().endswith(".ST"):
                s += ".ST"
            b["disk"] = s
        elif k == "prefix":
            b["prefix"] = ask("Name before the number (Enter: the program's name)", "")
        elif k == "prg_name":
            s = ask("Program name, up to 8 letters (Enter: from the ROM name)", "")
            b["prg_name"] = re.sub(r"[^A-Za-z0-9_]", "", s)[:8].upper()
        elif k == "region":
            b["region"] = choose("Region", [("ntsc", "ntsc (60 Hz)"), ("pal", "pal (50 Hz)")],
                                 b["region"])
        elif k == "top":
            b["top"] = ask_int("First NES line shown (0-40)", b["top"], 0, 40)
        elif k == "max_skip":
            b["max_skip"] = ask_int("Frames that may go undrawn in a row (0: never)",
                                    b["max_skip"], 0, 8)
        elif k == "hscroll_step":
            b["hscroll_step"] = int(choose("Sideways scroll step", [
                ("8", "8 pixels: fast (default), 64 KB for 2 copies of the background"),
                ("4", "4 pixels: smoother, 128 KB for 4 copies of the background"),
                ("2", "2 pixels: smoothest, 256 KB for 8 copies (needs a 1 MB ST)"),
                ("16", "16 pixels: fastest, moves in big steps"),
                ("1", "1 pixel: exact, slow (every line drawn again each frame)")], str(b["hscroll_step"])))
        elif k == "split_delay":
            b["split_delay"] = ask_int("Lines from sprite 0 to the split", b["split_delay"], 0, 64)
        elif k == "mem_limit":
            b["mem_limit"] = ask_int("KB the program may use on a 512 KB ST (0: no limit)",
                                     b["mem_limit"], 0, 4096)
        elif k == "big_limit":
            b["big_limit"] = ask_int("KB on a 1 MB ST (0: never build for 1 MB)",
                                     b["big_limit"], 0, 4096)
        elif k == "check":
            b["check"] = ask_int("Frames of test run (0: none)", b["check"], 0, 100000)
            if b["check"]:
                items = [("", "no buttons")] + [(f, f) for f in input_files()]
                b["check_input"] = choose("Buttons for the test run", items, b["check_input"])
        elif k == "autoplay":
            items = [("", "no: the keys play it")] + [(f, f) for f in input_files()]
            b["autoplay"] = choose("Build it to play an input script by itself?", items,
                                   b["autoplay"])
        elif k == "source":
            b["source"] = ask_yes("Also write the program as 68000 source", b["source"])


def game_folder(rom, b):
    """builds/smb unless another folder was given."""
    from tools.st.__main__ import prg_name
    return b["out_dir"] or os.path.join("builds", prg_name(rom, b["prg_name"] or None)[:-4].lower())


def build_argv(rom, traces, b):
    argv = [sys.executable, "-m", "tools.st", rom] + traces + [
        "--region", b["region"], "--top", str(b["top"])]
    if b["out_dir"]:
        argv += ["--out-dir", b["out_dir"]]
    if b["prefix"]:
        argv += ["--prefix", b["prefix"]]
    if b["disk"]:
        argv += ["--disk", b["disk"]]
    if b["prg_name"]:
        argv += ["--prg-name", b["prg_name"]]
    for key, opt in (("max_skip", "--max-skip"), ("hscroll_step", "--hscroll-step"),
                     ("split_delay", "--split-delay"), ("mem_limit", "--mem-limit"),
                     ("big_limit", "--big-limit")):
        if b[key] != BUILD_DEFAULTS[key]:
            argv += [opt, str(b[key])]
    if b["check"]:
        argv += ["--check", str(b["check"])]
        if b["check_input"]:
            argv += ["--check-input", b["check_input"]]
    if b["autoplay"]:
        argv += ["--autoplay", b["autoplay"]]
    if not b["source"]:
        argv.append("--no-source")
    return argv


# ---------------------------------------------------------------------------

def run_all(cmds):
    os.makedirs(TRACE_DIR, exist_ok=True)
    for i, (what, argv) in enumerate(cmds, 1):
        print(f"\n{BOLD}[{i}/{len(cmds)}] {what}{OFF}\n{DIM}$ {shell_line(argv)}{OFF}")
        try:
            r = subprocess.run(argv)
        except KeyboardInterrupt:
            print(f"\n{RED}Stopped.{OFF}")
            return False
        if r.returncode != 0:
            print(f"\n{RED}Step {i} ({what}) failed (exit code {r.returncode}); the messages "
                  f"above say why. The steps after it did not run.{OFF}")
            return False
    return True


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if not sys.stdin.isatty():
        sys.exit("tools.ui asks questions: run it in a terminal (or use tools.tracer and "
                 "tools.st directly)")
    if not os.path.isdir("tools"):
        sys.exit("run it from the nes2st folder (the one with tools/ in it): "
                 "python3 -m tools.ui")
    setup_completion()
    st = load_settings()
    print(f"{BOLD}nes2st{OFF}: a NES game as an Atari ST program.  "
          f"{DIM}Enter takes the value in [brackets]; q quits.{OFF}")
    try:
        rom, info = pick_rom(st, argv[0] if argv else None)
        st["rom"] = rom
        st["rom_dir"] = os.path.dirname(os.path.abspath(rom))
        show_rom(rom, info)
        if not info["traced"]:
            return 1
        per = st.setdefault("roms", {}).setdefault(info["sha1"], {})
        region = per.get("region") or guess_region(rom)
        region = choose("The game's region (guessed from the file name)",
                        [("ntsc", "ntsc: USA, Japan (60 Hz)"), ("pal", "pal: Europe (50 Hz)")],
                        region)
        per["region"] = region
        traces, runs = pick_traces(rom, info, region, per)
        b = build_settings(rom, region, per.setdefault("build", {}))
        save_settings(st)
        cmds = [("record", a) for a in runs]
        if info["supported"]:
            cmds.append(("build", build_argv(rom, traces, b)))
        else:
            print(f"\n{RED}No build: the ST translation does not do mapper "
                  f"{info['mapper']} yet. The recordings still run.{OFF}")
        if not cmds:
            print("Nothing to do.")
            return 0
        while True:
            print(f"\n{BOLD}The commands{OFF}")
            for what, a in cmds:
                print(f"  {DIM}# {what}{OFF}\n  {shell_line(a)}")
            k = choose("Now?", [], "r", extra=[("r", "run them"),
                                               ("s", "save them as a shell script"),
                                               ("q", "quit")])
            if k == "q":
                raise Quit()
            if k == "s":
                path = ask("Script file", f"build_{os.path.splitext(os.path.basename(rom))[0][:20]}.sh")
                with open(path, "w", encoding="utf-8") as f:
                    f.write("#!/bin/sh\n# made by python3 -m tools.ui\nset -e\nmkdir -p "
                            f"{TRACE_DIR}\n")
                    for what, a in cmds:
                        f.write(f"# {what}\n{shell_line(a)}\n")
                os.chmod(path, 0o755)
                print(f"Saved {path}: run it with  sh {path}")
                continue
            ok = run_all(cmds)
            if ok:
                g = game_folder(rom, b)
                print(f"\n{GREEN}Done.{OFF} The disk and program are in {g}/disk/, "
                      f"the 68000 source in {g}/src/")
            return 0 if ok else 1
    except Quit:
        save_settings(st)
        print("\nBye.")
        return 0
    except KeyboardInterrupt:
        print("\nBye.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
