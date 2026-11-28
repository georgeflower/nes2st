"""The ST runtime against the 6502: a test build of the ST program runs in
Unicorn next to the tracer's NES, with the same buttons, and NES RAM and
cartridge RAM are compared after every NMI. Like the test bench, but with
the ST's own PPU, mapper and controller code instead of the bench's Python
ones, so it finds mistakes in those."""

from tools.bench.bench import Reference, compare, parse_loc

from .build import build_program
from .harness import StHarness, HarnessError


def describe(ref, an, d):
    a, rv, tv, w = d
    rw = ref.where(w) if w else "never written"
    ins = an.instrs.get(parse_loc(rw)) if w else None
    rw_s = f"{rw} {ins.text()}" if ins else rw
    return f"${a:04X}: 6502 ${rv:02X} (last written by {rw_s}), ST ${tv:02X}"


def compare_run(rom, translated, nmis, buttons, log, top=24, region="pal", **build_kw):
    """Returns (ok, nmis compared, lines to print)."""
    an = translated[0]
    ref = Reference(rom, region)
    log.info(f"Running the 6502 reference for {nmis} NMIs")
    prog = log.progress(nmis, "NMI")
    f = 0
    while len(ref.snaps) < nmis and f < nmis + 120:
        ref.run_frame(buttons(f))
        f += 1
        prog.update(len(ref.snaps))
    prog.done(len(ref.snaps))
    st = build_program(rom, log=log, top=top, test=True, translated=translated, region=region,
                       **build_kw)
    h = StHarness(st)
    h.pad_log = ref.pad_log
    log.info("Running the ST program")
    prog = log.progress(len(ref.snaps), "NMI")
    k = 0
    try:
        for k, snap in enumerate(ref.snaps):
            h.run_nmis(1)
            ram, wram = h.ram()
            if not st.info.get("wram", True):
                wram = snap[2]          # (no RAM at $6000 on this board)
            diffs = compare(ref, None, snap, ram, wram)
            prog.update(k + 1)
            if diffs:
                prog.done(k + 1)
                lines = [f"NES RAM differs after NMI {k + 1} (6502 frame {snap[0]}); "
                         f"{len(diffs)} byte(s):"]
                lines += ["  " + describe(ref, an, d) for d in diffs[:16]]
                lines.append(h.stack_report())
                return False, k + 1, lines, h
    except HarnessError as e:
        prog.done(k)
        return False, k, [f"Stopped after {k} NMIs (6502 frame {ref.snaps[k][0]}): {e}",
                          h.stack_report()], h
    prog.done(len(ref.snaps))
    return True, len(ref.snaps), [f"{len(ref.snaps)} NMIs: RAM matches", h.stack_report()], h
