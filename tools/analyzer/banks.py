"""Which bank is mapped at $8000 while fixed-bank (and RAM) code runs.

Code in the fixed bank calls into $8000-$BFFF without saying which bank it
means: it gets whatever bank its caller left mapped. This pass carries the
bank along the code:

- code in a switched bank runs with that bank mapped, so anything it calls or
  jumps to in the fixed bank starts with that bank;
- 'LDA #n / JSR <bank switch>' maps bank n from there on;
- a fixed-bank routine that never switches banks (directly or through what it
  calls) gives back the bank it was given; one that does gives back what was
  mapped at its RTS;
- the reset code starts with the power-on bank; interrupt handlers can start
  under any bank;
- the traces add the banks actually seen at each fixed-bank JSR/JMP.

Only for layouts with one switched window at $8000 and the rest fixed
(MMC1 mode 3, UxROM, MMC2).
"""

from collections import defaultdict

from tools.tracer.cpu6502 import ABS, ABSX, ABSY, IMM, IND

ANY = -1  # "could be any bank"


class BankFlow:
    def __init__(self, an):
        self.an = an

    def applicable(self):
        an = self.an
        return not an.pair32 and len(an.switched) == 1 and an.fixed[0xE000 if an.U == 0x2000 else 0xC000] is not None

    def free(self, loc):
        """Code whose $8000 bank is not fixed by where it lives."""
        an = self.an
        return loc[0] in ("ram", "wram") or (loc[0].startswith("b") and not an.is_switched(loc[1]))

    # -- which fixed-bank functions leave the bank alone --------------------
    def transparent(self):
        an = self.an
        direct_switch = {}
        callees = defaultdict(set)
        for e, body in an.functions.items():
            if not self.free(e):
                continue
            sw = e in an.switch_routines
            for l in body:
                ins = an.instrs[l]
                if ins.mn == "JSR":
                    for t in an._call_targets(ins):
                        if t in an.switch_routines:
                            sw = True
                        elif self.free(t):
                            callees[e].add(t)
                    # the entries of a table after this JSR finish this
                    # function's work, so they count as its callees
                    for t in an.jump_tables.get(l, ()):
                        if self.free(t):
                            callees[e].add(t)
                elif self._writes_mapper(ins):
                    sw = True
            direct_switch[e] = sw
        transparent = {e: not sw for e, sw in direct_switch.items()}
        changed = True
        while changed:
            changed = False
            for e, cs in callees.items():
                if transparent.get(e) and any(transparent.get(c) is False for c in cs):
                    transparent[e] = False
                    changed = True
        return transparent

    @staticmethod
    def _writes_mapper(ins):
        return (ins.mn.startswith("ST") and ins.mode in (ABS, ABSX, ABSY)
                and ins.operand >= 0x8000)

    # -- the flow ----------------------------------------------------------
    def run(self, use_trace=True):
        an = self.an
        st = defaultdict(set)
        work = []
        nb = an.banks

        def add(l, banks):
            if not banks or l not in an.instrs or not self.free(l):
                return
            s = st[l]
            n = len(s)
            s |= banks
            if len(s) != n:
                work.append(l)

        # where code starts
        for e, kinds in an.func_kind.items():
            if "reset" in kinds:
                add(e, {an.power_on_bank})
            if kinds & {"nmi", "irq"}:
                add(e, {ANY})
        for l, ins in an.instrs.items():
            if self.free(l) or not l[0].startswith("b"):
                continue
            bank = {int(l[0][1:])}
            for t in an.successors(ins):
                add(t, bank)
        for site, ents in an.jump_tables.items():
            if not self.free(site) and site[0].startswith("b"):
                for e in ents:
                    add(e, {int(site[0][1:])})
        if use_trace:
            for site, banks in an.trace.get("mapped", {}).items():
                r, a = site.split(":")
                add((r, int(a, 16)), {int(b[1:]) for b in banks})

        # the routine that jumps through a table: its entries get the bank
        # from the JSR in front of each table instead
        dispatch_jmps = set()
        for e in an.functions:
            if any(c in an.dropped for c in an.callers.get(e, ())):
                for l in an.functions[e]:
                    ins = an.instrs[l]
                    if ins.mn == "JMP" and ins.mode == IND:
                        dispatch_jmps.add(l)

        transparent = self.transparent()
        exit_state = defaultdict(set)
        waiting = defaultdict(set)  # function -> call sites waiting for its exit state

        # table entry -> the JSR sites whose tables list it
        table_owner = defaultdict(set)
        for site, ents in an.jump_tables.items():
            for e in ents:
                table_owner[e].add(site)

        def add_exit(l, banks, seen=None):
            """Code at l leaves the fixed bank for good (RTS, or a jump into
            banked code whose RTS returns to our caller): whoever called the
            functions holding l gets these banks back. A function reached
            through a jump table returns on behalf of the function holding
            the table, so that one gets them too."""
            seen = seen if seen is not None else set()
            for f in an.member_of.get(l, ()):
                if f in seen:
                    continue
                seen.add(f)
                if self.free(f) and not transparent.get(f, True):
                    before = len(exit_state[f])
                    exit_state[f] |= banks
                    if len(exit_state[f]) != before:
                        for w in waiting[f]:
                            add(w, exit_state[f])
                for site in table_owner.get(f, ()):
                    add_exit(site, banks, seen)

        def banked(t):
            return t[0].startswith("b") and not self.free(t)

        while work:
            l = work.pop()
            ins = an.instrs[l]
            s = st[l]
            fall = (l[0], (l[1] + ins.length) & 0xFFFF)
            if ins.mn == "JSR":
                targets = an._call_targets(ins)
                returns = l not in an.dropped
                for t in targets:
                    if t in an.switch_routines:
                        lda = an._prev_instr(l)
                        if lda is not None and lda.mn == "LDA" and lda.mode == IMM:
                            after = {lda.operand % nb}
                        else:
                            after = {ANY}
                        if returns:
                            add(fall, after)
                    elif self.free(t):
                        add(t, s)
                        if returns:
                            if transparent.get(t, True):
                                add(fall, s)
                            else:
                                waiting[t].add(fall)
                                add(fall, exit_state[t])
                    elif returns:
                        add(fall, s)  # banked code is assumed to leave the bank alone
                if not targets and returns:
                    add(fall, s)
                for e in an.jump_tables.get(l, ()):
                    add(e, s)
                    if banked(e):
                        add_exit(l, {int(e[0][1:])})
            elif ins.mn == "RTS":
                add_exit(l, s)
                for t in an._site_targets("rts_jumps", l):
                    add(t, s)
            elif l in dispatch_jmps:
                pass
            elif self._writes_mapper(ins):
                for t in an.successors(ins):
                    add(t, {ANY})
            else:
                for t in an.successors(ins):
                    add(t, s)
                    if ins.mn == "JMP" and banked(t):
                        add_exit(l, {int(t[0][1:])})
        return st

    # -- checking against the traces ----------------------------------------
    def check(self, st):
        """Compare the flow worked out without trace help against the banks
        the traces saw."""
        agree = disagree = 0
        bad = []
        idle = self.an.self_loops()
        for site, banks in self.an.trace.get("mapped", {}).items():
            r, a = site.split(":")
            l = (r, int(a, 16))
            if l not in st or l in idle:
                continue  # an idle loop sees whatever bank the NMI left
            seen = {int(b[1:]) for b in banks}
            pred = st[l]
            if ANY in pred:
                continue
            if seen <= pred:
                agree += 1
            else:
                disagree += 1
                bad.append(f"{site}: worked out {fmt_banks(pred)}, trace saw {fmt_banks(seen)}")
        return agree, disagree, bad


def fmt_banks(banks):
    if ANY in banks:
        return "any"
    return ",".join(f"b{b}" for b in sorted(banks)) or "-"
