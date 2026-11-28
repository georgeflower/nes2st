"""A small LZ77 for ROM banks the ST program keeps packed (see the bank
plan in build.py), simple enough for a short 68000 unpacker (lz_unpack in
runtime_st.py).

Stream of tokens:
    0LLLLLLL  L + 1 literal bytes follow (1..128)
    10LLLLLL  copy L + 2 bytes (2..65) from 1..256 back: one offset byte (off - 1)
    11LLLLLL  copy L + 3 bytes (3..66) from 1..32768 back: two offset bytes
              (big-endian, off - 1)
The unpacker stops after a known number of bytes (16384 for a bank). The
packer parses optimally (fewest packed bytes) over the matches it finds.
"""

MAX_LIT = 128
NEAR_MIN, NEAR_MAX, NEAR_OFF = 2, 65, 256
FAR_MIN, FAR_MAX, FAR_OFF = 3, 66, 32768
CHAIN = 64


def _matches(data):
    """For each position: [(length, offset)], longer ones later."""
    n = len(data)
    heads = {}
    out = [None] * n
    for i in range(n):
        found = []
        if i + 2 <= n:
            key = data[i:i + 2]
            lst = heads.get(key)
            if lst:
                best = 0
                near_done = False
                for p in reversed(lst[-CHAIN:]):
                    off = i - p
                    if off > FAR_OFF:
                        break
                    lim = min(FAR_MAX, n - i)
                    ln = 2
                    while ln < lim and data[p + ln] == data[i + ln]:
                        ln += 1
                    if off <= NEAR_OFF and not near_done:
                        found.append((ln, off))
                        near_done = True
                        best = max(best, ln)
                    elif ln > best:
                        best = ln
                        found.append((ln, off))
                    if ln == lim:
                        break
            heads.setdefault(key, []).append(i)
        out[i] = found
    return out


def pack(data):
    data = bytes(data)
    n = len(data)
    ms = _matches(data)
    INF = 1 << 30
    cost = [INF] * (n + 1)      # packed bytes for data[i:]
    step = [None] * (n + 1)
    cost[n] = 0
    for i in range(n - 1, -1, -1):
        best, how = INF, None
        for k in range(1, min(MAX_LIT, n - i) + 1):
            c = 1 + k + cost[i + k]
            if c < best:
                best, how = c, ("lit", k)
        for ln, off in ms[i]:
            if off <= NEAR_OFF:
                for l2 in range(NEAR_MIN, min(ln, NEAR_MAX) + 1):
                    c = 2 + cost[i + l2]
                    if c < best:
                        best, how = c, ("near", l2, off)
            for l2 in range(FAR_MIN, min(ln, FAR_MAX) + 1):
                c = 3 + cost[i + l2]
                if c < best:
                    best, how = c, ("far", l2, off)
        cost[i], step[i] = best, how
    out = bytearray()
    i = 0
    while i < n:
        s = step[i]
        if s[0] == "lit":
            k = s[1]
            out.append(k - 1)
            out.extend(data[i:i + k])
            i += k
        elif s[0] == "near":
            out.append(0x80 | (s[1] - NEAR_MIN))
            out.append(s[2] - 1)
            i += s[1]
        else:
            out.append(0xC0 | (s[1] - FAR_MIN))
            out.extend((s[2] - 1).to_bytes(2, "big"))
            i += s[1]
    return bytes(out)


def unpack(packed, n):
    out = bytearray()
    i = 0
    while len(out) < n:
        t = packed[i]
        i += 1
        if t < 0x80:
            out += packed[i:i + t + 1]
            i += t + 1
            continue
        if t < 0xC0:
            ln, off = (t & 0x3F) + NEAR_MIN, packed[i] + 1
            i += 1
        else:
            ln, off = (t & 0x3F) + FAR_MIN, ((packed[i] << 8) | packed[i + 1]) + 1
            i += 2
        for _ in range(ln):
            out.append(out[-off])
    return bytes(out[:n])
