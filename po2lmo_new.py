#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
po2lmo_new.py - 生成 ImmortalWrt 23.05 / OpenWrt LuCI 新格式 lmo (Lua Machine Objects)

与官方 modules/luci-base/src/po2lmo.c + lib/lmo.c 逐字节兼容。

新格式 lmo 布局（全部 u32 大端）:
    [payload: 每条 msgstr 的原始字节 + 补齐到 4 字节边界的 NUL]
    [index: 按 key_id 升序排列的条目, 每条 16 字节:
        key_id  = sfh_hash(msgid, len(msgid))     # 即设备 parser.hash(msgid)
        val_id  = plural_num + 1                 # 单数条目恒为 1
        offset  = 该 msgstr 在 payload 中的偏移
        length  = msgstr 的字节长度
    ]
    [尾部 4 字节: index 起始偏移 (= payload 长度)]

hash 算法 (Paul Hsieh SuperFastHash, 已本地逆向验证与设备 parser.hash 完全一致):
    h = init = len(data) 起算, 16 位读取用小端, 末尾 avalanche。

用法:
    python po2lmo_new.py input.po output.lmo
    python po2lmo_new.py -d file.lmo        # dump/校验已有 lmo
"""

import struct
import sys

MASK = 0xffffffff


def sfh_hash(data: bytes, init: int) -> int:
    """Paul Hsieh SuperFastHash, 与 lib/lmo.c 的 sfh_hash(data, len, init) 一致。"""
    length = len(data)
    if length <= 0:
        return 0
    h = init & MASK
    rem = length & 3
    n = length >> 2
    i = 0

    def get16(p):
        return data[p] | (data[p + 1] << 8)  # 小端 16 位

    for _ in range(n):
        h = (h + get16(i)) & MASK
        tmp = ((get16(i + 2) << 11) ^ h) & MASK
        h = ((h << 16) ^ tmp) & MASK
        i += 4
        h = (h + (h >> 11)) & MASK

    if rem == 3:
        h = (h + get16(i)) & MASK
        h ^= (h << 16) & MASK
        b = data[i + 2] - 256 if data[i + 2] >= 128 else data[i + 2]
        h = (h ^ ((b << 18) & MASK)) & MASK
        h = (h + (h >> 11)) & MASK
    elif rem == 2:
        h = (h + get16(i)) & MASK
        h ^= (h << 11) & MASK
        h = (h + (h >> 17)) & MASK
    elif rem == 1:
        b = data[i] - 256 if data[i] >= 128 else data[i]
        h = (h + b) & MASK
        h ^= (h << 10) & MASK
        h = (h + (h >> 1)) & MASK

    h ^= (h << 3) & MASK
    h = (h + (h >> 5)) & MASK
    h ^= (h << 4) & MASK
    h = (h + (h >> 17)) & MASK
    h ^= (h << 25) & MASK
    h = (h + (h >> 6)) & MASK
    return h


def key_hash(s: bytes) -> int:
    """po2lmo.c: key_id = sfh_hash(key, strlen(key), strlen(key))"""
    return sfh_hash(s, len(s))


def extract_string(line: str):
    """po2lmo.c extract_string() 的等价实现。返回 bytes 或 None。

    注意: \\n 等转义保留反斜杠原样; 只有 \\\" 和 \\\\ 去掉反斜杠。
    """
    if line.startswith('#'):
        return None
    off = -1
    esc = False
    out = bytearray()
    for pos, ch in enumerate(line):
        if off == -1:
            if ch == '"':
                off = pos + 1
            continue
        if esc:
            if ch not in ('"', '\\'):
                out += b'\\'  # 保留 \n 之类里的反斜杠
            out += ch.encode("utf-8")
            esc = False
        elif ch == '\\':
            out += b'\\'
            esc = True
        elif ch != '"':
            out += ch.encode("utf-8")
        else:
            break
    return bytes(out) if off > -1 else None


def parse_po(path: str):
    """返回 [(msgid_bytes, msgstr_bytes, plural_num, ctxt_bytes), ...]"""
    entries = []
    cur = {"id": None, "str": {}, "ctxt": None, "plural": None,
           "target": None}

    def flush():
        mid = cur["id"]
        vals = cur["str"]
        if mid and vals.get(0):
            entries.append((bytes(mid), bytes(vals[0]),
                            cur["plural"] if cur["plural"] is not None else 0,
                            cur["ctxt"]))
        cur.update(id=None, str={}, ctxt=None, plural=None, target=None)

    def assign(part):
        if not part:
            return
        t = cur["target"]
        if t == "id":
            cur["id"] = bytearray(part) if cur["id"] is None else cur["id"] + part
        elif t == "str":
            idx = cur["plural"] if cur["plural"] is not None else 0
            d = cur["str"]
            d[idx] = bytearray(part) if idx not in d else d[idx] + part
        elif t == "ctxt":
            cur["ctxt"] = bytearray(part) if cur["ctxt"] is None else cur["ctxt"] + part

    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n")
            if line.startswith('msgctxt "'):
                flush()
                cur["target"] = "ctxt"
                assign(extract_string(line[len('msgctxt '):]))
            elif line.startswith('msgid "'):
                flush()
                cur["target"] = "id"
                assign(extract_string(line[len('msgid '):]))
            elif line.startswith('msgid_plural "'):
                cur["target"] = "plural"
            elif line.startswith('msgstr "') or line.startswith('msgstr['):
                if line.startswith("msgstr["):
                    end = line.index("]")
                    cur["plural"] = int(line[7:end])
                else:
                    cur["plural"] = 0
                cur["target"] = "str"
                assign(extract_string(line[7:] if line.startswith('msgstr "')
                                      else line[end + 1:]))
            else:
                if cur["target"]:
                    assign(extract_string(line))
    flush()
    return entries


def build_lmo(entries):
    payload = bytearray()
    index = []
    skipped = 0
    for msgid, msgstr, plural_num, ctxt in entries:
        # po2lmo.c 的 key 构造（本仓库 po 无 msgctxt/复数，走 else 分支）
        key = msgid
        kid = key_hash(key)
        vid = key_hash(msgstr)
        if kid == vid:            # po2lmo.c: 原文与译文相同则跳过
            skipped += 1
            continue
        off = len(payload)
        index.append([kid, plural_num + 1, off, len(msgstr), msgstr])
        payload += msgstr
        pad = (4 - (len(msgstr) % 4)) % 4
        payload += b"\x00" * pad

    index.sort(key=lambda e: e[0])   # qsort by key_id
    out = bytearray(payload)
    for kid, val_id, off, length, _ in index:
        out += struct.pack(">IIII", kid, val_id, off, length)
    out += struct.pack(">I", len(payload))   # 尾部 index offset
    return bytes(out), len(index), skipped


def dump_lmo(path: str):
    raw = open(path, "rb").read()
    if len(raw) < 4:
        raise ValueError("文件过短")
    (idx_offset,) = struct.unpack(">I", raw[-4:])
    n = (len(raw) - idx_offset - 4) // 16
    print(f"file: {len(raw)} bytes, index@{idx_offset} (0x{idx_offset:x}), {n} entries")
    for i in range(min(n, 20)):
        kid, vid, off, ln = struct.unpack(">IIII", raw[idx_offset + i * 16:
                                                        idx_offset + (i + 1) * 16])
        val = raw[off:off + ln]
        print(f"  [{i:3d}] key={kid:08x} val_id={vid} off={off:6d} len={ln:3d} : "
              f"{val.decode('utf-8', 'replace')!r}")
    if n > 20:
        print(f"  ... ({n - 20} more)")
    return n


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "-d":
        dump_lmo(sys.argv[2])
        return
    if len(sys.argv) != 3:
        print(f"Usage: {sys.argv[0]} input.po output.lmo | -d file.lmo",
              file=sys.stderr)
        sys.exit(1)

    # 自检：确认本地 hash 与设备 parser.hash 一致
    assert key_hash(b"Edit") == 0x000e380f, "sfh_hash 自检失败"
    assert key_hash(b"Unknown") == 0x005ae384, "sfh_hash 自检失败"
    assert key_hash(b"Connection Info") == 0x010c6fab, "sfh_hash 自检失败"

    entries = parse_po(sys.argv[1])
    blob, n, skipped = build_lmo(entries)
    with open(sys.argv[2], "wb") as f:
        f.write(blob)
    print(f"wrote {sys.argv[2]}: {len(blob)} bytes, {n} entries "
          f"from {len(entries)} po entries (skipped {skipped} untranslated)")


if __name__ == "__main__":
    main()
