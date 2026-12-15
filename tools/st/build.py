"""Builds an Atari ST program (GEMDOS .PRG) from a NES ROM and its traces:
the translated code, the ST runtime, the PRG (and CHR) ROM as data, and
everything else in the BSS.

Relocation: the source is assembled at two different addresses; every
long word that differs between the two is an address, and goes into the
PRG's relocation table.
"""

import os
import struct

from tools.analyzer.analyze import Analysis
from tools.m68k.asm import assemble, AsmError
from tools.tracer.nes import NES
from tools.translator.translate import Translator, TranslateError

from .runtime_st import STACK_SIZE, StSource, bss_layout, bss_symbols

DELTA = 0x123400       # second assembly address (keeps alignment), for finding relocations


# mappers the ST runtime does (iNES numbers)
SUPPORTED_MAPPERS = (0, 1, 2, 3, 4, 7, 9, 66, 71, 165)


class BuildError(Exception):
    pass


class Program:
    """text = code + ROM data; relocs = offsets of longs to relocate."""

    def __init__(self, text, bss_len, relocs, syms, info):
        self.text, self.bss_len, self.relocs, self.syms, self.info = text, bss_len, relocs, syms, info
        self.parts = None       # (source, ROM data, data labels, BSS layout) for source()

    def source(self, rom_file, prg_name="GAME.PRG"):
        """The whole program as one 68000 source file in vasm's Motorola
        syntax (with the ROM data in `rom_file`, read by incbin): assembled
        with vasm -Ftos it gives this program."""
        src, rom, labels, bss = self.parts
        out = [f"""; {self.info.get("title", "nes2st program")}
; Made by nes2st (https://github.com/georgeflower/nes2st). Assemble with
;   vasmm68k_mot -Ftos -nosym -o {prg_name} {os.path.basename(rom_file)[:-4]}.S
; with {os.path.basename(rom_file)} ({len(rom)} bytes: the NES ROM banks as the
; program keeps them) in the same folder.

    section text
""", src, """
    cnop    0,4
romdata:""", f'    incbin  "{os.path.basename(rom_file)}"']
        for name, off in labels:
            out.append(f"{name:<16}equ romdata{off:+d}")
        out.append("\n    section bss\nbss_start:")
        for name, size, align in bss:
            if align > 1:
                out.append(f"    cnop    0,{align}")
            out.append(f"{name}:")
            if size:
                out.append(f"    ds.b    {size}")
        out.append("    cnop    0,4\nbss_end:")
        out.append(f"stack_top       equ stack+{STACK_SIZE}")
        out.append(f"bss_len         equ {self.bss_len}")
        out.append(f"bss_longs       equ {self.bss_len // 4}")
        return "\n".join(out) + "\n"

    def prg_bytes(self):
        hdr = struct.pack(">HIIIIIIH", 0x601A, len(self.text), 0, self.bss_len, 0, 0, 0, 0)
        return hdr + self.text + reloc_table(self.relocs)

    def rom_outside(self, dat_name):
        """For a program too big for a floppy: the same program with its ROM
        data in a file of its own (`dat_name`, 8.3), packed in 16 KB blocks.
        The data's place becomes part of the BSS (the same addresses) and
        the program reads the file in when it starts (load_rom). Returns
        (program file bytes, .DAT file bytes)."""
        from .lz import pack
        code_len = (self.info["code"] + 3) & ~3
        rom = self.text[code_len:]
        text = bytearray(self.text[:code_len])

        def put(name, data):
            a = self.syms[name]
            text[a:a + len(data)] = data
        put("rom_flag", b"\x00\x01")
        put("rom_len", struct.pack(">I", len(rom)))
        put("rom_path1", dat_name.encode("ascii") + b"\0")
        put("rom_path2", b"\\AUTO\\" + dat_name.encode("ascii") + b"\0")
        dat = bytearray()
        for i in range(0, len(rom), 0x4000):
            blk = pack(rom[i:i + 0x4000])
            dat += struct.pack(">I", len(blk)) + blk
        hdr = struct.pack(">HIIIIIIH", 0x601A, len(text), 0, len(rom) + self.bss_len, 0, 0, 0, 0)
        return hdr + bytes(text) + reloc_table(self.relocs), bytes(dat)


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
    """Could the game touch $6000-$7FFF? Not when the cartridge has no
    battery and no instruction (run or found) or trace points at it."""
    if an.cart.battery:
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
                  bank_plan=None, bank_slots=None, chr_plan=None, big_limit=None,
                  copies=None):
    """Returns a Program. `translated` = (analysis, translator, source) to
    reuse a translation. `mem_limit` (KB): if the program (with its BSS)
    would need more on a real ST, the banks the traces saw least are kept
    packed and unpacked when mapped (`bank_plan` sets that by hand:
    {"cold": [banks], "slots": n}). `big_limit` (KB): if the program cannot
    be made to fit `mem_limit` (a 512 KB ST), it is built for a 1 MB ST
    with this limit instead, and the log says so. prog.info["machine"]
    says which ST the program needs.

    `copies`: images of the background kept, one for each phase of the
    scroll inside a 16-pixel word (32 KB each); with `hstep` 2, 4 or 8 that
    is 8, 4 or 2 by default (None), so a scroll step moves whole words
    only. If they do not fit `mem_limit` the step goes up (4, 8) and then
    to a single image, and the log says so. 1: a single image."""
    from tools.progress import Log
    log = log or Log(quiet=True)
    an, tr, game_src = translated or translate(rom, trace, log)
    region = region or (trace or {}).get("region") or "pal"
    nes = NES(rom)
    cart = nes.cart
    if cart.mapper not in SUPPORTED_MAPPERS:
        raise BuildError(f"mapper {cart.mapper} is not supported by the ST runtime")
    if cart.four_screen:
        raise BuildError("four-screen nametables are not supported")
    entries = entries_of(tr, game_src)
    for need in ("reset", "nmi"):
        if need not in entries:
            vec = 0xFFFA if need == "nmi" else 0xFFFC
            off = an.nes.mapper.prg_offset(vec)
            addr = cart.prg[off] | (cart.prg[off + 1] << 8)
            seen = an.trace.get("interrupts", {}).get(need, [])
            raise BuildError(
                f"the {need} handler was not found: the vector at ${vec:04X} (bank "
                f"b{off // an.U}) points to ${addr:04X}, which "
                f"{'is' if 0x8000 <= addr and an.win_of(addr) in an.switched else 'is not'} "
                f"in a switched bank window; the traces saw the {need} start at "
                f"{', '.join(seen) or 'no address'}; decoded there: "
                f"{', '.join(r for r in sorted({l[0] for l in an.instrs if l[1] == addr})) or 'nothing'}")
    kw = dict(top=top, test=test, autoplay=autoplay, split_delay=split_delay,
              max_skip=max_skip, hstep=hstep, region=region, wram=uses_wram(an),
              layout={"U": an.U, "fixed_start": an.fixed_start, "fixed_off": an.fixed_off,
                      "switched": list(an.switched)})
    if bank_plan is not None and "packed" not in bank_plan:
        bank_plan = dict(bank_plan, packed=packed_banks(cart, bank_plan["cold"], an.U))
    if chr_plan is not None and "packed" not in chr_plan:
        from .lz import pack
        cu = chr_unit(cart.mapper)
        chr_plan = dict(chr_plan, packed={b: pack(bytes(cart.chr[b * cu:(b + 1) * cu]))
                                          for b in chr_plan["cold"]})
    asked_step = hstep
    kw["copies"] = copies if copies is not None else (16 // hstep if hstep in (2, 4, 8) else 1)
    prog = _assemble(cart, nes, tr, entries, game_src, kw, bank_plan, log, chr_plan)
    need = prog.info["memory"]
    while copies is None and kw["copies"] > 1 and mem_limit and not test \
            and need > mem_limit * 1024:
        # no room for all the images: bigger steps need fewer (step 8: 2),
        # and last of all one image
        if kw["hstep"] < 8:
            kw["hstep"] *= 2
            kw["copies"] = 16 // kw["hstep"]
        else:
            kw["copies"] = 1
        prog = _assemble(cart, nes, tr, entries, game_src, kw, bank_plan, log, chr_plan)
        log.info(f"Memory: {need // 1024} KB; {prog.info['memory'] // 1024} KB with "
                 f"{kw['copies']} image(s) of the background at --hscroll-step {kw['hstep']}"
                 + (f" (you asked for {asked_step})" if kw["hstep"] != asked_step else ""))
        need = prog.info["memory"]
        hstep = kw["hstep"]
    if mem_limit and not test and need > mem_limit * 1024:
        # short of memory: first a smaller sprite cache (12 KB less)
        from .runtime_st import SC_N_SMALL
        kw["sc_n"] = SC_N_SMALL
        prog = _assemble(cart, nes, tr, entries, game_src, kw, bank_plan, log, chr_plan)
        log.info(f"Memory: {need // 1024} KB; {prog.info['memory'] // 1024} KB with the "
                 f"smaller sprite cache ({SC_N_SMALL} entries)")
        need = prog.info["memory"]
    plan = bank_plan
    if bank_plan is None and mem_limit and not test and need > mem_limit * 1024:
        # (packing CHR afterwards saves some more: leave the PRG banks that)
        chr_more = 0
        if chr_plan is None and cart.mapper in (4, 9, 165) and not cart.chr_ram:
            full = choose_chr_plan(an, cart, need, 0, log)
            chr_more = full["saved"] if full else 0
        plan = choose_bank_plan(an, cart, need, mem_limit * 1024 + chr_more, bank_slots, log)
        if plan:
            prog = _assemble(cart, nes, tr, entries, game_src, kw, plan, log, chr_plan)
            log.info(f"Memory: {need // 1024} KB with every bank as it is; "
                     f"{prog.info['memory'] // 1024} KB with banks "
                     f"{', '.join(str(b) for b in plan['cold'])} packed "
                     f"({plan['slots']} unpacked at a time)")
        else:
            plan = None
    if chr_plan is None and mem_limit and not test and prog.info["memory"] > mem_limit * 1024 \
            and cart.mapper in (4, 9, 165) and not cart.chr_ram:
        before = prog.info["memory"]
        cplan = choose_chr_plan(an, cart, before, mem_limit * 1024, log)
        if cplan:
            prog = _assemble(cart, nes, tr, entries, game_src, kw, plan, log, cplan)
            log.info(f"Memory: {before // 1024} KB; {prog.info['memory'] // 1024} KB with "
                     f"{len(cplan['cold'])} of the {chr_unit(cart.mapper) // 1024} KB CHR banks packed "
                     f"({cplan['slots']} unpacked at a time)")
            prog.info["chr_packed"] = cplan["cold"]
    prog.info["machine"] = "512 KB"
    if mem_limit and not test and prog.info["memory"] > mem_limit * 1024:
        if big_limit and big_limit > mem_limit:
            small = prog.info["memory"]
            log.info("Note: " + f"the game does not fit a 512 KB ST (it needs {small // 1024} KB "
                     f"even with ROM banks packed; about {mem_limit} KB is free there). "
                     f"Building it for a 1 MB ST instead (about {big_limit} KB free)")
            # more room: first without packing, which costs time when banks are mapped
            return _for_big(rom, trace, log, top, test, (an, tr, game_src), autoplay,
                            split_delay, max_skip, hstep, region, big_limit, bank_slots)
        log.info("Warning: " + f"the program still needs {prog.info['memory'] // 1024} KB, "
                 f"more than --mem-limit {mem_limit} KB")
    return prog


def _for_big(rom, trace, log, top, test, translated, autoplay, split_delay, max_skip, hstep,
             region, big_limit, bank_slots):
    prog = build_program(rom, trace, log, top=top, test=test, translated=translated,
                         autoplay=autoplay, split_delay=split_delay, max_skip=max_skip,
                         hstep=hstep, region=region, mem_limit=big_limit, bank_slots=bank_slots)
    if prog.info["memory"] > big_limit * 1024:
        log.info("Warning: " + f"the program needs {prog.info['memory'] // 1024} KB, more than "
                 f"the {big_limit} KB a 1 MB ST has free: it will not load")
        prog.info["machine"] = "more than 1 MB"
    else:
        prog.info["machine"] = "1 MB"
        log.info(f"Needs a 1 MB ST (1040 STF/STFM or a 520 upgraded to 1 MB): "
                 f"{prog.info['memory'] // 1024} KB of about {big_limit} KB free")
    return prog


def chr_unit(mapper):
    """The CHR bank size the ST program keeps CHR ROM in."""
    return 0x400 if mapper == 4 else 0x1000


def choose_chr_plan(an, cart, need, limit, log):
    """CHR ROM the mapper switches (MMC2: 4 KB, MMC3: 1 KB banks): keep the
    banks the traces saw least packed, unpacked into a slot when the
    registers pick them (MMC2: 4 slots, enough for its 4 registers; MMC3:
    16, for the banks above and below its split). Banks on show in more
    than a quarter of the frames stay as they are."""
    from .lz import pack
    cu = chr_unit(cart.mapper)
    nslots = 16 if cart.mapper == 4 else 4
    nchr = len(cart.chr) // cu
    k1 = cu // 0x400
    pages = {int(k): v for k, v in (an.trace.get("chr_frames") or {}).items()}
    use = {b: max(pages.get(b * k1 + k, 0) for k in range(k1)) for b in range(nchr)}
    frames = an.trace.get("frames") or 1
    ram = nchr - 1 if cart.mapper == 165 else None     # (its CHR RAM, after the ROM)
    cands = sorted((b for b in range(nchr) if use[b] * 4 <= frames and b != ram),
                   key=lambda b: (use[b], b))
    size = need + nslots * cu
    cold, packed = [], {}
    for b in cands:
        if size <= limit:
            break
        data = pack(bytes(cart.chr[b * cu:(b + 1) * cu]))
        if len(data) > cu * 7 // 8:
            continue                    # hardly packs: not worth it
        packed[b] = data
        size -= cu - ((len(data) + 1) & ~1)
        cold.append(b)
    if size >= need:
        return None
    return {"cold": sorted(cold), "slots": nslots, "packed": packed, "saved": need - size}


def packed_banks(cart, banks, U=0x4000):
    from .lz import pack
    out = {}
    for b in banks:
        out[b] = pack(cart.prg[b * U:(b + 1) * U])
    return out


def unpacks(seq, cold, nslots):
    """How many times the banks in `cold` would be unpacked over the traced
    frames (`seq`: [frames, "b,b,.."] from the tracer), with `nslots`
    slots, the one used longest ago going first."""
    slots = []                      # most recent last
    n = 0
    for count, key in seq:
        banks = [int(x) for x in key.split(",") if x] if key else []
        for rep in range(min(count, 2)):    # (a repeat changes nothing after the first)
            for b in banks:
                if b not in cold:
                    continue
                if b in slots:
                    slots.remove(b)
                else:
                    n += 1
                    if len(slots) >= nslots:
                        slots.pop(0)
                slots.append(b)
    return n


def choose_bank_plan(an, cart, need, limit, slots, log):
    """Which banks to keep packed so the program fits in `limit` bytes. With
    the tracer's frame-by-frame bank use (bank_seq) the banks are chosen one
    at a time, each time the one that adds the fewest unpacks over the traced
    frames; without it, the ones the traces saw mapped in the fewest frames
    first. More unpack slots cost memory but keep more packed banks unpacked
    at once; the choice with the fewest unpacks wins."""
    U = an.U
    nbanks = len(cart.prg) // U
    if cart.mapper not in (1, 2, 4, 9, 71, 165) or nbanks <= 2:
        log.info("Warning: " + f"the program needs {need // 1024} KB; packing banks is only done for "
                 f"MMC1, UxROM, Camerica, MMC2 and MMC3 games")
        return None
    use = {int(k[1:]): v for k, v in (an.trace.get("bank_frames") or {}).items()}
    seq = an.trace.get("bank_seq")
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

    def saved(b):
        if b not in packed:
            packed.update(packed_banks(cart, [b], U))
        return U - ((len(packed[b]) + 1) & ~1)

    best = None
    least = 2 if len(an.switched) > 1 else 1     # (two windows can show two packed banks)
    for nslots in ([max(slots, least)] if slots else range(least, 4)):
        size = need + nslots * U
        cold = []
        left = list(cands)
        while left and size > limit:
            if seq:     # the bank that adds the fewest unpacks
                b = min(left, key=lambda b: (unpacks(seq, set(cold) | {b}, nslots),
                                             -saved(b), b))
            else:
                b = left[0]
            left.remove(b)
            size -= saved(b)
            cold.append(b)
        cost_unp = unpacks(seq, set(cold), nslots) if seq else sum(use.get(b, 0) for b in cold)
        cost = (size > limit, cost_unp, nslots)
        if best is None or cost < best[0]:
            best = (cost, {"cold": cold, "slots": nslots, "packed": {b: packed[b] for b in cold}})
    if seq:
        log.info(f"Packed banks would be unpacked {best[0][1]} times over the "
                 f"{sum(c for c, _ in seq)} traced frames")
    return best[1]


def _assemble(cart, nes, tr, entries, game_src, kw, plan, log, chr_plan=None):
    U = kw["layout"]["U"]
    nbanks = len(cart.prg) // U
    st = StSource(cart.mapper, nes.mapper, cart.chr_ram, nbanks, tr.fixed, entries,
                  bank_plan=plan, **kw)
    cu = chr_unit(cart.mapper)
    st.chr_banks = len(cart.chr) // 0x1000
    st.chr_units = len(cart.chr) // cu
    st.chr_plan = chr_plan
    src = st.source() + "\n" + game_src
    chr_blobs = []
    if st.chr_banked:                   # 4 KB (MMC2) or 1 KB (MMC3) banks, some maybe packed
        for b in range(st.chr_units):
            if chr_plan and b in chr_plan["cold"]:
                data = chr_plan["packed"][b]
                chr_blobs.append(data + bytes(len(data) & 1))
            else:
                chr_blobs.append(bytes(cart.chr[b * cu:(b + 1) * cu]))
        chr_rom = b"".join(chr_blobs)
    else:
        # (CNROM, GxROM: every 8 KB bank, copied into chr when the game picks one)
        chr_rom = b"" if cart.chr_ram else bytes(cart.chr if cart.mapper in (1, 3, 66)
                                                  else cart.chr[:0x2000])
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
        syms = {"chr_rom": base + code_len + len(prg), "romdata": base + code_len}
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
                                   chr_slots=(chr_plan["slots"] if chr_plan else 0)
                                   * chr_unit(cart.mapper) // 0x1000, sc_n=st.sc_n, copies=st.copies)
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
    prog = Program(text, bss_len, relocs, sym_a, info)
    off = {k: v - code_len for k, v in syms_a.items()
           if k == "chr_rom" or k == "prg" or k.startswith("bank") and k[4:].isdigit()
           or k.startswith("chrbank")}
    prog.parts = (src, prg + chr_rom, sorted(off.items(), key=lambda kv: (kv[1], kv[0])),
                  bss_layout(screens, nslots, U, chr_buf=not st.chr_banked, wram=kw["wram"],
                             chr_slots=(chr_plan["slots"] if chr_plan else 0)
                             * chr_unit(cart.mapper) // 0x1000, sc_n=st.sc_n, copies=st.copies))
    return prog
