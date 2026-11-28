"""Human-readable report and a draft hints file from an Analysis."""

from .analyze import fmt_loc, label, parse_loc

SECTIONS = [
    ("unresolved", "Calls and jumps into a switched bank with no known target",
     "The translator cannot tell which bank is meant. More trace coverage fixes most of these; "
     "otherwise name the bank in the game config."),
    ("rts_trick", "RTS used as a jump",
     "The code pushes an address and returns to it. Each site needs its targets known (from traces) "
     "and goes through the dispatch table."),
    ("rti_trick", "RTI used as a jump", ""),
    ("dropped_return", "JSR with inline data after it",
     "The called routine pulls the return address off the stack and uses it to read what follows "
     "the JSR: a jump table or other data. Jump table sizes are estimates; check them and put the "
     "right count in the config."),
    ("indirect_jump", "Indirect jumps", "Go through the dispatch table at run time."),
    ("stack_pointer", "Stack pointer reads/writes",
     "TSX/TXS. Usually harmless (reset code, saving the stack), but anything that walks the stack "
     "needs the 6502 stack kept for real in that routine."),
    ("ram_code", "Code that runs from RAM", ""),
    ("idle_loop", "Idle loops", "Loops that only wait. Their run counts are left out of the hottest "
     "functions above."),
    ("pointer_regions", "Indexed/indirect reads that reach more than one kind of memory",
     "These go through the general mem_read routine instead of a direct read."),
    ("sprite0_poll", "Sprite 0 hit busy-waits", ""),
    ("vblank_wait", "Vblank busy-waits", ""),
    ("overlap", "Overlapping instructions", ""),
    ("data_reached", "Code paths that run into invalid bytes",
     "Usually a branch that never goes that way in practice, falling into data. Check if any "
     "point at real code."),
    ("banking", "Banking", ""),
    ("bank_choice", "Calls and tables that depend on the caller's bank",
     "This code is reached with different banks mapped, so the target is picked at run time "
     "from the bank that is mapped. Nothing to do unless one of the banks listed is wrong."),
    ("effect_bank", "Calls into a switched bank worked out from the bank in effect",
     "The fixed-bank code here always runs with the same bank mapped: the bank of the code "
     "that called it, or the bank the traces saw."),
    ("inferred_bank", "Calls into a switched bank worked out from the code",
     "Each of these follows an 'LDA #bank / JSR <bank-switch routine>'. The same rule was checked "
     "against every such call in the traces first."),
    ("static_only", "Untraced code", ""),
]


def report_md(an, rom_name, trace_frames):
    j = an.to_json()
    lines = [f"# nes2st analysis: {rom_name}", ""]
    lines.append(f"ROM SHA-1 `{an.cart.sha1}`, mapper {an.cart.mapper} ({an.nes.mapper.name}), "
                 f"{an.banks} x {an.U // 1024} KB PRG, traces cover {trace_frames} frames.")
    fw = ", ".join(f"${k} = {v or 'switched'}" for k, v in j["fixed_windows"].items())
    lines += ["", f"Bank windows: {fw}.", ""]

    lines += ["## Banks", "", "| bank | code bytes | of which ran | tables | other (data/unknown) |",
              "|---|---:|---:|---:|---:|"]
    for b, s in j["banks"].items():
        lines.append(f"| {b} | {s['code_bytes']} | {s['traced_bytes']} | {s['table_bytes']} | {s['other_bytes']} |")
    n_tr = sum(1 for i in an.instrs.values() if i.traced)
    lines += ["", f"{len(an.instrs)} instructions known, {n_tr} of them ran in the traces. "
              f"{len(an.functions)} functions.", ""]

    needed, total = an.flag_stats()
    pct = 100 * needed / total if total else 0
    lines += ["## Flags", "",
              f"Of {total} flag results the code produces, {needed} ({pct:.0f} %) are ever read. "
              f"The rest never need computing.", ""]

    hot = sorted(j["functions"].items(), key=lambda kv: -kv[1]["busy_count"])[:20]
    lines += ["## Hottest functions", "",
              "Where the CPU time goes in the traces, not counting busy-wait loops. Good candidates "
              "for hand-written ST versions. A function's count is its own code only: not what it "
              "calls, and not other functions it jumps into.", "",
              "| function | instructions run | size (bytes) | entered by |", "|---|---:|---:|---|"]
    for f, info in hot:
        if info["busy_count"] == 0:
            break
        lines.append(f"| `{label(parse_loc(f))}` | {info['busy_count']} | {info['bytes']} | "
                     f"{', '.join(info['entered_by'])} |")
    lines.append("")
    bi = j["bank_inference"]
    if bi["routines"]:
        lines += ["## Bank switching", "",
                  f"Bank-switch routine(s): {', '.join('`' + label(parse_loc(r)) + '`' for r in bi['routines'])}. "
                  f"Working out the bank from 'LDA #n / JSR' was checked against {bi['checked_ok']} "
                  f"calls in the traces ({bi['disagreed']} disagreed) and used for {bi['used']} "
                  f"calls/jumps that did not run.", ""]
        bf = j["bank_flow"]
        if bf["checked_ok"] or bf["disagreed"]:
            lines += [f"Bank in effect (which bank fixed-bank code runs with, carried from the "
                      f"callers): checked against {bf['checked_ok']} JSR/JMP sites where the "
                      f"traces saw the bank ({bf['disagreed']} disagreed).", ""]
            for ex in bf["examples"]:
                lines.append(f"- {ex}")
            if bf["examples"]:
                lines.append("")

    lines += ["## Things the translator needs help with", ""]
    any_problem = False
    for key, title, note in SECTIONS:
        items = an.problems.get(key)
        if not items:
            continue
        any_problem = True
        lines += [f"### {title} ({len(items)})", ""]
        if note:
            lines += [note, ""]
        shown = items[:60]
        lines += [f"- {x}" for x in shown]
        if len(items) > len(shown):
            lines.append(f"- ... and {len(items) - len(shown)} more (see codemap.json)")
        lines.append("")
    if not any_problem:
        lines.append("Nothing found.")
    if an.trace.get("illegal"):
        lines += ["", f"**The trace stopped on an illegal opcode:** {an.trace['illegal']}"]
    return "\n".join(lines) + "\n"


def hints_toml(an):
    out = ["# Draft hints from the analyzer. Check each one, then copy what is",
           "# right into the game's config.", "", "[hints]"]

    def arr(name, items, comment):
        out.append(f"# {comment}")
        if not items:
            out.append(f"{name} = []")
            return
        out.append(f"{name} = [")
        for it in items:
            out.append(f'  "{it}",')
        out.append("]")

    arr("jump_tables", [f"{label(s)}:{len(e)}" for s, e in sorted(an.jump_tables.items())],
        "JSR site : number of table entries (estimated)")
    arr("stack_tricks", sorted({label(parse_loc(s)) for s in an.trace.get("rts_jumps", {})}),
        "RTS used as a jump")
    arr("sprite0_poll", [label(l) for l in sorted(an.sprite0_polls)],
        "busy-waits on sprite 0: replace with a timer split")
    arr("vblank_wait", [label(l) for l in sorted(an.vblank_waits)],
        "busy-waits on vblank: hook to the ST VBL")
    arr("idle_loop", [label(l) for l in sorted(an.idle_loops)],
        "loops that only wait for the NMI")
    unresolved = sorted({label(l) for l, _, _ in an.unresolved})
    arr("unresolved", unresolved, "jumps into a switched bank: give the bank, e.g. \"b7_C123=b2\"")
    return "\n".join(out) + "\n"
