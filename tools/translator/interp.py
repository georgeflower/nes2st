"""Fallback 6502 interpreter, in 68000 assembly.

When translated code reaches a 6502 address that has no translation (a
dispatch miss, or a jump into code the traces never found), it jumps to
`interp` with the address in d7.w. The interpreter runs 6502 instructions
with the same register layout as translated code, and goes back to
translated code at the first JMP or JSR whose target has a translation.

Calls and returns follow the translated code's rules: JSR keeps S in step
and writes the return address to the NES stack (the 6502 bytes), and the
68000 stack carries the real return. RTS returns with rts. A JSR to a
routine that pulls its own return address (Zelda's jump-table routine)
jumps to it, as the translated code does.

Each time the interpreter is entered it calls hook_interp (d7.w = the
6502 address), so the program around it can log what to translate next.
The number of instructions it ran is counted in VAR_ICOUNT.
"""

from tools.tracer.cpu6502 import (TABLE, MODE_LEN, IMP, ACC, IMM, ZP, ZPX, ZPY,
                                  ABS, ABSX, ABSY, IND, INDX, INDY, REL)

from .runtime import VAR_PC, VAR_TMP, VAR_TMP2, VAR_ICOUNT, VAR_IFLAGS

EA = {ZP: "iea_zp", ZPX: "iea_zpx", ZPY: "iea_zpy", ABS: "iea_abs", ABSX: "iea_absx",
      ABSY: "iea_absy", INDX: "iea_indx", INDY: "iea_indy"}
REG = {"A": "d0", "X": "d1", "Y": "d2"}
BRANCH = {"BEQ": ("tst.b d4", "beq"), "BNE": ("tst.b d4", "bne"),
          "BMI": ("tst.w d4", "bmi"), "BPL": ("tst.w d4", "bpl"),
          "BCS": ("tst.b d5", "bne"), "BCC": ("tst.b d5", "beq"),
          "BVS": ("tst.b d3", "bne"), "BVC": ("tst.b d3", "beq")}

NZ = lambda r: [f"move.b {r},d4", "ext.w d4"]


def _handler(op):
    """68000 lines for one opcode, or None for opcodes it cannot run."""
    ent = TABLE[op]
    if ent is None:
        return None
    mn, mode = ent[0], ent[1]
    n = MODE_LEN[mode]
    nxt = [f"addq.w #{n},{VAR_PC}(a6)", "bra.w interp_loop"]

    def value():
        """value of the operand into d7.b"""
        if mode == IMM:
            return ["jsr ifetch8"]
        return [f"jsr {EA[mode]}", "jsr mem_read"]

    if mn in ("LDA", "LDX", "LDY"):
        r = REG[mn[2]]
        return value() + [f"move.b d7,{r}"] + NZ(r) + nxt
    if mn in ("STA", "STX", "STY"):
        return [f"jsr {EA[mode]}", "movea.w d7,a0", f"move.b {REG[mn[2]]},d7",
                "jsr mem_write"] + nxt
    if mn in ("AND", "ORA", "EOR"):
        o = {"AND": "and", "ORA": "or", "EOR": "eor"}[mn]
        return value() + [f"{o}.b d7,d0"] + NZ("d0") + nxt
    if mn == "ADC":
        return value() + ["add.b d5,d5", "addx.b d7,d0", "scs d5", "svs d3"] + NZ("d0") + nxt
    if mn == "SBC":
        return value() + ["subq.b #1,d5", "subx.b d7,d0", "scc d5", "svs d3"] + NZ("d0") + nxt
    if mn in ("CMP", "CPX", "CPY"):
        r = REG[{"CMP": "A", "CPX": "X", "CPY": "Y"}[mn]]
        return value() + [f"move.b {r},d4", "sub.b d7,d4", "scc d5", "ext.w d4"] + nxt
    if mn == "BIT":
        return value() + ["move.b d7,d3", "andi.b #$40,d3", "move.b d7,d4", "ext.w d4",
                          "and.b d0,d4"] + nxt
    if mn in ("ASL", "LSR", "ROL", "ROR", "INC", "DEC"):
        o = {"ASL": "lsl", "LSR": "lsr", "ROL": "roxl", "ROR": "roxr",
             "INC": "addq", "DEC": "subq"}[mn]
        pre = ["add.b d5,d5"] if mn in ("ROL", "ROR") else []
        post = ["scs d5"] if mn in ("ASL", "LSR", "ROL", "ROR") else []
        if mode == ACC:
            return pre + [f"{o}.b #1,d0"] + post + NZ("d0") + nxt
        return ([f"jsr {EA[mode]}", "movea.w d7,a1", "jsr mem_read"] + pre +
                [f"{o}.b #1,d7"] + post + NZ("d7") +
                ["movea.l a1,a0", "jsr mem_write"] + nxt)
    if mn in ("TAX", "TAY", "TXA", "TYA"):
        d = REG[mn[2]]
        return [f"move.b {REG[mn[1]]},{d}"] + NZ(d) + nxt
    if mn == "TSX":
        return ["move.b d6,d1"] + NZ("d1") + nxt
    if mn == "TXS":
        return ["move.b d1,d6", "jsr hook_txs"] + nxt
    if mn in ("INX", "INY", "DEX", "DEY"):
        r = REG[mn[2]]
        return [f"{'addq' if mn[0] == 'I' else 'subq'}.b #1,{r}"] + NZ(r) + nxt
    if mn == "PHA":
        return ["move.b d0,0(a2,d6.w)", "subq.b #1,d6"] + nxt
    if mn == "PLA":
        return ["addq.b #1,d6", "move.b 0(a2,d6.w),d0"] + NZ("d0") + nxt
    if mn == "PHP":
        return ["jsr php_get", "move.b d7,0(a2,d6.w)", "subq.b #1,d6"] + nxt
    if mn == "PLP":
        return ["addq.b #1,d6", "move.b 0(a2,d6.w),d7", "jsr plp_set"] + nxt
    if mn in ("CLC", "SEC"):
        return ["sf d5" if mn == "CLC" else "st d5"] + nxt
    if mn == "CLV":
        return ["sf d3"] + nxt
    if mn in ("SEI", "CLI", "SED", "CLD"):
        bit = 4 if mn[2] == "I" else 8
        if mn[0] == "S":
            return [f"ori.b #{bit},{VAR_IFLAGS}(a6)"] + nxt
        return [f"andi.b #{0xFF ^ bit},{VAR_IFLAGS}(a6)"] + nxt
    if mn == "NOP":
        return nxt
    if mn in BRANCH:
        test, cond = BRANCH[mn]
        # after a branch, go back to translated code if the next instruction
        # has a dispatch entry (busy-wait loops do)
        return [test, f"{cond}.w interp_branch", f"move.w {VAR_PC}(a6),d7",
                "addq.w #2,d7", "bra.w interp_goto"]
    if mn == "JMP":
        if mode == ABS:
            return ["jsr ifetch16", "bra.w interp_goto"]
        return ["jsr ifetch16", "bra.w interp_jmp_ind"]
    if mn == "JSR":
        return ["bra.w interp_jsr"]
    if mn == "RTS" and TASK[0]:
        # every return through the NES stack (a game that switches stacks)
        return ["addq.b #2,d6", "move.b 0(a2,d6.w),d7", "lsl.w #8,d7",
                "subq.b #1,d6", "move.b 0(a2,d6.w),d7", "addq.b #1,d6",
                "addq.w #1,d7", "bra.w interp_goto"]
    if mn == "RTS":
        # RTS used as a jump (known from the traces): pull the address and go
        return [f"move.w {VAR_PC}(a6),d7", "lea rts_jump_table,a1", "jsr find",
                "bne.s .jump", "addq.b #2,d6", "rts",
                ".jump:", "addq.b #2,d6", "move.b 0(a2,d6.w),d7", "lsl.w #8,d7",
                "subq.b #1,d6", "move.b 0(a2,d6.w),d7", "addq.b #1,d6",
                "addq.w #1,d7", "bra.w interp_goto"]
    if mn == "RTI":
        return ["rts"]
    if mn == "BRK":
        return ["jsr hook_brk", "bra.w interp_loop"]
    return None


TASK = [False]


def interp_source(task=False):
    """task: the game switches between stacks (tasks), so JSR and RTS go
    through the NES stack only, as on the 6502."""
    TASK[0] = task
    lines = ["""
; ---------------------------------------------------------------------------
; fallback 6502 interpreter
; ---------------------------------------------------------------------------
interp:
    move.w  d7,{PC}(a6)
    jsr     hook_interp
interp_loop:
    addq.l  #1,{IC}(a6)
    move.w  {PC}(a6),d7
    jsr     mem_read
    andi.w  #$FF,d7
    add.w   d7,d7
    add.w   d7,d7
    lea     interp_table,a0
    movea.l 0(a0,d7.w),a0
    jmp     (a0)

; branch taken: pc += 2 + offset
interp_branch:
    jsr     ifetch8
    ext.w   d7
    addq.w  #2,d7
    add.w   {PC}(a6),d7
    bra.w   interp_goto

; jump to d7.w: translated code if there is any, else keep interpreting
interp_goto:
    move.w  d7,{PC}(a6)
    lea     disp_table,a1
    jsr     find
    beq.w   interp_loop
    movea.l d7,a0
    jmp     (a0)

; JMP (d7.w), with the 6502's page wrap
interp_jmp_ind:
    movea.w d7,a1
    jsr     mem_read
    move.b  d7,{T}+1(a6)
    move.w  a1,d7
    addq.b  #1,d7
    jsr     mem_read
    move.b  d7,{T}(a6)
    move.w  {T}(a6),d7
    bra.w   interp_goto

interp_jsr:
    move.w  {PC}(a6),d7
    addq.w  #2,d7
    move.w  d7,{T}(a6)
    move.b  {T}(a6),0(a2,d6.w)
    subq.b  #1,d6
    move.b  {T}+1(a6),0(a2,d6.w)
    subq.b  #1,d6
    jsr     ifetch16
    move.w  d7,{T2}(a6)
@@TASK_JSR@@
    lea     drop_table,a1
    jsr     find
    beq.s   .call
    cmpi.l  #1,d7
    beq.s   .dropi
    movea.l d7,a0
    jmp     (a0)
.dropi:
    ; untranslated, and it pulls its return address: interpret it as a jump
    move.w  {T2}(a6),{PC}(a6)
    bra.w   interp_loop
.call:
    move.w  {PC}(a6),-(sp)
    move.w  {T2}(a6),d7
    lea     disp_table,a1
    jsr     find
    beq.s   .interp
    movea.l d7,a0
    jsr     (a0)
    bra.s   .back
.interp:
    move.w  {T2}(a6),{PC}(a6)
    bsr.w   interp_loop
.back:
    move.w  (sp)+,d7
    addq.w  #3,d7
    move.w  d7,{PC}(a6)
    bra.w   interp_loop

; operand fetches: d7.w = byte / word after the opcode
ifetch8:
    move.w  {PC}(a6),d7
    addq.w  #1,d7
    jsr     mem_read
    andi.w  #$FF,d7
    rts
ifetch16:
    move.w  {PC}(a6),d7
    addq.w  #2,d7
    jsr     mem_read
    andi.w  #$FF,d7
    lsl.w   #8,d7
    move.w  d7,{T}(a6)
    move.w  {PC}(a6),d7
    addq.w  #1,d7
    jsr     mem_read
    andi.w  #$FF,d7
    or.w    {T}(a6),d7
    rts

; effective addresses: d7.w = address
iea_zp:
    bra.s   ifetch8
iea_zpx:
    bsr.s   ifetch8
    add.b   d1,d7
    rts
iea_zpy:
    bsr.s   ifetch8
    add.b   d2,d7
    rts
iea_abs:
    bra.s   ifetch16
iea_absx:
    bsr.s   ifetch16
    add.w   d1,d7
    rts
iea_absy:
    bsr.s   ifetch16
    add.w   d2,d7
    rts
iea_indx:
    bsr.s   ifetch8
    add.b   d1,d7
    jmp     zp_ptr
iea_indy:
    bsr.s   ifetch8
    jsr     zp_ptr
    add.w   d2,d7
    rts

interp_bad:
    move.w  {PC}(a6),d7
    jmp     hook_untranslated
""".format(PC=VAR_PC, IC=VAR_ICOUNT, T=VAR_TMP, T2=VAR_TMP2)]
    table = []
    for op in range(256):
        h = _handler(op)
        if h is None:
            table.append("interp_bad")
            continue
        name = f"i_{op:02X}"
        table.append(name)
        lines.append(f"{name}:")
        lines.extend(x if x.endswith(":") else "    " + x for x in h)
    lines[0] = lines[0].replace("@@TASK_JSR@@", (
        "    bra.w   interp_goto         ; tasks: the return address is on the NES stack only"
        if task else ""))
    lines.append("    even")
    lines.append("interp_table:")
    for i in range(0, 256, 8):
        lines.append("    dc.l " + ",".join(table[i:i + 8]))
    return "\n".join(lines) + "\n"
