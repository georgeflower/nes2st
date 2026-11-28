"""Builds an Atari ST program (GEMDOS .PRG) from a NES ROM and its traces:
the translated code, the ST runtime, the PRG (and CHR) ROM as data, and
everything else in the BSS.

Relocation: the source is assembled at two different addresses; every
long word that differs between the two is an address, and goes into the
PRG's relocation table.
"""

import struct

from tools.analyzer.analyze import Analysis
from tools.m68k.asm import assemble, AsmError
from tools.tracer.nes import NES
from tools.translator.translate import Translator, TranslateError

from .runtime_st import StSource, bss_symbols

DELTA = 0x123400       # second assembly address (keeps alignment), for finding relocations


class BuildError(Exception):
    pass


class Program:
    """text = code + ROM data; relocs = offsets of longs to relocate."""

    def __init__(self, text, bss_len, relocs, syms, info):
        self.text, self.bss_len, self.relocs, self.syms, self.info = text, bss_len, relocs, syms, info

    def prg_bytes(self):
        hdr = struct.pack(">HIIIIIIH", 0x601A, len(self.text), 0, self.bss_len, 0, 0, 0, 0)
        return hdr + self.text + reloc_table(self.relocs)


def reloc_table(offsets):
    if not offsets:
        return b"\0\0\0\0"
    out = bytearray(struct.pack(">I", offsets[0]))
    prev = offsets[0]
    for o in offsets[1:]:
        d = o - prev
        if d <= 0 or d & 1:
            raise BuildError(f"bad relocation order at {o:#x}")
        while d > 254:
            out.append(1)
            d -= 254
        out.append(d)
        prev = o
    out.append(0)
    return bytes(out)


def entries_of(tr, src):
    out = {}
    for name, label in tr.entry_labels().items():
        addr = int(label.split("_")[1], 16)
        out[name] = (label if f"\n{label}:" in src else None, addr)
    return out


def uses_wram(an):
    """Could the game touch $6000-$7FFF? Not when the board has no RAM there
    (MMC2) and no instruction or trace points at it."""
    if an.cart.mapper != 9:
        return True
    from tools.tracer.cpu6502 import ABS, ABSX, ABSY
    for ins in an.instrs.values():
        if ins.loc[0] == "wram":
            return True
        if ins.mode in (ABS, ABSX, ABSY) and ins.operand is not None \
                and 0x5F00 <= ins.operand < 0x8000 and ins.mn not in ("JMP", "JSR"):
            return True
    for regs in an.trace.get("mem_regions", {}).values():
        if "wram" in regs:
            return True
    return False


def translate(rom, trace, log, omit=()):
    an = Analysis(rom, trace, log=log).run()
    try:
        tr = Translator(an, log=log, omit=omit)
        log.info(f"Translating {len(an.instrs)} instructions")
        src = tr.translate()
    except TranslateError as e:
        raise BuildError(f"translation failed: {e}")
    return an, tr, src


def build_program(rom, trace=None, log=None, top=24, test=False, translated=None, autoplay=None,
                  split_delay=2, max_skip=1, hstep=1, region=None, mem_limit=None,
                  bank_plan=None, bank_slots=None, chr_plan=None):
    """Returns a Program. `translated` = (analysis, translator, source) to
    reuse a translation. `mem_limit` (KB): if the program (with its BSS)
    would need more on a real ST, the banks the traces saw least are kept
    packed and unpacked when mapped (`bank_plan` sets that by hand:
    {"cold": [banks], "slots": n})."""
    from tools.progress import Log
    log = log or Log(quiet=True)
    an, tr, game_src = translated or translate(rom, trace, log)
    region = region or (trace or {}).get("region") or "pal"
    nes = NES(rom)
    cart = nes.cart
    if cart.mapper not in (0, 1, 2, 3, 7, 9):
        raise BuildError(f"mapper {cart.mapper} is not supported by the ST runtime")
    if cart.four_screen:
        raise BuildError("four-screen nametables are not supported")
    entries = entries_of(tr, game_src)
    for need in ("reset", "nmi"):
        if need not in entries:
            raise BuildError(f"the {need} handler was not found")
    kw = dict(top=top, test=test, autoplay=autoplay, split_delay=split_delay,
              max_skip=max_skip, hstep=hstep, region=region, wram=uses_wram(an),
              layout={"U": an.U, "fixed_start": an.fixed_start, "fixed_off": an.fixed_off,
                      "switched": list(an.switched)})
    if bank_plan is not None and "packed" not in bank_plan:
        bank_plan = dict(bank_plan, packed=packed_banks(cart, bank_plan["cold"], an.U))
    if chr_plan is not None and "packed" not in chr_plan:
        from .lz import pack
        chr_plan = dict(chr_plan, packed={b: pack(bytes(cart.chr[b * 0x1000:(b + 1) * 0x1000]))
                                          for b in chr_plan["cold"]})
    prog = _assemble(cart, nes, tr, entries, game_src, kw, bank_plan, log, chr_plan)
    need = prog.info["memory"]
    plan = bank_plan
    if bank_plan is None and mem_limit and not test and need > mem_limit * 1024:
        plan = choose_bank_plan(an, cart, need, mem_limit * 1024, bank_slots, log)
        if plan:
            prog = _assemble(cart, nes, tr, entries, game_src, kw, plan, log, chr_plan)
            log.info(f"Memory: {need // 1024} KB with every bank as it is; "
                     f"{prog.info['memory'] // 1024} KB with banks "
                     f"{', '.join(str(b) for b in plan['cold'])} packed "
                     f"({plan['slots']} unpacked at a time)")
        else:
            plan = None
    if chr_plan is None and mem_limit and not test and prog.info["memory"] > mem_limit * 1024 \
            and cart.mapper == 9 and not cart.chr_ram:
        before = prog.info["memory"]
        cplan = choose_chr_plan(an, cart, before, mem_limit * 1024, log)
        if cplan:
            prog = _assemble(cart, nes, tr, entries, game_src, kw, plan, log, cplan)
            log.info(f"Memory: {before // 1024} KB; {prog.info['memory'] // 1024} KB with "
                     f"{len(cplan['cold'])} of the 4 KB CHR banks packed "
                     f"({cplan['slots']} unpacked at a time)")
            prog.info["chr_packed"] = cplan["cold"]
    if mem_limit and not test and prog.info["memory"] > mem_limit * 1024:
        log.info("Warning: " + f"the program still needs {prog.info['memory'] // 1024} KB, "
                 f"more than --mem-limit {mem_limit} KB")
    return prog


def choose_chr_plan(an, cart, need, limit, log, nslots=4):
    """CHR ROM switched in 4 KB banks (MMC2): keep the banks the traces saw
    least packed, unpacked into one of `nslots` slots when a register picks
    them. Banks on show in more than a quarter of the frames stay as they
    are."""
    from .lz import pack
    nchr = len(cart.chr) // 0x1000
    pages = {int(k): v for k, v in (an.trace.get("chr_frames") or {}).items()}
    use = {b: max(pages.get(b * 4 + k, 0) for k in range(4)) for b in range(nchr)}
    frames = an.trace.get("frames") or 1
    cands = sorted((b for b in range(nchr) if use[b] * 4 <= frames), key=lambda b: (use[b], b))
    size = need + nslots * 0x1000
    cold, packed = [], {}
    for b in cands:
        if size <= limit:
            break
        data = pack(bytes(cart.chr[b * 0x1000:(b + 1) * 0x1000]))
        if len(data) > 0xE00:
            continue                    # hardly packs: not worth it
        packed[b] = data
        size -= 0x1000 - ((len(data) + 1) & ~1)
        cold.append(b)
    if size >= need:
        return None
    return {"cold": sorted(cold), "slots": nslots, "packed": packed}


def packed_banks(cart, banks, U=0x4000):
    from .lz import pack
    out = {}
    for b in banks:
        out[b] = pack(cart.prg[b * U:(b + 1) * U])
    return out


def choose_bank_plan(an, cart, need, limit, slots, log):
    """Which banks to keep packed so the program fits in `limit` bytes: the
    ones the traces saw mapped in the fewest frames first. More unpack slots
    cost memory but keep more packed banks unpacked at once; the choice with
    the fewest frames spent in packed banks wins."""
    U = an.U
    nbanks = len(cart.prg) // U
    if cart.mapper not in (1, 2, 4, 9) or nbanks <= 2:
        log.info("Warning: " + f"the program needs {need // 1024} KB; packing banks is only done for "
                 f"MMC1, UxROM, MMC2 and MMC3 games")
        return None
    use = {int(k[1:]): v for k, v in (an.trace.get("bank_frames") or {}).items()}
    fixed = {b for b in an.fixed.values() if b is not None}
    # a bank the game maps in more than a quarter of the traced frames would
    # be unpacked again and again: those stay as they are, limit or not
    frames = an.trace.get("frames") or 1
    hot = {b for b, n in use.items() if n * 4 > frames}
    cands = sorted((b for b in range(nbanks) if b not in fixed and b not in hot),
                   key=lambda b: (use.get(b, 0), b))
    if not an.trace.get("bank_frames"):
        log.info("Warning: " + "the traces do not say how often each bank is used (trace again with this "
                 "version of the tracer); packing banks in number order")
    log.info(f"The program needs {need // 1024} KB, over the limit: packing ROM banks")
    packed = {}
    best = None
    for nslots in ([slots] if slots else [1, 2, 3]):
        size = need + nslots * U
        cold = []
        for b in cands:
            if size <= limit:
                break
            if b not in packed:
                packed.update(packed_banks(cart, [b], U))
            size -= U - ((len(packed[b]) + 1) & ~1)
            cold.append(b)
        # the fewer frames the packed banks were used in, the fewer unpacks
        cost = (size > limit, sum(use.get(b, 0) for b in cold), nslots)
        if best is None or cost < best[0]:
            best = (cost, {"cold": cold, "slots": nslots, "packed": {b: packed[b] for b in cold}})
    return best[1]


def _assemble(cart, nes, tr, entries, game_src, kw, plan, log, chr_plan=None):
    U = kw["layout"]["U"]
    nbanks = len(cart.prg) // U
    st = StSource(cart.mapper, nes.mapper, cart.chr_ram, nbanks, tr.fixed, entries,
                  bank_plan=plan, **kw)
    nchr = len(cart.chr) // 0x1000
    st.chr_banks = nchr
    st.chr_plan = chr_plan
    src = st.source() + "\n" + game_src
    chr_blobs = []
    if st.chr_banked:                   # 4 KB banks, some maybe packed
        for b in range(nchr):
            if chr_plan and b in chr_plan["cold"]:
                data = chr_plan["packed"][b]
                chr_blobs.append(data + bytes(len(data) & 1))
            else:
                chr_blobs.append(bytes(cart.chr[b * 0x1000:(b + 1) * 0x1000]))
        chr_rom = b"".join(chr_blobs)
    else:
        chr_rom = b"" if cart.chr_ram else bytes(cart.chr[:0x2000])
    blobs = []
    for b in range(nbanks):
        if plan and b in plan["cold"]:
            data = plan["packed"][b]
            blobs.append(data + bytes(len(data) & 1))
        else:
            blobs.append(bytes(cart.prg[b * U:(b + 1) * U]))
    prg = b"".join(blobs)
    screens = 2 if kw["test"] else 1
    nslots = plan["slots"] if plan else 0

    def layout(base, code_len):
        code_len = (code_len + 3) & ~3
        syms = {"chr_rom": base + code_len + len(prg)}
        a = base + code_len
        for b, blob in enumerate(blobs):
            syms[f"bank{b}"] = a
            a += len(blob)
        for b, blob in enumerate(chr_blobs):
            syms[f"chrbank{b}"] = a
            a += len(blob)
        syms["prg"] = syms[f"bank{tr.fixed}"] - tr.fixed * U if plan else base + code_len
        text_len = code_len + len(prg) + len(chr_rom)
        bss, bss_len = bss_symbols(base + text_len, screens, nslots, U,
                                   chr_buf=not st.chr_banked, wram=kw["wram"],
                                   chr_slots=chr_plan["slots"] if chr_plan else 0)
        syms.update(bss)
        syms["bss_len"] = bss_len
        return syms, text_len, bss_len

    log.info("Assembling the ST program")
    try:
        syms0, _, _ = layout(0, 0)
        code, _ = assemble(src, base=0, symbols=syms0)
        syms_a, text_len, bss_len = layout(0, len(code))
        code_a, sym_a = assemble(src, base=0, symbols=syms_a)
        syms_b, _, _ = layout(DELTA, len(code))
        code_b, _ = assemble(src, base=DELTA, symbols=syms_b)
    except AsmError as e:
        raise BuildError(f"the ST program does not assemble: {e}")
    if len(code_a) != len(code) or len(code_b) != len(code):
        raise BuildError("code size changed between assemblies")
    relocs = []
    i = 0
    n = len(code_a)
    while i < n - 1:
        if code_a[i:i + 2] != code_b[i:i + 2]:
            va = int.from_bytes(code_a[i:i + 4], "big")
            vb = int.from_bytes(code_b[i:i + 4], "big")
            if i + 4 > n or (vb - va) & 0xFFFFFFFF != DELTA:
                raise BuildError(f"code at offset {i:#x} changes with the load address "
                                 f"but is not a 32-bit address")
            relocs.append(i)
            i += 4
        else:
            i += 2
    code_len = (len(code_a) + 3) & ~3
    text = code_a + bytes(code_len - len(code_a)) + prg + chr_rom
    assert len(text) == text_len
    info = {
        "code": len(code_a), "rom": len(prg) + len(chr_rom), "bss": bss_len,
        "relocs": len(relocs), "dispatch": tr.n_dispatch, "stubs": len(tr.stubs),
        "untranslated_entries": [n for n, (lab, _) in entries.items() if lab is None],
        "memory": text_len + bss_len + 256, "packed": plan["cold"] if plan else [],
        "wram": kw["wram"],
    }
    return Program(text, bss_len, relocs, sym_a, info)
