"""Tests for HDR L2CValue 24-byte sret stack buffer overflow patcher (tools/hdr_updater.py)."""
import os
import struct
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import hdr_updater


def _bl(pc, tgt):
    return 0x94000000 | (((tgt - pc) // 4) & 0x03FFFFFF)


def _adrp_x16(pc, target_page):
    imm = (target_page - (pc & ~0xFFF)) >> 12
    immlo = imm & 3
    immhi = (imm >> 2) & 0x7FFFF
    return 0x90000010 | (immlo << 29) | (immhi << 5)


def _ldr_x17_x16(off_in_page):
    assert off_in_page % 8 == 0
    return 0xF9400211 | ((off_in_page // 8) << 10)


def _build_synthetic_nro():
    """Build a minimal valid NRO0 binary containing:
      - An L2CValue PLT stub at 0x600 referencing GOT entry 0x1000
      - store_only helper at 0x500: str q0, [x9]; str x8, [x9, #0x10]; ret
      - load_store helper at 0x520: ldur q0, [sp, #8]; ldr x8, [sp, #0x18]; str q0, [x19]; str x8, [x19, #0x10]; ret
      - Fn A (0x100): L2CValue sret hook saving X8 to [sp, #8], calling L2CValue PLT, reloading X9, BL store_only (MUST PATCH)
      - Fn B (0x180): L2CValue sret hook saving X19=X8, calling L2CValue PLT, BL load_store (MUST PATCH)
      - Fn C (0x200): Non-L2CValue Rust fn saving X19=X8 (no L2CValue PLT call), BL load_store (MUST NOT PATCH)
      - Fn D (0x280): Non-sret Rust fn overwriting X8 before use, calling L2CValue PLT, BL store_only (MUST NOT PATCH)
      - Zero slack at 0x700..0x1000 (text_sz = 0x1000)
    """
    text_sz = 0x1000
    buf = bytearray(0x2000)
    buf[0x10:0x14] = b"NRO0"
    mod0_off = 0x1400
    dyn_off = 0x1420
    symtab_off = 0x1500
    strtab_off = 0x1600
    jmprel_off = 0x1700
    got_l2c = 0x1008

    struct.pack_into("<I", buf, 0x04, mod0_off)
    struct.pack_into("<II", buf, 0x20, 0x0, text_sz)

    # MOD0 + ELF dynamic table
    buf[mod0_off:mod0_off + 4] = b"MOD0"
    struct.pack_into("<i", buf, mod0_off + 4, dyn_off - mod0_off)
    dyn_entries = [
        (5, strtab_off),   # DT_STRTAB
        (6, symtab_off),   # DT_SYMTAB
        (23, jmprel_off),  # DT_JMPREL
        (2, 24),           # DT_PLTRELSZ
        (0, 0),
    ]
    for i, (t, v) in enumerate(dyn_entries):
        struct.pack_into("<qQ", buf, dyn_off + i * 16, t, v)

    # strtab: "\x00_ZN3lib8L2CValueD1Ev\x00"
    sym_name = b"_ZN3lib8L2CValueD1Ev\0"
    buf[strtab_off + 1:strtab_off + 1 + len(sym_name)] = sym_name
    # symtab[1] -> name index 1
    struct.pack_into("<IBBHQQ", buf, symtab_off + 24, 1, 0x12, 0, 0, 0, 0)
    # jmprel[0] -> r_offset=got_l2c, sym=1, type=1026
    struct.pack_into("<QQq", buf, jmprel_off, got_l2c, (1 << 32) | 1026, 0)

    def emit(pc, words):
        for i, w in enumerate(words):
            struct.pack_into("<I", buf, pc + i * 4, w)

    # Helper 1: store_only at 0x500 -> str q0, [x9]; str x8, [x9, #0x10]; ret
    emit(0x500, [0x3D800120, 0xF9000928, 0xD65F03C0])
    # Helper 2: load_store at 0x520 -> ldur q0, [sp, #8]; ldr x8, [sp, #0x18]; str q0, [x19]; str x8, [x19, #0x10]; ret
    emit(0x520, [0x3CC083E0, 0xF9400FE8, 0x3D800260, 0xF9000A68, 0xD65F03C0])
    # L2CValue PLT stub at 0x600
    emit(0x600, [_adrp_x16(0x600, got_l2c & ~0xFFF), _ldr_x17_x16(got_l2c & 0xFFF), 0xD61F0220])

    # Fn A at 0x100 (store_only L2CValue sret hook -> MUST PATCH 0x110)
    emit(0x0FC, [0xD65F03C0])
    emit(0x100, [
        0xD10103FF,           # sub sp, sp, #0x40
        0xF90007E8,           # str x8, [sp, #8]
        _bl(0x108, 0x600),    # bl L2CValue::~L2CValue
        0xF94007E9,           # ldr x9, [sp, #8]
        _bl(0x110, 0x500),    # bl store_only  <-- PATCH TO 0x3D800120
        0xD65F03C0,           # ret
    ])

    # Fn B at 0x180 (load_store L2CValue sret hook -> MUST PATCH 0x18C)
    emit(0x17C, [0xD65F03C0])
    emit(0x180, [
        0xD10103FF,           # sub sp, sp, #0x40
        0xAA0803F3,           # mov x19, x8
        _bl(0x188, 0x600),    # bl L2CValue::~L2CValue
        _bl(0x18C, 0x520),    # bl load_store  <-- PATCH TO BL stub
        0xD65F03C0,           # ret
    ])

    # Fn C at 0x200 (non-L2CValue Rust fn returning 24-byte struct -> MUST NOT PATCH 0x208)
    emit(0x1FC, [0xD65F03C0])
    emit(0x200, [
        0xD10103FF,           # sub sp, sp, #0x40
        0xAA0803F3,           # mov x19, x8
        _bl(0x208, 0x520),    # bl load_store  <-- LEAVE ALONE
        0xD65F03C0,           # ret
    ])

    # Fn D at 0x280 (overwrites X8 before use -> MUST NOT PATCH 0x290)
    emit(0x27C, [0xD65F03C0])
    emit(0x280, [
        0xD10103FF,           # sub sp, sp, #0x40
        0xD2800008,           # mov x8, #0
        _bl(0x288, 0x600),    # bl L2CValue::~L2CValue
        0xF94007E9,           # ldr x9, [sp, #8]
        _bl(0x290, 0x500),    # bl store_only  <-- LEAVE ALONE
        0xD65F03C0,           # ret
    ])
    return bytes(buf)


class HdrSretPatchTests(unittest.TestCase):
    def test_synthetic_nro_patch_and_idempotency(self):
        with tempfile.TemporaryDirectory() as td:
            nro = os.path.join(td, "plugin.nro")
            with open(nro, "wb") as f:
                f.write(_build_synthetic_nro())
            logs = []
            patched = hdr_updater.patch_sret_overflow(nro, nro, log=logs.append)
            self.assertEqual(len(patched), 2, patched)

            with open(nro, "rb") as _f:
                out = _f.read()
            # Fn A @ 0x110 replaced in-place with str q0, [x9]
            self.assertEqual(struct.unpack_from("<I", out, 0x110)[0], 0x3D800120)
            # Fn B @ 0x18C retargeted to 3-insn stub (ldur q0,[sp,#8]; str q0,[x19]; ret)
            w_b, = struct.unpack_from("<I", out, 0x18C)
            self.assertEqual(w_b >> 26, 0x25)
            stub_pc = hdr_updater._decode_arm64_b_target(0x18C, w_b)
            self.assertEqual(struct.unpack_from("<III", out, stub_pc), (0x3CC083E0, 0x3D800260, 0xD65F03C0))
            # Fn C @ 0x208 and Fn D @ 0x290 untouched
            self.assertEqual(struct.unpack_from("<I", out, 0x208)[0], _bl(0x208, 0x520))
            self.assertEqual(struct.unpack_from("<I", out, 0x290)[0], _bl(0x290, 0x500))
            # Helpers untouched
            self.assertEqual(struct.unpack_from("<III", out, 0x500), (0x3D800120, 0xF9000928, 0xD65F03C0))
            self.assertEqual(struct.unpack_from("<5I", out, 0x520), (0x3CC083E0, 0xF9400FE8, 0x3D800260, 0xF9000A68, 0xD65F03C0))

            # Second run must be completely idempotent.
            patched2 = hdr_updater.patch_sret_overflow(nro, nro, log=logs.append)
            self.assertEqual(patched2, [])
            with open(nro, "rb") as _f:
                self.assertEqual(_f.read(), out)

    def test_non_nro_files_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "plugin.nro")
            with open(p, "wb") as f:
                f.write(b"not an nro")
            self.assertEqual(hdr_updater.patch_sret_overflow(p, p, log=lambda *_: None), [])
            with open(p, "rb") as _f:
                self.assertEqual(_f.read(), b"not an nro")



    def test_hdr_queue_enter_and_leave_roundtrip(self):
        import hdr_queue
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "config"), exist_ok=True)
            with open(os.path.join(td, "config", "server_region.txt"), "w", encoding="utf-8") as f:
                f.write("na-east\n")
            srv = os.path.join(td, "online_server.txt")
            with open(srv, "w", encoding="utf-8") as f:
                f.write("auto\n")
            self.assertTrue(hdr_queue.enter(td, log=lambda *_: None))
            with open(srv, encoding="utf-8") as f:
                self.assertIn("hdr1", f.read())
            self.assertTrue(os.path.isfile(os.path.join(td, "dump", "hdr", "queue.json")))
            self.assertTrue(hdr_queue.leave(td, log=lambda *_: None))
            with open(srv, encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "auto")
            self.assertFalse(os.path.isfile(os.path.join(td, "dump", "hdr", "queue.json")))
            # 0.6.2 netplay v2 protocol switch for HDR queue and restore after HDR
            proto = os.path.join(td, "online_protocol.txt")
            with open(proto, "w", encoding="utf-8") as f:
                f.write("3\n")
            self.assertTrue(hdr_queue.protocol_enter(td, log=lambda *_: None))
            with open(proto, encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "2")
            self.assertTrue(hdr_queue.protocol_leave(td, log=lambda *_: None))
            with open(proto, encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "3")

if __name__ == "__main__":
    unittest.main()
