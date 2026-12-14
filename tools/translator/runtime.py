"""68000 runtime that translated code calls into.

Registers while translated code runs:

    d0 = A     d1 = X     d2 = Y      (bytes; upper 24 bits always 0)
    d3 = V     ($00 or $FF)
    d4 = N/Z   (low byte zero <=> Z; bit 15 = N when N is needed)
    d5 = C     ($00 or nonzero)
    d6 = S     (6502 stack pointer, byte; upper bits 0)
    d7 = scratch, and value in/out of the helpers
    a0, a1 = scratch
    a2 = NES stack page ($0100 in NES RAM)
    a3 = PRG bank mapped at $8000
    a4 = cartridge RAM ($6000)
    a5 = NES RAM ($0000)
    a6 = runtime variables (VAR_*)

The hooks (io_read, io_write, the waits, ...) are addresses supplied by
whatever runs the code: the PC test bench, or later the ST runtime.
Every hook keeps all registers except d7 (and a0 where noted).
"""

VAR_BANK = 0     # byte: PRG bank number mapped at $8000
VAR_IFLAGS = 1   # byte: 6502 I and D flags ($04, $08) for PHP/PLP
VAR_PC = 2       # word: 6502 PC while the fallback interpreter runs
VAR_TMP = 4      # word: scratch for the runtime
VAR_TMP2 = 6     # word: scratch for the runtime
VAR_ICOUNT = 8   # long: instructions the interpreter has run
VAR_KEY = 12     # long: dispatch cache key
VAR_BANK2 = 16   # byte: PRG bank at $A000 when that window is switched too (MMC3)
VARS_SIZE = 20

HOOKS = [
    "io_read",        # a0.w = address -> d7.b
    "io_write",       # a0.w = address, d7.b = value
    "io_write_rmw2",  # second write of a read-modify-write (MMC1 ignores it)
    "hook_idle",      # main thread has nothing to do until the next NMI
    "hook_vblank",    # a vblank busy-wait: d7.b = $2002 value that ends it
    "hook_s0_set",    # wait for sprite 0 hit: d7.b = $2002 value with bit 6 set
    "hook_s0_clear",  # wait for sprite 0 to clear: d7.b = value with bit 6 clear
    "hook_interp",    # the interpreter starts at d7.w (code with no translation)
    "hook_untranslated",  # an opcode the interpreter cannot run: d7.w = address
    "hook_brk",       # BRK
    "io_mmc1_5",      # a0.w = address, d7.b = value: the five MMC1 serial writes of
                      # value, value>>1, ... value>>4 (STA/LSR A x4/STA)
    "hook_wait",      # a loop that only reads RAM went round: let a frame pass,
                      # unless this is the NMI handler (then nothing)
    "hook_txs",       # after TXS (d6 = new S): in the NMI handler, an S at or
                      # above the one it came in at means it will not return
    "hook_nmi_now",   # after a $2000 write the traces saw the NMI come in at
                      # once after (turned on in vblank): run it now if it is on
    # io_write / io_read for one known register (a0.w = address as well):
    # no decoding of the address
    "io_w2000", "io_w2001", "io_w2002", "io_w2003",
    "io_w2004", "io_w2005", "io_w2006", "io_w2007",
    "io_r2002", "io_r2007", "io_r4016",
    "ppu_fill",       # d7.b = value, d5.w = count (1-256): that many $2007 writes
]

KEY_RAM = 0x40
KEY_WRAM = 0x41


def _fixed_key(an):
    """d7.w = an address in the fixed windows -> d6 = its bank (the
    dispatch key)."""
    if an.fixed_start >= 0x10000:
        return "    moveq   #0,d6               ; (no fixed bank)"
    if an.U == 0x4000:
        return f"    moveq   #{an.fixed[an.fixed_start]},d6"
    first = an.fixed[an.fixed_start]
    return f"""    move.w  d7,d6
    subi.w  #${an.fixed_start:04X},d6
    rol.w   #3,d6
    andi.w  #7,d6
    addi.w  #{first},d6"""


def _bank_key(an):
    """d7.w = an address in a switched window -> d6 = the bank there."""
    if len(an.switched) > 1:
        return f"""    moveq   #0,d6
    cmpi.w  #${0x8000 + an.U:04X},d7
    bcc.s   .w2
    move.b  {VAR_BANK}(a6),d6
    bra.s   .key
.w2:
    move.b  {VAR_BANK2}(a6),d6"""
    return f"""    moveq   #0,d6
    move.b  {VAR_BANK}(a6),d6"""


def _read_switched(an):
    """mem_read for $8000 up to the fixed windows."""
    U = an.U
    a3_end = 0x8000 + U
    out = f"""    cmpi.w  #${a3_end:04X},d7
    bcc.s   .sw2
    andi.w  #${U - 1:04X},d7
    move.b  0(a3,d7.w),d7
    rts
.sw2:"""
    if a3_end < an.fixed_start:
        out += f"""
    andi.w  #${U - 1:04X},d7
    movea.l bank2_ptr,a0
    move.b  0(a0,d7.w),d7
    rts"""
    return out


def _read_fixed(an):
    """mem_read for the fixed windows (none: both switched)."""
    fs = an.fixed_start
    if fs >= 0x10000:
        return ""
    return f"""    cmpi.w  #${fs:04X},d7
    bcs.s   .sw
    subi.w  #${fs:04X},d7
    lea     prg+{an.fixed_off},a0
    move.b  0(a0,d7.w),d7
    rts"""


def runtime_source(an):
    """Assembly for the runtime routines, for the analyzer's bank layout:
    the PRG window(s) the game switches, and the fixed banks from
    an.fixed_start up (at prg + an.fixed_off)."""
    from .interp import interp_source
    fs = an.fixed_start
    return f"""
; ---------------------------------------------------------------------------
; nes2st runtime
; ---------------------------------------------------------------------------

; find: look up 6502 address d7.w in a table of (key, code) pairs sorted by
; key, a1 = the table (its entry count is the long word before it). The key
; uses the bank mapped at $8000 for $8000-$BFFF. Returns d7.l = code
; address or 0, with the flags set from it.
find:
    movem.l d4-d6/a0-a1,-(sp)
    andi.l  #$FFFF,d7
    cmpi.w  #$8000,d7
    bcs.s   .low
{"" if fs >= 0x10000 else f"    cmpi.w  #${fs:04X},d7{chr(10)}    bcc.s   .fixed"}
{_bank_key(an)}
    bra.s   .key
.fixed:
{_fixed_key(an)}
    bra.s   .key
.low:
    moveq   #{KEY_RAM},d6
    cmpi.w  #$6000,d7
    bcs.s   .key
    moveq   #{KEY_WRAM},d6
.key:
    swap    d6
    clr.w   d6
    or.l    d6,d7
    moveq   #0,d5
    move.l  -4(a1),d6
    subq.l  #1,d6
.search:
    cmp.l   d5,d6
    blt.s   .miss
    move.l  d5,d4
    add.l   d6,d4
    lsr.l   #1,d4
    movea.l d4,a0
    adda.l  a0,a0
    adda.l  a0,a0
    adda.l  a0,a0
    adda.l  a1,a0
    cmp.l   (a0),d7
    beq.s   .found
    blt.s   .lower
    move.l  d4,d5
    addq.l  #1,d5
    bra.s   .search
.lower:
    move.l  d4,d6
    subq.l  #1,d6
    bra.s   .search
.found:
    move.l  4(a0),d7
    bra.s   .done
.miss:
    moveq   #0,d7
.done:
    movem.l (sp)+,d4-d6/a0-a1
    tst.l   d7
    rts

; dispatch: jump to the translated code for 6502 address d7.w (called with
; jsr or jmp). With no translation, the interpreter runs it.
; The last look-ups are kept in a 256-entry cache (key: bank and address).
dispatch:
    move.w  d7,{VAR_TMP}(a6)
    swap    d7
    clr.w   d7
{"    move.b  %d(a6),d7%s    lsl.w   #8,d7%s" % (VAR_BANK2, chr(10), chr(10)) if len(an.switched) > 1 else ""}    move.b  {VAR_BANK}(a6),d7
    swap    d7                  ; key: bank(s), address
    move.l  d7,{VAR_KEY}(a6)
    lsr.w   #5,d7
    add.w   {VAR_TMP}(a6),d7
    add.b   {VAR_BANK}(a6),d7
    andi.w  #$FF,d7
    lsl.w   #3,d7
    lea     dcache,a1
    adda.w  d7,a1
    move.l  {VAR_KEY}(a6),d7
    cmp.l   (a1),d7
    bne.s   .slow
    movea.l 4(a1),a0
    jmp     (a0)
.slow:
    move.l  a1,-(sp)            ; the cache entry to fill
    move.w  {VAR_TMP}(a6),d7
    lea     disp_table,a1
    bsr.w   find
    movea.l (sp)+,a1
    beq.s   .miss
    move.l  d7,4(a1)
    move.l  {VAR_KEY}(a6),(a1)
    movea.l d7,a0
    jmp     (a0)
.miss:
    move.w  {VAR_TMP}(a6),d7
    jmp     interp

dcache:
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0
    dc.l    $FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0,$FFFFFFFF,0

; mem_read: d7.w = 6502 address -> d7.b (a0 used)
mem_read:
    cmpi.w  #$2000,d7
    bcs.s   .ram
    cmpi.w  #$6000,d7
    bcs.s   .io
    cmpi.w  #$8000,d7
    bcs.s   .wram
{_read_fixed(an)}
.sw:
{_read_switched(an)}
.wram:
    subi.w  #$6000,d7
    move.b  0(a4,d7.w),d7
    rts
.ram:
    andi.w  #$7FF,d7
    move.b  0(a5,d7.w),d7
    rts
.io:
    movea.w d7,a0
    jmp     io_read

; mem_write: a0.w = 6502 address, d7.b = value
mem_write:
    move.l  d6,-(sp)
    move.w  a0,d6
    cmpi.w  #$2000,d6
    bcs.s   .ram
    cmpi.w  #$6000,d6
    bcs.s   .io
    cmpi.w  #$8000,d6
    bcs.s   .wram
.io:
    move.l  (sp)+,d6
    jmp     io_write
.wram:
    subi.w  #$6000,d6
    move.b  d7,0(a4,d6.w)
    move.l  (sp)+,d6
    rts
.ram:
    andi.w  #$7FF,d6
    move.b  d7,0(a5,d6.w)
    move.l  (sp)+,d6
    rts

; zp_ptr: d7 = zero-page address (upper bits 0) -> d7.w = word there,
; wrapping inside page zero
zp_ptr:
    move.l  d6,-(sp)
    moveq   #0,d6
    move.b  d7,d6
    addq.b  #1,d6
    move.b  0(a5,d6.w),d6
    lsl.w   #8,d6
    move.b  0(a5,d7.w),d6
    move.w  d6,d7
    move.l  (sp)+,d6
    rts

; php_get: d7.b = 6502 P as PHP pushes it (B and bit 5 set)
php_get:
    moveq   #$30,d7
    tst.b   d5
    beq.s   .c
    ori.b   #$01,d7
.c:
    tst.b   d4
    bne.s   .z
    ori.b   #$02,d7
.z:
    tst.w   d4
    bpl.s   .n
    ori.b   #$80,d7
.n:
    tst.b   d3
    beq.s   .v
    ori.b   #$40,d7
.v:
    or.b    {VAR_IFLAGS}(a6),d7
    rts

; plp_set: d7.b = 6502 P -> C, V, N/Z, I/D
plp_set:
    btst    #0,d7
    sne     d5
    btst    #6,d7
    sne     d3
    moveq   #1,d4
    btst    #1,d7
    beq.s   .z
    moveq   #0,d4
.z:
    btst    #7,d7
    beq.s   .n
    ori.w   #$8000,d4
.n:
    andi.b  #$0C,d7
    move.b  d7,{VAR_IFLAGS}(a6)
    rts
""" + interp_source(getattr(an, "task_switch", False))
