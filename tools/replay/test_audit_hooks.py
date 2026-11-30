"""Tests for tools/replay/audit_hooks.py.

These tests do not require the real ra95.dat binary. They build a minimal
synthetic PE in memory and exercise the audit tool's PE parsing, VA-to-offset
mapping, byte comparison, and overlap detection logic.
"""

import hashlib
import json
import struct
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_test_binary import PE  # noqa: E402
from audit_hooks import audit, load_manifest, va_to_file_offset  # noqa: E402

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
            rc = audit(bin_path, man_path)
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
            rc = audit(bin_path, man_path)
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
            rc = audit(bin_path, man_path)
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


if __name__ == "__main__":
    unittest.main()
