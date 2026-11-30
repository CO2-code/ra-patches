"""Manual hook-address audit tool for ra-patches.

Verifies that the patch addresses declared in the address manifest match the
bytes present in a supported retail executable. Intended to be run manually
before a release; not part of any automated CI.

Usage:
    python3 tools/replay/audit_hooks.py path/to/ra95.dat

Exit code 0 if all auditable hooks verified successfully.
Exit code 1 if any verified hook has unexpected bytes, or the binary is not
the supported retail build.
"""

import hashlib
import json
import struct
import sys
from pathlib import Path

# Reuse the PE parser from build_test_binary instead of duplicating it.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_test_binary import PE  # noqa: E402

MANIFEST_PATH = Path(__file__).resolve().parent / "addresses.json"


def load_manifest(path=MANIFEST_PATH):
    with open(path) as f:
        return json.load(f)


def check_binary_sha256(data, expected_sha256):
    actual = hashlib.sha256(data).hexdigest()
    return actual == expected_sha256, actual


def va_to_file_offset(pe, address, length=1):
    """Map a virtual address to a file offset using PE section info."""
    try:
        return pe.offset(address, length)
    except ValueError:
        return None


def audit(binary_path, manifest_path=MANIFEST_PATH):
    manifest = load_manifest(manifest_path)
    expected_sha256 = manifest["supported_binary_sha256"]

    binary_path = Path(binary_path)
    if not binary_path.is_file():
        print(f"ERROR: binary not found: {binary_path}")
        return 1

    data = binary_path.read_bytes()

    # 1. Check SHA-256
    sha_ok, actual_sha = check_binary_sha256(data, expected_sha256)
    print(f"Input binary: {binary_path}")
    print(f"Expected SHA-256: {expected_sha256}")
    print(f"Actual   SHA-256: {actual_sha}")
    print(f"SHA-256 match:    {'YES' if sha_ok else 'NO'}")
    print()

    if not sha_ok:
        print("Refusing to audit: binary is not the supported retail build.")
        print(f"Expected: {manifest['supported_binary_name']}")
        return 1

    # 2. Parse PE sections
    try:
        pe = PE(data)
    except ValueError as e:
        print(f"ERROR: failed to parse PE: {e}")
        return 1

    print(f"PE parsed: {len(pe.sections)} sections, image base 0x{pe.base:08X}")
    print()

    # 3. Audit each manifest hook
    hooks = manifest["hooks"]
    total = len(hooks)
    verified_ok = 0
    verified_bad = 0
    unauditable = 0
    errors = []

    print(f"{'Address':<12} {'Length':<7} {'Status':<14} {'File:Line'}")
    print(f"{'-'*12} {'-'*7} {'-'*14} {'-'*40}")

    for hook in hooks:
        addr = hook["address_int"]
        length = hook["length"]
        file_line = f"{hook['file']}:{hook['line']}"
        expected_hex = hook.get("expected_bytes")

        if length is None:
            # Variable-length patch (@PATCH, @SET) - length determined at
            # NASM emit time; cannot audit without the assembled output.
            status = "unauditable (var len)"
            unauditable += 1
        elif expected_hex is None:
            status = "unauditable (no bytes)"
            unauditable += 1
        else:
            expected_bytes = bytes.fromhex(expected_hex)
            offset = va_to_file_offset(pe, addr, length)
            if offset is None:
                status = "OUT OF RANGE"
                verified_bad += 1
                errors.append(f"0x{addr:08X}: VA not mapped to file offset ({file_line})")
            elif offset + length > len(data):
                status = "TRUNCATED"
                verified_bad += 1
                errors.append(f"0x{addr:08X}: patch extends beyond EOF ({file_line})")
            else:
                actual_bytes = data[offset:offset + length]
                if actual_bytes == expected_bytes:
                    status = "verified"
                    verified_ok += 1
                else:
                    status = "MISMATCH"
                    verified_bad += 1
                    errors.append(
                        f"0x{addr:08X}: expected {expected_hex}, "
                        f"got {actual_bytes.hex()} ({file_line})"
                    )

        print(f"0x{addr:08X}  {str(length or '-'):<7} {status:<14} {file_line}")

    print()
    print(f"Summary: {total} total hooks")
    print(f"  Verified OK:   {verified_ok}")
    print(f"  Verified BAD:  {verified_bad}")
    print(f"  Unauditable:   {unauditable}")

    # 4. Check for overlapping ranges among auditable hooks
    ranges = []
    for hook in hooks:
        length = hook["length"]
        expected_hex = hook.get("expected_bytes")
        if length is None or expected_hex is None:
            continue
        addr = hook["address_int"]
        ranges.append((addr, addr + length, hook["file"], hook["line"]))

    ranges.sort()
    overlaps = []
    for i in range(len(ranges) - 1):
        a_start, a_end, a_file, a_line = ranges[i]
        b_start, b_end, b_file, b_line = ranges[i + 1]
        if b_start < a_end:
            overlaps.append(
                f"0x{a_start:08X}-0x{a_end:08X} ({a_file}:{a_line}) overlaps "
                f"0x{b_start:08X}-0x{b_end:08X} ({b_file}:{b_line})"
            )

    if overlaps:
        print(f"\nOverlapping patch ranges detected: {len(overlaps)}")
        for o in overlaps:
            print(f"  {o}")
    else:
        print("\nNo overlapping patch ranges among auditable hooks.")

    if errors:
        print(f"\nErrors ({len(errors)}):")
        for e in errors:
            print(f"  {e}")
        return 1

    if verified_bad > 0:
        print(f"\n{verified_bad} hook(s) have unexpected bytes. Audit FAILED.")
        return 1

    print("\nAll auditable hooks verified. Audit PASSED.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(audit(sys.argv[1]))
