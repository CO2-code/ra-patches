"""Manual hook-address audit tool for ra-patches.

Verifies that the patch addresses declared in the address manifest match the
bytes present in a supported retail executable. Intended to be run manually
before a release; not part of any automated CI.

Usage:
    python3 tools/replay/audit_hooks.py path/to/ra95.dat

Exit code 0 if all auditable hooks verified successfully.
Exit code 1 if any verified hook has unexpected bytes, or the binary is not
the supported retail build, or manifest completeness/metadata checks fail.
"""

import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

# Reuse the PE parser and the single source of truth for the supported
# retail binary SHA-256 from build_test_binary.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_test_binary import PE, SHIPPED_SHA256  # noqa: E402

MANIFEST_PATH = Path(__file__).resolve().parent / "addresses.json"
SRC_DIR = Path(__file__).resolve().parents[2] / "src"
TOOLS_REPLAY_DIR = Path(__file__).resolve().parents[2] / "tools" / "replay"

# Known mutually-exclusive build-configuration file pairs. Hooks sharing the
# same address AND length across these file pairs are alternative
# implementations for different builds and must NOT be reported as overlapping
# errors. Only exact (address, length) matches are exempted.
CROSS_CONFIG_FILES = {
    frozenset({"src/spectator.asm", "tools/replay/replay-spectator.asm"}),
    frozenset({"src/replay-native-hooks.asm", "tools/replay/trace.asm"}),
}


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


def _read_bytes_at(pe, data, address, length):
    """Read `length` bytes from `data` at virtual address `address`.

    Returns None if the address cannot be mapped or the read would overrun EOF.
    """
    offset = va_to_file_offset(pe, address, length)
    if offset is None:
        return None
    if offset + length > len(data):
        return None
    return bytes(data[offset:offset + length])


def validate_manifest_metadata(manifest):
    """Validate internal consistency of the manifest.

    Returns a list of error strings (empty if all OK).
    """
    errors = []
    expected_sha = manifest.get("supported_binary_sha256", "")
    hooks = manifest.get("hooks", [])

    # SHA-256 must match the builder's single source of truth.
    if expected_sha != SHIPPED_SHA256:
        errors.append(
            f"supported_binary_sha256 ({expected_sha}) does not match "
            f"build_test_binary.py SHIPPED_SHA256 ({SHIPPED_SHA256})"
        )

    # SHA-256 format check
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha or ""):
        errors.append(f"supported_binary_sha256 is not a valid hex SHA-256: {expected_sha}")

    seen = set()
    for i, hook in enumerate(hooks):
        prefix = f"hook[{i}] (0x{hook.get('address_int', 0):08X})"

        # address / address_int agreement
        addr_str = hook.get("address", "")
        addr_int = hook.get("address_int")
        try:
            parsed = int(addr_str, 16)
        except (ValueError, TypeError):
            errors.append(f"{prefix}: address '{addr_str}' is not a valid hex integer")
            continue
        if addr_int != parsed:
            errors.append(
                f"{prefix}: address_int {addr_int:#x} does not match address {addr_str} ({parsed:#x})"
            )

        # expected_bytes hex validation
        expected_hex = hook.get("expected_bytes")
        if expected_hex is not None:
            if not re.fullmatch(r"[0-9a-fA-F]*", expected_hex or ""):
                errors.append(f"{prefix}: expected_bytes is not valid hex: {expected_hex!r}")
            else:
                try:
                    sig = bytes.fromhex(expected_hex)
                except ValueError:
                    errors.append(f"{prefix}: expected_bytes cannot be decoded: {expected_hex!r}")
                else:
                    length = hook.get("length")
                    if length is not None and len(sig) < length:
                        errors.append(
                            f"{prefix}: expected_bytes signature ({len(sig)} bytes) "
                            f"is shorter than patch length ({length} bytes)"
                        )

        # Duplicate detection within manifest
        key = (hook.get("file"), hook.get("address_int"))
        if key in seen:
            errors.append(f"{prefix}: duplicate (file, address) within manifest: {key}")
        seen.add(key)

    return errors


def validate_manifest_completeness(manifest):
    """Cross-check manifest against actual patch declarations in source files.

    Scans all .asm files under src/ and tools/replay/ for hack/@HACK/@PATCH/
    @CLEAR/@LJMP/@CALL/@REPLACE/@CALLC/@SET/FILE_HOOK declarations and compares
    against the manifest.

    Returns (missing_from_manifest, stale_in_manifest) lists of descriptions.
    """
    # Regexes for patch declarations in NASM source
    patch_re = re.compile(
        r"""
        ^\s*(?:;.*\n)?                          # optional leading comment
        (?:
            FILE_HOOK\s+0x[0-9A-Fa-f]+          # FILE_HOOK(addr, ...)
            | hack\s+0x[0-9A-Fa-f]+             # hack(addr)
            | hack\s+0x[0-9A-Fa-f]+,\s*0x[0-9A-Fa-f]+  # hack(addr, end)
            | @HACK\s+0x[0-9A-Fa-f]+            # @HACK(addr, name)
            | @PATCH\s*\(\s*0x[0-9A-Fa-f]+      # @PATCH(addr)
            | @CLEAR\s*\(\s*0x[0-9A-Fa-f]+      # @CLEAR(start, ...)
            | @LJMP\s*\(\s*0x[0-9A-Fa-f]+       # @LJMP(src, dst)
            | @CALL\s*\(\s*0x[0-9A-Fa-f]+       # @CALL(src, dst)
            | @REPLACE\s*\(\s*0x[0-9A-Fa-f]+    # @REPLACE(start, end, ...)
            | @CALLC\s*\(\s*0x[0-9A-Fa-f]+      # @CALLC(start, end, ...)
            | @SET\s*\(\s*0x[0-9A-Fa-f]+        # @SET(addr, ...)
        )
        """,
        re.VERBOSE | re.MULTILINE,
    )

    addr_re = re.compile(r"0x[0-9A-Fa-f]+")

    declared = {}  # (file_rel, address_int) -> line
    for root in (SRC_DIR, TOOLS_REPLAY_DIR):
        for asm_file in sorted(root.glob("*.asm")):
            rel = asm_file.relative_to(Path(__file__).resolve().parents[2])
            with open(asm_file) as f:
                content = f.read()
            for line_no, line in enumerate(content.splitlines(), 1):
                if not patch_re.search(line):
                    continue
                addrs = addr_re.findall(line)
                if not addrs:
                    continue
                # First address-like token is the patch address
                addr_str = addrs[0]
                try:
                    addr_int = int(addr_str, 16)
                except ValueError:
                    continue
                declared[(str(rel), addr_int)] = line_no

    manifest_entries = {}
    for hook in manifest.get("hooks", []):
        key = (hook.get("file"), hook.get("address_int"))
        manifest_entries[key] = hook

    missing = []
    for (file_rel, addr), line_no in sorted(declared.items()):
        if (file_rel, addr) not in manifest_entries:
            missing.append(f"{file_rel}:{line_no} @ 0x{addr:08X}")

    stale = []
    for key, hook in manifest_entries.items():
        if key not in declared:
            stale.append(f"{hook['file']}:{hook['line']} @ {hook['address']}")

    return missing, stale


def audit(binary_path, manifest_path=MANIFEST_PATH):
    manifest = load_manifest(manifest_path)

    # 0. Validate manifest metadata (includes SHA-256 agreement as hard error)
    meta_errors = validate_manifest_metadata(manifest)
    expected_sha = manifest.get("supported_binary_sha256", "")
    hooks = manifest.get("hooks", [])

    # 1. Check SHA-256
    binary_path = Path(binary_path)
    if not binary_path.is_file():
        print(f"ERROR: binary not found: {binary_path}")
        return 1

    data = binary_path.read_bytes()
    sha_ok, actual_sha = check_binary_sha256(data, expected_sha)
    print(f"Input binary: {binary_path}")
    print(f"Expected SHA-256: {expected_sha}")
    print(f"Actual   SHA-256: {actual_sha}")
    print(f"SHA-256 match:    {'YES' if sha_ok else 'NO'}")
    print()

    if not sha_ok:
        print("Refusing to audit: binary is not the supported retail build.")
        print(f"Expected: {manifest.get('supported_binary_name', 'unknown')}")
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
    total = len(hooks)
    verified_ok = 0
    verified_bad = 0
    unauditable = 0
    errors = []

    print(f"{'Address':<12} {'Length':<7} {'SigLen':<7} {'Status':<18} {'File:Line'}")
    print(f"{'-'*12} {'-'*7} {'-'*7} {'-'*18} {'-'*40}")

    for hook in hooks:
        addr = hook["address_int"]
        length = hook.get("length")
        file_line = f"{hook['file']}:{hook['line']}"
        expected_hex = hook.get("expected_bytes")

        if length is None:
            status = "unauditable (var len)"
            unauditable += 1
            sig_len = "-"
        elif expected_hex is None:
            status = "unauditable (no bytes)"
            unauditable += 1
            sig_len = "-"
        else:
            expected_bytes = bytes.fromhex(expected_hex)
            sig_len = len(expected_bytes)
            # Read the FULL expected signature length from the binary,
            # not just the patch length.
            actual_bytes = _read_bytes_at(pe, data, addr, sig_len)
            if actual_bytes is None:
                status = "OUT OF RANGE"
                verified_bad += 1
                errors.append(f"0x{addr:08X}: VA not mapped to file offset ({file_line})")
            elif actual_bytes != expected_bytes:
                status = "MISMATCH"
                verified_bad += 1
                errors.append(
                    f"0x{addr:08X}: expected {expected_hex}, "
                    f"got {actual_bytes.hex()} ({file_line})"
                )
            else:
                status = "verified"
                verified_ok += 1

        print(f"0x{addr:08X}  {str(length or '-'):<7} {str(sig_len):<7} {status:<18} {file_line}")

    print()
    print(f"Summary: {total} total hooks")
    print(f"  Verified OK:   {verified_ok}")
    print(f"  Verified BAD:  {verified_bad}")
    print(f"  Unauditable:   {unauditable}")

    # 4. Overlap detection across ALL hooks with known patch length
    # (not just those with expected bytes).
    ranges = []
    for hook in hooks:
        length = hook.get("length")
        if length is None:
            continue
        addr = hook["address_int"]
        ranges.append((addr, addr + length, hook["file"], hook["line"]))

    ranges.sort()
    real_overlaps = []
    cross_config_dups = []

    for i in range(len(ranges) - 1):
        a_start, a_end, a_file, a_line = ranges[i]
        for j in range(i + 1, len(ranges)):
            b_start, b_end, b_file, b_line = ranges[j]
            if b_start >= a_end:
                break  # sorted, no more overlaps with this a
            # Check if this is an exact cross-configuration duplicate:
            # same address, same length, from a known cross-config file pair.
            pair = frozenset({a_file, b_file})
            is_exact_dup = (
                pair in CROSS_CONFIG_FILES
                and a_start == b_start
                and a_end == b_end
            )
            if is_exact_dup:
                cross_config_dups.append(
                    f"0x{a_start:08X}-0x{a_end:08X} ({a_file}:{a_line}) ~ "
                    f"0x{b_start:08X}-0x{b_end:08X} ({b_file}:{b_line}) "
                    f"[cross-config duplicate]"
                )
            else:
                real_overlaps.append(
                    f"0x{a_start:08X}-0x{a_end:08X} ({a_file}:{a_line}) overlaps "
                    f"0x{b_start:08X}-0x{b_end:08X} ({b_file}:{b_line})"
                )

    if cross_config_dups:
        print(f"\nIntentional cross-configuration duplicates: {len(cross_config_dups)}")
        for d in cross_config_dups:
            print(f"  {d}")

    if real_overlaps:
        print(f"\nREAL overlapping patch ranges: {len(real_overlaps)}")
        for o in real_overlaps:
            print(f"  {o}")
    else:
        print("\nNo real overlapping patch ranges among hooks with known length.")

    if meta_errors:
        print(f"\nManifest metadata errors ({len(meta_errors)}):")
        for e in meta_errors:
            print(f"  {e}")
        return 1

    if errors:
        print(f"\nErrors ({len(errors)}):")
        for e in errors:
            print(f"  {e}")
        return 1

    if real_overlaps:
        print(f"\n{len(real_overlaps)} real overlapping hook range(s). Audit FAILED.")
        return 1

    if verified_bad > 0:
        print(f"\n{verified_bad} hook(s) have unexpected bytes. Audit FAILED.")
        return 1

    print("\nAll auditable hooks verified. Audit PASSED.")
    return 0


def check_manifest_completeness(manifest_path=MANIFEST_PATH):
    """Standalone check: compare manifest against source-file patch declarations."""
    manifest = load_manifest(manifest_path)
    missing, stale = validate_manifest_completeness(manifest)

    print(f"Manifest completeness check: {manifest_path}")
    print()

    if missing:
        print(f"PATCHES IN SOURCE BUT MISSING FROM MANIFEST ({len(missing)}):")
        for m_desc in missing:
            print(f"  {m_desc}")
    else:
        print("No patches missing from manifest.")

    if stale:
        print(f"\nMANIFEST ENTRIES NOT FOUND IN SOURCE ({len(stale)}):")
        for s_desc in stale:
            print(f"  {s_desc}")
    else:
        print("No stale manifest entries.")

    complete = not missing and not stale
    print()
    if complete:
        print("Manifest coverage: COMPLETE (every source declaration is in the manifest "
              "and every manifest entry has a source declaration).")
    else:
        print("Manifest coverage: INCOMPLETE (see above). Do not claim complete coverage.")

    return 0 if complete else 1


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        print()
        print("Additional mode:")
        print("  python3 tools/replay/audit_hooks.py --check-manifest")
        print("    Validate manifest completeness against source-file patch declarations.")
        sys.exit(2)
    if sys.argv[1] == "--check-manifest":
        sys.exit(check_manifest_completeness())
    sys.exit(audit(sys.argv[1]))
