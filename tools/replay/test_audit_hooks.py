"""Tests for tools/replay/audit_hooks.py.

These tests do not require the real ra95.dat binary. They build a minimal
synthetic PE in memory and exercise the audit tool's PE parsing, VA-to-offset
mapping, byte comparison, and overlap detection logic.
"""

import contextlib
import hashlib
import io
import json
import re
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_test_binary import PE, SHIPPED_SHA256, apply_patch_descriptors  # noqa: E402
from audit_hooks import (  # noqa: E402
    CROSS_CONFIG_FILES,
    CROSS_CONFIG_LENGTH_EXCEPTIONS,
    REPO_ROOT,
    audit,
    check_manifest_completeness,
    find_duplicate_manifest_entries,
    find_overlaps,
    load_manifest,
    main,
    scan_source_declarations,
    va_to_file_offset,
    validate_manifest_completeness,
    validate_manifest_metadata,
)

AUDIT_SCRIPT = Path(__file__).resolve().parent / "audit_hooks.py"

MANIFEST_PATH = Path(__file__).resolve().parent / "addresses.json"


def build_minimal_pe(sections):
    """Build a minimal PE32 executable with the given sections.

    sections: list of (name, rva, raw_offset, data_bytes)
    Returns the PE image as bytes.
    """
    # DOS header: pad to 0x80 so e_lfanew=0x80 points at PE signature
    dos_header = bytearray(0x80)
    dos_header[0:2] = b"MZ"
    struct.pack_into("<I", dos_header, 0x3C, 0x80)  # e_lfanew

    pe_sig = b"PE\x00\x00"

    coff = bytearray(20)
    struct.pack_into("<H", coff, 0, 0x14C)  # Machine: i386
    struct.pack_into("<H", coff, 2, len(sections))  # NumberOfSections
    struct.pack_into("<H", coff, 16, 0xE0)  # SizeOfOptionalHeader

    opt = bytearray(0xE0)
    struct.pack_into("<H", opt, 0x00, 0x10B)  # Magic: PE32
    struct.pack_into("<I", opt, 0x1C, 0x400000)  # ImageBase
    struct.pack_into("<I", opt, 0x20, 0x1000)  # SectionAlignment
    struct.pack_into("<I", opt, 0x24, 0x200)  # FileAlignment
    struct.pack_into("<I", opt, 0x38, 0x1000)  # SizeOfImage
    struct.pack_into("<H", opt, 0x44, 0x103)  # Subsystem: Windows CUI
    struct.pack_into("<I", opt, 0x3C, 0x80 + 4 + 20 + 0xE0 + 40 * len(sections))  # SizeOfHeaders
    struct.pack_into("<I", opt, 0x74, 0x10)  # NumberOfRvaAndSizes

    section_headers = bytearray(40 * len(sections))
    for i, (name, rva, raw_offset, data) in enumerate(sections):
        off = i * 40
        section_headers[off:off+8] = name.ljust(8, b"\x00")[:8]
        struct.pack_into("<I", section_headers, off + 8, len(data))  # VirtualSize
        struct.pack_into("<I", section_headers, off + 12, rva)  # VirtualAddress
        struct.pack_into("<I", section_headers, off + 16, align(len(data), 0x200))  # SizeOfRawData
        struct.pack_into("<I", section_headers, off + 20, raw_offset)  # PointerToRawData
        struct.pack_into("<I", section_headers, off + 36, 0x60000020)  # Characteristics

    image = bytearray()
    image.extend(dos_header)
    image.extend(pe_sig)
    image.extend(coff)
    image.extend(opt)
    image.extend(section_headers)
    headers_size = 0x80 + 4 + 20 + 0xE0 + 40 * len(sections)
    image.extend(b"\x00" * (headers_size - len(image)))
    for name, rva, raw_offset, data in sections:
        image.extend(b"\x00" * (raw_offset - len(image)))
        image.extend(data)

    return bytes(image)


def align(value, alignment):
    return (value + alignment - 1) // alignment * alignment


class TestAuditTool(unittest.TestCase):

    def test_manifest_loads(self):
        manifest = load_manifest(MANIFEST_PATH)
        self.assertIn("hooks", manifest)
        self.assertGreaterEqual(len(manifest["hooks"]), 5)
        self.assertIn("supported_binary_sha256", manifest)
        by_addr = {h["address_int"]: h for h in manifest["hooks"]}
        self.assertIn(0x004D423E, by_addr)
        self.assertIsNotNone(by_addr[0x004D423E]["expected_bytes"])

    def test_pe_parsing_and_offset_mapping(self):
        section_data = bytearray(0x100)
        section_data[0x10:0x14] = b"\xDE\xAD\xBE\xEF"
        pe_data = build_minimal_pe([
            (b".text", 0x1000, 0x800, bytes(section_data)),
        ])
        pe = PE(pe_data)
        self.assertEqual(pe.base, 0x400000)
        offset = pe.offset(0x401010, 4)
        self.assertEqual(offset, 0x810)
        self.assertEqual(bytes(pe.data[offset:offset+4]), b"\xDE\xAD\xBE\xEF")
        with self.assertRaises(ValueError):
            pe.offset(0x405000, 1)

    def test_va_to_file_offset_helper(self):
        section_data = bytearray(0x100)
        section_data[0x20:0x24] = b"\xCA\xFE\xBA\xBE"
        pe_data = build_minimal_pe([
            (b".text", 0x2000, 0xA00, bytes(section_data)),
        ])
        pe = PE(pe_data)
        offset = va_to_file_offset(pe, 0x402020, 4)
        self.assertEqual(offset, 0xA20)
        self.assertEqual(bytes(pe.data[offset:offset+4]), b"\xCA\xFE\xBA\xBE")
        result = va_to_file_offset(pe, 0x409000, 1)
        self.assertIsNone(result)

    def test_audit_detects_mismatch(self):
        manifest = {
            "schema": 1,
            "supported_binary_sha256": "placeholder",
            "supported_binary_name": "test",
            "hooks": [
                {
                    "address": "0x402020",
                    "address_int": 0x402020,
                    "file": "test.asm",
                    "line": 1,
                    "type": "hack",
                    "length": 4,
                    "expected_bytes": "deadbeef",
                    "description": "test hook",
                    "verified": False,
                },
                {
                    "address": "0x402030",
                    "address_int": 0x402030,
                    "file": "test.asm",
                    "line": 2,
                    "type": "hack",
                    "length": 2,
                    "expected_bytes": "cafe",
                    "description": "test hook 2",
                    "verified": False,
                },
            ],
        }

        section_data = bytearray(0x100)
        section_data[0x20:0x24] = b"\xDE\xAD\xBE\xEF"
        section_data[0x30:0x32] = b"\x00\x00"
        pe_data = build_minimal_pe([
            (b".text", 0x2000, 0xA00, bytes(section_data)),
        ])
        manifest["supported_binary_sha256"] = hashlib.sha256(pe_data).hexdigest()

        with tempfile.NamedTemporaryFile(suffix=".dat", delete=False) as bin_f:
            bin_f.write(pe_data)
            bin_path = bin_f.name
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as man_f:
            json.dump(manifest, man_f)
            man_path = man_f.name

        try:
            rc = audit(bin_path, man_path, builder_sha=manifest["supported_binary_sha256"])
            self.assertEqual(rc, 1, "Audit should fail due to byte mismatch")
        finally:
            Path(bin_path).unlink(missing_ok=True)
            Path(man_path).unlink(missing_ok=True)

    def test_audit_passes_when_bytes_match(self):
        manifest = {
            "schema": 1,
            "supported_binary_sha256": "placeholder",
            "supported_binary_name": "test",
            "hooks": [
                {
                    "address": "0x402020",
                    "address_int": 0x402020,
                    "file": "test.asm",
                    "line": 1,
                    "type": "hack",
                    "length": 4,
                    "expected_bytes": "deadbeef",
                    "description": "test hook",
                    "verified": False,
                },
            ],
        }

        section_data = bytearray(0x100)
        section_data[0x20:0x24] = b"\xDE\xAD\xBE\xEF"
        pe_data = build_minimal_pe([
            (b".text", 0x2000, 0xA00, bytes(section_data)),
        ])
        manifest["supported_binary_sha256"] = hashlib.sha256(pe_data).hexdigest()

        with tempfile.NamedTemporaryFile(suffix=".dat", delete=False) as bin_f:
            bin_f.write(pe_data)
            bin_path = bin_f.name
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as man_f:
            json.dump(manifest, man_f)
            man_path = man_f.name

        try:
            rc = audit(bin_path, man_path, builder_sha=manifest["supported_binary_sha256"])
            self.assertEqual(rc, 0, "Audit should pass when bytes match")
        finally:
            Path(bin_path).unlink(missing_ok=True)
            Path(man_path).unlink(missing_ok=True)

    def test_audit_detects_overlaps(self):
        manifest = {
            "schema": 1,
            "supported_binary_sha256": "placeholder",
            "supported_binary_name": "test",
            "hooks": [
                {
                    "address": "0x402020",
                    "address_int": 0x402020,
                    "file": "a.asm",
                    "line": 1,
                    "type": "hack",
                    "length": 10,
                    "expected_bytes": "deadbeefdeadbeefdeadbeef",
                    "description": "hook a",
                    "verified": False,
                },
                {
                    "address": "0x402025",
                    "address_int": 0x402025,
                    "file": "b.asm",
                    "line": 1,
                    "type": "hack",
                    "length": 10,
                    "expected_bytes": "cafecafecafecafecafecafe",
                    "description": "hook b",
                    "verified": False,
                },
            ],
        }

        section_data = bytearray(0x100)
        pe_data = build_minimal_pe([
            (b".text", 0x2000, 0xA00, bytes(section_data)),
        ])
        manifest["supported_binary_sha256"] = hashlib.sha256(pe_data).hexdigest()

        with tempfile.NamedTemporaryFile(suffix=".dat", delete=False) as bin_f:
            bin_f.write(pe_data)
            bin_path = bin_f.name
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as man_f:
            json.dump(manifest, man_f)
            man_path = man_f.name

        try:
            rc = audit(bin_path, man_path, builder_sha=manifest["supported_binary_sha256"])
            self.assertNotEqual(rc, 0, "Audit should fail due to overlap or mismatch")
        finally:
            Path(bin_path).unlink(missing_ok=True)
            Path(man_path).unlink(missing_ok=True)

    def test_real_manifest_addresses_are_sorted(self):
        manifest = load_manifest(MANIFEST_PATH)
        addrs = [h["address_int"] for h in manifest["hooks"]]
        self.assertEqual(addrs, sorted(addrs), "Manifest hooks should be sorted by address")

    def test_no_duplicate_addresses_within_file(self):
        manifest = load_manifest(MANIFEST_PATH)
        from collections import Counter
        per_file = Counter((h["file"], h["address_int"]) for h in manifest["hooks"])
        dups = {k: n for k, n in per_file.items() if n > 1}
        self.assertEqual(len(dups), 0, f"Within-file duplicates: {dups}")


def make_hook(address, length=5, file="src/a.asm", line=1, macro="hack", expected=None):
    return {
        "address": f"0x{address:08X}",
        "address_int": address,
        "file": file,
        "line": line,
        "type": macro,
        "length": length,
        "expected_bytes": expected,
        "description": "",
        "verified": False,
    }


def make_manifest(hooks, sha=SHIPPED_SHA256):
    return {"schema": 1, "supported_binary_sha256": sha,
            "supported_binary_name": "synthetic", "hooks": hooks}


def write_tree(root, files):
    """Write {relative path: text} under root."""
    for rel, text in files.items():
        path = Path(root) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


# One synthetic source tree: a.asm declares two hooks, b.asm one wrapper hook.
SYNTHETIC_SOURCES = {
    "src/a.asm": (
        '%include "macros/patch.inc"\n'
        "; hack 0x00499999 is only a comment\n"
        "hack 0x00401000, 0x00401008 ; first\n"
        "    nop\n"
        "@HACK 0x00402000, _Foo\n"
        "    nop\n"
        "@ENDHACK\n"
    ),
    "tools/replay/b.asm": "FILE_HOOK 0x00403000, Name, Other, 2\n",
}
SYNTHETIC_HOOKS = [
    make_hook(0x00401000, 8, "src/a.asm", 3),
    make_hook(0x00402000, 5, "src/a.asm", 5, "@HACK"),
    make_hook(0x00403000, 5, "tools/replay/b.asm", 1, "FILE_HOOK"),
]


class ManifestFixtureCase(unittest.TestCase):
    """Base: a temp source tree plus helpers to write a manifest for it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        write_tree(self.root, SYNTHETIC_SOURCES)

    def write_manifest(self, hooks, name="addresses.json"):
        path = self.root / name
        path.write_text(json.dumps(make_manifest(hooks)))
        return path

    def run_check(self, hooks):
        """Run the --check-manifest logic in-process; return (rc, output)."""
        manifest = self.write_manifest(hooks)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = check_manifest_completeness(manifest, self.root)
        return rc, out.getvalue()

    def run_cli(self, hooks):
        """Run the real command line as a subprocess; return CompletedProcess."""
        manifest = self.write_manifest(hooks)
        return subprocess.run(
            [sys.executable, str(AUDIT_SCRIPT), "--check-manifest",
             "--manifest", str(manifest), "--source-root", str(self.root)],
            capture_output=True, text=True)


class TestManifestCompleteness(ManifestFixtureCase):

    def test_complete_manifest_passes(self):
        report = validate_manifest_completeness(make_manifest(SYNTHETIC_HOOKS), self.root)
        self.assertEqual(report.errors(), [])
        self.assertEqual(report.declarations, 3)
        rc, _ = self.run_check(SYNTHETIC_HOOKS)
        self.assertEqual(rc, 0)

    def test_missing_entry_is_detected_with_actionable_message(self):
        hooks = [h for h in SYNTHETIC_HOOKS if h["address_int"] != 0x00402000]
        report = validate_manifest_completeness(make_manifest(hooks), self.root)
        self.assertEqual([(d.file, d.line, d.address) for d in report.missing],
                         [("src/a.asm", 5, 0x00402000)])
        message = report.errors()[0]
        for fragment in ("MISSING", "src/a.asm:5", "@HACK", "0x00402000", "Add an entry"):
            self.assertIn(fragment, message)
        rc, output = self.run_check(hooks)
        self.assertEqual(rc, 1)
        self.assertIn("MISSING", output)

    def test_unexpected_entry_is_detected_with_actionable_message(self):
        stale = make_hook(0x00404000, 5, "src/a.asm", 40)
        report = validate_manifest_completeness(make_manifest(SYNTHETIC_HOOKS + [stale]), self.root)
        self.assertEqual(report.missing, [])
        self.assertEqual([(i, h["address_int"]) for i, h in report.unexpected], [(3, 0x00404000)])
        message = report.errors()[0]
        for fragment in ("UNEXPECTED", "hook[3]", "src/a.asm:40", "0x00404000", "Remove the entry"):
            self.assertIn(fragment, message)
        rc, output = self.run_check(SYNTHETIC_HOOKS + [stale])
        self.assertEqual(rc, 1)
        self.assertIn("UNEXPECTED", output)

    def test_entry_for_wrong_file_is_both_missing_and_unexpected(self):
        moved = [dict(h, file="src/other.asm") if h["address_int"] == 0x00402000 else h
                 for h in SYNTHETIC_HOOKS]
        report = validate_manifest_completeness(make_manifest(moved), self.root)
        self.assertEqual(len(report.missing), 1)
        self.assertEqual(len(report.unexpected), 1)

    def test_duplicate_manifest_entries_are_detected(self):
        hooks = SYNTHETIC_HOOKS + [dict(SYNTHETIC_HOOKS[0], line=99)]
        errors = find_duplicate_manifest_entries(make_manifest(hooks))
        self.assertEqual(len(errors), 1)
        for fragment in ("DUPLICATE", "src/a.asm", "0x00401000", "hook[0]", "hook[3]", "Keep exactly one"):
            self.assertIn(fragment, errors[0])
        rc, output = self.run_check(hooks)
        self.assertEqual(rc, 1)
        self.assertIn("DUPLICATE manifest entries", output)

    def test_same_address_in_different_files_is_not_a_duplicate(self):
        hooks = SYNTHETIC_HOOKS + [make_hook(0x00401000, 8, "src/elsewhere.asm", 1)]
        self.assertEqual(find_duplicate_manifest_entries(make_manifest(hooks)), [])

    def test_duplicate_source_declaration_is_detected(self):
        write_tree(self.root, {"src/a.asm": SYNTHETIC_SOURCES["src/a.asm"] + "hack 0x00401000\n"})
        report = validate_manifest_completeness(make_manifest(SYNTHETIC_HOOKS), self.root)
        self.assertEqual(len(report.duplicate_source), 1)
        self.assertIn("DUPLICATE declaration in source", report.errors()[0])
        rc, _ = self.run_check(SYNTHETIC_HOOKS)
        self.assertEqual(rc, 1)

    def test_uppercase_0X_prefix_is_scanned(self):
        # Regression: a case-sensitive "0x" match silently skipped "0X005291EA".
        write_tree(self.root, {"src/c.asm": "@HACK 0X00405000, _Upper\n@ENDHACK\n"})
        decls, problems, _, _ = scan_source_declarations(self.root)
        self.assertEqual(problems, [])
        self.assertIn(("src/c.asm", 0x00405000), {(d.file, d.address) for d in decls})
        report = validate_manifest_completeness(make_manifest(SYNTHETIC_HOOKS), self.root)
        self.assertEqual([d.address for d in report.missing], [0x00405000])

    def test_wrapper_macro_invocations_count_but_macro_body_does_not(self):
        write_tree(self.root, {"src/limit.asm": (
            "%macro sleephack 1\n"
            "    hack %1\n"
            "        nop\n"
            "%endmacro\n"
            "sleephack 0x00406000 ;one\n"
            "sleephack 0x00406100 ;two\n"
        )})
        decls, problems, _, _ = scan_source_declarations(self.root)
        self.assertEqual(problems, [])
        self.assertEqual(sorted(d.address for d in decls if d.file == "src/limit.asm"),
                         [0x00406000, 0x00406100])

    def test_unregistered_wrapper_macro_is_an_error_not_silently_skipped(self):
        write_tree(self.root, {"src/new.asm": (
            "%macro brand_new_hook 1\n"
            "    @HACK %1, somewhere\n"
            "%endmacro\n"
            "brand_new_hook 0x00407000\n"
        )})
        _, problems, _, _ = scan_source_declarations(self.root)
        self.assertEqual(len(problems), 1)
        self.assertIn("brand_new_hook", problems[0])
        self.assertIn("HOOK_MACROS", problems[0])
        report = validate_manifest_completeness(make_manifest(SYNTHETIC_HOOKS), self.root)
        self.assertFalse(report.ok)

    def test_unreadable_declaration_is_an_error_not_silently_skipped(self):
        write_tree(self.root, {"src/sym.asm": "hack SOME_SYMBOL\n"})
        _, problems, _, _ = scan_source_declarations(self.root)
        self.assertEqual(len(problems), 1)
        self.assertIn("src/sym.asm:1", problems[0])
        self.assertIn("cannot read a literal", problems[0])

    def test_subdirectories_and_other_macros_are_out_of_scope(self):
        write_tree(self.root, {
            "src/todo/unbuilt.asm": "hack 0x00408000\n",
            "src/direct.asm": "@LJMP 0x00409000, target\n@CLEAR 0x0040A000, 0x90, 0x0040A005\n",
        })
        decls, problems, _, direct = scan_source_declarations(self.root)
        self.assertEqual(problems, [])
        self.assertEqual(len(decls), 3)  # only the original three
        self.assertEqual(direct, 2)      # counted so the report can state them
        self.assertTrue(validate_manifest_completeness(make_manifest(SYNTHETIC_HOOKS), self.root).ok)

    def test_missing_source_directory_is_an_error(self):
        _, problems, _, _ = scan_source_declarations(self.root, ("src", "no/such/dir"))
        self.assertEqual(len(problems), 1)
        self.assertIn("source directory not found", problems[0])

    def test_real_manifest_is_complete_for_real_sources(self):
        manifest = load_manifest()
        report = validate_manifest_completeness(manifest, REPO_ROOT)
        self.assertEqual(report.errors(), [])
        self.assertEqual(report.declarations, len(manifest["hooks"]))
        self.assertEqual(find_duplicate_manifest_entries(manifest), [])
        self.assertEqual(validate_manifest_metadata(manifest), [])


class TestCheckManifestCli(ManifestFixtureCase):

    def test_success_exits_zero(self):
        result = self.run_cli(SYNTHETIC_HOOKS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Manifest check PASSED", result.stdout)

    def test_missing_entry_exits_nonzero(self):
        result = self.run_cli(SYNTHETIC_HOOKS[:2])
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING", result.stdout)
        self.assertIn("Manifest check FAILED", result.stdout)

    def test_unexpected_entry_exits_nonzero(self):
        result = self.run_cli(SYNTHETIC_HOOKS + [make_hook(0x00404000, 5, "src/a.asm", 40)])
        self.assertEqual(result.returncode, 1)
        self.assertIn("UNEXPECTED", result.stdout)

    def test_duplicate_entry_exits_nonzero(self):
        result = self.run_cli(SYNTHETIC_HOOKS + [dict(SYNTHETIC_HOOKS[1])])
        self.assertEqual(result.returncode, 1)
        self.assertIn("DUPLICATE", result.stdout)

    def test_conflicting_overlap_exits_nonzero(self):
        # b.asm's hook moved onto a.asm's range: complete, but a real conflict.
        write_tree(self.root, {"tools/replay/b.asm": "FILE_HOOK 0x00401004, Name, Other, 2\n"})
        hooks = SYNTHETIC_HOOKS[:2] + [make_hook(0x00401004, 5, "tools/replay/b.asm", 1, "FILE_HOOK")]
        result = self.run_cli(hooks)
        self.assertEqual(result.returncode, 1)
        self.assertIn("CONFLICTING ranges", result.stdout)

    def test_manifest_with_wrong_sha_exits_nonzero(self):
        manifest = make_manifest(SYNTHETIC_HOOKS, sha="0" * 64)
        path = self.root / "bad_sha.json"
        path.write_text(json.dumps(manifest))
        result = subprocess.run(
            [sys.executable, str(AUDIT_SCRIPT), "--check-manifest", "--manifest", str(path),
             "--source-root", str(self.root)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("SHIPPED_SHA256", result.stdout)

    def test_unreadable_manifest_exits_nonzero(self):
        result = subprocess.run(
            [sys.executable, str(AUDIT_SCRIPT), "--check-manifest", "--manifest",
             str(self.root / "missing.json"), "--source-root", str(self.root)],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot read manifest", result.stdout)

    def test_real_repository_passes(self):
        result = subprocess.run([sys.executable, str(AUDIT_SCRIPT), "--check-manifest"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_usage_errors_exit_two(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([]), 2)
        result = subprocess.run([sys.executable, str(AUDIT_SCRIPT), "--check-manifest", "ra95.dat"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)


class TestCrossConfigOverlaps(unittest.TestCase):
    SPECTATOR = "src/spectator.asm"
    REPLAY_SPECTATOR = "tools/replay/replay-spectator.asm"

    def test_cross_config_pair_with_same_address_and_length_is_legitimate(self):
        hooks = [make_hook(0x00568F2E, 10, self.SPECTATOR, 19),
                 make_hook(0x00568F2E, 10, self.REPLAY_SPECTATOR, 11)]
        real, cross = find_overlaps(hooks)
        self.assertEqual(real, [])
        self.assertEqual(len(cross), 1)

    def test_documented_length_exception_is_legitimate(self):
        hooks = [make_hook(0x0053DFD7, 5, self.SPECTATOR, 247, "@HACK"),
                 make_hook(0x0053DFD7, 6, self.REPLAY_SPECTATOR, 102)]
        real, cross = find_overlaps(hooks)
        self.assertEqual(real, [])
        self.assertEqual(len(cross), 1)
        self.assertIn("mutually exclusive", cross[0][2])

    def test_exception_is_pinned_to_the_documented_lengths(self):
        hooks = [make_hook(0x0053DFD7, 5, self.SPECTATOR, 247, "@HACK"),
                 make_hook(0x0053DFD7, 8, self.REPLAY_SPECTATOR, 102)]
        real, cross = find_overlaps(hooks)
        self.assertEqual(len(real), 1)
        self.assertEqual(cross, [])

    def test_cross_config_pair_with_undocumented_length_difference_is_real(self):
        hooks = [make_hook(0x00401000, 5, self.SPECTATOR, 1),
                 make_hook(0x00401000, 6, self.REPLAY_SPECTATOR, 1)]
        real, cross = find_overlaps(hooks)
        self.assertEqual((len(real), len(cross)), (1, 0))

    def test_cross_config_pair_with_different_start_is_real(self):
        hooks = [make_hook(0x00401000, 8, self.SPECTATOR, 1),
                 make_hook(0x00401004, 8, self.REPLAY_SPECTATOR, 1)]
        real, cross = find_overlaps(hooks)
        self.assertEqual((len(real), len(cross)), (1, 0))

    def test_same_address_in_unrelated_files_is_real(self):
        hooks = [make_hook(0x00401000, 5, "src/x.asm", 1), make_hook(0x00401000, 5, "src/y.asm", 1)]
        real, cross = find_overlaps(hooks)
        self.assertEqual((len(real), len(cross)), (1, 0))

    def test_one_file_of_a_pair_with_an_unrelated_file_is_real(self):
        hooks = [make_hook(0x00401000, 5, self.SPECTATOR, 1), make_hook(0x00401000, 5, "src/y.asm", 1)]
        real, _ = find_overlaps(hooks)
        self.assertEqual(len(real), 1)

    def test_overlap_within_one_file_is_real_even_for_a_cross_config_file(self):
        hooks = [make_hook(0x00401000, 8, self.SPECTATOR, 1), make_hook(0x00401004, 8, self.SPECTATOR, 9)]
        real, cross = find_overlaps(hooks)
        self.assertEqual((len(real), len(cross)), (1, 0))

    def test_adjacent_ranges_do_not_overlap(self):
        hooks = [make_hook(0x00401000, 5, "src/x.asm", 1), make_hook(0x00401005, 5, "src/y.asm", 1)]
        self.assertEqual(find_overlaps(hooks), ([], []))

    def test_real_manifest_has_only_documented_cross_config_overlaps(self):
        hooks = load_manifest()["hooks"]
        real, cross = find_overlaps(hooks)
        self.assertEqual(real, [], f"genuine overlaps: {real}")
        # Every cross-config overlap involves a documented pair, and the pinned
        # length exception is actually exercised by the real data.
        for a, b, _ in cross:
            self.assertIn(frozenset({a.file, b.file}), CROSS_CONFIG_FILES)
        exception_address, _ = next(iter(CROSS_CONFIG_LENGTH_EXCEPTIONS))
        self.assertIn(exception_address, {a.start for a, _, _ in cross})
        # Every address shared by two manifest entries is one of those overlaps.
        shared = {}
        for h in hooks:
            shared.setdefault(h["address_int"], []).append(h["file"])
        self.assertEqual({addr for addr, files in shared.items() if len(files) > 1},
                         {a.start for a, _, _ in cross})


class TestAuditOverlapHandling(unittest.TestCase):
    """audit() against a synthetic binary: overlaps must fail it, cross-config must not."""

    def run_audit(self, hooks, section_data=None):
        data = bytearray(0x100) if section_data is None else section_data
        pe_data = build_minimal_pe([(b".text", 0x2000, 0xA00, bytes(data))])
        sha = hashlib.sha256(pe_data).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            binary, manifest = Path(tmp) / "bin.dat", Path(tmp) / "m.json"
            binary.write_bytes(pe_data)
            manifest.write_text(json.dumps(make_manifest(hooks, sha)))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = audit(binary, manifest, builder_sha=sha)
        return rc, out.getvalue()

    def test_real_overlap_fails_even_when_bytes_match(self):
        data = bytearray(0x100)
        data[0x20:0x23] = b"\xDE\xAD\xBE"
        # Both hooks' expected bytes match the binary, but they share byte 0x402021.
        hooks = [make_hook(0x402020, 2, "src/x.asm", 1, expected="dead"),
                 make_hook(0x402021, 2, "src/y.asm", 1, expected="adbe")]
        rc, output = self.run_audit(hooks, data)
        self.assertIn("Verified OK:   2", output)
        self.assertIn("Verified BAD:  0", output)
        self.assertIn("REAL overlapping patch ranges: 1", output)
        self.assertEqual(rc, 1)

    def test_overlap_without_expected_bytes_still_fails(self):
        hooks = [make_hook(0x402020, 8, "src/x.asm", 1), make_hook(0x402024, 8, "src/y.asm", 1)]
        rc, output = self.run_audit(hooks)
        self.assertEqual(rc, 1)
        self.assertIn("REAL overlapping patch ranges", output)

    def test_cross_config_duplicate_passes(self):
        hooks = [make_hook(0x402020, 8, "src/spectator.asm", 1),
                 make_hook(0x402020, 8, "tools/replay/replay-spectator.asm", 1)]
        rc, output = self.run_audit(hooks)
        self.assertEqual(rc, 0, output)
        self.assertIn("Documented cross-configuration overlaps: 1", output)

    def test_full_signature_longer_than_patch_is_compared(self):
        data = bytearray(0x100)
        data[0x20:0x28] = bytes(range(1, 9))
        good = make_hook(0x402020, 5, expected=bytes(range(1, 9)).hex())
        rc, _ = self.run_audit([good], data)
        self.assertEqual(rc, 0)
        # Differs only in the byte beyond the 5-byte patch: must still fail.
        bad = make_hook(0x402020, 5, expected=(bytes(range(1, 8)) + b"\xFF").hex())
        rc, output = self.run_audit([bad], data)
        self.assertEqual(rc, 1)
        self.assertIn("MISMATCH", output)

    def test_invalid_manifest_is_refused(self):
        hooks = [dict(make_hook(0x402020, 5), address_int=0x402021)]
        rc, output = self.run_audit(hooks)
        self.assertEqual(rc, 1)
        self.assertIn("does not match address", output)

    def test_manifest_sha_must_agree_with_builder_by_default(self):
        pe_data = build_minimal_pe([(b".text", 0x2000, 0xA00, bytes(0x100))])
        sha = hashlib.sha256(pe_data).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            binary, manifest = Path(tmp) / "bin.dat", Path(tmp) / "m.json"
            binary.write_bytes(pe_data)
            manifest.write_text(json.dumps(make_manifest([make_hook(0x402020, 5)], sha)))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(audit(binary, manifest), 1)  # default builder_sha = SHIPPED_SHA256


def patch_blob(*descriptors):
    """Build a linked `.patch` section image: (address, replacement bytes)..."""
    return b"".join(struct.pack("<II", address, len(data)) + data for address, data in descriptors)


class TestSignatureVerificationUsesImmutableOriginal(unittest.TestCase):
    """build_test_binary.apply_patch_descriptors must verify signatures against
    the original input bytes, never against the partially patched image."""

    BASE = 0x402000
    ORIGINAL_SIGNATURE = bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88])
    EARLIER_PATCH = (BASE + 0x14, b"\xAA\xBB")  # lands inside the later hook's signature

    def setUp(self):
        section = bytearray(0x100)
        section[0x10:0x18] = self.ORIGINAL_SIGNATURE
        self.original = build_minimal_pe([(b".text", 0x2000, 0xA00, bytes(section))])
        self.image = PE(self.original)
        self.hook = self.BASE + 0x10
        self.addresses = {self.hook, self.EARLIER_PATCH[0]}

    def apply(self, signature, descriptors=None, original=None, image=None):
        descriptors = descriptors or [self.EARLIER_PATCH, (self.hook, b"\xE9\x00")]
        return apply_patch_descriptors(
            image or self.image, self.original if original is None else original,
            patch_blob(*descriptors), {self.hook: signature}, self.addresses)

    def test_correct_signature_passes_even_after_an_earlier_patch_touched_it(self):
        # The earlier patch rewrites bytes inside this hook's 8-byte signature.
        # Reading the signature from the patched image would raise a false mismatch.
        records = self.apply(self.ORIGINAL_SIGNATURE)
        self.assertEqual(len(records), 2)
        self.assertEqual(bytes(self.image.data[0xA14:0xA16]), b"\xAA\xBB")  # patch applied (file offset)

    def test_signature_matching_only_the_patched_image_is_rejected(self):
        # What the image looks like after the earlier patch is NOT the original:
        # reading the mutable image would wrongly accept this signature.
        patched_view = bytearray(self.ORIGINAL_SIGNATURE)
        patched_view[4:6] = b"\xAA\xBB"
        with self.assertRaisesRegex(ValueError, "Unexpected bytes at 0x402010"):
            self.apply(bytes(patched_view))

    def test_wrong_signature_fails_with_expected_and_actual_bytes(self):
        wrong = bytes(reversed(self.ORIGINAL_SIGNATURE))
        with self.assertRaises(ValueError) as caught:
            self.apply(wrong, descriptors=[(self.hook, b"\xE9\x00")])
        message = str(caught.exception)
        self.assertIn(f"expected {wrong.hex()}", message)
        self.assertIn(f"got {self.ORIGINAL_SIGNATURE.hex()}", message)

    def test_mismatch_leaves_the_image_unpatched_at_that_hook(self):
        with self.assertRaises(ValueError):
            self.apply(b"\x00" * 8, descriptors=[(self.hook, b"\xE9\x00")])
        self.assertEqual(bytes(self.image.data), self.original)

    def test_signature_extending_beyond_the_section_fails(self):
        address = self.BASE + 0x1F8
        with self.assertRaisesRegex(ValueError, "extends beyond section"):
            apply_patch_descriptors(self.image, self.original, patch_blob((address, b"\x90\x90")),
                                    {address: bytes(16)}, {address})

    def test_audit_records_the_original_bytes_as_before(self):
        records = self.apply(self.ORIGINAL_SIGNATURE)
        by_address = {r["address"]: r for r in records}
        self.assertEqual(by_address[hex(self.EARLIER_PATCH[0])]["before"],
                         self.ORIGINAL_SIGNATURE[4:6].hex())
        self.assertEqual(by_address[hex(self.hook)]["before"], self.ORIGINAL_SIGNATURE[:2].hex())

    def test_original_input_is_never_modified(self):
        snapshot = bytes(self.original)
        self.apply(self.ORIGINAL_SIGNATURE)
        self.assertIs(type(self.original), bytes)
        self.assertEqual(self.original, snapshot)
        self.assertNotEqual(bytes(self.image.data), snapshot)  # only the image changed

    def test_mutable_or_already_patched_originals_are_refused(self):
        with self.assertRaises(TypeError):
            self.apply(self.ORIGINAL_SIGNATURE, original=bytearray(self.original))
        patched = PE(self.original)
        patched.data[0xA10] ^= 0xFF
        with self.assertRaisesRegex(ValueError, "unmodified original"):
            self.apply(self.ORIGINAL_SIGNATURE, image=patched)

    def test_descriptor_without_manifest_entry_is_rejected_with_correct_hint(self):
        with self.assertRaises(ValueError) as caught:
            apply_patch_descriptors(self.image, self.original,
                                    patch_blob((self.BASE + 0x40, b"\x90")), {}, set())
        self.assertIn("no manifest entry", str(caught.exception))
        self.assertIn("audit_hooks.py --check-manifest", str(caught.exception))

    def test_overlapping_patches_are_still_rejected(self):
        a, b = self.BASE + 0x30, self.BASE + 0x32
        with self.assertRaisesRegex(ValueError, "Overlapping patches"):
            apply_patch_descriptors(self.image, self.original,
                                    patch_blob((a, b"\x90" * 4), (b, b"\x90" * 4)), {}, {a, b})

    def test_builder_sha_constant_is_unchanged(self):
        self.assertEqual(SHIPPED_SHA256,
                         "3d9eef850b9d59191330d3dc4a60ca1a1741663d62bf4c817f1203db813af60e")


class TestContributingMatchesManifest(unittest.TestCase):
    """CONTRIBUTING.md must not go stale against the manifest again."""

    def setUp(self):
        self.text = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        self.hooks = load_manifest()["hooks"]

    def test_hook_counts_match_the_manifest(self):
        total = len(self.hooks)
        with_bytes = sum(1 for h in self.hooks if h["expected_bytes"] is not None)
        claims = re.findall(r"(\d+) of (\d+) hooks", self.text)
        self.assertTrue(claims, "CONTRIBUTING.md should state how many hooks have expected bytes")
        for have, of in claims:
            self.assertEqual((int(have), int(of)), (with_bytes, total))
        for remaining in re.findall(r"remaining (\d+) hooks", self.text):
            self.assertEqual(int(remaining), total - with_bytes)

    def test_documents_the_check_manifest_command(self):
        self.assertIn("python3 tools/replay/audit_hooks.py --check-manifest", self.text)


if __name__ == "__main__":
    unittest.main()
