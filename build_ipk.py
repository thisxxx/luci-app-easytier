# -*- coding: utf-8 -*-
"""Build luci-app-easytier (all-arch) .ipk for OpenWrt/ImmortalWrt from this repo.

ipk = gzip( tar[ debian-binary, data.tar.gz, control.tar.gz ] )  -- opkg format.
No OpenWrt SDK needed: this package is pure Lua/shell/config (LUCI_PKGARCH:=all).
Also compiles po/zh_Hans/easytier.po -> luci/i18n/easytier.zh-cn.lmo.
"""
import io, os, re, struct, sys, tarfile, gzip, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "luci-app-easytier")
OUT_DIR = r"D:\luci-app-easytier"
VERSION = "2.7.0-pg12"
# 把 easytier-core / easytier-cli 放进这个目录即可一并打进 ipk（可选）
BIN_DIR = os.environ.get("ET_BIN_DIR") or os.path.join(OUT_DIR, "bin")

LUA = "usr/lib/lua/luci"

# ELF e_machine -> OpenWrt 架构名（含二进制时用真实架构，否则 all）
ELF_ARCH = {3: "i386", 8: "mips", 20: "ppc", 40: "arm",
            62: "x86_64", 183: "aarch64", 243: "riscv64"}


def detect_arch(path):
    """读 ELF header 的 e_machine（小端/大端），返回 OpenWrt 架构名。"""
    try:
        with open(path, "rb") as f:
            h = f.read(20)
        if h[:4] != b"\x7fELF":
            return None
        little = h[5] == 1
        machine = int.from_bytes(h[18:20], "little" if little else "big")
        name = ELF_ARCH.get(machine)
        if name == "mips":
            return "mipsel" if little else "mips"
        return name
    except Exception:
        return None

# (source under repo, install path inside ipk, mode)
FILES = []
for root, _, names in os.walk(os.path.join(APP, "luasrc")):
    for n in names:
        src = os.path.join(root, n)
        rel = os.path.relpath(src, os.path.join(APP, "luasrc")).replace("\\", "/")
        FILES.append((src, f"{LUA}/{rel}", 0o644))
for root, _, names in os.walk(os.path.join(APP, "root")):
    for n in names:
        src = os.path.join(root, n)
        rel = os.path.relpath(src, os.path.join(APP, "root")).replace("\\", "/")
        mode = 0o755 if ("init.d" in rel or "uci-defaults" in rel or rel.endswith(".sh")) else 0o644
        FILES.append((src, rel, mode))
# scripts in usr/share handled above via root/ tree; rpcd acl json also included there.

def make_control(arch):
    bundled = arch != "all"
    depends = "libc, luci-base, luci-compat"
    desc = "LuCI support for EasyTier 2.7.0 FULL (private-group allow list + foreign-network view)."
    if bundled:
        desc += " Bundles easytier-core / easytier-cli."
    else:
        desc += " Install easytier-core / easytier-cli separately."
    return f"""Package: luci-app-easytier
Version: {VERSION}
Depends: {depends}
Architecture: {arch}
Installed-Size: 256
Maintainer: thisxxx
Description: {desc}
"""

# opkg 只能备份具体文件；写目录会在 copy_file 阶段报 "omitting directory" 并安装失败
CONFFILES = "/etc/config/easytier\n/etc/easytier/config.toml\n"

POSTINST = """#!/bin/sh
chmod +x /etc/init.d/easytier 2>/dev/null
rm -rf /tmp/luci-indexcache /tmp/luci-modulecache 2>/dev/null
exit 0
"""

PRERM = """#!/bin/sh
[ -f /etc/config/easytier ] && cp -f /etc/config/easytier /tmp/easytier_backup 2>/dev/null
[ -d /etc/easytier ] && cp -rf /etc/easytier /tmp/et_config_backup 2>/dev/null
exit 0
"""


def unquote_po(s):
    # decode a single po quoted string (with escapes)
    s = s.strip()
    if s.startswith('"') and s.endswith('"'):
        body = s[1:-1]
    else:
        body = s
    return (body.replace('\\n', '\n').replace('\\t', '\t')
            .replace('\\"', '"').replace('\\\\', '\\'))


def parse_po(path):
    """Return list of (msgid, msgstr); skip header (empty msgid)."""
    entries = []
    msgid = msgstr = None
    mode = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if line.startswith("msgid "):
                if msgid is not None and msgstr is not None:
                    entries.append((msgid, msgstr))
                msgid = unquote_po(line[6:])
                msgstr = None
                mode = "id"
            elif line.startswith("msgstr "):
                msgstr = unquote_po(line[7:])
                mode = "str"
            elif line.startswith('"'):
                chunk = unquote_po(line)
                if mode == "id":
                    msgid += chunk
                elif mode == "str":
                    msgstr = (msgstr or "") + chunk
        if msgid is not None and msgstr is not None:
            entries.append((msgid, msgstr))
    return [(i, s) for i, s in entries if i != "" and s != ""]


def compile_lmo(entries):
    """LuCI lmo: b'\\xde\\x03\\x1b\\x00' + for each: u32 idlen, u32 strlen, id, str, NUL."""
    out = bytearray(b"\xde\x03\x1b\x00")
    for msgid, msgstr in entries:
        ib = msgid.encode("utf-8") + b"\x00"
        sb = msgstr.encode("utf-8") + b"\x00"
        out += struct.pack("<II", len(ib), len(sb)) + ib + sb
    return bytes(out)


def tar_gz(build):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as tf:
        build(tf)
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=9) as g:
        g.write(raw.getvalue())
    return buf.getvalue()


def add(tf, name, data, mode, mtime=0):
    info = tarfile.TarInfo("./" + name)
    if isinstance(data, bytes):
        info.size = len(data)
        stream = io.BytesIO(data)
    else:
        info.size = os.path.getsize(data)
        stream = open(data, "rb")
    info.mode = mode
    info.mtime = mtime
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    tf.addfile(info, stream)


def add_dir(tf, name, mtime=0):
    info = tarfile.TarInfo("./" + name if name else ".")
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    info.mtime = mtime
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    tf.addfile(info)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    po = os.path.join(APP, "po/zh_Hans/easytier.po")
    # 优先使用新格式 lmo（ImmortalWrt 23.05 LuCI 只认此格式），
    # 由 po2lmo_new.py 从 po 生成；找不到时才回退到旧的 compile_lmo。
    new_lmo = os.path.join(OUT_DIR, "i18n", "easytier.zh-cn.lmo")
    if os.path.isfile(new_lmo):
        lmo_src = new_lmo
        lmo_len = os.path.getsize(new_lmo)
        print(f"i18n: using new-format lmo {new_lmo} ({lmo_len} B)")
    else:
        lmo_src = None
        lmo_len = 0
        lmo = compile_lmo(parse_po(po)) if os.path.exists(po) else None
        if lmo:
            # write temp lmo outside app tree
            lmo_src = os.path.join(HERE, "_easytier.zh-cn.lmo")
            with open(lmo_src, "wb") as f:
                f.write(lmo)
            lmo_len = len(lmo)

    files = list(FILES)
    if lmo_src:
        files.append((lmo_src, f"{LUA}/i18n/easytier.zh-cn.lmo", 0o644))
        print(f"i18n: {lmo_len} B lmo")

    # 可选：把 easytier-core / easytier-cli 一并打进 /usr/bin/
    bin_srcs = {}
    for bn in ("easytier-core", "easytier-cli"):
        p = os.path.join(BIN_DIR, bn)
        if os.path.isfile(p):
            bin_srcs[bn] = p
    arch = "all"
    if bin_srcs:
        archs = {detect_arch(p) for p in bin_srcs.values()} - {None}
        if len(archs) == 1:
            arch = archs.pop()
        elif len(archs) > 1:
            sys.exit("core/cli 架构不一致: " + ", ".join(sorted(archs)))
        else:
            sys.exit("无法识别二进制架构（不是合法 ELF）")
        for bn, p in bin_srcs.items():
            files.append((p, f"usr/bin/{bn}", 0o755))
        print(f"bundled binaries: {', '.join(bin_srcs)} (arch={arch})")

    def data_tar_build(tf):
        add_dir(tf, "")
        seen = set()
        for src, arc, mode in files:
            parts = arc.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                d = "/".join(parts[:i])
                if d not in seen:
                    seen.add(d)
                    add_dir(tf, d)
            add(tf, arc, src, mode)

    def control_tar_build(tf):
        add_dir(tf, "")
        add(tf, "control", make_control(arch).encode(), 0o644)
        add(tf, "conffiles", CONFFILES.encode(), 0o644)
        add(tf, "postinst", POSTINST.encode(), 0o755)
        add(tf, "prerm", PRERM.encode(), 0o755)

    dat = tar_gz(data_tar_build)
    ctl = tar_gz(control_tar_build)

    def outer(tf):
        add(tf, "debian-binary", b"2.0\n", 0o644)
        add(tf, "data.tar.gz", dat, 0o644)
        add(tf, "control.tar.gz", ctl, 0o644)

    blob = tar_gz(outer)
    out = os.path.join(OUT_DIR, f"luci-app-easytier_{VERSION}_{arch}.ipk")
    with open(out, "wb") as f:
        f.write(blob)
    print(f"packed {len(files)} data files")
    print(f"wrote {out} ({len(blob)} B)")


if __name__ == "__main__":
    main()
