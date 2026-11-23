"""720 KB Atari ST floppy images (.ST: the raw sectors, 80 tracks, 2 sides,
9 sectors a track), FAT12 as TOS formats them, with folders."""

import time

SECTOR = 512
SECTORS = 1440
SPC = 2                       # sectors per cluster
FAT_SECTORS = 5
ROOT_ENTRIES = 112
ROOT_SECTORS = ROOT_ENTRIES * 32 // SECTOR
DATA_START = 1 + 2 * FAT_SECTORS + ROOT_SECTORS
CLUSTER = SPC * SECTOR
CLUSTERS = (SECTORS - DATA_START) // SPC


class DiskError(Exception):
    pass


def _name83(name):
    if name in (".", ".."):
        return name.ljust(11).encode()
    base, _, ext = name.upper().partition(".")
    if not base or len(base) > 8 or len(ext) > 3:
        raise DiskError(f"{name}: not an 8.3 name")
    return base.ljust(8).encode("ascii") + ext.ljust(3).encode("ascii")


def _stamp():
    t = time.localtime()
    tm = (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2)
    dt = ((t.tm_year - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday
    return tm, dt


def _entry(name, attr, cluster, size):
    tm, dt = _stamp()
    e = bytearray(32)
    e[0:11] = _name83(name)
    e[11] = attr
    e[22:24] = tm.to_bytes(2, "little")
    e[24:26] = dt.to_bytes(2, "little")
    e[26:28] = cluster.to_bytes(2, "little")
    e[28:32] = size.to_bytes(4, "little")
    return bytes(e)


def make_disk(files, label=None):
    """files: {"AUTO/GAME.PRG": bytes, "README.TXT": bytes}. Returns the image."""
    img = bytearray(SECTORS * SECTOR)
    fat = [0] * (CLUSTERS + 2)
    fat[0], fat[1] = 0xFF9, 0xFFF
    nxt = [2]

    def alloc(data):
        n = max(1, -(-len(data) // CLUSTER))
        first = nxt[0]
        if first + n - 2 > CLUSTERS:
            raise DiskError("the files do not fit on a 720 KB disk")
        for i in range(n):
            c = first + i
            fat[c] = c + 1 if i < n - 1 else 0xFFF
            off = (DATA_START + (c - 2) * SPC) * SECTOR
            img[off:off + CLUSTER] = data[i * CLUSTER:(i + 1) * CLUSTER].ljust(CLUSTER, b"\0")
        nxt[0] += n
        return first

    dirs = {}
    for path in files:
        parts = path.split("/")
        for i in range(1, len(parts)):
            dirs.setdefault("/".join(parts[:i]), [])
    root = []
    if label:
        root.append(_name83(label)[:11].ljust(11) + bytes([0x08]) + bytes(20))
    # folders hold one cluster of entries (32 files)
    dir_cluster = {d: None for d in dirs}
    for d in sorted(dirs, key=lambda s: s.count("/")):
        dir_cluster[d] = alloc(b"")
    for path, data in files.items():
        parts = path.split("/")
        c = alloc(data) if data else 0
        e = _entry(parts[-1], 0x00, c, len(data))
        parent = "/".join(parts[:-1])
        (dirs[parent] if parent else root).append(e)
    for d in dirs:
        parts = d.split("/")
        parent = "/".join(parts[:-1])
        (dirs[parent] if parent else root).append(_entry(parts[-1], 0x10, dir_cluster[d], 0))
    for d, entries in dirs.items():
        parent = "/".join(d.split("/")[:-1])
        body = _entry(".", 0x10, dir_cluster[d], 0) + \
            _entry("..", 0x10, dir_cluster[parent] if parent else 0, 0) + b"".join(entries)
        if len(body) > CLUSTER:
            raise DiskError(f"too many files in {d}")
        off = (DATA_START + (dir_cluster[d] - 2) * SPC) * SECTOR
        img[off:off + len(body)] = body
    if len(root) > ROOT_ENTRIES:
        raise DiskError("too many files in the root folder")
    off = (1 + 2 * FAT_SECTORS) * SECTOR
    rb = b"".join(root)
    img[off:off + len(rb)] = rb
    # FAT12, twice
    fb = bytearray(FAT_SECTORS * SECTOR)
    for i in range(0, len(fat) - 1, 2):
        a, b = fat[i], fat[i + 1]
        j = i * 3 // 2
        fb[j] = a & 0xFF
        fb[j + 1] = ((a >> 8) & 0x0F) | ((b & 0x0F) << 4)
        fb[j + 2] = b >> 4
    if len(fat) % 2:
        a = fat[-1]
        j = (len(fat) - 1) * 3 // 2
        fb[j] = a & 0xFF
        fb[j + 1] = (a >> 8) & 0x0F
    for k in range(2):
        o = (1 + k * FAT_SECTORS) * SECTOR
        img[o:o + len(fb)] = fb
    # boot sector with the BPB (not executable)
    bs = bytearray(SECTOR)
    bs[0:2] = b"\x60\x38"
    bs[2:8] = b"NES2ST"
    bs[8:11] = bytes((0x4E, 0x32, 0x53))
    bpb = [(11, 2, SECTOR), (13, 1, SPC), (14, 2, 1), (16, 1, 2), (17, 2, ROOT_ENTRIES),
           (19, 2, SECTORS), (21, 1, 0xF9), (22, 2, FAT_SECTORS), (24, 2, 9), (26, 2, 2),
           (28, 2, 0)]
    for o, n, v in bpb:
        bs[o:o + n] = v.to_bytes(n, "little")
    s = sum(int.from_bytes(bs[i:i + 2], "big") for i in range(0, SECTOR, 2)) & 0xFFFF
    if s == 0x1234:
        bs[510] ^= 1
    img[0:SECTOR] = bs
    return bytes(img)


def _fat_next(img, c):
    off = SECTOR + c * 3 // 2
    v = img[off] | (img[off + 1] << 8)
    return v >> 4 if c & 1 else v & 0xFFF


def _read_chain(img, c, size=None):
    out = bytearray()
    while 2 <= c < 0xFF8:
        off = (DATA_START + (c - 2) * SPC) * SECTOR
        out += img[off:off + CLUSTER]
        c = _fat_next(img, c)
    return bytes(out if size is None else out[:size])


def read_disk_file(img, path):
    """Reads a file back from an image made by make_disk (for checks)."""
    off = (1 + 2 * FAT_SECTORS) * SECTOR
    entries = img[off:off + ROOT_ENTRIES * 32]
    parts = path.split("/")
    for i, name in enumerate(parts):
        want = _name83(name)
        for k in range(0, len(entries), 32):
            e = entries[k:k + 32]
            if e[0:11] == want:
                c = int.from_bytes(e[26:28], "little")
                size = int.from_bytes(e[28:32], "little")
                if i == len(parts) - 1:
                    return _read_chain(img, c, size)
                entries = _read_chain(img, c)
                break
        else:
            raise DiskError(f"{path}: not found")
