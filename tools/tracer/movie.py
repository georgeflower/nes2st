"""Reading emulator movies as button input.

FCEUX .fm2 (text form): header lines "key value", then one line per frame:

    |commands|RLDUTSBA|RLDUTSBA|expansion|

A button is held when its letter is anything but '.' or a space. Only
player 1 is used. The movie must start at power-on (no "savestate").
"""

from .nes import BUTTONS

FM2_ORDER = ["RIGHT", "LEFT", "DOWN", "UP", "START", "SELECT", "B", "A"]


class MovieError(Exception):
    pass


class Movie:
    def __init__(self):
        self.header = {}
        self.frames = []        # button mask per frame, player 1
        self.notes = []         # things worth telling the user

    @property
    def pal(self):
        return self.header.get("palFlag", "0") == "1"

    def events(self, offset=0):
        """(frame, buttons) at each change, frames moved by `offset`."""
        out, prev = [], None
        for f, mask in enumerate(self.frames):
            if mask != prev:
                g = f + offset
                if g >= 0:
                    out.append((g, mask))
                elif out:
                    out[0] = (0, mask)
                else:
                    out.append((0, mask))
                prev = mask
        return out


def read_fm2(text, name="movie"):
    m = Movie()
    p2_used = resets = 0
    for n, line in enumerate(text.splitlines(), 1):
        line = line.rstrip("\r\n")
        if not line.strip():
            continue
        if not line.startswith("|"):
            key, _, value = line.partition(" ")
            m.header[key] = value.strip()
            if key == "binary" and value.strip() == "1":
                raise MovieError(f"{name}: binary .fm2 input is not supported; "
                                 f"save the movie as text in FCEUX")
            if key == "savestate":
                raise MovieError(f"{name}: the movie starts from a savestate, not "
                                 f"from power-on; it cannot be replayed from reset")
            continue
        fields = line.split("|")
        # "", commands, port0, port1, [port2], ""
        if len(fields) < 4:
            raise MovieError(f"{name}:{n}: not an input line")
        try:
            cmd = int(fields[1] or "0")
        except ValueError:
            raise MovieError(f"{name}:{n}: bad command field {fields[1]!r}")
        if cmd & 3 and len(m.frames) > 0:
            resets += 1
        mask = 0
        pad = fields[2]
        if pad:
            if len(pad) != 8:
                raise MovieError(f"{name}:{n}: player 1 field should have 8 buttons")
            for ch, btn in zip(pad, FM2_ORDER):
                if ch not in ". ":
                    mask |= BUTTONS[btn]
        if fields[3].strip(". "):
            p2_used += 1
        m.frames.append(mask)
    if not m.frames:
        raise MovieError(f"{name}: no input lines")
    if m.header.get("port0", "1") != "1":
        m.notes.append("player 1 is not a standard controller in this movie")
    if p2_used:
        m.notes.append(f"player 2 presses buttons on {p2_used} frames; only player 1 is used")
    if resets:
        m.notes.append(f"the movie resets the console {resets} time(s); resets are ignored, "
                       f"so it will go out of step after the first one")
    return m


def load_movie(path):
    with open(path, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-8-sig", errors="replace")
    return read_fm2(text, path)
