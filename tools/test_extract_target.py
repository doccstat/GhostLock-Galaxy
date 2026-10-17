"""Offline extractor regressions; all kernel/BTF/disassembly inputs are synthetic."""

import contextlib
import io
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

import extract_target as extract


def btf_blob(*structs):
    strings = bytearray(b"\0")

    def name_offset(name):
        offset = len(strings)
        strings.extend(name.encode() + b"\0")
        return offset

    records = bytearray()
    for name, size, members in structs:
        records.extend(struct.pack(
            "<III", name_offset(name), extract.KIND_STRUCT << 24 | len(members), size
        ))
        for field, (type_id, offset) in members.items():
            records.extend(struct.pack("<III", name_offset(field), type_id, offset * 8))
    return struct.pack(
        "<HBBIIIII", extract.BTF_MAGIC, 1, 0, 24, 0, len(records),
        len(records), len(strings),
    ) + records + strings


class ExtractTests(unittest.TestCase):
    def test_release_ignores_format_strings(self):
        for release in ("5.15.180-33003255-abR965USQS2CZF5", "6.1.145-test", "6.12.0-test"):
            for end in (b"\0", b" ", b"\r", b"\n"):
                with self.subTest(release=release, end=end):
                    kernel = b"Linux version %s (%s)\0Linux version " + release.encode() + end
                    self.assertEqual(extract.BootImage(Path("Image"), kernel).release(), release)
        self.assertIsNone(extract.BootImage(Path("Image"), b"Linux version %s\0").release())

    def test_function_resolution(self):
        cases = [
            ({}, None),
            ({"helper": {0x100}, "helper.llvm.1": {0x200}}, 0x100),
            ({"helper": {0x100, 0x200}, "helper.llvm.1": {0x300}}, None),
            ({"helper.llvm.1": {0x100}, "helper.part.2": {0x100}}, 0x100),
            ({"helper.llvm.1": {0x100}, "helper.part.2": {0x200}}, None),
            ({"helper.llvm.1": {0x100, 0x200}}, None),
            ({"helper.cold": {0x100}, "other.llvm.1": {0x200}}, None),
        ]
        cases.extend(({f"helper.{suffix}.1": {0x100}}, 0x100)
                     for suffix in ("llvm", "isra", "constprop", "part"))
        for symbols, expected in cases:
            with self.subTest(symbols=symbols):
                self.assertEqual(extract.unique_function(symbols, "helper"), expected)

    def test_resolve_symbols_rebases_mangled_functions_only(self):
        symbols = {
            "configfs_read_iter.llvm.1": {0x1100},
            "configfs_bin_write_iter.isra.2": {0x1200},
            "generic_file_splice_read.constprop.3": {0x1300},
            "noop_llseek": {0x1400},
            "init_task.llvm.4": {0x1500},
        }
        result = extract.resolve_symbols(symbols, {}, extract.Btf(btf_blob()), 0x1000)
        for key, offset in (("off_configfs_read_iter", 0x100),
                            ("off_configfs_bin_write_iter", 0x200),
                            ("off_copy_splice_read", 0x300), ("off_noop_llseek", 0x400)):
            self.assertEqual(result[key], offset)
        self.assertIsNone(result["off_init_task"])

    def test_slab_cache_overlay_and_precedence(self):
        overlay = ("", 0x20, {"slab_cache": (0, 0x18)})
        page = ("page", 0x40, {"": (1, 0)})
        for extra, expected in (((), 0x18),
                                ((("slab", 0x40, {"slab_cache": (0, 0x28)}),), 0x28),
                                ((("slab", 0x40, {"slab_cache": (0, 0)}),), 0)):
            with self.subTest(extra=extra):
                btf = extract.Btf(btf_blob(overlay, page, *extra))
                self.assertEqual(extract.resolve_structs(btf)["struct_slab_cache"], expected)
        self.assertIsNone(extract.resolve_structs(extract.Btf(btf_blob()))["struct_slab_cache"])

    def test_kernel_family_and_rendering(self):
        header = (extract.DEVICE_ROOT / "offsets.h").read_text()
        for release, family in (("5.15.180-test", "5_15"), ("6.1.145-test", "6_6"),
                                ("6.6.0-test", "6_6"), ("6.11.0-test", "6_6"),
                                ("6.12.0-test", "6_12"), (None, "6_6")):
            with self.subTest(release=release):
                macro = "STRUCT_OFFSETS_" + family
                self.assertEqual(extract.kernel_struct_macro(release), macro)
                self.assertIn(macro + ",", extract.render_device(release, {}, {}, None, -2))
                self.assertIn("#define " + macro + " ", header)


class PselectTests(unittest.TestCase):
    def setUp(self):
        self.btf_raw = btf_blob(("rt_mutex_waiter", 0x58, {
            "pi_tree_entry": (0, 0x18), "wake_state": (0, 0x40),
        }))
        self.btf = extract.Btf(self.btf_raw)
        self.symbols = {
            "__arm64_sys_pselect6": {0x100}, "core_sys_select": {0x200},
            "__arm64_sys_futex": {0x300}, "do_futex": {0x400},
            "futex_wait_requeue_pi": {0x500},
        }
        self.dis = {
            "__arm64_sys_pselect6": "sub sp, sp, #0x10\nbl 0x200",
            "core_sys_select": "sub sp, sp, #0x100\nadd x20, sp, #0x80\n"
                               "add x21, sp, #0x80\ncmp x20, x21\ncmp x0, #0x30",
            "__arm64_sys_futex": "sub sp, sp, #0x10\nbl 0x400",
            "do_futex": "sub sp, sp, #0x10\nbl 0x500",
            "futex_wait_requeue_pi": "sub sp, sp, #0x100\nadd x27, sp, #0x98\n"
                                     "add x26, x27, #0x18\nstr xzr, [sp, #0x98]\n"
                                     "str wzr, [sp, #0xd8]",
        }
        self.objdump = patch.object(
            extract, "disassemble_symbol",
            side_effect=lambda tool, path, symbols, offsets, name, cap=extract.OBJDUMP_CAP: self.dis.get(name, ""),
        )
        self.objdump.start()
        self.addCleanup(self.objdump.stop)

    def derive(self):
        return extract.derive_pselect_layout("unused", Path("Image"), self.symbols,
                                             [], self.btf, 320)

    def test_original_single_candidate(self):
        result = self.derive()
        self.assertEqual(result["waiter_local"], 0x98)
        self.assertEqual(result["PSELECT_WAITER_WORD_SHIFT"], 1)

    def test_self_referential_tree_add_is_not_a_candidate(self):
        self.dis["futex_wait_requeue_pi"] += "\nadd x9, sp, #0x50\nadd x9, x9, #0x18"
        self.assertEqual(self.derive()["waiter_local"], 0x98)

    def test_wake_state_store_disambiguates(self):
        self.dis["futex_wait_requeue_pi"] += "\nadd x28, sp, #0x60\nadd x29, x28, #0x18"
        self.assertEqual(self.derive()["waiter_local"], 0x98)

    def test_load_is_not_store_evidence(self):
        self.dis["futex_wait_requeue_pi"] += (
            "\nadd x28, sp, #0x60\nadd x29, x28, #0x18\nldr w0, [sp, #0xa0]"
        )
        self.assertEqual(self.derive()["waiter_local"], 0x98)

    def test_conflicting_wake_state_stores_remain_ambiguous(self):
        self.dis["futex_wait_requeue_pi"] += (
            "\nadd x28, sp, #0x60\nadd x29, x28, #0x18\nstr wzr, [sp, #0xa0]"
        )
        with self.assertRaisesRegex(extract.ExtractError, "not unique"):
            self.derive()

    def test_field_stores_are_required(self):
        original = self.dis["futex_wait_requeue_pi"]
        for store in ("str xzr, [sp, #0x98]", "str wzr, [sp, #0xd8]"):
            with self.subTest(store=store):
                self.dis["futex_wait_requeue_pi"] = original.replace(store, store.replace("str", "ldr"))
                with self.assertRaisesRegex(extract.ExtractError, "real field store"):
                    self.derive()

    def test_impossible_overlap_is_not_a_heuristic_fallback(self):
        original = self.dis["futex_wait_requeue_pi"]
        for frame in ("0x1b0", "0x101", "0x80"):
            with self.subTest(frame=frame):
                self.dis["futex_wait_requeue_pi"] = original.replace("#0x100", "#" + frame)
                with self.assertRaises(extract.InfeasibleError):
                    self.derive()

    def test_cli_rejects_infeasible_layout_without_writing(self):
        self.dis["futex_wait_requeue_pi"] = self.dis["futex_wait_requeue_pi"].replace("#0x100", "#0x1b0")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image, symbols, output = root / "Image", root / "kallsyms", root / "out.json"
            header = bytearray(64)
            header[56:60] = b"ARM\x64"
            image.write_bytes(header + b"Linux version %s\0Linux version 5.15.180-test\0" + self.btf_raw)
            symbols.write_text("00001000 T _text\n" + "".join(
                f"{0x1000 + next(iter(values)):08x} T {name}\n"
                for name, values in self.symbols.items()
            ))
            stderr = io.StringIO()
            with patch.object(extract, "find_llvm_objdump", return_value="unused"), \
                    contextlib.redirect_stderr(stderr):
                result = extract.main([str(image), "--kallsyms", str(symbols), "--out", str(output)])
            self.assertEqual(result, 2)
            self.assertIn("pselect route not feasible", stderr.getvalue())
            self.assertNotIn("heuristic pselect_waiter_shift", stderr.getvalue())
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
