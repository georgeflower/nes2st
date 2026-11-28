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
                  bank_plan=None, bank_slots=None):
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
    if cart.mapper not in (0, 1, 2, 3, 7):
        raise BuildError(f"mapper {cart.mapper} is not supported by the ST runtime")
    if cart.four_screen:
        raise BuildError("four-screen nametables are not supported")
    entries = entries_of(tr, game_src)
    for need in ("reset", "nmi"):
        if need not in entries:
            raise BuildError(f"the {need} handler was not found")
    nbanks = len(cart.prg) // 0x4000
    kw = dict(top=top, test=test, autoplay=autoplay, split_delay=split_delay,
              max_skip=max_skip, hstep=hstep, region=region)
    if bank_plan is not None and "packed" not in bank_plan:
        bank_plan = dict(bank_plan, packed=packed_banks(cart, bank_plan["cold"]))
    prog = _assemble(cart, nes, tr, entries, game_src, kw, bank_plan, log)
    need = prog.info["memory"]
    if bank_plan is None and mem_limit and not test and need > mem_limit * 1024:
        plan = choose_bank_plan(an, cart, tr.fixed, need, mem_limit * 1024, bank_slots, log)
        if plan:
            prog = _assemble(cart, nes, tr, entries, game_src, kw, plan, log)
            log.info(f"Memory: {need // 1024} KB with every bank as it is; "
                     f"{prog.info['memory'] // 1024} KB with banks "
                     f"{', '.join(str(b) for b in plan['cold'])} packed "
                     f"({plan['slots']} unpacked at a time)")
            if prog.info["memory"] > mem_limit * 1024:
                log.info("Warning: " + f"the program still needs {prog.info['memory'] // 1024} KB, "
                         f"more than --mem-limit {mem_limit} KB")
    return prog


def packed_banks(cart, banks):
    from .lz import pack
    out = {}
    for b in banks:
        out[b] = pack(cart.prg[b * 0x4000:(b + 1) * 0x4000])
    return out


def choose_bank_plan(an, cart, fixed, need, limit, slots, log):
    """Which banks to keep packed so the program fits in `limit` bytes: the
    ones the traces saw mapped in the fewest frames first. More unpack slots
    cost memory but keep more packed banks unpacked at once; the choice with
    the fewest frames spent in packed banks wins."""
    nbanks = len(cart.prg) // 0x4000
    if cart.mapper not in (1, 2) or nbanks <= 2:
        log.info("Warning: " + f"the program needs {need // 1024} KB; packing banks is only done for "
                 f"MMC1 and UxROM games")
        return None
    use = {int(k[1:]): v for k, v in (an.trace.get("bank_frames") or {}).items()}
    cands = sorted((b for b in range(nbanks) if b != fixed), key=lambda b: (use.get(b, 0), b))
    if not an.trace.get("bank_frames"):
        log.info("Warning: " + "the traces do not say how often each bank is used (trace again with this "
                 "version of the tracer); packing banks in number order")
    log.info(f"The program needs {need // 1024} KB, over the limit: packing ROM banks")
    packed = {}
    best = None
    for nslots in ([slots] if slots else [1, 2, 3]):
        size = need + nslots * 0x4000
        cold = []
        for b in cands:
            if size <= limit:
                break
            if b not in packed:
                packed.update(packed_banks(cart, [b]))
            size -= 0x4000 - ((len(packed[b]) + 1) & ~1)
            cold.append(b)
        # the fewer frames the packed banks were used in, the fewer unpacks
        cost = (size > limit, sum(use.get(b, 0) for b in cold), nslots)
        if best is None or cost < best[0]:
            best = (cost, {"cold": cold, "slots": nslots, "packed": {b: packed[b] for b in cold}})
    return best[1]


def _assemble(cart, nes, tr, entries, game_src, kw, plan, log):
    nbanks = len(cart.prg) // 0x4000
    st = StSource(cart.mapper, nes.mapper, cart.chr_ram, nbanks, tr.fixed, entries,
                  bank_plan=plan, **kw)
    src = st.source() + "\n" + game_src
    chr_rom = b"" if cart.chr_ram else bytes(cart.chr[:0x2000])
    blobs = []
    for b in range(nbanks):
        if plan and b in plan["cold"]:
            data = plan["packed"][b]
            blobs.append(data + bytes(len(data) & 1))
        else:
            blobs.append(bytes(cart.prg[b * 0x4000:(b + 1) * 0x4000]))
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
        syms["prg"] = syms[f"bank{tr.fixed}"] - tr.fixed * 0x4000 if plan else base + code_len
        text_len = code_len + len(prg) + len(chr_rom)
        bss, bss_len = bss_symbols(base + text_len, screens, nslots)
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
    }
    return Program(text, bss_len, relocs, sym_a, info)
