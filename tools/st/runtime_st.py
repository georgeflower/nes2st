"""The Atari ST side of a translated game: start-up and shut-down, the
hooks the translated code calls (PPU, mapper, controller, the frame waits),
the renderer, the VBL and keyboard interrupts.

The NES picture is drawn by the 68000 once per NES frame, into the hidden
one of two screens, which the VBL interrupt then shows:

- 320x200 low resolution, the 256 NES pixels in the middle (32 pixels of
  border each side) and NES lines TOP..TOP+199.
- Background colours use ST colour p*4+c for NES palette p, colour c, so
  the bit planes come straight from the tile bytes: plane 0 = low byte,
  plane 1 = high byte, planes 2 and 3 = (low | high) masked by the
  palette's bits. Colour 0 is the NES backdrop.
- ST colours 4, 8 and 12 hold sprite palette 0 (Link). The other sprite
  palettes use the nearest of the 16 colours.
- Sprites are drawn over the background (behind-background priority is
  ignored for now), lowest number in front.

Scroll: the scroll at the start of the frame is used down to the sprite 0
split, the scroll written after the split from there on (Zelda's status
bar).

`test=True` makes a build for the Unicorn harness: no TOS calls or
interrupts, and the VBL work is done in the frame wait.
"""

from tools.tracer.screen import NES_PALETTE

SCREEN_BYTES = 32000
STACK_SIZE = 4096
SC_N = 128           # sprite cache: entries of 16 lines, colours and mask
SC_N_SMALL = 32      # (when memory is short)
SPRITE_LIST = 4 + 64 * 28             # count + an entry per sprite

KEYS = {  # NES button bit: ST scan codes
    0x01: [0x2D, 0x1D],          # A: X, Control
    0x02: [0x2C, 0x39, 0x38],    # B: Z, Space, Alternate
    0x04: [0x0F, 0x36],          # Select: Tab, right Shift
    0x08: [0x1C, 0x72],          # Start: Return, Enter
    0x10: [0x48],                # Up
    0x20: [0x50],                # Down
    0x40: [0x4B],                # Left
    0x80: [0x4D],                # Right
}
JOY = {0x10: 0, 0x20: 1, 0x40: 2, 0x80: 3, 0x01: 7}   # NES bit: IKBD joystick bit
KEY_ESC = 0x01


def bss_layout(screens=2, slots=0, slot_size=0x4000, chr_buf=True, wram=True, chr_slots=0,
               sc_n=SC_N, copies=1):
    """(name, size, alignment) of everything that needs no space on disk."""
    longs = ["tick", "last_tick", "pend_base", "old_vbl", "old_acia", "old_ssp", "old_sp",
             "old_phys", "old_log", "scr_back", "scr_front", "rg_dest", "frames", "main_sp",
             "nmi_ret", "bg_cur", "lkey_cur"]
    words = ["ppu_t", "ppu_v", "top_t", "split_y", "v2006", "old_rez", "rg_v", "rg_y",
             "rg_y1", "rg_key", "fatal_pc", "fatal_col"]
    bytes_ = ["ppu_ctrl", "ppu_mask", "ppu_status", "ppu_oamaddr", "ppu_w", "ppu_finex",
              "ppu_buf", "ppu_openbus", "pad_state", "pad_shift", "pad_strobe", "mmc1_shift",
              "mmc1_ctrl", "mmc1_chr0", "mmc1_chr1", "mmc1_prg", "rmw2", "phase", "in_nmi",
              "top_ctrl", "top_mask", "top_finex", "split_flag", "wrote2006", "flip_state",
              "quit", "joy", "ikbd_left", "ikbd_kind", "rg_fx", "rg_ctrl", "cur_bank", "nmi_s",
              "chr8_cur", "chr4_lo", "chr4_hi"]
    out = [("vars", 20, 4), ("chr_regs", 8, 2), ("chr_old", 8, 2), ("lat_start", 2, 2),
           ("lat_line", 240, 2), ("lat_old", 240, 2), ("kh_y", 2, 2), ("bg_pg", 16, 4),
           ("bg_lst", 2, 2), ("rt_cache", 256, 2), ("strig", 65 * 4, 2), ("sc_ptr", 4, 4),
           ("sc_kb", 2, 2), ("chr_top", 32, 4), ("chr_bot", 32, 4),
           ("chr_old3", 64, 4), ("chr_tmp", 32, 4), ("cur_pg", 4, 4), ("bank2_ptr", 4, 4),
           ("mmc3_sel", 2, 2), ("irq_latch", 2, 2), ("irq_reload", 2, 2), ("irq_on", 2, 2),
           ("irq_line", 2, 2), ("irq_n", 2, 2), ("chr_slotted", 2, 2), ("chr_sl", 256, 2), ("nes_ram", 0x800, 4), ("wram", 0x2000 if wram else 0, 4),
           ("chr", 0x2000 if chr_buf else 0, 4),
           ("ntram", 0x800, 4), ("oam", 256, 4), ("nes_pal", 32, 4), ("linebuf", 34 * 4, 4),
           ("tiles", 34 * 6, 4), ("keys", 128, 4), ("pend_pal", 32, 4), ("old_pal", 32, 4),
           ("spr_sel", 48, 4), ("nt_map", 8, 4), ("cur_par", 20, 4), ("last_par", 20, 4),
           ("rowdirty", 256, 4), ("linecopy", 400, 4), ("lblank", 200, 4), ("sp_lists", 3 * SPRITE_LIST, 4),
           ("plist0", 4, 4), ("plist1", 4, 4), ("clist", 4, 4), ("sp_pvar", 4, 4),
           ("sp_plist", 4, 4), ("sp_ent", 4, 4), ("cursig", 52, 4), ("sig0", 52, 4),
           ("sig1", 52, 4), ("sp_marked", 4, 4), ("sp_hash", 256, 4), ("chr_gen", 2, 2), ("sp_global", 1, 1), ("sc_ok", 1, 1), ("old_sync", 1, 1),
           ("sc_key", 4 * sc_n, 4), ("sc_sig", 52, 4), ("sc_data", 128 * sc_n, 4),
           ("sp_chg", 1, 1), ("skipped", 1, 1), ("wait_n", 1, 1), ("frame_t0", 4, 4),
           ("apu_reg", 24, 2), ("apu_len", 4, 2), ("env_start", 4, 2), ("env_div", 4, 2),
           ("env_decay", 4, 2), ("apu_per", 4, 2), ("sw_div", 2, 2), ("sw_rel", 2, 2),
           ("ym_shadow", 12, 2), ("full_a", 1, 1), ("full_b", 1, 1), ("par_both", 1, 1),
           ("old_par", 20, 4), ("rg_delta", 2, 2), ("rg_s0", 2, 2), ("rg_s1", 2, 2),
           ("rg_keep", 2, 2), ("rg_bym", 1, 1), ("rg_ofx", 1, 1), ("rg_pix", 1, 1), ("rg_pdel", 2, 2), ("cur_img", 1, 1), ("img_blank", 200 * copies, 4),
           ("img_par", 20 * copies, 4), ("prev_par", 40, 4), ("pend_dirty", 256 * copies, 4), ("rg_ncol", 2, 2), ("rg_col0", 2, 2), ("hs_v", 2, 2),
           ("hs_y", 2, 2), ("hx_a", 4, 2), ("hx_b", 4, 2), ("apu_en", 1, 1), ("tri_lin", 1, 1), ("tri_rel", 1, 1), ("bg_full", 1, 1), ("chr_dirty", 1, 1),
           ("pal_dirty", 1, 1), ("back_idx", 1, 1), ("any_dirty", 1, 1), ("rg_draw", 1, 1), ("rg_built", 1, 1), ("keys_ok", 1, 1), ("rg_cmask", 4, 4), ("rg_lmask", 4, 4), ("rg_khi", 4, 4), ("lkey", 800 * copies, 4),
           ("fatal_txt", 16, 2), ("last_interp", 2, 2), ("ap_ptr", 4, 4), ("fs_done", 1, 1)]
    out += [(n, 4, 4) for n in longs] + [(n, 2, 2) for n in words] + [(n, 1, 1) for n in bytes_]
    out += [(n, size, min(size, 4)) for n, size in sprite_bss()]
    out += [("screens", screens * SCREEN_BYTES + 256, 4), ("bgbuf", SCREEN_BYTES * copies, 4),
            ("stack", STACK_SIZE, 4)]
    if slots:
        out += [("slot_bank", 8, 2), ("slot_age", 16, 2), ("slot_clock", 2, 2),
                ("slots", slots * slot_size, 4)]
    out += [("chr_tab", 256 * 4, 4), ("cslot_bank", 16, 2), ("cslot_age", 32, 2),
            ("cclock", 2, 2), ("cslots", chr_slots * 4096, 4)]
    return out


def bss_symbols(start, screens=2, slots=0, slot_size=0x4000, chr_buf=True, wram=True,
                chr_slots=0, sc_n=SC_N, copies=1):
    """Symbol -> address for a BSS starting at `start`; also bss_len. On a
    real ST (not the test build) one screen is TOS's own (screens=1);
    `slots`: 16 KB places to unpack packed ROM banks into."""
    syms, a = {}, start
    for name, size, align in bss_layout(screens, slots, slot_size, chr_buf, wram, chr_slots, sc_n,
                                           copies):
        a = (a + align - 1) & ~(align - 1)
        syms[name] = a
        a += size
    a = (a + 3) & ~3
    syms["bss_longs"] = (a - start) // 4
    syms["stack_top"] = syms["stack"] + STACK_SIZE
    syms["bss_start"] = start
    return syms, a - start


def st_colour(nes):
    """NES colour -> ST $0RGB with 3 bits a channel."""
    rgb = NES_PALETTE[nes & 0x3F]
    r, g, b = (rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255
    return ((r >> 5) << 8) | ((g >> 5) << 4) | (b >> 5)


def _dc(kind, values, per_line=16):
    out = []
    for i in range(0, len(values), per_line):
        out.append(f"    dc.{kind} " + ",".join(f"${v:X}" for v in values[i:i + per_line]))
    return "\n".join(out)


FONT_BYTES = [56, 68, 76, 84, 100, 68, 56, 0, 16, 48, 16, 16, 16, 16, 56, 0, 56, 68, 4, 24, 32, 64, 124, 0, 120, 4, 4, 56, 4, 4, 120, 0, 8, 24, 40, 72, 124, 8, 8, 0, 124, 64, 120, 4, 4, 68, 56, 0, 24, 32, 64, 120, 68, 68, 56, 0, 124, 4, 8, 16, 32, 32, 32, 0, 56, 68, 68, 56, 68, 68, 56, 0, 56, 68, 68, 60, 4, 8, 48, 0, 56, 68, 68, 124, 68, 68, 68, 0, 120, 68, 68, 120, 68, 68, 120, 0, 56, 68, 64, 64, 64, 68, 56, 0, 112, 72, 68, 68, 68, 72, 112, 0, 124, 64, 64, 120, 64, 64, 124, 0, 124, 64, 64, 120, 64, 64, 64, 0, 0, 0, 0, 0, 0, 0, 0, 0]


def tables():
    rev = [int(f"{i:08b}"[::-1], 2) for i in range(256)]
    rep = [i * 0x01010101 for i in range(256)]
    sel = []
    for s in range(16):
        v = 0
        for k in range(4):
            v = (v << 8) | (0xFF if s >> k & 1 else 0)
        sel.append(v)
    ma = [((0xFF >> sh) & 0xFF) * 0x01010101 for sh in range(8)]
    mb = [((0xFF << (8 - sh)) & 0xFF) * 0x01010101 for sh in range(8)]
    m1 = [((0xFF << fx) & 0xFF) * 0x01010101 for fx in range(8)]
    m2 = [((1 << fx) - 1) * 0x01010101 for fx in range(8)]
    palmir = [i - 0x10 if i in (0x10, 0x14, 0x18, 0x1C) else i for i in range(32)]
    return f"""
; ---- tables ----------------------------------------------------------------
st_rgb:                 ; NES colour -> ST colour
{_dc("w", [st_colour(i) for i in range(64)])}
rep_tab:                ; byte repeated into a long
{_dc("l", rep, 8)}
rev_tab:                ; bit-reversed bytes (sprite horizontal flip); must follow rep_tab
{_dc("b", rev)}
sel_tab:                ; colour 0-15 -> long with $FF in the byte of each set plane
{_dc("l", sel, 8)}
spr_ma:                 ; sprite shift: mask of the left byte's part
{_dc("l", ma, 8)}
spr_mb:                 ; ... and of the right byte's part
{_dc("l", mb, 8)}
bg_m1:                  ; background fine X: own byte's bits
{_dc("l", m1, 8)}
bg_m2:                  ; ... next byte's bits
{_dc("l", m2, 8)}
pal_mirror:             ; palette address -> palette byte ($10/$14/$18/$1C mirror $00...)
{_dc("b", palmir)}
font:                   ; 0-9, A-F, space (8x8)
{_dc("b", FONT_BYTES)}
pmask:                  ; attribute palette -> plane 2 and 3 masks
    dc.b $00,$00,$FF,$00,$00,$FF,$FF,$FF
    even
"""


class StSource:
    def __init__(self, mapper, mapper_obj, chr_ram, prg_banks, fixed, entries, top=24,
                 test=False, autoplay=None, split_delay=2, max_skip=1, hstep=1, region="pal",
                 bank_plan=None, layout=None, wram=True, sc_n=SC_N, copies=None):
        self.mapper = mapper          # iNES mapper number
        self.sc_n = sc_n              # sprite cache entries (a power of 2)
        # images of the background: one for every phase of the scroll inside
        # a 16-pixel word (16 / step), so a step moves whole words only
        want = 16 // hstep if hstep in (2, 4, 8) else 1
        self.copies = copies if copies is not None and copies == want else 1
        # PRG bank unit, where the fixed banks start (CPU address, PRG offset)
        lay = layout or {"U": 0x4000, "fixed_start": 0xC000, "fixed_off": fixed * 0x4000}
        self.U = lay["U"]
        self.shift = self.U.bit_length() - 1
        self.fixed_start = lay["fixed_start"]
        self.fixed_off = lay["fixed_off"]
        self.m = mapper_obj           # the tracer's mapper object, at power-on
        self.chr_ram = chr_ram
        self.wram = wram              # False: the board has no RAM at $6000 (none kept)
        # CHR ROM switched in 4 KB (MMC2) banks: the pictures are drawn
        # straight from the whole CHR ROM, through the banks in effect
        self.chr_banked = (not chr_ram) and mapper in (4, 9, 165)
        self.prg3 = mapper in (4, 165)   # MMC3 PRG banks (8 KB, $8000 and $A000 switched)
        self.pair32 = mapper in (7, 66)  # 32 KB PRG banks: $8000 and $C000 both switched
        self.chr8 = (not chr_ram) and mapper in (3, 66)   # 8 KB CHR ROM banks
        self.chr_banks = 32           # 4 KB CHR banks (set by the builder)
        self.chr_units = 32           # CHR banks as the builder lays them out (4 or 1 KB)
        self.chr_plan = None          # {"cold": [4 KB banks kept packed], "slots": n}
        self.prg_banks = prg_banks
        self.fixed = fixed
        self.entries = entries        # name -> (label or None, 6502 address)
        self.top = top
        self.test = test
        self.autoplay = autoplay      # [(frame, buttons)] played instead of the keys
        self.split_delay = split_delay  # lines from sprite 0's top to where the split shows
        self.max_skip = max_skip      # frames in a row the picture may be skipped when behind
        self.hstep = hstep            # sideways scroll rounded to this while moving (1: exact)
        self.region = region          # pal: 50 Hz screen; ntsc: 60 Hz screen, NTSC pitches
        self.bank_plan = bank_plan    # None, or {"cold": [banks kept packed], "slots": n}

    # ------------------------------------------------------------------------
    def entry(self, name, how):
        if self.pair32 and name in ("nmi", "irq"):
            # 32 KB switching: the vector comes from whichever bank is mapped
            v = 0x3FFA if name == "nmi" else 0x3FFE
            return f"""    movea.l bank2_ptr,a0
    move.b  ${v + 1:04X}(a0),d7
    lsl.w   #8,d7
    move.b  ${v:04X}(a0),d7
    {how}     dispatch"""
        label, addr = self.entries[name]
        if label:
            return f"    {how}     {label}"
        return f"    move.w  #${addr:04X},d7\n    {how}     interp"

    def source(self):
        src = "\n".join([self.system(), self.hooks(), self.io_entries(self.ppu()), self.mapper_code(),
                          self.chr_bank_code(),
                          self.frame(), self.render(), self.sprites(), self.interrupts(),
                          self.sound(),
                          tables()])
        for k, v in (self._chr_marks_banked() if self.chr_banked else CHR_MARKS_PLAIN).items():
            src = src.replace(f"@@{k}@@", v)
        src = src.replace("@@IRQ_CALL@@", self.entry("irq", "jsr") if "irq" in self.entries
                          else "    nop")
        return src

    def _chr_marks_mmc3(self):
        return {
            "BS_BASE": """    movea.l cur_pg,a2
    btst    #4,rg_ctrl
    beq.s   .b0
    lea     16(a2),a2
.b0:""",
            "BS_TILE": """    move.w  d4,d0
    lsr.w   #6,d0
    lsl.w   #2,d0
    move.l  0(a2,d0.w),a5
    move.w  d4,d0
    andi.w  #63,d0
    lsl.w   #4,d0
    adda.w  d0,a5""",
            "BS_BLANK": "(a2)",
            "KHI_LAT": """    cmpi.l  #chr_bot,cur_pg     ; below an IRQ split: other banks
    bne.s   .kt
    ori.w   #$100,d1
.kt:
""",
            "SPR_PAGE": "    bsr.w   spr_page3\n",
            "SC_KB": "    move.w  sc_kb,d0\n    lsl.w   #8,d0\n    or.w    d0,d2\n",
            "SC_SRC": "    move.l  sc_ptr,a2",
            "VP_CHR": "    bra.w   chr_ptr3",
            "CHR_MASK": f"${self.chr_banks * 4 - 1:02X}",
            "RF_CHR": "    bsr.w   chr_chk",
            "RG_TOP": "    move.l  #chr_top,cur_pg",
            "RG_BOT": "    move.l  #chr_bot,cur_pg",
            "IRQ_RUN": IRQ_RUN,
        }

    def _chr_marks_banked(self):
        if self.mapper == 4:
            return self._chr_marks_mmc3()
        mask = (1 << (self.chr_banks - 1).bit_length()) - 1
        return {
            # (from the row's first tile, even when only some changed: a
            # $FD/$FE tile before them may have switched the bank)
            "BS_BASE": "    add.w   d6,d7\n    moveq   #0,d6\n    lea     tiles,a3\n"
                       "    bsr.w   bg_pages\n    lea     bg_pg,a2",
            "BS_TILE": ("""    cmpi.b  #$FD,d4
    bcs.s   .nl
    cmpi.b  #$FF,d4
    beq.s   .nl
    bsr.w   bg_latch            ; (165: from its first byte, the tile itself too)
.nl:
    move.w  d4,d0
    lsr.w   #6,d0
    lsl.w   #2,d0
    move.l  0(a2,d0.w),a5
    move.w  d4,d0
    andi.w  #63,d0
    lsl.w   #4,d0
    adda.w  d0,a5""" if self.mapper == 165 else """    move.w  d4,d0
    lsr.w   #6,d0
    lsl.w   #2,d0
    move.l  0(a2,d0.w),a5
    move.w  d4,d0
    andi.w  #63,d0
    lsl.w   #4,d0
    adda.w  d0,a5
    cmpi.b  #$FD,d4
    bcs.s   .nl
    cmpi.b  #$FF,d4
    beq.s   .nl
    bsr.w   bg_latch            ; MMC2: the tiles after it use the other bank
.nl:"""),
            "BS_BLANK": "(a2)",
            "KHI_LAT": """    move.w  kh_y,d0             ; the latches at the row's first line
    lea     lat_line,a0
    moveq   #3,d2
    and.b   0(a0,d0.w),d2
    lsl.w   #8,d2
    or.w    d2,d1
""",
            "SPR_PAGE": "    bsr.w   spr_page\n",
            "SC_KB": "    move.w  sc_kb,d0\n    lsl.w   #8,d0\n    or.w    d0,d2\n",
            "SC_SRC": "    move.l  sc_ptr,a2",
            "VP_CHR": "    bra.w   chr_ptr",
            "CHR_MASK": f"${mask:02X}",
            "RG_TOP": "",
            "RG_BOT": "",
            "IRQ_RUN": "",
            "RF_CHR": """    bsr.w   chr_fix
    move.l  chr_regs,d0         ; CHR banks changed: everything again
    cmp.l   chr_old,d0
    beq.s   .cb
    move.l  d0,chr_old
    st      chr_dirty
.cb:
    bsr.w   lat_pass""",
        }

    # ------------------------------------------------------------------------
    def system(self):
        m = self.m
        bank0 = m.prg_offset(0x8000) // self.U
        mir = {"a": (0, 0, 0, 0), "b": (0x400,) * 4, "v": (0, 0x400, 0, 0x400),
               "h": (0, 0, 0x400, 0x400)}[m.mirroring]
        mmc1 = ""
        if self.mapper == 1:
            mmc1 = f"""    move.b  #$10,mmc1_shift
    move.b  #${m.control:02X},mmc1_ctrl"""
        chr_copy = ""
        if self.chr_banked and self.mapper == 4:
            chr_copy = "    bsr.w   chr_init"
        elif self.chr_banked and self.mapper == 165:
            chr_copy = """    clr.b   lat_start           ; the latch starts on FD
    bsr.w   chr_init"""
        elif self.chr_banked:
            chr_copy = """    move.b  #3,lat_start         ; MMC2 latches start on FE
    bsr.w   chr_init"""
        elif not self.chr_ram:
            chr_copy = """    lea     chr_rom,a0
    lea     chr,a1
    move.w  #$7FF,d0
.chr:
    move.l  (a0)+,(a1)+
    dbra    d0,.chr"""
            if self.mapper == 1:
                chr_copy += "\n    move.b  #1,chr4_hi          ; (MMC1: 4 KB banks 0 and 1 in chr)"
        if self.test:
            os_in = """    bsr.w   clear_bss
    lea     stack_top,sp"""
            os_screen = ""
            os_vectors = ""
        else:
            os_in = """    move.w  #2,-(sp)            ; Physbase
    trap    #14
    addq.l  #2,sp
    move.l  d0,-(sp)
    move.w  #3,-(sp)            ; Logbase
    trap    #14
    addq.l  #2,sp
    move.l  d0,-(sp)
    move.w  #4,-(sp)            ; Getrez
    trap    #14
    addq.l  #2,sp
    move.w  d0,-(sp)
    clr.l   -(sp)               ; Super(0)
    move.w  #$20,-(sp)
    trap    #1
    addq.l  #6,sp
    move.l  d0,a3               ; old supervisor stack
    move.w  (sp)+,d3            ; rez
    move.l  (sp)+,a4            ; logbase
    move.l  (sp)+,a5            ; physbase
    bsr.w   clear_bss
    move.l  a3,old_ssp
    move.l  sp,old_sp
    move.w  d3,old_rez
    move.l  a4,old_log
    move.l  a5,old_phys
    lea     stack_top,sp
    lea     $ffff8240.w,a0
    lea     old_pal,a1
    moveq   #7,d0
.savepal:
    move.l  (a0)+,(a1)+
    dbra    d0,.savepal"""
            os_screen = """    clr.w   -(sp)               ; Setscreen(scr, scr, low res)
    move.l  scr_front,-(sp)
    move.l  scr_front,-(sp)
    move.w  #5,-(sp)
    trap    #14
    lea     12(sp),sp
    move.w  #37,-(sp)           ; Vsync
    trap    #14
    addq.l  #2,sp
    move.b  $ffff820a.w,old_sync
{sync}
    lea     $ffff8240.w,a0
    moveq   #15,d0
.black:
    clr.w   (a0)+
    dbra    d0,.black"""
            os_screen = os_screen.replace("{sync}", "    bclr    #1,$ffff820a.w      ; 60 Hz, like an NTSC NES"
                                          if self.region == "ntsc" else
                                          "    bset    #1,$ffff820a.w      ; 50 Hz")
            os_vectors = """    move.w  #$2700,sr
    move.l  $70.w,old_vbl
    move.l  $118.w,old_acia
    move.l  #vbl,$70.w
    move.l  #acia,$118.w
    move.w  #$2300,sr
    moveq   #$12,d0             ; mouse off
    bsr.w   ikbd_send
    moveq   #$14,d0             ; joystick events
    bsr.w   ikbd_send"""
        if self.test:
            exit_ = """exit:
test_exit:
    nop
    bra.s   test_exit"""
        else:
            exit_ = """exit:
    bsr.w   ym_silence
    move.w  #$2700,sr
    move.l  old_vbl,$70.w
    move.l  old_acia,$118.w
    move.w  #$2300,sr
    moveq   #$08,d0             ; mouse back on
    bsr.w   ikbd_send
    lea     old_pal,a0
    lea     $ffff8240.w,a1
    moveq   #7,d0
.pal:
    move.l  (a0)+,(a1)+
    dbra    d0,.pal
    move.b  old_sync,$ffff820a.w
    move.l  old_sp,sp
    move.w  old_rez,-(sp)
    move.l  old_phys,-(sp)
    move.l  old_log,-(sp)
    move.w  #5,-(sp)
    trap    #14
    lea     12(sp),sp
    move.l  old_ssp,-(sp)       ; back to user mode
    move.w  #$20,-(sp)
    trap    #1
    addq.l  #6,sp
    clr.w   -(sp)               ; Pterm0
    trap    #1

ikbd_send:                      ; d0.b -> keyboard processor
.wt:
    btst    #1,$fffffc00.w
    beq.s   .wt
    move.b  d0,$fffffc02.w
    rts"""
        second_screen = (f"""    addi.l  #{SCREEN_BYTES},d0
    move.l  d0,scr_back""" if self.test else """    move.l  old_phys,scr_back     ; the other screen: TOS's own""")
        if self.bank_plan:
            bank_start = f"""    lea     slot_bank,a0
    move.l  #-1,(a0)+
    move.l  #-1,(a0)
    moveq   #{bank0},d6
    bsr.w   set_bank
    move.l  #$FD,d6"""
        else:
            bank_start = f"    lea     prg+{bank0 * self.U},a3"
        if self.prg3:
            bank_start += f"""
    moveq   #{m.prg_offset(0xA000) // self.U},d6
    bsr.w   set_bank2"""
        if self.pair32:
            bank_start += f"""
    moveq   #{m.prg_offset(0xC000) // self.U},d6
    bsr.w   set_bank2"""
        return f"""; generated by nes2st (tools/st); do not edit
; ---------------------------------------------------------------------------
; start-up
; ---------------------------------------------------------------------------
start:
{"" if self.test else "    bsr.w   load_rom"}
{os_in}
    move.l  #screens+255,d0
    andi.l  #$FFFFFF00,d0
    move.l  d0,scr_front
    move.l  #bgbuf,bg_cur
    move.l  #lkey,lkey_cur
{second_screen}
{os_screen}
{chr_copy}
{mmc1}
    move.b  #{bank0},cur_bank
    move.w  #${mir[0]:X},nt_map
    move.w  #${mir[1]:X},nt_map+2
    move.w  #${mir[2]:X},nt_map+4
    move.w  #${mir[3]:X},nt_map+6
    bsr.w   frame_start
    bsr.w   ym_silence
    st      pal_dirty
    move.l  #sp_lists,plist0
    move.l  #sp_lists+{SPRITE_LIST},plist1
    move.l  #sp_lists+{2 * SPRITE_LIST},clist
{"    move.l  #autoplay,ap_ptr" if self.autoplay else ""}
{os_vectors}
    moveq   #0,d0
    moveq   #0,d1
    moveq   #0,d2
    moveq   #0,d3
    moveq   #0,d4
    moveq   #0,d5
    move.l  #$FD,d6
    moveq   #0,d7
    lea     nes_ram+$100,a2
    lea     vars,a6
{bank_start}
    move.l  #$FD,d6             ; (S after reset; the bank set-up used d6)
    lea     wram,a4
    lea     nes_ram,a5
    lea     vars,a6
    move.b  #{bank0},{0}(a6)
    move.w  #$2300,sr
    move.l  sp,main_sp          ; the main thread's stack, for an NMI that never returns
{self.entry("reset", "jmp")}

{"" if self.test else LOAD_ROM}
clear_bss:
    lea     bss_start,a0
    move.l  #bss_longs,d0
.c:
    clr.l   (a0)+
    subq.l  #1,d0
    bne.s   .c
    rts

{exit_}

; a hook found something it cannot do: colour 0 shows which, and the top
; line shows the 6502 address, where the interpreter was last entered, and
; the bank at $8000. Esc quits.
fatal:
    move.w  d7,fatal_pc
    move.w  d0,fatal_col
    move.w  #$2300,sr
    lea     fatal_txt,a0
    move.w  fatal_pc,d0
    bsr.w   .hex4
    move.b  #16,(a0)+
    move.w  last_interp,d0
    bsr.w   .hex4
    move.b  #16,(a0)+
    moveq   #0,d0
    move.b  cur_bank,d0
    lsl.w   #8,d0
    bsr.w   .hex2
    move.l  scr_front,a2
    bsr.w   .text
    move.l  scr_back,a2
    bsr.w   .text
    move.l  scr_front,d0
    lsr.l   #8,d0
    move.b  d0,$ffff8203.w
    lsr.w   #8,d0
    move.b  d0,$ffff8201.w
.lp:
    move.w  fatal_col,$ffff8240.w
    move.w  #$777,$ffff825e.w
    tst.b   quit
    beq.s   .lp
    bra.w   exit
.hex4:
    bsr.w   .hex2
.hex2:
    rol.w   #4,d0
    moveq   #15,d1
    and.w   d0,d1
    move.b  d1,(a0)+
    rol.w   #4,d0
    moveq   #15,d1
    and.w   d0,d1
    move.b  d1,(a0)+
    rts
.text:                          ; 12 characters in colour 15 at the top left
    lea     fatal_txt,a0
    moveq   #0,d2               ; column
.ch:
    moveq   #0,d0
    move.b  (a0)+,d0
    lsl.w   #3,d0
    lea     font,a1
    adda.w  d0,a1
    move.w  d2,d1
    lsr.w   #1,d1
    lsl.w   #3,d1
    move.w  d2,d0
    andi.w  #1,d0
    add.w   d0,d1
    lea     0(a2,d1.w),a3
    moveq   #7,d3
.row:
    move.b  (a1)+,d0
    move.b  d0,(a3)
    move.b  d0,2(a3)
    move.b  d0,4(a3)
    move.b  d0,6(a3)
    lea     160(a3),a3
    dbra    d3,.row
    addq.w  #1,d2
    cmpi.w  #12,d2
    bne.s   .ch
    rts
"""

    # ------------------------------------------------------------------------
    def hooks(self):
        # The test build has no clock: there a loop waiting on the NMI lets
        # a frame pass every 256th time round.
        wait_due = """    addq.b  #1,wait_n
    bne.s   .r""" if self.test else """    move.l  tick,d7
    cmp.l   last_tick,d7
    beq.s   .r"""
        return f"""
; ---------------------------------------------------------------------------
; hooks called by the translated code
; ---------------------------------------------------------------------------
hook_interp:
    move.w  d7,last_interp      ; shown if the game stops
    rts

hook_untranslated:
    move.w  #$700,d0            ; red
    bra.w   fatal

hook_brk:
    move.w  #$707,d0            ; magenta
    bra.w   fatal

nmi_waits:
    move.w  #$770,d0            ; yellow: the NMI handler waits for a frame
    bra.w   fatal

; a sprite 0 wait inside the NMI handler: its vblank work is done and the
; picture starts here (Zelda does its status bar split in the NMI while it
; scrolls)
nmi_frame_start:
    tst.b   in_nmi
    beq.s   .no
    tst.b   fs_done
    bne.s   .no
    bra.w   frame_start
.no:
    rts

hook_idle:
    tst.b   in_nmi
    bne.s   nmi_waits
    bra.w   frame_pass

hook_wait:                      ; a loop waiting on RAM the NMI changes went round:
    tst.b   in_nmi              ; the NMI comes in here once a VBL has passed
    bne.s   .r
{wait_due}
    bra.w   frame_pass
.r:
    rts

hook_vblank:
    tst.b   in_nmi
    bne.s   nmi_waits
    bclr    #7,ppu_status       ; the flag is still up (hook_nmi_now): no wait
    bne.s   .up
    bsr.w   frame_pass
.up:
    move.b  #$80,d7
    rts

hook_s0_set:                    ; sprite 0 is hit: the split
    bsr.w   nmi_frame_start
    sf      phase
    move.b  #$40,d7
    tst.b   split_flag
    bne.s   .done
    st      split_flag
    sf      wrote2006
    move.l  d6,-(sp)
    moveq   #0,d6
    move.b  oam,d6
    addi.w  #{self.split_delay},d6
    move.w  d6,split_y
    move.l  (sp)+,d6
.done:
    rts

hook_s0_clear:
    bsr.w   nmi_frame_start
    tst.b   in_nmi
    bne.s   .now
    tst.b   phase
    bne.s   .now
    bsr.w   frame_pass
.now:
    sf      phase
    clr.b   d7
    rts
; hook_nmi_now: after a $2000 write where the traces saw the NMI come in
; at once (turned on during vblank, before the flag was read): the NMI
; handler runs now, if the write turned it on
hook_nmi_now:
    tst.b   in_nmi
    bne.s   .r
    btst    #7,ppu_ctrl
    beq.s   .r
    movem.l d0-d7/a0-a6,-(sp)
    st      phase
    st      in_nmi
    bset    #7,ppu_status       ; (the vblank flag stays up until read)
    move.b  d6,nmi_s
    subq.b  #3,d6
{self.entry("nmi", "jsr")}
{"    bsr.w   test_nmi_done" if self.test else ""}
    sf      in_nmi
    movem.l (sp)+,d0-d7/a0-a6
.r:
    rts

; hook_txs: after TXS. In the NMI handler, a stack pointer at or above the
; one the NMI came in at throws away what the NMI interrupted: the handler
; will not return (some games restart their main loop from the NMI). The
; 68000 stack goes back to the main thread's, the NMI is over, and the code
; goes on from here as the main thread.
hook_txs:
    tst.b   in_nmi
    beq.s   .r
    cmp.b   nmi_s,d6
    bcc.s   .abort
.r:
    rts
.abort:
    move.l  (sp)+,nmi_ret
    sf      in_nmi
    andi.b  #$3F,ppu_status
{"    bsr.w   test_nmi_done" if self.test else ""}
    tst.b   fs_done
    bne.s   .fsd
    bsr.w   frame_start
.fsd:
    st      phase
    movea.l main_sp,sp
    move.l  nmi_ret,-(sp)
    rts
"""

    # ------------------------------------------------------------------------
    def io_entries(self, code):
        """io_write and io_read with their local labels made global (iow_...,
        ior_...), and an entry for each PPU register the translator calls
        straight (io_w2000 ... io_w2007, io_r2002, io_r2007, io_r4016): no
        decoding of the address."""
        code = globalize(code, "io_write", "iow_")
        code = globalize(code, "io_read", "ior_")
        ent = []
        for r in range(8):
            target = {0: "iow_w0", 1: "iow_w1", 3: "iow_w3", 4: "iow_w4", 5: "iow_w5",
                      6: "iow_w6", 7: "iow_w7"}.get(r, "iow_out2")
            ent += [f"io_w{0x2000 + r:04X}:", "    movem.l d5-d6,-(sp)",
                    "    move.b  d7,ppu_openbus", f"    bra.w   {target}"]
        ent += ["io_r2002:", "    move.l  d6,-(sp)", "    bra.w   ior_r2",
                "io_r2007:", "    move.l  d6,-(sp)", "    bra.w   ior_r7",
                "io_r4016:", "    move.l  d6,-(sp)", "    move.w  a0,d6", "    bra.w   ior_apu"]
        return code + "\n; PPU registers by number (from the translator)\n" + "\n".join(ent) + "\n"

    def ppu(self):
        pad_hook = "    bsr.w   test_pad\n" if self.test else ""
        chr_write = "" if self.chr_ram else "    bra.w   .w7i      ; CHR ROM"
        lat_r = lat_w = ""
        if self.chr_banked and self.mapper in (9, 165):
            # the CPU's $2007 accesses to the pattern tables flip the latch too
            lat_r = """    move.w  ppu_v,d6
    andi.w  #$3FFF,d6
    bsr.w   lat_touch"""
            lat_w = """    move.w  d5,d6
    bsr.w   lat_touch"""
        if self.mapper == 165:
            chr_write = f"""    cmpa.l  #chrbank{self.chr_banks - 1},a0   ; only the CHR RAM bank takes writes
    bcs.w   .w7i
    cmpa.l  #chrbank{self.chr_banks - 1}+4096,a0
    bcc.w   .w7i
    addq.w  #1,chr_gen"""
        return f"""
; ---------------------------------------------------------------------------
; PPU registers, controller, OAM DMA
; ---------------------------------------------------------------------------

; vram_ptr: d6.w = PPU address ($0000-$3FFF) -> a0 = its byte. Uses d6.
vram_ptr:
    cmpi.w  #$2000,d6
    bcc.s   .nt
@@VP_CHR@@
.nt:
    cmpi.w  #$3F00,d6
    bcc.s   .pal
    move.l  d5,-(sp)
    move.w  d6,d5
    andi.w  #$3FF,d5
    andi.w  #$C00,d6
    lsr.w   #8,d6
    lsr.w   #1,d6
    lea     nt_map,a0
    add.w   0(a0,d6.w),d5
    lea     ntram,a0
    adda.w  d5,a0
    move.l  (sp)+,d5
    rts
.pal:
    andi.w  #$1F,d6
    lea     pal_mirror,a0
    move.b  0(a0,d6.w),d6
    lea     nes_pal,a0
    adda.w  d6,a0
    rts

; ppu_fill: d7.b = value, d5.w = count (1-256): that many $2007 writes. A
; run with +1 steps inside one nametable goes straight into ntram (rows
; marked once, only if a byte changed); anything else goes one by one.
ppu_fill:
    movem.l d0-d6/a0-a1,-(sp)
.next:
    tst.w   d5
    beq.w   .done
    move.w  ppu_v,d6
    andi.w  #$3FFF,d6
    cmpi.w  #$2000,d6
    bcs.w   .one
    cmpi.w  #$3F00,d6
    bcc.w   .one
    btst    #2,ppu_ctrl
    bne.w   .one
    move.w  d6,d1
    andi.w  #$3FF,d1            ; offset in the page
    move.w  #$400,d2
    sub.w   d1,d2               ; room left in the page
    cmp.w   d5,d2
    bls.s   .r
    move.w  d5,d2               ; d2 = this run
.r:
    bsr.w   vram_ptr            ; a0 = its first byte in ntram
    move.w  d2,d4
    subq.w  #1,d4
.f:
    cmp.b   (a0)+,d7
    beq.s   .s
    move.b  d7,-1(a0)
    subq.l  #1,a0
    move.w  d5,d3
    bsr.w   nt_mark             ; mark just this byte's column
    move.w  d3,d5
    addq.l  #1,a0
.s:
    dbra    d4,.f
.adv:
    move.w  ppu_v,d0
    add.w   d2,d0
    andi.w  #$7FFF,d0
    move.w  d0,ppu_v
    sub.w   d2,d5
    bra.w   .next
.one:
    movea.w #$2007,a0
    bsr.w   io_w2007
    subq.w  #1,d5
    bra.w   .next
.done:
    movem.l (sp)+,d0-d6/a0-a1
    rts

; nt_mark: a0 = a nametable byte in ntram that changed: mark its column
; in its row (attribute bytes: their 4 columns of 4 rows). Uses d5-d6/a1.
nt_mark:
    st      any_dirty
    move.l  a0,d6
    subi.l  #ntram,d6
    move.w  d6,d5
    andi.w  #$3FF,d5
    lea     rowdirty,a1
    cmpi.w  #$3C0,d5
    bcc.s   .at
    lsr.w   #3,d6
    andi.w  #$FFFC,d6
    adda.w  d6,a1
    move.w  d5,d6
    lsr.w   #3,d6
    andi.w  #3,d6
    neg.w   d6
    bset    d5,3(a1,d6.w)
    rts
.at:
    andi.w  #$400,d6
    lsr.w   #3,d6
    adda.w  d6,a1
    subi.w  #$3C0,d5
    move.w  d5,d6
    andi.w  #$38,d6
    add.w   d6,d6
    adda.w  d6,a1
    andi.w  #7,d5
    move.w  d5,d6
    lsr.w   #1,d6
    neg.w   d6
    lea     3(a1,d6.w),a1
    moveq   #$0F,d6
    btst    #0,d5
    beq.s   .lo
    moveq   #-16,d6
.lo:
    or.b    d6,(a1)
    or.b    d6,4(a1)
    or.b    d6,8(a1)
    or.b    d6,12(a1)
    rts

; v_inc: v += 1 or 32 after a $2007 access. Uses d6.
v_inc:
    move.w  ppu_v,d6
    btst    #2,ppu_ctrl
    beq.s   .one
    addi.w  #31,d6
.one:
    addq.w  #1,d6
    andi.w  #$7FFF,d6
    move.w  d6,ppu_v
    rts

; io_read: a0.w = address -> d7.b
io_read:                        ; saves d6; .r4 and .r7 save a0 too
    move.l  d6,-(sp)
    move.w  a0,d6
    cmpi.w  #$4000,d6
    bcc.w   .apu
    andi.w  #7,d6
    cmpi.b  #2,d6
    beq.s   .r2
    cmpi.b  #4,d6
    beq.s   .r4
    cmpi.b  #7,d6
    beq.s   .r7
    move.b  ppu_openbus,d7
    bra.w   .out
.r2:
    move.b  ppu_status,d7
    andi.b  #$E0,d7
    move.b  ppu_openbus,d6
    andi.b  #$1F,d6
    or.b    d6,d7
    bclr    #7,ppu_status
    sf      ppu_w
    move.b  d7,ppu_openbus
    bra.w   .out
.r4:
    move.l  a0,-(sp)
    moveq   #0,d6
    move.b  ppu_oamaddr,d6
    lea     oam,a0
    move.b  0(a0,d6.w),d7
    bra.w   .outa
.r7:
    move.l  a0,-(sp)
    move.w  ppu_v,d6
    andi.w  #$3FFF,d6
    cmpi.w  #$3F00,d6
    bcc.s   .r7p
    move.b  ppu_buf,d7
    bsr.w   vram_ptr
    move.b  (a0),ppu_buf
{lat_r}
    bra.s   .r7i
.r7p:
    bsr.w   vram_ptr
    move.b  (a0),d7
    move.w  ppu_v,d6
    andi.w  #$3FFF,d6
    subi.w  #$1000,d6
    bsr.w   vram_ptr
    move.b  (a0),ppu_buf
.r7i:
    bsr.w   v_inc
    bra.s   .outa
.apu:
    cmpi.w  #$4016,d6
    bne.s   .n16
    tst.b   pad_strobe
    beq.s   .ns
    move.b  pad_state,pad_shift
.ns:
    move.b  pad_shift,d6
    move.b  d6,d7
    andi.b  #1,d7
    ori.b   #$40,d7
    lsr.b   #1,d6
    ori.b   #$80,d6
    move.b  d6,pad_shift
    bra.s   .out
.n16:
    cmpi.w  #$4017,d6
    bne.s   .zero
    move.b  #$40,d7
    bra.s   .out
.zero:
    clr.b   d7
.outa:
    move.l  (sp)+,a0
.out:
    move.l  (sp)+,d6
    rts

; io_write: a0.w = address, d7.b = value. A mapper write sets a3.
io_write_rmw2:
    st      rmw2
    bsr.s   io_write
    sf      rmw2
    rts

io_write:                       ; saves d5-d6; paths that use a0/a1 save them too
    movem.l d5-d6,-(sp)
    move.w  a0,d6
    cmpi.w  #$8000,d6
    bcc.w   .map
    cmpi.w  #$4000,d6
    bcc.w   .apu0
    andi.w  #7,d6
    move.b  d7,ppu_openbus
    cmpi.b  #7,d6               ; most used first
    beq.w   .w7
    cmpi.b  #6,d6
    beq.w   .w6
    tst.b   d6
    beq.s   .w0
    cmpi.b  #5,d6
    beq.w   .w5
    cmpi.b  #1,d6
    beq.s   .w1
    cmpi.b  #3,d6
    beq.s   .w3
    cmpi.b  #4,d6
    beq.s   .w4
    bra.w   .out2
.map:
    movem.l a0-a1,-(sp)
    bra.w   mapper_write
.apu0:
    movem.l a0-a1,-(sp)
    bra.w   .apu
.w0:
    move.b  d7,ppu_ctrl
    moveq   #3,d5
    and.b   d7,d5
    lsl.w   #8,d5
    lsl.w   #2,d5
    move.w  ppu_t,d6
    andi.w  #$73FF,d6
    or.w    d5,d6
    move.w  d6,ppu_t
    bra.w   .out2
.w1:
    move.b  d7,ppu_mask
    bra.w   .out2
.w3:
    move.b  d7,ppu_oamaddr
    bra.w   .out2
.w4:
    movem.l a0-a1,-(sp)
    moveq   #0,d6
    move.b  ppu_oamaddr,d6
    lea     oam,a0
    move.b  d7,0(a0,d6.w)
    addq.b  #1,ppu_oamaddr
    bra.w   .out
.w5:
    tst.b   ppu_w
    bne.s   .w5b
    moveq   #0,d5
    move.b  d7,d5
    lsr.b   #3,d5
    move.w  ppu_t,d6
    andi.w  #$7FE0,d6
    or.w    d5,d6
    move.w  d6,ppu_t
    moveq   #7,d5
    and.b   d7,d5
    move.b  d5,ppu_finex
    st      ppu_w
    bra.w   .out2
.w5b:
    moveq   #7,d5
    and.b   d7,d5
    ror.w   #4,d5
    moveq   #0,d6
    move.b  d7,d6
    andi.b  #$F8,d6
    lsl.w   #2,d6
    or.w    d6,d5
    move.w  ppu_t,d6
    andi.w  #$0C1F,d6
    or.w    d5,d6
    move.w  d6,ppu_t
    sf      ppu_w
    bra.w   .out2
.w6:
    tst.b   ppu_w
    bne.s   .w6b
    moveq   #$3F,d5
    and.b   d7,d5
    lsl.w   #8,d5
    move.w  ppu_t,d6
    andi.w  #$00FF,d6
    or.w    d5,d6
    move.w  d6,ppu_t
    st      ppu_w
    bra.w   .out2
.w6b:
    move.w  ppu_t,d6
    andi.w  #$7F00,d6
    move.b  d7,d6
    move.w  d6,ppu_t
    move.w  d6,ppu_v
    sf      ppu_w
    tst.b   split_flag
    beq.w   .out2
    st      wrote2006
    move.w  d6,v2006
    bra.w   .out2
.w7:
    movem.l a0-a1,-(sp)
    move.w  ppu_v,d6
    andi.w  #$3FFF,d6
    move.w  d6,d5
    bsr.w   vram_ptr
{lat_w}
    cmpi.w  #$3F00,d5
    bcs.s   .w7n
    move.b  d7,d5               ; palette
    andi.b  #$3F,d5
    cmp.b   (a0),d5
    beq.w   .w7i
    move.b  d5,(a0)
    st      pal_dirty
    bra.w   .w7i
.w7n:
    cmp.b   (a0),d7
    beq.w   .w7i                ; same as before: nothing to redraw
    cmpi.w  #$2000,d5
    bcc.s   .w7nt
{chr_write}
    move.b  d7,(a0)             ; pattern table
    st      chr_dirty
    bra.w   .w7i
.w7nt:
    move.b  d7,(a0)             ; nametable: mark its column in its row
    move.l  a0,d6               ; (a long a row, bit n = column n)
    subi.l  #ntram,d6
    move.w  d6,d5
    andi.w  #$3FF,d5
    lea     rowdirty,a1
    st      any_dirty
    cmpi.w  #$3C0,d5
    bcc.s   .w7at
    lsr.w   #3,d6
    andi.w  #$FFFC,d6           ; (page * 32 + row) * 4
    adda.w  d6,a1
    move.w  d5,d6
    lsr.w   #3,d6
    andi.w  #3,d6
    neg.w   d6
    bset    d5,3(a1,d6.w)       ; bit column & 7 of byte 3 - column / 8
    bra.w   .w7i
.w7at:                          ; attribute byte: 4 columns of 4 rows
    andi.w  #$400,d6
    lsr.w   #3,d6               ; page * 128
    adda.w  d6,a1
    subi.w  #$3C0,d5
    move.w  d5,d6
    andi.w  #$38,d6
    add.w   d6,d6               ; first of the 4 rows * 4
    adda.w  d6,a1
    andi.w  #7,d5
    move.w  d5,d6
    lsr.w   #1,d6
    neg.w   d6
    lea     3(a1,d6.w),a1
    moveq   #$0F,d6
    btst    #0,d5
    beq.s   .w7lo
    moveq   #-16,d6
.w7lo:
    or.b    d6,(a1)
    or.b    d6,4(a1)
    or.b    d6,8(a1)
    or.b    d6,12(a1)
.w7i:
    bsr.w   v_inc
    bra.w   .out
.apu:
    cmpi.w  #$4014,d6
    beq.s   .dma
    cmpi.w  #$4016,d6
    bne.w   .apuw
{pad_hook}    moveq   #1,d5
    and.b   d7,d5
    move.b  d5,pad_strobe
    beq.w   .out
    move.b  pad_state,pad_shift
    bra.w   .out
.apuw:
    bsr.w   apu_write
    bra.w   .out
.dma:                           ; OAM DMA from page d7
    moveq   #0,d6
    move.b  d7,d6
    cmpi.b  #$20,d6
    bcs.s   .dram
    cmpi.b  #$60,d6
    bcs.w   .out
    cmpi.b  #$80,d6
    bcs.s   .dwram
{self._dma_fixed()}
.dsw:
    subi.b  #$80,d6
    lsl.w   #8,d6
    lea     0(a3,d6.w),a0
    bra.s   .dcopy
.dwram:
    subi.b  #$60,d6
    lsl.w   #8,d6
    lea     0(a4,d6.w),a0
    bra.s   .dcopy
.dram:
    andi.b  #7,d6
    lsl.w   #8,d6
    lea     0(a5,d6.w),a0
.dcopy:
    lea     oam,a1
    moveq   #0,d5
    move.b  ppu_oamaddr,d5
    bne.s   .dslow
    moveq   #15,d6              ; OAM address 0 (the usual case): longs
.dfast:
    move.l  (a0)+,(a1)+
    move.l  (a0)+,(a1)+
    move.l  (a0)+,(a1)+
    move.l  (a0)+,(a1)+
    dbra    d6,.dfast
    bra.s   .out
.dslow:
    move.w  #255,d6
.dl:
    move.b  (a0)+,0(a1,d5.w)
    addq.b  #1,d5
    dbra    d6,.dl
.out:
    movem.l (sp)+,a0-a1
.out2:
    movem.l (sp)+,d5-d6
    rts
"""

    # ------------------------------------------------------------------------
    def set_bank_code(self, nmask):
        if not self.bank_plan:
            return f"""; set_bank: d6.b = bank at $8000 -> a3, VARS
set_bank:
    andi.w  #{nmask},d6
    move.b  d6,cur_bank
    move.b  d6,0(a6)
    ext.l   d6
    lsl.l   #8,d6
    lsl.l   #{self.shift - 8},d6
    lea     prg,a3
    adda.l  d6,a3
    rts"""
        cold = set(self.bank_plan["cold"])
        nslots = self.bank_plan["slots"]
        tab = "\n".join(f"    dc.l    bank{b}" for b in range(self.prg_banks))
        flags = _dc("b", [1 if b in cold else 0 for b in range(self.prg_banks)])
        return f"""; set_bank: d6.b = bank at $8000 -> a3, VARS. Banks the game
; rarely uses are kept packed (tools/st/lz.py) and unpacked into one of
; {nslots} slots when mapped, the slot used longest ago going first.
set_bank:
    andi.w  #{nmask},d6
    move.b  d6,cur_bank
    move.b  d6,0(a6)
; bank_get: d6.w = bank -> a3 = its 8 or 16 KB (unpacked into a slot when
; it is kept packed; a slot holding a bank on show is never taken)
bank_get:
    lea     bank_cold,a3
    tst.b   0(a3,d6.w)
    bne.s   .cold
    add.w   d6,d6
    add.w   d6,d6
    lea     bank_tab,a3
    move.l  0(a3,d6.w),a3
    rts
.cold:
    movem.l d0-d3/a0-a2,-(sp)
    addq.w  #1,slot_clock
    lea     slot_bank,a0
    moveq   #{nslots - 1},d0
.find:
    cmp.b   0(a0,d0.w),d6
    beq.s   .have
    dbra    d0,.find
    lea     slot_age,a1         ; not unpacked: the slot used longest ago
    moveq   #0,d0
    moveq   #-1,d2
    moveq   #{nslots - 1},d1
.old:
    move.b  0(a0,d1.w),d3       ; (not one a window shows)
    cmp.b   0(a6),d3
    beq.s   .older
{"    cmp.b   16(a6),d3" + chr(10) + "    beq.s   .older" if self.prg3 else ""}
    move.w  d1,d3
    add.w   d3,d3
    cmp.w   0(a1,d3.w),d2
    bls.s   .older
    move.w  0(a1,d3.w),d2
    move.w  d1,d0
.older:
    dbra    d1,.old
    move.b  d6,0(a0,d0.w)
    bsr.s   .slot
    move.l  a3,a1
    move.w  d6,d1
    add.w   d1,d1
    add.w   d1,d1
    lea     bank_tab,a0
    move.l  0(a0,d1.w),a0
    move.w  d0,-(sp)
    bsr.w   lz_unpack
    move.w  (sp)+,d0
.have:
    bsr.s   .slot
    movem.l (sp)+,d0-d3/a0-a2
    rts
.slot:                          ; d0 = slot -> a3, and it is the newest
    move.w  d0,d1
    add.w   d1,d1
    lea     slot_age,a1
    move.w  slot_clock,0(a1,d1.w)
    move.w  d0,d1
    ext.l   d1
    moveq   #{self.shift},d2
    lsl.l   d2,d1
    lea     slots,a3
    adda.l  d1,a3
    rts

; lz_unpack: a0 = packed bank, a1 = where to ({self.U} bytes)
lz_unpack:
    move.w  #${self.U:04X},d2
.tok:
    moveq   #0,d0
    move.b  (a0)+,d0
    bmi.s   .copy
    sub.w   d0,d2
    subq.w  #1,d2
.lit:
    move.b  (a0)+,(a1)+
    dbra    d0,.lit
    tst.w   d2
    bgt.s   .tok
    rts
.copy:
    moveq   #0,d1
    cmpi.b  #$C0,d0
    bcc.s   .far
    andi.w  #$3F,d0
    addq.w  #1,d0               ; length - 1
    move.b  (a0)+,d1
    bra.s   .go
.far:
    andi.w  #$3F,d0
    addq.w  #2,d0
    move.b  (a0)+,d1
    lsl.w   #8,d1
    move.b  (a0)+,d1
.go:
    addq.l  #1,d1
    move.l  a1,a2
    suba.l  d1,a2
    sub.w   d0,d2
    subq.w  #1,d2
.cp:
    move.b  (a2)+,(a1)+
    dbra    d0,.cp
    tst.w   d2
    bgt.s   .tok
    rts

bank_tab:
{tab}
bank_cold:
{flags}
    even"""

    def chr_bank_code(self):
        if not self.chr_banked:
            return ""
        n = self.chr_units
        if self.mapper == 4:
            nslots = self.chr_plan["slots"] if self.chr_plan else 1
            return CHR3_CODE + f"""
; chr_get3: d0.w = 1 KB CHR page -> d1.l = where it is, unpacked into one of
; {nslots} slots when it is kept packed (not one used this frame, if it can
; be helped; the sprite cache is emptied then). Keeps the rest.
chr_get3:
    move.w  d0,d1
    lsl.w   #2,d1
    move.l  a0,-(sp)
    lea     chr_tab,a0
    move.l  0(a0,d1.w),d1
    beq.s   .cold
    move.l  (sp)+,a0
    tst.b   chr_slotted
    bne.s   .age
    rts
.age:
    movem.l d2/a0,-(sp)         ; in a slot: used this frame
    lea     chr_sl,a0
    moveq   #0,d2
    move.b  0(a0,d0.w),d2
    beq.s   .fx
    add.w   d2,d2
    lea     cslot_age-2,a0
    move.w  cclock,0(a0,d2.w)
.fx:
    movem.l (sp)+,d2/a0
    rts
.cold:
    movem.l d0/d2-d5/a1-a2,-(sp)
    st      chr_slotted
    st      chr_dirty
    lea     cslot_bank,a0       ; the slot used longest ago
    moveq   #0,d3
    move.w  #$7FFF,d4
    moveq   #{nslots - 1},d2
.o:
    move.w  d2,d5
    add.w   d5,d5
    lea     cslot_age,a1
    move.w  0(a1,d5.w),d1
    cmp.w   d4,d1
    bge.s   .on
    move.w  d1,d4
    move.w  d2,d3
.on:
    dbra    d2,.o
    moveq   #0,d5
    move.b  0(a0,d3.w),d5       ; its page is packed again
    cmpi.b  #$FF,d5
    beq.s   .fr
    lea     chr_sl,a1
    clr.b   0(a1,d5.w)
    lsl.w   #2,d5
    lea     chr_tab,a1
    clr.l   0(a1,d5.w)
.fr:
    move.b  d0,0(a0,d3.w)
    lea     chr_sl,a1
    move.b  d3,0(a1,d0.w)
    addq.b  #1,0(a1,d0.w)       ; (slot + 1)
    move.w  d3,d5
    add.w   d5,d5
    lea     cslot_age,a1
    move.w  cclock,0(a1,d5.w)
    move.w  d3,d5
    lsl.w   #8,d5
    lsl.w   #2,d5               ; * 1024
    lea     cslots,a2
    adda.w  d5,a2
    move.w  d0,d5
    lsl.w   #2,d5
    lea     chr_tab,a1
    move.l  a2,0(a1,d5.w)
    lea     chr_src,a1
    movea.l 0(a1,d5.w),a0
    movea.l a2,a1
    move.l  a2,-(sp)
    move.w  #1024,d2
    bsr.w   lz_unp
    move.l  (sp)+,d1
    movem.l (sp)+,d0/d2-d5/a1-a2
    move.l  (sp)+,a0
    rts
""" + self._chr_common(n)
        cold = set(self.chr_plan["cold"]) if self.chr_plan else set()
        cold = set(self.chr_plan["cold"]) if self.chr_plan else set()
        nslots = self.chr_plan["slots"] if self.chr_plan else 0
        src = "\n".join(f"    dc.l    chrbank{b}" for b in range(n))
        flags = _dc("b", [1 if b in cold else 0 for b in range(n)])
        fix = f"""
; chr_fix: the 4 KB banks the CHR registers pick, unpacked if they are kept
; packed (into one of {nslots} slots, the one used longest ago that no
; register needs going first)
chr_fix:
    movem.l d0-d5/a0-a2,-(sp)
    addq.w  #1,cclock
    moveq   #3,d4
.reg:
    lea     chr_regs,a0
    moveq   #0,d0
    move.b  0(a0,d4.w),d0
    andi.w  #${n - 1:02X},d0
    lea     chr_cold,a0
    tst.b   0(a0,d0.w)
    beq.w   .next
    lea     cslot_bank,a0       ; in a slot already?
    moveq   #{nslots - 1},d1
.find:
    cmp.b   0(a0,d1.w),d0
    beq.w   .have
    dbra    d1,.find
    moveq   #-1,d1              ; no: the oldest slot no register uses
    move.w  #$7FFF,d2
    moveq   #{nslots - 1},d3
.old:
    moveq   #0,d5
    move.b  0(a0,d3.w),d5
    lea     chr_regs,a1
    cmp.b   (a1),d5
    beq.s   .busy
    cmp.b   1(a1),d5
    beq.s   .busy
    cmp.b   2(a1),d5
    beq.s   .busy
    cmp.b   3(a1),d5
    beq.s   .busy
    move.w  d3,d5
    add.w   d5,d5
    lea     cslot_age,a1
    cmp.w   0(a1,d5.w),d2
    bls.s   .busy
    move.w  0(a1,d5.w),d2
    move.w  d3,d1
.busy:
    dbra    d3,.old
    moveq   #0,d5
    move.b  0(a0,d1.w),d5       ; its old bank is packed again
    cmpi.b  #$FF,d5
    beq.s   .free
    lsl.w   #2,d5
    lea     chr_tab,a1
    clr.l   0(a1,d5.w)
.free:
    move.b  d0,0(a0,d1.w)
    move.w  d1,d5
    mulu    #4096,d5
    lea     cslots,a2
    adda.l  d5,a2               ; the slot
    move.w  d0,d5
    lsl.w   #2,d5
    lea     chr_tab,a1
    move.l  a2,0(a1,d5.w)
    lea     chr_src,a1
    movea.l 0(a1,d5.w),a0
    movea.l a2,a1
    movem.l d0-d1/d4,-(sp)
    move.w  #4096,d2
    bsr.w   lz_unp
    movem.l (sp)+,d0-d1/d4
.have:
    add.w   d1,d1
    lea     cslot_age,a0
    move.w  cclock,0(a0,d1.w)
.next:
    dbra    d4,.reg
    movem.l (sp)+,d0-d5/a0-a2
    rts
""" if nslots else """
chr_fix:
    rts
"""
        code = CHR_BANK_CODE
        if self.mapper == 165:
            code = latch165(code)
        return code + fix + self._chr_common(n)

    def _chr_common(self, n):
        cold = set(self.chr_plan["cold"]) if self.chr_plan else set()
        src = "\n".join(f"    dc.l    chrbank{b}" for b in range(n))
        flags = _dc("b", [1 if b in cold else 0 for b in range(n)])
        return f"""
; chr_init: chr_tab = where each CHR bank is (0: packed, not in a slot)
chr_init:
    lea     chr_src,a0
    lea     chr_cold,a1
    lea     chr_tab,a2
    moveq   #{n - 1},d0
.i:
    move.l  (a0)+,d1
    tst.b   (a1)+
    beq.s   .r
    moveq   #0,d1
.r:
    move.l  d1,(a2)+
    dbra    d0,.i
    lea     cslot_bank,a0
    moveq   #15,d0
.c:
    st      (a0)+
    dbra    d0,.c
    rts

chr_src:
{src}
chr_cold:
{flags}
    even

; lz_unp: a0 = packed data, a1 = where to, d2.w = bytes it unpacks to
lz_unp:
.tok:
    moveq   #0,d0
    move.b  (a0)+,d0
    bmi.s   .copy
    sub.w   d0,d2
    subq.w  #1,d2
.lit:
    move.b  (a0)+,(a1)+
    dbra    d0,.lit
    tst.w   d2
    bgt.s   .tok
    rts
.copy:
    moveq   #0,d1
    cmpi.b  #$C0,d0
    bcc.s   .far
    andi.w  #$3F,d0
    addq.w  #1,d0               ; length - 1
    move.b  (a0)+,d1
    bra.s   .go
.far:
    andi.w  #$3F,d0
    addq.w  #2,d0
    move.b  (a0)+,d1
    lsl.w   #8,d1
    move.b  (a0)+,d1
.go:
    addq.l  #1,d1
    move.l  a1,a2
    suba.l  d1,a2
    sub.w   d0,d2
    subq.w  #1,d2
.cp:
    move.b  (a2)+,(a1)+
    dbra    d0,.cp
    tst.w   d2
    bgt.s   .tok
    rts
"""

    def _dma_fixed(self):
        """OAM DMA from $C000 up: the fixed bank, or (32 KB switching) the
        second window."""
        if self.fixed_start >= 0x10000:
            return """    cmpi.b  #$C0,d6
    bcs.s   .dsw
    subi.b  #$C0,d6
    lsl.w   #8,d6
    movea.l bank2_ptr,a0
    adda.w  d6,a0
    bra.s   .dcopy"""
        return f"""    cmpi.b  #${self.fixed_start >> 8:02X},d6
    bcs.s   .dsw
    subi.b  #${self.fixed_start >> 8:02X},d6
    lsl.w   #8,d6
    lea     prg+{self.fixed_off},a0
    adda.w  d6,a0
    bra.s   .dcopy"""

    def mapper_code(self):
        nmask = self.prg_banks - 1
        tail = f"""
; io_mmc1_5: a0.w = address, d7.b = value: the five serial writes a
; STA/LSR A/.../STA sequence makes, in one go
io_mmc1_5:
{{mmc1_5}}
{{set_bank}}

; set_mirroring: d6.b = MMC1 mirroring (0 one-screen A, 1 B, 2 vertical, 3 horizontal)
set_mirroring:
    andi.w  #3,d6
    lsl.w   #3,d6
    lea     mir_tab,a0
    adda.w  d6,a0
    move.l  (a0)+,nt_map
    move.l  (a0),nt_map+4
    rts
mir_tab:
    dc.w 0,0,0,0, $400,$400,$400,$400, 0,$400,0,$400, 0,0,$400,$400
"""
        if self.chr8:
            nchr = max(1, self.chr_banks // 2)
            tail += f"""
; chr_bank8: d6.b = 8 KB CHR ROM bank (CNROM, GxROM): copied into chr, which
; the drawing reads; the background and the sprite cache start again
chr_bank8:
    andi.w  #{(1 << (nchr - 1).bit_length()) - 1 if nchr > 1 else 0},d6
    cmp.b   chr8_cur,d6
    beq.s   .same
    move.b  d6,chr8_cur
    movem.l d0/a0-a1,-(sp)
    mulu    #$2000,d6
    lea     chr_rom,a0
    adda.l  d6,a0
    lea     chr,a1
    move.w  #$7FF,d0
.cp:
    move.l  (a0)+,(a1)+
    dbra    d0,.cp
    movem.l (sp)+,d0/a0-a1
    st      chr_dirty
    addq.w  #1,chr_gen
.same:
    rts
"""
        tail = tail.replace("{set_bank}", self.set_bank_code(nmask))
        if self.prg3 and self.bank_plan:
            tail += f"""
; set_bank2: d6.b = 8 KB bank at $A000 -> bank2_ptr, VARS
set_bank2:
    andi.w  #{nmask},d6
    move.b  d6,16(a6)
    move.l  a3,-(sp)
    bsr.w   bank_get
    move.l  a3,bank2_ptr
    move.l  (sp)+,a3
    rts
"""
        elif self.prg3 or self.pair32:
            tail += f"""
; set_bank2: d6.b = bank in the second switched window ($A000 for MMC3,
; $C000 for 32 KB switching) -> bank2_ptr, VARS. Uses a0.
set_bank2:
    andi.w  #{nmask},d6
    move.b  d6,16(a6)
    ext.l   d6
    lsl.l   #8,d6
    lsl.l   #{self.shift - 8},d6
    lea     prg,a0
    adda.l  d6,a0
    move.l  a0,bank2_ptr
    rts
"""
        if self.mapper == 1:
            mmc1_5 = """    tst.b   d7
    bmi.s   .slow               ; bit 7: a reset in the first write
    cmpi.b  #$10,mmc1_shift
    bne.s   .slow               ; a load already under way
    movem.l d5-d6/a0-a1,-(sp)
    moveq   #$1F,d5
    and.b   d7,d5
    move.b  #$10,mmc1_shift
    bsr.w   mmc1_full
    movem.l (sp)+,d5-d6/a0-a1
    rts
.slow:
    movem.l d0-d1,-(sp)
    move.b  d7,d0
    moveq   #4,d1
.lp:
    move.b  d0,d7
    bsr.w   io_write
    lsr.b   #1,d0
    dbra    d1,.lp
    movem.l (sp)+,d0-d1
    rts"""
            body = """mapper_write:
    tst.b   rmw2
    bne.w   .out
    btst    #7,d7
    beq.s   .bit
    move.b  #$10,mmc1_shift
    ori.b   #$0C,mmc1_ctrl
    bra.s   .apply
.bit:
    move.b  mmc1_shift,d5
    moveq   #1,d6
    and.b   d5,d6
    lsr.b   #1,d5
    btst    #0,d7
    beq.s   .z
    ori.b   #$10,d5
.z:
    tst.b   d6
    bne.s   .full
    move.b  d5,mmc1_shift
    bra.w   .out
.full:
    move.b  #$10,mmc1_shift
    move.w  a0,d6
    rol.w   #3,d6
    andi.w  #3,d6
    beq.s   .r0
    cmpi.b  #1,d6
    beq.s   .r1
    cmpi.b  #2,d6
    beq.s   .r2
    move.b  d5,mmc1_prg
    bra.s   .apply
.r0:
    move.b  d5,mmc1_ctrl
    bra.s   .apply
.r1:
    move.b  d5,mmc1_chr0
    bra.s   .apply
.r2:
    move.b  d5,mmc1_chr1
.apply:
    bsr.w   mmc1_apply
.out:
    movem.l (sp)+,a0-a1
    movem.l (sp)+,d5-d6
    rts

; mmc1_full: d5 = the 5-bit value, a0 = address: load the register it picks
mmc1_full:
    move.w  a0,d6
    rol.w   #3,d6
    andi.w  #3,d6
    beq.s   .r0
    cmpi.b  #1,d6
    beq.s   .r1
    cmpi.b  #2,d6
    beq.s   .r2
    move.b  d5,mmc1_prg
    bra.s   mmc1_apply
.r0:
    move.b  d5,mmc1_ctrl
    bra.s   mmc1_apply
.r1:
    move.b  d5,mmc1_chr0
    bra.s   mmc1_apply
.r2:
    move.b  d5,mmc1_chr1
; mmc1_apply: mirroring and the bank at $8000 from the registers
mmc1_apply:
@@MMC1_CHR@@
    move.b  mmc1_ctrl,d6
    bsr.w   set_mirroring
    move.b  mmc1_ctrl,d5
    lsr.b   #2,d5
    andi.b  #3,d5
    move.b  mmc1_prg,d6
    andi.b  #$0F,d6
    cmpi.b  #2,d5
    bcs.s   .m32
    bne.s   .set
    moveq   #0,d6               ; mode 2: first bank at $8000
    bra.s   .set
.m32:
    andi.b  #$0E,d6             ; 32 KB mode
.set:
    bra.w   set_bank
"""
        elif self.mapper == 2:
            body = """mapper_write:
    move.b  d7,d6
    bsr.w   set_bank
    movem.l (sp)+,a0-a1
    movem.l (sp)+,d5-d6
    rts
"""
        elif self.mapper == 71:
            body = """mapper_write:          ; Camerica: bank at $C000-$FFFF
    move.w  a0,d6
    cmpi.w  #$C000,d6
    bcs.s   .lo
    move.b  d7,d6
    bsr.w   set_bank
    bra.s   .out
.lo:
    andi.w  #$F000,d6
    cmpi.w  #$9000,d6           ; $9000-$9FFF: one-screen nametable (Fire Hawk)
    bne.s   .out
    moveq   #0,d6
    btst    #4,d7
    beq.s   .a
    moveq   #1,d6
.a:
    bsr.w   set_mirroring
.out:
    movem.l (sp)+,a0-a1
    movem.l (sp)+,d5-d6
    rts
"""
        elif self.mapper == 7:
            body = """mapper_write:
    moveq   #0,d6
    btst    #4,d7
    beq.s   .a
    moveq   #1,d6
.a:
    bsr.w   set_mirroring
    move.b  d7,d6
    andi.b  #7,d6
    add.b   d6,d6
    move.b  d6,-(sp)
    bsr.w   set_bank
    move.b  (sp)+,d6
    addq.b  #1,d6
    bsr.w   set_bank2
    movem.l (sp)+,a0-a1
    movem.l (sp)+,d5-d6
    rts
"""
        elif self.mapper == 66:
            body = """mapper_write:          ; GxROM: PRG bits 4-5 (32 KB), CHR bits 0-1 (8 KB)
    move.b  d7,d6
    lsr.b   #3,d6
    andi.b  #6,d6
    move.b  d6,-(sp)
    bsr.w   set_bank
    move.b  (sp)+,d6
    addq.b  #1,d6
    bsr.w   set_bank2
    move.b  d7,d6
    bsr.w   chr_bank8
    movem.l (sp)+,a0-a1
    movem.l (sp)+,d5-d6
    rts
"""
        elif self.mapper == 3:
            body = """mapper_write:          ; CNROM: an 8 KB CHR bank
    move.b  d7,d6
    bsr.w   chr_bank8
    movem.l (sp)+,a0-a1
    movem.l (sp)+,d5-d6
    rts
"""
        elif self.mapper == 9:
            body = MMC2_WRITE
        elif self.mapper == 4:
            body = MMC3_WRITE
        elif self.mapper == 165:
            n = self.chr_banks - 1          # the 4 KB of CHR RAM: the bank after the ROM
            body = MMC3_WRITE.replace(""".chr:
    lea     chr_regs,a0
    move.b  d7,0(a0,d5.w)""", f""".chr:                           ; R0, R1, R2, R4 -> $0000 FD, FE, $1000 FD, FE
    lea     m165_reg,a0
    move.b  0(a0,d5.w),d5
    bmi.s   .out
    move.b  #{n},d6             ; 0: CHR RAM
    tst.b   d7
    beq.s   .cset
    move.b  d7,d6
    lsr.b   #2,d6               ; 1 KB bank number -> 4 KB
    andi.b  #{n - 1},d6
.cset:
    lea     chr_regs,a0
    move.b  d6,0(a0,d5.w)""") + """m165_reg:
    dc.b    0, 1, 2, -1, 3, -1
    even
"""
            body = body.replace(".s   .out", ".w   .out")
        else:   # NROM
            body = """mapper_write:
    movem.l (sp)+,a0-a1
    movem.l (sp)+,d5-d6
    rts
"""
        if self.mapper != 1:
            mmc1_5 = """    movem.l d0-d1,-(sp)
    move.b  d7,d0
    moveq   #4,d1
.lp:
    move.b  d0,d7
    bsr.w   io_write
    lsr.b   #1,d0
    dbra    d1,.lp
    movem.l (sp)+,d0-d1
    rts"""
        tail = tail.replace("{mmc1_5}", mmc1_5)
        out = "\n; ---------------------------------------------------------------------------\n" \
              "; mapper\n; ---------------------------------------------------------------------------\n" \
              + body + tail
        return out.replace("@@MMC1_CHR@@", self.mmc1_chr_code())

    def mmc1_chr_code(self):
        """MMC1 with CHR ROM: the 4 KB banks in effect for $0000 and $1000
        (8 KB mode: an even/odd pair) are copied into chr when they change
        (Tetris switches them between its screens)."""
        if self.chr_ram:
            return ""
        nb = max(1, self.chr_banks)
        mask = (1 << (nb - 1).bit_length()) - 1 if nb > 1 else 0
        return f"""    movem.l d0-d1/d5/a0-a1,-(sp)
    move.b  mmc1_chr0,d0
    move.b  d0,d1
    btst    #4,mmc1_ctrl
    bne.s   .c4
    andi.b  #$1E,d0             ; 8 KB mode: chr0 picks an even/odd pair
    move.b  d0,d1
    ori.b   #1,d1
    bra.s   .cm
.c4:
    move.b  mmc1_chr1,d1
.cm:
    andi.b  #{mask},d0
    andi.b  #{mask},d1
    lea     chr,a1
    cmp.b   chr4_lo,d0
    beq.s   .chi
    move.b  d0,chr4_lo
    bsr.s   .copy
.chi:
    lea     chr+$1000,a1
    move.b  d1,d0
    cmp.b   chr4_hi,d0
    beq.s   .cdone
    move.b  d0,chr4_hi
    bsr.s   .copy
    bra.s   .cdone
.copy:                          ; d0.b = 4 KB bank -> a1
    moveq   #0,d5
    move.b  d0,d5
    moveq   #12,d0
    lsl.l   d0,d5
    lea     chr_rom,a0
    adda.l  d5,a0
    move.w  #$3FF,d0
.cl:
    move.l  (a0)+,(a1)+
    dbra    d0,.cl
    st      chr_dirty
    addq.w  #1,chr_gen
    rts
.cdone:
    movem.l (sp)+,d0-d1/d5/a0-a1"""

    # ------------------------------------------------------------------------
    def frame(self):
        pad = ["read_pad:", "    moveq   #0,d0", "    lea     keys,a0"]
        for bit, codes in KEYS.items():
            n = (bit).bit_length() - 1
            for c in codes:
                pad += [f"    tst.b   ${c:02X}(a0)", f"    beq.s   .k{n}_{c:02X}",
                        f"    bset    #{n},d0", f".k{n}_{c:02X}:"]
        pad += ["    move.b  joy,d1"]
        for bit, jb in JOY.items():
            n = bit.bit_length() - 1
            pad += [f"    btst    #{jb},d1", f"    beq.s   .j{n}", f"    bset    #{n},d0", f".j{n}:"]
        if self.autoplay:
            ev = sorted((min(f, 0xFFFE), m) for f, m in self.autoplay)
            if not ev or ev[0][0] > 0:
                ev.insert(0, (0, 0))
            pad += ["    move.l  ap_ptr,a0           ; a recording plays instead of the keys",
                    "    move.l  frames,d1",
                    "    cmpi.l  #$FFFE,d1",
                    "    bcc.s   .apdone",
                    ".ap:",
                    "    cmpi.w  #$FFFF,4(a0)",
                    "    beq.s   .aplast",
                    "    cmp.w   4(a0),d1",
                    "    bcs.s   .apcur",
                    "    addq.l  #4,a0",
                    "    bra.s   .ap",
                    ".aplast:",
                    "    cmp.w   (a0),d1",
                    "    bhi.s   .apdone",
                    ".apcur:",
                    "    move.l  a0,ap_ptr",
                    "    move.w  2(a0),d0",
                    ".apdone:"]
            self._ap_table = "autoplay:\n" + "\n".join(
                f"    dc.w    {f},{m}" for f, m in ev) + "\n    dc.w    $FFFF,0\n"
        else:
            self._ap_table = ""
        pad += ["    move.b  d0,pad_state", "    rts"]
        if self.test:
            wait = """test_pad:
    rts
test_nmi_done:
    rts

wait_tick:
    addq.l  #1,tick
    bsr.w   vbl_work
    bsr.w   vbl_work
test_frame:
    nop
    move.l  tick,last_tick
    rts"""
        else:
            wait = """; wait_tick: wait until the next frame is due (last_tick: when the frame
; just run was due, one VBL a frame). A frame that comes late does not wait:
; the frames after it run at once until they are on time again, so time lost
; on a slow frame is made up. More than MAX_LAG VBLs behind: that is let go.
wait_tick:
    move.l  last_tick,d0
    addq.l  #1,d0               ; when this frame is due
    move.l  tick,d1
    sub.l   d0,d1
    bmi.s   .wt                 ; early: wait for it
    cmpi.l  #MAX_LAG,d1
    bls.s   .ok
    move.l  tick,d0             ; far behind: start again from now
.ok:
    move.l  d0,last_tick
    rts
.wt:
    tst.b   quit
    bne.w   exit
    cmp.l   tick,d0
    bhi.s   .wt
    move.l  d0,last_tick
    rts"""
        return f"""
; ---------------------------------------------------------------------------
; frames
; ---------------------------------------------------------------------------

; frame_pass: the main thread waits for the next frame. Draws the frame
; that ended, waits for the VBL, reads the controls and runs the NMI
; handler if it is on. All registers kept.
frame_pass:
    movem.l d0-d7/a0-a6,-(sp)
    move.l  tick,d0             ; behind (the frame just run is over its time)?
    move.l  d0,d1
    sub.l   frame_t0,d0
    move.l  d1,frame_t0
    cmpi.l  #2,d0
    bcc.s   .late
    move.l  d1,d0
    sub.l   last_tick,d0
    cmpi.l  #1,d0
    bcs.s   .draw
.late:
    move.b  skipped,d0
    cmpi.b  #MAX_SKIP,d0
    bcc.s   .draw
    addq.b  #1,skipped          ; then the game goes on without a picture this time
    bra.s   .drawn
.draw:
    sf      skipped
    bsr.w   render_frame
.drawn:
    bsr.w   wait_tick
    bsr.w   apu_frame
    bsr.w   read_pad
    addq.l  #1,frames
    sf      fs_done
    btst    #7,ppu_ctrl
    beq.s   .nonmi
    bset    #7,ppu_status
    st      phase
    st      in_nmi
    movem.l (sp),d0-d7/a0-a6
    move.b  d6,nmi_s            ; S the NMI came in at (see hook_txs)
    subq.b  #3,d6
{self.entry("nmi", "jsr")}
{"    bsr.w   test_nmi_done" if self.test else ""}
    sf      in_nmi
    andi.b  #$3F,ppu_status
.nonmi:
    tst.b   fs_done
    bne.s   .fsd
    bsr.w   frame_start
.fsd:
@@IRQ_RUN@@
    st      phase
    movem.l (sp)+,d0-d7/a0-a6
    rts

; frame_start: the scroll the next frame starts with
frame_start:
    st      fs_done
    move.b  ppu_ctrl,top_ctrl
    move.b  ppu_mask,top_mask
    move.b  ppu_finex,top_finex
    move.w  ppu_t,top_t
    sf      split_flag
    sf      wrote2006
    rts

{wait}

{chr(10).join(pad)}
{self._ap_table}
"""

    # ------------------------------------------------------------------------
    def render(self):
        top = self.top
        if self.hstep > 1:
            hquant_call = """    lea     cur_par+4,a0
    lea     hx_a,a1
    bsr.s   hquant
    tst.b   cur_par+1
    beq.s   .hq
    lea     cur_par+8,a0
    lea     hx_b,a1
    bsr.s   hquant
.hq:"""
            hquant = f"""
; hquant: while a part moves sideways, its scroll is rounded down to
; {self.hstep} pixels (a0 = its v word and fine x, a1 = its last x and for
; how many frames it has stayed the same). It is exact again only once it has
; stood still for HQ_HOLD frames: a game that scrolls a pixel or two a frame
; stands still for a frame now and then, and drawing the exact picture for
; that frame (and again when it moves on) would cost more than the whole
; step.
hquant:
    move.w  (a0),d0
    move.w  d0,d1
    andi.w  #$1F,d1
    lsl.w   #3,d1
    moveq   #0,d2
    move.b  2(a0),d2
    or.w    d2,d1
    btst    #10,d0
    beq.s   .n
    addi.w  #256,d1
.n:
    move.w  (a1),d2
    move.w  d1,(a1)
    cmp.w   d2,d1
    bne.s   .mv
    move.w  2(a1),d2
    cmpi.w  #HQ_HOLD,d2
    bcc.s   .still              ; not moving for a while: exact
    addq.w  #1,2(a1)
    bra.s   .q
.mv:
    clr.w   2(a1)
.q:
    andi.w  #${0x1FF & ~(self.hstep - 1):X},d1
    andi.w  #$FBE0,d0
    move.w  d1,d2
    lsr.w   #3,d2
    andi.w  #$1F,d2
    or.w    d2,d0
    btst    #8,d1
    beq.s   .m
    ori.w   #$400,d0
.m:
    move.w  d0,(a0)
    andi.b  #7,d1
    move.b  d1,2(a0)
.still:
    rts
"""
        else:
            hquant_call = hquant = ""
        K = self.copies
        if K > 1:
            shift = self.hstep.bit_length() - 1
            sel_call = "    bsr.w   select_image\n"
            forget_images = f"""    lea     img_par,a0
    move.w  #{5 * K - 1},d1
.fp:
    move.l  d0,(a0)+            ; no image has anything to move from
    dbra    d1,.fp
    lea     prev_par,a0
    moveq   #9,d1
.fq:
    move.l  d0,(a0)+
    dbra    d1,.fq
    lea     img_blank,a0
    move.w  #{50 * K - 1},d1
.fb:
    clr.l   (a0)+
    dbra    d1,.fb
    lea     pend_dirty,a0
    move.w  #{64 * K - 1},d1
.fd:
    clr.l   (a0)+
    dbra    d1,.fd
"""
            sel_code = f"""
; select_image: the background is kept {K} times, one for each way the scroll
; sits inside a 16-pixel word (x & 15, in steps of {self.hstep}). An image is
; always moved by whole words, so only the new columns are drawn. The image
; for this frame follows the part that scrolls (below the split, if any);
; each has its own last_par, lines' keys, empty lines (lblank) and the
; nametable rows that changed while it was not the one on show.
select_image:
    lea     cur_par,a0
    moveq   #0,d0
    tst.b   (a0)
    beq.s   .idx
    lea     4(a0),a0
    tst.b   cur_par+1
    beq.s   .x
    addq.l  #4,a0
.x:
    move.w  (a0),d1
    andi.w  #1,d1
    lsl.w   #3,d1
    moveq   #0,d2
    move.b  2(a0),d2
    andi.w  #7,d2
    or.w    d2,d1               ; x & 15
    lsr.w   #{shift},d1
    move.w  d1,d0
.idx:                           ; d0 = the image for this frame
    moveq   #0,d6
    move.b  cur_img,d6          ; the one on show last time
    tst.b   any_dirty
    beq.s   .nsp
    lea     pend_dirty,a0       ; this frame's changed rows go to the others
    moveq   #0,d3
.sj:
    cmp.b   d0,d3
    beq.s   .skp
    lea     rowdirty,a1
    moveq   #63,d1
.sw:
    move.l  (a1)+,d2
    or.l    d2,(a0)+
    dbra    d1,.sw
    bra.s   .nxt
.skp:
    lea     256(a0),a0
.nxt:
    addq.b  #1,d3
    cmpi.b  #{K},d3
    bne.s   .sj
.nsp:
    cmp.b   d6,d0
    beq.w   .upd
    move.b  d0,cur_img
    move.w  d6,d1               ; keep the old image's state
    mulu    #20,d1
    lea     img_par,a0
    adda.w  d1,a0
    lea     last_par,a1
    moveq   #4,d1
.s1:
    move.l  (a1)+,(a0)+
    dbra    d1,.s1
    move.w  d0,d1               ; and take the new one's
    mulu    #20,d1
    lea     img_par,a0
    adda.w  d1,a0
    lea     last_par,a1
    moveq   #4,d1
.s2:
    move.l  (a0)+,(a1)+
    dbra    d1,.s2
    move.w  d6,d1
    mulu    #200,d1
    lea     img_blank,a0
    adda.w  d1,a0
    lea     lblank,a1
    moveq   #49,d1
.s3:
    move.l  (a1)+,(a0)+
    dbra    d1,.s3
    move.w  d0,d1
    mulu    #200,d1
    lea     img_blank,a0
    adda.w  d1,a0
    lea     lblank,a1
    moveq   #49,d1
.s4:
    move.l  (a0)+,(a1)+
    dbra    d1,.s4
    move.w  d0,d1
    mulu    #{SCREEN_BYTES},d1
    addi.l  #bgbuf,d1
    move.l  d1,bg_cur
    move.w  d0,d1
    mulu    #800,d1
    addi.l  #lkey,d1
    move.l  d1,lkey_cur
    move.w  d0,d1               ; the rows that changed while it was away
    lsl.w   #8,d1
    lea     pend_dirty,a0
    adda.w  d1,a0
    lea     rowdirty,a1
    moveq   #63,d1
    moveq   #0,d3
.pd:
    move.l  (a0),d2
    or.l    d2,(a1)+
    or.l    d2,d3
    clr.l   (a0)+
    dbra    d1,.pd
    tst.l   d3
    beq.s   .cp
    st      any_dirty
.cp:
    ; the screens show other images: the lines of a part that moved in the
    ; last 3 frames, and are not empty in every image, are copied again
    lea     cur_par,a0
    lea     prev_par,a1
    lea     prev_par+20,a2
    moveq   #12,d1              ; mirroring: everything
.mir:
    move.l  0(a0,d1.w),d2
    cmp.l   0(a1,d1.w),d2
    bne.w   .all
    cmp.l   0(a2,d1.w),d2
    bne.w   .all
    addq.w  #4,d1
    cmpi.w  #20,d1
    bne.s   .mir
    move.l  (a0),d2             ; background on, split, split line
    cmp.l   (a1),d2
    bne.w   .all
    cmp.l   (a2),d2
    bne.w   .all
    moveq   #0,d4               ; top part moved?
    move.l  4(a0),d2
    cmp.l   4(a1),d2
    bne.s   .t1
    cmp.l   4(a2),d2
    beq.s   .t2
.t1:
    moveq   #1,d4
.t2:
    moveq   #0,d5               ; bottom part moved?
    move.l  8(a0),d2
    cmp.l   8(a1),d2
    bne.s   .b1
    cmp.l   8(a2),d2
    beq.s   .b2
.b1:
    moveq   #1,d5
.b2:
    move.w  #200,d3             ; the split line on the ST screen
    tst.b   cur_par+1
    beq.s   .l2
    move.w  cur_par+2,d3
    subi.w  #TOP,d3
    bpl.s   .l1
    moveq   #0,d3
.l1:
    cmpi.w  #200,d3
    bls.s   .l2
    move.w  #200,d3
.l2:
    tst.b   cur_par+1
    bne.s   .sp
    move.w  d4,d5               ; no split: one part
    clr.w   d3
    move.w  #200,d3
.sp:
    moveq   #0,d6               ; lines d6..d7
    moveq   #0,d7
    tst.w   d4
    beq.s   .nt
    move.w  d3,d7
.nt:
    tst.w   d5
    beq.s   .nb
    tst.w   d4
    bne.s   .both
    move.w  d3,d6
.both:
    move.w  #200,d7
.nb:
    bra.s   .rng
.all:
    moveq   #0,d6
    move.w  #200,d7
.rng:
    lsr.w   #2,d6               ; in groups of 4 lines
    addq.w  #3,d7
    lsr.w   #2,d7
    sub.w   d6,d7
    ble.s   .upd
    subq.w  #1,d7
    lea     linecopy,a0
    lea     img_blank,a3
    move.w  d6,d1
    lsl.w   #2,d1
    adda.w  d1,a0
    adda.w  d1,a3
.ml:
    moveq   #0,d1
    movea.l a3,a1
    moveq   #{K - 1},d2
.mj:
    move.l  (a1),d3             ; empty lines are 1: anything else is copied
    eori.l  #$01010101,d3
    or.l    d3,d1
    lea     200(a1),a1
    dbra    d2,.mj
    move.l  d1,d3
    andi.l  #$7F7F7F7F,d3
    addi.l  #$7F7F7F7F,d3
    or.l    d1,d3
    andi.l  #$80808080,d3
    lsr.l   #7,d3
    move.l  d3,d1
    lsl.l   #8,d1
    sub.l   d3,d1               ; $FF where a line is to be copied
    or.l    d1,(a0)
    or.l    d1,200(a0)
    addq.l  #4,a0
    addq.l  #4,a3
    dbra    d7,.ml
.upd:
    lea     prev_par+20,a1      ; the last 2 frames' parameters
    lea     prev_par,a0
    moveq   #4,d1
.p1:
    move.l  (a0)+,(a1)+
    dbra    d1,.p1
    lea     cur_par,a1
    lea     prev_par,a0
    moveq   #4,d1
.p2:
    move.l  (a1)+,(a0)+
    dbra    d1,.p2
    rts
"""
        else:
            sel_call = sel_code = forget_images = ""
        return f"""
; ---------------------------------------------------------------------------
; drawing the background
; ---------------------------------------------------------------------------
TOP     equ {top}
MAX_SKIP equ {self.max_skip}
MAX_LAG equ 3
HQ_HOLD equ 6
SC_N    equ {self.sc_n}
PAR_LONGS equ 5
SPE     equ 28

render_frame:
    tst.b   keys_ok
    bne.s   .keys
    st      keys_ok
    bsr.w   forget_keys
.keys:
    tst.b   pal_dirty
    beq.s   .pal
    sf      pal_dirty
    bsr.w   build_palette
.pal:
    bsr.w   frame_params
@@RF_CHR@@
{sel_call}    ; what moved: above the split, below it, or everything (then every
    ; line of that part is drawn again)
    sf      full_a
    sf      full_b
    sf      par_both
    move.l  cur_par,d1          ; background on, split, split line
    cmp.l   last_par,d1
    bne.s   .both
    move.l  cur_par+12,d1       ; mirroring
    cmp.l   last_par+12,d1
    bne.s   .both
    move.l  cur_par+16,d1
    cmp.l   last_par+16,d1
    bne.s   .both
    tst.b   chr_dirty
    bne.s   .both
    move.l  cur_par+4,d1        ; scroll above the split
    cmp.l   last_par+4,d1
    beq.s   .a
    st      full_a
.a:
    move.l  cur_par+8,d1        ; scroll below it
    cmp.l   last_par+8,d1
    beq.s   .cpy
    st      full_b
    bra.s   .cpy
.both:
    st      full_a
    st      full_b
    st      par_both
.cpy:
    lea     last_par,a0
    lea     old_par,a1
    lea     cur_par,a2
    moveq   #PAR_LONGS-1,d0
.cp:
    move.l  (a0),(a1)+
    move.l  (a2)+,(a0)+
    dbra    d0,.cp
    tst.b   chr_dirty
    beq.s   .chr
    addq.w  #1,chr_gen
    bsr.w   forget_keys         ; no line is what it was
.chr:
    tst.b   cur_par             ; background on?
    beq.w   .nobg
    move.b  full_a,bg_full
    clr.w   rg_y                ; top part: frame-start scroll
    move.w  cur_par+2,rg_y1
@@RG_TOP@@
    moveq   #4,d0
    bsr.w   region
    tst.b   cur_par+1
    beq.s   .bgdone
    move.b  full_b,bg_full
    move.w  cur_par+2,rg_y      ; below the split
    move.w  #240,rg_y1
@@RG_BOT@@
    moveq   #8,d0
    bsr.w   region
    bra.s   .bgdone
.nobg:
    tst.b   full_a
    beq.s   .bgdone
    bsr.w   clear_bg
.bgdone:
    sf      bg_full
    sf      chr_dirty
    lea     rowdirty,a0
    moveq   #63,d0
.rd:
    clr.l   (a0)+
    dbra    d0,.rd
    sf      any_dirty
    ; the back screen: take the sprites off, copy changed lines, sprites on
.wf:
    tst.b   flip_state          ; the back screen may still be on show
    bne.s   .wf
    bsr.w   sprite_plan
    bsr.w   restore_spots
    bsr.w   copy_lines
    bsr.w   draw_sprites
    move.l  sp_pvar,a3          ; this frame's list is what the screen now holds
    move.l  (a3),d0
    move.l  clist,(a3)
    move.l  d0,clist
    move.l  scr_back,d0
    move.l  scr_front,scr_back
    move.l  d0,scr_front
    move.l  d0,pend_base
    not.b   back_idx
    lsr.l   #8,d0               ; the shifter takes the new address at the next VBL,
    move.b  d0,$ffff8203.w      ; and the VBL sets the colours with it
    lsr.w   #8,d0
    move.b  d0,$ffff8201.w
    move.b  #1,flip_state
    rts

; frame_params: what decides where every line of the picture comes from
;  +0 bg on  +1 split  +2 split line  +4 v  +6 fine x  +7 ctrl&$10 (top)
;  +8 v  +10 fine x  +11 ctrl&$10 (below the split)  +12 nametable map
frame_params:
    lea     cur_par,a0
    moveq   #8,d0
    and.b   top_mask,d0
    move.b  d0,(a0)
    sf      1(a0)
    move.w  #240,2(a0)
    move.w  top_t,4(a0)
    move.b  top_finex,6(a0)
    moveq   #$10,d0
    and.b   top_ctrl,d0
    move.b  d0,7(a0)
    clr.l   8(a0)
    move.l  nt_map,12(a0)
    move.l  nt_map+4,16(a0)
    tst.b   split_flag
    beq.s   .done
    move.w  split_y,d1
    cmpi.w  #240,d1
    bcc.s   .done
    st      1(a0)
    move.w  d1,2(a0)
    tst.b   wrote2006
    beq.s   .cont
    move.w  v2006,d4
    bra.s   .hor
.cont:
    move.w  top_t,d4
    subq.w  #1,d1
.adv:
    bsr.w   inc_y
    dbra    d1,.adv
.hor:
    andi.w  #$7BE0,d4
    move.w  ppu_t,d0
    andi.w  #$041F,d0
    or.w    d0,d4
    move.w  d4,8(a0)
    move.b  ppu_finex,10(a0)
    moveq   #$10,d0
    and.b   ppu_ctrl,d0
    move.b  d0,11(a0)
.done:
{hquant_call}
    rts
{hquant}{sel_code}
; region: one part of the picture (d0 = 4: above the split, 8: below;
; rg_y..rg_y1 its NES lines, bg_full set when it moved). When it moved
; only up or down, the lines still on show are moved in bgbuf and only the
; new ones drawn.
region:
    lea     cur_par,a0
    lea     old_par,a1
    move.w  0(a0,d0.w),rg_v
    move.b  2(a0,d0.w),rg_fx
    move.b  3(a0,d0.w),rg_ctrl
    tst.b   bg_full
    beq.w   bg_region
    tst.b   par_both
    bne.w   bg_region
    move.b  3(a0,d0.w),d1       ; same pattern table
    cmp.b   3(a1,d0.w),d1
    bne.w   bg_region
    move.b  2(a1,d0.w),rg_ofx   ; the old fine x
    move.w  0(a0,d0.w),d4
    move.w  0(a1,d0.w),d3
    move.b  2(a0,d0.w),d1       ; fine x changed: sideways
    cmp.b   2(a1,d0.w),d1
    bne.w   region_h
    move.w  d4,d1               ; same horizontal scroll
    eor.w   d3,d1
    andi.w  #$041F,d1
    bne.w   region_h
    bsr.w   vpos
    move.w  d0,d2               ; new position
    bmi.w   bg_region
    move.w  d3,d4
    bsr.w   vpos
    tst.w   d0
    bmi.w   bg_region
    sub.w   d0,d2               ; lines moved (down the picture)
    cmpi.w  #240,d2
    ble.s   .d1
    subi.w  #480,d2
.d1:
    cmpi.w  #-240,d2
    bge.s   .d2
    addi.w  #480,d2
.d2:
    tst.w   d2
    beq.w   bg_region
    ; the part's lines on the ST screen: s0..s1
    move.w  rg_y,d5
    cmpi.w  #TOP,d5
    bcc.s   .s0
    move.w  #TOP,d5
.s0:
    move.w  rg_y1,d6
    cmpi.w  #TOP+200,d6
    bls.s   .s1
    move.w  #TOP+200,d6
.s1:
    move.w  d6,d7
    sub.w   d5,d7               ; lines on show
    ble.w   bg_region
    move.w  d2,d1
    bpl.s   .ab
    neg.w   d1
.ab:
    cmp.w   d7,d1
    bcc.w   bg_region           ; moved further than the part is high
    move.w  d2,rg_delta
    movem.w d5-d6,rg_s0
    bsr.w   forget_blank        ; (lblank does not move with the lines)
    ; move the lines
    sub.w   d1,d7
    subq.w  #1,d7               ; lines to move - 1
    move.w  d5,d0
    subi.w  #TOP,d0
    mulu    #160,d0
    movea.l bg_cur,a0
    lea     16(a0),a0
    adda.l  d0,a0               ; first line of the part
    move.w  d1,d0
    mulu    #160,d0
    tst.w   d2
    bmi.s   .back
    lea     0(a0,d0.l),a1       ; from further down
    move.w  d5,d4               ; and the lines' keys with them
    subi.w  #TOP,d4
    lsl.w   #2,d4
    movea.l lkey_cur,a5
    adda.w  d4,a5
    move.w  d1,d4
    lsl.w   #2,d4
    lea     0(a5,d4.w),a6
.fw:
    bsr.w   move_line
    move.l  (a6)+,(a5)+
    lea     160(a0),a0
    lea     160(a1),a1
    dbra    d7,.fw
    move.w  rg_s1,d0            ; new lines at the bottom
    move.w  d0,d6
    sub.w   rg_delta,d0
    bra.s   .new
.back:
    move.w  d6,d3               ; from the bottom up
    sub.w   d5,d3
    subq.w  #1,d3
    mulu    #160,d3
    adda.l  d3,a0               ; last line of the part
    movea.l a0,a1
    suba.l  d0,a1               ; from further up
    move.w  d6,d4               ; and the lines' keys with them
    subi.w  #TOP,d4
    lsl.w   #2,d4
    movea.l lkey_cur,a5
    adda.w  d4,a5
    move.w  d1,d4
    lsl.w   #2,d4
    movea.l a5,a6
    suba.w  d4,a6
.bw:
    bsr.w   move_line
    move.l  -(a6),-(a5)
    lea     -160(a0),a0
    lea     -160(a1),a1
    dbra    d7,.bw
    move.w  rg_s0,d0            ; new lines at the top
    move.w  d0,d6
    sub.w   rg_delta,d6
.new:                           ; draw NES lines d0..d6 of the part
    move.w  d0,d2
    move.w  rg_y,d5
    move.w  d5,-(sp)
    move.w  rg_y1,-(sp)
    move.w  d2,d1
    sub.w   d5,d1               ; lines from the part's top
    move.w  rg_v,d4
    move.w  d4,-(sp)
    bra.s   .adv
.al:
    bsr.w   inc_y               ; (uses d0)
.adv:
    dbra    d1,.al
    move.w  d4,rg_v
    move.w  d2,rg_y
    move.w  d6,rg_y1
    bsr.w   bg_region           ; bg_full is set: draws them
    move.w  (sp)+,rg_v          ; then the whole part for changed rows
    move.w  (sp)+,rg_y1
    move.w  (sp)+,rg_y
    move.w  rg_s0,d0            ; every line on show changed
    move.w  rg_s1,d1
    sub.w   d0,d1
    subq.w  #1,d1
    subi.w  #TOP,d0
    lea     linecopy,a0
    adda.w  d0,a0
.mk:
    st      (a0)
    st      200(a0)
    addq.l  #1,a0
    dbra    d1,.mk
    sf      bg_full
    st      any_dirty
    bra.w   bg_region

; region_h: the part moved sideways (d4 = new v, d3 = old v). When it moved
; a whole number of tiles with no fine x, and not up or down, the lines are
; moved (by bit-plane words for 16-pixel steps, by bytes with movep for
; odd tiles) and only the new tile columns are drawn. Lines known to be all
; colour 0 (lblank = 1) are not moved at all.
region_h:
    move.w  d4,d1
    eor.w   d3,d1
    andi.w  #$7BE0,d1           ; not up or down
    bne.w   bg_region
    move.w  d4,d5
    bsr.w   .hx
    move.w  d5,d1
    move.w  d3,d5
    bsr.w   .hx
    sub.w   d5,d1               ; pixels moved to the right
    moveq   #0,d0
    move.b  rg_fx,d0
    add.w   d0,d1
    move.b  rg_ofx,d0
    sub.w   d0,d1
    cmpi.w  #256,d1
    ble.s   .h1
    subi.w  #512,d1
.h1:
    cmpi.w  #-256,d1
    bge.s   .h2
    addi.w  #512,d1
.h2:
    sf      rg_pix
    move.b  rg_fx,d0
    cmp.b   rg_ofx,d0
    beq.s   .tiles
    ; fine x changed: the lines are moved by whole words, then shifted by
    ; the pixels left over (less than a word); the edge words the picture
    ; moved away from are drawn again
    st      rg_pix
    sf      rg_bym
    move.w  d1,d0
    ext.l   d0
    divs.w  #16,d0              ; words (towards 0), and the pixels left
    move.w  d0,rg_delta         ; (in words)
    swap    d0
    move.w  d0,rg_pdel          ; (in pixels, not 0: the fine x differs)
    swap    d0
    tst.w   d0
    bpl.s   .p0
    neg.w   d0
.p0:
    moveq   #16,d6
    sub.w   d0,d6
    lsl.w   #3,d6
    move.w  d6,rg_keep          ; bytes kept on each line by the word move
    addq.w  #1,d0
    add.w   d0,d0
    move.w  d0,rg_ncol          ; the words that get new pixels, as tiles
    moveq   #0,d6
    tst.w   d1
    bmi.s   .p1
    moveq   #32,d6              ; to the right: new pixels in the last words
    sub.w   d0,d6
.p1:
    move.w  d6,rg_col0
    bra.w   .hv
.tiles:
    moveq   #7,d0
    and.w   d1,d0
    bne.w   bg_region           ; not whole tiles
    asr.w   #3,d1               ; tiles moved (to the right: positive)
    beq.w   bg_region
    move.w  d1,d0
    bpl.s   .h3
    neg.w   d0
.h3:
    cmpi.w  #32,d0
    bcc.w   bg_region
    move.w  d0,rg_ncol          ; new tile columns
    moveq   #0,d6
    tst.w   d1
    bmi.s   .h5
    moveq   #32,d6
    sub.w   d0,d6
.h5:
    move.w  d6,rg_col0          ; the first of them
    sf      rg_bym
    btst    #0,d1
    beq.s   .hw
    tst.b   rg_fx
    bne.w   bg_region           ; (with fine x only whole words are moved)
    st      rg_bym              ; odd tiles: moved by bytes
    move.w  d1,rg_delta         ; (in tiles)
    bra.s   .hv
.hw:
    asr.w   #1,d1
    move.w  d1,rg_delta         ; (in words)
    lsr.w   #1,d0
    moveq   #16,d6
    sub.w   d0,d6
    lsl.w   #3,d6               ; bytes kept on each line
    move.w  d6,rg_keep
.hv:
    ; the visible lines of the part
    move.w  rg_y,d5
    cmpi.w  #TOP,d5
    bcc.s   .s0
    move.w  #TOP,d5
.s0:
    move.w  rg_y1,d6
    cmpi.w  #TOP+200,d6
    bls.s   .s1
    move.w  #TOP+200,d6
.s1:
    cmp.w   d5,d6
    bls.w   bg_region
    movem.w d5-d6,rg_s0
    move.w  rg_v,d4             ; v at the first visible line
    move.w  d5,d1
    sub.w   rg_y,d1
    bra.s   .adv
.al:
    bsr.w   inc_y
.adv:
    dbra    d1,.al
    move.w  d4,hs_v
    move.w  #$FFFF,rg_key
    move.w  d5,hs_y
.line:
    move.w  hs_y,d1
    cmp.w   rg_s1,d1
    bcc.w   .done
    subi.w  #TOP,d1
    lea     lblank,a0
    adda.w  d1,a0
    mulu    #160,d1
    movea.l bg_cur,a2
    lea     16(a2),a2
    adda.l  d1,a2
    move.b  (a0),d0             ; all colour 0: moving changes nothing
    beq.w   .unk
    subq.b  #1,d0
    beq.w   .moved
    cmpi.b  #1,d0               ; known not empty: look again now and then
    bne.s   .kn
    moveq   #0,d0
.kn:
    move.b  d0,(a0)
    bra.w   .mv
.unk:
    movea.l a2,a1               ; not known: look
    move.l  (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    or.l    (a1)+,d0
    beq.s   .emp
    move.b  #32,(a0)
    bra.w   .mv
.emp:
    move.b  #1,(a0)
    bra.w   .moved
.mv:
    lea     linecopy-lblank(a0),a1  ; the line changes: copy it to both screens
    st      (a1)
    st      200(a1)
    tst.b   rg_pix
    beq.s   .npx
    tst.w   rg_delta
    beq.w   .wdone              ; less than a word: only the shift
.npx:
    tst.b   rg_bym
    bne.w   .bytes
    ; move the line's words
    move.w  rg_delta,d0
    cmpi.w  #1,d0
    beq.s   .left1
    cmpi.w  #-1,d0
    beq.s   .right1
    move.w  rg_keep,d7
    lsr.w   #2,d7
    subq.w  #1,d7               ; longs - 1
    move.w  rg_delta,d0
    bmi.s   .right
    lsl.w   #3,d0
    lea     0(a2,d0.w),a1
    movea.l a2,a0
.fw:
    move.l  (a1)+,(a0)+
    dbra    d7,.fw
    bra.w   .wdone
.right:
    neg.w   d0
    lsl.w   #3,d0
    lea     128(a2),a0
    movea.l a0,a1
    suba.w  d0,a1
.bw:
    move.l  -(a1),-(a0)
    dbra    d7,.bw
    bra.w   .wdone
.left1:                         ; one word, the usual step: 3 x 40 bytes
    movem.l 8(a2),d0-d7/a3-a4
    movem.l d0-d7/a3-a4,(a2)
    movem.l 48(a2),d0-d7/a3-a4
    movem.l d0-d7/a3-a4,40(a2)
    movem.l 88(a2),d0-d7/a3-a4
    movem.l d0-d7/a3-a4,80(a2)
    bra.w   .wdone
.right1:
    movem.l 80(a2),d0-d7/a3-a4
    movem.l d0-d7/a3-a4,88(a2)
    movem.l 40(a2),d0-d7/a3-a4
    movem.l d0-d7/a3-a4,48(a2)
    movem.l (a2),d0-d7/a3-a4
    movem.l d0-d7/a3-a4,8(a2)
    bra.w   .wdone
.wdone:
    tst.b   rg_pix
    beq.w   .moved
    bsr.w   line_shift
    bra.w   .moved
.bytes:                         ; odd tiles: whole bytes, all 4 planes at once
    move.w  rg_delta,d0
    bmi.s   .bright
    move.w  d0,d1               ; left: column c from column c + t
    lsr.w   #1,d1
    lsl.w   #3,d1
    lea     1(a2,d1.w),a1       ; column t (odd)
    movea.l a2,a0               ; column 0
    moveq   #32,d7
    sub.w   d0,d7
    lsr.w   #1,d7               ; pairs (and one more)
    bra.s   .bl1
.bl:
    movep.l 0(a1),d1
    movep.l d1,0(a0)
    movep.l 7(a1),d1
    movep.l d1,1(a0)
    addq.l  #8,a0
    addq.l  #8,a1
.bl1:
    dbra    d7,.bl
    movep.l 0(a1),d1
    movep.l d1,0(a0)
    bra.w   .moved
.bright:
    neg.w   d0                  ; right: column c from column c - t
    moveq   #31,d1
    sub.w   d0,d1
    lsr.w   #1,d1
    lsl.w   #3,d1
    lea     0(a2,d1.w),a1       ; column 31 - t (even)
    lea     121(a2),a0          ; column 31
    moveq   #32,d7
    sub.w   d0,d7
    lsr.w   #1,d7
    bra.s   .br1
.br:
    movep.l 0(a1),d1
    movep.l d1,0(a0)
    movep.l -7(a1),d1
    movep.l d1,-1(a0)
    subq.l  #8,a0
    subq.l  #8,a1
.br1:
    dbra    d7,.br
    movep.l 0(a1),d1
    movep.l d1,0(a0)
.moved:
    move.w  hs_v,d4
    move.w  d4,d0
    andi.w  #$0FFF,d0
    cmp.w   rg_key,d0
    beq.s   .same
    move.w  d0,rg_key
    move.w  hs_y,kh_y
    bsr.w   row_khi
    movem.l a2,-(sp)
    move.w  rg_col0,d6
    move.w  rg_ncol,d7
    tst.b   rg_fx
    bne.s   .bsf
    subq.w  #1,d7               ; (with fine x one more tile)
.bsf:
    bsr.w   build_some
    movem.l (sp)+,a2
.same:
    move.w  hs_y,d0             ; the line's key
    subi.w  #TOP,d0
    lsl.w   #2,d0
    movea.l lkey_cur,a0
    move.l  rg_khi,d1
    move.w  hs_v,d1
    andi.w  #$73FF,d1
    move.l  d1,0(a0,d0.w)
    move.w  hs_v,d5
    rol.w   #4,d5
    andi.w  #7,d5               ; fine y
    tst.b   rg_fx
    beq.s   .nofx
    bsr.w   line_fxr
    bra.s   .fxd
.nofx:
    move.w  rg_col0,d6
    move.w  rg_ncol,d7
    subq.w  #1,d7
    bsr.w   line_cols
.fxd:
    move.w  hs_y,d1             ; an empty line: still empty with the new columns?
    subi.w  #TOP,d1
    lea     lblank,a0
    adda.w  d1,a0
    cmpi.b  #1,(a0)
    bne.s   .nc
    move.w  rg_col0,d1
    move.w  rg_ncol,d2
    subq.w  #1,d2
.ck:
    move.w  d1,d0
    lsr.w   #1,d0
    lsl.w   #3,d0
    btst    #0,d1
    beq.s   .ce
    addq.w  #1,d0
.ce:
    lea     0(a2,d0.w),a1
    movep.l 0(a1),d0            ; (movep sets no flags)
    tst.l   d0
    bne.s   .cz
    addq.w  #1,d1
    dbra    d2,.ck
    bra.s   .nc
.cz:
    sf      (a0)                ; not any more
    lea     linecopy-lblank(a0),a1
    st      (a1)
    st      200(a1)
.nc:
    move.w  hs_v,d4
    bsr.w   inc_y
    move.w  d4,hs_v
    addq.w  #1,hs_y
    bra.w   .line
.done:
    sf      bg_full
    st      any_dirty
    bra.w   bg_region           ; and rows that changed
.hx:                            ; d5 = v -> d5 = x in the 512-pixel picture
    move.w  d5,-(sp)
    andi.w  #$1F,d5
    lsl.w   #3,d5
    btst    #2,(sp)             ; bit 10 of v
    beq.s   .hx1
    addi.w  #256,d5
.hx1:
    addq.l  #2,sp
    rts

; line_cols: tiles d6.. (d7 + 1 of them) of the line in tiles, no fine x.
; a2 = the line in bgbuf, d5 = fine y
line_cols:
    lea     tiles,a3
    move.w  d6,d0
    mulu    #6,d0
    adda.w  d0,a3
.t:
    move.l  (a3)+,a0
    move.b  (a3)+,d2
    move.b  (a3)+,d3
    move.b  0(a0,d5.w),d0
    move.b  8(a0,d5.w),d1
    move.w  d6,d4
    lsr.w   #1,d4
    lsl.w   #3,d4
    btst    #0,d6
    beq.s   .e
    addq.w  #1,d4
.e:
    lea     0(a2,d4.w),a4
    move.b  d0,(a4)
    move.b  d1,2(a4)
    or.b    d1,d0
    move.b  d0,d1
    and.b   d2,d1
    move.b  d1,4(a4)
    and.b   d3,d0
    move.b  d0,6(a4)
    addq.w  #1,d6
    dbra    d7,.t
    rts

; move_line: 128 bytes from a1 to a0 (the NES part of a line)
move_line:
    movem.l d0-d6/a2-a4,-(sp)
    movem.l (a1),d0-d6/a2
    movem.l d0-d6/a2,(a0)
    movem.l 32(a1),d0-d6/a2
    movem.l d0-d6/a2,32(a0)
    movem.l 64(a1),d0-d6/a2
    movem.l d0-d6/a2,64(a0)
    movem.l 96(a1),d0-d6/a2
    movem.l d0-d6/a2,96(a0)
    movem.l (sp)+,d0-d6/a2-a4
    rts

; vpos: d4.w = v -> d0.w = its line in the 480-line picture of two
; nametables one above the other, or -1 in the attribute rows. Uses d1.
vpos:
    move.w  d4,d0
    lsr.w   #5,d0
    andi.w  #31,d0
    cmpi.w  #30,d0
    bcc.s   .bad
    lsl.w   #3,d0
    move.w  d4,d1
    rol.w   #4,d1
    andi.w  #7,d1
    add.w   d1,d0
    btst    #11,d4
    beq.s   .r
    addi.w  #240,d0
.r:
    rts
.bad:
    moveq   #-1,d0
    rts

; forget_keys: no line of bgbuf is known to show anything
forget_keys:
    lea     lkey,a0
    move.w  #{200 * self.copies - 1},d1
    moveq   #-1,d0
.f:
    move.l  d0,(a0)+
    dbra    d1,.f
{forget_images}forget_blank:                   ; no line known to be empty (lblank; no registers)
    move.l  a0,-(sp)
    lea     lblank+200,a0
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    clr.l   -(a0)
    movea.l (sp)+,a0
    rts

; row_khi: d4 = v -> rg_khi, the high word of the keys of its tile row's
; lines: the pages its nametable and the next one are in (when any of the
; next one is on show), fine x, pattern table. A line's key is that with v & $73FF in the low word; lkey holds
; the key of what every line of bgbuf shows (-1: not known).
row_khi:
    move.w  d4,d0
    rol.w   #6,d0
    andi.w  #3,d0
    add.w   d0,d0
    lea     nt_map,a0
    move.w  0(a0,d0.w),d1
    eori.w  #2,d0
    move.w  0(a0,d0.w),d2
    lsr.w   #8,d1
    lsr.w   #2,d1               ; page 0-3
    lsr.w   #8,d2               ; page * 4
    moveq   #31,d0              ; the next one only if it is on show
    and.w   d4,d0
    or.b    rg_fx,d0
    beq.s   .one
    or.w    d2,d1
.one:
    moveq   #0,d0
    move.b  rg_fx,d0
    lsl.w   #4,d0
    or.w    d0,d1
    moveq   #$10,d0
    and.b   rg_ctrl,d0
    lsl.w   #3,d0
    or.w    d0,d1
@@KHI_LAT@@    swap    d1
    clr.w   d1
    move.l  d1,rg_khi
    rts

; clear_bg: the NES part of the background picture to colour 0
clear_bg:
    bsr.w   forget_keys
    movea.l bg_cur,a0
    lea     16(a0),a0
    move.w  #199,d1
    moveq   #0,d0
.lp:
    moveq   #31,d2
.c:
    move.l  d0,(a0)+
    dbra    d2,.c
    lea     32(a0),a0
    dbra    d1,.lp
    lea     linecopy,a0
    move.w  #99,d1
    moveq   #-1,d0
.m:
    move.l  d0,(a0)+
    dbra    d1,.m
    rts

; restore_spots: the background back where sprites were drawn on this
; screen, for the sprites that are not staying as they are
restore_spots:
    move.l  sp_plist,a1
    movea.l bg_cur,a0
    move.l  scr_back,a2
    move.w  (a1),d1
    lea     4(a1),a1
    bra.w   .in
.lp:
    tst.l   16(a1)              ; matched: stays
    bne.s   .nx
    move.w  8(a1),d0            ; group A
    move.w  6(a1),d2            ; rows - 1
    move.w  10(a1),d3           ; group B, or -1
    bmi.s   .one
.two:
    move.l  0(a0,d0.w),0(a2,d0.w)
    move.l  4(a0,d0.w),4(a2,d0.w)
    move.l  0(a0,d3.w),0(a2,d3.w)
    move.l  4(a0,d3.w),4(a2,d3.w)
    addi.w  #160,d0
    addi.w  #160,d3
    dbra    d2,.two
    bra.s   .nx
.one:
    move.l  0(a0,d0.w),0(a2,d0.w)
    move.l  4(a0,d0.w),4(a2,d0.w)
    addi.w  #160,d0
    dbra    d2,.one
.nx:
    lea     SPE(a1),a1
.in:
    dbra    d1,.lp
    rts

; sprite_plan: which sprites can stay on this screen as they are. A list
; entry (SPE bytes): +0 OAM bytes (y, tile, attributes, x), +4 first ST
; line, +6 rows - 1, +8 group A, +10 group B (or -1), +12 OAM address,
; +16 matching entry in the other list (0: none), +20 the 8-line bands it
; covers (a bit each), +24 next entry in its hash bucket.
; A sprite stays when the same four OAM bytes were drawn on this screen
; last time, the colours, size and patterns are the same, and nothing
; changes on any of its lines (sprites going or coming, background).
sprite_plan:
    lea     plist0,a3
    tst.b   back_idx
    beq.s   .b0
    lea     plist1,a3
.b0:
    move.l  a3,sp_pvar
    move.l  (a3),a4
    move.l  a4,sp_plist
    move.l  clist,a5
    ; this frame's visible sprites, in drawing order (63 first)
    lea     4(a5),a1
    lea     oam+252,a0
    moveq   #0,d6
    moveq   #8,d5
    btst    #4,top_mask
    beq.w   .built
    btst    #5,top_ctrl
    beq.s   .h8
    moveq   #16,d5
.h8:
    moveq   #63,d7
.cl:
    moveq   #0,d0
    move.b  (a0),d0
    addq.w  #1,d0
    cmpi.w  #240,d0
    bcc.s   .cn
    move.w  #TOP,d1
    sub.w   d0,d1
    bpl.s   .r0
    moveq   #0,d1
.r0:
    move.w  #TOP+200,d2
    sub.w   d0,d2
    cmp.w   d5,d2
    ble.s   .r1
    move.w  d5,d2
.r1:
    sub.w   d1,d2
    ble.s   .cn
    subq.w  #1,d2
    add.w   d1,d0
    subi.w  #TOP,d0
    move.l  (a0),(a1)+
    move.w  d0,(a1)+
    move.w  d2,(a1)+
    clr.l   (a1)+
    move.l  a0,(a1)+
    clr.l   (a1)+
    move.w  d0,d3               ; the 8-line bands it covers, as bits
    add.w   d2,d3
    lsr.w   #3,d3
    moveq   #2,d4
    lsl.l   d3,d4
    subq.l  #1,d4
    move.w  d0,d3
    lsr.w   #3,d3
    moveq   #-1,d1
    lsl.l   d3,d1
    and.l   d1,d4
    move.l  d4,(a1)+
    clr.l   (a1)+
    addq.w  #1,d6
.cn:
    subq.l  #4,a0
    dbra    d7,.cl
.built:
    move.w  d6,(a5)
    ; colours, size, patterns: the same as when this screen was drawn?
    lea     cursig,a0
    lea     spr_sel,a1
    moveq   #11,d0
.sg:
    move.l  (a1)+,(a0)+
    dbra    d0,.sg
    moveq   #$38,d0
    and.b   top_ctrl,d0
    swap    d0
    move.w  chr_gen,d0
    move.l  d0,(a0)
    lea     sig0,a2
    tst.b   back_idx
    beq.s   .g0
    lea     sig1,a2
.g0:
    lea     cursig,a0
    moveq   #12,d0
    sf      sp_global
.gc:
    move.l  (a0)+,d1
    cmp.l   (a2)+,d1
    beq.s   .gs
    st      sp_global
.gs:
    dbra    d0,.gc
    tst.b   sp_global
    beq.s   .gk
    lea     cursig,a0
    lea     -52(a2),a2
    moveq   #12,d0
.gcp:
    move.l  (a0)+,(a2)+
    dbra    d0,.gcp
.gk:
    ; bands that change anyway: background lines copied to this screen
    lea     linecopy,a0
    tst.b   back_idx
    beq.s   .l0
    lea     200(a0),a0
.l0:
    moveq   #0,d2
    moveq   #0,d3               ; band bit
    moveq   #24,d0
.lc:
    move.l  (a0)+,d1
    or.l    (a0)+,d1
    beq.s   .ln
    bset    d3,d2
.ln:
    addq.w  #1,d3
    dbra    d0,.lc
    move.l  d2,sp_marked
    ; the old list: nothing matched yet
    move.w  (a4),d1
    lea     4(a4),a0
    bra.s   .pc
.pz:
    clr.l   16(a0)
    lea     SPE(a0),a0
.pc:
    dbra    d1,.pz
    ; match by OAM bytes, through a 64-way hash of the old list
    tst.b   sp_global
    bne.w   .nomatch
    lea     sp_hash,a1
    moveq   #15,d0
.hc:
    clr.l   (a1)+
    clr.l   (a1)+
    clr.l   (a1)+
    clr.l   (a1)+
    dbra    d0,.hc
    lea     sp_hash,a1
    move.w  (a4),d7
    lea     4(a4),a0
    bra.s   .hi
.hl:
    bsr.s   .hash
    move.l  0(a1,d1.w),24(a0)   ; chain
    move.l  a0,0(a1,d1.w)
    lea     SPE(a0),a0
.hi:
    dbra    d7,.hl
    move.w  (a5),d7
    lea     4(a5),a0
    bra.s   .mi
.ml:
    bsr.s   .hash
    move.l  0(a1,d1.w),d2
.mk:
    beq.s   .mdone
    move.l  d2,a2
    tst.l   16(a2)
    bne.s   .mn
    move.l  (a2),d0
    cmp.l   (a0),d0
    bne.s   .mn
    move.l  a2,16(a0)
    move.l  a0,16(a2)
    move.l  8(a2),8(a0)         ; its rectangle on this screen
    bra.s   .mdone
.mn:
    move.l  24(a2),d2
    bra.s   .mk
.mdone:
    lea     SPE(a0),a0
.mi:
    dbra    d7,.ml
    bra.s   .nomatch
.hash:                          ; a0 = entry -> d1.w = bucket offset
    move.l  (a0),d0
    move.l  d0,d1
    swap    d1
    add.w   d0,d1
    move.w  d1,d0
    lsr.w   #8,d0
    add.b   d0,d1
    andi.w  #63,d1
    lsl.w   #2,d1
    rts
.nomatch:
    ; mark the bands of sprites going (old list) and coming (new list)
    move.l  a4,a0
    bsr.s   .markun
    move.l  a5,a0
    bsr.s   .markun
    ; a matched sprite in a marked band is drawn again; repeat until settled
.again:
    sf      sp_chg
    move.w  (a5),d7
    lea     4(a5),a0
    move.l  sp_marked,d3
    bra.s   .ti
.tl:
    move.l  16(a0),d0
    beq.s   .tn
    move.l  20(a0),d1
    and.l   d3,d1
    beq.s   .tn
    move.l  d0,a2
    clr.l   16(a2)
    clr.l   16(a0)
    or.l    20(a0),d3
    st      sp_chg
.tn:
    lea     SPE(a0),a0
.ti:
    dbra    d7,.tl
    move.l  d3,sp_marked
    tst.b   sp_chg
    bne.s   .again
    rts
.markun:                        ; a0 = list: mark the bands of entries not matched
    move.l  sp_marked,d3
    move.w  (a0),d7
    lea     4(a0),a0
    bra.s   .ui
.ul:
    tst.l   16(a0)
    bne.s   .un
    or.l    20(a0),d3
.un:
    lea     SPE(a0),a0
.ui:
    dbra    d7,.ul
    move.l  d3,sp_marked
    rts

; copy_lines: lines of the background that changed since this screen was shown
copy_lines:
    lea     linecopy,a1
    tst.b   back_idx
    beq.s   .s0
    lea     200(a1),a1
.s0:
    movea.l bg_cur,a0
    lea     16(a0),a0
    move.l  scr_back,a2
    lea     16(a2),a2
    move.w  #199,d7
.lp:
    tst.b   (a1)+
    beq.s   .next
    clr.b   -1(a1)
    move.l  a0,a3
    move.l  a2,a4
    movem.l (a3)+,d0-d6/a5
    movem.l d0-d6/a5,(a4)
    movem.l (a3)+,d0-d6/a5
    movem.l d0-d6/a5,32(a4)
    movem.l (a3)+,d0-d6/a5
    movem.l d0-d6/a5,64(a4)
    movem.l (a3)+,d0-d6/a5
    movem.l d0-d6/a5,96(a4)
.next:
    lea     160(a0),a0
    lea     160(a2),a2
    dbra    d7,.lp
    rts

; inc_y: d4.w = v, moved down one line as the PPU does. Uses d0.
inc_y:
    move.w  d4,d0
    andi.w  #$7000,d0
    cmpi.w  #$7000,d0
    beq.s   .cy
    addi.w  #$1000,d4
    rts
.cy:
    andi.w  #$0FFF,d4
    move.w  d4,d0
    andi.w  #$03E0,d0
    cmpi.w  #$03A0,d0           ; coarse y 29: into the other nametable
    beq.s   .wrap
    cmpi.w  #$03E0,d0           ; 31: wraps in the same one
    beq.s   .w31
    addi.w  #$20,d4
    rts
.wrap:
    andi.w  #$7C1F,d4
    eori.w  #$0800,d4
    rts
.w31:
    andi.w  #$7C1F,d4
    rts

; bg_region: NES lines rg_y..rg_y1-1 starting with v = rg_v, fine x rg_fx,
; pattern table from rg_ctrl
bg_region:
    tst.b   bg_full             ; nothing changed: nothing to do
    bne.s   .work
    tst.b   any_dirty
    beq.w   .done
.work:
    move.w  #$FFFF,rg_key
    move.w  rg_v,d4
    move.w  rg_y,d1
.skip:                          ; lines above the ST screen
    cmpi.w  #TOP,d1
    bcc.s   .vis
    cmp.w   rg_y1,d1
    bcc.w   .done
    bsr.w   inc_y
    addq.w  #1,d1
    bra.s   .skip
.vis:
    move.w  rg_y1,d0
    cmpi.w  #TOP+200,d0
    bls.s   .lim
    move.w  #TOP+200,rg_y1
.lim:
    move.w  d4,rg_v
    move.w  d1,rg_y
.line:
    move.w  rg_y,d1
    cmp.w   rg_y1,d1
    bcc.w   .done
    move.w  rg_v,d4
    move.w  d4,d0
    andi.w  #$0FFF,d0
    cmp.w   rg_key,d0
    beq.w   .known
    move.w  d0,rg_key           ; a new tile row
    sf      rg_built
    move.w  rg_y,kh_y
    bsr.w   row_khi
    moveq   #0,d1               ; its tiles written this frame, on show
    move.w  d4,d0
    lsr.w   #5,d0
    andi.w  #31,d0
    cmpi.w  #30,d0
    bcc.s   .mask
    lsl.w   #2,d0               ; row * 4
    move.w  d4,d2
    lsr.w   #8,d2
    lsr.w   #1,d2
    andi.w  #6,d2
    lea     nt_map,a0
    lea     rowdirty,a1
    move.w  0(a0,d2.w),d3       ; this nametable: columns coarse x..31
    lsr.w   #3,d3
    add.w   d0,d3
    move.l  0(a1,d3.w),d1
    moveq   #31,d3
    and.w   d4,d3
    lsr.l   d3,d1               ; bit n: tile n on the line
    eori.w  #2,d2               ; the next one: columns 0..coarse x - 1
    move.w  0(a0,d2.w),d2
    lsr.w   #3,d2
    add.w   d0,d2
    move.l  0(a1,d2.w),d0
    moveq   #0,d5
    tst.b   rg_fx
    beq.s   .fx0
    btst    d3,d0               ; fine x: 33 tiles, the last one too
    sne     d5
.fx0:
    neg.w   d3
    addi.w  #32,d3
    lsl.l   d3,d0               ; (by 32: nothing)
    or.l    d0,d1
    tst.b   rg_fx
    beq.s   .mask
    move.l  d1,d0               ; fine x: screen column n shows tiles n and n + 1
    lsr.l   #1,d0
    or.l    d0,d1
    tst.b   d5
    beq.s   .mask
    bset    #31,d1
.mask:
    move.l  d1,rg_cmask
    bne.s   .known
    tst.b   bg_full
    bne.s   .known
    move.w  d4,d0               ; nothing to do: skip the rest of the row
    rol.w   #4,d0
    andi.w  #7,d0
    moveq   #8,d2
    sub.w   d0,d2               ; lines left in the row
    move.w  rg_y1,d3
    sub.w   rg_y,d3
    cmp.w   d3,d2
    bcc.w   .done               ; the region ends first
    add.w   d2,rg_y
    ori.w   #$7000,d4
    bsr.w   inc_y
    move.w  d4,rg_v
    bra.w   .line
.known:                         ; does the line already show this?
    move.w  rg_y,d1
    subi.w  #TOP,d1
    move.w  d1,d2
    lsl.w   #2,d2
    movea.l lkey_cur,a0
    adda.w  d2,a0
    move.l  rg_khi,d3
    move.w  rg_v,d0
    andi.w  #$73FF,d0
    move.w  d0,d3
    cmp.l   (a0),d3
    beq.s   .part
    move.l  d3,(a0)             ; no: all of it
    moveq   #-1,d3
    bra.s   .draw
.part:
    move.l  rg_cmask,d3         ; yes: only the tiles written
    beq.w   .next
.draw:
    move.l  d3,rg_lmask
    tst.b   rg_built
    bne.s   .bt
    st      rg_built
    move.w  d1,-(sp)
    move.w  rg_v,d4
    bsr.w   build_tiles
    move.w  (sp)+,d1
.bt:
    lea     lblank,a0
    sf      0(a0,d1.w)
    lea     linecopy,a0
    st      0(a0,d1.w)
    lea     200(a0),a0
    st      0(a0,d1.w)
    mulu    #160,d1
    movea.l bg_cur,a2
    lea     16(a2),a2
    adda.l  d1,a2
    move.w  rg_v,d5
    rol.w   #4,d5
    andi.w  #7,d5               ; fine y
    tst.b   rg_fx
    bne.s   .fx
    move.l  rg_lmask,d3
    addq.l  #1,d3
    bne.s   .cols
    bsr.w   line_fx0
    bra.s   .next
.cols:                          ; some tiles only
    move.l  rg_lmask,d3
    moveq   #0,d6
.cl:
    lsr.l   #1,d3
    bcc.s   .cn
    movem.l d3/d6,-(sp)
    moveq   #0,d7
    bsr.w   line_cols
    movem.l (sp)+,d3/d6
.cn:
    addq.w  #1,d6
    tst.l   d3
    bne.s   .cl
    bra.s   .next
.fx:                            ; fine x: the words with changed columns
    move.l  rg_lmask,d3
    addq.l  #1,d3
    beq.s   .fxall
    move.l  rg_lmask,d3
    moveq   #0,d6
.fw:
    moveq   #3,d0
    and.l   d3,d0
    beq.s   .fsk
    move.w  d6,rg_col0          ; a run of words
    moveq   #0,d7
.frn:
    addq.w  #2,d7
    addq.w  #2,d6
    lsr.l   #2,d3
    moveq   #3,d0
    and.l   d3,d0
    bne.s   .frn
    move.w  d7,rg_ncol
    movem.l d3/d5-d6,-(sp)
    bsr.w   line_fxr
    movem.l (sp)+,d3/d5-d6
    bra.s   .fck
.fsk:
    lsr.l   #2,d3
    addq.w  #2,d6
.fck:
    tst.l   d3
    bne.s   .fw
    bra.s   .next
.fxall:
    bsr.w   line_fx
.next:
    move.w  rg_v,d4
    bsr.w   inc_y
    move.w  d4,rg_v
    addq.w  #1,rg_y
    bra.w   .line
.done:
    rts

; build_tiles: the 33 tiles of the row v (d4) points at, as
; (pattern address, plane 2 mask, plane 3 mask)
build_tiles:
    moveq   #0,d6
    moveq   #32,d7
; build_some: tiles d6.. (d7 + 1 of them) of the line v = d4
build_some:
    lea     tiles,a3
    move.w  d6,d0
    mulu    #6,d0
    adda.w  d0,a3
    lea     nt_map,a1
    lea     ntram,a4
@@BS_BASE@@
    move.w  d4,d0
    lsr.w   #5,d0
    andi.w  #31,d0              ; coarse y
    moveq   #31,d1
    and.w   d4,d1               ; coarse x
    move.w  d4,d2
    lsr.w   #8,d2
    lsr.w   #2,d2
    andi.w  #3,d2               ; nametable
    add.w   d6,d1
    cmpi.w  #32,d1
    bcs.s   .x
    subi.w  #32,d1
    eori.w  #1,d2
.x:
    cmpi.w  #30,d0
    bcc.w   .blank
    move.w  d0,d3
    lsl.w   #5,d3               ; cy*32
    move.w  d0,d5
    lsr.w   #2,d5
    lsl.w   #3,d5
    addi.w  #$3C0,d5            ; attribute row
    move.w  d0,d6
    andi.w  #2,d6
    add.w   d6,d6               ; attribute shift, y part
    lea     pmask,a6
.lp:
    move.w  d2,d0
    add.w   d0,d0
    move.w  0(a1,d0.w),d0
    lea     0(a4,d0.w),a0       ; this nametable
    move.w  d3,d0
    add.w   d1,d0
    moveq   #0,d4
    move.b  0(a0,d0.w),d4       ; tile
@@BS_TILE@@
    move.l  a5,(a3)+
    move.w  d1,d0
    lsr.w   #2,d0
    add.w   d5,d0
    move.b  0(a0,d0.w),d4       ; attribute byte
    move.w  d1,d0
    andi.w  #2,d0
    or.w    d6,d0
    lsr.b   d0,d4
    andi.w  #3,d4
    add.w   d4,d4
    move.w  0(a6,d4.w),(a3)+
    addq.w  #1,d1
    cmpi.w  #32,d1
    bne.s   .n
    moveq   #0,d1
    eori.w  #1,d2
.n:
    dbra    d7,.lp
    rts
.blank:                         ; rows 30 and 31 (attribute bytes): tile 0
    move.l  @@BS_BLANK@@,(a3)+
    clr.w   (a3)+
    dbra    d7,.blank
    rts

; line_fx0: one line with no fine x scroll. a2 = screen, d5 = fine y
line_fx0:
    lea     tiles,a3
    moveq   #15,d7
.t:
    move.l  (a3)+,a0
    move.b  (a3)+,d2
    move.b  (a3)+,d3
    move.b  0(a0,d5.w),d0
    move.b  8(a0,d5.w),d1
    move.b  d0,(a2)
    move.b  d1,2(a2)
    or.b    d1,d0
    move.b  d0,d1
    and.b   d2,d1
    move.b  d1,4(a2)
    and.b   d3,d0
    move.b  d0,6(a2)
    move.l  (a3)+,a0
    move.b  (a3)+,d2
    move.b  (a3)+,d3
    move.b  0(a0,d5.w),d0
    move.b  8(a0,d5.w),d1
    move.b  d0,1(a2)
    move.b  d1,3(a2)
    or.b    d1,d0
    move.b  d0,d1
    and.b   d2,d1
    move.b  d1,5(a2)
    and.b   d3,d0
    move.b  d0,7(a2)
    addq.l  #8,a2
    dbra    d7,.t
    rts

; line_fx: one line with fine x scroll rg_fx. a2 = screen, d5 = fine y
line_fx:
    lea     tiles,a3
    lea     linebuf,a1
    moveq   #32,d7
.bld:                             ; 33 tiles as longs: planes 0-3
    move.l  (a3)+,a0
    move.b  (a3)+,d2
    move.b  (a3)+,d3
    move.b  0(a0,d5.w),d0
    move.b  8(a0,d5.w),d1
    move.b  d0,d4
    lsl.w   #8,d4
    move.b  d1,d4
    swap    d4
    or.b    d1,d0
    and.b   d0,d2
    and.b   d0,d3
    move.b  d2,d4
    lsl.w   #8,d4
    move.b  d3,d4
    move.l  d4,(a1)+
    dbra    d7,.bld
    moveq   #0,d6
    move.b  rg_fx,d6
    moveq   #8,d7
    sub.w   d6,d7
    move.w  d6,d0
    lsl.w   #2,d0
    lea     bg_m1,a0
    move.l  0(a0,d0.w),d3
    lea     bg_m2,a0
    move.l  0(a0,d0.w),d4
    lea     linebuf,a1
    move.l  (a1)+,d0
    moveq   #15,d5
.o:
    move.l  (a1)+,d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    movep.l d2,0(a2)
    move.l  (a1)+,d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    movep.l d2,1(a2)
    addq.l  #8,a2
    dbra    d5,.o
    rts

; line_shift: the line at a2 shifted by rg_pdel pixels (-15..15; positive:
; the picture moves left, as when the scroll goes right). The edge word the
; picture moved away from is left for the caller to draw. Up to 3 pixels a
; chain of 1-bit memory shifts (about 1K cycles a pixel), else every long
; (two bit planes) shifted with masks (about 3.4K). Keeps a2.
line_shift:
    move.w  rg_pdel,d6
    bmi.w   .right
    cmpi.w  #3,d6
    bhi.w   .lm
    subq.w  #1,d6
.l1:
    lsl.w   120(a2)
    roxl.w  112(a2)
    roxl.w  104(a2)
    roxl.w  96(a2)
    roxl.w  88(a2)
    roxl.w  80(a2)
    roxl.w  72(a2)
    roxl.w  64(a2)
    roxl.w  56(a2)
    roxl.w  48(a2)
    roxl.w  40(a2)
    roxl.w  32(a2)
    roxl.w  24(a2)
    roxl.w  16(a2)
    roxl.w  8(a2)
    roxl.w  (a2)
    lsl.w   122(a2)
    roxl.w  114(a2)
    roxl.w  106(a2)
    roxl.w  98(a2)
    roxl.w  90(a2)
    roxl.w  82(a2)
    roxl.w  74(a2)
    roxl.w  66(a2)
    roxl.w  58(a2)
    roxl.w  50(a2)
    roxl.w  42(a2)
    roxl.w  34(a2)
    roxl.w  26(a2)
    roxl.w  18(a2)
    roxl.w  10(a2)
    roxl.w  2(a2)
    lsl.w   124(a2)
    roxl.w  116(a2)
    roxl.w  108(a2)
    roxl.w  100(a2)
    roxl.w  92(a2)
    roxl.w  84(a2)
    roxl.w  76(a2)
    roxl.w  68(a2)
    roxl.w  60(a2)
    roxl.w  52(a2)
    roxl.w  44(a2)
    roxl.w  36(a2)
    roxl.w  28(a2)
    roxl.w  20(a2)
    roxl.w  12(a2)
    roxl.w  4(a2)
    lsl.w   126(a2)
    roxl.w  118(a2)
    roxl.w  110(a2)
    roxl.w  102(a2)
    roxl.w  94(a2)
    roxl.w  86(a2)
    roxl.w  78(a2)
    roxl.w  70(a2)
    roxl.w  62(a2)
    roxl.w  54(a2)
    roxl.w  46(a2)
    roxl.w  38(a2)
    roxl.w  30(a2)
    roxl.w  22(a2)
    roxl.w  14(a2)
    roxl.w  6(a2)
    dbra    d6,.l1
    rts
.lm:
    moveq   #16,d7
    sub.w   d6,d7
    moveq   #-1,d3              ; d3: per word, the high 16 - n bits
    lsl.w   d6,d3
    move.w  d3,d0
    swap    d3
    move.w  d0,d3
    move.l  d3,d4
    not.l   d4                  ; d4: the low n bits
    move.l  0(a2),d0
    move.l  8(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,(a2)
    move.l  16(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,8(a2)
    move.l  24(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,16(a2)
    move.l  32(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,24(a2)
    move.l  40(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,32(a2)
    move.l  48(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,40(a2)
    move.l  56(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,48(a2)
    move.l  64(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,56(a2)
    move.l  72(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,64(a2)
    move.l  80(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,72(a2)
    move.l  88(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,80(a2)
    move.l  96(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,88(a2)
    move.l  104(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,96(a2)
    move.l  112(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,104(a2)
    move.l  120(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,112(a2)
    move.l  4(a2),d0
    move.l  12(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,4(a2)
    move.l  20(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,12(a2)
    move.l  28(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,20(a2)
    move.l  36(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,28(a2)
    move.l  44(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,36(a2)
    move.l  52(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,44(a2)
    move.l  60(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,52(a2)
    move.l  68(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,60(a2)
    move.l  76(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,68(a2)
    move.l  84(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,76(a2)
    move.l  92(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,84(a2)
    move.l  100(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,92(a2)
    move.l  108(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,100(a2)
    move.l  116(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,108(a2)
    move.l  124(a2),d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    move.l  d2,116(a2)
    rts
.right:
    neg.w   d6
    cmpi.w  #3,d6
    bhi.w   .rm
    subq.w  #1,d6
.r1:
    lsr.w   (a2)
    roxr.w  8(a2)
    roxr.w  16(a2)
    roxr.w  24(a2)
    roxr.w  32(a2)
    roxr.w  40(a2)
    roxr.w  48(a2)
    roxr.w  56(a2)
    roxr.w  64(a2)
    roxr.w  72(a2)
    roxr.w  80(a2)
    roxr.w  88(a2)
    roxr.w  96(a2)
    roxr.w  104(a2)
    roxr.w  112(a2)
    roxr.w  120(a2)
    lsr.w   2(a2)
    roxr.w  10(a2)
    roxr.w  18(a2)
    roxr.w  26(a2)
    roxr.w  34(a2)
    roxr.w  42(a2)
    roxr.w  50(a2)
    roxr.w  58(a2)
    roxr.w  66(a2)
    roxr.w  74(a2)
    roxr.w  82(a2)
    roxr.w  90(a2)
    roxr.w  98(a2)
    roxr.w  106(a2)
    roxr.w  114(a2)
    roxr.w  122(a2)
    lsr.w   4(a2)
    roxr.w  12(a2)
    roxr.w  20(a2)
    roxr.w  28(a2)
    roxr.w  36(a2)
    roxr.w  44(a2)
    roxr.w  52(a2)
    roxr.w  60(a2)
    roxr.w  68(a2)
    roxr.w  76(a2)
    roxr.w  84(a2)
    roxr.w  92(a2)
    roxr.w  100(a2)
    roxr.w  108(a2)
    roxr.w  116(a2)
    roxr.w  124(a2)
    lsr.w   6(a2)
    roxr.w  14(a2)
    roxr.w  22(a2)
    roxr.w  30(a2)
    roxr.w  38(a2)
    roxr.w  46(a2)
    roxr.w  54(a2)
    roxr.w  62(a2)
    roxr.w  70(a2)
    roxr.w  78(a2)
    roxr.w  86(a2)
    roxr.w  94(a2)
    roxr.w  102(a2)
    roxr.w  110(a2)
    roxr.w  118(a2)
    roxr.w  126(a2)
    dbra    d6,.r1
    rts
.rm:
    moveq   #16,d7
    sub.w   d6,d7
    move.l  #$FFFFFFFF,d4       ; d4: per word, the low 16 - n bits
    lsr.w   d6,d4
    move.w  d4,d0
    swap    d4
    move.w  d0,d4
    move.l  d4,d3
    not.l   d3                  ; d3: the high n bits
    move.l  120(a2),d0
    move.l  112(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,120(a2)
    move.l  104(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,112(a2)
    move.l  96(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,104(a2)
    move.l  88(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,96(a2)
    move.l  80(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,88(a2)
    move.l  72(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,80(a2)
    move.l  64(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,72(a2)
    move.l  56(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,64(a2)
    move.l  48(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,56(a2)
    move.l  40(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,48(a2)
    move.l  32(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,40(a2)
    move.l  24(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,32(a2)
    move.l  16(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,24(a2)
    move.l  8(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,16(a2)
    move.l  (a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,8(a2)
    move.l  124(a2),d0
    move.l  116(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,124(a2)
    move.l  108(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,116(a2)
    move.l  100(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,108(a2)
    move.l  92(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,100(a2)
    move.l  84(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,92(a2)
    move.l  76(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,84(a2)
    move.l  68(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,76(a2)
    move.l  60(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,68(a2)
    move.l  52(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,60(a2)
    move.l  44(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,52(a2)
    move.l  36(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,44(a2)
    move.l  28(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,36(a2)
    move.l  20(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,28(a2)
    move.l  12(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,20(a2)
    move.l  4(a2),d1
    move.l  d0,d2
    lsr.l   d6,d2
    and.l   d4,d2
    move.l  d1,d0
    lsl.l   d7,d1
    and.l   d3,d1
    or.l    d1,d2
    move.l  d2,12(a2)
    rts

; line_fxr: the tile columns rg_col0.. (rg_ncol of them, an even number from
; an even column) of a line with fine x rg_fx. a2 = the line in bgbuf, d5 =
; fine y; the tiles col0 .. col0 + ncol are in tiles.
line_fxr:
    move.l  a2,-(sp)
    lea     tiles,a3
    move.w  rg_col0,d0
    mulu    #6,d0
    adda.w  d0,a3
    lea     linebuf,a1
    move.w  rg_ncol,d7          ; (one more tile than columns)
.bld:
    move.l  (a3)+,a0
    move.b  (a3)+,d2
    move.b  (a3)+,d3
    move.b  0(a0,d5.w),d0
    move.b  8(a0,d5.w),d1
    move.b  d0,d4
    lsl.w   #8,d4
    move.b  d1,d4
    swap    d4
    or.b    d1,d0
    and.b   d0,d2
    and.b   d0,d3
    move.b  d2,d4
    lsl.w   #8,d4
    move.b  d3,d4
    move.l  d4,(a1)+
    dbra    d7,.bld
    move.w  rg_col0,d0
    lsr.w   #1,d0
    lsl.w   #3,d0
    adda.w  d0,a2
    moveq   #0,d6
    move.b  rg_fx,d6
    moveq   #8,d7
    sub.w   d6,d7
    move.w  d6,d0
    lsl.w   #2,d0
    lea     bg_m1,a0
    move.l  0(a0,d0.w),d3
    lea     bg_m2,a0
    move.l  0(a0,d0.w),d4
    lea     linebuf,a1
    move.l  (a1)+,d0
    move.w  rg_ncol,d5
    lsr.w   #1,d5
    subq.w  #1,d5
.o:
    move.l  (a1)+,d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    movep.l d2,0(a2)
    move.l  (a1)+,d1
    move.l  d0,d2
    lsl.l   d6,d2
    and.l   d3,d2
    move.l  d1,d0
    lsr.l   d7,d1
    and.l   d4,d1
    or.l    d1,d2
    movep.l d2,1(a2)
    addq.l  #8,a2
    dbra    d5,.o
    movea.l (sp)+,a2
    rts

; build_palette: the 16 ST colours, and each sprite colour's ST colour
build_palette:
    lea     nes_pal,a0
    lea     st_rgb,a1
    lea     pend_pal,a2
""" + self._palette_code()

    def _palette_code(self):
        out = []
        for slot in range(16):
            src = slot if slot % 4 else {0: 0, 4: 0x11, 8: 0x12, 12: 0x13}[slot]
            out += ["    moveq   #0,d0", f"    move.b  {src}(a0),d0", "    andi.b  #$3F,d0",
                    "    add.w   d0,d0", f"    move.w  0(a1,d0.w),{2 * slot}(a2)"]
        # sprite palettes 1-3: nearest colour; palette 0: slots 4, 8, 12
        out += ["    lea     spr_sel,a3", "    lea     sel_tab,a4"]
        for q in range(4):
            for c in range(1, 4):
                if q == 0:
                    out += [f"    move.l  {4 * 4 * c}(a4),(a3)+"]
                else:
                    out += ["    moveq   #0,d0", f"    move.b  {0x10 + q * 4 + c}(a0),d0",
                            "    andi.b  #$3F,d0", "    add.w   d0,d0",
                            "    move.w  0(a1,d0.w),d0", "    bsr.w   nearest",
                            "    lsl.w   #2,d1", "    move.l  0(a4,d1.w),(a3)+"]
        out += ["    rts", """
; nearest: d0.w = ST colour -> d1.w = the closest of the 16 (pend_pal)
nearest:
    movem.l d2-d7/a2,-(sp)
    lea     pend_pal,a2
    moveq   #0,d1
    move.w  #$7FFF,d2
    moveq   #0,d3
.lp:
    move.w  (a2)+,d4
    moveq   #0,d6
    move.w  d0,d5
    lsr.w   #8,d5
    andi.w  #7,d5
    move.w  d4,d7
    lsr.w   #8,d7
    andi.w  #7,d7
    sub.w   d7,d5
    bpl.s   .p0
    neg.w   d5
.p0:
    add.w   d5,d6
    move.w  d0,d5
    lsr.w   #4,d5
    andi.w  #7,d5
    move.w  d4,d7
    lsr.w   #4,d7
    andi.w  #7,d7
    sub.w   d7,d5
    bpl.s   .p1
    neg.w   d5
.p1:
    add.w   d5,d6
    move.w  d0,d5
    andi.w  #7,d5
    move.w  d4,d7
    andi.w  #7,d7
    sub.w   d7,d5
    bpl.s   .p2
    neg.w   d5
.p2:
    add.w   d5,d6
    cmp.w   d2,d6
    bcc.s   .worse
    move.w  d6,d2
    move.w  d3,d1
    tst.w   d6
    beq.s   .out
.worse:
    addq.w  #1,d3
    cmpi.w  #16,d3
    bne.w   .lp
.out:
    movem.l (sp)+,d2-d7/a2
    rts
"""]
        return "\n".join(out)

    # ------------------------------------------------------------------------
    def sprites(self):
        variants = []
        table = []

        def bgcut(areg):
            """Cut the planes (d2) and mask (d3) by the background's opaque
            pixels at the same place in bgbuf (for sprites behind it)."""
            return [f"    move.l  {areg},d5", "    add.l   28(a6),d5", "    movea.l d5,a5",
                    "    movep.l 0(a5),d5", "    move.w  d5,-(sp)", "    swap    d5",
                    "    or.w    (sp)+,d5", "    move.w  d5,-(sp)", "    lsr.w   #8,d5",
                    "    or.b    1(sp),d5", "    addq.l  #2,sp", "    andi.w  #$FF,d5",
                    "    lsl.w   #2,d5", "    move.l  0(a1,d5.w),d5", "    not.l   d5",
                    "    and.l   d5,d2", "    and.l   d5,d3"]
        for prio in (0, 1):
            for mode in (0, 1, 2):      # 0: on a byte, 1: shifted, 2: shifted into two bytes
                n = len(table)
                table.append(f"    dc.l    .v{n}")
                v = [f".v{n}:", f".v{n}r:",
                     "    moveq   #0,d5", "    move.b  (a4)+,d5",
                     "    move.l  4(a0,d5.w),d4", f"    beq.w   .v{n}s",
                     "    move.l  0(a0,d5.w),d6"]
                if mode == 0:
                    v += ["    move.l  d6,d2", "    move.l  d4,d3"]
                else:
                    v += ["    move.l  d6,d2", "    lsr.l   d0,d2", "    and.l   12(a6),d2",
                          "    move.l  d4,d3", "    lsr.l   d0,d3", "    and.l   12(a6),d3"]
                if prio:
                    v += bgcut("a2")
                v += ["    not.l   d3", "    movep.l 0(a2),d5", "    and.l   d3,d5",
                      "    or.l    d2,d5", "    movep.l d5,0(a2)"]
                if mode == 2:
                    v += ["    move.l  d6,d2", "    lsl.l   d1,d2", "    and.l   16(a6),d2",
                          "    move.l  d4,d3", "    lsl.l   d1,d3", "    and.l   16(a6),d3"]
                    if prio:
                        v += bgcut("a3")
                    v += ["    not.l   d3", "    movep.l 0(a3),d5", "    and.l   d3,d5",
                          "    or.l    d2,d5", "    movep.l d5,0(a3)"]
                v += [f".v{n}s:", "    lea     160(a2),a2"]
                if mode == 2:
                    v += ["    lea     160(a3),a3"]
                v += [f"    dbra    d7,.v{n}r", "    bra.w   .next"]
                variants += v
        return """
; ---------------------------------------------------------------------------
; sprites
; ---------------------------------------------------------------------------
; Each sprite's lines come ready (flipped, in its colours, with a mask)
; from the sprite cache (sc_get), and it is drawn by one of 6 loops (on a
; byte, shifted, or shifted across two bytes; in front of or behind the
; background). It leaves one rectangle in the spot list so the background
; can be put back.
draw_sprites:
    lea     cursig,a0           ; colours or patterns changed: empty the cache
    lea     sc_sig,a2
    moveq   #12,d0
    moveq   #0,d1
.sig:
    move.l  (a0)+,d2
    cmp.l   (a2),d2
    beq.s   .sig1
    move.l  d2,(a2)
    moveq   #1,d1
.sig1:
    addq.l  #4,a2
    dbra    d0,.sig
    tst.b   sc_ok
    bne.s   .sig2
    st      sc_ok
    moveq   #1,d1
.sig2:
    tst.w   d1
    beq.s   .cached
    lea     sc_key,a0
    moveq   #-1,d2
    moveq   #SC_N-1,d0
.inv:
    move.l  d2,(a0)+
    dbra    d0,.inv
.cached:
    move.l  clist,a0            ; this frame's list, sprite 63 first
    move.w  (a0),sp_n
    lea     4-SPE(a0),a0
    move.l  a0,sp_ent
    lea     rep_tab,a1
    lea     sp_par,a6
    move.l  bg_cur,d0           ; from the screen to the background copy
    sub.l   scr_back,d0
    move.l  d0,28(a6)
    bra.w   .next
.spr:
    move.l  sp_ent,a5
    tst.l   16(a5)              ; stays on the screen as it is
    bne.w   .next
    move.l  12(a5),a0
    moveq   #0,d0
    move.b  (a0),d0
    addq.w  #1,d0               ; top line
    cmpi.w  #240,d0
    bcc.w   .next
    moveq   #8,d6
    btst    #5,top_ctrl
    beq.s   .h8
    moveq   #16,d6
.h8:
    move.w  #TOP,d1             ; first row on the ST screen
    sub.w   d0,d1
    bpl.s   .r0
    moveq   #0,d1
.r0:
    move.w  #TOP+200,d2         ; rows to draw
    sub.w   d0,d2
    cmp.w   d6,d2
    ble.s   .r1
    move.w  d6,d2
.r1:
    sub.w   d1,d2
    ble.w   .next
    subq.w  #1,d2
    move.w  d2,d7
    add.w   d1,d0
    subi.w  #TOP,d0
    mulu    #160,d0
    move.l  d0,sp_line
    moveq   #0,d2
    move.b  1(a0),d2
    move.b  2(a0),d3            ; attributes
    moveq   #0,d4
    move.b  3(a0),d4
    addi.w  #32,d4              ; ST x
    cmpi.w  #16,d6
    bne.s   .p8
    move.w  d2,d5
    andi.w  #1,d5
    ror.w   #4,d5               ; odd tiles: $1000
    andi.w  #$FE,d2
    bra.s   .pt
.p8:
    moveq   #0,d5
    btst    #3,top_ctrl
    beq.s   .pt
    move.w  #$1000,d5
.pt:
    lsl.w   #4,d2
    add.w   d2,d5
@@SPR_PAGE@@    bsr.w   sc_get              ; a0: its lines
    lea     rowtab,a4           ; line offsets: 8 or 16 high, flipped or not
    moveq   #0,d5
    cmpi.w  #16,d6
    bne.s   .t8
    moveq   #32,d5
.t8:
    btst    #7,d3
    beq.s   .nv
    addi.w  #16,d5
.nv:
    add.w   d1,d5
    adda.w  d5,a4
    moveq   #0,d5               ; loop: mode + 3 * behind
    btst    #5,d3
    beq.s   .front
    moveq   #3,d5
.front:
    move.w  d4,d0
    andi.w  #7,d0               ; shift
    moveq   #8,d1
    sub.w   d0,d1
    move.w  d0,d2
    lsl.w   #2,d2
    lea     spr_ma,a2
    move.l  0(a2,d2.w),12(a6)
    lea     spr_mb,a2
    move.l  0(a2,d2.w),16(a6)
    lsr.w   #3,d4               ; column A
    move.w  d4,d2
    lsr.w   #1,d2
    lsl.w   #3,d2
    move.w  d4,d3
    andi.w  #1,d3
    add.w   d2,d3               ; offset A
    move.w  d2,20(a6)           ; group A
    move.w  #-1,22(a6)          ; group B: none
    addq.w  #1,d4               ; column B
    move.w  d4,d2
    lsr.w   #1,d2
    lsl.w   #3,d2               ; group of B
    move.w  d4,d6
    andi.w  #1,d6
    add.w   d2,d6               ; offset B
    tst.w   d0
    beq.s   .m0
    cmpi.w  #36,d4
    bcc.s   .m1
    addq.w  #2,d5               ; mode 2
    cmp.w   20(a6),d2
    beq.s   .grp
    move.w  d2,22(a6)
    bra.s   .grp
.m1:
    addq.w  #1,d5               ; mode 1
.m0:
.grp:
    move.l  sp_line,d4
    move.l  sp_ent,a5           ; the rectangle: group A, group B
    move.w  20(a6),d2
    add.w   d4,d2
    move.w  d2,8(a5)
    move.w  22(a6),d2
    bmi.s   .nb
    add.w   d4,d2
.nb:
    move.w  d2,10(a5)
    move.l  scr_back,a2
    adda.l  d4,a2
    lea     0(a2,d6.w),a3
    adda.w  d3,a2
    lsl.w   #2,d5
    lea     .vtab,a5
    move.l  0(a5,d5.w),a5
    jmp     (a5)
.vtab:
""" + "\n".join(table) + "\n" + "\n".join(variants) + """
.next:
    addi.l  #SPE,sp_ent
    subq.w  #1,sp_n
    bpl.w   .spr
    rts
rowtab:                         ; cache offset of each line: 8 / 8 flipped / 16 / 16 flipped
    dc.b 0,8,16,24,32,40,48,56,0,0,0,0,0,0,0,0
    dc.b 56,48,40,32,24,16,8,0,0,0,0,0,0,0,0,0
    dc.b 0,8,16,24,32,40,48,56,64,72,80,88,96,104,112,120
    dc.b 120,112,104,96,88,80,72,64,56,48,40,32,24,16,8,0

; sc_get: a sprite's lines (colour planes, mask: 8 bytes a line), from the
; cache or made now. d5 = pattern offset, d3 = attributes, d6 = height,
; a1 = rep_tab -> a0. Keeps d1, d3, d4, d6, d7.
sc_get:
    movem.l d1/d4/d6/d7/a6,-(sp)
    moveq   #$43,d2             ; palette, flip, height
    and.b   d3,d2
    cmpi.w  #16,d6
    bne.s   .k8
    ori.b   #$80,d2
.k8:
@@SC_KB@@    move.w  d2,d0               ; which entry: a hash of all that
    lsr.b   #3,d0
    eor.b   d2,d0
    move.w  d5,d1
    lsr.w   #4,d1
    move.w  d1,d4
    lsr.w   #5,d4
    eor.w   d4,d1
    eor.w   d1,d0
    add.w   d1,d1
    eor.w   d1,d0
    andi.w  #SC_N-1,d0
    swap    d2
    move.w  d5,d2               ; the key
    lsl.w   #2,d0
    lea     sc_key,a2
    adda.w  d0,a2
    lsl.w   #5,d0
    lea     sc_data,a0
    adda.w  d0,a0
    cmp.l   (a2),d2
    beq.w   .hit
    move.l  d2,(a2)
    swap    d2
@@SC_SRC@@
    moveq   #3,d0
    and.b   d3,d0
    mulu    #12,d0
    lea     spr_sel,a5          ; colours 1-3: their planes
    adda.w  d0,a5
    lea     rev_tab,a6
    move.l  a0,-(sp)
    lsr.w   #3,d6
    subq.w  #1,d6               ; tiles - 1
.tile:
    moveq   #7,d7
.row:
    moveq   #0,d4
    move.b  (a2),d4             ; plane 0
    moveq   #0,d1
    move.b  8(a2),d1            ; plane 1
    addq.l  #1,a2
    btst    #6,d2
    beq.s   .nf
    move.b  0(a6,d4.w),d4
    move.b  0(a6,d1.w),d1
.nf:
    move.w  d4,d0               ; colour 3
    and.w   d1,d0
    lsl.w   #2,d0
    move.l  0(a1,d0.w),d5
    and.l   8(a5),d5
    move.w  d1,d0               ; colour 1
    not.w   d0
    and.w   d4,d0
    lsl.w   #2,d0
    move.l  0(a1,d0.w),d0
    and.l   (a5),d0
    or.l    d0,d5
    move.w  d4,d0               ; colour 2
    not.w   d0
    and.w   d1,d0
    lsl.w   #2,d0
    move.l  0(a1,d0.w),d0
    and.l   4(a5),d0
    or.l    d0,d5
    move.l  d5,(a0)+
    or.w    d1,d4               ; mask
    lsl.w   #2,d4
    move.l  0(a1,d4.w),(a0)+
    dbra    d7,.row
    lea     8(a2),a2            ; the next tile (8 x 16)
    dbra    d6,.tile
    move.l  (sp)+,a0
.hit:
    movem.l (sp)+,d1/d4/d6/d7/a6
    rts
"""

    # ------------------------------------------------------------------------
    def sound(self):
        from . import apu
        pulse_k, tri_k, noise_ym = apu.consts(self.region)
        return (f"PULSE_K equ {pulse_k}\nTRI_K equ {tri_k}\nTRI_VOL equ {apu.TRI_VOL}\n"
                + SOUND + "lentab:\n" + _dc("b", apu.LENGTHS) + "\nnoise_ym:\n"
                + _dc("b", noise_ym) + "\nvoltab:\n" + _dc("b", apu.VOL) + "\n    even\n")

    # ------------------------------------------------------------------------
    def interrupts(self):
        return """
; ---------------------------------------------------------------------------
; interrupts
; ---------------------------------------------------------------------------

; vbl_work: shows a finished screen (base address and colours)
vbl_work:
    tst.b   flip_state
    beq.s   .done
    movem.l d0/a0-a1,-(sp)
    lea     pend_pal,a0
    lea     $ffff8240.w,a1
    moveq   #7,d0
.c:
    move.l  (a0)+,(a1)+
    dbra    d0,.c
    movem.l (sp)+,d0/a0-a1
    sf      flip_state
.done:
    rts

vbl:
    addq.l  #1,tick
    bsr.s   vbl_work
    move.l  old_vbl,-(sp)       ; and on to the system's VBL
    rts

; acia: keyboard (and MIDI) interrupt. Keeps keys[scan code] = $FF while
; held, joy = the last joystick 1 report, quit when Esc is pressed.
acia:
    movem.l d0-d1/a0,-(sp)
.again:
    move.b  $fffffc00.w,d0
    btst    #7,d0
    beq.s   .midi
    move.b  $fffffc02.w,d0
    tst.b   ikbd_left
    beq.s   .new
    subq.b  #1,ikbd_left
    cmpi.b  #$FF,ikbd_kind
    bne.s   .midi
    move.b  d0,joy
    bra.s   .midi
.new:
    cmpi.b  #$F6,d0
    bcs.s   .key
    move.b  d0,ikbd_kind
    moveq   #0,d1
    move.b  d0,d1
    subi.b  #$F6,d1
    lea     ikbd_len,a0
    move.b  0(a0,d1.w),ikbd_left
    bra.s   .midi
.key:
    moveq   #$7F,d1
    and.b   d0,d1
    lea     keys,a0
    tst.b   d0
    smi     d0
    not.b   d0
    move.b  d0,0(a0,d1.w)
    cmpi.b  #""" + f"${KEY_ESC:02X}" + """,d1
    bne.s   .midi
    tst.b   d0
    beq.s   .midi
    st      quit
.midi:
    btst    #7,$fffffc04.w
    beq.s   .done
    tst.b   $fffffc06.w
.done:
    btst    #4,$fffffa01.w      ; still an interrupt waiting?
    beq.w   .again
    bclr    #6,$fffffa11.w      ; in service: done
    movem.l (sp)+,d0-d1/a0
    rte
ikbd_len:                       ; bytes after the headers $F6-$FF
    dc.b 7,5,2,2,2,2,6,2,1,1
    even
"""


SOUND = r"""
; ---------------------------------------------------------------------------
; sound: the NES APU on the YM2149 (see tools/st/apu.py, the model this
; follows). Registers are kept as written; once a frame the frame counter
; runs and the result goes to the YM.
; ---------------------------------------------------------------------------

; apu_write: d6.w = address ($4000-$4017), d7.b = value. Uses d5, d6, a0, a1.
apu_write:
    subi.w  #$4000,d6
    cmpi.w  #$18,d6
    bcc.w   .done
    lea     apu_reg,a0
    move.b  d7,0(a0,d6.w)
    cmpi.b  #1,d6
    beq.s   .sw0
    cmpi.b  #5,d6
    beq.s   .sw1
    cmpi.b  #2,d6
    beq.s   .lo0
    cmpi.b  #6,d6
    beq.s   .lo1
    cmpi.b  #3,d6
    beq.s   .hi0
    cmpi.b  #7,d6
    beq.s   .hi1
    cmpi.b  #$0B,d6
    beq.s   .trihi
    cmpi.b  #$0F,d6
    beq.w   .nhi
    cmpi.b  #$15,d6
    beq.w   .en
.done:
    rts
.sw0:
    st      sw_rel
    rts
.sw1:
    st      sw_rel+1
    rts
.lo0:
    move.b  d7,apu_per+1
    rts
.lo1:
    move.b  d7,apu_per+3
    rts
.hi0:
    moveq   #0,d5
    bra.s   .hi
.hi1:
    moveq   #1,d5
.hi:
    lea     apu_per,a0
    add.w   d5,d5
    moveq   #7,d6
    and.b   d7,d6
    move.b  d6,0(a0,d5.w)
    lsr.w   #1,d5
    btst    d5,apu_en
    beq.s   .nolen
    bsr.s   .lenload
.nolen:
    lea     env_start,a0
    st      0(a0,d5.w)
    rts
.lenload:                       ; d5 = channel, d7 = value
    moveq   #0,d6
    move.b  d7,d6
    lsr.b   #3,d6
    lea     lentab,a0
    lea     apu_len,a1
    move.b  0(a0,d6.w),0(a1,d5.w)
    rts
.trihi:
    moveq   #2,d5
    btst    #2,apu_en
    beq.s   .t1
    bsr.s   .lenload
.t1:
    st      tri_rel
    rts
.nhi:
    moveq   #3,d5
    btst    #3,apu_en
    beq.s   .n1
    bsr.s   .lenload
.n1:
    st      env_start+3
    rts
.en:
    andi.b  #$0F,d7
    move.b  d7,apu_en
    lea     apu_len,a0
    moveq   #3,d6
.e:
    btst    d6,d7
    bne.s   .ek
    clr.b   0(a0,d6.w)
.ek:
    dbra    d6,.e
    rts

; apu_frame: one NES frame of the frame counter, then the YM registers
apu_frame:
    bsr.s   apu_quarter
    bsr.s   apu_quarter
    bsr.w   apu_half
    bsr.s   apu_quarter
    bsr.s   apu_quarter
    bsr.w   apu_half
    bra.w   ym_out

apu_quarter:
    moveq   #0,d0
    bsr.s   env_q
    moveq   #1,d0
    bsr.s   env_q
    moveq   #3,d0
    bsr.s   env_q
    tst.b   tri_rel             ; triangle linear counter
    beq.s   .dec
    moveq   #$7F,d1
    and.b   apu_reg+8,d1
    move.b  d1,tri_lin
    bra.s   .ctl
.dec:
    tst.b   tri_lin
    beq.s   .ctl
    subq.b  #1,tri_lin
.ctl:
    btst    #7,apu_reg+8
    bne.s   .r
    sf      tri_rel
.r:
    rts

env_q:                          ; d0 = channel: envelope step
    lea     apu_reg,a0
    move.w  d0,d1
    lsl.w   #2,d1
    move.b  0(a0,d1.w),d2
    lea     env_start,a0
    lea     env_div,a1
    lea     env_decay,a2
    tst.b   0(a0,d0.w)
    beq.s   .ns
    sf      0(a0,d0.w)
    move.b  #15,0(a2,d0.w)
    moveq   #15,d3
    and.b   d2,d3
    move.b  d3,0(a1,d0.w)
    rts
.ns:
    tst.b   0(a1,d0.w)
    bne.s   .dv
    moveq   #15,d3
    and.b   d2,d3
    move.b  d3,0(a1,d0.w)
    tst.b   0(a2,d0.w)
    beq.s   .lp
    subq.b  #1,0(a2,d0.w)
    rts
.lp:
    btst    #5,d2
    beq.s   .x
    move.b  #15,0(a2,d0.w)
.x:
    rts
.dv:
    subq.b  #1,0(a1,d0.w)
    rts

apu_half:
    lea     apu_len,a0
    btst    #5,apu_reg+0
    bne.s   .h0
    tst.b   (a0)
    beq.s   .h0
    subq.b  #1,(a0)
.h0:
    btst    #5,apu_reg+4
    bne.s   .h1
    tst.b   1(a0)
    beq.s   .h1
    subq.b  #1,1(a0)
.h1:
    btst    #7,apu_reg+8
    bne.s   .h2
    tst.b   2(a0)
    beq.s   .h2
    subq.b  #1,2(a0)
.h2:
    btst    #5,apu_reg+$0C
    bne.s   .h3
    tst.b   3(a0)
    beq.s   .h3
    subq.b  #1,3(a0)
.h3:
    moveq   #0,d0
    bsr.s   sweep
    moveq   #1,d0
    bra.w   sweep

sweep:                          ; d0 = pulse channel
    lea     apu_reg,a0
    move.w  d0,d1
    lsl.w   #2,d1
    move.b  1(a0,d1.w),d2
    lea     sw_div,a1
    tst.b   0(a1,d0.w)
    bne.s   .nod
    tst.b   d2
    bpl.s   .nod
    moveq   #7,d3
    and.b   d2,d3
    beq.s   .nod
    bsr.s   sweep_target
    bne.s   .nod
    tst.w   d4
    bpl.s   .pos
    moveq   #0,d4
.pos:
    lea     apu_per,a0
    move.w  d0,d1
    add.w   d1,d1
    move.w  d4,0(a0,d1.w)
.nod:
    lea     sw_rel,a0
    tst.b   0(a1,d0.w)
    beq.s   .rl
    tst.b   0(a0,d0.w)
    bne.s   .rl
    subq.b  #1,0(a1,d0.w)
    rts
.rl:
    move.b  d2,d3
    lsr.b   #4,d3
    andi.b  #7,d3
    move.b  d3,0(a1,d0.w)
    sf      0(a0,d0.w)
    rts

; sweep_target: d0 = pulse channel -> d4.w = sweep target, Z clear when
; the channel is muted (period below 8 or target above $7FF). Uses d1, d3-d6.
sweep_target:
    lea     apu_per,a0
    move.w  d0,d1
    add.w   d1,d1
    move.w  0(a0,d1.w),d4
    lea     apu_reg,a0
    move.w  d0,d1
    lsl.w   #2,d1
    move.b  1(a0,d1.w),d6
    moveq   #7,d1
    and.b   d6,d1
    move.w  d4,d3
    lsr.w   d1,d3
    sf      d5
    cmpi.w  #8,d4
    bcs.s   .m
    btst    #3,d6
    beq.s   .add
    sub.w   d3,d4
    tst.w   d0
    bne.s   .chk
    subq.w  #1,d4
    bra.s   .chk
.add:
    add.w   d3,d4
.chk:
    cmpi.w  #$7FF,d4
    ble.s   .ok
.m:
    st      d5
.ok:
    tst.b   d5
    rts

; ym_out: the YM registers 0-10 for the present state, to ym_shadow and the chip
ym_out:
    lea     ym_shadow,a2
    clr.l   (a2)
    clr.l   4(a2)
    clr.l   8(a2)
    moveq   #$3F,d7             ; mixer: everything off
    moveq   #0,d0
    bsr.w   ym_pulse
    moveq   #1,d0
    bsr.w   ym_pulse
    moveq   #0,d6               ; channel C volume
    tst.b   apu_len+2
    beq.s   .nt
    tst.b   tri_lin
    beq.s   .nt
    moveq   #7,d1
    and.b   apu_reg+$0B,d1
    lsl.w   #8,d1
    move.b  apu_reg+$0A,d1
    cmpi.w  #2,d1
    bcs.s   .nt
    addq.w  #1,d1
    mulu    #TRI_K,d1
    lsr.l   #8,d1
    lsr.l   #4,d1
    move.b  d1,4(a2)
    lsr.w   #8,d1
    andi.b  #$0F,d1
    move.b  d1,5(a2)
    moveq   #TRI_VOL,d6
    bclr    #2,d7
.nt:
    tst.b   apu_len+3
    beq.s   .nn
    moveq   #3,d0
    bsr.w   envvol
    tst.b   d1
    beq.s   .nn
    moveq   #15,d2
    and.b   apu_reg+$0E,d2
    lea     noise_ym,a0
    move.b  0(a0,d2.w),6(a2)
    bclr    #5,d7
    cmp.b   d6,d1
    bls.s   .nn
    move.b  d1,d6
.nn:
    move.b  d6,10(a2)
    ori.b   #$C0,d7
    move.b  d7,7(a2)
ym_write:                       ; ym_shadow -> YM registers 0-10
    move.w  sr,-(sp)
    ori.w   #$0700,sr           ; nothing else may pick a YM register meanwhile
    lea     $ffff8800.w,a0
    lea     ym_shadow,a2
    moveq   #0,d0
    moveq   #10,d1
.wr:
    move.b  d0,(a0)
    move.b  (a2)+,2(a0)
    addq.b  #1,d0
    dbra    d1,.wr
    move.w  (sp)+,sr
    rts
ym_pulse:                       ; d0 = pulse channel
    lea     apu_len,a0
    tst.b   0(a0,d0.w)
    beq.s   .px
    bsr.w   sweep_target
    bne.s   .px
    lea     apu_per,a0
    move.w  d0,d1
    add.w   d1,d1
    move.w  0(a0,d1.w),d1
    addq.w  #1,d1
    mulu    #PULSE_K,d1
    lsr.l   #8,d1
    lsr.l   #4,d1
    move.w  d0,d2
    add.w   d2,d2
    move.b  d1,0(a2,d2.w)
    lsr.w   #8,d1
    andi.b  #$0F,d1
    move.b  d1,1(a2,d2.w)
    bsr.s   envvol
    move.b  d1,8(a2,d0.w)
    bclr    d0,d7
.px:
    rts

envvol:                         ; d0 = channel (0, 1, 3) -> d1 = YM level
    lea     apu_reg,a0
    move.w  d0,d1
    lsl.w   #2,d1
    move.b  0(a0,d1.w),d2
    moveq   #15,d1
    btst    #4,d2
    beq.s   .dec
    and.b   d2,d1
    bra.s   .v
.dec:
    lea     env_decay,a0
    move.b  0(a0,d0.w),d1
.v:
    lea     voltab,a0
    move.b  0(a0,d1.w),d1
    rts

ym_silence:
    lea     ym_shadow,a0
    clr.l   (a0)
    clr.l   4(a0)
    clr.l   8(a0)
    move.b  #$FF,7(a0)
    bra.w   ym_write
"""


def sprite_bss():
    return [("sp_oam", 4), ("sp_line", 4), ("sp_par", 32), ("sp_n", 2)]


MMC2_WRITE = """mapper_write:
    move.w  d6,d5
    rol.w   #4,d5
    andi.w  #$F,d5
    cmpi.b  #$A,d5
    bcs.s   .out
    beq.s   .prg
    cmpi.b  #$F,d5
    beq.s   .mir
    subi.b  #$B,d5              ; CHR: $B000 FD/0, $C000 FE/0, $D000 FD/1, $E000 FE/1
    andi.b  #$1F,d7
    lea     chr_regs,a0
    move.b  d7,0(a0,d5.w)
    bra.s   .out
.prg:
    move.b  d7,d6
    andi.b  #$0F,d6
    bsr.w   set_bank
    bra.s   .out
.mir:
    moveq   #2,d6
    btst    #0,d7
    beq.s   .v
    moveq   #3,d6
.v:
    bsr.w   set_mirroring
.out:
    movem.l (sp)+,a0-a1
    movem.l (sp)+,d5-d6
    rts
"""

CHR_BANK_CODE = """
; ---------------------------------------------------------------------------
; CHR ROM banks (MMC2): chr_regs = the 4 KB banks for $0000 (FD, FE) and
; $1000 (FD, FE); which one shows depends on a latch per half that the PPU
; flips when it fetches tile $FD or $FE. lat_line holds the latches at the
; start of every NES line of this frame (bit 0: $0000 half on FE, bit 1:
; $1000 half), worked out by lat_pass from the nametables and the sprites.
; ---------------------------------------------------------------------------

; half_base: d0.w = half (0/1), d1.b = latch bits -> a1 = that half's 4 KB
; bank, d0.w = its number. Uses d0, d1, a1.
half_base:
    btst    d0,d1
    sne     d1
    andi.w  #1,d1
    add.w   d0,d0
    add.w   d1,d0
    lea     chr_regs,a1
    move.b  0(a1,d0.w),d0
    andi.w  #@@CHR_MASK@@,d0
    move.w  d0,d1
    lsl.w   #2,d1
    lea     chr_tab,a1
    movea.l 0(a1,d1.w),a1       ; (chr_fix made sure it is unpacked)
    rts

; chr_ptr: d6.w = PPU address below $2000 -> a0 = its byte (the latches at
; the start of the frame)
chr_ptr:
    bsr.w   chr_fix
    movem.l d0-d1/a1,-(sp)
    move.w  d6,d0
    rol.w   #4,d0
    andi.w  #1,d0
    move.b  lat_start,d1
    bsr.w   half_base
    move.w  d6,d0
    andi.w  #$0FFF,d0
    lea     0(a1,d0.w),a0
    movem.l (sp)+,d0-d1/a1
    rts

; bg_pages: the background half's four 1 KB pages for the tile row the
; line kh_y starts, into bg_pg
bg_pages:
    movem.l d0-d1/a0-a1,-(sp)
    move.w  kh_y,d0
    lea     lat_line,a0
    move.b  0(a0,d0.w),d1
    move.b  d1,bg_lst
    bra.s   bg_fill
; bg_latch: d4.b = tile $FD or $FE just fetched by the background: flip its
; half's latch; the tiles after it use the other bank
bg_latch:
    movem.l d0-d1/a0-a1,-(sp)
    moveq   #0,d0
    btst    #4,rg_ctrl
    beq.s   .h
    moveq   #1,d0
.h:
    move.b  bg_lst,d1
    bclr    d0,d1
    cmpi.b  #$FE,d4
    bne.s   .fd
    bset    d0,d1
.fd:
    move.b  d1,bg_lst
bg_fill:
    moveq   #0,d0
    btst    #4,rg_ctrl
    beq.s   .h
    moveq   #1,d0
.h:
    bsr.w   half_base
    lea     bg_pg,a0
    move.l  a1,(a0)+
    lea     1024(a1),a1
    move.l  a1,(a0)+
    lea     1024(a1),a1
    move.l  a1,(a0)+
    lea     1024(a1),a1
    move.l  a1,(a0)+
    movem.l (sp)+,d0-d1/a0-a1
    rts

; spr_page: d5.w = pattern offset ($0000-$1FFF), a0 = the sprite's OAM
; entry -> sc_ptr = its pattern bytes, sc_kb = the bank (for the cache key)
spr_page:
    movem.l d0-d1/a1,-(sp)
    moveq   #0,d0
    move.b  (a0),d0
    addq.w  #1,d0
    cmpi.w  #239,d0
    bls.s   .y
    move.w  #239,d0
.y:
    lea     lat_line,a1
    move.b  0(a1,d0.w),d1
    move.w  d5,d0
    rol.w   #4,d0
    andi.w  #1,d0
    bsr.w   half_base
    move.w  d0,sc_kb
    move.w  d5,d0
    andi.w  #$0FFF,d0
    adda.w  d0,a1
    move.l  a1,sc_ptr
    movem.l (sp)+,d0-d1/a1
    rts

; lat_touch: d6.w = a PPU address the CPU just read or wrote through $2007:
; the latches see it as they see the PPU's own fetches. Keeps d6.
lat_touch:
    move.w  d6,-(sp)
    cmpi.w  #$2000,d6
    bcc.s   .r
    cmpi.w  #$0FD8,d6
    beq.s   .l0fd
    cmpi.w  #$0FE8,d6
    beq.s   .l0fe
    andi.w  #$1FF8,d6
    cmpi.w  #$1FD8,d6
    beq.s   .l1fd
    cmpi.w  #$1FE8,d6
    bne.s   .r
    bset    #1,lat_start
    bra.s   .r
.l1fd:
    bclr    #1,lat_start
    bra.s   .r
.l0fd:
    bclr    #0,lat_start
    bra.s   .r
.l0fe:
    bset    #0,lat_start
.r:
    move.w  (sp)+,d6
    rts

; lat_pass: the latches at the start of every line of this frame
; (lat_line), from the tiles $FD/$FE the background fetches and the
; sprites with them; lat_start carries the state from frame to frame
lat_pass:
    movem.l d0-d7/a0-a6,-(sp)
    bsr.w   spr_trig            ; a0: the sprite events, by line
    moveq   #0,d7
    move.b  lat_start,d7
    lea     cur_par,a4
    move.w  4(a4),d4            ; v at the top
    move.b  7(a4),d3            ; pattern table bit
    move.w  #240,d5             ; where the split is (none: 240)
    tst.b   1(a4)
    beq.s   .nsp
    move.w  2(a4),d5
.nsp:
    lea     lat_line,a3
    moveq   #0,d1
.row:                           ; the first line of a tile row (or of the part)
    cmp.w   d5,d1
    bne.s   .ns
    move.w  8(a4),d4            ; below the split
    move.b  11(a4),d3
    move.w  #240,d5
.ns:
    moveq   #0,d6
    tst.b   (a4)                ; background off: no fetches
    beq.s   .first
    movem.l d1/d3/d5/a0/a3-a4,-(sp)
    bsr.w   row_trig
    movem.l (sp)+,d1/d3/d5/a0/a3-a4
.first:
    move.b  d7,0(a3,d1.w)
    tst.b   d6
    beq.s   .se
    moveq   #1,d0               ; the half the background uses
    tst.b   d3
    bne.s   .h1
    move.w  d4,d0               ; $0000: only $0FD8/$0FE8, the tile's first line
    andi.w  #$7000,d0
    bne.s   .se
    moveq   #0,d0
.h1:
    bclr    d0,d7
    cmpi.b  #$FE,d6
    bne.s   .se
    bset    d0,d7
.se:
    cmp.w   (a0),d1             ; sprite events on this line
    bne.s   .nx
    move.b  2(a0),d2
    bclr    d2,d7
    tst.b   3(a0)
    beq.s   .se1
    bset    d2,d7
.se1:
    addq.l  #4,a0
    bra.s   .se
.nx:
    move.w  d4,d0               ; the rest of the tile row
    rol.w   #4,d0
    andi.w  #7,d0
    moveq   #7,d2
    sub.w   d0,d2               ; lines left in it
    ori.w   #$7000,d4
    addq.w  #1,d1
    bra.s   .lc
.ln:
    move.b  d7,0(a3,d1.w)
.se2:
    cmp.w   (a0),d1
    bne.s   .nx2
    move.b  2(a0),d0
    bclr    d0,d7
    tst.b   3(a0)
    beq.s   .se3
    bset    d0,d7
.se3:
    addq.l  #4,a0
    bra.s   .se2
.nx2:
    addq.w  #1,d1
.lc:
    cmpi.w  #240,d1
    bcc.s   .end
    cmp.w   d5,d1               ; the split: a new part
    beq.w   .row
    dbra    d2,.ln
    bsr.w   inc_y               ; (v is on the row's last line)
    bra.w   .row
.end:
    move.b  d7,lat_start
    lea     lat_line,a0         ; the sprites take their banks from these:
    lea     lat_old,a1          ; when they change, the sprite cache goes
    moveq   #59,d0
    moveq   #0,d1
.cmp:
    move.l  (a0)+,d2
    cmp.l   (a1),d2
    beq.s   .cs
    moveq   #1,d1
    move.l  d2,(a1)
.cs:
    addq.l  #4,a1
    dbra    d0,.cmp
    tst.w   d1
    beq.s   .same
    addq.w  #1,chr_gen
.same:
    movem.l (sp)+,d0-d7/a0-a6
    rts

; row_trig: d4 = v -> d6.b = the last tile $FD/$FE among the 33 the line
; fetches (0: none). Kept per nametable row in rt_cache (valid + coarse x,
; the next page, the answer) until a tile of the row is written.
; Uses d0-d3, d5, a0-a2, a5.
row_trig:
    moveq   #0,d6
    move.w  d4,d0
    lsr.w   #5,d0
    andi.w  #31,d0              ; coarse y
    cmpi.w  #30,d0
    bcc.w   .r
    move.w  d4,d2
    lsr.w   #8,d2
    lsr.w   #1,d2
    andi.w  #6,d2               ; nametable * 2
    lea     nt_map,a0
    move.w  0(a0,d2.w),d1       ; this page: 0 or $400
    eori.w  #2,d2
    move.w  0(a0,d2.w),d3       ; the next one
    lea     rowdirty,a1
    move.w  d0,d2
    lsl.w   #2,d2               ; row * 4
    move.w  d1,d5
    lsr.w   #3,d5
    add.w   d2,d5
    move.l  0(a1,d5.w),d5
    move.w  d3,a2
    move.w  a2,d6
    lsr.w   #3,d6
    add.w   d2,d6
    or.l    0(a1,d6.w),d5       ; written this frame?
    moveq   #0,d6
    lea     rt_cache,a1
    move.w  d1,d2
    lsr.w   #3,d2               ; page * 128
    add.w   d0,d2
    add.w   d0,d2
    add.w   d0,d2
    add.w   d0,d2               ; + row * 4
    adda.w  d2,a1               ; this row's entry
    moveq   #31,d2
    and.w   d4,d2               ; coarse x
    tst.l   d5
    bne.s   .scan
    move.b  (a1),d5
    bpl.s   .scan               ; not worked out yet
    andi.b  #31,d5
    cmp.b   d2,d5
    bne.s   .scan
    move.w  d3,d5
    lsr.w   #8,d5
    cmp.b   1(a1),d5
    bne.s   .scan
    move.b  2(a1),d6
    rts
.scan:
    move.b  d2,(a1)
    ori.b   #$80,(a1)
    move.w  d3,d5
    lsr.w   #8,d5
    move.b  d5,1(a1)
    lsl.w   #5,d0
    move.l  a1,-(sp)
    lea     ntram,a1
    lea     0(a1,d1.w),a2
    adda.w  d0,a2               ; this row
    lea     0(a1,d3.w),a5
    adda.w  d0,a5               ; the same row of the next one
    moveq   #32,d0
.t:
    move.b  0(a2,d2.w),d1
    cmpi.b  #$FD,d1
    bcs.s   .n
    cmpi.b  #$FF,d1
    beq.s   .n
    move.b  d1,d6
.n:
    addq.w  #1,d2
    cmpi.w  #32,d2
    bne.s   .wr
    moveq   #0,d2
    move.l  a2,a1               ; on into the next nametable
    move.l  a5,a2
    move.l  a1,a5
.wr:
    dbra    d0,.t
    move.l  (sp)+,a1
    move.b  d6,2(a1)
.r:
    rts

; spr_trig: the sprites whose patterns are $FD/$FE, as (line, latch bit,
; FE?) in strig, by line (OAM order within a line), ended by line $7FFF.
; Returns a0 = strig.
spr_trig:
    lea     strig,a1
    btst    #4,top_mask
    beq.w   .r
    lea     oam,a0
    moveq   #63,d7
.sp:
    moveq   #0,d0
    move.b  (a0),d0
    addq.w  #1,d0               ; top line
    move.b  1(a0),d1
    btst    #5,top_ctrl
    beq.s   .s8
    moveq   #1,d2               ; 8 x 16: the half from bit 0
    and.b   d1,d2
    andi.b  #$FE,d1
    cmpi.b  #$FC,d1
    bne.s   .fe
    addq.w  #8,d0               ; $FD is its lower tile
    moveq   #0,d3
    bra.s   .add
.fe:
    cmpi.b  #$FE,d1
    bne.s   .n
    moveq   #1,d3
    bra.s   .add
.s8:
    moveq   #0,d2
    btst    #3,top_ctrl
    beq.s   .h
    moveq   #1,d2
.h:
    cmpi.b  #$FD,d1
    bcs.s   .n
    cmpi.b  #$FF,d1
    beq.s   .n
    moveq   #0,d3
    cmpi.b  #$FE,d1
    bne.s   .add
    moveq   #1,d3
.add:
    move.l  a1,a2               ; in line order: move the later ones up
.mv:
    cmpa.l  #strig,a2
    beq.s   .put
    cmp.w   -4(a2),d0
    bge.s   .put
    move.l  -4(a2),(a2)
    subq.l  #4,a2
    bra.s   .mv
.put:
    move.w  d0,(a2)+
    move.b  d2,(a2)+
    move.b  d3,(a2)+
    addq.l  #4,a1
.n:
    addq.l  #4,a0
    dbra    d7,.sp
.r:
    move.w  #$7FFF,(a1)
    lea     strig,a0
    rts
"""


# A program too big for a floppy keeps its ROM data in a file next to it
# (build.py: Program.rom_outside): the data's place is then part of the BSS
# (same addresses), rom_flag is set, and the file is read in at the start:
# blocks of [packed length (long), LZ data that unpacks to 16 KB (the last
# block: what is left)].
LOAD_ROM = """
; load_rom: the ROM data from the .DAT file, when the build put it there
load_rom:
    tst.w   rom_flag
    bne.s   .go
    rts
.go:
    lea     rom_path1,a0        ; next to the program (the current folder)...
    bsr.w   .open
    bpl.s   .opened
    lea     rom_path2,a0        ; ... or in \\AUTO
    bsr.w   .open
    bmi.w   .fail
.opened:
    move.w  d0,d7               ; file handle (GEMDOS keeps d3-d7/a3-a6)
    lea     romdata,a4
    move.l  rom_len,d6
.blk:
    tst.l   d6
    ble.s   .done
    move.l  #rom_blk,-(sp)
    move.l  #4,-(sp)
    move.w  d7,-(sp)
    move.w  #$3F,-(sp)          ; Fread
    trap    #1
    lea     12(sp),sp
    cmpi.l  #4,d0
    bne.s   .bad
    move.l  #bgbuf,-(sp)
    move.l  rom_blk,-(sp)
    move.w  d7,-(sp)
    move.w  #$3F,-(sp)
    trap    #1
    lea     12(sp),sp
    cmp.l   rom_blk,d0
    bne.s   .bad
    move.l  #16384,d2
    cmp.l   d6,d2
    bls.s   .full
    move.l  d6,d2
.full:
    sub.l   d2,d6
    lea     bgbuf,a0
    movea.l a4,a1
    adda.l  d2,a4
    bsr.w   ld_unp
    bra.s   .blk
.done:
    move.w  d7,-(sp)
    move.w  #$3E,-(sp)          ; Fclose
    trap    #1
    addq.l  #4,sp
    rts
.bad:
    move.w  d7,-(sp)
    move.w  #$3E,-(sp)
    trap    #1
    addq.l  #4,sp
.fail:
    move.l  #rom_msg,-(sp)
    move.w  #9,-(sp)            ; Cconws
    trap    #1
    addq.l  #6,sp
    move.w  #1,-(sp)            ; Cconin: wait for a key
    trap    #1
    addq.l  #2,sp
    clr.w   -(sp)               ; Pterm0
    trap    #1
.open:
    clr.w   -(sp)               ; Fopen(name, read only)
    move.l  a0,-(sp)
    move.w  #$3D,-(sp)
    trap    #1
    addq.l  #8,sp
    tst.l   d0
    rts

; ld_unp: as lz_unp: a0 = packed data, a1 = where to, d2.w = bytes
ld_unp:
.tok:
    moveq   #0,d0
    move.b  (a0)+,d0
    bmi.s   .copy
    sub.w   d0,d2
    subq.w  #1,d2
.lit:
    move.b  (a0)+,(a1)+
    dbra    d0,.lit
    tst.w   d2
    bgt.s   .tok
    rts
.copy:
    moveq   #0,d1
    cmpi.b  #$C0,d0
    bcc.s   .far
    andi.w  #$3F,d0
    addq.w  #1,d0
    move.b  (a0)+,d1
    bra.s   .go
.far:
    andi.w  #$3F,d0
    addq.w  #2,d0
    move.b  (a0)+,d1
    lsl.w   #8,d1
    move.b  (a0)+,d1
.go:
    addq.l  #1,d1
    move.l  a1,a2
    suba.l  d1,a2
    sub.w   d0,d2
    subq.w  #1,d2
.cp:
    move.b  (a2)+,(a1)+
    dbra    d0,.cp
    tst.w   d2
    bgt.s   .tok
    rts

rom_flag:
    dc.w    0                   ; (set by the build)
rom_len:
    dc.l    0
rom_blk:
    dc.l    0
rom_path1:
    dc.l    0,0,0,0
rom_path2:
    dc.l    0,0,0,0,0,0
rom_msg:
@@ROM_MSG@@
    even
"""
_msg = b"Cannot read the game's .DAT file (it goes next to the program).\r\nPress a key.\r\n\0"
LOAD_ROM = LOAD_ROM.replace("@@ROM_MSG@@", "\n".join(
    "    dc.b    " + ",".join(str(b) for b in _msg[i:i + 16]) for i in range(0, len(_msg), 16)))


def globalize(code, func, prefix):
    """The local labels (.name) of routine func in code, renamed prefix+name
    so code outside it can branch to them."""
    import re
    start = code.index(f"\n{func}:") + 1
    m = re.compile(r"^[A-Za-z_]\w*:", re.M).search(code, start + len(func) + 1)
    end = m.start() if m else len(code)
    body = code[start:end]
    names = set(re.findall(r"^\.(\w+):", body, re.M))
    body = re.sub(r"(?<![\w.])\.(\w+)\b",
                  lambda mm: prefix + mm.group(1) if mm.group(1) in names else mm.group(0), body)
    return code[:start] + body + code[end:]


def latch165(code):
    """Mapper 165: one latch for both halves, set only by tiles $FD/$FE of
    the $1000 pattern table. The MMC2 code with both latch bits moved
    together (0: FD, 3: FE)."""
    def sub(old, new):
        nonlocal code
        if old not in code:
            raise ValueError("latch165: the MMC2 code changed: " + old.splitlines()[0])
        code = code.replace(old, new)
    sub("""    moveq   #0,d0
    btst    #4,rg_ctrl
    beq.s   .h
    moveq   #1,d0
.h:
    move.b  bg_lst,d1
    bclr    d0,d1
    cmpi.b  #$FE,d4
    bne.s   .fd
    bset    d0,d1
.fd:
    move.b  d1,bg_lst""", """    move.b  bg_lst,d1
    btst    #4,rg_ctrl          ; only the $1000 table sets the latch
    beq.s   bg_fill
    moveq   #0,d1
    cmpi.b  #$FE,d4
    bne.s   .fd
    moveq   #3,d1
.fd:
    move.b  d1,bg_lst""")
    sub("""    moveq   #1,d0               ; the half the background uses
    tst.b   d3
    bne.s   .h1
    move.w  d4,d0               ; $0000: only $0FD8/$0FE8, the tile's first line
    andi.w  #$7000,d0
    bne.s   .se
    moveq   #0,d0
.h1:
    bclr    d0,d7
    cmpi.b  #$FE,d6
    bne.s   .se
    bset    d0,d7""", """    tst.b   d3                  ; only the $1000 table sets the latch
    beq.s   .se
    moveq   #0,d7
    cmpi.b  #$FE,d6
    bne.s   .se
    moveq   #3,d7""")
    sub("""    move.b  2(a0),d2
    bclr    d2,d7
    tst.b   3(a0)
    beq.s   .se1
    bset    d2,d7""", """    moveq   #0,d7
    tst.b   3(a0)
    beq.s   .se1
    moveq   #3,d7""")
    sub("""    move.b  2(a0),d0
    bclr    d0,d7
    tst.b   3(a0)
    beq.s   .se3
    bset    d0,d7""", """    moveq   #0,d7
    tst.b   3(a0)
    beq.s   .se3
    moveq   #3,d7""")
    sub("""    cmpi.w  #$0FD8,d6
    beq.s   .l0fd
    cmpi.w  #$0FE8,d6
    beq.s   .l0fe
    andi.w  #$1FF8,d6
    cmpi.w  #$1FD8,d6
    beq.s   .l1fd
    cmpi.w  #$1FE8,d6
    bne.s   .r
    bset    #1,lat_start
    bra.s   .r
.l1fd:
    bclr    #1,lat_start
    bra.s   .r
.l0fd:
    bclr    #0,lat_start
    bra.s   .r
.l0fe:
    bset    #0,lat_start""", """    andi.w  #$1FF0,d6           ; $1FD0-$1FDF: FD, $1FE0-$1FEF: FE
    cmpi.w  #$1FD0,d6
    bne.s   .fe
    clr.b   lat_start
    bra.s   .r
.fe:
    cmpi.w  #$1FE0,d6
    bne.s   .r
    move.b  #3,lat_start""")
    sub(""".add:
    move.l  a1,a2""", """.add:
    tst.b   d2                  ; (sprites from the $0000 table: no)
    beq.s   .n
    move.l  a1,a2""")
    return code


# the code at the @@...@@ marks when the CHR is RAM or one 8 KB ROM bank
CHR_MARKS_PLAIN = {
    "BS_BASE": """    lea     chr,a2
    btst    #4,rg_ctrl
    beq.s   .b0
    lea     $1000(a2),a2
.b0:""",
    "BS_TILE": """    lsl.w   #4,d4
    lea     0(a2,d4.w),a5""",
    "BS_BLANK": "a2",
    "KHI_LAT": "",
    "SPR_PAGE": "",
    "SC_KB": "",
    "SC_SRC": """    lea     chr,a2
    adda.w  d5,a2""",
    "VP_CHR": """    lea     chr,a0
    adda.w  d6,a0
    rts""",
    "RF_CHR": "",
    "CHR_MASK": "$1F",
    "RG_TOP": "",
    "RG_BOT": "",
    "IRQ_RUN": "",
}


MMC3_WRITE = """mapper_write:
    move.w  d6,d5
    rol.w   #3,d5
    andi.w  #3,d5               ; 0: $8000, 1: $A000, 2: $C000, 3: $E000
    btst    #0,d6
    bne.s   .odd
    tst.b   d5
    beq.s   .sel
    cmpi.b  #1,d5
    beq.s   .mir
    cmpi.b  #2,d5
    beq.s   .latch
    sf      irq_on              ; $E000: IRQ off (and acknowledged)
    bra.s   .out
.sel:
    move.b  d7,mmc3_sel
    bra.s   .out
.mir:
    moveq   #2,d6
    btst    #0,d7
    beq.s   .v
    moveq   #3,d6
.v:
    bsr.w   set_mirroring
    bra.s   .out
.latch:
    move.b  d7,irq_latch
    bra.s   .out
.odd:
    tst.b   d5
    beq.s   .data
    cmpi.b  #2,d5
    beq.s   .reload
    cmpi.b  #3,d5
    bne.s   .out                ; $A001: RAM protect, nothing to do
    st      irq_on
    bra.s   .out
.reload:
    st      irq_reload
    bra.s   .out
.data:
    moveq   #7,d5
    and.b   mmc3_sel,d5
    cmpi.b  #6,d5
    bcs.s   .chr
    beq.s   .r6
    move.b  d7,d6
    bsr.w   set_bank2
    bra.s   .out
.r6:
    move.b  d7,d6
    bsr.w   set_bank
    bra.s   .out
.chr:
    lea     chr_regs,a0
    move.b  d7,0(a0,d5.w)
.out:
    movem.l (sp)+,a0-a1
    movem.l (sp)+,d5-d6
    rts
"""

CHR3_CODE = """
; ---------------------------------------------------------------------------
; CHR ROM banks (MMC3): chr_regs R0-R5 = two 2 KB and four 1 KB banks
; (which half they are in: bit 7 of the bank select). chr_top = the eight
; 1 KB pages at the start of the frame (after the NMI), chr_bot = below
; the split the IRQ handler makes; cur_pg = the set the part being drawn
; uses.
; ---------------------------------------------------------------------------

; chr_pages3: a0 = 8 longs <- where each 1 KB of the pattern tables is now
chr_pages3:
    movem.l d0-d2/a1-a2,-(sp)
    lea     chr_regs,a1
    move.b  mmc3_sel,d2
    movea.l a0,a2               ; R0 and R1: the half bit 7 picks
    btst    #7,d2
    beq.s   .a
    lea     16(a0),a2
.a:
    moveq   #0,d0
    move.b  (a1),d0
    andi.w  #$FE,d0
    bsr.s   .put
    addq.w  #1,d0
    bsr.s   .put
    moveq   #0,d0
    move.b  1(a1),d0
    andi.w  #$FE,d0
    bsr.s   .put
    addq.w  #1,d0
    bsr.s   .put
    lea     16(a0),a2           ; R2-R5: the other half
    btst    #7,d2
    beq.s   .b
    movea.l a0,a2
.b:
    moveq   #0,d0
    move.b  2(a1),d0
    bsr.s   .put
    moveq   #0,d0
    move.b  3(a1),d0
    bsr.s   .put
    moveq   #0,d0
    move.b  4(a1),d0
    bsr.s   .put
    moveq   #0,d0
    move.b  5(a1),d0
    bsr.s   .put
    movem.l (sp)+,d0-d2/a1-a2
    rts
.put:
    move.w  d0,-(sp)
    andi.w  #@@CHR_MASK@@,d0
    bsr.w   chr_get3
    move.l  d1,(a2)+
    move.w  (sp)+,d0
    rts

; chr_ptr3: d6.w = PPU address below $2000 -> a0 = its byte (banks now)
chr_ptr3:
    movem.l d0/a1,-(sp)
    lea     chr_tmp,a0
    bsr.w   chr_pages3
    move.w  d6,d0
    rol.w   #6,d0
    andi.w  #7,d0
    lsl.w   #2,d0
    movea.l 0(a0,d0.w),a0
    move.w  d6,d0
    andi.w  #$3FF,d0
    adda.w  d0,a0
    movem.l (sp)+,d0/a1
    rts

; spr_page3: d5.w = pattern offset ($0000-$1FFF), a0 = the sprite's OAM
; entry -> sc_ptr, sc_kb (the 1 KB bank, for the cache key); the banks of
; the part of the picture its top line is in
spr_page3:
    movem.l d0/a1,-(sp)
    lea     chr_top,a1
    tst.b   cur_par+1
    beq.s   .top
    moveq   #0,d0
    move.b  (a0),d0
    addq.w  #1,d0
    cmp.w   cur_par+2,d0
    bcs.s   .top
    lea     chr_bot,a1
.top:
    move.w  d5,d0
    rol.w   #6,d0
    andi.w  #7,d0
    lsl.w   #2,d0
    move.l  0(a1,d0.w),d0
    move.l  d0,a1
    cmpi.l  #cslots,d0
    bcc.s   .sl
    subi.l  #chrbank0,d0        ; a page as it is: its number
    bra.s   .k
.sl:
    subi.l  #cslots-$20000,d0   ; in a slot: 128 + the slot
.k:
    lsr.l   #8,d0
    lsr.l   #2,d0
    move.w  d0,sc_kb
    move.w  d5,d0
    andi.w  #$3FF,d0
    adda.w  d0,a1
    move.l  a1,sc_ptr
    movem.l (sp)+,d0/a1
    rts

; chr_chk: when either set of banks differs from the last picture's, draw
; everything again
chr_chk:
    movem.l d0-d2/a0-a1,-(sp)
    lea     chr_top,a0
    lea     chr_old3,a1
    moveq   #15,d0
    moveq   #0,d2
.c:
    move.l  (a0)+,d1
    cmp.l   (a1),d1
    beq.s   .s
    move.l  d1,(a1)
    moveq   #1,d2
.s:
    addq.l  #4,a1
    dbra    d0,.c
    tst.w   d2
    beq.s   .r
    st      chr_dirty
.r:
    movem.l (sp)+,d0-d2/a0-a1
    rts
"""

# MMC3: after the NMI, the scanline IRQs of the frame. The first one makes
# the split (from the line it comes on: the latch, counted from the
# pre-render line); the handler's scroll writes go below it, and the CHR
# banks it (and any IRQ after it) leaves are used there.
IRQ_RUN = """    addq.w  #1,cclock
    lea     chr_top,a0          ; the banks the frame starts with
    bsr.w   chr_pages3
    lea     chr_bot,a0
    bsr.w   chr_pages3
    clr.w   irq_line
    move.w  #2,irq_n            ; at most three IRQs a frame
.irq:
    tst.b   irq_on
    beq.s   .irqd
    moveq   #0,d0
    move.b  irq_latch,d0
    beq.s   .irqd               ; (0: an IRQ every line; not done)
    tst.w   irq_line
    beq.s   .first
    addq.w  #1,d0
.first:
    add.w   irq_line,d0
    cmpi.w  #240,d0
    bcc.s   .irqd
    move.w  d0,irq_line
    sf      irq_reload
    tst.b   split_flag
    bne.s   .s2
    st      split_flag
    sf      wrote2006
    move.w  d0,split_y
.s2:
    st      in_nmi
    movem.l (sp),d0-d7/a0-a6
    subq.b  #3,d6
@@IRQ_CALL@@
    sf      in_nmi
    lea     chr_bot,a0
    bsr.w   chr_pages3
    subq.w  #1,irq_n
    bpl.s   .irq
.irqd:"""
