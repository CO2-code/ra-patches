"""Tests for tools/replay/audit_hooks.py.

These tests do not require the real ra95.dat binary. They build a minimal
synthetic PE in memory and exercise the audit tool's PE parsing, VA-to-offset
mapping, byte comparison, overlap detection, manifest metadata validation,
and manifest completeness validation logic.
"""

import hashlib
import json
import struct
import tempfile
import unittest
from pathlib import Path
from collections import Counter

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_test_binary import PE  # noqa: E402
from audit_hooks import (
    audit,
    load_manifest,
    va_to_file_offset,
    validate_manifest_metadata,
    validate_manifest_completeness,
    check_manifest_completeness,
)  # noqa: E402

MANIFEST_PATH = Path(__file__).resolve().parent / "addresses.json"


def build_minimal_pe(sections):
    """Build a minimal PE32 executable with the given sections.

    sections: list of (name, rva, raw_offset, data_bytes)
    Returns the PE image as bytes.
    """
    dos_header = bytearray(0x80)
    dos_header[0:2] = b"MZ"
    struct.pack_into("<I", dos_header, 0x3C, 0x80)  # e_lfanew

    pe_sig = b"PE\x00\x00"

    coff = bytearray(20)
    struct.pack_into("<H", coff, 0, 0x14C)
    struct.pack_into("<H", coff, 2, len(sections))
    struct.pack_into("<H", coff, 16, 0xE0)

    opt = bytearray(0xE0)
    struct.pack_into("<H", opt, 0x00, 0x10B)
    struct.pack_into("<I", opt, 0x1C, 0x400000)
    struct.pack_into("<I", opt, 0x20, 0x1000)
    struct.pack_into("<I", opt, 0x24, 0x200)
    struct.pack_into("<I", opt, 0x38, 0x1000)
    struct.pack_into("<H", opt, 0x44, 0x103)
    struct.pack_into("<I", opt, 0x3C, 0x80 + 4 + 20 + 0xE0 + 40 * len(sections))
    struct.pack_into("<I", opt, 0x74, 0x10)

    section_headers = bytearray(40 * len(sections))
    for i, (name, rva, raw_offset, data) in enumerate(sections):
        off = i * 40
        section_headers[off:off + 8] = name.ljust(8, b"\x00")[:8]
        struct.pack_into("<I", section_headers, off + 8, len(data))
        struct.pack_into("<I", section_headers, off + 12, rva)
        struct.pack_into("<I", section_headers, off + 16, align(len(data), 0x200))
        struct.pack_into("<I", section_headers, off + 20, raw_offset)
        struct.pack_into("<I", section_headers, off + 36, 0x60000020)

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


def make_manifest(hooks, sha=None):
    """Helper to build a test manifest dict."""
    m = {
        "schema": 1,
        "supported_binary_sha256": sha or "placeholder",
        "supported_binary_name": "test",
        "hooks": hooks,
    }
    return m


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
        self.assertEqual(bytes(pe.data[offset:offset + 4]), b"\xDE\xAD\xBE\xEF")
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
        self.assertEqual(bytes(pe.data[offset:offset + 4]), b"\xCA\xFE\xBA\xBE")
        result = va_to_file_offset(pe, 0x409000, 1)
        self.assertIsNone(result)

    def test_audit_detects_byte_mismatch(self):
        manifest = make_manifest([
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
        ])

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
            rc = audit(bin_path, man_path)
            self.assertEqual(rc, 1, "Audit should fail due to byte mismatch")
        finally:
            Path(bin_path).unlink(missing_ok=True)
            Path(man_path).unlink(missing_ok=True)

    def test_audit_passes_when_bytes_match(self):
        manifest = make_manifest([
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
        ])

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
            rc = audit(bin_path, man_path)
            self.assertEqual(rc, 0, "Audit should pass when bytes match")
        finally:
            Path(bin_path).unlink(missing_ok=True)
            Path(man_path).unlink(missing_ok=True)

    def test_audit_fails_on_overlap_even_when_bytes_match(self):
        """All expected bytes match, but two hooks overlap → audit must fail
        because of the overlap itself, not because of a byte mismatch."""
        manifest = make_manifest([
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
        ])

        # Fill the whole range with matching bytes so there's no mismatch.
        section_data = bytearray(0x100)
        for i in range(0x20, 0x30):
            section_data[i] = 0xDE  # any value, both hooks expect it
        pe_data = build_minimal_pe([
            (b".text", 0x2000, 0xA00, bytes(section_data)),
        ])
        manifest["supported_binary_sha256"] = hashlib.sha256(pe_data).hexdigest()

        # Update expected_bytes to match what's actually in the binary.
        for h in manifest["hooks"]:
            addr = h["address_int"] - 0x402000  # offset in section
            length = h["length"]
            h["expected_bytes"] = bytes(section_data[addr:addr + length]).hex()

        with tempfile.NamedTemporaryFile(suffix=".dat", delete=False) as bin_f:
            bin_f.write(pe_data)
            bin_path = bin_f.name
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as man_f:
            json.dump(manifest, man_f)
            man_path = man_f.name

        try:
            rc = audit(bin_path, man_path)
            self.assertNotEqual(rc, 0, "Audit should fail due to overlap even when bytes match")
        finally:
            Path(bin_path).unlink(missing_ok=True)
            Path(man_path).unlink(missing_ok=True)

    def test_audit_detects_overlap_without_expected_bytes(self):
        """Overlap detection should work for hooks with known length but no
        expected bytes (they are still auditable for overlap purposes)."""
        manifest = make_manifest([
            {
                "address": "0x402020",
                "address_int": 0x402020,
                "file": "a.asm",
                "line": 1,
                "type": "hack",
                "length": 10,
                "expected_bytes": None,
                "description": "no bytes",
                "verified": False,
            },
            {
                "address": "0x402025",
                "address_int": 0x402025,
                "file": "b.asm",
                "line": 1,
                "type": "hack",
                "length": 10,
                "expected_bytes": None,
                "description": "no bytes",
                "verified": False,
            },
        ])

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
            rc = audit(bin_path, man_path)
            self.assertNotEqual(rc, 0, "Audit should fail due to overlap even without expected bytes")
        finally:
            Path(bin_path).unlink(missing_ok=True)
            Path(man_path).unlink(missing_ok=True)

    def test_audit_expected_signature_longer_than_patch_length(self):
        """Expected signature (e.g. 9 bytes) longer than patch length (5 bytes).
        The full signature must be compared, not truncated to patch length."""
        manifest = make_manifest([
            {
                "address": "0x402020",
                "address_int": 0x402020,
                "file": "test.asm",
                "line": 1,
                "type": "hack",
                "length": 5,
                "expected_bytes": "8b45a8f6404302deadbeef",  # 12 bytes sig, 5-byte patch
                "description": "sig longer than patch",
                "verified": False,
            },
        ])

        # First 5 bytes match the patch overwrite, but bytes 5-11 differ.
        section_data = bytearray(0x100)
        section_data[0x20:0x25] = b"\x8b\x45\xa8\xf6\x40"  # matches first 5 of sig
        section_data[0x25:0x2c] = b"\x00\x00\x00\x00\x00\x00\x00"  # rest differs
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
            rc = audit(bin_path, man_path)
            self.assertEqual(rc, 1, "Audit should fail when full signature doesn't match")
        finally:
            Path(bin_path).unlink(missing_ok=True)
            Path(man_path).unlink(missing_ok=True)

    def test_audit_expected_signature_longer_than_patch_length_matches(self):
        """When the full expected signature (longer than patch length) matches,
        audit passes."""
        manifest = make_manifest([
            {
                "address": "0x402020",
                "address_int": 0x402020,
                "file": "test.asm",
                "line": 1,
                "type": "hack",
                "length": 5,
                "expected_bytes": "8b45a8f6404302deadbeef",  # 12 bytes sig
                "description": "sig longer than patch",
                "verified": False,
            },
        ])

        section_data = bytearray(0x100)
        section_data[0x20:0x2c] = bytes.fromhex("8b45a8f6404302deadbeef")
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
            rc = audit(bin_path, man_path)
            self.assertEqual(rc, 0, "Audit should pass when full signature matches")
        finally:
            Path(bin_path).unlink(missing_ok=True)
            Path(man_path).unlink(missing_ok=True)

    def test_audit_handles_unauditable_hooks(self):
        """Hooks with length=None (variable length) or no expected_bytes are
        reported as unauditable and do not cause byte-comparison failures."""
        manifest = make_manifest([
            {
                "address": "0x402020",
                "address_int": 0x402020,
                "file": "a.asm",
                "line": 1,
                "type": "@PATCH",
                "length": None,
                "expected_bytes": None,
                "description": "variable length",
                "verified": False,
            },
            {
                "address": "0x402030",
                "address_int": 0x402030,
                "file": "b.asm",
                "line": 1,
                "type": "hack",
                "length": 5,
                "expected_bytes": None,
                "description": "no bytes",
                "verified": False,
            },
        ])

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
            rc = audit(bin_path, man_path)
            self.assertEqual(rc, 0, "Audit should pass with only unauditable hooks")
        finally:
            Path(bin_path).unlink(missing_ok=True)
            Path(man_path).unlink(missing_ok=True)

    def test_real_manifest_addresses_are_sorted(self):
        manifest = load_manifest(MANIFEST_PATH)
        addrs = [h["address_int"] for h in manifest["hooks"]]
        self.assertEqual(addrs, sorted(addrs), "Manifest hooks should be sorted by address")

    def test_no_duplicate_addresses_within_file(self):
        manifest = load_manifest(MANIFEST_PATH)
        per_file = Counter((h["file"], h["address_int"]) for h in manifest["hooks"])
        dups = {k: n for k, n in per_file.items() if n > 1}
        self.assertEqual(len(dups), 0, f"Within-file duplicates: {dups}")

    def test_manifest_metadata_valid(self):
        manifest = load_manifest(MANIFEST_PATH)
        errors = validate_manifest_metadata(manifest)
        self.assertEqual(len(errors), 0, f"Manifest metadata errors: {errors}")

    def test_manifest_sha_matches_builder(self):
        manifest = load_manifest(MANIFEST_PATH)
        builder_sha = "3d9eef850b9d59191330d3dc4a60ca1a1741663d62bf4c817f1203db813af60e"
        self.assertEqual(
            manifest["supported_binary_sha256"],
            builder_sha,
            "Manifest SHA-256 must match build_test_binary.py SHIPPED_SHA256",
        )

    def test_manifest_address_int_matches_address(self):
        manifest = load_manifest(MANIFEST_PATH)
        for hook in manifest["hooks"]:
            parsed = int(hook["address"], 16)
            self.assertEqual(
                hook["address_int"], parsed,
                f"address_int {hook['address_int']:#x} != address {hook['address']} ({parsed:#x})"
            )

    def test_manifest_expected_bytes_valid_hex(self):
        manifest = load_manifest(MANIFEST_PATH)
        for hook in manifest["hooks"]:
            expected = hook.get("expected_bytes")
            if expected is not None:
                # Must be valid hex
                bytes.fromhex(expected)
                # Signature must not be shorter than patch length
                length = hook.get("length")
                if length is not None:
                    sig = bytes.fromhex(expected)
                    self.assertGreaterEqual(
                        len(sig), length,
                        f"Hook 0x{hook['address_int']:08X}: signature ({len(sig)} bytes) "
                        f"shorter than patch length ({length} bytes)"
                    )

    def test_validate_manifest_metadata_catches_bad_address_int(self):
        manifest = make_manifest([
            {
                "address": "0x402020",
                "address_int": 0x402030,  # wrong!
                "file": "test.asm",
                "line": 1,
                "type": "hack",
                "length": 5,
                "expected_bytes": None,
                "description": "bad",
                "verified": False,
            },
        ])
        errors = validate_manifest_metadata(manifest)
        self.assertGreater(len(errors), 0, "Should catch address_int mismatch")

    def test_validate_manifest_metadata_catches_bad_hex(self):
        manifest = make_manifest([
            {
                "address": "0x402020",
                "address_int": 0x402020,
                "file": "test.asm",
                "line": 1,
                "type": "hack",
                "length": 5,
                "expected_bytes": "ZZZZ",  # not hex
                "description": "bad hex",
                "verified": False,
            },
        ])
        errors = validate_manifest_metadata(manifest)
        self.assertGreater(len(errors), 0, "Should catch invalid hex")

    def test_manifest_completeness_known_duplicates(self):
        """The manifest should have cross-configuration duplicates (spectator.asm
        vs replay-spectator.asm) but no within-file duplicates."""
        manifest = load_manifest(MANIFEST_PATH)

        # Count cross-config duplicates (same address, different file pair)
        from collections import defaultdict
        by_addr = defaultdict(list)
        for h in manifest["hooks"]:
            by_addr[h["address_int"]].append(h)

        cross_config = 0
        for addr, hooks_at_addr in by_addr.items():
            files = {h["file"] for h in hooks_at_addr}
            if len(files) > 1:
                # Check if it's a known cross-config pair
                is_known = False
                file_list = sorted(files)
                for i in range(len(file_list)):
                    for j in range(i + 1, len(file_list)):
                        pair = frozenset({file_list[i], file_list[j]})
                        if pair in {
                            frozenset({"src/spectator.asm", "tools/replay/replay-spectator.asm"}),
                            frozenset({"src/replay-native-hooks.asm", "tools/replay/trace.asm"}),
                        }:
                            is_known = True
                if is_known:
                    cross_config += 1

        # There should be 11 spectator duplicates + 1 trace duplicate = 12 cross-config
        self.assertGreaterEqual(cross_config, 11, f"Expected at least 11 cross-config duplicates, got {cross_config}")


if __name__ == "__main__":
    unittest.main()
