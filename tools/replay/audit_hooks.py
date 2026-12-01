"""Manual hook-address audit tool for ra-patches.

Two modes, both intended to be run manually (not part of any automated CI):

1. Binary audit - verifies the address manifest against a retail executable:

       python3 tools/replay/audit_hooks.py path/to/ra95.dat

   Checks manifest validity, the binary's SHA-256, the FULL expected original-
   byte signature of every hook that has one, and overlapping patch ranges.

2. Manifest check - needs no binary; validates the manifest against the
   patch declarations in the source files:

       python3 tools/replay/audit_hooks.py --check-manifest

   Checks manifest validity, completeness (every hook declared in source has
   exactly one manifest entry and vice versa), duplicates, and overlaps.

Exit code 0 if every check passed, 1 if any validation failed, 2 on bad usage.
"""

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

# Reuse the PE parser and the single source of truth for the supported
# retail binary SHA-256 from build_test_binary.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_test_binary import PE, SHIPPED_SHA256  # noqa: E402

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parents[1]
MANIFEST_PATH = TOOLS_DIR / "addresses.json"

# --------------------------------------------------------------------------
# Manifest scope
# --------------------------------------------------------------------------

# Directories (relative to the source root) whose TOP-LEVEL *.asm files are
# the authoritative source of hook declarations. Sub-directories (src/todo,
# src/ext, ...) are not scanned.
SOURCE_DIRS = ("src", "tools/replay")

# Macros that declare one hook at a literal address given as the first
# argument. "hack", "@HACK" are the native hook macros (inc/macros/patch.inc,
# inc/macros/hack.inc); "FILE_HOOK" (src/replay-native-hooks.asm) and
# "sleephack" (src/limit_cpu_usage.asm) are wrappers around them. The
# manifest records exactly these hooks. A new wrapper macro around hack/@HACK
# must be added here (the scanner reports unregistered wrappers as errors).
HOOK_MACROS = ("hack", "@HACK", "FILE_HOOK", "sleephack")

# Direct low-level patch macros. They are NOT recorded in the manifest and
# are therefore NOT covered by the completeness check; they are only counted
# so the report states what falls outside the manifest's scope.
DIRECT_PATCH_MACROS = ("@PATCH", "@SET", "@CLEAR", "@LJMP", "@CALL", "@REPLACE", "@CALLC")

# --------------------------------------------------------------------------
# Cross-configuration overlap policy
# --------------------------------------------------------------------------

# Pairs of source files that implement the SAME hooks for mutually exclusive
# build configurations. They are never assembled into the same binary, so
# their hooks legitimately share addresses:
#   * src/spectator.asm is a full-Makefile object; tools/replay/
#     replay-spectator.asm is compiled only by build_test_binary.py (which
#     never compiles src/spectator.asm) and replaces it there.
#   * src/replay-native-hooks.asm (native builds) vs tools/replay/trace.asm
#     (legacy raw builds): trace.asm wraps its hook in "%ifndef REPLAY_NATIVE".
# Two hooks in such a pair may share a start address and length. Every other
# overlap - including any overlap between two files NOT listed here, within
# one file, or with a different start address - is a genuine conflict.
CROSS_CONFIG_FILES = {
    frozenset({"src/spectator.asm", "tools/replay/replay-spectator.asm"}),
    frozenset({"src/replay-native-hooks.asm", "tools/replay/trace.asm"}),
}

# Intentional exceptions where a cross-configuration pair shares a start
# address but NOT a length. Each key pins the address AND both lengths, so if
# either hook changes the exception stops applying and the audit fails until
# the change is reviewed. Value: why the exception is legitimate.
CROSS_CONFIG_LENGTH_EXCEPTIONS = {
    (0x0053DFD7, frozenset({("src/spectator.asm", 5),
                            ("tools/replay/replay-spectator.asm", 6)})):
        "src/spectator.asm uses @HACK (5-byte jump) while "
        "tools/replay/replay-spectator.asm uses hack(0x0053DFD7, 0x0053DFDD) "
        "(6 bytes). The files are mutually exclusive build configurations "
        "(see CROSS_CONFIG_FILES), so the two ranges are never applied "
        "together.",
}


class Declaration(NamedTuple):
    file: str      # repo-relative, forward slashes
    line: int
    macro: str
    address: int


class Range(NamedTuple):
    start: int
    end: int       # exclusive
    file: str
    line: int


@dataclass
class CompletenessReport:
    files_scanned: int = 0
    declarations: int = 0
    direct_patch_declarations: int = 0
    scan_problems: list = field(default_factory=list)
    missing: list = field(default_factory=list)           # [Declaration]
    unexpected: list = field(default_factory=list)        # [(index, hook)]
    duplicate_source: list = field(default_factory=list)  # [((file, addr), [Declaration])]

    def errors(self):
        out = list(self.scan_problems)
        for d in self.missing:
            out.append(
                f"MISSING from manifest: {d.file}:{d.line} declares {d.macro} "
                f"0x{d.address:08X}, but the manifest has no entry for "
                f"({d.file}, 0x{d.address:08X}). Add an entry to the manifest."
            )
        for index, hook in self.unexpected:
            out.append(
                f"UNEXPECTED manifest entry: {_hook_label(index, hook)} has no "
                f"matching declaration in source. Remove the entry, or fix its "
                f"file/address if the hook moved."
            )
        for (file, address), decls in self.duplicate_source:
            lines = ", ".join(str(d.line) for d in decls)
            out.append(
                f"DUPLICATE declaration in source: {file} declares 0x{address:08X} "
                f"{len(decls)} times (lines {lines}). Two patches at one "
                f"address conflict."
            )
        return out

    @property
    def ok(self):
        return not self.errors()


# --------------------------------------------------------------------------
# Manifest + binary helpers
# --------------------------------------------------------------------------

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
    if offset is None or offset + length > len(data):
        return None
    return bytes(data[offset:offset + length])


def _hook_label(index, hook):
    address = hook.get("address_int")
    addr_text = f"0x{address:08X}" if isinstance(address, int) else repr(hook.get("address"))
    return f"hook[{index}] {hook.get('file')}:{hook.get('line')} {addr_text}"


def validate_manifest_metadata(manifest, builder_sha=SHIPPED_SHA256):
    """Validate the internal consistency of a manifest.

    `builder_sha` is the SHA-256 the manifest must agree with (the builder's
    SHIPPED_SHA256 by default); pass None only to skip that agreement check.
    Returns a list of error strings (empty if all OK). Duplicate entries are
    reported separately by find_duplicate_manifest_entries().
    """
    errors = []

    sha = manifest.get("supported_binary_sha256")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        errors.append(f"supported_binary_sha256 is not a lowercase hex SHA-256: {sha!r}")
    elif builder_sha is not None and sha != builder_sha:
        errors.append(
            f"supported_binary_sha256 ({sha}) does not match "
            f"build_test_binary.py SHIPPED_SHA256 ({builder_sha})"
        )

    hooks = manifest.get("hooks")
    if not isinstance(hooks, list):
        errors.append("manifest has no 'hooks' list")
        return errors

    for i, hook in enumerate(hooks):
        if not isinstance(hook, dict):
            errors.append(f"hook[{i}] is not an object")
            continue
        label = _hook_label(i, hook)

        if not isinstance(hook.get("file"), str) or not hook["file"]:
            errors.append(f"{label}: 'file' must be a non-empty string")
        line = hook.get("line")
        if not isinstance(line, int) or isinstance(line, bool) or line < 1:
            errors.append(f"{label}: 'line' must be a positive integer, got {line!r}")

        addr_str = hook.get("address")
        addr_int = hook.get("address_int")
        if not isinstance(addr_str, str) or not re.fullmatch(r"0[xX][0-9A-Fa-f]+", addr_str):
            errors.append(f"{label}: address {addr_str!r} is not a 0x-prefixed hex integer")
        elif not isinstance(addr_int, int) or isinstance(addr_int, bool):
            errors.append(f"{label}: address_int must be an integer, got {addr_int!r}")
        elif addr_int != int(addr_str, 16):
            errors.append(
                f"{label}: address_int {addr_int:#x} does not match address "
                f"{addr_str} ({int(addr_str, 16):#x})"
            )

        length = hook.get("length")
        if length is not None and (not isinstance(length, int) or isinstance(length, bool) or length < 1):
            errors.append(f"{label}: 'length' must be null or a positive integer, got {length!r}")
            length = None

        expected_hex = hook.get("expected_bytes")
        if expected_hex is not None:
            if not isinstance(expected_hex, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2})+", expected_hex):
                errors.append(f"{label}: expected_bytes is not whole-byte hex: {expected_hex!r}")
            elif length is not None and len(expected_hex) // 2 < length:
                errors.append(
                    f"{label}: expected_bytes signature ({len(expected_hex) // 2} bytes) "
                    f"is shorter than patch length ({length} bytes)"
                )

    return errors


def find_duplicate_manifest_entries(manifest):
    """Return error strings for manifest entries sharing (file, address_int)."""
    seen = {}
    for i, hook in enumerate(manifest.get("hooks", [])):
        if isinstance(hook, dict):
            seen.setdefault((hook.get("file"), hook.get("address_int")), []).append(i)
    errors = []
    for (file, address), indices in seen.items():
        if len(indices) > 1:
            where = ", ".join(f"hook[{i}] (line {manifest['hooks'][i].get('line')})" for i in indices)
            shown = f"0x{address:08X}" if isinstance(address, int) else repr(address)
            errors.append(
                f"DUPLICATE manifest entries: ({file}, {shown}) appears "
                f"{len(indices)} times: {where}. Keep exactly one."
            )
    return errors


# --------------------------------------------------------------------------
# Manifest completeness (manifest vs. source declarations)
# --------------------------------------------------------------------------

_HOOK_NAMES = "|".join(re.escape(m) for m in HOOK_MACROS)
_DIRECT_NAMES = "|".join(re.escape(m) for m in DIRECT_PATCH_MACROS)
# A hook declaration with a literal address (0x or 0X) as first argument.
_HOOK_DECL_RE = re.compile(
    rf"^[ \t]*(?P<macro>{_HOOK_NAMES})[ \t]+(?P<addr>0[xX][0-9A-Fa-f]+)[ \t]*(?:,|;|$)")
# Any line that starts a hook macro use (to catch ones the line above can't read).
_HOOK_START_RE = re.compile(rf"^[ \t]*(?:{_HOOK_NAMES})(?:[ \t]|$)")
_DIRECT_RE = re.compile(rf"^[ \t]*(?:{_DIRECT_NAMES})(?:[ \t]|$)")
_MACRO_BEGIN_RE = re.compile(r"^[ \t]*%i?macro[ \t]+(?P<name>\S+)", re.IGNORECASE)
_MACRO_END_RE = re.compile(r"^[ \t]*%endmacro\b", re.IGNORECASE)
_WRAPPER_BODY_RE = re.compile(r"^[ \t]*(?P<macro>hack|@HACK)[ \t]+%1(?:[ \t,;]|$)")


def scan_source_declarations(source_root=REPO_ROOT, source_dirs=SOURCE_DIRS):
    """Scan the source tree for hook declarations.

    Returns (declarations, problems, files_scanned, direct_patch_count).
    `problems` lists things the scanner cannot interpret; they are errors,
    never silently skipped.
    """
    source_root = Path(source_root)
    declarations, problems = [], []
    files_scanned = direct_patch_count = 0

    for rel_dir in source_dirs:
        directory = source_root / rel_dir
        if not directory.is_dir():
            problems.append(f"source directory not found: {directory}")
            continue
        for asm in sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() == ".asm"):
            rel = asm.relative_to(source_root).as_posix()
            files_scanned += 1
            in_macro = None
            for line_no, line in enumerate(asm.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if in_macro is not None:
                    # Macro bodies are templates ("hack %1"), not declarations,
                    # but a body that wraps hack/@HACK defines a hook macro.
                    if _MACRO_END_RE.match(line):
                        in_macro = None
                    elif _WRAPPER_BODY_RE.match(line) and in_macro not in HOOK_MACROS:
                        problems.append(
                            f"{rel}:{line_no}: macro '{in_macro}' wraps a hook but is not "
                            f"registered in audit_hooks.HOOK_MACROS, so its invocations "
                            f"would escape the completeness check. Register it and add "
                            f"its hooks to the manifest."
                        )
                    continue
                begin = _MACRO_BEGIN_RE.match(line)
                if begin:
                    in_macro = begin.group("name")
                    continue
                decl = _HOOK_DECL_RE.match(line)
                if decl:
                    declarations.append(Declaration(rel, line_no, decl.group("macro"),
                                                    int(decl.group("addr"), 16)))
                elif _HOOK_START_RE.match(line):
                    problems.append(
                        f"{rel}:{line_no}: cannot read a literal 0x address from hook "
                        f"declaration {line.strip()!r}; use a 0x literal or extend "
                        f"audit_hooks.py."
                    )
                elif _DIRECT_RE.match(line):
                    direct_patch_count += 1

    return declarations, problems, files_scanned, direct_patch_count


def validate_manifest_completeness(manifest, source_root=REPO_ROOT, source_dirs=SOURCE_DIRS):
    """Compare the manifest's (file, address) entries with source declarations.

    Detects hooks missing from the manifest, manifest entries with no source
    declaration (unexpected), and addresses declared more than once in a
    source file. Duplicate manifest entries are reported by
    find_duplicate_manifest_entries().
    """
    declarations, problems, files_scanned, direct = scan_source_declarations(source_root, source_dirs)
    report = CompletenessReport(files_scanned=files_scanned, declarations=len(declarations),
                                direct_patch_declarations=direct, scan_problems=problems)

    source_keys = {}
    for d in declarations:
        source_keys.setdefault((d.file, d.address), []).append(d)
    manifest_keys = {}
    for i, hook in enumerate(manifest.get("hooks", [])):
        if isinstance(hook, dict):
            manifest_keys.setdefault((hook.get("file"), hook.get("address_int")), []).append(i)

    for key in sorted(source_keys):
        if key not in manifest_keys:
            report.missing.append(source_keys[key][0])
        if len(source_keys[key]) > 1:
            report.duplicate_source.append((key, source_keys[key]))
    report.unexpected = sorted(
        ((i, manifest["hooks"][i]) for key, indices in manifest_keys.items()
         if key not in source_keys for i in indices),
        key=lambda item: item[0])
    return report


# --------------------------------------------------------------------------
# Overlap detection
# --------------------------------------------------------------------------

def cross_config_reason(a, b):
    """Why ranges a and b are a legitimate cross-configuration pair, or None."""
    if a.file == b.file or frozenset({a.file, b.file}) not in CROSS_CONFIG_FILES:
        return None
    if a.start != b.start:
        return None
    if a.end == b.end:
        return "alternative implementations of one hook for mutually exclusive builds"
    key = (a.start, frozenset({(a.file, a.end - a.start), (b.file, b.end - b.start)}))
    return CROSS_CONFIG_LENGTH_EXCEPTIONS.get(key)


def find_overlaps(hooks):
    """Find overlapping patch ranges among all hooks with a known length.

    Returns (real, cross_config): lists of (Range, Range, reason). `real` are
    genuine conflicts; `cross_config` are the documented legitimate overlaps
    (see CROSS_CONFIG_FILES / CROSS_CONFIG_LENGTH_EXCEPTIONS).
    """
    ranges = []
    for hook in hooks:
        length, address = hook.get("length"), hook.get("address_int")
        if isinstance(length, int) and isinstance(address, int) and length > 0:
            ranges.append(Range(address, address + length, hook["file"], hook["line"]))
    ranges.sort()

    real, cross = [], []
    for i, a in enumerate(ranges):
        for b in ranges[i + 1:]:
            if b.start >= a.end:
                break  # sorted by start: nothing later can overlap a
            reason = cross_config_reason(a, b)
            if reason:
                cross.append((a, b, reason))
            else:
                real.append((a, b, "conflicting patch ranges"))
    return real, cross


def _fmt_range(r):
    return f"0x{r.start:08X}-0x{r.end:08X} ({r.file}:{r.line})"


def _print_overlaps(real, cross):
    if cross:
        print(f"\nDocumented cross-configuration overlaps: {len(cross)}")
        for a, b, reason in cross:
            print(f"  {_fmt_range(a)} ~ {_fmt_range(b)}")
            print(f"    [{reason}]")
    if real:
        print(f"\nREAL overlapping patch ranges: {len(real)}")
        for a, b, _ in real:
            print(f"  {_fmt_range(a)} overlaps {_fmt_range(b)}")
    else:
        print("\nNo real overlapping patch ranges among hooks with known length.")


# --------------------------------------------------------------------------
# Binary audit
# --------------------------------------------------------------------------

def audit(binary_path, manifest_path=MANIFEST_PATH, builder_sha=SHIPPED_SHA256):
    manifest = load_manifest(manifest_path)

    # 0. The manifest itself must be valid before it is trusted to audit anything.
    meta_errors = validate_manifest_metadata(manifest, builder_sha)
    if isinstance(manifest.get("hooks"), list):
        meta_errors += find_duplicate_manifest_entries(manifest)
    if meta_errors:
        print(f"Manifest validation errors ({len(meta_errors)}):")
        for e in meta_errors:
            print(f"  {e}")
        print("\nRefusing to audit with an invalid manifest.")
        return 1

    expected_sha = manifest["supported_binary_sha256"]
    hooks = manifest["hooks"]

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
            # Compare the FULL expected signature, which may be longer than
            # the patch length, not just the bytes the patch overwrites.
            actual_bytes = _read_bytes_at(pe, data, addr, sig_len)
            if actual_bytes is None:
                status = "OUT OF RANGE"
                verified_bad += 1
                errors.append(f"0x{addr:08X}: signature ({sig_len} bytes) not mapped to file data ({file_line})")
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

    # 4. Overlap detection across ALL hooks with a known patch length.
    real_overlaps, cross_config = find_overlaps(hooks)
    _print_overlaps(real_overlaps, cross_config)

    if errors:
        print(f"\nErrors ({len(errors)}):")
        for e in errors:
            print(f"  {e}")
        return 1

    if real_overlaps:
        print(f"\n{len(real_overlaps)} real overlapping hook range(s). Audit FAILED.")
        return 1

    print("\nAll auditable hooks verified. Audit PASSED.")
    return 0


# --------------------------------------------------------------------------
# --check-manifest
# --------------------------------------------------------------------------

def check_manifest_completeness(manifest_path=MANIFEST_PATH, source_root=REPO_ROOT):
    """Validate the manifest against the source tree. No binary needed.

    Runs metadata validation, duplicate-entry detection, the completeness
    comparison with the source declarations, and overlap detection.
    Returns 0 if everything passed, 1 otherwise.
    """
    print(f"Manifest check: {manifest_path}")
    print(f"Source root:    {source_root}")
    print()
    try:
        manifest = load_manifest(manifest_path)
    except (OSError, json.JSONDecodeError) as e:
        print(f"ERROR: cannot read manifest: {e}")
        return 1

    problems = validate_manifest_metadata(manifest)
    if not isinstance(manifest.get("hooks"), list):
        print(f"Manifest metadata errors ({len(problems)}):")
        for p in problems:
            print(f"  {p}")
        print("\nManifest check FAILED.")
        return 1
    hooks = manifest["hooks"]
    problems += find_duplicate_manifest_entries(manifest)

    report = validate_manifest_completeness(manifest, source_root)
    problems += report.errors()

    real_overlaps, cross_config = find_overlaps(hooks)
    problems += [
        f"CONFLICTING ranges: {_fmt_range(a)} overlaps {_fmt_range(b)}. "
        f"If these are alternative implementations for mutually exclusive "
        f"builds, document them in CROSS_CONFIG_FILES; otherwise fix the address."
        for a, b, _ in real_overlaps
    ]

    with_bytes = sum(1 for h in hooks if h.get("expected_bytes") is not None)
    print(f"Scanned {report.files_scanned} .asm files: "
          f"{report.declarations} hook declarations ({', '.join(HOOK_MACROS)})")
    print(f"Manifest entries: {len(hooks)} ({with_bytes} with expected bytes recorded)")
    print(f"Outside the manifest's scope and NOT checked: {report.direct_patch_declarations} "
          f"direct patch declarations ({', '.join(DIRECT_PATCH_MACROS)})")
    _print_overlaps(real_overlaps, cross_config)

    if problems:
        print(f"\nProblems ({len(problems)}):")
        for p in problems:
            print(f"  {p}")
        print("\nManifest check FAILED.")
        return 1

    print("\nManifest check PASSED: every hook declaration in source has exactly one manifest "
          "entry and vice versa; metadata is valid; no conflicting ranges. "
          "This does not verify expected bytes (use the binary audit for that).")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="audit_hooks.py",
        description="Audit the ra-patches address manifest.",
        epilog="Exit code: 0 = passed, 1 = validation failed, 2 = bad usage.",
    )
    parser.add_argument("binary", nargs="?", help="path to the supported retail ra95.dat (binary audit)")
    parser.add_argument("--check-manifest", action="store_true",
                        help="validate the manifest against source declarations (needs no binary)")
    parser.add_argument("--manifest", type=Path, default=MANIFEST_PATH,
                        help="manifest to use (default: tools/replay/addresses.json)")
    parser.add_argument("--source-root", type=Path, default=REPO_ROOT,
                        help="repository root holding src/ and tools/replay/ (--check-manifest only)")
    args = parser.parse_args(argv)

    if args.check_manifest:
        if args.binary is not None:
            parser.error("--check-manifest does not take a binary path")
        return check_manifest_completeness(args.manifest, args.source_root)
    if args.binary is None:
        parser.print_help()
        return 2
    return audit(args.binary, args.manifest)


if __name__ == "__main__":
    sys.exit(main())
