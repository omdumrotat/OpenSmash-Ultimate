#!/usr/bin/env python3
"""Check, download, patch, conflict-sync, and rebuild HewDraw Remix (HDR) prereleases.

Applies all user-specific HDR compatibility patches automatically after an update:
  1. Symbol-collision self-binding on mods/hdr/plugin.nro (R_AARCH64_GLOB_DAT/ABS64 -> R_AARCH64_RELATIVE)
  2. mods/hdr/ui/param/menu/chara_icon_order.toml -> enabled = false (keeps CSK characters on CSS)
  3. Preserves custom info_melee layout.arc if unchanged in HDR
  4. Re-merges SUTE + HDR music/series/gametitle PRC databases via tools/prc.py if HDR updated them
  5. Re-applies hdr_conflict_backup and auto-resolves any NEW file conflicts introduced by the new HDR release
  6. Checks overriding fighter voice .nus3audio banks against HDR's .nus3audio tone counts and appends missing HDR tones
  7. Re-bakes mods/hdr-motion and compiles/links the updated hdr plugin into OpenSmash
"""
import collections
import filecmp
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import time
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import hdr
import launch_modes
import mods
import prc
import skyline
import std_plugins

R_ABS64, R_GLOB_DAT, R_RELATIVE = 257, 1025, 1027
DT_RELACOUNT = 0x6FFFFFF9

KNOWN_COLLIDING_SYMBOLS = {
    "get_param_int_hook",
    "get_param_float_hook",
    "set_online_latency",
    "ganon_status_transition",
    "read_melee_mode",
}

SKIP_EXT = (
    ".prcxml", ".prcx", ".stdatx", ".stprmx", ".xmsbt", ".patch3audio",
    ".motdiff", ".toml", ".yml", ".md", ".txt", ".webp", ".json",
)
SKIP_NAMES = {"plugin.nro", "bgm_property.bin"}
SUTE = launch_modes.SUTE
INFO_MELEE_REL = os.path.join("ui", "layout", "info", "info_melee", "info_melee", "layout.arc")


def _nro_dynamic_info(data):
    """Parse MOD0 dynamic table from an NRO buffer."""
    if len(data) < 0x100 or data[0x10:0x14] != b"NRO0":
        raise ValueError("not an NRO0 binary")
    mod0, = struct.unpack_from("<I", data, 4)
    if mod0 + 8 > len(data) or data[mod0:mod0 + 4] != b"MOD0":
        raise ValueError("missing MOD0 header")
    dyn = mod0 + struct.unpack_from("<i", data, mod0 + 4)[0]
    tags = collections.OrderedDict()
    relacount_off = None
    o = dyn
    while o + 16 <= len(data):
        t, v = struct.unpack_from("<qQ", data, o)
        if t == 0:
            break
        if t == DT_RELACOUNT:
            relacount_off = o + 8
        tags.setdefault(t, v)
        o += 16
    return tags, relacount_off


def nro_defined_exports(path):
    """Return set of globally defined symbol names exported by an NRO."""
    try:
        data = open(path, "rb").read()
        tags, _ = _nro_dynamic_info(data)
        symtab, strtab = tags.get(6), tags.get(5)
        if symtab is None or strtab is None:
            return set()
        # Bound symtab by the smallest dynamic offset strictly greater than symtab.
        end = min((v for v in tags.values() if isinstance(v, int) and v > symtab and v <= len(data)), default=len(data))
        out = set()
        for off in range(symtab, end - 23, 24):
            no, info, _oth, sh, _val, _sz = struct.unpack_from("<IBBHQQ", data, off)
            bind = info >> 4
            if sh != 0 and bind in (1, 2) and strtab + no < len(data):
                z = data.find(b"\0", strtab + no)
                if z > strtab + no:
                    out.add(data[strtab + no:z].decode("latin1"))
        return out
    except Exception:
        return set()


def detect_colliding_symbols(tree_root, hdr_nro_path):
    """Known collision symbols PLUS any defined export shared between hdr/plugin.nro and another plugin."""
    hdr_syms = nro_defined_exports(hdr_nro_path)
    other_syms = set()
    pdir = std_plugins.folder(tree_root)
    if os.path.isdir(pdir):
        for fn in os.listdir(pdir):
            if fn.lower().endswith(".nro"):
                other_syms |= nro_defined_exports(os.path.join(pdir, fn))
    mods_dir = os.path.join(tree_root, "mods")
    if os.path.isdir(mods_dir):
        for d in os.listdir(mods_dir):
            if d in launch_modes.HDR_MODS or d.startswith("."):
                continue
            pn = os.path.join(mods_dir, d, "plugin.nro")
            if os.path.isfile(pn):
                other_syms |= nro_defined_exports(pn)
    # Ignore standard Rust/allocator/Skyline symbols that should not be blindly rewritten.
    ignore_prefixes = ("_", "skyline", "nn", "arcrop", "smashline", "csk", "malloc", "free", "calloc", "realloc", "memcpy", "memset", "memmove", "memcmp", "strlen", "main")
    extra = {s for s in (hdr_syms & other_syms) if not s.startswith(ignore_prefixes)}
    return set(KNOWN_COLLIDING_SYMBOLS) | extra


def bind_self_nro(src_path, dst_path, names, log=print):
    """Rewrite self-referencing GLOB_DAT/ABS64 relocations for `names` to R_AARCH64_RELATIVE."""
    b = bytearray(open(src_path, "rb").read())
    tags, relacount_off = _nro_dynamic_info(b)
    if relacount_off is None:
        raise ValueError("no DT_RELACOUNT in NRO dynamic table")
    rela, relasz, symtab, strtab = tags[7], tags[8], tags[6], tags[5]

    def sym(i):
        no, info, oth, sh, val, sz = struct.unpack_from("<IBBHQQ", b, symtab + i * 24)
        return b[strtab + no:b.index(b"\0", strtab + no)].decode("latin1"), sh, val

    n = relasz // 24
    count, = struct.unpack_from("<Q", b, relacount_off)
    done = []
    for k in range(count, n):
        ro, info, add = struct.unpack_from("<QQq", b, rela + k * 24)
        typ, si = info & 0xFFFFFFFF, info >> 32
        if typ not in (R_GLOB_DAT, R_ABS64) or not si:
            continue
        name, sh, val = sym(si)
        if name not in names or sh == 0:
            continue
        first = bytes(b[rela + count * 24: rela + count * 24 + 24])
        b[rela + k * 24: rela + k * 24 + 24] = first
        struct.pack_into("<QQq", b, rela + count * 24, ro, R_RELATIVE, val + add)
        done.append(name)
        count += 1
    if done:
        struct.pack_into("<Q", b, relacount_off, count)
        tmp = dst_path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(b)
        os.replace(tmp, dst_path)
        log(f"Patched hdr/plugin.nro: self-bound {len(done)} relocation(s): {', '.join(sorted(set(done)))}")
    else:
        log("hdr/plugin.nro: no colliding self-referencing GLOB_DAT/ABS64 relocations left to patch")
    return sorted(set(done))


HDR_RELEASE_APIS = (
    "https://api.github.com/repos/HDR-Development/HDR-PreReleases/releases?per_page=10",
    "https://api.github.com/repos/HDR-Development/HDR-Releases/releases?per_page=10",
)
DELTA_ASSETS = ("to-beta.zip", "upgrade.zip")
ARM64_RET = 0xD65F03C0
ARM64_NOP = 0xD503201F


def _encode_arm64_bl(from_pc, to_pc):
    diff = to_pc - from_pc
    if diff % 4 != 0:
        raise ValueError(f"unaligned ARM64 BL target {to_pc:#x} from {from_pc:#x}")
    imm26 = diff // 4
    if not (-(1 << 25) <= imm26 < (1 << 25)):
        raise ValueError(f"ARM64 BL target {to_pc:#x} out of range from {from_pc:#x}")
    return 0x94000000 | (imm26 & 0x03FFFFFF)


def _decode_arm64_b_target(pc, w):
    imm26 = w & 0x03FFFFFF
    if imm26 & 0x02000000:
        imm26 -= 0x04000000
    return pc + imm26 * 4


def _is_str_q0_xn(w):
    """str q0, [xR] (unsigned offset 0, rt=0, rn!=sp)."""
    return (w & 0xFFFFFC1F) == 0x3D800000 and ((w >> 5) & 31) != 31


def _is_str_x_xn_10(w, rn):
    """str xK, [xR, #0x10] (unsigned offset 0x10)."""
    return (w & 0xFFFFFC00) == 0xF9000800 and ((w >> 5) & 31) == rn


def _is_ldr_q0_sp(w):
    """ldr q0, [sp, #imm] or ldur q0, [sp, #simm9]."""
    return (w & 0xFFC003FF) == 0x3DC003E0 or (w & 0xFFE00FFF) == 0x3CC003E0


def _is_ldr_x_sp(w, rt):
    """ldr xK, [sp, #imm] or ldur xK, [sp, #simm9]."""
    return ((w & 0xFFC003E0) == 0xF94003E0 or (w & 0xFFE00FE0) == 0xF84003E0) and (w & 31) == rt


def patch_sret_overflow(src_path, dst_path=None, log=print):
    """Patch HDR plugin.nro ARM64 hooks/status-scripts that copy 24-byte Rust L2CValue into Smash's 16-byte sret.

    Smash Ultimate's C++ lib::L2CValue is 16 bytes (type:u32 at +0, raw:u64 at +8), whereas HDR's Rust
    skyline-smash L2CValue is 24 bytes. When a hook or status script captures `let ret = original!()(...);`
    and later returns `ret`, LLVM writes 24 bytes to caller's 16-byte sret buffer (x8), corrupting the
    adjacent 8 bytes on Smash's stack (often another L2CValue's type tag, causing a crash in ~L2CValue).

    Version-independent pure-binary patch:
      - Finds all outlined 24-byte store-only and load+store helpers in .text.
      - Identifies callers whose enclosing function saves live-in X8 (sret) and calls lib::L2CValue PLTs.
      - Replaces store-only helper BLs in-place with `str q0, [xR]`.
      - Redirects load+store helper BLs to 3-insn 16-byte copy stubs (`ldr/ldur q0, [sp, #off]; str q0, [xR]; ret`)
        placed in zero-filled .text page-alignment slack (reusing matching stubs if already present).
      - Also NOPs any direct inline `str xK, [xR, #0x10]` paired with `str q0, [xR]` on sret in such functions.
    Idempotent: running again on an already-patched NRO returns [].
    """
    dst_path = dst_path or src_path
    if not os.path.isfile(src_path):
        return []
    with open(src_path, "rb") as _f:
        raw = _f.read()
    if len(raw) < 0x100 or raw[0x10:0x14] != b"NRO0":
        return []
    try:
        tags, _ = _nro_dynamic_info(raw)
    except ValueError:
        return []

    text_off, text_sz = struct.unpack_from("<II", raw, 0x20)
    text_end = text_off + text_sz
    if text_sz < 0x20 or text_end > len(raw):
        return []

    strtab = tags.get(5)
    symtab = tags.get(6)
    jmprel = tags.get(23, 0)
    pltrelsz = tags.get(2, 0)
    if strtab is None or symtab is None or not jmprel or not pltrelsz:
        return []

    def get_str(idx):
        z = raw.find(b"\0", strtab + idx)
        return raw[strtab + idx:z].decode("latin1") if z > strtab + idx else ""

    # 1. Locate all lib::L2CValue PLT stubs and 1-hop outlined tail-call helpers.
    l2c_gots = set()
    for off in range(jmprel, min(jmprel + pltrelsz, len(raw) - 23), 24):
        r_offset, r_info, _ = struct.unpack_from("<QQq", raw, off)
        sym_idx = r_info >> 32
        if sym_idx and symtab + sym_idx * 24 + 24 <= len(raw):
            st_name, = struct.unpack_from("<I", raw, symtab + sym_idx * 24)
            if "L2CValue" in get_str(st_name):
                l2c_gots.add(r_offset)
    if not l2c_gots:
        return []

    l2c_plts = set()
    for off in range(text_off, text_end - 12, 4):
        w0, w1 = struct.unpack_from("<II", raw, off)
        if (w0 & 0x9F00001F) == 0x90000010 and (w1 & 0xFFC003FF) == 0xF9400211:
            immlo = (w0 >> 29) & 3
            immhi = (w0 >> 5) & 0x7FFFF
            imm = (immhi << 2) | immlo
            if imm & (1 << 20):
                imm -= (1 << 21)
            page = (off & ~0xFFF) + (imm << 12)
            lo = ((w1 >> 10) & 0xFFF) * 8
            if page + lo in l2c_gots:
                l2c_plts.add(off)

    l2c_helpers = set(l2c_plts)
    for off in range(text_off, text_end, 4):
        w, = struct.unpack_from("<I", raw, off)
        if (w >> 26) == 0x05:  # B
            if _decode_arm64_b_target(off, w) in l2c_plts:
                s = off
                for back in range(1, 6):
                    if off - back * 4 < text_off:
                        break
                    pw, = struct.unpack_from("<I", raw, off - back * 4)
                    if pw == ARM64_RET or (pw >> 26) == 0x05:
                        s = off - (back - 1) * 4
                        break
                l2c_helpers.add(s)

    # 2. Scan .text for 24-byte store_only and load_store helpers (supporting either instruction order).
    store_only = {}  # addr -> (rn, str_q0_insn)
    load_store = {}  # addr -> (rn, ldr_q0_insn, str_q0_insn)
    for off in range(text_off, text_end - 12, 4):
        w0, w1, w2 = struct.unpack_from("<III", raw, off)
        if w2 != ARM64_RET:
            continue
        str_q0 = str_x10 = None
        if _is_str_q0_xn(w0) and _is_str_x_xn_10(w1, (w0 >> 5) & 31):
            str_q0, str_x10 = w0, w1
        elif _is_str_q0_xn(w1) and _is_str_x_xn_10(w0, (w1 >> 5) & 31):
            str_q0, str_x10 = w1, w0
        else:
            continue
        rn = (str_q0 >> 5) & 31
        rt_x = str_x10 & 31
        if off >= text_off + 8:
            p0, p1 = struct.unpack_from("<II", raw, off - 8)
            if _is_ldr_q0_sp(p0) and _is_ldr_x_sp(p1, rt_x):
                load_store[off - 8] = (rn, p0, str_q0)
                continue
            if _is_ldr_q0_sp(p1) and _is_ldr_x_sp(p0, rt_x):
                load_store[off - 8] = (rn, p1, str_q0)
                continue
        store_only[off] = (rn, str_q0)

    def find_fn_bounds(pc):
        lo = max(text_off, pc - 0x1000)
        best = None
        for a in range(pc - 4, lo, -4):
            w, = struct.unpack_from("<I", raw, a)
            prev, = struct.unpack_from("<I", raw, a - 4) if a >= text_off + 4 else (ARM64_RET,)
            is_prev_end = (prev == ARM64_RET or (prev >> 26) == 0x05 or prev == 0xD4200020 or prev == 0)
            is_prol = ((w & 0xFFC003FF) == 0xD10003FF or
                       (w & 0xFFC003E0) == 0xA98003E0 or
                       (w & 0xFFC003E0) == 0x6D8003E0)
            if is_prev_end and is_prol:
                best = a
                break
        if best is None:
            best = max(text_off, pc - 0x400)
        hi = min(text_end, pc + 0x400)
        for a in range(pc + 4, hi, 4):
            w, = struct.unpack_from("<I", raw, a)
            prev, = struct.unpack_from("<I", raw, a - 4)
            is_prev_end = (prev == ARM64_RET or (prev >> 26) == 0x05)
            is_prol = ((w & 0xFFC003FF) == 0xD10003FF or
                       (w & 0xFFC003E0) == 0xA98003E0 or
                       (w & 0xFFC003E0) == 0x6D8003E0)
            if is_prev_end and is_prol:
                hi = a
                break
        return best, hi

    def check_live_in_x8(fn_start, site_pc, rn):
        """Return True iff entry X8 (sret) is saved to x{rn} (or to SP and reloaded to x{rn} right before site_pc)."""
        n = min((site_pc - fn_start) // 4, 48)
        sp_slots = set()
        saved_reg = None
        for i in range(n):
            w, = struct.unpack_from("<I", raw, fn_start + i * 4)
            if (w >> 26) == 0x25:  # outlined prologue helper
                continue
            if (w & 0xFFFFFFE0) == 0xAA0803E0:  # mov xD, x8
                saved_reg = w & 31
                break
            if (w & 0xFFC003FF) == 0xF90003E8:  # str x8, [sp, #imm]
                sp_slots.add(((w >> 10) & 0xFFF) * 8)
                break
            if (w & 0xFFC003FF) == 0xA90003E8:  # stp x8, x?, [sp, #imm]
                imm7 = (w >> 15) & 0x7F
                if imm7 & 0x40:
                    imm7 -= 0x80
                sp_slots.add(imm7 * 8)
                break
            if (w & 0xFFC07FE0) == 0xA90023E0:  # stp x?, x8, [sp, #imm]
                imm7 = (w >> 15) & 0x7F
                if imm7 & 0x40:
                    imm7 -= 0x80
                sp_slots.add(imm7 * 8 + 8)
                break
            rd = w & 31
            if rd == 8:
                top = w >> 24
                if top not in (0xF9, 0xB9, 0x79, 0x39, 0xA9, 0x29, 0x34, 0x35, 0xB4, 0xB5, 0x36, 0x37, 0xB6, 0xB7, 0x3D, 0xFD, 0xBD):
                    return False
                if top in (0xF9, 0xB9, 0x79, 0x39, 0xA9, 0x29) and ((w >> 22) & 1) == 1:
                    return False
        if saved_reg == rn:
            return True
        if sp_slots:
            for back in range(1, 4):
                if site_pc - back * 4 < fn_start:
                    break
                pw, = struct.unpack_from("<I", raw, site_pc - back * 4)
                if (pw & 0xFFC003FF) == (0xF94003E0 | rn) and (((pw >> 10) & 0xFFF) * 8) in sp_slots:
                    return True
        return False

    def fn_uses_l2c(fn_s, fn_e):
        for a in range(fn_s, fn_e, 4):
            fw, = struct.unpack_from("<I", raw, a)
            if (fw >> 26) in (0x25, 0x05) and _decode_arm64_b_target(a, fw) in l2c_helpers:
                return True
        return False

    # 3. Collect all L2CValue sret 24-byte overflow sites.
    b = bytearray(raw)
    patched = []

    # Prepare zero-filled .text slack allocator for 3-insn 16-byte copy stubs.
    nz = text_end - 4
    while nz > text_off and struct.unpack_from("<I", b, nz)[0] == 0:
        nz -= 4
    # Leave 16 bytes of zero safety margin after last non-zero instruction, 16-byte aligned.
    slack_cursor = ((nz + 4 + 16) + 15) & ~15
    stub_cache = {}  # (ldr_q0_insn, str_q0_insn) -> stub_pc

    def get_copy_stub(ldr_q0, str_q0):
        nonlocal slack_cursor
        key = (ldr_q0, str_q0)
        if key in stub_cache:
            return stub_cache[key]
        # Reuse existing identical 3-insn stub if already present in .text.
        pat = struct.pack("<III", ldr_q0, str_q0, ARM64_RET)
        idx = raw.find(pat, text_off, text_end)
        if idx != -1 and (idx - text_off) % 4 == 0:
            stub_cache[key] = idx
            return idx
        if slack_cursor + 12 > text_end:
            raise ValueError("insufficient .text zero slack in plugin.nro for 16-byte sret stub")
        if any(b[slack_cursor:slack_cursor + 12]):
            raise ValueError(f"non-zero bytes in .text slack at {slack_cursor:#x}")
        struct.pack_into("<III", b, slack_cursor, ldr_q0, str_q0, ARM64_RET)
        addr = slack_cursor
        slack_cursor += 12
        stub_cache[key] = addr
        return addr

    for off in range(text_off, text_end, 4):
        w, = struct.unpack_from("<I", raw, off)
        # Case A: BL to a 24-byte store_only or load_store helper.
        if (w >> 26) == 0x25:
            tgt = _decode_arm64_b_target(off, w)
            if tgt in store_only:
                rn, str_q0 = store_only[tgt]
                fn_s, fn_e = find_fn_bounds(off)
                if check_live_in_x8(fn_s, off, rn) and fn_uses_l2c(fn_s, fn_e):
                    struct.pack_into("<I", b, off, str_q0)
                    patched.append(f"{off:#x}(store_only->str q0,[x{rn}])")
            elif tgt in load_store:
                rn, ldr_q0, str_q0 = load_store[tgt]
                fn_s, fn_e = find_fn_bounds(off)
                if check_live_in_x8(fn_s, off, rn) and fn_uses_l2c(fn_s, fn_e):
                    stub_pc = get_copy_stub(ldr_q0, str_q0)
                    struct.pack_into("<I", b, off, _encode_arm64_bl(off, stub_pc))
                    patched.append(f"{off:#x}(load_store->stub@{stub_pc:#x})")
        # Case B: Direct inline `str q0, [xR]` paired with adjacent `str xK, [xR, #0x10]` on live-in X8.
        elif _is_str_q0_xn(w) and off not in store_only and (off - 8) not in load_store:
            rn = (w >> 5) & 31
            pair_off = None
            for delta in (4, -4):
                cand = off + delta
                if text_off <= cand <= text_end - 4:
                    cw, = struct.unpack_from("<I", raw, cand)
                    if _is_str_x_xn_10(cw, rn):
                        # Skip if this is inside an outlined helper (followed by ret within 2 insns).
                        n1 = struct.unpack_from("<I", raw, max(off, cand) + 4)[0] if max(off, cand) + 4 < text_end else 0
                        if n1 == ARM64_RET:
                            break
                        pair_off = cand
                        break
            if pair_off is not None:
                fn_s, fn_e = find_fn_bounds(off)
                if check_live_in_x8(fn_s, off, rn) and fn_uses_l2c(fn_s, fn_e):
                    struct.pack_into("<I", b, pair_off, ARM64_NOP)
                    patched.append(f"{pair_off:#x}(inline_nop[x{rn}+0x10])")

    if patched:
        tmp = dst_path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(b)
        os.replace(tmp, dst_path)
        log(f"Patched hdr/plugin.nro: fixed {len(patched)} L2CValue 24-byte sret overflow(s): {', '.join(patched)}")
    else:
        log("hdr/plugin.nro: no unpatched L2CValue 24-byte sret overflows found")
    return patched


def _github_hdr_releases():
    """Query HDR-PreReleases and HDR-Releases on GitHub for switch-package.zip releases (best-effort)."""
    out = []
    ctx = hdr.ssl_context()
    for api in HDR_RELEASE_APIS:
        try:
            req = urllib.request.Request(api, headers={"User-Agent": "OpenSmash mod manager",
                                                       "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
                items = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            continue
        for rel in items if isinstance(items, list) else ():
            if rel.get("draft"):
                continue
            tag = (rel.get("tag_name") or "").strip()
            assets = {}
            for a in rel.get("assets") or ():
                name = a.get("name") or ""
                if name and a.get("browser_download_url"):
                    assets[name] = {
                        "name": name,
                        "url": a["browser_download_url"],
                        "size": int(a.get("size") or 0),
                    }
            if tag and hdr.FULL_ASSET in assets:
                out.append({
                    "tag": tag,
                    "prerelease": bool(rel.get("prerelease")),
                    "page": rel.get("html_url") or "",
                    "assets": assets,
                })
    out.sort(key=lambda r: (hdr.version_key(r["tag"]), not r["prerelease"]), reverse=True)
    return out


def _download_unpinned_zip(info, target, progress=None, log=print, tries=4):
    """Resumable HTTPS download for a newer HDR GitHub prerelease not yet in tools/hdr_pin.json."""
    url, size = info["url"], int(info.get("size") or 0)
    ctx = hdr.ssl_context()
    for attempt in range(1, tries + 1):
        have = os.path.getsize(target) if os.path.exists(target) else 0
        if not size or have < size:
            headers = {"User-Agent": "OpenSmash mod manager", **({"Range": f"bytes={have}-"} if have else {})}
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60, context=ctx) as r:
                    resumed = have and r.status == 206
                    done = have if resumed else 0
                    with open(target, "ab" if resumed else "wb") as out:
                        while chunk := r.read(1 << 20):
                            out.write(chunk)
                            done += len(chunk)
                            if progress and size:
                                progress(done * 0.9, size)
            except urllib.error.HTTPError as e:
                if not (have and e.code == 416):
                    raise hdr.Error(f"HDR prerelease download failed (GitHub said {e.code} {e.reason})")
            except (OSError, urllib.error.URLError) as e:
                if attempt == tries:
                    raise hdr.Error(f"HDR prerelease download failed ({e})")
                log(f"HDR download paused ({e}); retrying ({attempt + 1}/{tries})")
                time.sleep(2 * attempt)
                continue
        got = os.path.getsize(target)
        if (not size or got == size) and zipfile.is_zipfile(target):
            return
        os.remove(target)
        if attempt == tries:
            raise hdr.Error("HDR prerelease download was incomplete or not a valid ZIP")
        log("HDR download incomplete; retrying...")


def patch_chara_icon_order(tree_root, log=print):
    """Ensure hdr/ui/param/menu/chara_icon_order.toml has enabled = false so CSK fighters stay on CSS."""
    path = os.path.join(tree_root, "mods", "hdr", "ui", "param", "menu", "chara_icon_order.toml")
    if not os.path.isfile(path):
        return False
    txt = open(path, encoding="utf-8", errors="replace").read()
    new_txt, count = re.subn(r"^(\s*enabled\s*=\s*)true\b", r"\1false", txt, count=1, flags=re.M | re.I)
    if count:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(new_txt)
        os.replace(tmp, path)
        log("Patched hdr/ui/param/menu/chara_icon_order.toml: enabled = false (CSK CSS compatibility)")
        return True
    log("hdr/ui/param/menu/chara_icon_order.toml: already enabled = false")
    return False


# ---- NUS3AUDIO tone count check & append (for custom voice mods overridden over HDR banks) ----

def _parse_nus3audio(data):
    if data[:4] != b"NUS3":
        raise ValueError("not NUS3")
    pos = 8
    magic = data[pos:pos + 4]
    if magic != b"AUDI":
        raise ValueError("not NUS3AUDIO")
    pos += 4
    sections = {}
    while pos + 8 <= len(data):
        tag = data[pos:pos + 4]
        sz = struct.unpack_from("<I", data, pos + 4)[0]
        sections[tag] = (pos + 8, sz)
        pos += 8 + sz
    indi_off, _ = sections[b"INDX"]
    count = struct.unpack_from("<I", data, indi_off)[0]
    tnid_off, _ = sections[b"TNID"]
    nmof_off, _ = sections[b"NMOF"]
    adof_off, _ = sections[b"ADOF"]
    pack_off, _ = sections[b"PACK"]
    ids = [struct.unpack_from("<I", data, tnid_off + i * 4)[0] for i in range(count)]
    name_offs = [struct.unpack_from("<I", data, nmof_off + i * 4)[0] for i in range(count)]
    names = []
    for no in name_offs:
        z = data.index(b"\0", no)
        names.append(data[no:z].decode("utf-8", "replace"))
    payloads = []
    for i in range(count):
        ao, asz = struct.unpack_from("<II", data, adof_off + i * 8)
        payloads.append(data[ao:ao + asz] if asz else b"")
    return list(zip(ids, names, payloads))


def _build_nus3audio(tones):
    count = len(tones)
    indi = b"INDX" + struct.pack("<II", 4, count)
    tnid = b"TNID" + struct.pack("<I", count * 4) + b"".join(struct.pack("<I", tid) for tid, _, _ in tones)
    nmof_sz = count * 4
    adof_sz = count * 8
    tnnm_body = b"".join(name.encode("utf-8") + b"\0" for _, name, _ in tones)
    if len(tnnm_body) % 4:
        tnnm_body += b"\0" * (4 - (len(tnnm_body) % 4))
    # Header: NUS3 (4) + total_sz (4) + AUDI (4) = 12
    tnnm_data_off = 12 + len(indi) + len(tnid) + (8 + nmof_sz) + (8 + adof_sz) + 8
    cur = tnnm_data_off
    nmof_vals = []
    for _, name, _ in tones:
        nmof_vals.append(cur)
        cur += len(name.encode("utf-8")) + 1
    nmof = b"NMOF" + struct.pack("<I", nmof_sz) + b"".join(struct.pack("<I", o) for o in nmof_vals)
    tnnm = b"TNNM" + struct.pack("<I", len(tnnm_body)) + tnnm_body
    before_junk = 12 + len(indi) + len(tnid) + len(nmof) + (8 + adof_sz) + len(tnnm)
    # Align PACK payload start to 0x10 using JUNK section (8-byte header + pad).
    pack_hdr_after_junk = before_junk + 8 + 8
    junk_pad = (0x10 - (pack_hdr_after_junk % 0x10)) % 0x10
    junk = b"JUNK" + struct.pack("<I", junk_pad) + (b"\0" * junk_pad)
    pack_data_off = before_junk + len(junk) + 8

    adof_entries = []
    pack_chunks = []
    cur_p = pack_data_off
    for _, _, blob in tones:
        if not blob:
            adof_entries.append((0, 0))
            continue
        pad = (0x10 - (cur_p % 0x10)) % 0x10
        if pad:
            pack_chunks.append(b"\0" * pad)
            cur_p += pad
        adof_entries.append((cur_p, len(blob)))
        pack_chunks.append(blob)
        cur_p += len(blob)
    pack_body = b"".join(pack_chunks)
    adof = b"ADOF" + struct.pack("<I", adof_sz) + b"".join(struct.pack("<II", o, s) for o, s in adof_entries)
    pack = b"PACK" + struct.pack("<I", len(pack_body)) + pack_body
    body = b"AUDI" + indi + tnid + nmof + adof + tnnm + junk + pack
    return b"NUS3" + struct.pack("<I", len(body)) + body


def sync_hdr_voice_banks(tree_root, log=print):
    """Ensure any mod overriding an HDR fighter voice .nus3audio has at least as many tones as HDR's copy."""
    mods_dir = os.path.join(tree_root, "mods")
    hdr_bak = os.path.join(tree_root, "hdr_conflict_backup", "hdr_files")
    hdr_voices = {}
    for base in (os.path.join(mods_dir, "hdr-assets"), os.path.join(hdr_bak, "hdr-assets")):
        vdir = os.path.join(base, "sound", "bank", "fighter_voice")
        if not os.path.isdir(vdir):
            continue
        for fn in os.listdir(vdir):
            if fn.lower().endswith(".nus3audio"):
                hdr_voices.setdefault(fn.lower(), os.path.join(vdir, fn))
    if not hdr_voices:
        return []
    updated = []
    for mod in sorted(os.listdir(mods_dir)):
        if mod in launch_modes.HDR_MODS or mod.startswith("."):
            continue
        vdir = os.path.join(mods_dir, mod, "sound", "bank", "fighter_voice")
        if not os.path.isdir(vdir):
            continue
        for fn in sorted(os.listdir(vdir)):
            hdr_audio = hdr_voices.get(fn.lower())
            if not hdr_audio:
                continue
            mod_audio = os.path.join(vdir, fn)
            try:
                ht = _parse_nus3audio(open(hdr_audio, "rb").read())
                mt = _parse_nus3audio(open(mod_audio, "rb").read())
                if len(mt) < len(ht):
                    merged = mt + [(i, ht[i][1], ht[i][2]) for i in range(len(mt), len(ht))]
                    out = _build_nus3audio(merged)
                    tmp = mod_audio + ".tmp"
                    with open(tmp, "wb") as f:
                        f.write(out)
                    os.replace(tmp, mod_audio)
                    label = f"{mod}/{fn} ({len(mt)} -> {len(merged)} tones)"
                    updated.append(label)
                    log(f"Synced voice bank tones with HDR: {label}")
            except Exception as e:
                log(f"Voice bank check skipped for {mod}/{fn}: {e}")
    return updated


# ---- SUTE + HDR PRC merge (pure Python using tools/prc.py) ----

def _prc_struct_key(st):
    for _k, (vk, vv) in st:
        if vk == prc.HASH:
            return vv
    return None


def _merge_prc_pair(hdr_path, sute_orig_path, out_path):
    a_root = prc.read(open(hdr_path, "rb").read())
    b_root = prc.read(open(sute_orig_path, "rb").read())
    a_map = dict(a_root[1])
    tdo_hash = prc.hash40("test_disp_order")
    db_root_hash = prc.hash40("db_root")
    new_root_fields = []
    notes = []
    for k, (bk, bv) in b_root[1]:
        av_pair = a_map.get(k)
        if not av_pair or bk != prc.LIST or av_pair[0] != prc.LIST:
            new_root_fields.append((k, (bk, bv)))
            continue
        a_items = av_pair[1]
        b_items = list(bv)
        if not a_items or not b_items or a_items[0][0] != prc.STRUCT or b_items[0][0] != prc.STRUCT:
            new_root_fields.append((k, (bk, bv)))
            continue
        b_keys = {_prc_struct_key(st) for _sk, st in b_items}
        appended = []
        for sk, st in a_items:
            kk = _prc_struct_key(st)
            if kk is not None and kk not in b_keys:
                appended.append((sk, list(st)))
                b_keys.add(kk)
        if appended and k == db_root_hash:
            tdo_vals = [dict(st)[tdo_hash][1] for _sk, st in b_items if tdo_hash in dict(st)]
            if tdo_vals:
                nxt = max(tdo_vals) + 1
                fixed = []
                for sk, st in appended:
                    st2 = []
                    for fk, (fvk, fvv) in st:
                        if fk == tdo_hash:
                            st2.append((fk, (fvk, nxt)))
                            nxt += 1
                        else:
                            st2.append((fk, (fvk, fvv)))
                    fixed.append((sk, st2))
                appended = fixed
        if appended:
            b_items.extend(appended)
            notes.append(f"+{len(appended)}")
        new_root_fields.append((k, (prc.LIST, b_items)))
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp = out_path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(prc.write((prc.STRUCT, new_root_fields)))
    os.replace(tmp, out_path)
    return ", ".join(notes) or "unchanged"


def remerge_sute_if_needed(tree_root, log=print):
    """If HDR updated ui_bgm_db.prc / ui_gametitle_db.prc / ui_series_db.prc, re-merge against sute_original."""
    bak_dir = os.path.join(tree_root, "hdr_conflict_backup")
    mpath = os.path.join(bak_dir, "manifest.json")
    if not os.path.isfile(mpath):
        return
    manifest = json.load(open(mpath, encoding="utf-8"))
    sute_orig = os.path.join(bak_dir, "sute_original")
    sute_merged = os.path.join(bak_dir, "sute_merged")
    for rel in manifest.get("sute_merged", []):
        hdr_copy = os.path.join(tree_root, "mods", "hdr-assets", rel)
        orig_copy = os.path.join(sute_orig, rel)
        out_copy = os.path.join(sute_merged, rel)
        if os.path.isfile(hdr_copy) and os.path.isfile(orig_copy):
            try:
                note = _merge_prc_pair(hdr_copy, orig_copy, out_copy)
                log(f"Re-merged SUTE + HDR {rel} ({note})")
            except Exception as e:
                log(f"SUTE merge skipped for {rel}: {e}")


# ---- Conflict scanner for NEW conflicts introduced by an HDR update ----

def _mod_files(root):
    for dp, _dn, fn in os.walk(root):
        rel_dir = os.path.relpath(dp, root)
        if rel_dir == ".":
            continue
        if rel_dir.split(os.sep)[0] == "flags":
            continue
        for n in fn:
            if n.startswith(".") or n in SKIP_NAMES or n.lower().endswith(SKIP_EXT):
                continue
            yield os.path.join(rel_dir, n).replace(os.sep, "/")


def resolve_new_hdr_conflicts(tree, active_mods, log=print):
    """Scan enabled mods vs HDR after an update; auto-backup any NEW HDR files overridden by user mods."""
    bak_dir = os.path.join(tree.root, "hdr_conflict_backup")
    mpath = os.path.join(bak_dir, "manifest.json")
    if not os.path.isfile(mpath):
        return []
    manifest = json.load(open(mpath, encoding="utf-8"))
    hdr_bak = os.path.join(bak_dir, "hdr_files")

    # Map lowercased relative path -> non-HDR mod name
    non_hdr_map = {}
    for mod in active_mods:
        if mod in launch_modes.HDR_MODS or mod.startswith("."):
            continue
        mdir = os.path.join(tree.mods, mod)
        if not os.path.isdir(mdir):
            continue
        for rel in _mod_files(mdir):
            non_hdr_map.setdefault(rel.lower(), mod)

    existing = {(r, p.lower()) for r, p, _o in manifest.get("hdr_moves", [])}
    added = []
    for hroot in ("hdr", "hdr-assets", "hdr-stages"):
        hdir = os.path.join(tree.mods, hroot)
        if not os.path.isdir(hdir):
            continue
        for rel in list(_mod_files(hdir)):
            owner = non_hdr_map.get(rel.lower())
            if not owner:
                continue
            src = os.path.join(hdir, rel)
            dst = os.path.join(hdr_bak, hroot, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            if (hroot, rel.lower()) not in existing:
                manifest.setdefault("hdr_moves", []).append([hroot, rel, owner])
                existing.add((hroot, rel.lower()))
            added.append((hroot, rel, owner))
    if added:
        tmp = mpath + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(manifest, f, indent=1)
            f.write("\n")
        os.replace(tmp, mpath)
        log(f"Auto-resolved {len(added)} new HDR file conflict(s) into hdr_conflict_backup:")
        for hroot, rel, owner in added[:10]:
            log(f"  {hroot}/{rel} (overridden by {owner})")
        if len(added) > 10:
            log(f"  ... and {len(added) - 10} more")
    else:
        log("Conflict scan: 0 remaining conflicts between HDR and enabled mods")
    return added


def check_hdr(tree):
    """Check HDR status against OpenSmash's pinned release (tools/hdr_pin.json) AND newer GitHub prereleases."""
    have = hdr.installed(tree) or ""
    pin = hdr.load_pin()
    pin_ver = pin["version"]
    pin_key = hdr.version_key(pin_ver)

    rels = _github_hdr_releases()
    newest = rels[0] if rels else None
    use_github = bool(newest and hdr.version_key(newest["tag"]) > pin_key)

    if use_github:
        tag = newest["tag"]
        full = newest["assets"][hdr.FULL_ASSET]
        newer = (not have) or (hdr.version_key(have) < hdr.version_key(tag))
        return {
            "installed": have,
            "installed_flag": bool(have),
            "latest": tag,
            "newer": newer,
            "delta": False,
            "asset": hdr.FULL_ASSET,
            "size": int(full.get("size") or 0),
            "channel": "prerelease",
            "url": full["url"],
            "page": newest.get("page") or "",
        }

    if have:
        info = hdr.check(tree, pin=pin)
        info["installed_flag"] = True
        info["channel"] = "pinned"
        return info
    return {
        "installed": "",
        "installed_flag": False,
        "latest": pin_ver,
        "newer": True,
        "delta": False,
        "asset": pin["package"].get("name") or hdr.FULL_ASSET,
        "size": int(pin["package"].get("size") or hdr.SIZE),
        "channel": "pinned",
    }


def update_and_patch(tree, force_repatch=False, rebuild=True, package=None, progress=None, log=print):
    """Install or update HDR (pinned 0.6.0 release, newer GitHub prerelease, or local package), patch, and rebuild."""
    def pct(p):
        if progress:
            progress(max(0, min(100, int(p))))

    os.makedirs(tree.mods, exist_ok=True)
    pct(2)
    old_ver = hdr.installed(tree) or ""
    fresh_install = not bool(old_ver)

    if package:
        check_info = {"installed": old_ver, "installed_flag": not fresh_install, "latest": os.path.basename(package),
                      "newer": True, "delta": False, "channel": "local"}
        latest = os.path.basename(package)
        newer = True
        log(f"Installing HDR from local package: {package}")
    else:
        check_info = check_hdr(tree)
        latest = check_info.get("latest", "")
        newer = bool(check_info.get("newer"))
        log(f"Installed HDR: {old_ver or '(none)'} | Latest ({check_info.get('channel', 'pinned')}): {latest} | Update available: {newer}")

    if not fresh_install and not package and not newer and not force_repatch:
        pct(100)
        return {
            "updated": False,
            "installed_fresh": False,
            "already_latest": True,
            "old_version": old_ver,
            "new_version": old_ver,
            "patched_symbols": [],
            "patched_sret": [],
            "new_conflicts": 0,
            "voice_banks_updated": [],
            "rebuilt": False,
        }

    # Remember user's full enabled mod set for conflict syncing and last launch profile.
    state = tree.load()
    all_enabled = [n for n in state["order"] if state["mods"].get(n, {}).get("enabled")]
    last_profile = launch_modes.load_last_profile(tree.root) if not fresh_install else "hdr-offline"

    # Preserve custom info_melee layout.arc (ink gauge colors) in case a full package wipes hdr-assets.
    info_melee_path = os.path.join(tree.mods, "hdr-assets", INFO_MELEE_REL)
    info_melee_bak = os.path.join(tree.root, "hdr_conflict_backup", "custom_info_melee_layout.arc")
    had_custom_info_melee = False
    if os.path.isfile(info_melee_path):
        os.makedirs(os.path.dirname(info_melee_bak), exist_ok=True)
        shutil.copy2(info_melee_path, info_melee_bak)
        had_custom_info_melee = True

    updated = False
    new_ver = old_ver
    plugin_path = os.path.join(tree.mods, "hdr", "plugin.nro")
    old_plugin_sha = hashlib.sha256(open(plugin_path, "rb").read()).hexdigest() if os.path.isfile(plugin_path) else ""

    def dl_progress(done, total=1):
        frac = (done / total) if total else 0.0
        pct(10 + frac * 55)

    if package:
        pct(8)
        if not fresh_install:
            launch_modes.sync_hdr_conflicts(tree.root, set(), hdr_on=True, log=log)
        st = hdr.install(tree, package, log=log)
        hdr.set_on(tree, True, log=log)
        updated = True
        new_ver = st.get("installed") or hdr.installed(tree) or latest
    elif fresh_install or newer:
        pct(6)
        if not fresh_install:
            log("Restoring backed-up HDR conflict files before applying update...")
            launch_modes.sync_hdr_conflicts(tree.root, set(), hdr_on=True, log=log)
        if check_info.get("channel") == "prerelease" and check_info.get("url"):
            os.makedirs(hdr.folder(tree), exist_ok=True)
            target = os.path.join(hdr.folder(tree), "prerelease-" + re.sub(r"[^\w.-]", "_", latest) + ".zip")
            log(f"Downloading HDR prerelease {latest} from GitHub...")
            _download_unpinned_zip(check_info, target, progress=dl_progress, log=log)
            try:
                st = hdr.install(tree, target, log=log)
            finally:
                if os.path.isfile(target):
                    os.remove(target)
            if fresh_install:
                hdr.set_on(tree, True, log=log)
            updated = True
            new_ver = st.get("installed") or hdr.installed(tree) or latest
        elif fresh_install:
            log(f"Downloading and installing HDR {latest} (SHA-256 verified)...")
            st = hdr.download(tree, progress=dl_progress, log=log)
            hdr.set_on(tree, True, log=log)
            updated = True
            new_ver = st.get("installed") or hdr.installed(tree) or latest
        else:
            updated = hdr.update(tree, progress=dl_progress, log=log)
            new_ver = hdr.installed(tree) or latest

        if had_custom_info_melee and not check_info.get("delta") and os.path.isfile(info_melee_bak):
            if os.path.isfile(info_melee_path) and not filecmp.cmp(info_melee_path, info_melee_bak, shallow=False):
                shutil.copy2(info_melee_bak, info_melee_path)
                log("Restored custom hdr-assets info_melee layout.arc")

    pct(68)
    # Patch A: Symbol-collision self-binding on hdr/plugin.nro
    patched_symbols = []
    patched_sret = []
    if os.path.isfile(plugin_path):
        pbak_dir = os.path.join(tree.root, "hdr_conflict_backup", "plugin_backups")
        os.makedirs(pbak_dir, exist_ok=True)
        safe_ver = re.sub(r"[^\w.-]", "_", new_ver or "current")
        orig_bak = os.path.join(pbak_dir, f"hdr_{safe_ver}_orig.nro")
        if updated or not os.path.isfile(orig_bak):
            shutil.copy2(plugin_path, orig_bak)
        try:
            targets = detect_colliding_symbols(tree.root, plugin_path)
            patched_symbols = bind_self_nro(plugin_path, plugin_path, targets, log=log)
        except Exception as e:
            log(f"WARNING: hdr/plugin.nro symbol patch failed ({e}); keeping existing plugin.nro")
        # Patch A2: L2CValue 24-byte sret stack buffer overflow fix on hdr/plugin.nro
        try:
            patched_sret = patch_sret_overflow(plugin_path, plugin_path, log=log)
        except Exception as e:
            log(f"WARNING: hdr/plugin.nro sret overflow patch failed ({e}); keeping existing plugin.nro")

    pct(72)
    # Patch B: chara_icon_order.toml enabled = false
    patch_chara_icon_order(tree.root, log=log)

    pct(74)
    # Patch C: Re-merge SUTE + HDR PRCs if HDR updated them
    remerge_sute_if_needed(tree.root, log=log)

    pct(76)
    # Patch D: Sync HDR conflicts for full enabled mod set + auto-resolve any new HDR conflicts
    launch_modes.sync_hdr_conflicts(tree.root, set(all_enabled), hdr_on=True, log=log)
    new_conflicts = resolve_new_hdr_conflicts(tree, all_enabled, log=log)

    pct(79)
    # Patch E: Sync fighter voice banks against HDR tone counts
    voice_updated = sync_hdr_voice_banks(tree.root, log=log)

    if force_repatch and not updated:
        log("Re-baking HDR motion lists...")
        hdr.bake_motion(tree, log=log, force=True)

    pct(82)
    # Patch F: Rebuild & re-link OpenSmash if hdr/plugin.nro changed or binary needs relink
    new_plugin_sha = hashlib.sha256(open(plugin_path, "rb").read()).hexdigest() if os.path.isfile(plugin_path) else ""
    plugin_changed = new_plugin_sha != old_plugin_sha
    rebuilt = False
    if rebuild and (plugin_changed or updated or skyline.game_link_reason(tree.root)):
        if plugin_changed:
            # Force recompilation of hdr's lifted C & image because NRO bytes changed (even if build_id matches).
            shutil.rmtree(os.path.join(tree.root, "build", "nro", "hdr"), ignore_errors=True)
            dump_hdr_nro = os.path.join(tree.root, "dump", "nro", "hdr.nro")
            if os.path.isfile(plugin_path):
                os.makedirs(os.path.dirname(dump_hdr_nro), exist_ok=True)
                shutil.copy2(plugin_path, dump_hdr_nro)
        log("Syncing & building HDR plugins into OpenSmash...")
        skyline.sync(tree.root, log=log, jobs=skyline.build_jobs())
        rc = skyline.build(tree.root, skyline.build_jobs(), log=log)
        if rc != 0:
            raise mods.Error(f"Plugin build/link failed (exit {rc}). Check the log above.")
        rebuilt = True
    else:
        log("OpenSmash binary is already up to date with hdr/plugin.nro")

    pct(96)
    # Re-apply the user's last launch mode so mods.txt, plugins.txt, and conflicts are consistent.
    launch_modes.prepare_launch(tree, last_profile, log=log)
    pct(100)
    log(f"Done! HDR {new_ver} is updated, patched, and ready to play.")
    return {
        "updated": updated,
        "installed_fresh": fresh_install,
        "already_latest": (not fresh_install) and (not newer) and (not package),
        "old_version": old_ver,
        "new_version": new_ver,
        "patched_symbols": patched_symbols,
        "patched_sret": patched_sret,
        "new_conflicts": len(new_conflicts),
        "voice_banks_updated": voice_updated,
        "rebuilt": rebuilt,
    }


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="HDR updater & NRO patcher")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_sret = sub.add_parser("patch-sret", help="Patch L2CValue 24-byte sret overflows in an HDR plugin.nro")
    p_sret.add_argument("nro", help="Path to mods/hdr/plugin.nro")
    p_sret.add_argument("--out", help="Optional output path (defaults to in-place)")
    p_chk = sub.add_parser("check", help="Check installed HDR vs pinned/prerelease")
    p_chk.add_argument("--tree", default=os.path.dirname(HERE))
    args = ap.parse_args()
    if args.cmd == "patch-sret":
        patched = patch_sret_overflow(args.nro, args.out or args.nro)
        print(json.dumps({"patched": patched}, indent=2))
    elif args.cmd == "check":
        t = mods.Tree(args.tree)
        print(json.dumps(check_hdr(t), indent=2))
