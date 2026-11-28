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
                  split_delay=2, max_skip=1, hstep=1, region=None):
    """Returns a Program. `translated` = (analysis, translator, source) to
    reuse a translation."""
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
    st = StSource(cart.mapper, nes.mapper, cart.chr_ram, len(cart.prg) // 0x4000, tr.fixed,
                  entries, top=top, test=test, autoplay=autoplay, split_delay=split_delay,
                  max_skip=max_skip, hstep=hstep, region=region)
    src = st.source() + "\n" + game_src
    prg = bytes(cart.prg)
    chr_rom = b"" if cart.chr_ram else bytes(cart.chr[:0x2000])

    def layout(base, code_len):
        code_len = (code_len + 3) & ~3
        syms = {"prg": base + code_len, "chr_rom": base + code_len + len(prg)}
        text_len = code_len + len(prg) + len(chr_rom)
        bss, bss_len = bss_symbols(base + text_len)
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
            if i + 4 > n or vb - va != DELTA:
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
    }
    return Program(text, bss_len, relocs, sym_a, info)
