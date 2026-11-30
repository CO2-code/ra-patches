# Contributing to ra-patches

## Branch policy

The `hardening/address-audit` branch is a hardening/documentation branch.
The `Replays-V1` branch must remain completely untouched — do not modify
gameplay code, hook addresses, or replay format on `Replays-V1`.

Hardening-branch restrictions (apply only to `hardening/address-audit`):
- Never modify `Replays-V1`.
- Never change gameplay behavior, hook addresses, or replay format.
- Never modify or overwrite the original `ra95.dat`.
- Never commit the game binary.
- Do not introduce CI requirements.
- Do not introduce mandatory build-validation or release requirements.
- Do not delete existing source files or features.
- Preserve the existing additive builder behavior.
- Do not perform broad cosmetic refactoring.

General project contribution rules (apply to all branches):
- Existing hook addresses are fixed retail offsets. They must not be
  changed without verifying against the supported retail binary using the
  audit tool. New hooks may be added, but each new address must be
  recorded in the address manifest and its original bytes verified.
- Gameplay changes outside the documented replay feature scope are not
  prohibited in principle, but they are outside the scope of this branch
  and should be proposed on `Replays-V1` or a dedicated feature branch.
- The RA1N v2/v3 container format is specified in
  `tools/replay/NATIVE-FORMAT.md`. Do not change it without updating the
  spec, the container reader (`src/replay-native.c`), and the format tests.

## Repository structure

```
ra-patches/
├── src/                 # Assembly and C patch sources (full Makefile build)
│   ├── *.asm            # NASM source files with @HACK/hack/@PATCH/@CLEAR patches
│   ├── vendor/miniz/    # Vendored deflate/inflate implementation
│   └── todo/            # Unfinished / experimental patches (not built by default)
├── inc/                 # Include files: structs, macros, type definitions
│   └── macros/          # NASM macros: patch.inc, hack.inc, datatypes.inc, etc.
├── res/                 # Resources (icons, manifests, RC scripts)
├── tools/replay/        # Replay-specific tooling and documentation
│   ├── build_test_binary.py   # Additive builder for the package ra95.dat
│   ├── audit_hooks.py         # Manual hook-address audit tool
│   ├── addresses.json         # Address manifest: all known patch locations
│   ├── test_audit_hooks.py    # Tests for the audit tool (synthetic PE, no game binary needed)
│   ├── test_native_replay.py  # Format unit tests (stdlib only)
│   ├── native_replay.py       # RA1N container inspector
│   ├── native_smoke_test.py   # Real-game smoke test (needs ra95.dat + RA1 install)
│   ├── replay_test.py         # Regression test helpers
│   ├── smoke_test.py          # Smoke test helpers
│   ├── test_hooks.py          # Unicorn x86 hook tests (needs unicorn + ra95.dat)
│   ├── CLIENT-INTEGRATION.md  # How the client integrates native replays
│   ├── NATIVE-FORMAT.md       # RA1N v2/v3 container format specification
│   ├── WORLDSTATE-EXPORT.md   # World-state export schema
│   └── README.md              # Replay feature overview
├── Makefile             # Full legacy Makefile build (not validated)
├── generic.mk           # Shared Makefile rules
├── patch.lds            # Linker script
├── default.nix / template.nix / linux.config.mk  # Nix build helpers
├── bin.dat / bin.dat.bak# Local working binaries (NOT the supported ra95.dat)
└── CONTRIBUTING.md      # This file
```

## Supported retail binary

All fixed-address hooks target a single retail executable:

- **File:** `ra95.dat` (Red Alert 3.03)
- **SHA-256:** `3d9eef850b9d59191330d3dc4a60ca1a1741663d62bf4c817f1203db813af60e`
- **Source:** This file is NOT in the repository. Obtain it from your own
  legitimate Red Alert installation.

The additive builder (`tools/replay/build_test_binary.py`) refuses to operate
on any input whose SHA-256 does not match. Do not commit `ra95.dat` to the
repository.

## Build environments and prerequisites

### Additive test binary build (recommended)

This is the only build path that is actively maintained and validated.

| Tool | Purpose |
|------|---------|
| Python 3 | Build script and audit tool |
| NASM | Assembles `.asm` patch sources |
| GNU `ld` (with i386pe support) | Links patched objects |
| GCC (32-bit capable) | Compiles C sources (replay-native.c, worldstate-export.c, etc.) |

### Full legacy Makefile build

The top-level `Makefile` builds a full patched `ra.exe` using the legacy
ra-patches toolchain. **This build path has not been validated on the
`Replays-V1` branch.** Use it at your own risk.

### What you cannot build here

This repository does not include a build environment for Windows. The `tools/replay/`
build scripts expect a 32-bit Windows PE output, which requires a cross-compiler
or native Windows toolchain. NASM and MinGW are not present in all environments.

## Build instructions (supported path)

```
# From the repository root
python3 tools/replay/build_test_binary.py original.dat out/ra95.dat
```

- `original.dat` must be the supported retail `ra95.dat` (SHA-256 above).
- Input is never overwritten; output is written to a new file.
- A `.json` build manifest is written alongside the output, recording every
  patch applied, its before/after bytes, and the input/output SHA-256.

To build with trace diagnostics:
```
python3 tools/replay/build_test_binary.py original.dat out/ra95-trace.dat --trace
```

## ASM patch and hook conventions

All patches are expressed through NASM macros defined in `inc/macros/patch.inc`
and `inc/macros/hack.inc`. Every patch emits a descriptor into the `.patch`
section: a virtual address, a length, and the replacement bytes. The build
tool reads these descriptors at link time and applies them to the input binary.

### Common macros

| Macro | Description | Patch length |
|-------|-------------|--------------|
| `@PATCH(addr)` … `@ENDPATCH` | Generic variable-length patch | Variable |
| `@CLEAR(start, value, end)` | Fill `[start, end)` with `value` | `end - start` |
| `@LJMP(src, dst)` | 5-byte `E9` relative jump at `src` | 5 |
| `@CALL(src, dst)` | 5-byte `E8` relative call at `src` | 5 |
| `@HACK(addr, name)` | `@LJMP` to a code cave label named `name` | 5 |
| `hack(addr)` | `@HACK` with `hackend = addr + 5` | 5 |
| `hack(addr, end)` | `@CLEAR(addr+5, 0xCC, end)` + `@LJMP(addr, dest)` | `end - addr` |
| `@REPLACE(start, end, name)` | `@CLEAR(start+5, 0xCC, end)` + `@HACK(start, name)` | `end - start` |
| `@CALLC(start, end, n, name)` | Like `@REPLACE` but saves/restores registers | `end - start` |
| `@SET(addr, { … })` | Variable-length immediate patch | Variable |

### Critical rules

1. **Never change a hook address without updating the address manifest.**
   Every address in every `.asm` file is recorded in `tools/replay/addresses.json`.
   Changing an address without updating the manifest breaks the audit tool.

2. **Every `@HACK`/`hack`/`@PATCH` address is a fixed retail offset.**
   These addresses are valid only for the supported `ra95.dat` build. A different
   retail build (Origin, The First Decade, community patches) will have different
   addresses and will crash or corrupt data.

3. **Do not nest patch macros.** `@HACK`, `@PATCH`, `@REPLACE`, and `@CALLC`
   cannot be nested (the macros enforce this at assemble time).

4. **`hackend` is the return target.** Single-arg `hack(addr)` returns to
   `addr + 5`. Two-arg `hack(addr, end)` returns to `end`.

5. **Register conventions.** The game uses Watcom register calling convention.
   C functions called from ASM hooks must use cdecl, and register state must be
   preserved across the hook boundary unless the hook intentionally clobbers it.

## Address verification and audit procedure

### Address manifest

`tools/replay/addresses.json` is the authoritative inventory of all known patch
locations. It records, for each hook: virtual address, source file, source line,
macro type, patch length, expected original bytes (where known), and a short
description.

Currently, 5 of 390 hooks have expected original bytes recorded (the Oil Pump
hooks). The remaining 380 hooks need their expected bytes verified manually
against the supported binary. The manifest completeness checker confirms that
every source-file patch declaration is present in the manifest and vice versa,
but it does NOT verify that all expected bytes have been filled in.

### Manual audit tool

`tools/replay/audit_hooks.py` checks the manifest against a binary:

```
python3 tools/replay/audit_hooks.py path/to/ra95.dat
```

It:
1. Validates manifest metadata (address/address_int agreement, expected-byte
   hex validity, SHA-256 agreement with build_test_binary.py).
2. Verifies the input binary SHA-256 matches the supported retail build.
3. Parses PE sections and maps virtual addresses to file offsets.
4. Checks expected original bytes at each manifest address (where known),
   comparing the FULL expected signature — not truncated to patch length.
5. Detects overlapping patch ranges among all hooks with known length.
6. Reports intentional cross-configuration duplicates (e.g. spectator.asm vs
   replay-spectator.asm) separately from real overlaps.
7. Prints a readable report with per-hook verification status.

Exit code 0 = all auditable hooks verified. Exit code 1 = any failure.

To check manifest completeness against source files (no binary needed):
```
python3 tools/replay/audit_hooks.py --check-manifest
```

### Build-time validation

`tools/replay/build_test_binary.py` validates every patch descriptor from the
`.patch` section against the address manifest. If any manifest-recorded hook's
original bytes do not match (full signature comparison), the build fails
with a clear error. The Oil Pump checks remain intact as part of this
manifest-driven validation.

### Adding expected bytes for a new hook

1. Obtain the supported `ra95.dat` binary.
2. Determine the original bytes at the hook address (e.g. with a disassembler or
   hex editor). Read the full expected signature length, which may be longer
   than the patch overwrite length.
3. Add the `expected_bytes` field to the corresponding entry in
   `tools/replay/addresses.json`.
4. Run `python3 tools/replay/audit_hooks.py path/to/ra95.dat` to confirm it
   verifies.
5. Run `python3 tools/replay/test_audit_hooks.py` to confirm the test suite
   still passes.

## Branch and commit conventions

- **`Replays-V1`** is the tested replay branch. **Never modify it directly.**
- Work on feature/hardening branches (e.g. `hardening/address-audit`).
- Base new branches on `Replays-V1` (commit `10f386208c90dfed4dadd58b5d563c3ddaac8a77`).
- Do not merge hardening branches into `Replays-V1` or any release branch.
- Commit messages should be descriptive and reference the affected component.
- Each commit should be logically independent and independently reviewable.

## Testing expectations

### Tests that run without the game binary

| Test | Command | What it covers |
|------|---------|----------------|
| Format unit tests | `python3 tools/replay/test_native_replay.py` | RA1N v2/v3 container parsing |
| Audit tool tests | `python3 tools/replay/test_audit_hooks.py` | PE parsing, VA mapping, byte comparison, overlap detection, manifest metadata validation, manifest completeness (synthetic PE) |

### Tests that require the game binary

| Test | Command | Requirements |
|------|---------|--------------|
| Manual address audit | `python3 tools/replay/audit_hooks.py ra95.dat` | Supported `ra95.dat` |
| Manifest completeness check | `python3 tools/replay/audit_hooks.py --check-manifest` | None (source-only) |
| Unicorn hook tests | `python3 tools/replay/test_hooks.py ra95-replay.dat` | `unicorn` Python module + built `ra95-replay.dat` |
| Native smoke test | `python3 tools/replay/native_smoke_test.py …` | `ra95.dat` + isolated RA1 install |

### What is NOT tested (requires the pristine retail binary and/or Windows RA1 install)

- Full address audit with expected-byte verification (only 5 of 390 hooks have expected bytes recorded)
- Real-game recording/playback without a Windows RA1 installation
- NASM/MinGW cross-compilation on Linux (toolchain not available in all environments)
- The full legacy Makefile build (untested on this branch)
- Unicorn x86 hook execution tests (`test_hooks.py`)

## Rules for safely introducing features

1. **Existing hook addresses must not be changed without verification.**
   Fixed retail addresses must not be modified. If a different retail build is
   targeted, all addresses must be re-verified against that build using the
   audit tool.

2. **New hooks may be added.** Each new hook must be recorded in the address
   manifest, and its original bytes must be verified against the supported
   retail binary before the change is considered complete.

3. **No replay format changes.** The RA1N v2/v3 container format is specified
   in `tools/replay/NATIVE-FORMAT.md`. Do not change it without updating the
   spec, the container reader (`src/replay-native.c`), and the format tests.

4. **Incremental ASM changes.** Do not mass-replace addresses to centralize them.
   Any `.asm` refactoring must be incremental, demonstrably safe, and
   independently reviewable. The address manifest is a documentation/audit
   tool, not a replacement for the macros in the source files.

5. **Preserve the additive builder.** `tools/replay/build_test_binary.py` must
   continue to work unchanged for its existing purpose. Extensions (like manifest
   cross-referencing) must not break the patch application flow.

## Warnings

- **Modifying existing hooks is dangerous.** Every hook address is a fixed offset
  into the retail binary. Changing one hook can silently break another if ranges
  overlap. Always run the audit tool after touching any `.asm` patch file.
- **Fixed addresses are build-specific.** The addresses in this repository are
  valid only for `ra95.dat` SHA-256 `3d9eef…3af60e`. Do not assume they apply to
  any other binary.
- **Do not commit `ra95.dat`.** The game binary is not part of this repository
  and must not be added.
- **The `.patch` section is the source of truth.** At build time, NASM emits patch
  descriptors into the `.patch` section. The build tool reads those descriptors,
  not the `.asm` source, to determine what to patch. If you change a macro, you
  change what gets emitted.
- **Audit coverage is partial.** Only 5 of 385 hooks currently have expected
  original bytes recorded. The audit tool verifies those 5 hooks and checks all
  hooks for overlaps, but it cannot verify byte-level correctness for the
  remaining 380 until their expected bytes are recorded in the manifest.
